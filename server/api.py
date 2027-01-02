"""REST API handlers, parts[] validation, and slash command parsing."""

from __future__ import annotations

import json
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

from aiohttp import web

from .assets import is_valid_asset_id
from .auth import (
    AuthContext,
    clear_session_cookie,
    create_pairing_code,
    generate_agent_token,
    get_auth,
    hash_token,
    pair_device_with_code,
    require_owner,
    serialize_device,
    set_session_cookie,
)
from .config import AppConfig, is_in_quiet_hours
from .db import BOOKMARK_CATEGORIES, Database, REACTION_EMOJIS, is_room_member, now_ms, room_members
from .reminders import ReminderScheduler, serialize_reminder
from .status import (
    ALLOWED_AVATAR_MIMES,
    MAX_AVATAR_EMOJI_LEN,
    STATUS_PRESETS,
    serialize_principal as _serialize_principal_impl,
    validate_status_payload,
)
from .stickers import is_valid_pack_name, list_sticker_packs, serve_sticker_file
from .themes import list_external_themes, serve_external_theme_css
from .ws import WsHub

_PRINCIPAL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_COMMAND_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
_BUILTIN_COMMANDS = frozenset({"new", "stop", "model", "status"})
_COMMAND_RE = re.compile(r"^/([a-z0-9][a-z0-9_-]{0,23})(?:\s+(.*))?$", re.DOTALL)
_MENTION_COMMAND_RE = re.compile(r"^@([a-z0-9][a-z0-9_-]{0,63})\s+/([a-z0-9][a-z0-9_-]{0,23})(?:\s+(.*))?$", re.DOTALL)
_ACTION_ID_RE = re.compile(r"^[a-zA-Z0-9._:-]{1,48}$")
_ALLOWED_ACTION_STYLES = frozenset({"default", "primary", "danger"})
_MAX_ACTIONS_PER_ROW = 4
_MAX_BOT_COMMANDS = 20
_MAX_TEXT_CHARS = 65_536
_MAX_PARTS_PER_MSG = 32
_ALLOWED_NOTICE_LEVELS = frozenset({"info", "warning", "error", "success"})
_POKE_COOLDOWN_MS = 4_000
_MAX_POKE_SUFFIX_LEN = 24
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_HHMM_VALID_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_MAX_BACKUPS_KEEP = 5


def _get_effective_dnd_state(db: Database, config: AppConfig) -> dict[str, Any]:
    """Compute effective DND / temporary mute state combining DB overrides and config defaults."""
    enabled_raw = db.get_setting("dnd_enabled", None)
    enabled = bool(enabled_raw) if isinstance(enabled_raw, bool) else bool(config.knock.enabled)
    start_raw = db.get_setting("dnd_start", None)
    start = (
        start_raw.strip()
        if isinstance(start_raw, str) and _HHMM_VALID_RE.fullmatch(start_raw.strip())
        else config.knock.quiet_hours_start
    )
    end_raw = db.get_setting("dnd_end", None)
    end = (
        end_raw.strip()
        if isinstance(end_raw, str) and _HHMM_VALID_RE.fullmatch(end_raw.strip())
        else config.knock.quiet_hours_end
    )
    muted_raw = db.get_setting("dnd_muted_until_ms", None)
    muted_until_ms = (
        int(muted_raw)
        if isinstance(muted_raw, (int, float)) and not isinstance(muted_raw, bool) and muted_raw > 0
        else None
    )
    ts = now_ms()
    is_muted_now = bool(muted_until_ms is not None and muted_until_ms > ts)
    if muted_until_ms is not None and not is_muted_now:
        muted_until_ms = None
    quiet_now = bool(enabled and is_in_quiet_hours(start, end))
    return {
        "enabled": enabled,
        "quiet_hours_start": start,
        "quiet_hours_end": end,
        "muted_until_ms": muted_until_ms,
        "is_muted_now": is_muted_now,
        "is_quiet_hours_now": quiet_now,
        "active": bool(is_muted_now or quiet_now),
    }


def _compute_dir_usage(directory: Path) -> tuple[int, int]:
    """Return `(total_bytes, file_count)` for regular files under `directory`."""
    if not directory.exists():
        return 0, 0
    total = 0
    count = 0
    for entry in directory.rglob("*"):
        if entry.is_file():
            try:
                total += entry.stat().st_size
                count += 1
            except OSError:
                continue
    return total, count


def _list_backups_info(backups_dir: Path) -> list[dict[str, Any]]:
    if not backups_dir.is_dir():
        return []
    files: list[dict[str, Any]] = []
    for p in backups_dir.glob("chat_*.db"):
        if not p.is_file():
            continue
        try:
            st = p.stat()
            files.append(
                {
                    "name": p.name,
                    "size_bytes": int(st.st_size),
                    "created_at": int(st.st_mtime * 1000),
                }
            )
        except OSError:
            continue
    files.sort(key=lambda item: (item["created_at"], item["name"]), reverse=True)
    return files


def _validate_bot_commands(raw: Any, *, allow_builtin: bool = False) -> list[dict[str, str]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("invalid_commands")
    if len(raw) > _MAX_BOT_COMMANDS:
        raise ValueError("too_many_commands")
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("invalid_commands")
        name = str(item.get("name") or "").strip().lower().lstrip("/")
        if not _COMMAND_NAME_RE.fullmatch(name):
            raise ValueError(f"invalid_command_name:{name}")
        if not allow_builtin and name in _BUILTIN_COMMANDS:
            raise ValueError(f"reserved_command:{name}")
        if name in seen:
            continue
        seen.add(name)
        desc = _CONTROL_CHARS_RE.sub("", str(item.get("description") or "").strip())[:80]
        usage = _CONTROL_CHARS_RE.sub("", str(item.get("usage") or f"/{name}").strip())[:80]
        out.append({"name": name, "description": desc, "usage": usage})
    return out


def _is_script_bot_principal(db: Database, principal_id: str) -> bool:
    row = db.get_principal(principal_id)
    if row is None or str(row["kind"]) != "agent":
        return False
    return db._is_bot_meta(db._parse_principal_meta(row["meta_json"]))


def _require_owner_or_ai_agent_for_bot_mgmt(request: web.Request, db: Database, *, target_role: str = "bot") -> tuple[AuthContext, bool]:
    """Authorize principal management.

    Returns `(auth, is_owner)`.
    - Owner can manage any agent/bot.
    - Non-bot AI agents can manage ONLY `role == "bot"` principals.
    - Script bots cannot manage any principals.
    """
    auth = get_auth(request)
    if auth.is_owner:
        return auth, True
    if auth.principal_kind == "agent" and not _is_script_bot_principal(db, auth.principal_id):
        if target_role == "bot":
            return auth, False
    raise web.HTTPForbidden(
        text='{"error":"forbidden"}',
        content_type="application/json",
    )


def _format_parts_as_markdown(parts: list[dict[str, Any]]) -> str:
    chunks: list[str] = []
    for p in parts:
        if not isinstance(p, dict):
            continue
        pt = p.get("type")
        if pt == "text" and p.get("text"):
            chunks.append(str(p["text"]))
        elif pt == "mention":
            chunks.append(f"@{p.get('label') or p.get('target_id') or ''}")
        elif pt == "image":
            chunks.append(f"![{p.get('name') or '图片'}]")
        elif pt == "file":
            chunks.append(f"[文件: {p.get('name') or 'file'}]")
        elif pt == "voice":
            tr = str(p.get("transcript") or "").strip()
            chunks.append(f"[语音: {tr}]" if tr else "[语音]")
        elif pt == "sticker":
            chunks.append(f"[表情: {p.get('label') or p.get('id') or ''}]")
        elif pt == "notice" and p.get("text"):
            chunks.append(f"*{p['text']}*")
    return " ".join(chunks).strip()


def _extract_poke_suffix(principal_row: Any, config: AppConfig | None = None) -> str:
    """Safely extract optional `meta.poke_suffix` (DB meta with config.agents[].meta fallback)."""
    suffix_raw: Any = None
    try:
        meta_raw = principal_row["meta_json"]
    except (KeyError, IndexError, TypeError):
        meta_raw = None
    if meta_raw:
        try:
            meta = json.loads(meta_raw)
            if isinstance(meta, dict):
                suffix_raw = meta.get("poke_suffix")
        except (TypeError, ValueError):
            pass
    if not isinstance(suffix_raw, str) and config is not None:
        try:
            pid = str(principal_row["id"])
        except (KeyError, IndexError, TypeError):
            pid = ""
        if pid:
            entry = next(
                (a for a in config.agents if isinstance(a, dict) and a.get("id") == pid),
                None,
            )
            cfg_meta = entry.get("meta") if isinstance(entry, dict) and isinstance(entry.get("meta"), dict) else None
            if cfg_meta:
                suffix_raw = cfg_meta.get("poke_suffix")
    if not isinstance(suffix_raw, str):
        return ""
    cleaned = _CONTROL_CHARS_RE.sub("", suffix_raw).strip()
    return cleaned[:_MAX_POKE_SUFFIX_LEN]


def extract_mention_targets(parts: list[dict[str, Any]]) -> list[str]:
    """Return deduplicated target_ids from structured mention parts (and leading @id /cmd fallback)."""
    targets: list[str] = []
    seen: set[str] = set()
    for part in parts:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "mention":
            tid = str(part.get("target_id") or "").strip()
            if tid and tid not in seen:
                seen.add(tid)
                targets.append(tid)
    if not targets:
        for part in parts:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                text = str(part.get("text", "")).strip()
                m = _MENTION_COMMAND_RE.fullmatch(text)
                if m:
                    tid = m.group(1)
                    if tid not in seen:
                        targets.append(tid)
                break
    return targets


def parse_slash_command(parts: list[dict[str, Any]]) -> dict[str, str] | None:
    """Detect slash commands (/new, /stop, /model, /status), allowing leading mention parts."""
    for part in parts:
        ptype = part.get("type")
        if ptype == "mention":
            continue
        if ptype == "text":
            text = str(part.get("text", "")).strip()
            if not text:
                continue
            match = _COMMAND_RE.fullmatch(text)
            if match:
                return {"name": match.group(1), "args": (match.group(2) or "").strip()}
            m_mention = _MENTION_COMMAND_RE.fullmatch(text)
            if m_mention:
                return {"name": m_mention.group(2), "args": (m_mention.group(3) or "").strip()}
            return None
        return None
    return None


def serialize_principal(row: Any, *, online: bool, config: AppConfig | None = None) -> dict[str, Any]:
    return _serialize_principal_impl(row, online=online, config=config)


def serialize_handoff(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "room_id": row["room_id"],
        "room_kind": row["room_kind"],
        "target_principal_id": row["target_principal_id"],
        "from_seq": int(row["from_seq"]),
        "to_seq": int(row["to_seq"]),
        "reason": row["reason"],
        "status": row["status"],
        "created_at": row["created_at"],
        "acked_at": row["acked_at"],
    }


def serialize_message(row: Any) -> dict[str, Any]:
    try:
        parts = json.loads(row["parts_json"])
    except (TypeError, ValueError):
        parts = []
    try:
        bot_hop = int(row["bot_hop"] or 0)
    except (KeyError, IndexError, TypeError):
        bot_hop = 0
    return {
        "id": row["id"],
        "room_id": row["room_id"],
        "seq": row["seq"],
        "sender_id": row["sender_id"],
        "sender_kind": row["sender_kind"],
        "parts": parts,
        "reply_to_id": row["reply_to_id"],
        "client_msg_id": row["client_msg_id"],
        "version": row["version"],
        "retracted": bool(row["retracted"]),
        "bot_hop": bot_hop,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def build_reply_preview(row: Any | None) -> dict[str, Any] | None:
    if row is None:
        return None
    try:
        parts = json.loads(row["parts_json"])
    except (TypeError, ValueError):
        parts = []
    snippet = ""
    for part in parts:
        ptype = part.get("type")
        if ptype == "text":
            snippet = str(part.get("text", ""))[:120]
            break
        if ptype == "mention":
            label = str(part.get("label") or part.get("target_id") or "")
            snippet = f"@{label}" if label else ""
            # Continue if a text part follows for a richer preview.
            continue
        if ptype == "image":
            snippet = "[图片]"
            break
        if ptype == "voice":
            tr = part.get("transcript")
            snippet = f"[语音] {tr[:80]}" if isinstance(tr, str) and tr else "[语音]"
            break
        if ptype == "file":
            snippet = f"[文件] {part.get('name', '')}".strip()
            break
        if ptype == "sticker":
            snippet = f"[表情] {part.get('label', '')}".strip()
            break
        if ptype == "notice":
            snippet = str(part.get("text", ""))[:120]
            break
    return {
        "id": row["id"],
        "seq": row["seq"],
        "sender_id": row["sender_id"],
        "sender_kind": row["sender_kind"],
        "retracted": bool(row["retracted"]),
        "snippet": snippet,
    }


async def _read_json_object(request: web.Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except ValueError as exc:
        raise web.HTTPBadRequest(
            text='{"error":"invalid_json"}',
            content_type="application/json",
        ) from exc
    if not isinstance(data, dict):
        raise web.HTTPBadRequest(
            text='{"error":"expected_json_object"}',
            content_type="application/json",
        )
    return data


def _validate_and_normalize_parts(
    raw_parts: Any,
    *,
    db: Database,
    config: AppConfig,
    auth: AuthContext,
) -> tuple[list[dict[str, Any]], list[str]]:
    if not isinstance(raw_parts, list) or not raw_parts:
        raise ValueError("parts must be a non-empty list")
    if len(raw_parts) > _MAX_PARTS_PER_MSG:
        raise ValueError(f"parts cannot exceed {_MAX_PARTS_PER_MSG} items")

    normalized: list[dict[str, Any]] = []
    asset_ids: list[str] = []

    for item in raw_parts:
        if not isinstance(item, dict):
            raise ValueError("each part must be an object")
        ptype = item.get("type")

        if ptype == "text":
            text = item.get("text")
            if not isinstance(text, str) or not text:
                raise ValueError("text part requires non-empty string 'text'")
            if len(text) > _MAX_TEXT_CHARS:
                raise ValueError("text part exceeds maximum length")
            normalized.append({"type": "text", "text": text})

        elif ptype in {"image", "file", "voice"}:
            asset_id = item.get("asset_id")
            if not isinstance(asset_id, str) or not is_valid_asset_id(asset_id):
                raise ValueError(f"{ptype} part requires valid 'asset_id'")
            asset_row = db.get_asset(asset_id)
            if asset_row is None:
                raise ValueError(f"asset not found: {asset_id}")
            if not db.can_access_asset(asset_row, auth.principal_id):
                raise PermissionError(f"forbidden asset: {asset_id}")
            asset_ids.append(asset_id)

            if ptype == "image":
                part: dict[str, Any] = {
                    "type": "image",
                    "asset_id": asset_id,
                    "name": str(item.get("name") or asset_row["original_name"]),
                    "mime_type": str(asset_row["mime_type"]),
                    "size_bytes": int(asset_row["size_bytes"]),
                }
                for dim in ("width", "height"):
                    val = item.get(dim)
                    if val is None:
                        val = asset_row[dim]
                    if val is not None:
                        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                            raise ValueError(f"image.{dim} must be a non-negative integer")
                        part[dim] = val
                normalized.append(part)

            elif ptype == "file":
                normalized.append(
                    {
                        "type": "file",
                        "asset_id": asset_id,
                        "name": str(item.get("name") or asset_row["original_name"]),
                        "size_bytes": int(asset_row["size_bytes"]),
                        "mime_type": str(asset_row["mime_type"]),
                    }
                )

            else:  # voice
                duration_ms = item.get("duration_ms")
                if duration_ms is None:
                    duration_ms = asset_row["duration_ms"]
                if duration_ms is not None and (
                    isinstance(duration_ms, bool) or not isinstance(duration_ms, int) or duration_ms < 0
                ):
                    raise ValueError("voice.duration_ms must be a non-negative integer")
                stt_status = item.get("stt_status")
                if stt_status not in {"pending", "done", "failed", "disabled"}:
                    stt_status = "pending" if config.stt.enabled else "disabled"
                transcript = item.get("transcript")
                if transcript is not None and not isinstance(transcript, str):
                    raise ValueError("voice.transcript must be a string or null")
                normalized.append(
                    {
                        "type": "voice",
                        "asset_id": asset_id,
                        "duration_ms": duration_ms,
                        "mime_type": str(asset_row["mime_type"]),
                        "stt_status": stt_status,
                        "transcript": transcript,
                    }
                )

        elif ptype == "sticker":
            pack = item.get("pack")
            raw_file = item.get("file")
            if not isinstance(pack, str) or not is_valid_pack_name(pack):
                raise ValueError("sticker part requires valid 'pack'")
            if not isinstance(raw_file, str) or not raw_file or "\x00" in raw_file or "\\" in raw_file:
                raise ValueError("sticker part requires valid 'file'")
            if any(seg in ("..", ".") or seg.startswith(".") for seg in Path(raw_file).parts):
                raise ValueError("sticker part 'file' contains forbidden path segment")
            sticker_part: dict[str, Any] = {
                "type": "sticker",
                "pack": pack,
                "file": raw_file,
                "id": str(item.get("id") or Path(raw_file).stem),
                "label": str(item.get("label") or Path(raw_file).stem),
            }
            normalized.append(sticker_part)

        elif ptype == "mention":
            target_id = item.get("target_id")
            if not isinstance(target_id, str) or not target_id.strip():
                raise ValueError("mention part requires non-empty string 'target_id'")
            target_id = target_id.strip()
            if target_id == "all":
                label = str(item.get("label") or "全体成员").strip()[:32] or "全体成员"
            else:
                if not _PRINCIPAL_ID_RE.fullmatch(target_id):
                    raise ValueError(f"invalid mention target_id: {target_id}")
                target_row = db.get_principal(target_id)
                if target_row is None or str(target_row["kind"]) == "system":
                    raise ValueError(f"mention target not found: {target_id}")
                raw_label = item.get("label")
                label = (
                    raw_label.strip()[:32]
                    if isinstance(raw_label, str) and raw_label.strip()
                    else str(target_row["display_name"])[:32]
                )
            normalized.append({"type": "mention", "target_id": target_id, "label": label})

        elif ptype == "actions":
            raw_items = item.get("items")
            if not isinstance(raw_items, list) or not raw_items:
                raise ValueError("actions part requires non-empty 'items' array")
            if len(raw_items) > _MAX_ACTIONS_PER_ROW:
                raise ValueError(f"actions part supports at most {_MAX_ACTIONS_PER_ROW} buttons")
            btn_items: list[dict[str, str]] = []
            seen_ids: set[str] = set()
            for b in raw_items:
                if not isinstance(b, dict):
                    raise ValueError("invalid action item")
                bid = str(b.get("id") or "").strip()
                label = _CONTROL_CHARS_RE.sub("", str(b.get("label") or "").strip())[:24]
                style = str(b.get("style") or "default").strip().lower()
                if not _ACTION_ID_RE.fullmatch(bid):
                    raise ValueError(f"invalid action id: {bid}")
                if bid in seen_ids:
                    raise ValueError(f"duplicate action id: {bid}")
                seen_ids.add(bid)
                if not label:
                    raise ValueError("action item requires non-empty label")
                if style not in _ALLOWED_ACTION_STYLES:
                    style = "default"
                btn_items.append({"id": bid, "label": label, "style": style})
            normalized.append({"type": "actions", "items": btn_items})

        elif ptype == "notice":
            text = item.get("text")
            if not isinstance(text, str) or not text:
                raise ValueError("notice part requires non-empty string 'text'")
            if len(text) > _MAX_TEXT_CHARS:
                raise ValueError("notice part exceeds maximum length")
            level = str(item.get("level") or "info")
            if level not in _ALLOWED_NOTICE_LEVELS:
                raise ValueError("invalid notice level")
            normalized.append({"type": "notice", "level": level, "text": text})

        else:
            raise ValueError(f"unsupported part type: {ptype}")

    return normalized, asset_ids


def _parse_optional_query_int(request: web.Request, name: str, *, min_value: int = 0) -> int | None:
    raw = request.query.get(name)
    if raw is None or raw == "":
        return None
    try:
        value = int(raw)
    except ValueError as exc:
        raise web.HTTPBadRequest(
            text=json.dumps({"error": f"invalid_{name}"}),
            content_type="application/json",
        ) from exc
    if value < min_value:
        raise web.HTTPBadRequest(
            text=json.dumps({"error": f"invalid_{name}"}),
            content_type="application/json",
        )
    return value


def create_api_handlers(
    db: Database,
    config: AppConfig,
    ws_hub: WsHub,
    stt_queue: Any = None,
    reminder_scheduler: ReminderScheduler | None = None,
    job_manager: Any = None,
) -> dict[str, Any]:
    """Return a mapping of REST route handler callables bound to app dependencies."""

    poke_cooldowns: dict[tuple[str, str, str], int] = {}

    async def handle_pair(request: web.Request) -> web.Response:
        body = await _read_json_object(request)
        raw_code = body.get("code")
        if not isinstance(raw_code, str) or not raw_code.strip():
            return web.json_response({"error": "code_required"}, status=400)
        device_name_raw = body.get("device_name")
        device_name = device_name_raw.strip() if isinstance(device_name_raw, str) and device_name_raw.strip() else "Unnamed-Device"
        if len(device_name) > 100:
            device_name = device_name[:100]
        set_cookie = bool(body.get("set_cookie", True))

        try:
            raw_token, device_row = pair_device_with_code(
                db,
                raw_code=raw_code,
                device_name=device_name,
            )
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=401)

        owner_row = db.get_principal("owner")
        resp = web.json_response(
            {
                "token": raw_token,
                "device": serialize_device(device_row),
                "principal": serialize_principal(owner_row, online=ws_hub.is_online("owner")) if owner_row is not None else None,
            },
            status=201,
        )
        if set_cookie:
            set_session_cookie(resp, request, raw_token)
        return resp

    async def handle_logout(request: web.Request) -> web.Response:
        auth = get_auth(request)
        if auth.device_id is not None:
            db.revoke_device(auth.device_id, principal_id=auth.principal_id)
            await ws_hub.disconnect_device(auth.device_id, message="logged_out")
        resp = web.json_response({"ok": True})
        clear_session_cookie(resp)
        return resp

    async def handle_me(request: web.Request) -> web.Response:
        auth = get_auth(request)
        principal_row = db.get_principal(auth.principal_id)
        if principal_row is None:
            return web.json_response({"error": "principal_not_found"}, status=404)
        device_data = None
        if auth.device_id is not None:
            dev_row = db.query_one(
                "SELECT id, principal_id, device_name, last_seen_at, revoked_at, created_at FROM devices WHERE id = ?",
                (auth.device_id,),
            )
            if dev_row is not None:
                device_data = serialize_device(dev_row)
        return web.json_response(
            {
                "principal": serialize_principal(principal_row, online=ws_hub.is_online(auth.principal_id), config=config),
                "device": device_data,
                "auth_method": auth.auth_method,
            }
        )

    async def handle_patch_me_profile(request: web.Request) -> web.Response:
        """Allow any authenticated principal to update ONLY its own safe profile fields."""
        auth = get_auth(request)
        body = await _read_json_object(request)
        allowed_fields = {"display_name", "avatar_asset_id", "avatar_emoji", "poke_suffix"}
        if not set(body.keys()).issubset(allowed_fields):
            return web.json_response({"error": "forbidden_field"}, status=403)
        if not body:
            current = db.get_principal(auth.principal_id)
            if current is None:
                return web.json_response({"error": "principal_not_found"}, status=404)
            return web.json_response(
                {"principal": serialize_principal(current, online=ws_hub.is_online(auth.principal_id), config=config)}
            )

        updates: dict[str, Any] = {}
        if "display_name" in body:
            dn = body["display_name"]
            if not isinstance(dn, str):
                return web.json_response({"error": "invalid_display_name"}, status=400)
            cleaned_dn = re.sub(r"[\x00-\x1f\x7f]+", " ", dn).strip()
            if not cleaned_dn:
                return web.json_response({"error": "invalid_display_name"}, status=400)
            if len(cleaned_dn) > 32:
                return web.json_response({"error": "display_name_too_long"}, status=400)
            updates["display_name"] = cleaned_dn

        if "avatar_asset_id" in body:
            aid = body["avatar_asset_id"]
            if aid is None or aid == "":
                updates["avatar_asset_id"] = None
            elif not isinstance(aid, str) or not is_valid_asset_id(aid):
                return web.json_response({"error": "invalid_avatar_asset_id"}, status=400)
            else:
                asset_row = db.get_asset(aid)
                if asset_row is None:
                    return web.json_response({"error": "invalid_avatar_asset_id"}, status=400)
                if not db.can_access_asset(asset_row, auth.principal_id):
                    return web.json_response({"error": "forbidden_asset"}, status=403)
                if str(asset_row["mime_type"]).lower() not in ALLOWED_AVATAR_MIMES:
                    return web.json_response({"error": "avatar_must_be_image"}, status=400)
                updates["avatar_asset_id"] = aid

        if "avatar_emoji" in body:
            em = body["avatar_emoji"]
            if em is None:
                updates["avatar_emoji"] = None
            elif not isinstance(em, str):
                return web.json_response({"error": "invalid_avatar_emoji"}, status=400)
            else:
                cleaned = em.strip()
                if len(cleaned) > MAX_AVATAR_EMOJI_LEN:
                    return web.json_response({"error": "avatar_emoji_too_long"}, status=400)
                updates["avatar_emoji"] = cleaned or None

        if "poke_suffix" in body:
            ps_raw = body["poke_suffix"]
            if ps_raw is None:
                cleaned_ps = ""
            elif not isinstance(ps_raw, str):
                return web.json_response({"error": "invalid_poke_suffix"}, status=400)
            else:
                cleaned_ps = _CONTROL_CHARS_RE.sub("", ps_raw).strip()
                if len(cleaned_ps) > _MAX_POKE_SUFFIX_LEN:
                    return web.json_response({"error": "poke_suffix_too_long"}, status=400)
            current_row = db.get_principal(auth.principal_id)
            if current_row is None:
                return web.json_response({"error": "principal_not_found"}, status=404)
            merged_meta: dict[str, Any] = {}
            raw_meta_json = current_row["meta_json"]
            if raw_meta_json:
                try:
                    parsed_meta = json.loads(raw_meta_json)
                    if isinstance(parsed_meta, dict):
                        merged_meta = dict(parsed_meta)
                except (TypeError, ValueError):
                    merged_meta = {}
            # Store "" explicitly when cleared so it cleanly overrides config.agents[].meta.poke_suffix.
            merged_meta["poke_suffix"] = cleaned_ps
            updates["meta_json"] = json.dumps(merged_meta, ensure_ascii=False)

        updated = db.update_principal(auth.principal_id, updates)
        if updated is None:
            return web.json_response({"error": "principal_not_found"}, status=404)
        await ws_hub.broadcast_principal_updated(updated)
        return web.json_response(
            {"principal": serialize_principal(updated, online=ws_hub.is_online(auth.principal_id), config=config)}
        )

    async def handle_patch_me_status(request: web.Request) -> web.Response:
        """Allow any authenticated principal to set/clear ONLY its own custom status/mood."""
        auth = get_auth(request)
        body = await _read_json_object(request)
        try:
            updates, is_clear = validate_status_payload(body)
        except PermissionError:
            return web.json_response({"error": "forbidden_field"}, status=403)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        updated = db.update_principal(auth.principal_id, updates)
        if updated is None:
            return web.json_response({"error": "principal_not_found"}, status=404)

        expires_at = None if is_clear else updates.get("status_expires_at")
        ws_hub.schedule_status_expiry(auth.principal_id, expires_at)
        await ws_hub.broadcast_principal_updated(updated)
        return web.json_response(
            {
                "principal": serialize_principal(updated, online=ws_hub.is_online(auth.principal_id), config=config),
                "presets": STATUS_PRESETS,
            }
        )

    async def handle_create_pairing_code(request: web.Request) -> web.Response:
        require_owner(request)
        body: dict[str, Any] = {}
        if request.content_length and request.content_length > 0:
            body = await _read_json_object(request)
        ttl_seconds = body.get("ttl_seconds", 300)
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not (1 <= ttl_seconds <= 3600):
            return web.json_response({"error": "invalid_ttl_seconds"}, status=400)
        server_url = body.get("server_url")
        if not isinstance(server_url, str) or not server_url.strip():
            server_url = f"{request.scheme}://{request.host}"
        issued = create_pairing_code(db, ttl_seconds=ttl_seconds, server_url=server_url)
        return web.json_response(issued, status=201)

    async def handle_list_devices(request: web.Request) -> web.Response:
        auth = require_owner(request)
        rows = db.list_devices(auth.principal_id)
        return web.json_response({"devices": [serialize_device(r) for r in rows]})

    async def handle_revoke_device(request: web.Request) -> web.Response:
        auth = require_owner(request)
        device_id = request.match_info.get("id", "")
        if not device_id:
            return web.json_response({"error": "invalid_device_id"}, status=400)
        revoked = db.revoke_device(device_id, principal_id=auth.principal_id)
        if revoked is None:
            return web.json_response({"error": "not_found"}, status=404)
        await ws_hub.disconnect_device(device_id, message="device_revoked")
        return web.json_response({"device": serialize_device(revoked)})

    async def handle_list_principals(request: web.Request) -> web.Response:
        get_auth(request)
        rows = db.list_principals()
        return web.json_response(
            {
                "principals": [
                    serialize_principal(r, online=ws_hub.is_online(str(r["id"])), config=config)
                    for r in rows
                ]
            }
        )

    async def handle_patch_me_commands(request: web.Request) -> web.Response:
        auth = get_auth(request)
        if auth.principal_kind != "agent":
            return web.json_response({"error": "agent_only"}, status=403)
        body = await _read_json_object(request)
        try:
            cmds = _validate_bot_commands(body.get("commands", []))
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        existing = db.get_principal(auth.principal_id)
        if existing is None:
            return web.json_response({"error": "not_found"}, status=404)
        meta = db._parse_principal_meta(existing["meta_json"])
        meta["commands"] = cmds
        updated = db.update_principal(auth.principal_id, {"meta_json": json.dumps(meta, ensure_ascii=False)})
        assert updated is not None
        await ws_hub.broadcast_principal_updated(updated)
        return web.json_response(
            {
                "ok": True,
                "commands": cmds,
                "principal": serialize_principal(updated, online=ws_hub.is_online(auth.principal_id), config=config),
            }
        )

    async def handle_create_principal(request: web.Request) -> web.Response:
        body = await _read_json_object(request)
        requested_role = str(body.get("role") or "agent").strip().lower()
        if requested_role not in {"agent", "bot"}:
            return web.json_response({"error": "invalid_role"}, status=400)
        _require_owner_or_ai_agent_for_bot_mgmt(request, db, target_role=requested_role)

        principal_id = body.get("id")
        if not isinstance(principal_id, str) or not _PRINCIPAL_ID_RE.fullmatch(principal_id):
            return web.json_response({"error": "invalid_principal_id"}, status=400)
        if principal_id in {"owner", "system"}:
            return web.json_response({"error": "reserved_principal_id"}, status=409)
        display_name = body.get("display_name")
        if not isinstance(display_name, str) or not display_name.strip():
            return web.json_response({"error": "display_name_required"}, status=400)

        avatar_asset_id = body.get("avatar_asset_id")
        if avatar_asset_id is not None:
            if not isinstance(avatar_asset_id, str) or db.get_asset(avatar_asset_id) is None:
                return web.json_response({"error": "invalid_avatar_asset_id"}, status=400)

        avatar_emoji = body.get("avatar_emoji") if isinstance(body.get("avatar_emoji"), str) else None
        description = body.get("description") if isinstance(body.get("description"), str) else None
        meta_raw = body.get("meta")
        meta_obj = dict(meta_raw) if isinstance(meta_raw, dict) else {}
        if requested_role == "bot":
            meta_obj["role"] = "bot"
        elif "role" in meta_obj and meta_obj["role"] == "bot":
            meta_obj["role"] = "bot"
        if "commands" in body:
            try:
                meta_obj["commands"] = _validate_bot_commands(body.get("commands"))
            except ValueError as exc:
                return web.json_response({"error": str(exc)}, status=400)
        meta_json = json.dumps(meta_obj, ensure_ascii=False) if meta_obj else None

        if db.get_principal(principal_id) is not None:
            return web.json_response({"error": "principal_exists"}, status=409)

        raw_token = generate_agent_token()
        p_row, r_row = db.create_agent_principal(
            principal_id=principal_id,
            display_name=display_name.strip(),
            token_hash=hash_token(raw_token),
            avatar_asset_id=avatar_asset_id,
            avatar_emoji=avatar_emoji,
            description=description,
            meta_json=meta_json,
        )
        await ws_hub.broadcast_principal_updated(p_row)
        await ws_hub.broadcast_room_event("room.created", r_row)
        return web.json_response(
            {
                "principal": serialize_principal(p_row, online=False, config=config),
                "room": {
                    "id": r_row["id"],
                    "kind": r_row["kind"],
                    "dm_key": r_row["dm_key"],
                    "peer_id": r_row["peer_id"],
                    "pinned": bool(r_row["pinned"]),
                    "last_seq": int(r_row["last_seq"]),
                    "created_at": r_row["created_at"],
                },
                "token": raw_token,
            },
            status=201,
        )

    async def handle_patch_principal(request: web.Request) -> web.Response:
        principal_id = request.match_info.get("id", "")
        existing = db.get_principal(principal_id)
        if existing is None:
            return web.json_response({"error": "not_found"}, status=404)
        existing_meta = db._parse_principal_meta(existing["meta_json"])
        existing_role = "bot" if db._is_bot_meta(existing_meta) else str(existing["kind"])
        _auth, is_owner = _require_owner_or_ai_agent_for_bot_mgmt(request, db, target_role=existing_role)

        body = await _read_json_object(request)
        updates: dict[str, Any] = {}
        if "display_name" in body:
            dn = body["display_name"]
            if not isinstance(dn, str) or not dn.strip():
                return web.json_response({"error": "invalid_display_name"}, status=400)
            updates["display_name"] = dn.strip()
        if "avatar_asset_id" in body:
            aid = body["avatar_asset_id"]
            if aid is not None and (not isinstance(aid, str) or db.get_asset(aid) is None):
                return web.json_response({"error": "invalid_avatar_asset_id"}, status=400)
            updates["avatar_asset_id"] = aid
        if "avatar_emoji" in body:
            em = body["avatar_emoji"]
            if em is not None and not isinstance(em, str):
                return web.json_response({"error": "invalid_avatar_emoji"}, status=400)
            updates["avatar_emoji"] = em
        if "description" in body:
            desc = body["description"]
            if desc is not None and not isinstance(desc, str):
                return web.json_response({"error": "invalid_description"}, status=400)
            updates["description"] = desc
        if "enabled" in body:
            en = body["enabled"]
            if not isinstance(en, bool):
                return web.json_response({"error": "invalid_enabled"}, status=400)
            if principal_id == "owner" and not en:
                return web.json_response({"error": "cannot_disable_owner"}, status=400)
            updates["enabled"] = 1 if en else 0

        next_meta: dict[str, Any] | None = None
        if "meta" in body:
            if not is_owner:
                return web.json_response({"error": "forbidden"}, status=403)
            meta = body["meta"]
            if meta is not None and not isinstance(meta, dict):
                return web.json_response({"error": "invalid_meta"}, status=400)
            next_meta = dict(meta) if meta is not None else {}
        if "role" in body:
            new_role = str(body["role"] or "").strip().lower()
            if new_role not in {"agent", "bot"}:
                return web.json_response({"error": "invalid_role"}, status=400)
            if not is_owner and new_role != "bot":
                return web.json_response({"error": "forbidden"}, status=403)
            if next_meta is None:
                next_meta = dict(existing_meta)
            next_meta["role"] = new_role
        if "commands" in body:
            try:
                validated_cmds = _validate_bot_commands(body.get("commands"))
            except ValueError as exc:
                return web.json_response({"error": str(exc)}, status=400)
            if next_meta is None:
                next_meta = dict(existing_meta)
            next_meta["commands"] = validated_cmds
        if next_meta is not None:
            updates["meta_json"] = json.dumps(next_meta, ensure_ascii=False)

        updated = db.update_principal(principal_id, updates)
        assert updated is not None
        if updates.get("enabled") == 0:
            await ws_hub.disconnect_principal(principal_id, message="principal_disabled")
        else:
            await ws_hub.broadcast_principal_updated(updated)
        return web.json_response(
            {"principal": serialize_principal(updated, online=ws_hub.is_online(principal_id), config=config)}
        )

    async def handle_delete_principal(request: web.Request) -> web.Response:
        principal_id = request.match_info.get("id", "")
        existing = db.get_principal(principal_id)
        if existing is None:
            return web.json_response({"error": "not_found"}, status=404)
        if principal_id in {"owner", "system"}:
            return web.json_response({"error": "reserved_principal_id"}, status=400)
        existing_meta = db._parse_principal_meta(existing["meta_json"])
        existing_role = "bot" if db._is_bot_meta(existing_meta) else str(existing["kind"])
        _require_owner_or_ai_agent_for_bot_mgmt(request, db, target_role=existing_role)

        dm_rooms_before = [
            entry["row"]
            for entry in db.list_rooms_for_principal("owner")
            if str(entry["row"]["kind"]) == "dm" and str(entry["peer_id"]) == principal_id
        ]
        group_rooms_before = [
            entry["row"]
            for entry in db.list_rooms_for_principal(principal_id)
            if str(entry["row"]["kind"]) == "group"
        ]
        await ws_hub.disconnect_principal(principal_id, message="principal_deleted")
        outcome, updated = db.delete_or_archive_principal(principal_id)
        if outcome == "not_found":
            return web.json_response({"error": "not_found"}, status=404)
        for dm_row in dm_rooms_before:
            await ws_hub.broadcast_room_event("room.removed", dm_row, extra_recipients=["owner"])
        for grp_row in group_rooms_before:
            fresh_grp = db.get_room(str(grp_row["id"]))
            if fresh_grp is not None:
                await ws_hub.broadcast_room_event("room.updated", fresh_grp)
        if updated is not None:
            await ws_hub.broadcast_principal_updated(updated)
        return web.json_response({"ok": True, "id": principal_id, "mode": outcome})

    async def handle_rotate_principal_token(request: web.Request) -> web.Response:
        principal_id = request.match_info.get("id", "")
        existing = db.get_principal(principal_id)
        if existing is None:
            return web.json_response({"error": "not_found"}, status=404)
        if existing["kind"] != "agent":
            return web.json_response({"error": "not_an_agent"}, status=400)
        existing_role = "bot" if db._is_bot_meta(db._parse_principal_meta(existing["meta_json"])) else "agent"
        _require_owner_or_ai_agent_for_bot_mgmt(request, db, target_role=existing_role)

        new_token = generate_agent_token()
        updated = db.set_principal_token_hash(principal_id, hash_token(new_token))
        assert updated is not None
        await ws_hub.disconnect_principal(principal_id, message="token_rotated")
        return web.json_response(
            {
                "principal": serialize_principal(updated, online=ws_hub.is_online(principal_id), config=config),
                "token": new_token,
            }
        )

    async def handle_list_rooms(request: web.Request) -> web.Response:
        auth = get_auth(request)
        return web.json_response({"rooms": ws_hub.build_rooms_payload(auth.principal_id)})

    async def handle_create_room(request: web.Request) -> web.Response:
        auth = get_auth(request)
        body = await _read_json_object(request)
        kind = str(body.get("kind") or "group").strip().lower()

        if kind == "dm":
            peer_id = body.get("peer_id")
            if not isinstance(peer_id, str) or not peer_id.strip():
                return web.json_response({"error": "peer_id_required"}, status=400)
            peer_id = peer_id.strip()
            peer_row = db.get_principal(peer_id)
            if peer_row is None or str(peer_row["kind"]) == "system":
                return web.json_response({"error": "peer_not_found"}, status=404)
            room_row, created = db.ensure_dm_room(auth.principal_id, peer_id, peer_id=peer_id)
            if created:
                await ws_hub.broadcast_room_event("room.created", room_row)
            return web.json_response(
                {"room": ws_hub.serialize_room(room_row, viewer_id=auth.principal_id), "created": created},
                status=201 if created else 200,
            )

        if kind != "group":
            return web.json_response({"error": "invalid_room_kind"}, status=400)

        require_owner(request)
        name_raw = body.get("name")
        if not isinstance(name_raw, str) or not name_raw.strip():
            return web.json_response({"error": "room_name_required"}, status=400)
        member_ids_raw = body.get("member_ids", [])
        if not isinstance(member_ids_raw, list) or not all(isinstance(m, str) for m in member_ids_raw):
            return web.json_response({"error": "invalid_member_ids"}, status=400)
        trigger_mode = str(body.get("trigger_mode") or "mention_only").strip()
        if trigger_mode not in {"mention_only", "free_chat"}:
            return web.json_response({"error": "invalid_trigger_mode"}, status=400)
        max_bot_hops_raw = body.get("max_bot_hops", 5)
        if isinstance(max_bot_hops_raw, bool) or not isinstance(max_bot_hops_raw, int) or not (1 <= max_bot_hops_raw <= 20):
            return web.json_response({"error": "invalid_max_bot_hops"}, status=400)

        try:
            room_row = db.create_group_room(
                name=name_raw.strip(),
                member_ids=member_ids_raw,
                creator_id=auth.principal_id,
                trigger_mode=trigger_mode,
                max_bot_hops=max_bot_hops_raw,
            )
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        await ws_hub.broadcast_room_event("room.created", room_row)
        return web.json_response(
            {"room": ws_hub.serialize_room(room_row, viewer_id=auth.principal_id), "created": True},
            status=201,
        )

    async def handle_patch_room(request: web.Request) -> web.Response:
        auth = require_owner(request)
        room_id = request.match_info.get("id", "")
        room_row = db.get_room(room_id)
        if room_row is None:
            return web.json_response({"error": "room_not_found"}, status=404)

        body = await _read_json_object(request)
        updates: dict[str, Any] = {}
        is_group = str(room_row["kind"]) == "group"

        if "name" in body:
            if not is_group:
                return web.json_response({"error": "not_a_group_room"}, status=400)
            dn = body["name"]
            if not isinstance(dn, str) or not dn.strip() or len(dn.strip()) > 64:
                return web.json_response({"error": "invalid_room_name"}, status=400)
            updates["name"] = dn.strip()

        if "trigger_mode" in body:
            if not is_group:
                return web.json_response({"error": "not_a_group_room"}, status=400)
            tm = body["trigger_mode"]
            if tm not in {"mention_only", "free_chat"}:
                return web.json_response({"error": "invalid_trigger_mode"}, status=400)
            updates["trigger_mode"] = tm

        if "max_bot_hops" in body:
            if not is_group:
                return web.json_response({"error": "not_a_group_room"}, status=400)
            mh = body["max_bot_hops"]
            if isinstance(mh, bool) or not isinstance(mh, int) or not (1 <= mh <= 20):
                return web.json_response({"error": "invalid_max_bot_hops"}, status=400)
            updates["max_bot_hops"] = mh

        if "pinned" in body:
            if not isinstance(body["pinned"], bool):
                return web.json_response({"error": "invalid_pinned"}, status=400)
            updates["pinned"] = 1 if body["pinned"] else 0

        updated = db.update_room(room_id, updates)
        assert updated is not None
        await ws_hub.broadcast_room_event("room.updated", updated)
        return web.json_response({"room": ws_hub.serialize_room(updated, viewer_id=auth.principal_id)})

    async def handle_add_room_member(request: web.Request) -> web.Response:
        auth = require_owner(request)
        room_id = request.match_info.get("id", "")
        room_row = db.get_room(room_id)
        if room_row is None:
            return web.json_response({"error": "room_not_found"}, status=404)
        if str(room_row["kind"]) != "group":
            return web.json_response({"error": "not_a_group_room"}, status=400)

        body = await _read_json_object(request)
        target_ids: list[str] = []
        if isinstance(body.get("principal_id"), str) and body["principal_id"].strip():
            target_ids.append(body["principal_id"].strip())
        elif isinstance(body.get("member_ids"), list) and all(isinstance(x, str) for x in body["member_ids"]):
            target_ids.extend(x.strip() for x in body["member_ids"] if x.strip())
        else:
            return web.json_response({"error": "principal_id_required"}, status=400)

        added_ids: list[str] = []
        for pid in dict.fromkeys(target_ids):
            try:
                added = db.add_room_member(room_id, pid)
                if added:
                    added_ids.append(pid)
            except ValueError as exc:
                return web.json_response({"error": str(exc)}, status=400)

        latest_room = db.get_room(room_id)
        assert latest_room is not None
        if added_ids:
            names = []
            for pid in added_ids:
                prow = db.get_principal(pid)
                names.append(str(prow["display_name"]) if prow is not None else pid)
            notice_row, _ = db.insert_message(
                room_id=room_id,
                sender_id="system",
                sender_kind="system",
                parts=[{"type": "notice", "level": "info", "text": f"已邀请 {'、'.join(names)} 加入群聊"}],
            )
            latest_room = db.get_room(room_id) or latest_room
            await ws_hub.broadcast_room_event("room.updated", latest_room)
            await ws_hub.broadcast_message_created(
                latest_room,
                serialize_message(notice_row),
                None,
                None,
                sender_display_name="System",
            )
        return web.json_response(
            {
                "room": ws_hub.serialize_room(latest_room, viewer_id=auth.principal_id),
                "added": added_ids,
            }
        )

    async def handle_remove_room_member(request: web.Request) -> web.Response:
        auth = require_owner(request)
        room_id = request.match_info.get("id", "")
        principal_id = request.match_info.get("principal_id", "").strip()
        room_row = db.get_room(room_id)
        if room_row is None:
            return web.json_response({"error": "room_not_found"}, status=404)
        if str(room_row["kind"]) != "group":
            return web.json_response({"error": "not_a_group_room"}, status=400)
        if not principal_id:
            return web.json_response({"error": "invalid_principal_id"}, status=400)

        try:
            removed = db.remove_room_member(room_id, principal_id)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        latest_room = db.get_room(room_id)
        assert latest_room is not None
        if removed:
            prow = db.get_principal(principal_id)
            disp = str(prow["display_name"]) if prow is not None else principal_id
            notice_row, _ = db.insert_message(
                room_id=room_id,
                sender_id="system",
                sender_kind="system",
                parts=[{"type": "notice", "level": "info", "text": f"{disp} 已移出群聊"}],
            )
            latest_room = db.get_room(room_id) or latest_room
            await ws_hub.broadcast_room_event("room.removed", latest_room, extra_recipients=[principal_id])
            await ws_hub.broadcast_room_event("room.updated", latest_room)
            await ws_hub.broadcast_message_created(
                latest_room,
                serialize_message(notice_row),
                None,
                None,
                sender_display_name="System",
            )
        return web.json_response(
            {
                "room": ws_hub.serialize_room(latest_room, viewer_id=auth.principal_id),
                "removed": removed,
            }
        )

    async def handle_list_messages(request: web.Request) -> web.Response:
        auth = get_auth(request)
        room_id = request.match_info.get("id", "")
        room_row = db.get_room(room_id)
        if room_row is None:
            return web.json_response({"error": "room_not_found"}, status=404)
        if not db.is_principal_in_room(room_id, auth.principal_id):
            return web.json_response({"error": "forbidden"}, status=403)

        before_seq = _parse_optional_query_int(request, "before_seq", min_value=1)
        after_seq = _parse_optional_query_int(request, "after_seq", min_value=0)
        limit_raw = _parse_optional_query_int(request, "limit", min_value=1)
        limit = 50 if limit_raw is None else min(200, limit_raw)

        rows = db.list_messages(room_id, before_seq=before_seq, after_seq=after_seq, limit=limit)
        reply_ids = [str(r["reply_to_id"]) for r in rows if r["reply_to_id"]]
        reply_map = db.get_messages_by_ids(room_id, reply_ids)
        reactions_map = db.get_reactions_for_messages(room_id, [str(r["id"]) for r in rows])

        serialized = []
        for r in rows:
            item = serialize_message(r)
            item["reply_preview"] = build_reply_preview(reply_map.get(str(r["reply_to_id"]))) if r["reply_to_id"] else None
            item["reactions"] = reactions_map.get(str(r["id"]), [])
            serialized.append(item)

        has_more = False
        if rows:
            if after_seq is not None and before_seq is None:
                has_more = int(rows[-1]["seq"]) < int(room_row["last_seq"])
            elif before_seq is not None or after_seq is None:
                has_more = int(rows[0]["seq"]) > 1

        return web.json_response(
            {
                "room_id": room_id,
                "messages": serialized,
                "last_seq": int(room_row["last_seq"]),
                "has_more": has_more,
            }
        )

    async def handle_send_message(request: web.Request) -> web.Response:
        auth = get_auth(request)
        room_id = request.match_info.get("id", "")
        room_row = db.get_room(room_id)
        if room_row is None:
            return web.json_response({"error": "room_not_found"}, status=404)
        if not db.is_principal_in_room(room_id, auth.principal_id):
            return web.json_response({"error": "forbidden"}, status=403)

        body = await _read_json_object(request)
        try:
            parts, asset_ids = _validate_and_normalize_parts(
                body.get("parts"),
                db=db,
                config=config,
                auth=auth,
            )
        except PermissionError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        requested_sender_kind = body.get("sender_kind")
        if requested_sender_kind is None:
            sender_kind = auth.principal_kind
        elif requested_sender_kind == "system":
            if not all(p["type"] == "notice" for p in parts):
                return web.json_response({"error": "system_sender_requires_notice_parts"}, status=403)
            sender_kind = "system"
        elif requested_sender_kind == auth.principal_kind:
            sender_kind = auth.principal_kind
        else:
            return web.json_response({"error": "sender_kind_mismatch"}, status=403)

        client_msg_id = body.get("client_msg_id")
        if client_msg_id is not None:
            if not isinstance(client_msg_id, str) or not client_msg_id.strip() or len(client_msg_id) > 128:
                return web.json_response({"error": "invalid_client_msg_id"}, status=400)
            client_msg_id = client_msg_id.strip()

        reply_to_id = body.get("reply_to_id")
        if reply_to_id is not None:
            if not isinstance(reply_to_id, str) or not reply_to_id.strip():
                return web.json_response({"error": "invalid_reply_to_id"}, status=400)
            reply_to_id = reply_to_id.strip()

        command = parse_slash_command(parts) if sender_kind != "system" else None
        mentioned_targets = extract_mention_targets(parts) if sender_kind != "system" else []

        # Intentionally ignore any client-supplied bot_hop / hop_count; server computes it atomically.
        try:
            outcome = db.insert_message_with_dispatch(
                room_id=room_id,
                sender_id=auth.principal_id,
                sender_kind=sender_kind,
                parts=parts,
                reply_to_id=reply_to_id,
                client_msg_id=client_msg_id,
                asset_ids=asset_ids,
                mentioned_targets=mentioned_targets,
                command_name=command["name"] if command else None,
            )
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except LookupError:
            return web.json_response({"error": "room_not_found"}, status=404)

        msg_row = outcome["row"]
        created = bool(outcome["created"])
        dispatch_targets: list[str] = list(outcome.get("dispatch_targets") or [])
        extra_notices = outcome.get("extra_notices") or []
        member_ids = outcome.get("member_ids") or db.get_room_member_ids(room_id)
        updated_room_row = outcome.get("room_row") or room_row

        msg_dict = serialize_message(msg_row)
        reply_row = db.get_message(str(msg_row["reply_to_id"])) if msg_row["reply_to_id"] else None
        reply_preview = build_reply_preview(reply_row)

        handoff_dict: dict[str, Any] | None = None
        handoffs_list: list[dict[str, Any]] = []
        if created:
            await ws_hub.broadcast_message_created(
                updated_room_row,
                msg_dict,
                reply_preview,
                command,
                sender_display_name=auth.display_name,
                mentions=mentioned_targets,
                dispatch_targets=dispatch_targets,
                member_ids=member_ids,
            )
            for nrow in extra_notices:
                await ws_hub.broadcast_message_created(
                    updated_room_row,
                    serialize_message(nrow),
                    None,
                    None,
                    sender_display_name="System",
                    mentions=[],
                    dispatch_targets=[],
                    member_ids=member_ids,
                )
            if stt_queue is not None:
                stt_queue.enqueue_message(room_id, str(msg_dict["id"]), msg_dict["parts"])

            # /new session handoff tickets (DM: peer agent; Group: mentioned agents or all enabled agents).
            if (
                auth.principal_kind == "human"
                and command is not None
                and command.get("name") == "new"
            ):
                if str(updated_room_row["kind"]) == "dm":
                    dm_target = next((m for m in member_ids if m != auth.principal_id), None)
                    handoff_targets = [dm_target] if dm_target else []
                else:
                    handoff_targets = list(dispatch_targets)

                for target_id in handoff_targets:
                    target_row = db.get_principal(target_id)
                    if target_row is None or str(target_row["kind"]) != "agent":
                        continue
                    handoff_row = db.create_handoff_for_new_command(
                        room_id=room_id,
                        target_principal_id=target_id,
                        before_seq=int(msg_row["seq"]) - 1,
                        reason="new_command",
                    )
                    if handoff_row is not None:
                        hd = serialize_handoff(handoff_row)
                        handoffs_list.append(hd)
                        await ws_hub.broadcast_session_closed(target_id, hd)
                if handoffs_list:
                    handoff_dict = handoffs_list[0]

        return web.json_response(
            {
                "message": msg_dict,
                "reply_preview": reply_preview,
                "command": command,
                "dispatch_targets": dispatch_targets,
                "handoff": handoff_dict,
                "handoffs": handoffs_list,
                "brake_triggered": bool(outcome.get("brake_triggered")),
                "created": created,
            },
            status=201 if created else 200,
        )

    async def handle_mark_read(request: web.Request) -> web.Response:
        auth = get_auth(request)
        room_id = request.match_info.get("id", "")
        room_row = db.get_room(room_id)
        if room_row is None:
            return web.json_response({"error": "room_not_found"}, status=404)
        if not db.is_principal_in_room(room_id, auth.principal_id):
            return web.json_response({"error": "forbidden"}, status=403)

        body = await _read_json_object(request)
        last_read_seq = body.get("last_read_seq")
        if isinstance(last_read_seq, bool) or not isinstance(last_read_seq, int) or last_read_seq < 0:
            return web.json_response({"error": "invalid_last_read_seq"}, status=400)

        effective_seq, changed = db.advance_read_cursor(room_id, auth.principal_id, last_read_seq)
        if changed:
            await ws_hub.broadcast_read_updated(room_row, auth.principal_id, effective_seq)

        updated_room = db.get_room(room_id)
        last_seq = int(updated_room["last_seq"]) if updated_room is not None else effective_seq
        return web.json_response(
            {
                "room_id": room_id,
                "principal_id": auth.principal_id,
                "last_read_seq": effective_seq,
                "unread_count": max(0, last_seq - effective_seq),
            }
        )

    async def handle_search_messages(request: web.Request) -> web.Response:
        auth = get_auth(request)
        room_id = request.match_info.get("id", "")
        room_row = db.get_room(room_id)
        if room_row is None:
            return web.json_response({"error": "room_not_found"}, status=404)
        if not db.is_principal_in_room(room_id, auth.principal_id):
            return web.json_response({"error": "forbidden"}, status=403)

        q = str(request.query.get("q") or "").strip()
        limit_raw = _parse_optional_query_int(request, "limit", min_value=1)
        limit = 30 if limit_raw is None else min(100, limit_raw)
        if not q:
            return web.json_response(
                {
                    "room_id": room_id,
                    "query": "",
                    "engine": "fts5" if db.fts_enabled else "like",
                    "results": [],
                }
            )

        matches = db.search_messages(room_id, q, limit=limit)
        reactions_map = db.get_reactions_for_messages(
            room_id,
            [str(entry["row"]["id"]) for entry in matches],
        )
        results = []
        for entry in matches:
            msg_dict = serialize_message(entry["row"])
            msg_dict["reactions"] = reactions_map.get(str(entry["row"]["id"]), [])
            results.append(
                {
                    "message": msg_dict,
                    "snippet": entry["snippet"],
                }
            )
        return web.json_response(
            {
                "room_id": room_id,
                "query": q,
                "engine": f"fts5:{db.fts_tokenizer}" if db.fts_enabled else "like",
                "results": results,
            }
        )

    async def handle_retract_message(request: web.Request) -> web.Response:
        auth = get_auth(request)
        room_id = request.match_info.get("id", "")
        msg_id = request.match_info.get("msg_id", "")
        room_row = db.get_room(room_id)
        if room_row is None:
            return web.json_response({"error": "room_not_found"}, status=404)
        if not db.is_principal_in_room(room_id, auth.principal_id):
            return web.json_response({"error": "forbidden"}, status=403)
        if not msg_id:
            return web.json_response({"error": "invalid_message_id"}, status=400)

        try:
            updated_row, changed = db.retract_message(
                room_id,
                msg_id,
                requester_id=auth.principal_id,
                is_owner=auth.is_owner,
            )
        except PermissionError:
            return web.json_response({"error": "forbidden"}, status=403)
        if updated_row is None:
            return web.json_response({"error": "message_not_found"}, status=404)

        msg_dict = serialize_message(updated_row)
        if changed:
            await ws_hub.broadcast_message_updated(room_row, msg_dict)
        return web.json_response({"message": msg_dict, "retracted": True, "changed": changed})

    async def handle_edit_message(request: web.Request) -> web.Response:
        """Allow the author bot/agent (or owner) to update a message card in place (no seq/hop bump)."""
        auth = get_auth(request)
        room_id = request.match_info.get("id", "")
        msg_id = request.match_info.get("msg_id", "")
        room_row = db.get_room(room_id)
        if room_row is None:
            return web.json_response({"error": "room_not_found"}, status=404)
        if not db.is_principal_in_room(room_id, auth.principal_id):
            return web.json_response({"error": "forbidden"}, status=403)
        msg_row = db.get_message(msg_id)
        if msg_row is None or str(msg_row["room_id"]) != room_id:
            return web.json_response({"error": "message_not_found"}, status=404)
        if bool(msg_row["retracted"]):
            return web.json_response({"error": "message_retracted"}, status=409)
        if not auth.is_owner and str(msg_row["sender_id"]) != auth.principal_id:
            return web.json_response({"error": "forbidden"}, status=403)
        body = await _read_json_object(request)
        try:
            parts, _asset_ids = _validate_and_normalize_parts(
                body.get("parts"),
                db=db,
                config=config,
                auth=auth,
            )
        except PermissionError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        updated = db.update_message_parts(msg_id, parts)
        assert updated is not None
        msg_dict = serialize_message(updated)
        await ws_hub.broadcast_message_updated(room_row, msg_dict)
        return web.json_response({"message": msg_dict})

    async def handle_message_action(request: web.Request) -> web.Response:
        """Trigger an inline action button click, routed strictly to the message author bot/agent."""
        auth = get_auth(request)
        room_id = request.match_info.get("id", "")
        msg_id = request.match_info.get("msg_id", "")
        room_row = db.get_room(room_id)
        if room_row is None:
            return web.json_response({"error": "room_not_found"}, status=404)
        if not db.is_principal_in_room(room_id, auth.principal_id):
            return web.json_response({"error": "forbidden"}, status=403)
        msg_row = db.get_message(msg_id)
        if msg_row is None or str(msg_row["room_id"]) != room_id:
            return web.json_response({"error": "message_not_found"}, status=404)
        if bool(msg_row["retracted"]):
            return web.json_response({"error": "message_retracted"}, status=409)
        body = await _read_json_object(request)
        action_id = str(body.get("action_id") or "").strip()
        if not _ACTION_ID_RE.fullmatch(action_id):
            return web.json_response({"error": "invalid_action_id"}, status=400)
        try:
            parts = json.loads(msg_row["parts_json"])
        except (TypeError, ValueError):
            parts = []
        matched_btn: dict[str, Any] | None = None
        for p in parts if isinstance(parts, list) else []:
            if isinstance(p, dict) and p.get("type") == "actions":
                for b in p.get("items") or []:
                    if isinstance(b, dict) and str(b.get("id") or "") == action_id:
                        matched_btn = b
                        break
        if matched_btn is None:
            return web.json_response({"error": "action_not_found"}, status=404)

        target_author = str(msg_row["sender_id"])
        delivered = ws_hub.is_online(target_author)
        await ws_hub.broadcast_action_clicked(
            target_author,
            {
                "room_id": room_id,
                "message_id": msg_id,
                "action_id": action_id,
                "action_label": str(matched_btn.get("label") or ""),
                "actor_id": auth.principal_id,
                "actor_display_name": auth.display_name,
                "ts": now_ms(),
            },
        )
        return web.json_response({"ok": True, "action_id": action_id, "target_id": target_author, "delivered": delivered})

    async def handle_message_reaction(request: web.Request) -> web.Response:
        """Toggle/add/remove an allowlisted emoji reaction without bumping seq or bot hops."""
        auth = get_auth(request)
        room_id = request.match_info.get("id", "")
        msg_id = request.match_info.get("msg_id", "")
        room_row = db.get_room(room_id)
        if room_row is None:
            return web.json_response({"error": "room_not_found"}, status=404)
        if not db.is_principal_in_room(room_id, auth.principal_id):
            return web.json_response({"error": "forbidden"}, status=403)
        if not msg_id:
            return web.json_response({"error": "invalid_message_id"}, status=400)

        body = await _read_json_object(request)
        emoji = body.get("emoji")
        if not isinstance(emoji, str) or emoji.strip() not in REACTION_EMOJIS:
            return web.json_response(
                {"error": "invalid_reaction_emoji", "allowed": list(REACTION_EMOJIS)},
                status=400,
            )
        emoji_clean = emoji.strip()
        action_raw = body.get("action", "toggle")
        if not isinstance(action_raw, str) or action_raw.strip().lower() not in {"toggle", "add", "remove"}:
            return web.json_response({"error": "invalid_reaction_action"}, status=400)
        action = action_raw.strip().lower()

        try:
            reactions, changed, active = db.set_message_reaction(
                room_id,
                msg_id,
                auth.principal_id,
                emoji_clean,
                action=action,
            )
        except ValueError as exc:
            err_code = str(exc)
            status = 409 if err_code == "message_retracted" else 400
            return web.json_response({"error": err_code}, status=status)

        if reactions is None:
            return web.json_response({"error": "message_not_found"}, status=404)
        if changed:
            await ws_hub.broadcast_message_reactions_updated(room_row, msg_id, reactions)
        return web.json_response(
            {
                "room_id": room_id,
                "message_id": msg_id,
                "emoji": emoji_clean,
                "active": active,
                "changed": changed,
                "reactions": reactions,
            }
        )

    async def handle_poke(request: web.Request) -> web.Response:
        """Send a lightweight poke notice with cooldown, optional human-to-agent wake, and DND-aware push."""
        auth = get_auth(request)
        room_id = request.match_info.get("id", "")
        room_row = db.get_room(room_id)
        if room_row is None:
            return web.json_response({"error": "room_not_found"}, status=404)
        if not db.is_principal_in_room(room_id, auth.principal_id):
            return web.json_response({"error": "forbidden"}, status=403)

        body: dict[str, Any] = {}
        if request.content_length and request.content_length > 0:
            body = await _read_json_object(request)

        member_ids = db.get_room_member_ids(room_id)
        target_raw = body.get("target_id")
        if isinstance(target_raw, str) and target_raw.strip():
            target_id = target_raw.strip()
        elif str(room_row["kind"]) == "dm":
            target_id = next((m for m in member_ids if m != auth.principal_id), "")
        else:
            return web.json_response({"error": "target_id_required"}, status=400)

        if not target_id or target_id not in member_ids:
            return web.json_response({"error": "target_not_in_room"}, status=400)
        if target_id == auth.principal_id:
            return web.json_response({"error": "cannot_poke_self"}, status=400)
        target_row = db.get_principal(target_id)
        if target_row is None or str(target_row["kind"]) == "system":
            return web.json_response({"error": "target_not_found"}, status=404)

        wake_requested = body.get("wake_agent", False)
        if not isinstance(wake_requested, bool):
            return web.json_response({"error": "invalid_wake_agent"}, status=400)

        ts = now_ms()
        cooldown_key = (room_id, auth.principal_id, target_id)
        last_poke_ts = poke_cooldowns.get(cooldown_key, 0)
        if ts - last_poke_ts < _POKE_COOLDOWN_MS:
            retry_after_ms = _POKE_COOLDOWN_MS - (ts - last_poke_ts)
            return web.json_response(
                {"error": "poke_cooldown", "retry_after_ms": retry_after_ms},
                status=429,
            )
        poke_cooldowns[cooldown_key] = ts
        # Periodically prune stale entries to keep the in-memory dict tiny.
        if len(poke_cooldowns) > 256:
            cutoff = ts - (_POKE_COOLDOWN_MS * 2)
            for k in [k for k, v in poke_cooldowns.items() if v < cutoff]:
                poke_cooldowns.pop(k, None)

        target_kind = str(target_row["kind"])
        target_name = str(target_row["display_name"] or target_id)
        actor_kind = auth.principal_kind
        actor_name = auth.display_name or auth.principal_id
        suffix = _extract_poke_suffix(target_row, config)
        notice_text = f"{actor_name} 拍了拍「{target_name}」{suffix}"

        # Only human-initiated explicit wake_agent=true wakes a target agent (prevents bot-poke loops).
        wake_agent = bool(wake_requested and actor_kind == "human" and target_kind == "agent")
        dispatch_targets = [target_id] if wake_agent else []
        # Agent poking human triggers background phone notification outside quiet hours / temp mute.
        dnd_state = _get_effective_dnd_state(db, config)
        force_notify = bool(
            actor_kind == "agent"
            and target_kind == "human"
            and not dnd_state["active"]
        )

        msg_row, _ = db.insert_message(
            room_id=room_id,
            sender_id="system",
            sender_kind="system",
            parts=[{"type": "notice", "level": "info", "text": notice_text}],
        )
        msg_dict = serialize_message(msg_row)
        poke_meta = {
            "actor_id": auth.principal_id,
            "actor_name": actor_name,
            "actor_kind": actor_kind,
            "target_id": target_id,
            "target_name": target_name,
            "target_kind": target_kind,
            "text": notice_text,
            "woke_agent": wake_agent,
        }
        updated_room = db.get_room(room_id) or room_row
        await ws_hub.broadcast_message_created(
            updated_room,
            msg_dict,
            None,
            None,
            sender_display_name=actor_name if force_notify else "System",
            force_notify=force_notify,
            dispatch_targets=dispatch_targets,
            member_ids=member_ids,
            source="poke",
            wake_agent=wake_agent,
            poke_meta=poke_meta,
        )
        return web.json_response(
            {
                "ok": True,
                "room_id": room_id,
                "message": msg_dict,
                "poke": poke_meta,
                "force_notify": force_notify,
            },
            status=201,
        )

    async def handle_list_reminders(request: web.Request) -> web.Response:
        auth = get_auth(request)
        room_id = request.query.get("room_id") or None
        status = request.query.get("status", "pending")
        if status not in {"pending", "fired", "cancelled", "all"}:
            return web.json_response({"error": "invalid_status"}, status=400)
        if room_id is not None:
            room_row = db.get_room(room_id)
            if room_row is None:
                return web.json_response({"error": "room_not_found"}, status=404)
            if not db.is_principal_in_room(room_id, auth.principal_id):
                return web.json_response({"error": "forbidden"}, status=403)

        rows = db.list_reminders(room_id=room_id, status=status)
        if not auth.is_owner and room_id is None:
            allowed_rooms = {
                str(entry["row"]["id"])
                for entry in db.list_rooms_for_principal(auth.principal_id)
            }
            rows = [r for r in rows if str(r["room_id"]) in allowed_rooms]
        return web.json_response({"reminders": [serialize_reminder(r) for r in rows]})

    async def handle_create_reminder(request: web.Request) -> web.Response:
        auth = get_auth(request)
        body = await _read_json_object(request)
        room_id = body.get("room_id")
        if not isinstance(room_id, str) or not room_id.strip():
            return web.json_response({"error": "room_id_required"}, status=400)
        room_id = room_id.strip()
        room_row = db.get_room(room_id)
        if room_row is None:
            return web.json_response({"error": "room_not_found"}, status=404)
        if not db.is_principal_in_room(room_id, auth.principal_id):
            return web.json_response({"error": "forbidden"}, status=403)

        text_raw = body.get("text")
        if not isinstance(text_raw, str) or not text_raw.strip():
            return web.json_response({"error": "text_required"}, status=400)
        text = text_raw.strip()
        if len(text) > 4000:
            return web.json_response({"error": "text_too_long"}, status=400)

        trigger_at_ms = body.get("trigger_at_ms")
        if trigger_at_ms is None and "delay_seconds" in body:
            delay_raw = body.get("delay_seconds")
            if isinstance(delay_raw, bool) or not isinstance(delay_raw, (int, float)) or delay_raw < 0:
                return web.json_response({"error": "invalid_delay_seconds"}, status=400)
            trigger_at_ms = now_ms() + int(round(float(delay_raw) * 1000.0))
        if isinstance(trigger_at_ms, bool) or not isinstance(trigger_at_ms, (int, float)) or trigger_at_ms <= 0:
            return web.json_response({"error": "invalid_trigger_at_ms"}, status=400)
        trigger_at_int = int(trigger_at_ms)

        notify_agent_raw = body.get("notify_agent", False)
        if not isinstance(notify_agent_raw, bool):
            return web.json_response({"error": "invalid_notify_agent"}, status=400)

        target_agent_ids: list[str] | None = None
        if "target_agent_ids" in body and body.get("target_agent_ids") is not None:
            raw_targets = body.get("target_agent_ids")
            if not isinstance(raw_targets, list) or not all(isinstance(x, str) for x in raw_targets):
                return web.json_response({"error": "invalid_target_agent_ids"}, status=400)
            cleaned_targets = list(dict.fromkeys(x.strip() for x in raw_targets if x.strip()))
            if notify_agent_raw:
                if not cleaned_targets:
                    return web.json_response({"error": "empty_target_agent_ids"}, status=400)
                room_member_set = set(db.get_room_member_ids(room_id))
                for tid in cleaned_targets:
                    if tid not in room_member_set:
                        return web.json_response({"error": "invalid_target_agent_ids"}, status=400)
                    prow = db.get_principal(tid)
                    if prow is None or str(prow["kind"]) != "agent":
                        return web.json_response({"error": "invalid_target_agent_ids"}, status=400)
                target_agent_ids = cleaned_targets

        row = db.create_reminder(
            room_id=room_id,
            creator_id=auth.principal_id,
            text=text,
            trigger_at_ms=trigger_at_int,
            notify_agent=notify_agent_raw,
            target_agent_ids=target_agent_ids,
        )
        if reminder_scheduler is not None:
            reminder_scheduler.wake()
        return web.json_response({"reminder": serialize_reminder(row)}, status=201)

    async def handle_cancel_reminder(request: web.Request) -> web.Response:
        auth = get_auth(request)
        reminder_id = request.match_info.get("id", "")
        if not reminder_id:
            return web.json_response({"error": "invalid_reminder_id"}, status=400)
        try:
            row = db.cancel_reminder(
                reminder_id,
                requester_id=auth.principal_id,
                is_owner=auth.is_owner,
            )
        except PermissionError:
            return web.json_response({"error": "forbidden"}, status=403)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        if row is None:
            return web.json_response({"error": "reminder_not_found"}, status=404)
        return web.json_response({"reminder": serialize_reminder(row)})

    async def handle_list_handoffs(request: web.Request) -> web.Response:
        auth = get_auth(request)
        status = request.query.get("status", "pending")
        if status not in {"pending", "acked", "all"}:
            return web.json_response({"error": "invalid_status"}, status=400)

        requested_target = request.query.get("target_principal_id")
        if auth.is_owner:
            target_principal_id = requested_target if requested_target else None
        else:
            if requested_target and requested_target != auth.principal_id:
                return web.json_response({"error": "forbidden"}, status=403)
            target_principal_id = auth.principal_id

        rows = db.list_handoffs(target_principal_id=target_principal_id, status=status)
        return web.json_response({"handoffs": [serialize_handoff(r) for r in rows]})

    async def handle_ack_handoff(request: web.Request) -> web.Response:
        auth = get_auth(request)
        handoff_id = request.match_info.get("id", "")
        if not handoff_id:
            return web.json_response({"error": "invalid_handoff_id"}, status=400)
        try:
            row = db.ack_handoff(handoff_id, auth.principal_id)
        except PermissionError:
            return web.json_response({"error": "forbidden"}, status=403)
        if row is None:
            return web.json_response({"error": "handoff_not_found"}, status=404)
        return web.json_response({"handoff": serialize_handoff(row)})

    async def handle_list_stickers(request: web.Request) -> web.Response:
        get_auth(request)
        return web.json_response({"packs": list_sticker_packs(config)})

    async def handle_get_sticker(request: web.Request) -> web.StreamResponse:
        get_auth(request)
        pack = request.match_info.get("pack", "")
        raw_file = request.match_info.get("file", "")
        return await serve_sticker_file(config, pack, raw_file)

    async def handle_list_themes(request: web.Request) -> web.Response:
        return web.json_response({"themes": list_external_themes(config)})

    async def handle_get_theme_css(request: web.Request) -> web.StreamResponse:
        theme_id = request.match_info.get("id", "")
        return serve_external_theme_css(config, theme_id)

    async def handle_agent_knock(request: web.Request) -> web.Response:
        """Proactive DM-only agent knock endpoint with quiet hours and rate limits."""
        auth = _require_agent_bearer(request)
        if not config.knock.enabled:
            return web.json_response({"error": "knock_disabled", "sent": False}, status=403)

        body = await _read_json_object(request)
        raw_parts = body.get("parts")
        if raw_parts is None and isinstance(body.get("text"), str) and body["text"].strip():
            raw_parts = [{"type": "text", "text": body["text"].strip()}]
        try:
            parts, asset_ids = _validate_and_normalize_parts(
                raw_parts,
                db=db,
                config=config,
                auth=auth,
            )
        except PermissionError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        # Quiet hours / temporary mute: defer silently without persisting or notifying.
        dnd_state = _get_effective_dnd_state(db, config)
        if dnd_state["active"]:
            return web.json_response(
                {
                    "sent": False,
                    "deferred": True,
                    "reason": "muted" if dnd_state["is_muted_now"] else "quiet_hours",
                    "quiet_hours": {
                        "start": dnd_state["quiet_hours_start"],
                        "end": dnd_state["quiet_hours_end"],
                    },
                    "muted_until_ms": dnd_state["muted_until_ms"],
                },
                status=202,
            )

        # Persistent per-agent rate limits using `knock_` client_msg_id prefix.
        ts = now_ms()
        hour_count = db.count_agent_knocks_since(auth.principal_id, ts - 3_600_000)
        if hour_count >= config.knock.max_per_hour:
            return web.json_response(
                {
                    "error": "rate_limited",
                    "sent": False,
                    "scope": "hour",
                    "limit": config.knock.max_per_hour,
                    "count": hour_count,
                },
                status=429,
            )
        day_count = db.count_agent_knocks_since(auth.principal_id, ts - 86_400_000)
        if day_count >= config.knock.max_per_day:
            return web.json_response(
                {
                    "error": "rate_limited",
                    "sent": False,
                    "scope": "day",
                    "limit": config.knock.max_per_day,
                    "count": day_count,
                },
                status=429,
            )

        raw_cid = body.get("client_msg_id")
        if raw_cid is not None:
            if not isinstance(raw_cid, str) or not raw_cid.strip() or len(raw_cid.strip()) > 100:
                return web.json_response({"error": "invalid_client_msg_id"}, status=400)
            cleaned_cid = raw_cid.strip()
            client_msg_id = cleaned_cid if cleaned_cid.startswith("knock_") else f"knock_{cleaned_cid}"
        else:
            import secrets as _secrets

            client_msg_id = f"knock_{_secrets.token_hex(8)}"

        # Strictly route to the 1v1 DM room with owner (never allow group room injection).
        dm_row, _ = db.ensure_dm_room("owner", auth.principal_id, peer_id=auth.principal_id)
        room_id = str(dm_row["id"])
        outcome = db.insert_message_with_dispatch(
            room_id=room_id,
            sender_id=auth.principal_id,
            sender_kind="agent",
            parts=parts,
            client_msg_id=client_msg_id,
            asset_ids=asset_ids,
            mentioned_targets=[],
            command_name=None,
        )
        msg_row = outcome["row"]
        created = bool(outcome["created"])
        msg_dict = serialize_message(msg_row)
        if created:
            await ws_hub.broadcast_message_created(
                dm_row,
                msg_dict,
                reply_preview=None,
                command=None,
                dispatch_targets=[],
                member_ids=outcome.get("member_ids") or db.get_room_member_ids(room_id),
                source="knock",
            )
            if stt_queue is not None and any(p.get("type") == "voice" and p.get("stt_status") == "pending" for p in parts):
                stt_queue.enqueue(str(msg_row["id"]))
        return web.json_response(
            {"sent": True, "room_id": room_id, "message": msg_dict, "deduplicated": not created},
            status=201 if created else 200,
        )

    async def handle_owner_list_jobs(request: web.Request) -> web.Response:
        """Read-only redacted job listing strictly for owner mobile UI."""
        require_owner(request)
        if not config.jobs.enabled or job_manager is None:
            return web.json_response({"jobs": [], "enabled": False})
        state_filter = request.query.get("state", "active").strip().lower()
        if state_filter not in {"active", "all"}:
            return web.json_response({"error": "invalid_state"}, status=400)
        limit_raw = request.query.get("limit", "20")
        try:
            limit = int(limit_raw)
        except ValueError:
            return web.json_response({"error": "invalid_limit"}, status=400)
        items = await job_manager.list_all_jobs(active_only=(state_filter == "active"), limit=limit)
        return web.json_response({"jobs": items, "enabled": True})

    async def handle_owner_cancel_job(request: web.Request) -> web.Response:
        """Cancel an existing background job strictly for owner mobile UI (no exec capability)."""
        require_owner(request)
        if not config.jobs.enabled or job_manager is None:
            return web.json_response({"error": "jobs_disabled"}, status=403)
        job_id = request.match_info.get("job_id", "")
        res = await job_manager.cancel_job(job_id, allow_owner=True, public_view=True)
        if res is None:
            return web.json_response({"error": "job_not_found"}, status=404)
        return web.json_response(res)

    async def handle_owner_job_tail(request: web.Request) -> web.Response:
        """Read-only redacted tail (max 40 lines) of a background job log for owner mobile UI."""
        require_owner(request)
        if not config.jobs.enabled or job_manager is None:
            return web.json_response({"error": "jobs_disabled"}, status=403)
        job_id = request.match_info.get("job_id", "")
        lines_raw = request.query.get("lines", "20")
        try:
            lines = int(lines_raw)
        except ValueError:
            return web.json_response({"error": "invalid_lines"}, status=400)
        res = await job_manager.get_public_job_tail(job_id, lines=lines)
        if res is None:
            return web.json_response({"error": "job_not_found"}, status=404)
        return web.json_response(res)

    async def handle_list_bookmarks(request: web.Request) -> web.Response:
        auth = get_auth(request)
        category = str(request.query.get("category") or "all").strip().lower()
        if category != "all" and category not in BOOKMARK_CATEGORIES:
            return web.json_response({"error": "invalid_category"}, status=400)
        limit_raw = _parse_optional_query_int(request, "limit", min_value=1)
        limit = 100 if limit_raw is None else min(300, limit_raw)
        rows = db.list_bookmarks(auth.principal_id, category=category, limit=limit)
        items: list[dict[str, Any]] = []
        for r in rows:
            try:
                parts = json.loads(r["parts_json"])
            except (TypeError, ValueError):
                parts = []
            room_label = (
                str(r["room_name"] or "群聊")
                if str(r["room_kind"]) == "group"
                else str(r["room_peer_id"] or "私聊")
            )
            if str(r["room_kind"]) == "dm" and r["room_peer_id"]:
                prow = db.get_principal(str(r["room_peer_id"]))
                if prow is not None:
                    room_label = str(prow["display_name"] or room_label)
            items.append(
                {
                    "id": str(r["bookmark_id"]),
                    "room_id": str(r["room_id"]),
                    "room_kind": str(r["room_kind"]),
                    "room_label": room_label,
                    "message_id": str(r["message_id"]),
                    "seq": int(r["seq"]),
                    "category": str(r["category"]),
                    "sender_id": str(r["sender_id"]),
                    "sender_kind": str(r["sender_kind"]),
                    "sender_display_name": str(r["sender_display_name"] or r["sender_id"]),
                    "parts": parts,
                    "retracted": bool(r["retracted"]),
                    "message_created_at": int(r["message_created_at"]),
                    "created_at": int(r["bookmarked_at"]),
                }
            )
        return web.json_response({"bookmarks": items})

    async def handle_add_bookmark(request: web.Request) -> web.Response:
        auth = get_auth(request)
        body = await _read_json_object(request)
        room_id = str(body.get("room_id") or "").strip()
        msg_id = str(body.get("message_id") or "").strip()
        if not room_id or not msg_id:
            return web.json_response({"error": "room_id_and_message_id_required"}, status=400)
        if db.get_room(room_id) is None:
            return web.json_response({"error": "room_not_found"}, status=404)
        if not db.is_principal_in_room(room_id, auth.principal_id):
            return web.json_response({"error": "forbidden"}, status=403)
        try:
            row, created = db.add_bookmark(auth.principal_id, room_id, msg_id)
        except LookupError:
            return web.json_response({"error": "message_not_found"}, status=404)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        return web.json_response(
            {
                "bookmark": {
                    "id": str(row["id"]),
                    "room_id": str(row["room_id"]),
                    "message_id": str(row["message_id"]),
                    "category": str(row["category"]),
                    "created_at": int(row["created_at"]),
                },
                "created": created,
            },
            status=201 if created else 200,
        )

    async def handle_remove_bookmark(request: web.Request) -> web.Response:
        auth = get_auth(request)
        target_id = request.match_info.get("id", "").strip()
        if not target_id:
            return web.json_response({"error": "invalid_bookmark_id"}, status=400)
        removed = db.remove_bookmark(auth.principal_id, target_id)
        if not removed:
            return web.json_response({"error": "not_found"}, status=404)
        return web.json_response({"ok": True, "removed": True})

    async def handle_get_dnd_settings(request: web.Request) -> web.Response:
        require_owner(request)
        return web.json_response({"dnd": _get_effective_dnd_state(db, config)})

    async def handle_patch_dnd_settings(request: web.Request) -> web.Response:
        require_owner(request)
        body = await _read_json_object(request)
        updates: dict[str, Any] = {}
        if "enabled" in body:
            if not isinstance(body["enabled"], bool):
                return web.json_response({"error": "invalid_enabled"}, status=400)
            updates["dnd_enabled"] = body["enabled"]
        for req_key, db_key in (("quiet_hours_start", "dnd_start"), ("quiet_hours_end", "dnd_end")):
            if req_key in body:
                val = body[req_key]
                if not isinstance(val, str) or not _HHMM_VALID_RE.fullmatch(val.strip()):
                    return web.json_response({"error": f"invalid_{req_key}"}, status=400)
                updates[db_key] = val.strip()
        if body.get("clear_mute") is True:
            updates["dnd_muted_until_ms"] = None
        elif "mute_minutes" in body:
            mm = body["mute_minutes"]
            if isinstance(mm, bool) or not isinstance(mm, (int, float)) or mm < 0 or mm > 10_080:
                return web.json_response({"error": "invalid_mute_minutes"}, status=400)
            updates["dnd_muted_until_ms"] = now_ms() + int(round(float(mm) * 60_000.0)) if mm > 0 else None
        elif "muted_until_ms" in body:
            mu = body["muted_until_ms"]
            if mu is None:
                updates["dnd_muted_until_ms"] = None
            elif isinstance(mu, bool) or not isinstance(mu, (int, float)) or mu < 0:
                return web.json_response({"error": "invalid_muted_until_ms"}, status=400)
            else:
                updates["dnd_muted_until_ms"] = int(mu) if mu > 0 else None
        db.set_settings(updates)
        return web.json_response({"dnd": _get_effective_dnd_state(db, config)})

    def _build_storage_health_payload() -> dict[str, Any]:
        db_bytes = 0
        for p in (
            config.db_path,
            config.db_path.with_name(f"{config.db_path.name}-wal"),
            config.db_path.with_name(f"{config.db_path.name}-shm"),
        ):
            if p.is_file():
                try:
                    db_bytes += int(p.stat().st_size)
                except OSError:
                    pass
        assets_bytes, assets_count = _compute_dir_usage(config.assets_dir)
        backups_dir = config.data_dir / "backups"
        backups = _list_backups_info(backups_dir)
        backups_bytes = sum(int(b["size_bytes"]) for b in backups)
        usage = shutil.disk_usage(config.data_dir)
        msg_cnt_row = db.query_one("SELECT COUNT(*) AS cnt FROM messages")
        return {
            "db_bytes": db_bytes,
            "message_count": int(msg_cnt_row["cnt"]) if msg_cnt_row is not None else 0,
            "assets_bytes": assets_bytes,
            "assets_count": assets_count,
            "backups_count": len(backups),
            "backups_bytes": backups_bytes,
            "latest_backup": backups[0] if backups else None,
            "backups_keep_max": _MAX_BACKUPS_KEEP,
            "disk_free_bytes": int(usage.free),
            "disk_total_bytes": int(usage.total),
        }

    async def handle_storage_health(request: web.Request) -> web.Response:
        require_owner(request)
        return web.json_response(_build_storage_health_payload())

    async def handle_create_backup(request: web.Request) -> web.Response:
        require_owner(request)
        backups_dir = config.data_dir / "backups"
        backups_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S")
        target = backups_dir / f"chat_{stamp}.db"
        if target.exists():
            target = backups_dir / f"chat_{stamp}_{now_ms() % 1000:03d}.db"
        db.backup_to_file(target)
        # Keep only the latest `_MAX_BACKUPS_KEEP` backups.
        existing = sorted(backups_dir.glob("chat_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
        pruned = 0
        for stale in existing[_MAX_BACKUPS_KEEP:]:
            try:
                stale.unlink(missing_ok=True)
                pruned += 1
            except OSError:
                pass
        st = target.stat()
        return web.json_response(
            {
                "backup": {
                    "name": target.name,
                    "size_bytes": int(st.st_size),
                    "created_at": int(st.st_mtime * 1000),
                },
                "pruned": pruned,
                "storage": _build_storage_health_payload(),
            },
            status=201,
        )

    async def handle_export_room(request: web.Request) -> web.Response:
        require_owner(request)
        room_id = request.match_info.get("id", "").strip()
        room_row = db.get_room(room_id)
        if room_row is None:
            return web.json_response({"error": "room_not_found"}, status=404)
        fmt = str(request.query.get("format") or "markdown").strip().lower()
        if fmt not in {"json", "markdown", "md"}:
            return web.json_response({"error": "invalid_format"}, status=400)
        is_json = fmt == "json"

        rows = db.list_all_room_messages_for_export(room_id)
        if str(room_row["kind"]) == "group":
            room_title = str(room_row["name"] or room_id)
        else:
            peer_row = db.get_principal(str(room_row["peer_id"]))
            room_title = str(peer_row["display_name"] if peer_row is not None else room_row["peer_id"])
        safe_slug = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "_", room_title).strip("_") or room_id
        stamp = datetime.now().astimezone().strftime("%Y%m%d")

        if is_json:
            payload = {
                "room_id": room_id,
                "room_kind": str(room_row["kind"]),
                "room_title": room_title,
                "exported_at": now_ms(),
                "message_count": len(rows),
                "messages": [
                    {
                        **serialize_message(r),
                        "sender_display_name": str(r["sender_display_name"] or r["sender_id"]),
                    }
                    for r in rows
                ],
            }
            content = json.dumps(payload, ensure_ascii=False, indent=2)
            filename = f"agentchat_{safe_slug}_{stamp}.json"
            ctype = "application/json"
        else:
            lines = [
                f"# {room_title} · 聊天记录导出",
                "",
                f"- 房间 ID：`{room_id}`",
                f"- 类型：`{room_row['kind']}`",
                f"- 消息数：{len(rows)}",
                "",
                "---",
                "",
            ]
            for r in rows:
                try:
                    parts = json.loads(r["parts_json"])
                except (TypeError, ValueError):
                    parts = []
                body_text = _format_parts_as_markdown(parts)
                dt_str = datetime.fromtimestamp(int(r["created_at"]) / 1000.0).astimezone().strftime("%Y-%m-%d %H:%M:%S")
                sender = str(r["sender_display_name"] or r["sender_id"])
                if str(r["sender_kind"]) == "system":
                    lines.append(f"> `[{dt_str}]` {body_text}")
                else:
                    lines.append(f"**{sender}** `{dt_str}`")
                    lines.append("")
                    lines.append(body_text or "(空)")
                lines.append("")
            content = "\n".join(lines)
            filename = f"agentchat_{safe_slug}_{stamp}.md"
            ctype = "text/markdown"

        from urllib.parse import quote as _quote

        ascii_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename) or "export.txt"
        resp = web.Response(text=content, content_type=ctype, charset="utf-8")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Content-Disposition"] = (
            f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{_quote(filename, safe="")}'
        )
        return resp

    # ------------------------------------------------------------------
    # Wave 3: Moments (QQ-Space style feed, max 4 images) & Weekly Stats
    # ------------------------------------------------------------------

    def _serialize_moment_row(
        row: Any,
        *,
        likes: list[dict[str, str]],
        comments: list[dict[str, Any]],
        viewer_id: str,
    ) -> dict[str, Any]:
        try:
            raw_images = json.loads(row["images_json"])
        except (TypeError, ValueError):
            raw_images = []
        image_ids = [str(x) for x in raw_images if isinstance(x, str) and x.strip()][:4]
        images = [{"asset_id": aid, "url": f"/api/assets/{aid}"} for aid in image_ids]
        return {
            "id": str(row["id"]),
            "author_id": str(row["author_id"]),
            "author_kind": str(row["author_kind"]),
            "author_display_name": str(row["author_display_name"] or row["author_id"]),
            "author_avatar_asset_id": row["author_avatar_asset_id"],
            "author_avatar_emoji": row["author_avatar_emoji"],
            "text": str(row["text"] or ""),
            "images": images,
            "likes": likes,
            "like_count": len(likes),
            "liked_by_me": any(l["principal_id"] == viewer_id for l in likes),
            "comments": comments,
            "created_at": int(row["created_at"]),
        }

    async def handle_list_moments(request: web.Request) -> web.Response:
        auth = get_auth(request)
        limit_raw = _parse_optional_query_int(request, "limit", min_value=1)
        limit = 30 if limit_raw is None else min(100, limit_raw)
        before_ts = _parse_optional_query_int(request, "before_ts", min_value=1)
        rows = db.list_moments(limit=limit, before_ts=before_ts)
        ids = [str(r["id"]) for r in rows]
        likes_map = db.get_likes_for_moments(ids)
        comments_map = db.get_comments_for_moments(ids)
        items = [
            _serialize_moment_row(
                r,
                likes=likes_map.get(str(r["id"]), []),
                comments=comments_map.get(str(r["id"]), []),
                viewer_id=auth.principal_id,
            )
            for r in rows
        ]
        next_before = int(rows[-1]["created_at"]) if len(rows) == limit else None
        return web.json_response({"moments": items, "next_before_ts": next_before})

    async def handle_create_moment(request: web.Request) -> web.Response:
        auth = get_auth(request)
        body = await _read_json_object(request)
        text = str(body.get("text") or "").strip()
        if len(text) > 2000:
            return web.json_response({"error": "text_too_long"}, status=400)
        raw_images = body.get("image_asset_ids")
        image_ids: list[str] = []
        if raw_images is not None:
            if not isinstance(raw_images, list) or not all(isinstance(x, str) for x in raw_images):
                return web.json_response({"error": "invalid_image_asset_ids"}, status=400)
            image_ids = list(dict.fromkeys(x.strip() for x in raw_images if x.strip()))
            if len(image_ids) > 4:
                return web.json_response({"error": "too_many_images", "max_images": 4}, status=400)
            for aid in image_ids:
                arow = db.get_asset(aid)
                if arow is None:
                    return web.json_response({"error": "asset_not_found", "asset_id": aid}, status=404)
                if not db.can_access_asset(arow, auth.principal_id):
                    return web.json_response({"error": "forbidden", "asset_id": aid}, status=403)
                if not str(arow["mime_type"] or "").startswith("image/"):
                    return web.json_response({"error": "only_images_allowed", "asset_id": aid}, status=400)
        if not text and not image_ids:
            return web.json_response({"error": "empty_moment"}, status=400)

        created_row = db.create_moment(author_id=auth.principal_id, text=text, image_asset_ids=image_ids)
        rows = db.list_moments(limit=1)
        target_row = next((r for r in rows if str(r["id"]) == str(created_row["id"])), None)
        if target_row is None:
            all_rows = db.list_moments(limit=20)
            target_row = next((r for r in all_rows if str(r["id"]) == str(created_row["id"])), None)
        if target_row is not None:
            payload = _serialize_moment_row(target_row, likes=[], comments=[], viewer_id=auth.principal_id)
        else:
            payload = {"id": str(created_row["id"]), "author_id": auth.principal_id, "text": text, "images": [], "likes": [], "like_count": 0, "liked_by_me": False, "comments": [], "created_at": int(created_row["created_at"])}
        await ws_hub.broadcast_moment_event("moment.created", {"moment": payload})
        return web.json_response({"moment": payload}, status=201)

    async def handle_delete_moment(request: web.Request) -> web.Response:
        auth = get_auth(request)
        moment_id = request.match_info.get("id", "").strip()
        if not moment_id:
            return web.json_response({"error": "invalid_moment_id"}, status=400)
        try:
            removed = db.delete_moment(moment_id, requester_id=auth.principal_id, is_owner=auth.is_owner)
        except PermissionError:
            return web.json_response({"error": "forbidden"}, status=403)
        if not removed:
            return web.json_response({"error": "moment_not_found"}, status=404)
        await ws_hub.broadcast_moment_event("moment.deleted", {"moment_id": moment_id})
        return web.json_response({"ok": True, "deleted": True})

    async def handle_toggle_moment_like(request: web.Request) -> web.Response:
        auth = get_auth(request)
        moment_id = request.match_info.get("id", "").strip()
        if not moment_id:
            return web.json_response({"error": "invalid_moment_id"}, status=400)
        try:
            liked, likes = db.toggle_moment_like(moment_id, auth.principal_id)
        except LookupError:
            return web.json_response({"error": "moment_not_found"}, status=404)
        await ws_hub.broadcast_moment_event(
            "moment.updated",
            {"moment_id": moment_id, "likes": likes, "like_count": len(likes)},
        )
        return web.json_response({"moment_id": moment_id, "liked": liked, "likes": likes, "like_count": len(likes)})

    async def handle_add_moment_comment(request: web.Request) -> web.Response:
        auth = get_auth(request)
        moment_id = request.match_info.get("id", "").strip()
        if not moment_id:
            return web.json_response({"error": "invalid_moment_id"}, status=400)
        body = await _read_json_object(request)
        text = str(body.get("text") or "").strip()
        if not text:
            return web.json_response({"error": "text_required"}, status=400)
        if len(text) > 500:
            return web.json_response({"error": "text_too_long"}, status=400)
        try:
            comment = db.add_moment_comment(moment_id, auth.principal_id, text)
        except LookupError:
            return web.json_response({"error": "moment_not_found"}, status=404)
        await ws_hub.broadcast_moment_event(
            "moment.updated",
            {"moment_id": moment_id, "comment": comment},
        )
        return web.json_response({"moment_id": moment_id, "comment": comment}, status=201)

    async def handle_weekly_stats(request: web.Request) -> web.Response:
        require_owner(request)
        days_raw = _parse_optional_query_int(request, "days", min_value=1)
        days = 7 if days_raw is None else min(90, days_raw)
        stats = db.get_weekly_stats(days=days)
        stats["jobs"] = job_manager.count_recent_jobs(days=days) if job_manager is not None else {
            "total": 0, "succeeded": 0, "failed": 0, "cancelled": 0, "active": 0
        }
        return web.json_response(stats)

    return {
        "pair": handle_pair,
        "logout": handle_logout,
        "me": handle_me,
        "patch_me_profile": handle_patch_me_profile,
        "patch_me_status": handle_patch_me_status,
        "patch_me_commands": handle_patch_me_commands,
        "create_pairing_code": handle_create_pairing_code,
        "list_devices": handle_list_devices,
        "revoke_device": handle_revoke_device,
        "list_principals": handle_list_principals,
        "create_principal": handle_create_principal,
        "patch_principal": handle_patch_principal,
        "delete_principal": handle_delete_principal,
        "rotate_principal_token": handle_rotate_principal_token,
        "list_rooms": handle_list_rooms,
        "create_room": handle_create_room,
        "patch_room": handle_patch_room,
        "add_room_member": handle_add_room_member,
        "remove_room_member": handle_remove_room_member,
        "list_messages": handle_list_messages,
        "send_message": handle_send_message,
        "search_messages": handle_search_messages,
        "retract_message": handle_retract_message,
        "edit_message": handle_edit_message,
        "message_action": handle_message_action,
        "message_reaction": handle_message_reaction,
        "poke": handle_poke,
        "mark_read": handle_mark_read,
        "list_reminders": handle_list_reminders,
        "create_reminder": handle_create_reminder,
        "cancel_reminder": handle_cancel_reminder,
        "list_handoffs": handle_list_handoffs,
        "ack_handoff": handle_ack_handoff,
        "list_stickers": handle_list_stickers,
        "get_sticker": handle_get_sticker,
        "list_themes": handle_list_themes,
        "get_theme_css": handle_get_theme_css,
        "agent_knock": handle_agent_knock,
        "owner_list_jobs": handle_owner_list_jobs,
        "owner_cancel_job": handle_owner_cancel_job,
        "owner_job_tail": handle_owner_job_tail,
        "list_bookmarks": handle_list_bookmarks,
        "add_bookmark": handle_add_bookmark,
        "remove_bookmark": handle_remove_bookmark,
        "get_dnd_settings": handle_get_dnd_settings,
        "patch_dnd_settings": handle_patch_dnd_settings,
        "storage_health": handle_storage_health,
        "create_backup": handle_create_backup,
        "export_room": handle_export_room,
        "list_moments": handle_list_moments,
        "create_moment": handle_create_moment,
        "delete_moment": handle_delete_moment,
        "toggle_moment_like": handle_toggle_moment_like,
        "add_moment_comment": handle_add_moment_comment,
        "weekly_stats": handle_weekly_stats,
    }


def _require_agent_bearer(request: web.Request) -> AuthContext:
    auth = get_auth(request)
    if auth.auth_method != "bearer_agent" or auth.principal_kind != "agent":
        raise web.HTTPForbidden(
            text='{"error":"agent_bearer_required"}',
            content_type="application/json",
        )
    return auth


def create_jobs_api_handlers(
    db: Database,
    config: AppConfig,
    job_manager: Any,
) -> dict[str, Any]:
    """Handlers mounted exclusively on the loopback-only internal jobs listener."""

    async def handle_create_job(request: web.Request) -> web.Response:
        auth = _require_agent_bearer(request)
        if not config.jobs.enabled:
            return web.json_response({"error": "jobs_disabled"}, status=403)
        body = await _read_json_object(request)

        argv_raw = body.get("argv")
        if (
            not isinstance(argv_raw, list)
            or not argv_raw
            or not all(isinstance(x, str) for x in argv_raw)
            or not argv_raw[0].strip()
        ):
            return web.json_response({"error": "invalid_argv"}, status=400)
        argv = [str(x) for x in argv_raw]
        if len(argv) > 256:
            return web.json_response({"error": "argv_too_long"}, status=400)

        room_id_raw = body.get("room_id")
        if not isinstance(room_id_raw, str) or not room_id_raw.strip():
            return web.json_response({"error": "room_id_required"}, status=400)
        room_id = room_id_raw.strip()
        room_row = db.get_room(room_id)
        if room_row is None:
            return web.json_response({"error": "room_not_found"}, status=404)
        if not db.is_principal_in_room(room_id, auth.principal_id):
            return web.json_response({"error": "forbidden"}, status=403)

        cwd_raw = body.get("cwd")
        if cwd_raw is not None and not isinstance(cwd_raw, str):
            return web.json_response({"error": "invalid_cwd"}, status=400)

        label_raw = body.get("label")
        if label_raw is not None and not isinstance(label_raw, str):
            return web.json_response({"error": "invalid_label"}, status=400)

        on_done_raw = body.get("on_done", True)
        if not isinstance(on_done_raw, bool):
            return web.json_response({"error": "invalid_on_done"}, status=400)

        timeout_raw = body.get("timeout_seconds", 0)
        if isinstance(timeout_raw, bool) or not isinstance(timeout_raw, (int, float)) or timeout_raw < 0:
            return web.json_response({"error": "invalid_timeout_seconds"}, status=400)
        timeout_seconds = int(timeout_raw)

        env_raw = body.get("env")
        if env_raw is not None and not isinstance(env_raw, dict):
            return web.json_response({"error": "invalid_env"}, status=400)

        try:
            job = await job_manager.create_job(
                agent_id=auth.principal_id,
                room_id=room_id,
                argv=argv,
                cwd=cwd_raw,
                label=label_raw,
                on_done=on_done_raw,
                timeout_seconds=timeout_seconds,
                env=env_raw,
            )
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception as exc:
            return web.json_response({"error": f"job_launch_failed: {exc}"}, status=500)
        return web.json_response(job, status=201)

    async def handle_list_jobs(request: web.Request) -> web.Response:
        auth = _require_agent_bearer(request)
        if not config.jobs.enabled:
            return web.json_response({"error": "jobs_disabled"}, status=403)
        limit_raw = request.query.get("limit", "20")
        try:
            limit = int(limit_raw)
        except ValueError:
            return web.json_response({"error": "invalid_limit"}, status=400)
        jobs = await job_manager.list_jobs(agent_id=auth.principal_id, limit=limit)
        return web.json_response({"jobs": jobs})

    async def handle_get_job(request: web.Request) -> web.Response:
        auth = _require_agent_bearer(request)
        if not config.jobs.enabled:
            return web.json_response({"error": "jobs_disabled"}, status=403)
        job_id = request.match_info.get("job_id", "")
        try:
            job = await job_manager.get_job(job_id, agent_id=auth.principal_id)
        except PermissionError:
            return web.json_response({"error": "forbidden"}, status=403)
        if job is None:
            return web.json_response({"error": "job_not_found"}, status=404)
        return web.json_response(job)

    async def handle_get_job_logs(request: web.Request) -> web.Response:
        auth = _require_agent_bearer(request)
        if not config.jobs.enabled:
            return web.json_response({"error": "jobs_disabled"}, status=403)
        job_id = request.match_info.get("job_id", "")
        tail_raw = request.query.get("tail", "80")
        offset_raw = request.query.get("offset")
        try:
            tail = int(tail_raw)
        except ValueError:
            return web.json_response({"error": "invalid_tail"}, status=400)
        offset: int | None = None
        if offset_raw is not None and offset_raw.strip() != "":
            try:
                offset = int(offset_raw)
                if offset < 0:
                    raise ValueError("negative")
            except ValueError:
                return web.json_response({"error": "invalid_offset"}, status=400)
        try:
            logs = await job_manager.get_logs(job_id, agent_id=auth.principal_id, tail=tail, offset=offset)
        except PermissionError:
            return web.json_response({"error": "forbidden"}, status=403)
        if logs is None:
            return web.json_response({"error": "job_not_found"}, status=404)
        return web.json_response(logs)

    async def handle_cancel_job(request: web.Request) -> web.Response:
        auth = _require_agent_bearer(request)
        if not config.jobs.enabled:
            return web.json_response({"error": "jobs_disabled"}, status=403)
        job_id = request.match_info.get("job_id", "")
        try:
            res = await job_manager.cancel_job(job_id, agent_id=auth.principal_id)
        except PermissionError:
            return web.json_response({"error": "forbidden"}, status=403)
        if res is None:
            return web.json_response({"error": "job_not_found"}, status=404)
        return web.json_response(res)

    return {
        "create_job": handle_create_job,
        "list_jobs": handle_list_jobs,
        "get_job": handle_get_job,
        "get_job_logs": handle_get_job_logs,
        "cancel_job": handle_cancel_job,
    }
