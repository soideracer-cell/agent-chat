"""Read-only sticker pack catalog and safe image serving."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from aiohttp import web

from .config import AppConfig

STICKER_MIME_BY_EXT: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

_PACK_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def is_valid_pack_name(pack: str) -> bool:
    return bool(_PACK_NAME_RE.fullmatch(pack))


def _dir_looks_like_sticker_pack(pack_dir: Path) -> bool:
    """Return True if a candidate folder has memes.json or at least one supported image."""
    if (pack_dir / "memes.json").is_file():
        return True
    try:
        base = pack_dir.resolve()
        for path in base.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in STICKER_MIME_BY_EXT:
                continue
            rel_parts = path.relative_to(base).parts
            if any(part.startswith(".") for part in rel_parts):
                continue
            if path.resolve().is_relative_to(base):
                return True
    except OSError:
        return False
    return False


def resolve_sticker_packs(config: AppConfig) -> dict[str, Path]:
    """Return `{pack_id: resolved_dir}` merging explicit `stickers` and `sticker_roots`.

    Explicit `config.stickers` entries always take precedence over auto-discovered folders.
    """
    resolved: dict[str, Path] = {}

    for pack_id, raw_path in config.stickers.items():
        if not is_valid_pack_name(pack_id) or not raw_path:
            continue
        try:
            path = Path(raw_path).resolve()
        except OSError:
            continue
        if path.is_dir():
            resolved[pack_id] = path

    for root_raw in config.sticker_roots:
        if not root_raw:
            continue
        try:
            root_path = Path(root_raw).resolve()
        except OSError:
            continue
        if not root_path.is_dir():
            continue
        try:
            children = sorted(root_path.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for child in children:
            if not child.is_dir() or child.name.startswith("."):
                continue
            pack_id = child.name
            if not is_valid_pack_name(pack_id) or pack_id in resolved:
                continue
            try:
                child_resolved = child.resolve()
            except OSError:
                continue
            if not child_resolved.is_relative_to(root_path):
                continue
            if _dir_looks_like_sticker_pack(child_resolved):
                resolved[pack_id] = child_resolved

    return resolved


def _resolve_pack_dir(config: AppConfig, pack: str) -> Path | None:
    if not is_valid_pack_name(pack):
        return None
    return resolve_sticker_packs(config).get(pack)


def _safe_relative_sticker_path(pack_dir: Path, raw_rel: str) -> tuple[Path, str] | None:
    """Validate a relative image path strictly inside pack_dir."""
    if not raw_rel or "\x00" in raw_rel or "\\" in raw_rel or raw_rel.startswith("/"):
        return None
    normalized = raw_rel.strip()
    parts = Path(normalized).parts
    if not parts or any(p in ("", ".", "..") or p.startswith(".") for p in parts):
        return None

    base = pack_dir.resolve()
    target = (base / normalized).resolve()
    if not target.is_relative_to(base):
        return None
    ext = target.suffix.lower()
    if ext not in STICKER_MIME_BY_EXT:
        return None
    if not target.is_file():
        return None
    return target, target.relative_to(base).as_posix()


def _scan_pack(pack_id: str, pack_dir: Path) -> dict[str, Any]:
    """Read pack metadata from memes.json (manifest + items format) or scan plain image files."""
    name = pack_id
    description = ""
    items: list[dict[str, Any]] = []

    memes_json = pack_dir / "memes.json"
    if memes_json.is_file():
        try:
            payload = json.loads(memes_json.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = None
        if isinstance(payload, dict):
            manifest = payload.get("manifest")
            if isinstance(manifest, dict):
                if isinstance(manifest.get("name"), str) and manifest["name"].strip():
                    name = manifest["name"].strip()
                if isinstance(manifest.get("description"), str):
                    description = manifest["description"].strip()
            memes = payload.get("memes")
            if isinstance(memes, list):
                for entry in memes:
                    if not isinstance(entry, dict):
                        continue
                    raw_rel = entry.get("path") or entry.get("file_name")
                    if not isinstance(raw_rel, str):
                        continue
                    resolved = _safe_relative_sticker_path(pack_dir, raw_rel)
                    if resolved is None:
                        continue
                    target, safe_rel = resolved
                    label = entry.get("caption") if isinstance(entry.get("caption"), str) else target.stem
                    tag = entry.get("tag") if isinstance(entry.get("tag"), str) else None
                    item: dict[str, Any] = {
                        "id": target.stem,
                        "file": safe_rel,
                        "label": label,
                        "tag": tag,
                        "url": f"/api/stickers/{pack_id}/{safe_rel}",
                    }
                    keywords = entry.get("keywords")
                    if isinstance(keywords, str) and keywords.strip():
                        item["keywords"] = keywords.strip()
                    scene = entry.get("scene")
                    if isinstance(scene, str) and scene.strip():
                        item["scene"] = scene.strip()
                    text_overlay = entry.get("text_overlay")
                    if isinstance(text_overlay, str):
                        item["text_overlay"] = text_overlay.strip()
                    items.append(item)
                return {
                    "id": pack_id,
                    "name": name,
                    "description": description,
                    "count": len(items),
                    "items": items,
                }

    # Plain directory fallback: recursively collect allowed non-hidden image files.
    base = pack_dir.resolve()
    candidates = sorted(
        p for p in base.rglob("*") if p.is_file() and p.suffix.lower() in STICKER_MIME_BY_EXT
    )
    for path in candidates:
        rel = path.relative_to(base).as_posix()
        if any(part.startswith(".") for part in path.relative_to(base).parts):
            continue
        if not path.resolve().is_relative_to(base):
            continue
        items.append(
            {
                "id": path.stem,
                "file": rel,
                "label": path.stem,
                "tag": path.parent.name if path.parent != base else None,
                "url": f"/api/stickers/{pack_id}/{rel}",
            }
        )
    return {
        "id": pack_id,
        "name": name,
        "description": description,
        "count": len(items),
        "items": items,
    }


def list_sticker_packs(config: AppConfig) -> list[dict[str, Any]]:
    packs: list[dict[str, Any]] = []
    resolved = resolve_sticker_packs(config)
    for pack_id in sorted(resolved):
        packs.append(_scan_pack(pack_id, resolved[pack_id]))
    return packs


async def serve_sticker_file(config: AppConfig, pack: str, raw_file: str) -> web.StreamResponse:
    if not is_valid_pack_name(pack):
        return web.json_response({"error": "invalid_pack"}, status=400)
    pack_dir = _resolve_pack_dir(config, pack)
    if pack_dir is None:
        return web.json_response({"error": "pack_not_found"}, status=404)

    if not raw_file or "\x00" in raw_file or "\\" in raw_file:
        return web.json_response({"error": "invalid_path"}, status=400)
    if any(p in ("..", ".") or p.startswith(".") for p in Path(raw_file).parts):
        return web.json_response({"error": "forbidden"}, status=403)

    resolved = _safe_relative_sticker_path(pack_dir, raw_file)
    if resolved is None:
        ext = Path(raw_file).suffix.lower()
        if ext and ext not in STICKER_MIME_BY_EXT:
            return web.json_response({"error": "unsupported_media_type"}, status=403)
        return web.json_response({"error": "not_found"}, status=404)

    target, _ = resolved
    mime_type = STICKER_MIME_BY_EXT[target.suffix.lower()]
    response = web.FileResponse(path=target)
    response.content_type = mime_type
    response.headers["Content-Disposition"] = "inline"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "private, max-age=86400"
    return response
