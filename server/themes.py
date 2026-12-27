"""Read-only discovery and safe serving for optional external CSS theme packs."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from aiohttp import web

from .config import AppConfig

_THEME_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_META_LINE_RE = re.compile(r"/\*\s*@theme\s+([^*]+?)\s*\*/", re.IGNORECASE)
_META_KV_RE = re.compile(r'([a-z_]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s]+))', re.IGNORECASE)
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def is_valid_theme_id(theme_id: str) -> bool:
    return bool(_THEME_ID_RE.fullmatch(theme_id))


def _parse_theme_header(css_text: str, fallback_id: str) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "id": fallback_id,
        "name": fallback_id,
        "description": "外置主题包",
        "mode": "dark",
        "theme_color": None,
        "external": True,
        "css_url": f"/api/themes/{fallback_id}.css",
    }
    match = _META_LINE_RE.search(css_text[:2048])
    if not match:
        return meta
    for kv in _META_KV_RE.finditer(match.group(1)):
        key = kv.group(1).lower()
        val = (kv.group(2) or kv.group(3) or kv.group(4) or "").strip()
        if not val:
            continue
        if key == "name":
            meta["name"] = val[:40]
        elif key in {"desc", "description"}:
            meta["description"] = val[:80]
        elif key == "mode" and val.lower() in {"light", "dark"}:
            meta["mode"] = val.lower()
        elif key in {"bar", "theme_color"} and _HEX_COLOR_RE.fullmatch(val):
            meta["theme_color"] = val
        elif key in {"swatch", "swatches"}:
            parts = [p.strip() for p in val.split(",") if _HEX_COLOR_RE.fullmatch(p.strip())]
            if parts:
                meta["swatches"] = parts[:4]
    return meta


def list_external_themes(config: AppConfig) -> list[dict[str, Any]]:
    """List valid external CSS themes from `config.themes_path` (if it exists)."""
    root = config.themes_path
    if not root.exists() or not root.is_dir():
        return []
    resolved_root = root.resolve()
    themes: list[dict[str, Any]] = []
    for entry in sorted(resolved_root.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_file() or entry.suffix.lower() != ".css":
            continue
        theme_id = entry.stem.lower()
        if not is_valid_theme_id(theme_id):
            continue
        resolved = entry.resolve()
        if not resolved.is_relative_to(resolved_root):
            continue
        try:
            head = resolved.read_text(encoding="utf-8", errors="ignore")[:2048]
        except OSError:
            continue
        themes.append(_parse_theme_header(head, theme_id))
    return themes


def serve_external_theme_css(config: AppConfig, raw_id: str) -> web.StreamResponse:
    """Safely serve an external theme stylesheet with nosniff and traversal checks."""
    theme_id = raw_id[:-4] if raw_id.lower().endswith(".css") else raw_id
    if not is_valid_theme_id(theme_id):
        return web.json_response({"error": "invalid_theme_id"}, status=400)
    root = config.themes_path
    if not root.exists() or not root.is_dir():
        return web.json_response({"error": "theme_not_found"}, status=404)
    resolved_root = root.resolve()
    target = (resolved_root / f"{theme_id}.css").resolve()
    if not target.is_relative_to(resolved_root) or not target.is_file():
        return web.json_response({"error": "theme_not_found"}, status=404)
    resp = web.FileResponse(path=target)
    resp.content_type = "text/css"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp
