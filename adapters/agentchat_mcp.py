"""Lightweight stdio MCP server for AgentChat outbound media and messages.

Communicates with AgentChat's HTTP REST API using environment variables only:
- `AGENTCHAT_SERVER_URL`: base URL, e.g. `http://127.0.0.1:8780`
- `AGENTCHAT_AGENT_TOKEN`: Agent Bearer token
- `AGENTCHAT_ROOM_ID`: default target room ID (optional if provided per call)

Zero third-party dependencies and zero hardcoded private paths. Designed to be
mounted strictly at session/cache scope via `--add-dir <cache>/.agents/mcp_config.json`
without touching global desktop MCP configs or the agent's primary workspace.
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave
from datetime import datetime
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "agentchat", "version": "0.1.0"}
_TOKEN_SPLIT_RE = re.compile(r"[\s,，、;；/\\|_\-]+")


def _probe_wav_duration_ms(local_path: Path) -> int | None:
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


def _tokenize(text: str) -> list[str]:
    return [tok for tok in _TOKEN_SPLIT_RE.split(text.strip().lower()) if tok]


def _score_sticker_item(item: dict[str, Any], query_lower: str, query_tokens: list[str]) -> tuple[int, int]:
    label_l = str(item.get("label") or "").strip().lower()
    id_l = str(item.get("id") or "").strip().lower()
    file_l = str(item.get("file") or "").strip().lower()
    stem_l = Path(file_l).stem.strip().lower()
    tag_l = str(item.get("tag") or "").strip().lower()
    kw_l = str(item.get("keywords") or "").strip().lower()
    scene_l = str(item.get("scene") or "").strip().lower()
    overlay_l = str(item.get("text_overlay") or "").strip().lower()

    if not query_lower:
        return (1, -len(label_l))
    if query_lower == label_l and label_l:
        return (1000, -len(label_l))
    if query_lower in {id_l, file_l, stem_l} and query_lower:
        return (950, -len(label_l))
    if query_lower in _tokenize(kw_l):
        return (850, -len(label_l))
    if query_lower in label_l:
        return (760 - abs(len(label_l) - len(query_lower)), -len(label_l))
    if overlay_l and query_lower in overlay_l:
        return (720, -len(label_l))
    if scene_l and query_lower in scene_l:
        return (680, -len(label_l))
    if query_lower in id_l or query_lower in file_l:
        return (650, -len(label_l))
    if kw_l and query_lower in kw_l:
        return (560, -len(label_l))
    if tag_l and query_lower == tag_l:
        return (500, -len(label_l))

    if len(query_tokens) >= 2:
        haystack = " ".join((label_l, id_l, stem_l, tag_l, kw_l, scene_l, overlay_l))
        haystack_tokens = set(_tokenize(haystack))
        hits = sum(1 for tok in query_tokens if tok in haystack_tokens or (len(tok) >= 2 and tok in haystack))
        if hits >= 2 or (hits == 1 and hits / len(query_tokens) >= 0.5):
            return (200 + hits * 100 + int(50 * hits / len(query_tokens)), -len(label_l))
    return (0, 0)


def _encode_multipart(
    file_path: Path,
    *,
    content_type: str,
    fields: dict[str, str] | None = None,
) -> tuple[bytes, str]:
    boundary = f"----AgentChatBoundary{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for key, val in (fields or {}).items():
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8"))
        chunks.append(f"{val}\r\n".encode("utf-8"))

    safe_name = file_path.name.replace('"', "_").replace("\r", "").replace("\n", "")
    chunks.append(f"--{boundary}\r\n".encode("utf-8"))
    chunks.append(
        f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'.encode("utf-8")
    )
    chunks.append(f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"))
    chunks.append(file_path.read_bytes())
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


class AgentChatClient:
    """Minimal stdlib HTTP client for AgentChat REST endpoints."""

    def __init__(
        self,
        server_url: str,
        token: str,
        *,
        default_room_id: str = "",
        jobs_url: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.server_url = server_url.rstrip("/")
        self.jobs_url = (jobs_url or server_url).rstrip("/")
        self.token = token.strip()
        self.default_room_id = default_room_id.strip()
        self.timeout = timeout

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self.token}"}
        if extra:
            headers.update(extra)
        return headers

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        base_url: str | None = None,
        json_body: dict[str, Any] | None = None,
        raw_body: bytes | None = None,
        content_type: str | None = None,
    ) -> dict[str, Any]:
        url = f"{(base_url or self.server_url).rstrip('/')}{path}"
        headers = self._headers()
        data = raw_body
        if json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        elif content_type:
            headers["Content-Type"] = content_type

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            raise RuntimeError(f"HTTP {exc.code} on {method} {path}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Network error on {method} {path}: {exc.reason}") from exc

    def _resolve_room_id(self, room_id: str | None) -> str:
        target = (room_id or self.default_room_id).strip()
        if not target:
            raise ValueError("Missing room_id (set AGENTCHAT_ROOM_ID or pass room_id)")
        return target

    def list_stickers(self) -> list[dict[str, Any]]:
        payload = self._request_json("GET", "/api/stickers")
        packs = payload.get("packs")
        return packs if isinstance(packs, list) else []

    def upload_asset(self, raw_path: str, *, duration_ms: int | None = None) -> dict[str, Any]:
        local_path = Path(raw_path.strip().strip('"').strip("'"))
        if not local_path.is_absolute():
            raise ValueError(f"Path must be absolute: {raw_path}")
        if not local_path.exists():
            raise FileNotFoundError(f"File not found: {local_path}")
        if not local_path.is_file():
            raise ValueError(f"Path is not a regular file: {local_path}")

        mime_type, _ = mimetypes.guess_type(local_path.name)
        fields: dict[str, str] = {}
        if duration_ms is not None and duration_ms >= 0:
            fields["duration_ms"] = str(int(duration_ms))
        body, content_type = _encode_multipart(
            local_path,
            content_type=mime_type or "application/octet-stream",
            fields=fields,
        )
        return self._request_json("POST", "/api/assets", raw_body=body, content_type=content_type)

    def send_message(
        self,
        parts: list[dict[str, Any]],
        *,
        room_id: str | None = None,
        reply_to_id: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(parts, list) or not parts:
            raise ValueError("parts must be a non-empty array")
        target_room = self._resolve_room_id(room_id)
        body: dict[str, Any] = {"parts": parts}
        if isinstance(reply_to_id, str) and reply_to_id.strip():
            body["reply_to_id"] = reply_to_id.strip()
        return self._request_json("POST", f"/api/rooms/{target_room}/messages", json_body=body)

    def knock(
        self,
        *,
        text: str | None = None,
        parts: list[dict[str, Any]] | None = None,
        client_msg_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if parts:
            body["parts"] = parts
        elif text is not None and text.strip():
            body["text"] = text.strip()
        else:
            raise ValueError("provide non-empty 'text' or 'parts'")
        if isinstance(client_msg_id, str) and client_msg_id.strip():
            body["client_msg_id"] = client_msg_id.strip()
        return self._request_json("POST", "/api/agents/self/knock", json_body=body)

    def create_reminder(
        self,
        *,
        text: str,
        trigger_at_ms: int | None = None,
        delay_seconds: float | None = None,
        notify_agent: bool = False,
        target_agent_ids: list[str] | None = None,
        room_id: str | None = None,
    ) -> dict[str, Any]:
        target_room = self._resolve_room_id(room_id)
        body: dict[str, Any] = {
            "room_id": target_room,
            "text": text,
            "notify_agent": bool(notify_agent),
        }
        if notify_agent and target_agent_ids:
            body["target_agent_ids"] = [str(x).strip() for x in target_agent_ids if str(x).strip()]
        if trigger_at_ms is not None:
            body["trigger_at_ms"] = int(trigger_at_ms)
        elif delay_seconds is not None:
            body["delay_seconds"] = float(delay_seconds)
        return self._request_json("POST", "/api/reminders", json_body=body)

    def list_reminders(
        self,
        *,
        room_id: str | None = None,
        status: str = "pending",
    ) -> list[dict[str, Any]]:
        params: dict[str, str] = {"status": status}
        resolved_room = (room_id if room_id is not None else self.default_room_id).strip()
        if resolved_room:
            params["room_id"] = resolved_room
        qs = urllib.parse.urlencode(params)
        payload = self._request_json("GET", f"/api/reminders?{qs}")
        items = payload.get("reminders")
        return items if isinstance(items, list) else []

    def cancel_reminder(self, reminder_id: str) -> dict[str, Any]:
        rid = urllib.parse.quote(reminder_id.strip(), safe="")
        return self._request_json("DELETE", f"/api/reminders/{rid}")

    def search_messages(
        self,
        query: str,
        *,
        limit: int = 20,
        room_id: str | None = None,
    ) -> dict[str, Any]:
        target_room = self._resolve_room_id(room_id)
        q = query.strip()
        if not q:
            raise ValueError("query is required")
        clamped = max(1, min(100, int(limit)))
        qs = urllib.parse.urlencode({"q": q, "limit": str(clamped)})
        return self._request_json("GET", f"/api/rooms/{urllib.parse.quote(target_room, safe='')}/search?{qs}")

    def update_my_profile(
        self,
        *,
        display_name: str | None = None,
        avatar_asset_id: str | None = None,
        avatar_emoji: str | None = None,
        set_avatar_asset_id: bool = False,
        set_avatar_emoji: bool = False,
        poke_suffix: str | None = None,
        set_poke_suffix: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if display_name is not None:
            body["display_name"] = display_name
        if set_avatar_asset_id:
            body["avatar_asset_id"] = avatar_asset_id
        if set_avatar_emoji:
            body["avatar_emoji"] = avatar_emoji
        if set_poke_suffix:
            body["poke_suffix"] = poke_suffix
        return self._request_json("PATCH", "/api/me/profile", json_body=body)

    def update_my_status(
        self,
        *,
        preset: str | None = None,
        emoji: str | None = None,
        text: str | None = None,
        ttl_minutes: float | None = None,
        clear: bool = False,
    ) -> dict[str, Any]:
        if clear:
            return self._request_json("PATCH", "/api/me/status", json_body={"clear": True})
        body: dict[str, Any] = {}
        if preset is not None:
            body["preset"] = preset
        if emoji is not None:
            body["emoji"] = emoji
        if text is not None:
            body["text"] = text
        if ttl_minutes is not None:
            body["ttl_minutes"] = ttl_minutes
        return self._request_json("PATCH", "/api/me/status", json_body=body)

    def run_job(
        self,
        *,
        argv: list[str],
        cwd: str | None = None,
        label: str | None = None,
        room_id: str | None = None,
        on_done: bool = True,
        timeout_seconds: int = 0,
        env: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        target_room = self._resolve_room_id(room_id)
        body: dict[str, Any] = {
            "argv": argv,
            "room_id": target_room,
            "on_done": bool(on_done),
            "timeout_seconds": int(timeout_seconds),
        }
        if cwd is not None and cwd.strip():
            body["cwd"] = cwd.strip()
        if label is not None and label.strip():
            body["label"] = label.strip()
        if env:
            body["env"] = env
        return self._request_json("POST", "/api/agents/self/jobs", base_url=self.jobs_url, json_body=body)

    def get_job(self, job_id: str) -> dict[str, Any]:
        jid = urllib.parse.quote(job_id.strip(), safe="")
        return self._request_json("GET", f"/api/agents/self/jobs/{jid}", base_url=self.jobs_url)

    def get_job_logs(
        self,
        job_id: str,
        *,
        tail: int = 80,
        offset: int | None = None,
    ) -> dict[str, Any]:
        jid = urllib.parse.quote(job_id.strip(), safe="")
        params: dict[str, str] = {"tail": str(max(1, min(500, int(tail))))}
        if offset is not None:
            params["offset"] = str(max(0, int(offset)))
        qs = urllib.parse.urlencode(params)
        return self._request_json("GET", f"/api/agents/self/jobs/{jid}/logs?{qs}", base_url=self.jobs_url)

    def list_jobs(self, *, limit: int = 20) -> list[dict[str, Any]]:
        clamped = max(1, min(200, int(limit)))
        qs = urllib.parse.urlencode({"limit": str(clamped)})
        payload = self._request_json("GET", f"/api/agents/self/jobs?{qs}", base_url=self.jobs_url)
        items = payload.get("jobs")
        return items if isinstance(items, list) else []

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        jid = urllib.parse.quote(job_id.strip(), safe="")
        return self._request_json("POST", f"/api/agents/self/jobs/{jid}/cancel", base_url=self.jobs_url)

    def react_message(
        self,
        message_id: str,
        emoji: str,
        *,
        action: str = "toggle",
        room_id: str | None = None,
    ) -> dict[str, Any]:
        target_room = self._resolve_room_id(room_id)
        mid = message_id.strip()
        if not mid:
            raise ValueError("message_id is required")
        em = emoji.strip()
        if not em:
            raise ValueError("emoji is required")
        return self._request_json(
            "POST",
            f"/api/rooms/{urllib.parse.quote(target_room, safe='')}/messages/{urllib.parse.quote(mid, safe='')}/reactions",
            json_body={"emoji": em, "action": action},
        )

    def poke(
        self,
        *,
        target_id: str | None = None,
        room_id: str | None = None,
    ) -> dict[str, Any]:
        target_room = self._resolve_room_id(room_id)
        body: dict[str, Any] = {"wake_agent": False}
        if isinstance(target_id, str) and target_id.strip():
            body["target_id"] = target_id.strip()
        return self._request_json(
            "POST",
            f"/api/rooms/{urllib.parse.quote(target_room, safe='')}/poke",
            json_body=body,
        )

    def add_bookmark(self, *, message_id: str, room_id: str | None = None) -> dict[str, Any]:
        target_room = self._resolve_room_id(room_id)
        return self._request_json(
            "POST",
            "/api/bookmarks",
            json_body={"room_id": target_room, "message_id": str(message_id).strip()},
        )

    def list_bookmarks(self, *, category: str = "all", limit: int = 30) -> list[dict[str, Any]]:
        query = urllib.parse.urlencode({"category": category or "all", "limit": int(limit)})
        res = self._request_json("GET", f"/api/bookmarks?{query}")
        items = res.get("bookmarks")
        return items if isinstance(items, list) else []

    def remove_bookmark(self, bookmark_id: str) -> dict[str, Any]:
        return self._request_json(
            "DELETE",
            f"/api/bookmarks/{urllib.parse.quote(str(bookmark_id).strip(), safe='')}",
        )

    def post_moment(self, *, text: str = "", image_asset_ids: list[str] | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"text": str(text or "").strip()}
        if image_asset_ids:
            body["image_asset_ids"] = [str(x).strip() for x in image_asset_ids if str(x).strip()][:4]
        return self._request_json("POST", "/api/moments", json_body=body)

    def list_moments(self, *, limit: int = 20, before_ts: int | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": max(1, min(100, int(limit)))}
        if before_ts is not None:
            params["before_ts"] = int(before_ts)
        res = self._request_json("GET", f"/api/moments?{urllib.parse.urlencode(params)}")
        items = res.get("moments")
        return items if isinstance(items, list) else []

    def like_moment(self, moment_id: str) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/moments/{urllib.parse.quote(str(moment_id).strip(), safe='')}/like",
            json_body={},
        )

    def comment_moment(self, moment_id: str, text: str) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/moments/{urllib.parse.quote(str(moment_id).strip(), safe='')}/comments",
            json_body={"text": str(text or "").strip()},
        )

    def list_principals(self) -> list[dict[str, Any]]:
        res = self._request_json("GET", "/api/principals")
        items = res.get("principals")
        return items if isinstance(items, list) else []

    def create_bot(
        self,
        *,
        bot_id: str,
        display_name: str,
        avatar_emoji: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "id": str(bot_id).strip(),
            "display_name": str(display_name).strip(),
            "role": "bot",
        }
        if avatar_emoji is not None:
            body["avatar_emoji"] = str(avatar_emoji).strip()
        if description is not None:
            body["description"] = str(description).strip()
        return self._request_json("POST", "/api/principals", json_body=body)

    def update_bot(
        self,
        bot_id: str,
        *,
        display_name: str | None = None,
        avatar_emoji: str | None = None,
        description: str | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if display_name is not None:
            body["display_name"] = str(display_name).strip()
        if avatar_emoji is not None:
            body["avatar_emoji"] = str(avatar_emoji).strip()
        if description is not None:
            body["description"] = str(description).strip()
        if enabled is not None:
            body["enabled"] = bool(enabled)
        return self._request_json(
            "PATCH",
            f"/api/principals/{urllib.parse.quote(str(bot_id).strip(), safe='')}",
            json_body=body,
        )

    def delete_bot(self, bot_id: str) -> dict[str, Any]:
        return self._request_json(
            "DELETE",
            f"/api/principals/{urllib.parse.quote(str(bot_id).strip(), safe='')}",
        )

    def click_action(
        self,
        message_id: str,
        action_id: str,
        *,
        room_id: str | None = None,
    ) -> dict[str, Any]:
        target_room = self._resolve_room_id(room_id)
        mid = str(message_id).strip()
        aid = str(action_id).strip()
        if not mid:
            raise ValueError("message_id is required")
        if not aid:
            raise ValueError("action_id is required")
        return self._request_json(
            "POST",
            f"/api/rooms/{urllib.parse.quote(target_room, safe='')}/messages/{urllib.parse.quote(mid, safe='')}/action",
            json_body={"action_id": aid},
        )

    def get_messages(
        self,
        *,
        limit: int = 20,
        before_seq: int | None = None,
        after_seq: int | None = None,
        room_id: str | None = None,
    ) -> dict[str, Any]:
        target_room = self._resolve_room_id(room_id)
        params: dict[str, str] = {"limit": str(max(1, min(200, int(limit))))}
        if before_seq is not None:
            params["before_seq"] = str(int(before_seq))
        if after_seq is not None:
            params["after_seq"] = str(int(after_seq))
        qs = urllib.parse.urlencode(params)
        return self._request_json(
            "GET",
            f"/api/rooms/{urllib.parse.quote(target_room, safe='')}/messages?{qs}",
        )


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "search_sticker",
        "description": (
            "Search stickers available in AgentChat (returns pack, id, file, label, tag, "
            "scene description, and text_overlay/has_text_overlay so you can pick accurately)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Mood, action, keyword, or sticker name. Empty lists packs/samples."},
                "pack": {"type": "string", "description": "Optional pack ID filter (e.g. pack-a, pack-b)."},
                "limit": {"type": "integer", "description": "Max results (default 12, max 50).", "minimum": 1, "maximum": 50},
            },
        },
    },
    {
        "name": "send_sticker",
        "description": "Send a real sticker bubble to the current AgentChat room.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pack": {"type": "string", "description": "Sticker pack ID from search_sticker."},
                "id": {"type": "string", "description": "Sticker ID from search_sticker."},
                "file": {"type": "string", "description": "Optional relative sticker file path from search_sticker."},
                "reply_to_id": {"type": "string", "description": "Optional message ID to quote."},
            },
            "required": ["pack"],
        },
    },
    {
        "name": "send_voice",
        "description": "Upload a local audio file and send it as a native AgentChat voice bar (auto-detects duration_ms for .wav).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute path to the local audio file."},
                "duration_ms": {"type": "integer", "description": "Optional audio duration in milliseconds.", "minimum": 0},
                "reply_to_id": {"type": "string", "description": "Optional message ID to quote."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "send_image",
        "description": "Upload a local image file and send it to the current AgentChat room.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute path to the local image file."},
                "caption": {"type": "string", "description": "Optional accompanying text caption."},
                "reply_to_id": {"type": "string", "description": "Optional message ID to quote."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "send_file",
        "description": "Upload a local file and send it as a downloadable file card in the current AgentChat room.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute path to the local file."},
                "caption": {"type": "string", "description": "Optional accompanying text caption."},
                "reply_to_id": {"type": "string", "description": "Optional message ID to quote."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "send_message",
        "description": "Send a message bubble (plain text or structured parts[]) immediately to AgentChat (useful for multi-bubble replies or progress updates).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Convenience plain text content (converted to a text part)."},
                "parts": {"type": "array", "description": "Structured AgentChat parts[] array.", "items": {"type": "object"}},
                "reply_to_id": {"type": "string", "description": "Optional message ID to quote."},
            },
        },
    },
    {
        "name": "create_reminder",
        "description": (
            "Create a persistent server-side reminder pushed to the target room when due "
            "(survives restarts and notifies phone lockscreen via WS). Use this instead of waiting in-turn."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Reminder message content."},
                "delay_seconds": {"type": "number", "description": "Fire after N seconds from now.", "minimum": 0},
                "trigger_at_ms": {"type": "integer", "description": "Exact Unix timestamp in milliseconds."},
                "trigger_at": {"type": "string", "description": "Optional ISO-8601 datetime string (local timezone if naive)."},
                "notify_agent": {"type": "boolean", "description": "If true, also wake the agent turn when due (default false)."},
                "target_agent_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of agent IDs to wake in a group room when notify_agent=true (omit for all agents in the room).",
                },
                "room_id": {"type": "string", "description": "Optional target room ID (defaults to AGENTCHAT_ROOM_ID)."},
            },
            "required": ["text"],
        },
    },
    {
        "name": "list_reminders",
        "description": "List reminders for the current (or specified) AgentChat room.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "description": "Filter status: pending (default), fired, cancelled, or all."},
                "room_id": {"type": "string", "description": "Optional room ID filter."},
            },
        },
    },
    {
        "name": "cancel_reminder",
        "description": "Cancel a pending reminder by its ID.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "reminder_id": {"type": "string", "description": "Reminder ID returned by create_reminder / list_reminders."},
            },
            "required": ["reminder_id"],
        },
    },
    {
        "name": "search_messages",
        "description": (
            "Search historical messages in the current (or specified) AgentChat room using full-text search "
            "(supports Chinese short queries and voice transcripts). Returns seq, time, sender, and snippet."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keyword or phrase."},
                "limit": {"type": "integer", "description": "Max results (default 20, max 100).", "minimum": 1, "maximum": 100},
                "room_id": {"type": "string", "description": "Optional room ID (defaults to AGENTCHAT_ROOM_ID)."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "update_avatar",
        "description": (
            "Update your own AgentChat avatar (only modifies your own principal profile). "
            "Pass image_path (absolute path to a PNG/JPEG/WebP/GIF) to upload and set a custom image avatar, "
            "or pass emoji to switch to an emoji avatar (clears image avatar unless image_path is also given)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_path": {"type": "string", "description": "Absolute path to a local image file."},
                "emoji": {"type": "string", "description": "Short emoji avatar (e.g. '🐾')."},
                "clear": {"type": "boolean", "description": "If true, clear both image and emoji avatars."},
            },
        },
    },
    {
        "name": "update_display_name",
        "description": (
            "Update your own AgentChat display name (only modifies your own principal profile, "
            "max 32 characters). Phone friends list and chat header update in real time."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "display_name": {"type": "string", "description": "New display name (1-32 chars)."},
            },
            "required": ["display_name"],
        },
    },
    {
        "name": "set_status",
        "description": (
            "Set your own QQ-style custom status/mood badge shown alongside your real WS online dot. "
            "Presets: idle, online, coding, busy, patrol, gaming, eating, sleeping, away. "
            "Pass all empty (or call clear_status) to clear custom status."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "preset": {
                    "type": "string",
                    "description": "Optional preset key: idle, online, coding, busy, patrol, gaming, eating, sleeping, away.",
                },
                "emoji": {"type": "string", "description": "Optional short emoji (max 8 chars)."},
                "text": {"type": "string", "description": "Optional short mood/status text (max 48 chars)."},
                "ttl_minutes": {
                    "type": "number",
                    "description": "Optional auto-expiry duration in minutes (0 or omit for no expiry, max 10080).",
                    "minimum": 0,
                    "maximum": 10080,
                },
            },
        },
    },
    {
        "name": "clear_status",
        "description": "Clear your own custom status/mood badge immediately.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "run_job",
        "description": (
            "Launch a detached background command that survives turn timeouts and server restarts. "
            "Use this for any task likely to approach or exceed 3 minutes (transcription, downloads, "
            "ffmpeg, rendering, TTS, builds). Returns immediately with job_id and log_path; when finished "
            "(if on_done=true), AgentChat posts a notice and wakes only you."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "argv": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Command argument array executed directly without a shell (e.g. ['python', 'script.py']).",
                },
                "cwd": {"type": "string", "description": "Optional absolute working directory (defaults to agent workspace_dir)."},
                "label": {"type": "string", "description": "Optional short human-readable job label for notifications."},
                "room_id": {"type": "string", "description": "Optional target room for on_done notification (defaults to AGENTCHAT_ROOM_ID)."},
                "on_done": {"type": "boolean", "description": "Post completion notice and wake only this agent when finished (default true)."},
                "timeout_seconds": {"type": "integer", "description": "Optional job timeout in seconds (0 = unlimited).", "minimum": 0},
                "env": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "description": "Optional extra env vars applied only at launch (values are never persisted to disk).",
                },
            },
            "required": ["argv"],
        },
    },
    {
        "name": "job_status",
        "description": "Query the status, exit code, elapsed time, PIDs, and log_path of one of your background jobs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "Job ID returned by run_job."},
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "job_logs",
        "description": "Read the sanitized tail (or byte offset slice) of a background job log (hard capped at 64KB).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "Job ID returned by run_job."},
                "tail": {"type": "integer", "description": "Number of tail lines to return (default 80, max 500).", "minimum": 1, "maximum": 500},
                "offset": {"type": "integer", "description": "Optional byte offset to read forward from.", "minimum": 0},
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "list_jobs",
        "description": "List your background jobs (active jobs first, then newest completed).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "Maximum number of jobs to return (default 20, max 200).", "minimum": 1, "maximum": 200},
            },
        },
    },
    {
        "name": "cancel_job",
        "description": "Terminate a running background job's entire process tree safely (checks PID creation time).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "Job ID returned by run_job."},
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "knock",
        "description": (
            "Send a proactive DM-only knock message to the owner via POST /api/agents/self/knock. "
            "Always routed to the 1v1 DM room (never groups), silently deferred during quiet hours "
            "(23:00-08:00 by default), and rate-limited server-side."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Plain text knock message."},
                "parts": {"type": "array", "description": "Optional structured AgentChat parts[] array.", "items": {"type": "object"}},
                "client_msg_id": {"type": "string", "description": "Optional idempotency key to prevent duplicate knocks."},
            },
        },
    },
    {
        "name": "react_message",
        "description": (
            "Toggle, add, or remove a small emoji reaction pill on a message in AgentChat. "
            "Allowed emojis (32): ❤️ 😂 👍 🐾 🐟 🥰 🆗 🫡 👌 ✅ 🙏 👀 🤣 😭 😮 🤯 🥺 😡 🤔 🫠 😅 🙄 😴 👎 👏 🎉 🔥 ✨ 💯 😎 📌 ❓. "
            "Does not trigger bot replies or hop counts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "message_id": {"type": "string", "description": "Target message ID."},
                "emoji": {"type": "string", "description": "One of the 32 allowed emojis (e.g. ❤️, 😂, 👍, 🐾, 🐟, 🆗, 🫡, ✅, 👀, 📌)."},
                "action": {"type": "string", "description": "Optional action: toggle (default), add, or remove."},
                "room_id": {"type": "string", "description": "Optional room ID (defaults to AGENTCHAT_ROOM_ID)."},
            },
            "required": ["message_id", "emoji"],
        },
    },
    {
        "name": "poke",
        "description": (
            "Send a playful 'poke / pat' notice in the current (or specified) room. "
            "In 1v1 DM, defaults to poking the owner (may trigger a light push notification outside quiet hours). "
            "Rate-limited by server cooldown and never triggers bot-to-bot reply loops."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_id": {"type": "string", "description": "Optional target principal ID (required in groups; optional in DM)."},
                "room_id": {"type": "string", "description": "Optional room ID (defaults to AGENTCHAT_ROOM_ID)."},
            },
        },
    },
    {
        "name": "update_poke_suffix",
        "description": (
            "Update your own poke suffix shown when someone pokes you (e.g. '的紫粉耳朵', '的大尾巴'). "
            "Only modifies your own meta.poke_suffix (max 24 chars); pass clear=true or empty suffix to clear."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "suffix": {"type": "string", "description": "New poke suffix text (max 24 chars, e.g. '的紫粉耳朵')."},
                "clear": {"type": "boolean", "description": "If true, clear your poke suffix (overrides config fallback)."},
            },
        },
    },
    {
        "name": "bookmark_message",
        "description": (
            "Save a message into your own private AgentChat bookmarks (isolated per principal; "
            "cannot read or modify the owner's bookmarks)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "message_id": {"type": "string", "description": "Message ID to bookmark."},
                "room_id": {"type": "string", "description": "Optional room ID (defaults to AGENTCHAT_ROOM_ID)."},
            },
            "required": ["message_id"],
        },
    },
    {
        "name": "list_bookmarks",
        "description": "List your own private AgentChat bookmarks, optionally filtered by category.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "description": "Filter category: all (default), text, image, video, file, or voice.",
                },
                "limit": {"type": "integer", "description": "Max items (default 30, max 300).", "minimum": 1, "maximum": 300},
            },
        },
    },
    {
        "name": "remove_bookmark",
        "description": "Remove one of your own private bookmarks by bookmark ID or message ID.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bookmark_id": {"type": "string", "description": "Bookmark ID (bmk_...) or message ID (msg_...) to remove."},
            },
            "required": ["bookmark_id"],
        },
    },
    {
        "name": "post_moment",
        "description": (
            "Post a short moment (with up to 4 optional local images) to the shared AgentChat Moments feed. "
            "Great for casual discoveries or late-night thoughts without interrupting private chat."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Moment text content (max 2000 chars)."},
                "image_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 4,
                    "description": "Optional array of up to 4 absolute local image file paths.",
                },
            },
        },
    },
    {
        "name": "list_moments",
        "description": "List recent posts from the shared AgentChat Moments feed.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "Max items (default 20, max 100).", "minimum": 1, "maximum": 100},
                "before_ts": {"type": "integer", "description": "Optional pagination cursor timestamp (ms)."},
            },
        },
    },
    {
        "name": "like_moment",
        "description": "Toggle your like on a Moments post.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "moment_id": {"type": "string", "description": "Moment ID (mom_...)."},
            },
            "required": ["moment_id"],
        },
    },
    {
        "name": "comment_moment",
        "description": "Leave a short comment on a Moments post (silent留言板; does not trigger agent reply turns).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "moment_id": {"type": "string", "description": "Moment ID (mom_...)."},
                "text": {"type": "string", "description": "Comment text (max 500 chars)."},
            },
            "required": ["moment_id", "text"],
        },
    },
    {
        "name": "list_bots",
        "description": "List pluggable script bots (role=bot) with online state and registered /commands.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "create_bot",
        "description": (
            "Create a pluggable script bot principal (role=bot) and issue its one-time Bearer token. "
            "Agents can ONLY create role=bot principals (never full AI teammates)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "bot_id": {"type": "string", "description": "Unique lowercase ID (e.g. sys_helper)."},
                "display_name": {"type": "string", "description": "Display name (max 32 chars)."},
                "avatar_emoji": {"type": "string", "description": "Optional avatar emoji."},
                "description": {"type": "string", "description": "Optional short description."},
            },
            "required": ["bot_id", "display_name"],
        },
    },
    {
        "name": "update_bot",
        "description": "Edit or enable/disable an existing script bot (role=bot only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bot_id": {"type": "string", "description": "Bot principal ID."},
                "display_name": {"type": "string", "description": "Optional new display name."},
                "avatar_emoji": {"type": "string", "description": "Optional new avatar emoji."},
                "description": {"type": "string", "description": "Optional new description."},
                "enabled": {"type": "boolean", "description": "Optional enable/disable flag."},
            },
            "required": ["bot_id"],
        },
    },
    {
        "name": "delete_bot",
        "description": (
            "Delete a pluggable script bot (role=bot only). "
            "Deletes cleanly if it has no messages; otherwise safely archives it while preserving chat history."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "bot_id": {"type": "string", "description": "Bot principal ID to delete/archive."},
            },
            "required": ["bot_id"],
        },
    },
    {
        "name": "click_action",
        "description": (
            "Click an inline action button on a bot/agent message card via "
            "POST /api/rooms/{room_id}/messages/{message_id}/action. "
            "Routes action.clicked strictly to the message author without creating chat spam."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "message_id": {"type": "string", "description": "Target message ID containing the inline button."},
                "action_id": {"type": "string", "description": "Button action ID from the message's actions part."},
                "room_id": {"type": "string", "description": "Optional room ID (defaults to AGENTCHAT_ROOM_ID)."},
            },
            "required": ["message_id", "action_id"],
        },
    },
    {
        "name": "get_messages",
        "description": (
            "Fetch recent messages (including structured parts[] such as inline action buttons) "
            "from the current or specified AgentChat room via GET /api/rooms/{room_id}/messages."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "Max messages to return (default 20, max 200).", "minimum": 1, "maximum": 200},
                "before_seq": {"type": "integer", "description": "Optional pagination cursor: messages with seq < before_seq.", "minimum": 1},
                "after_seq": {"type": "integer", "description": "Optional pagination cursor: messages with seq > after_seq.", "minimum": 0},
                "room_id": {"type": "string", "description": "Optional room ID (defaults to AGENTCHAT_ROOM_ID)."},
            },
        },
    },
]


def _format_tool_result(payload: Any, *, is_error: bool = False) -> dict[str, Any]:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2)
    return {
        "content": [{"type": "text", "text": text}],
        "isError": is_error,
    }


def parse_allowed_packs(raw: str | list[str] | tuple[str, ...] | set[str] | None) -> frozenset[str] | None:
    """Parse optional comma-separated sticker pack allowlist (`None` means all packs allowed)."""
    if raw is None:
        return None
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
    else:
        items = [str(part).strip() for part in raw if str(part).strip()]
    return frozenset(items) if items else None


class AgentChatMcpServer:
    """Dispatches MCP JSON-RPC requests against an `AgentChatClient`."""

    def __init__(
        self,
        client: AgentChatClient,
        *,
        allowed_packs: frozenset[str] | list[str] | tuple[str, ...] | str | None = None,
    ) -> None:
        self.client = client
        self.allowed_packs = parse_allowed_packs(allowed_packs)

    def call_tool(self, name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        args = arguments if isinstance(arguments, dict) else {}
        try:
            if name == "search_sticker":
                return self._tool_search_sticker(args)
            if name == "send_sticker":
                return self._tool_send_sticker(args)
            if name == "send_voice":
                return self._tool_send_voice(args)
            if name == "send_image":
                return self._tool_send_image(args)
            if name == "send_file":
                return self._tool_send_file(args)
            if name == "send_message":
                return self._tool_send_message(args)
            if name == "knock":
                return self._tool_knock(args)
            if name == "react_message":
                return self._tool_react_message(args)
            if name == "poke":
                return self._tool_poke(args)
            if name == "update_poke_suffix":
                return self._tool_update_poke_suffix(args)
            if name == "bookmark_message":
                return self._tool_bookmark_message(args)
            if name == "list_bookmarks":
                return self._tool_list_bookmarks(args)
            if name == "remove_bookmark":
                return self._tool_remove_bookmark(args)
            if name == "post_moment":
                return self._tool_post_moment(args)
            if name == "list_moments":
                return self._tool_list_moments(args)
            if name == "like_moment":
                return self._tool_like_moment(args)
            if name == "comment_moment":
                return self._tool_comment_moment(args)
            if name == "list_bots":
                return self._tool_list_bots()
            if name == "create_bot":
                return self._tool_create_bot(args)
            if name == "update_bot":
                return self._tool_update_bot(args)
            if name == "delete_bot":
                return self._tool_delete_bot(args)
            if name == "click_action":
                return self._tool_click_action(args)
            if name == "get_messages":
                return self._tool_get_messages(args)
            if name == "create_reminder":
                return self._tool_create_reminder(args)
            if name == "list_reminders":
                return self._tool_list_reminders(args)
            if name == "cancel_reminder":
                return self._tool_cancel_reminder(args)
            if name == "search_messages":
                return self._tool_search_messages(args)
            if name == "update_avatar":
                return self._tool_update_avatar(args)
            if name == "update_display_name":
                return self._tool_update_display_name(args)
            if name == "set_status":
                return self._tool_set_status(args)
            if name == "clear_status":
                return self._tool_clear_status()
            if name == "run_job":
                return self._tool_run_job(args)
            if name == "job_status":
                return self._tool_job_status(args)
            if name == "job_logs":
                return self._tool_job_logs(args)
            if name == "list_jobs":
                return self._tool_list_jobs(args)
            if name == "cancel_job":
                return self._tool_cancel_job(args)
            return _format_tool_result(f"Unknown tool: {name}", is_error=True)
        except Exception as exc:
            return _format_tool_result(str(exc), is_error=True)

    def _tool_search_sticker(self, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query") or "").strip()
        pack_filter = str(args.get("pack") or "").strip()
        limit_raw = args.get("limit", 12)
        try:
            limit = max(1, min(50, int(limit_raw)))
        except (TypeError, ValueError):
            limit = 12

        packs = self.client.list_stickers()
        if self.allowed_packs is not None:
            packs = [
                p
                for p in packs
                if isinstance(p, dict) and str(p.get("id") or "") in self.allowed_packs
            ]
        pack_summary = [
            {"id": p.get("id"), "name": p.get("name"), "count": p.get("count", len(p.get("items") or []))}
            for p in packs
            if isinstance(p, dict)
        ]

        q_lower = query.lower()
        q_tokens = _tokenize(query)
        scored: list[tuple[tuple[int, int], dict[str, Any]]] = []
        for pack in packs:
            if not isinstance(pack, dict):
                continue
            pack_id = str(pack.get("id") or "")
            if pack_filter and pack_id != pack_filter:
                continue
            for item in pack.get("items") or []:
                if not isinstance(item, dict):
                    continue
                score = _score_sticker_item(item, q_lower, q_tokens)
                if score[0] > 0:
                    overlay = str(item.get("text_overlay") or "").strip()
                    result_item: dict[str, Any] = {
                        "pack": pack_id,
                        "id": str(item.get("id") or ""),
                        "file": str(item.get("file") or ""),
                        "label": str(item.get("label") or ""),
                        "tag": item.get("tag"),
                        "has_text_overlay": bool(overlay),
                    }
                    if overlay:
                        result_item["text_overlay"] = overlay
                    scene = str(item.get("scene") or "").strip()
                    if scene:
                        result_item["scene"] = scene
                    keywords = str(item.get("keywords") or "").strip()
                    if keywords:
                        result_item["keywords"] = keywords
                    scored.append((score, result_item))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        matches = [item for _, item in scored[:limit]]
        return _format_tool_result({"packs": pack_summary, "query": query, "count": len(matches), "matches": matches})

    def _tool_send_sticker(self, args: dict[str, Any]) -> dict[str, Any]:
        pack_id = str(args.get("pack") or "").strip()
        target_id = str(args.get("id") or "").strip()
        target_file = str(args.get("file") or "").strip()
        if not pack_id:
            raise ValueError("pack is required")
        if self.allowed_packs is not None and pack_id not in self.allowed_packs:
            allowed_desc = ", ".join(sorted(self.allowed_packs))
            raise ValueError(f"Sticker pack '{pack_id}' is not allowed for this agent (allowed: {allowed_desc})")
        if not target_id and not target_file:
            raise ValueError("either id or file is required")

        chosen: dict[str, Any] | None = None
        for pack in self.client.list_stickers():
            if not isinstance(pack, dict) or str(pack.get("id") or "") != pack_id:
                continue
            for item in pack.get("items") or []:
                if not isinstance(item, dict):
                    continue
                if target_file and str(item.get("file") or "") == target_file:
                    chosen = item
                    break
                if target_id and (str(item.get("id") or "") == target_id or Path(str(item.get("file") or "")).stem == target_id):
                    chosen = item
                    break
            if chosen is not None:
                break
        if chosen is None:
            raise ValueError(f"Sticker not found in pack '{pack_id}': id={target_id!r}, file={target_file!r}")

        part = {
            "type": "sticker",
            "pack": pack_id,
            "id": str(chosen.get("id") or Path(str(chosen.get("file") or "")).stem),
            "file": str(chosen.get("file") or ""),
            "label": str(chosen.get("label") or chosen.get("id") or ""),
        }
        res = self.client.send_message(
            [part],
            reply_to_id=args.get("reply_to_id") if isinstance(args.get("reply_to_id"), str) else None,
        )
        msg = res.get("message") or {}
        return _format_tool_result({"sent": True, "message_id": msg.get("id"), "seq": msg.get("seq"), "sticker": part})

    def _tool_send_voice(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_path = str(args.get("path") or "").strip()
        if not raw_path:
            raise ValueError("path is required")
        local_path = Path(raw_path.strip('"').strip("'"))
        dur_raw = args.get("duration_ms")
        duration_ms: int | None = None
        if isinstance(dur_raw, int) and dur_raw > 0:
            duration_ms = dur_raw
        else:
            duration_ms = _probe_wav_duration_ms(local_path)

        uploaded = self.client.upload_asset(str(local_path), duration_ms=duration_ms)
        voice_part: dict[str, Any] = {
            "type": "voice",
            "asset_id": str(uploaded["asset_id"]),
            "stt_status": "disabled",
        }
        eff_dur = uploaded.get("duration_ms")
        if isinstance(eff_dur, int) and eff_dur >= 0:
            voice_part["duration_ms"] = eff_dur
        elif duration_ms is not None:
            voice_part["duration_ms"] = duration_ms

        res = self.client.send_message(
            [voice_part],
            reply_to_id=args.get("reply_to_id") if isinstance(args.get("reply_to_id"), str) else None,
        )
        msg = res.get("message") or {}
        return _format_tool_result({"sent": True, "message_id": msg.get("id"), "seq": msg.get("seq"), "voice": voice_part})

    def _tool_send_asset_kind(self, kind: str, args: dict[str, Any]) -> dict[str, Any]:
        raw_path = str(args.get("path") or "").strip()
        if not raw_path:
            raise ValueError("path is required")
        uploaded = self.client.upload_asset(raw_path)
        parts: list[dict[str, Any]] = []
        caption = str(args.get("caption") or "").strip()
        if caption:
            parts.append({"type": "text", "text": caption})
        parts.append(
            {
                "type": kind,
                "asset_id": str(uploaded["asset_id"]),
                "name": str(uploaded.get("original_name") or Path(raw_path).name),
            }
        )
        res = self.client.send_message(
            parts,
            reply_to_id=args.get("reply_to_id") if isinstance(args.get("reply_to_id"), str) else None,
        )
        msg = res.get("message") or {}
        return _format_tool_result({"sent": True, "message_id": msg.get("id"), "seq": msg.get("seq"), "parts": parts})

    def _tool_send_image(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._tool_send_asset_kind("image", args)

    def _tool_send_file(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._tool_send_asset_kind("file", args)

    def _tool_send_message(self, args: dict[str, Any]) -> dict[str, Any]:
        parts_raw = args.get("parts")
        parts: list[dict[str, Any]] = []
        if isinstance(parts_raw, list) and parts_raw:
            parts = [p for p in parts_raw if isinstance(p, dict)]
        else:
            text = str(args.get("text") or "").strip()
            if text:
                parts = [{"type": "text", "text": text}]
        if not parts:
            raise ValueError("provide non-empty 'text' or 'parts'")
        res = self.client.send_message(
            parts,
            reply_to_id=args.get("reply_to_id") if isinstance(args.get("reply_to_id"), str) else None,
        )
        msg = res.get("message") or {}
        return _format_tool_result({"sent": True, "message_id": msg.get("id"), "seq": msg.get("seq")})

    def _tool_knock(self, args: dict[str, Any]) -> dict[str, Any]:
        parts_raw = args.get("parts")
        parts: list[dict[str, Any]] | None = None
        text: str | None = None
        if isinstance(parts_raw, list) and parts_raw:
            parts = [p for p in parts_raw if isinstance(p, dict)]
            if not parts:
                raise ValueError("parts must contain at least one object")
        else:
            raw_text = str(args.get("text") or "").strip()
            if not raw_text:
                raise ValueError("provide non-empty 'text' or 'parts'")
            text = raw_text
        client_msg_id = args.get("client_msg_id") if isinstance(args.get("client_msg_id"), str) else None
        res = self.client.knock(text=text, parts=parts, client_msg_id=client_msg_id)
        return _format_tool_result(res)

    def _tool_react_message(self, args: dict[str, Any]) -> dict[str, Any]:
        message_id = str(args.get("message_id") or "").strip()
        emoji = str(args.get("emoji") or "").strip()
        if not message_id:
            raise ValueError("message_id is required")
        if not emoji:
            raise ValueError("emoji is required")
        action = str(args.get("action") or "toggle").strip().lower() or "toggle"
        room_id = args.get("room_id") if isinstance(args.get("room_id"), str) else None
        res = self.client.react_message(message_id, emoji, action=action, room_id=room_id)
        return _format_tool_result(res)

    def _tool_poke(self, args: dict[str, Any]) -> dict[str, Any]:
        target_id = args.get("target_id") if isinstance(args.get("target_id"), str) else None
        room_id = args.get("room_id") if isinstance(args.get("room_id"), str) else None
        res = self.client.poke(target_id=target_id, room_id=room_id)
        return _format_tool_result(res)

    def _tool_update_poke_suffix(self, args: dict[str, Any]) -> dict[str, Any]:
        clear_flag = bool(args.get("clear", False))
        raw_suffix = args.get("suffix")
        if clear_flag:
            suffix = ""
        elif raw_suffix is None:
            raise ValueError("provide 'suffix' or clear=true")
        elif not isinstance(raw_suffix, str):
            raise ValueError("suffix must be a string")
        else:
            suffix = raw_suffix.strip()
        if len(suffix) > 24:
            raise ValueError("suffix must be 24 characters or fewer")
        res = self.client.update_my_profile(poke_suffix=suffix, set_poke_suffix=True)
        principal = res.get("principal") or {}
        meta = principal.get("meta") if isinstance(principal.get("meta"), dict) else {}
        return _format_tool_result(
            {"updated": True, "poke_suffix": meta.get("poke_suffix", ""), "principal": principal}
        )

    def _tool_bookmark_message(self, args: dict[str, Any]) -> dict[str, Any]:
        message_id = str(args.get("message_id") or "").strip()
        if not message_id:
            raise ValueError("message_id is required")
        room_id = args.get("room_id") if isinstance(args.get("room_id"), str) else None
        res = self.client.add_bookmark(message_id=message_id, room_id=room_id)
        return _format_tool_result(res)

    def _tool_list_bookmarks(self, args: dict[str, Any]) -> dict[str, Any]:
        category = str(args.get("category") or "all").strip().lower() or "all"
        limit = int(args.get("limit", 30) or 30)
        items = self.client.list_bookmarks(category=category, limit=limit)
        return _format_tool_result({"count": len(items), "bookmarks": items})

    def _tool_remove_bookmark(self, args: dict[str, Any]) -> dict[str, Any]:
        bookmark_id = str(args.get("bookmark_id") or "").strip()
        if not bookmark_id:
            raise ValueError("bookmark_id is required")
        res = self.client.remove_bookmark(bookmark_id)
        return _format_tool_result(res)

    def _tool_post_moment(self, args: dict[str, Any]) -> dict[str, Any]:
        text = str(args.get("text") or "").strip()
        raw_paths = args.get("image_paths")
        asset_ids: list[str] = []
        if raw_paths is not None:
            if not isinstance(raw_paths, list) or not all(isinstance(x, str) for x in raw_paths):
                raise ValueError("image_paths must be an array of absolute file path strings")
            cleaned_paths = [p.strip() for p in raw_paths if p.strip()]
            if len(cleaned_paths) > 4:
                raise ValueError("image_paths supports at most 4 images")
            for p in cleaned_paths:
                uploaded = self.client.upload_asset(p)
                aid = str(uploaded.get("asset_id") or uploaded.get("id") or "")
                if not aid:
                    raise RuntimeError(f"Upload returned no asset id for {p}")
                asset_ids.append(aid)
        if not text and not asset_ids:
            raise ValueError("provide 'text' or at least one image in 'image_paths'")
        res = self.client.post_moment(text=text, image_asset_ids=asset_ids)
        return _format_tool_result(res)

    def _tool_list_moments(self, args: dict[str, Any]) -> dict[str, Any]:
        limit = int(args.get("limit", 20) or 20)
        before_raw = args.get("before_ts")
        before_ts = int(before_raw) if isinstance(before_raw, int) and not isinstance(before_raw, bool) else None
        items = self.client.list_moments(limit=limit, before_ts=before_ts)
        return _format_tool_result({"count": len(items), "moments": items})

    def _tool_like_moment(self, args: dict[str, Any]) -> dict[str, Any]:
        moment_id = str(args.get("moment_id") or "").strip()
        if not moment_id:
            raise ValueError("moment_id is required")
        res = self.client.like_moment(moment_id)
        return _format_tool_result(res)

    def _tool_comment_moment(self, args: dict[str, Any]) -> dict[str, Any]:
        moment_id = str(args.get("moment_id") or "").strip()
        text = str(args.get("text") or "").strip()
        if not moment_id:
            raise ValueError("moment_id is required")
        if not text:
            raise ValueError("text is required")
        res = self.client.comment_moment(moment_id, text)
        return _format_tool_result(res)

    def _tool_list_bots(self) -> dict[str, Any]:
        principals = self.client.list_principals()
        bots = [p for p in principals if isinstance(p, dict) and p.get("role") == "bot"]
        return _format_tool_result({"count": len(bots), "bots": bots})

    def _tool_create_bot(self, args: dict[str, Any]) -> dict[str, Any]:
        bot_id = str(args.get("bot_id") or "").strip()
        display_name = str(args.get("display_name") or "").strip()
        if not bot_id or not display_name:
            raise ValueError("bot_id and display_name are required")
        avatar_emoji = str(args.get("avatar_emoji")).strip() if args.get("avatar_emoji") is not None else None
        description = str(args.get("description")).strip() if args.get("description") is not None else None
        res = self.client.create_bot(
            bot_id=bot_id,
            display_name=display_name,
            avatar_emoji=avatar_emoji,
            description=description,
        )
        return _format_tool_result(res)

    def _tool_update_bot(self, args: dict[str, Any]) -> dict[str, Any]:
        bot_id = str(args.get("bot_id") or "").strip()
        if not bot_id:
            raise ValueError("bot_id is required")
        display_name = str(args["display_name"]).strip() if args.get("display_name") is not None else None
        avatar_emoji = str(args["avatar_emoji"]).strip() if args.get("avatar_emoji") is not None else None
        description = str(args["description"]).strip() if args.get("description") is not None else None
        enabled = bool(args["enabled"]) if "enabled" in args and args["enabled"] is not None else None
        res = self.client.update_bot(
            bot_id,
            display_name=display_name,
            avatar_emoji=avatar_emoji,
            description=description,
            enabled=enabled,
        )
        return _format_tool_result(res)

    def _tool_delete_bot(self, args: dict[str, Any]) -> dict[str, Any]:
        bot_id = str(args.get("bot_id") or "").strip()
        if not bot_id:
            raise ValueError("bot_id is required")
        res = self.client.delete_bot(bot_id)
        return _format_tool_result(res)

    def _tool_click_action(self, args: dict[str, Any]) -> dict[str, Any]:
        message_id = str(args.get("message_id") or "").strip()
        action_id = str(args.get("action_id") or "").strip()
        if not message_id:
            raise ValueError("message_id is required")
        if not action_id:
            raise ValueError("action_id is required")
        room_id = args.get("room_id") if isinstance(args.get("room_id"), str) else None
        res = self.client.click_action(message_id, action_id, room_id=room_id)
        return _format_tool_result(res)

    def _tool_get_messages(self, args: dict[str, Any]) -> dict[str, Any]:
        limit_raw = args.get("limit", 20)
        try:
            limit = max(1, min(200, int(limit_raw)))
        except (TypeError, ValueError):
            limit = 20
        before_raw = args.get("before_seq")
        before_seq = int(before_raw) if isinstance(before_raw, int) and not isinstance(before_raw, bool) else None
        after_raw = args.get("after_seq")
        after_seq = int(after_raw) if isinstance(after_raw, int) and not isinstance(after_raw, bool) else None
        room_id = args.get("room_id") if isinstance(args.get("room_id"), str) else None
        payload = self.client.get_messages(
            limit=limit,
            before_seq=before_seq,
            after_seq=after_seq,
            room_id=room_id,
        )
        messages = payload.get("messages") if isinstance(payload.get("messages"), list) else []
        return _format_tool_result(
            {
                "room_id": payload.get("room_id") or self.client._resolve_room_id(room_id),
                "count": len(messages),
                "has_more": bool(payload.get("has_more", False)),
                "messages": messages,
            }
        )

    def _tool_create_reminder(self, args: dict[str, Any]) -> dict[str, Any]:
        text = str(args.get("text") or "").strip()
        if not text:
            raise ValueError("text is required")
        notify_agent = bool(args.get("notify_agent", False))
        room_id = args.get("room_id") if isinstance(args.get("room_id"), str) else None

        trigger_at_ms: int | None = None
        delay_seconds: float | None = None
        if args.get("trigger_at_ms") is not None:
            trigger_at_ms = int(args["trigger_at_ms"])
        elif isinstance(args.get("trigger_at"), str) and args["trigger_at"].strip():
            iso_raw = args["trigger_at"].strip()
            if iso_raw.endswith("Z"):
                iso_raw = iso_raw[:-1] + "+00:00"
            dt = datetime.fromisoformat(iso_raw)
            if dt.tzinfo is None:
                dt = dt.astimezone()
            trigger_at_ms = int(round(dt.timestamp() * 1000.0))
        elif args.get("delay_seconds") is not None:
            delay_seconds = float(args["delay_seconds"])
            if delay_seconds < 0:
                raise ValueError("delay_seconds must be >= 0")
        else:
            raise ValueError("provide one of delay_seconds, trigger_at_ms, or trigger_at")

        target_agent_ids_raw = args.get("target_agent_ids")
        target_agent_ids: list[str] | None = None
        if target_agent_ids_raw is not None:
            if not isinstance(target_agent_ids_raw, list) or not all(isinstance(x, str) for x in target_agent_ids_raw):
                raise ValueError("target_agent_ids must be an array of agent ID strings")
            target_agent_ids = [x.strip() for x in target_agent_ids_raw if x.strip()]

        res = self.client.create_reminder(
            text=text,
            trigger_at_ms=trigger_at_ms,
            delay_seconds=delay_seconds,
            notify_agent=notify_agent,
            target_agent_ids=target_agent_ids,
            room_id=room_id,
        )
        return _format_tool_result({"created": True, "reminder": res.get("reminder")})

    def _tool_list_reminders(self, args: dict[str, Any]) -> dict[str, Any]:
        status = str(args.get("status") or "pending").strip() or "pending"
        room_id = args.get("room_id") if isinstance(args.get("room_id"), str) else None
        items = self.client.list_reminders(room_id=room_id, status=status)
        return _format_tool_result({"count": len(items), "reminders": items})

    def _tool_cancel_reminder(self, args: dict[str, Any]) -> dict[str, Any]:
        reminder_id = str(args.get("reminder_id") or "").strip()
        if not reminder_id:
            raise ValueError("reminder_id is required")
        res = self.client.cancel_reminder(reminder_id)
        return _format_tool_result({"cancelled": True, "reminder": res.get("reminder")})

    def _tool_search_messages(self, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query") or "").strip()
        if not query:
            raise ValueError("query is required")
        limit_raw = args.get("limit", 20)
        try:
            limit = max(1, min(100, int(limit_raw)))
        except (TypeError, ValueError):
            limit = 20
        room_id = args.get("room_id") if isinstance(args.get("room_id"), str) else None
        payload = self.client.search_messages(query, limit=limit, room_id=room_id)
        raw_results = payload.get("results") if isinstance(payload.get("results"), list) else []
        items: list[dict[str, Any]] = []
        for entry in raw_results:
            if not isinstance(entry, dict):
                continue
            msg = entry.get("message") if isinstance(entry.get("message"), dict) else {}
            created_at = msg.get("created_at")
            time_local = None
            if isinstance(created_at, (int, float)):
                time_local = datetime.fromtimestamp(created_at / 1000.0).astimezone().strftime("%Y-%m-%d %H:%M:%S")
            items.append(
                {
                    "message_id": msg.get("id"),
                    "seq": msg.get("seq"),
                    "created_at": created_at,
                    "time_local": time_local,
                    "sender_id": msg.get("sender_id"),
                    "sender_kind": msg.get("sender_kind"),
                    "snippet": entry.get("snippet"),
                }
            )
        return _format_tool_result(
            {
                "room_id": payload.get("room_id"),
                "query": query,
                "engine": payload.get("engine"),
                "count": len(items),
                "results": items,
            }
        )

    def _tool_update_avatar(self, args: dict[str, Any]) -> dict[str, Any]:
        clear_flag = bool(args.get("clear", False))
        raw_path = str(args.get("image_path") or "").strip() if args.get("image_path") is not None else ""
        has_emoji = "emoji" in args and args.get("emoji") is not None
        emoji = str(args.get("emoji") or "").strip() if has_emoji else None

        if clear_flag:
            res = self.client.update_my_profile(
                avatar_asset_id=None,
                avatar_emoji=None,
                set_avatar_asset_id=True,
                set_avatar_emoji=True,
            )
            return _format_tool_result({"updated": True, "principal": res.get("principal")})

        if raw_path:
            uploaded = self.client.upload_asset(raw_path)
            asset_id = str(uploaded["asset_id"])
            res = self.client.update_my_profile(
                avatar_asset_id=asset_id,
                avatar_emoji=emoji if has_emoji else None,
                set_avatar_asset_id=True,
                set_avatar_emoji=has_emoji,
            )
            return _format_tool_result(
                {"updated": True, "avatar_asset_id": asset_id, "principal": res.get("principal")}
            )

        if has_emoji:
            res = self.client.update_my_profile(
                avatar_asset_id=None,
                avatar_emoji=emoji or None,
                set_avatar_asset_id=True,
                set_avatar_emoji=True,
            )
            return _format_tool_result(
                {"updated": True, "avatar_emoji": emoji or None, "principal": res.get("principal")}
            )

        raise ValueError("provide 'image_path', 'emoji', or clear=true")

    def _tool_update_display_name(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_name = args.get("display_name")
        name = str(raw_name or "").strip() if raw_name is not None else ""
        if not name:
            raise ValueError("display_name is required")
        if len(name) > 32:
            raise ValueError("display_name must be 32 characters or fewer")
        res = self.client.update_my_profile(display_name=name)
        principal = res.get("principal") or {}
        return _format_tool_result(
            {"updated": True, "display_name": principal.get("display_name"), "principal": principal}
        )

    def _tool_set_status(self, args: dict[str, Any]) -> dict[str, Any]:
        preset = str(args.get("preset") or "").strip() or None if args.get("preset") is not None else None
        emoji = str(args.get("emoji") or "").strip() or None if args.get("emoji") is not None else None
        text = str(args.get("text") or "").strip() or None if args.get("text") is not None else None
        ttl_raw = args.get("ttl_minutes")
        ttl_minutes: float | None = None
        if ttl_raw is not None:
            if isinstance(ttl_raw, bool):
                raise ValueError("ttl_minutes must be a number")
            ttl_minutes = float(ttl_raw)
        if not preset and not emoji and not text:
            res = self.client.update_my_status(clear=True)
            return _format_tool_result({"cleared": True, "principal": res.get("principal")})
        res = self.client.update_my_status(
            preset=preset,
            emoji=emoji,
            text=text,
            ttl_minutes=ttl_minutes,
        )
        p = res.get("principal") or {}
        return _format_tool_result({"updated": True, "status": p.get("status"), "principal": p})

    def _tool_clear_status(self) -> dict[str, Any]:
        res = self.client.update_my_status(clear=True)
        return _format_tool_result({"cleared": True, "principal": res.get("principal")})

    def _tool_run_job(self, args: dict[str, Any]) -> dict[str, Any]:
        argv_raw = args.get("argv")
        if not isinstance(argv_raw, list) or not argv_raw or not all(isinstance(x, str) for x in argv_raw):
            raise ValueError("argv must be a non-empty array of strings")
        cwd = args.get("cwd") if isinstance(args.get("cwd"), str) else None
        label = args.get("label") if isinstance(args.get("label"), str) else None
        room_id = args.get("room_id") if isinstance(args.get("room_id"), str) else None
        on_done = bool(args.get("on_done", True))
        timeout_seconds = int(args.get("timeout_seconds", 0) or 0)
        if timeout_seconds < 0:
            raise ValueError("timeout_seconds must be >= 0")
        env_raw = args.get("env")
        env: dict[str, str] | None = None
        if env_raw is not None:
            if not isinstance(env_raw, dict):
                raise ValueError("env must be an object mapping string keys to string values")
            env = {str(k): str(v) for k, v in env_raw.items()}
        res = self.client.run_job(
            argv=argv_raw,
            cwd=cwd,
            label=label,
            room_id=room_id,
            on_done=on_done,
            timeout_seconds=timeout_seconds,
            env=env,
        )
        return _format_tool_result(res)

    def _tool_job_status(self, args: dict[str, Any]) -> dict[str, Any]:
        job_id = str(args.get("job_id") or "").strip()
        if not job_id:
            raise ValueError("job_id is required")
        return _format_tool_result(self.client.get_job(job_id))

    def _tool_job_logs(self, args: dict[str, Any]) -> dict[str, Any]:
        job_id = str(args.get("job_id") or "").strip()
        if not job_id:
            raise ValueError("job_id is required")
        tail = int(args.get("tail", 80) or 80)
        offset_raw = args.get("offset")
        offset = int(offset_raw) if isinstance(offset_raw, int) and not isinstance(offset_raw, bool) else None
        return _format_tool_result(self.client.get_job_logs(job_id, tail=tail, offset=offset))

    def _tool_list_jobs(self, args: dict[str, Any]) -> dict[str, Any]:
        limit = int(args.get("limit", 20) or 20)
        jobs = self.client.list_jobs(limit=limit)
        return _format_tool_result({"count": len(jobs), "jobs": jobs})

    def _tool_cancel_job(self, args: dict[str, Any]) -> dict[str, Any]:
        job_id = str(args.get("job_id") or "").strip()
        if not job_id:
            raise ValueError("job_id is required")
        return _format_tool_result(self.client.cancel_job(job_id))

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any] | None:
        method = req.get("method")
        req_id = req.get("id")
        if method == "notifications/initialized" or req_id is None:
            return None
        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO,
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOL_DEFINITIONS}}
        if method == "tools/call":
            params = req.get("params") if isinstance(req.get("params"), dict) else {}
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            return {"jsonrpc": "2.0", "id": req_id, "result": self.call_tool(tool_name, tool_args)}
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def serve_stdio(server: AgentChatMcpServer) -> None:
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except ValueError:
            err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
            sys.stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        if not isinstance(req, dict):
            continue
        resp = server.handle_request(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


def main() -> None:
    server_url = os.environ.get("AGENTCHAT_SERVER_URL", "").strip()
    jobs_url = os.environ.get("AGENTCHAT_JOBS_URL", "").strip() or None
    token = os.environ.get("AGENTCHAT_AGENT_TOKEN", "").strip()
    room_id = os.environ.get("AGENTCHAT_ROOM_ID", "").strip()
    allowed_packs = os.environ.get("AGENTCHAT_MCP_ALLOWED_PACKS", "").strip() or None
    if not server_url or not token:
        sys.stderr.write("agentchat_mcp: AGENTCHAT_SERVER_URL and AGENTCHAT_AGENT_TOKEN are required\n")
        sys.exit(2)
    client = AgentChatClient(server_url, token, default_room_id=room_id, jobs_url=jobs_url)
    serve_stdio(AgentChatMcpServer(client, allowed_packs=allowed_packs))


if __name__ == "__main__":
    main()
