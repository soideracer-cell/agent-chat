"""Shared custom status/mood presets, validation, and principal serialization."""

from __future__ import annotations

import json
import re
from typing import Any

from .config import AppConfig
from .db import now_ms

STATUS_PRESETS: dict[str, dict[str, str]] = {
    "idle": {"emoji": "✨", "label": "空闲"},
    "online": {"emoji": "🟢", "label": "在线"},
    "coding": {"emoji": "💻", "label": "敲代码中"},
    "busy": {"emoji": "🔥", "label": "忙碌中"},
    "patrol": {"emoji": "🐾", "label": "巡逻中"},
    "gaming": {"emoji": "🎮", "label": "打游戏中"},
    "eating": {"emoji": "🍜", "label": "干饭中"},
    "sleeping": {"emoji": "💤", "label": "打盹中"},
    "away": {"emoji": "🌙", "label": "离开一下"},
}

MAX_STATUS_EMOJI_LEN = 8
MAX_STATUS_TEXT_LEN = 48
MAX_STATUS_TTL_MINUTES = 10_080  # 7 days
MAX_AVATAR_EMOJI_LEN = 16
ALLOWED_AVATAR_MIMES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


def _get_row_value(row: Any, key: str, default: Any = None) -> Any:
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def resolve_effective_status(row: Any, *, ts_ms: int | None = None) -> dict[str, Any] | None:
    """Return active custom status object for a principal row, or None if unset/expired."""
    current = now_ms() if ts_ms is None else int(ts_ms)
    expires_at = _get_row_value(row, "status_expires_at")
    if expires_at is not None and int(expires_at) <= current:
        return None

    preset = _get_row_value(row, "status_preset")
    emoji = _get_row_value(row, "status_emoji")
    text = _get_row_value(row, "status_text")
    updated_at = _get_row_value(row, "status_updated_at")

    if not preset and not emoji and not text:
        return None

    preset_meta = STATUS_PRESETS.get(str(preset)) if preset else None
    resolved_emoji = emoji if emoji else (preset_meta["emoji"] if preset_meta else "")
    resolved_label = preset_meta["label"] if preset_meta else ""
    return {
        "preset": preset,
        "emoji": resolved_emoji or None,
        "text": text or None,
        "label": resolved_label or None,
        "expires_at": int(expires_at) if expires_at is not None else None,
        "updated_at": int(updated_at) if updated_at is not None else None,
    }


def serialize_principal(
    row: Any,
    *,
    online: bool,
    config: AppConfig | None = None,
    ts_ms: int | None = None,
) -> dict[str, Any]:
    """Serialize a principal row with objective WS online state and optional custom status."""
    meta = None
    meta_raw = _get_row_value(row, "meta_json")
    if meta_raw:
        try:
            meta = json.loads(meta_raw)
        except ValueError:
            meta = None

    if config is not None:
        pid = str(row["id"])
        agent_entry = next(
            (a for a in config.agents if isinstance(a, dict) and a.get("id") == pid),
            None,
        )
        cfg_meta = (
            agent_entry.get("meta")
            if isinstance(agent_entry, dict) and isinstance(agent_entry.get("meta"), dict)
            else None
        )
        if cfg_meta:
            merged = dict(meta) if isinstance(meta, dict) else {}
            for key, val in cfg_meta.items():
                if key not in merged or merged[key] is None:
                    merged[key] = val
            meta = merged

    status = resolve_effective_status(row, ts_ms=ts_ms)
    meta_dict = meta if isinstance(meta, dict) else {}
    raw_role = str(meta_dict.get("role") or "").strip().lower()
    if row["kind"] == "agent":
        role = "bot" if raw_role == "bot" else "agent"
    else:
        role = str(row["kind"])
    raw_cmds = meta_dict.get("commands")
    commands = (
        [c for c in raw_cmds if isinstance(c, dict) and isinstance(c.get("name"), str)]
        if isinstance(raw_cmds, list)
        else []
    )
    return {
        "id": row["id"],
        "kind": row["kind"],
        "role": role,
        "commands": commands,
        "deleted": bool(meta_dict.get("deleted")),
        "display_name": row["display_name"],
        "avatar_asset_id": _get_row_value(row, "avatar_asset_id"),
        "avatar_emoji": _get_row_value(row, "avatar_emoji"),
        "description": _get_row_value(row, "description"),
        "enabled": bool(row["enabled"]),
        "meta": meta,
        "online": bool(online),
        "status": status,
        "status_preset": status["preset"] if status else None,
        "status_emoji": status["emoji"] if status else None,
        "status_text": status["text"] if status else None,
        "status_expires_at": status["expires_at"] if status else None,
        "status_updated_at": status["updated_at"] if status else None,
        "created_at": row["created_at"],
    }


def validate_status_payload(body: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Validate PATCH /api/me/status body.

    Returns `(db_updates, is_clear)`. Raises `PermissionError` for disallowed
    fields (e.g. attempting to mutate another principal or sensitive fields)
    and `ValueError` with an error code string for bad values.
    """
    allowed_keys = {"preset", "emoji", "text", "ttl_minutes", "clear"}
    extra_keys = set(body.keys()) - allowed_keys
    if extra_keys:
        raise PermissionError("forbidden_field")

    clear_flag = body.get("clear", False)
    if not isinstance(clear_flag, bool):
        raise ValueError("invalid_clear")

    ts = now_ms()
    if clear_flag:
        return (
            {
                "status_preset": None,
                "status_emoji": None,
                "status_text": None,
                "status_expires_at": None,
                "status_updated_at": ts,
            },
            True,
        )

    preset_raw = body.get("preset")
    preset: str | None = None
    if preset_raw is not None:
        if not isinstance(preset_raw, str):
            raise ValueError("invalid_status_preset")
        cleaned = preset_raw.strip().lower()
        if cleaned:
            if cleaned not in STATUS_PRESETS:
                raise ValueError("invalid_status_preset")
            preset = cleaned

    emoji_raw = body.get("emoji")
    emoji: str | None = None
    if emoji_raw is not None:
        if not isinstance(emoji_raw, str):
            raise ValueError("invalid_status_emoji")
        cleaned = emoji_raw.strip()
        if _CONTROL_CHAR_RE.search(cleaned):
            raise ValueError("invalid_status_emoji")
        if len(cleaned) > MAX_STATUS_EMOJI_LEN:
            raise ValueError("status_emoji_too_long")
        emoji = cleaned or None

    text_raw = body.get("text")
    text: str | None = None
    if text_raw is not None:
        if not isinstance(text_raw, str):
            raise ValueError("invalid_status_text")
        cleaned = re.sub(r"[\r\n\t]+", " ", text_raw).strip()
        if _CONTROL_CHAR_RE.search(cleaned):
            raise ValueError("invalid_status_text")
        if len(cleaned) > MAX_STATUS_TEXT_LEN:
            raise ValueError("status_text_too_long")
        text = cleaned or None

    ttl_raw = body.get("ttl_minutes")
    expires_at: int | None = None
    if ttl_raw is not None:
        if isinstance(ttl_raw, bool) or not isinstance(ttl_raw, (int, float)):
            raise ValueError("invalid_ttl_minutes")
        ttl_val = float(ttl_raw)
        if ttl_val < 0 or ttl_val > MAX_STATUS_TTL_MINUTES:
            raise ValueError("invalid_ttl_minutes")
        if ttl_val > 0:
            expires_at = ts + int(round(ttl_val * 60_000.0))

    if not preset and not emoji and not text:
        return (
            {
                "status_preset": None,
                "status_emoji": None,
                "status_text": None,
                "status_expires_at": None,
                "status_updated_at": ts,
            },
            True,
        )

    if preset and not emoji:
        emoji = STATUS_PRESETS[preset]["emoji"]

    return (
        {
            "status_preset": preset,
            "status_emoji": emoji,
            "status_text": text,
            "status_expires_at": expires_at,
            "status_updated_at": ts,
        },
        False,
    )
