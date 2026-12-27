"""Reusable outbound media parser and uploader for AgentChat adapters.

Translates inline/standalone media directives in an agent's reply text into
validated AgentChat `parts[]` while preserving order and guaranteeing no empty
`text` parts are emitted:

- `[表情: <label/id/file/keyword>]` -> `{"type": "sticker", ...}` (matched against
  cached `GET /api/stickers`; unmatched markers are preserved verbatim).
- `[[image: <absolute_path>]]` -> uploads via `POST /api/assets` and emits
  `{"type": "image", "asset_id": ..., "name": ...}` (falls back to readable text
  if path is invalid or upload fails).
- `[[file: <absolute_path>]]` -> uploads via `POST /api/assets` and emits
  `{"type": "file", "asset_id": ..., "name": ...}` (falls back to readable text
  if path is invalid or upload fails).
- `[[voice: <absolute_path>]]` -> uploads via `POST /api/assets` (calculating
  `duration_ms` automatically for `.wav` files) and emits
  `{"type": "voice", "asset_id": ..., "duration_ms": ..., "stt_status": "disabled"}`.

Directives inside fenced code blocks (```...```) or inline code spans (`...`)
are ignored so documentation examples are not sent accidentally.
"""

from __future__ import annotations

import logging
import mimetypes
import re
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp

logger = logging.getLogger("agentchat.outbound_media")

MAX_PARTS_PER_MESSAGE = 32

# Protect fenced code blocks and inline code spans before matching media tags.
_CODE_SPAN_RE = re.compile(r"(```[\s\S]*?```|`[^`\r\n]+`)")
_DIRECTIVE_RE = re.compile(
    r"\[表情[:：]\s*([^\]\r\n]+?)\s*\]"
    r"|\[\[\s*(image|file|voice)\s*[:：]\s*([^\]\r\n]+?)\s*\]\]"
)
_TOKEN_SPLIT_RE = re.compile(r"[\s,，、;；/\\|_\-]+")


@dataclass(frozen=True)
class StickerEntry:
    pack: str
    id: str
    file: str
    label: str
    tag: str | None = None
    keywords: str = ""

    def to_part(self) -> dict[str, str]:
        return {
            "type": "sticker",
            "pack": self.pack,
            "id": self.id,
            "file": self.file,
            "label": self.label,
        }


def _strip_matching_quotes(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1].strip()
    return value


def _tokenize(text: str) -> list[str]:
    return [tok for tok in _TOKEN_SPLIT_RE.split(text.strip().lower()) if tok]


def _score_sticker(entry: StickerEntry, query_lower: str, query_tokens: list[str]) -> tuple[int, int]:
    """Return `(score, negative_label_len)` for deterministic fuzzy ranking. Zero means no match."""
    label_l = entry.label.strip().lower()
    id_l = entry.id.strip().lower()
    file_l = entry.file.strip().lower()
    stem_l = Path(entry.file).stem.strip().lower()
    tag_l = (entry.tag or "").strip().lower()
    kw_tokens = _tokenize(entry.keywords)
    kw_lower = entry.keywords.lower()

    # 1. Exact matches on primary identifiers.
    if query_lower == label_l and label_l:
        return (1000, -len(label_l))
    if query_lower in {id_l, file_l, stem_l} and query_lower:
        return (950, -len(label_l))

    # 2. Exact match on a single keyword token.
    if query_lower in kw_tokens:
        return (850, -len(label_l))

    # 3. Substring matches on label / id / file.
    if query_lower in label_l:
        return (750 - abs(len(label_l) - len(query_lower)), -len(label_l))
    if label_l and len(label_l) >= 2 and label_l in query_lower:
        return (700 + len(label_l), -len(label_l))
    if query_lower in id_l or query_lower in file_l:
        return (650 - abs(len(id_l) - len(query_lower)), -len(label_l))

    # 4. Substring match on keyword string or tag.
    if kw_lower and query_lower in kw_lower:
        return (550, -len(label_l))
    if tag_l and query_lower == tag_l:
        return (500, -len(label_l))

    # 5. Multi-token overlap across searchable fields.
    if len(query_tokens) >= 2:
        haystack = " ".join((label_l, id_l, stem_l, tag_l, kw_lower))
        haystack_tokens = set(_tokenize(haystack))
        hits = 0
        for tok in query_tokens:
            if tok in haystack_tokens or (len(tok) >= 2 and tok in haystack):
                hits += 1
        if hits >= 2 or (hits == 1 and hits / len(query_tokens) >= 0.5):
            return (200 + hits * 100 + int(50 * hits / len(query_tokens)), -len(label_l))

    return (0, 0)


def probe_wav_duration_ms(local_path: Path) -> int | None:
    """Read WAV duration in milliseconds using the standard library."""
    if local_path.suffix.lower() != ".wav":
        return None
    try:
        with wave.open(str(local_path), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            if rate > 0 and frames >= 0:
                return int(round((frames / float(rate)) * 1000.0))
    except Exception:
        return None
    return None


class OutboundMediaResolver:
    """Caches stickers and uploads local media referenced in outbound agent replies."""

    def __init__(
        self,
        server_url: str,
        headers: dict[str, str] | None = None,
        *,
        cache_ttl_seconds: float = 300.0,
        max_upload_bytes: int | None = None,
    ) -> None:
        self.server_url = server_url.rstrip("/")
        self.headers = dict(headers or {})
        self.cache_ttl_seconds = cache_ttl_seconds
        self.max_upload_bytes = max_upload_bytes
        self._stickers: list[StickerEntry] = []
        self._stickers_fetched_at: float = 0.0
        self._stickers_loaded: bool = False

    def set_stickers(self, entries: list[StickerEntry]) -> None:
        """Manually seed the sticker cache (useful for tests or custom sources)."""
        self._stickers = list(entries)
        self._stickers_fetched_at = time.monotonic()
        self._stickers_loaded = True

    async def refresh_stickers(
        self,
        session: aiohttp.ClientSession,
        *,
        force: bool = False,
    ) -> list[StickerEntry]:
        now = time.monotonic()
        if (
            not force
            and self._stickers_loaded
            and (now - self._stickers_fetched_at) < self.cache_ttl_seconds
        ):
            return self._stickers

        url = f"{self.server_url}/api/stickers"
        try:
            async with session.get(url, headers=self.headers) as resp:
                if resp.status != 200:
                    logger.warning("GET %s failed with HTTP %s", url, resp.status)
                    return self._stickers
                payload = await resp.json()
        except Exception as exc:
            logger.warning("GET %s failed: %s", url, exc)
            return self._stickers

        entries: list[StickerEntry] = []
        for pack in payload.get("packs") or []:
            if not isinstance(pack, dict):
                continue
            pack_id = str(pack.get("id") or "").strip()
            if not pack_id:
                continue
            for item in pack.get("items") or []:
                if not isinstance(item, dict):
                    continue
                rel_file = str(item.get("file") or "").strip()
                if not rel_file:
                    continue
                sticker_id = str(item.get("id") or Path(rel_file).stem).strip()
                label = str(item.get("label") or sticker_id).strip()
                tag = str(item["tag"]).strip() if isinstance(item.get("tag"), str) and item["tag"].strip() else None
                keywords = str(item.get("keywords") or "").strip() if isinstance(item.get("keywords"), str) else ""
                entries.append(
                    StickerEntry(
                        pack=pack_id,
                        id=sticker_id,
                        file=rel_file,
                        label=label,
                        tag=tag,
                        keywords=keywords,
                    )
                )

        self._stickers = entries
        self._stickers_fetched_at = now
        self._stickers_loaded = True
        logger.debug("Cached %d stickers from %s", len(entries), url)
        return self._stickers

    def match_sticker(self, query: str) -> StickerEntry | None:
        cleaned = query.strip().lower()
        if not cleaned or not self._stickers:
            return None
        query_tokens = _tokenize(cleaned)
        best_entry: StickerEntry | None = None
        best_key = (0, 0)
        for entry in self._stickers:
            key = _score_sticker(entry, cleaned, query_tokens)
            if key > best_key:
                best_key = key
                best_entry = entry
        return best_entry

    def format_sticker_summary(self, *, max_items: int = 80) -> str:
        """Format cached sticker labels compactly for optional system prompt hints."""
        if not self._stickers:
            return ""
        labels: list[str] = []
        seen: set[str] = set()
        for entry in self._stickers:
            name = (entry.label or entry.id).strip()
            if not name or name in seen:
                continue
            seen.add(name)
            labels.append(name)
            if len(labels) >= max_items:
                break
        total = len(self._stickers)
        suffix = f" 等共 {total} 张" if len(labels) < total else f"（共 {total} 张）"
        return f"当前可用表情{suffix}：{'、'.join(labels)}"

    async def upload_file(
        self,
        session: aiohttp.ClientSession,
        local_path: Path,
        *,
        duration_ms: int | None = None,
    ) -> dict[str, Any]:
        if not local_path.is_absolute():
            raise ValueError("路径必须是绝对路径")
        if not local_path.exists():
            raise FileNotFoundError("文件不存在")
        if not local_path.is_file():
            raise ValueError("目标不是普通文件")

        file_size = local_path.stat().st_size
        if self.max_upload_bytes is not None and file_size > self.max_upload_bytes:
            raise ValueError(f"文件超出大小限制 ({file_size} bytes)")

        guessed_mime, _ = mimetypes.guess_type(local_path.name)
        content_type = guessed_mime or "application/octet-stream"

        data = aiohttp.FormData()
        with local_path.open("rb") as fh:
            payload_bytes = fh.read()
        data.add_field(
            "file",
            payload_bytes,
            filename=local_path.name,
            content_type=content_type,
        )
        if duration_ms is not None and duration_ms >= 0:
            data.add_field("duration_ms", str(int(duration_ms)))

        url = f"{self.server_url}/api/assets"
        async with session.post(url, data=data, headers=self.headers) as resp:
            if resp.status not in (200, 201):
                err_text = await resp.text()
                raise RuntimeError(f"上传失败 HTTP {resp.status}: {err_text[:120]}")
            result = await resp.json()
            if not isinstance(result, dict) or not result.get("asset_id"):
                raise RuntimeError("上传响应缺少 asset_id")
            return result

    async def _resolve_media_part(
        self,
        session: aiohttp.ClientSession,
        kind: str,
        raw_path: str,
    ) -> tuple[dict[str, Any] | None, str]:
        cleaned = _strip_matching_quotes(raw_path)
        label_map = {"image": "图片", "file": "文件", "voice": "语音"}
        label = label_map.get(kind, "文件")
        if not cleaned:
            return None, f"[{label}发送失败: 路径为空]"

        path = Path(cleaned)
        display_name = path.name or cleaned
        duration_ms = probe_wav_duration_ms(path) if kind == "voice" else None
        try:
            uploaded = await self.upload_file(session, path, duration_ms=duration_ms)
        except Exception as exc:
            logger.warning("Outbound %s upload failed for %s: %s", kind, cleaned, exc)
            return None, f"[{label}发送失败: {display_name}（{exc}）]"

        if kind == "voice":
            voice_part: dict[str, Any] = {
                "type": "voice",
                "asset_id": str(uploaded["asset_id"]),
                "stt_status": "disabled",
            }
            effective_dur = uploaded.get("duration_ms")
            if isinstance(effective_dur, int) and effective_dur >= 0:
                voice_part["duration_ms"] = effective_dur
            elif duration_ms is not None:
                voice_part["duration_ms"] = duration_ms
            return voice_part, ""

        return (
            {
                "type": kind,
                "asset_id": str(uploaded["asset_id"]),
                "name": str(uploaded.get("original_name") or display_name),
            },
            "",
        )

    async def parse_text_to_parts(
        self,
        session: aiohttp.ClientSession,
        text: str,
        *,
        allow_stickers: bool = True,
    ) -> list[dict[str, Any]]:
        """Parse reply text into ordered AgentChat `parts[]` with no empty text parts."""
        if not isinstance(text, str) or not text.strip():
            return []

        parts: list[dict[str, Any]] = []
        text_buf: list[str] = []

        def flush_text() -> None:
            if not text_buf:
                return
            combined = "".join(text_buf).strip()
            text_buf.clear()
            if combined:
                parts.append({"type": "text", "text": combined})

        # Split around code spans so syntax examples stay untouched.
        segments = _CODE_SPAN_RE.split(text)
        for idx, segment in enumerate(segments):
            if not segment:
                continue
            # Odd indices are matched code blocks / inline code spans.
            if idx % 2 == 1:
                text_buf.append(segment)
                continue

            cursor = 0
            for match in _DIRECTIVE_RE.finditer(segment):
                if match.start() > cursor:
                    text_buf.append(segment[cursor : match.start()])
                cursor = match.end()

                sticker_query = match.group(1)
                media_kind = match.group(2)
                media_path = match.group(3)

                if sticker_query is not None:
                    if not allow_stickers:
                        text_buf.append(match.group(0))
                        continue
                    await self.refresh_stickers(session)
                    entry = self.match_sticker(sticker_query)
                    if entry is not None:
                        flush_text()
                        parts.append(entry.to_part())
                    else:
                        text_buf.append(match.group(0))
                elif media_kind is not None and media_path is not None:
                    media_part, fallback_text = await self._resolve_media_part(session, media_kind, media_path)
                    if media_part is not None:
                        flush_text()
                        parts.append(media_part)
                    else:
                        text_buf.append(fallback_text)

            if cursor < len(segment):
                text_buf.append(segment[cursor:])

        flush_text()

        # Respect server-side per-message parts limit defensively.
        if len(parts) > MAX_PARTS_PER_MESSAGE:
            kept = parts[: MAX_PARTS_PER_MESSAGE - 1]
            tail_chunks: list[str] = []
            for extra in parts[MAX_PARTS_PER_MESSAGE - 1 :]:
                if extra["type"] == "text":
                    tail_chunks.append(extra["text"])
                elif extra["type"] == "sticker":
                    tail_chunks.append(f"[表情: {extra.get('label') or extra.get('id')}]")
                elif extra["type"] == "image":
                    tail_chunks.append(f"[图片: {extra.get('name') or extra.get('asset_id')}]")
                elif extra["type"] == "file":
                    tail_chunks.append(f"[文件: {extra.get('name') or extra.get('asset_id')}]")
                elif extra["type"] == "voice":
                    tail_chunks.append(f"[语音: {extra.get('asset_id')}]")
            tail_text = "\n".join(c for c in tail_chunks if c.strip()).strip()
            if tail_text:
                kept.append({"type": "text", "text": tail_text})
            parts = kept

        if not parts and text.strip():
            parts.append({"type": "text", "text": text.strip()})
        return parts
