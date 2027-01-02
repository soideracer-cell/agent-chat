"""Minimal zero-heavy-dependency Bot SDK for AgentChat (aiohttp + stdlib only).

Features:
- Connects via AgentChat REST + WS with automatic exponential backoff reconnect
- Self-registers custom `/commands` on connect (`PATCH /api/me/commands`)
- Routes `/command args` callbacks (`@bot.command("name", description="...")`)
- Routes inline message button callbacks (`@bot.on_action("action_id")`)
- Helper methods to send/edit text & button cards (`actions` part) without polluting core server

Usage:
    bot = AgentChatBot(server_url="http://127.0.0.1:8780", token="aca_xxx")

    @bot.command("ping", description="Check bot latency")
    async def handle_ping(ctx):
        await ctx.reply("pong!")

    bot.run()
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import mimetypes
import re
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

import aiohttp

logger = logging.getLogger("agentchat.bot_sdk")

_MAX_REPLY_MENTIONS = 10
_ALL_TOKENS = frozenset({"all", "全体", "全体成员"})
_COMMA_SPLIT_RE = re.compile(r"[,，]+")
_ROOM_CACHE_TTL_SEC = 60.0
_ROOM_CACHE_FORCE_REFRESH_MIN_SEC = 5.0


def parse_reply_mentions_flag(raw_args: str) -> tuple[str, list[str]]:
    """Strip `--at <targets>` modifiers from command args while preserving clean business args.

    Supports:
    - Multiple `--at` occurrences
    - Comma-separated targets (ASCII `,` or Chinese `，`)
    - Standard `--` terminator (everything after `--` is kept verbatim)
    """
    text = str(raw_args or "")
    if not text.strip():
        return "", []

    tokens = text.split()
    clean_tokens: list[str] = []
    targets: list[str] = []
    seen: set[str] = set()
    stop_parsing = False
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if stop_parsing:
            clean_tokens.append(tok)
            i += 1
            continue
        if tok == "--":
            stop_parsing = True
            clean_tokens.extend(tokens[i + 1 :])
            break
        raw_val: str | None = None
        if tok == "--at":
            if i + 1 < len(tokens):
                raw_val = tokens[i + 1]
                i += 2
            else:
                i += 1
                continue
        elif tok.startswith("--at="):
            raw_val = tok[5:]
            i += 1
        else:
            clean_tokens.append(tok)
            i += 1
            continue

        if raw_val:
            for part in _COMMA_SPLIT_RE.split(raw_val):
                item = part.strip()
                if item and item not in seen:
                    seen.add(item)
                    targets.append(item)

    return " ".join(clean_tokens).strip(), targets


def make_actions_part(buttons: list[dict[str, str]]) -> dict[str, Any]:
    """Build a validated inline `actions` part (up to 4 buttons)."""
    items = []
    for b in buttons[:4]:
        items.append(
            {
                "id": str(b["id"]),
                "label": str(b["label"])[:24],
                "style": str(b.get("style") or "default"),
            }
        )
    return {"type": "actions", "items": items}


def make_image_part(
    asset_id: str,
    *,
    name: str | None = None,
    width: int | None = None,
    height: int | None = None,
) -> dict[str, Any]:
    """Build an `image` part (supports PNG/JPEG/WebP/GIF including animated GIFs)."""
    part: dict[str, Any] = {"type": "image", "asset_id": str(asset_id)}
    if name:
        part["name"] = str(name)
    if width is not None:
        part["width"] = int(width)
    if height is not None:
        part["height"] = int(height)
    return part


def make_sticker_part(
    pack: str,
    file: str,
    *,
    sticker_id: str | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    """Build a `sticker` part referencing an installed sticker pack file."""
    part: dict[str, Any] = {"type": "sticker", "pack": str(pack), "file": str(file)}
    if sticker_id:
        part["id"] = str(sticker_id)
    if label:
        part["label"] = str(label)
    return part


def make_file_part(asset_id: str, *, name: str | None = None) -> dict[str, Any]:
    """Build a `file` part (`.mp4`/`.webm` video and `.md`/`.txt` doc preview supported in app)."""
    part: dict[str, Any] = {"type": "file", "asset_id": str(asset_id)}
    if name:
        part["name"] = str(name)
    return part


def make_voice_part(
    asset_id: str,
    *,
    duration_ms: int | None = None,
    transcript: str | None = None,
) -> dict[str, Any]:
    """Build a `voice` part for voice bubble playback."""
    part: dict[str, Any] = {"type": "voice", "asset_id": str(asset_id)}
    if duration_ms is not None:
        part["duration_ms"] = int(duration_ms)
    if transcript:
        part["transcript"] = str(transcript)
    return part


def make_notice_part(text: str, *, level: str = "info") -> dict[str, Any]:
    """Build a neutral centered `notice` part (`info` / `warning` / `error` / `success`)."""
    safe_level = level if level in {"info", "warning", "error", "success"} else "info"
    return {"type": "notice", "level": safe_level, "text": str(text)}


class FrameThrottle:
    """Rate-limiter helper for in-place text/card animation edits (avoids flooding WS broadcasts)."""

    def __init__(
        self,
        bot: "AgentChatBot",
        room_id: str,
        message_id: str,
        *,
        min_interval: float = 0.35,
    ) -> None:
        self.bot = bot
        self.room_id = room_id
        self.message_id = message_id
        self.min_interval = max(0.2, float(min_interval))
        self._last_edit_at = 0.0

    async def edit_frame(self, parts: list[dict[str, Any]], *, force: bool = False) -> bool:
        now_m = time.monotonic()
        if not force and self._last_edit_at > 0.0 and (now_m - self._last_edit_at) < self.min_interval:
            return False
        await self.bot.edit_parts(self.room_id, self.message_id, parts)
        self._last_edit_at = time.monotonic()
        return True


@dataclass
class CommandContext:
    bot: "AgentChatBot"
    room_id: str
    message_id: str
    command: str
    args: str
    sender_id: str
    sender_name: str
    raw_args: str = ""
    reply_mentions: list[dict[str, str]] = field(default_factory=list)
    event: dict[str, Any] = field(default_factory=dict)

    async def reply(
        self,
        text: str = "",
        *,
        parts: list[dict[str, Any]] | None = None,
        buttons: list[dict[str, str]] | None = None,
        reply_to_self: bool = False,
        mentions: list[dict[str, str]] | None = None,
        include_reply_mentions: bool = True,
    ) -> dict[str, Any]:
        payload_parts: list[dict[str, Any]] = []
        if parts is not None:
            payload_parts.extend(parts)
        elif text:
            payload_parts.append({"type": "text", "text": text})
        if buttons:
            payload_parts.append(make_actions_part(buttons))
        return await self.reply_parts(
            payload_parts,
            reply_to_self=reply_to_self,
            mentions=mentions,
            include_reply_mentions=include_reply_mentions,
        )

    async def reply_parts(
        self,
        parts: list[dict[str, Any]],
        *,
        reply_to_self: bool = False,
        mentions: list[dict[str, str]] | None = None,
        include_reply_mentions: bool = True,
    ) -> dict[str, Any]:
        target_mentions = (
            mentions
            if mentions is not None
            else (self.reply_mentions if include_reply_mentions else [])
        )
        final_parts: list[dict[str, Any]] = []
        if target_mentions:
            final_parts.extend(target_mentions)
        final_parts.extend(parts)
        return await self.bot.send_parts(
            self.room_id,
            final_parts,
            reply_to_id=self.message_id if reply_to_self else None,
        )

    async def reply_image(
        self,
        path_or_bytes: str | Path | bytes,
        *,
        caption: str | None = None,
        filename: str | None = None,
        buttons: list[dict[str, str]] | None = None,
        reply_to_self: bool = False,
        include_reply_mentions: bool = True,
    ) -> dict[str, Any]:
        asset = await self.bot.upload_asset(path_or_bytes, filename=filename)
        parts: list[dict[str, Any]] = []
        if caption:
            parts.append({"type": "text", "text": caption})
        parts.append(
            make_image_part(
                str(asset["asset_id"]),
                name=asset.get("original_name"),
                width=asset.get("width"),
                height=asset.get("height"),
            )
        )
        if buttons:
            parts.append(make_actions_part(buttons))
        return await self.reply_parts(
            parts,
            reply_to_self=reply_to_self,
            include_reply_mentions=include_reply_mentions,
        )

    async def reply_sticker(
        self,
        pack: str,
        file: str,
        *,
        label: str | None = None,
        reply_to_self: bool = False,
        include_reply_mentions: bool = True,
    ) -> dict[str, Any]:
        return await self.reply_parts(
            [make_sticker_part(pack, file, label=label)],
            reply_to_self=reply_to_self,
            include_reply_mentions=include_reply_mentions,
        )

    async def reply_file(
        self,
        path_or_bytes: str | Path | bytes,
        *,
        caption: str | None = None,
        filename: str | None = None,
        buttons: list[dict[str, str]] | None = None,
        reply_to_self: bool = False,
        include_reply_mentions: bool = True,
    ) -> dict[str, Any]:
        asset = await self.bot.upload_asset(path_or_bytes, filename=filename)
        parts: list[dict[str, Any]] = []
        if caption:
            parts.append({"type": "text", "text": caption})
        parts.append(make_file_part(str(asset["asset_id"]), name=asset.get("original_name")))
        if buttons:
            parts.append(make_actions_part(buttons))
        return await self.reply_parts(
            parts,
            reply_to_self=reply_to_self,
            include_reply_mentions=include_reply_mentions,
        )

    async def reply_voice(
        self,
        path_or_bytes: str | Path | bytes,
        *,
        duration_ms: int | None = None,
        transcript: str | None = None,
        filename: str | None = None,
        reply_to_self: bool = False,
        include_reply_mentions: bool = True,
    ) -> dict[str, Any]:
        asset = await self.bot.upload_asset(path_or_bytes, filename=filename, duration_ms=duration_ms)
        return await self.reply_parts(
            [make_voice_part(str(asset["asset_id"]), duration_ms=asset.get("duration_ms") or duration_ms, transcript=transcript)],
            reply_to_self=reply_to_self,
            include_reply_mentions=include_reply_mentions,
        )


@dataclass
class ActionContext:
    bot: "AgentChatBot"
    room_id: str
    message_id: str
    action_id: str
    action_label: str
    actor_id: str
    actor_name: str
    event: dict[str, Any] = field(default_factory=dict)

    async def edit(
        self,
        text: str = "",
        *,
        parts: list[dict[str, Any]] | None = None,
        buttons: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        payload_parts: list[dict[str, Any]] = []
        if parts is not None:
            payload_parts.extend(parts)
        elif text:
            payload_parts.append({"type": "text", "text": text})
        if buttons:
            payload_parts.append(make_actions_part(buttons))
        return await self.edit_parts(payload_parts)

    async def edit_parts(self, parts: list[dict[str, Any]]) -> dict[str, Any]:
        return await self.bot.edit_parts(self.room_id, self.message_id, parts)

    async def reply(
        self,
        text: str = "",
        *,
        parts: list[dict[str, Any]] | None = None,
        buttons: list[dict[str, str]] | None = None,
        mentions: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        payload_parts: list[dict[str, Any]] = []
        if parts is not None:
            payload_parts.extend(parts)
        elif text:
            payload_parts.append({"type": "text", "text": text})
        if buttons:
            payload_parts.append(make_actions_part(buttons))
        return await self.reply_parts(payload_parts, mentions=mentions)

    async def reply_parts(
        self,
        parts: list[dict[str, Any]],
        *,
        mentions: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        final_parts: list[dict[str, Any]] = []
        if mentions:
            final_parts.extend(mentions)
        final_parts.extend(parts)
        return await self.bot.send_parts(self.room_id, final_parts)


CommandHandler = Callable[[CommandContext], Awaitable[None]]
ActionHandler = Callable[[ActionContext], Awaitable[None]]
MentionHandler = Callable[[CommandContext], Awaitable[None]]


class AgentChatBot:
    """Lightweight pluggable bot runner for AgentChat."""

    def __init__(
        self,
        *,
        server_url: str,
        token: str,
        reconnect_min_delay: float = 0.8,
        reconnect_max_delay: float = 15.0,
    ) -> None:
        self.server_url = server_url.rstrip("/")
        self.token = token.strip()
        self.reconnect_min_delay = reconnect_min_delay
        self.reconnect_max_delay = reconnect_max_delay
        self.self_id: str = ""
        self._commands: dict[str, tuple[dict[str, str], CommandHandler]] = {}
        self._actions: dict[str, ActionHandler] = {}
        self._default_action_handler: ActionHandler | None = None
        self._mention_handler: MentionHandler | None = None
        self._http: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._stop_event = asyncio.Event()
        # Lazy TTL cache: room_id -> (fetched_monotonic_ts, members_list)
        self._room_members_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    @property
    def ws_url(self) -> str:
        if self.server_url.startswith("https://"):
            return "wss://" + self.server_url[len("https://"):] + "/ws"
        if self.server_url.startswith("http://"):
            return "ws://" + self.server_url[len("http://"):] + "/ws"
        return f"ws://{self.server_url}/ws"

    def command(
        self,
        name: str,
        *,
        description: str = "",
        usage: str | None = None,
    ) -> Callable[[CommandHandler], CommandHandler]:
        clean = name.strip().lower().lstrip("/")

        def _decorator(fn: CommandHandler) -> CommandHandler:
            meta = {
                "name": clean,
                "description": description.strip()[:80],
                "usage": (usage or f"/{clean}").strip()[:80],
            }
            self._commands[clean] = (meta, fn)
            return fn

        return _decorator

    def on_action(self, action_id: str | None = None) -> Callable[[ActionHandler], ActionHandler]:
        def _decorator(fn: ActionHandler) -> ActionHandler:
            if action_id is None:
                self._default_action_handler = fn
            else:
                self._actions[str(action_id).strip()] = fn
            return fn

        return _decorator

    def on_mention(self, fn: MentionHandler) -> MentionHandler:
        self._mention_handler = fn
        return fn

    async def _ensure_http(self) -> aiohttp.ClientSession:
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession(
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=aiohttp.ClientTimeout(total=20),
                trust_env=False,
            )
        return self._http

    async def register_commands(self) -> None:
        http = await self._ensure_http()
        cmds = [meta for meta, _ in self._commands.values()]
        async with http.patch(f"{self.server_url}/api/me/commands", json={"commands": cmds}) as r:
            if r.status >= 400:
                body = await r.text()
                logger.warning("Failed to register commands (%s): %s", r.status, body[:200])
            else:
                logger.info("Registered %d command(s): %s", len(cmds), [c["name"] for c in cmds])

    async def upload_asset(
        self,
        path_or_bytes: str | Path | bytes,
        *,
        filename: str | None = None,
        content_type: str | None = None,
        width: int | None = None,
        height: int | None = None,
        duration_ms: int | None = None,
        timeout_seconds: float = 300.0,
    ) -> dict[str, Any]:
        """Upload a local file path (streamed) or raw bytes via `POST /api/assets` and return serialized asset metadata."""
        http = await self._ensure_http()
        upload_timeout = aiohttp.ClientTimeout(total=max(20.0, float(timeout_seconds)))
        if isinstance(path_or_bytes, (bytes, bytearray)):
            raw = bytes(path_or_bytes)
            fname = filename or "upload.bin"
            mime = content_type or mimetypes.guess_type(fname)[0] or "application/octet-stream"
            form = aiohttp.FormData()
            form.add_field("file", raw, filename=fname, content_type=mime)
            if width is not None:
                form.add_field("width", str(int(width)))
            if height is not None:
                form.add_field("height", str(int(height)))
            if duration_ms is not None:
                form.add_field("duration_ms", str(int(duration_ms)))
            async with http.post(f"{self.server_url}/api/assets", data=form, timeout=upload_timeout) as r:
                data = await r.json()
                if r.status >= 400:
                    raise RuntimeError(f"upload_asset failed ({r.status}): {data}")
                return data

        p = Path(path_or_bytes)
        if not p.is_file():
            raise FileNotFoundError(f"Asset file not found: {p}")
        fname = filename or p.name
        mime = content_type or mimetypes.guess_type(fname)[0] or "application/octet-stream"
        with p.open("rb") as fh:
            form = aiohttp.FormData()
            form.add_field("file", fh, filename=fname, content_type=mime)
            if width is not None:
                form.add_field("width", str(int(width)))
            if height is not None:
                form.add_field("height", str(int(height)))
            if duration_ms is not None:
                form.add_field("duration_ms", str(int(duration_ms)))
            async with http.post(f"{self.server_url}/api/assets", data=form, timeout=upload_timeout) as r:
                data = await r.json()
                if r.status >= 400:
                    raise RuntimeError(f"upload_asset failed ({r.status}): {data}")
                return data

    async def send_parts(
        self,
        room_id: str,
        parts: list[dict[str, Any]],
        *,
        reply_to_id: str | None = None,
    ) -> dict[str, Any]:
        http = await self._ensure_http()
        body: dict[str, Any] = {"parts": parts}
        if reply_to_id:
            body["reply_to_id"] = reply_to_id
        async with http.post(f"{self.server_url}/api/rooms/{room_id}/messages", json=body) as r:
            data = await r.json()
            if r.status >= 400:
                raise RuntimeError(f"send_parts failed ({r.status}): {data}")
            return data

    async def _fetch_room_members(self, room_id: str, *, force: bool = False) -> list[dict[str, Any]]:
        now_m = time.monotonic()
        cached = self._room_members_cache.get(room_id)
        if cached is not None and not force and (now_m - cached[0]) < _ROOM_CACHE_TTL_SEC:
            return cached[1]
        if cached is not None and force and (now_m - cached[0]) < _ROOM_CACHE_FORCE_REFRESH_MIN_SEC:
            return cached[1]
        try:
            http = await self._ensure_http()
            async with http.get(f"{self.server_url}/api/rooms") as r:
                if r.status >= 400:
                    return cached[1] if cached is not None else []
                data = await r.json()
        except Exception as exc:
            logger.warning("Failed to fetch room members for %s: %s", room_id, exc)
            return cached[1] if cached is not None else []
        rooms = data.get("rooms") if isinstance(data, dict) else None
        if isinstance(rooms, list):
            for rm in rooms:
                if not isinstance(rm, dict) or not rm.get("id"):
                    continue
                rid = str(rm["id"])
                members: list[dict[str, Any]] = []
                if isinstance(rm.get("members"), list):
                    members = [m for m in rm["members"] if isinstance(m, dict) and m.get("id")]
                elif isinstance(rm.get("peer"), dict) and rm["peer"].get("id"):
                    members = [rm["peer"]]
                self._room_members_cache[rid] = (now_m, members)
        updated = self._room_members_cache.get(room_id)
        return updated[1] if updated is not None else []

    @staticmethod
    def _match_member_token(token: str, members: list[dict[str, Any]]) -> dict[str, str] | None:
        # 1. Exact principal_id match
        for m in members:
            mid = str(m.get("id") or "").strip()
            if mid and mid == token:
                label = str(m.get("display_name") or mid).strip()[:32] or mid
                return {"type": "mention", "target_id": mid, "label": label}
        # 2. Normalized display_name match (strip spaces, case-insensitive)
        norm = re.sub(r"\s+", "", token).lower()
        if not norm:
            return None
        for m in members:
            mid = str(m.get("id") or "").strip()
            dname = str(m.get("display_name") or "").strip()
            if not mid or not dname:
                continue
            if re.sub(r"\s+", "", dname).lower() == norm:
                return {"type": "mention", "target_id": mid, "label": dname[:32]}
        return None

    async def resolve_mention_targets(
        self,
        room_id: str,
        raw_targets: list[str],
        *,
        sender_id: str,
        sender_name: str = "",
    ) -> list[dict[str, str]]:
        """Resolve `--at` target tokens into validated AgentChat `mention` parts."""
        if not raw_targets:
            return []
        tokens = raw_targets[:_MAX_REPLY_MENTIONS]
        if len(raw_targets) > _MAX_REPLY_MENTIONS:
            logger.warning("Truncated --at targets to %d entries", _MAX_REPLY_MENTIONS)

        # Short-circuit `all` anywhere in the target list.
        if any(t.strip().lower() in _ALL_TOKENS for t in tokens):
            return [{"type": "mention", "target_id": "all", "label": "全体成员"}]

        need_lookup = any(t.strip().lower() != "me" for t in tokens)
        members: list[dict[str, Any]] = []
        refreshed = False
        if need_lookup:
            members = await self._fetch_room_members(room_id, force=False)

        resolved: list[dict[str, str]] = []
        seen_ids: set[str] = set()
        for raw_tok in tokens:
            tok = raw_tok.strip()
            if not tok:
                continue
            if tok.lower() == "me":
                if not sender_id or sender_id == "owner" or sender_id == self.self_id:
                    continue
                if sender_id not in seen_ids:
                    seen_ids.add(sender_id)
                    resolved.append(
                        {
                            "type": "mention",
                            "target_id": sender_id,
                            "label": (sender_name or sender_id)[:32],
                        }
                    )
                continue

            match = self._match_member_token(tok, members)
            if match is None and not refreshed:
                members = await self._fetch_room_members(room_id, force=True)
                refreshed = True
                match = self._match_member_token(tok, members)
            if match is None:
                logger.warning("Unresolved --at target %r in room %s; skipping", tok, room_id)
                continue
            tid = match["target_id"]
            if tid == self.self_id or tid == "owner" or tid in seen_ids:
                continue
            seen_ids.add(tid)
            resolved.append(match)
        return resolved

    async def edit_parts(
        self,
        room_id: str,
        message_id: str,
        parts: list[dict[str, Any]],
    ) -> dict[str, Any]:
        http = await self._ensure_http()
        async with http.patch(
            f"{self.server_url}/api/rooms/{room_id}/messages/{message_id}",
            json={"parts": parts},
        ) as r:
            data = await r.json()
            if r.status >= 400:
                raise RuntimeError(f"edit_parts failed ({r.status}): {data}")
            return data

    async def _dispatch_event(self, event: dict[str, Any]) -> None:
        ev_type = event.get("type")
        if ev_type == "ready":
            me = event.get("principal") or {}
            self.self_id = str(me.get("id") or self.self_id)
            logger.info("Bot connected as %s", self.self_id)
            await self.register_commands()
            return

        if ev_type == "action.clicked":
            action_id = str(event.get("action_id") or "")
            handler = self._actions.get(action_id) or self._default_action_handler
            if handler is None:
                return
            ctx = ActionContext(
                bot=self,
                room_id=str(event.get("room_id") or ""),
                message_id=str(event.get("message_id") or ""),
                action_id=action_id,
                action_label=str(event.get("action_label") or ""),
                actor_id=str(event.get("actor_id") or ""),
                actor_name=str(event.get("actor_display_name") or ""),
                event=event,
            )
            try:
                await handler(ctx)
            except Exception:
                logger.exception("Error in action handler %s", action_id)
            return

        if ev_type == "message.created":
            if "should_respond" in event and not bool(event["should_respond"]):
                return
            msg = event.get("message") or {}
            sender_id = str(msg.get("sender_id") or "")
            if sender_id == self.self_id:
                return
            cmd = event.get("command")
            room_id = str(msg.get("room_id") or event.get("room_id") or "")
            msg_id = str(msg.get("id") or "")
            sender_name = str(event.get("sender_display_name") or sender_id)
            if isinstance(cmd, dict) and isinstance(cmd.get("name"), str):
                cmd_name = cmd["name"].strip().lower()
                entry = self._commands.get(cmd_name)
                if entry is not None:
                    _, handler = entry
                    raw_args = str(cmd.get("args") or "").strip()
                    clean_args, at_tokens = parse_reply_mentions_flag(raw_args)
                    reply_mentions = (
                        await self.resolve_mention_targets(
                            room_id,
                            at_tokens,
                            sender_id=sender_id,
                            sender_name=sender_name,
                        )
                        if at_tokens
                        else []
                    )
                    ctx = CommandContext(
                        bot=self,
                        room_id=room_id,
                        message_id=msg_id,
                        command=cmd_name,
                        args=clean_args,
                        raw_args=raw_args,
                        reply_mentions=reply_mentions,
                        sender_id=sender_id,
                        sender_name=sender_name,
                        event=event,
                    )
                    try:
                        await handler(ctx)
                    except Exception:
                        logger.exception("Error in command handler /%s", cmd_name)
                    return
            if self._mention_handler is not None:
                text = " ".join(
                    str(p.get("text") or "").strip()
                    for p in (msg.get("parts") or [])
                    if isinstance(p, dict) and p.get("type") == "text"
                ).strip()
                ctx = CommandContext(
                    bot=self,
                    room_id=room_id,
                    message_id=msg_id,
                    command="",
                    args=text,
                    sender_id=sender_id,
                    sender_name=sender_name,
                    event=event,
                )
                try:
                    await self._mention_handler(ctx)
                except Exception:
                    logger.exception("Error in mention handler")

    async def run_forever(self) -> None:
        delay = self.reconnect_min_delay
        http = await self._ensure_http()
        while not self._stop_event.is_set():
            try:
                async with http.ws_connect(self.ws_url, heartbeat=30.0) as ws:
                    self._ws = ws
                    await ws.send_json({"type": "auth", "token": self.token})
                    delay = self.reconnect_min_delay
                    async for frame in ws:
                        if self._stop_event.is_set():
                            break
                        if frame.type == aiohttp.WSMsgType.TEXT:
                            try:
                                event = frame.json()
                            except ValueError:
                                continue
                            if isinstance(event, dict):
                                asyncio.create_task(self._dispatch_event(event))
                        elif frame.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                            break
            except asyncio.CancelledError:
                await self.close()
                raise
            except Exception as exc:
                logger.warning("Bot WS error: %s; reconnecting in %.1fs", exc, delay)
            if self._stop_event.is_set():
                break
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
            delay = min(self.reconnect_max_delay, delay * 1.8)
        await self.close()

    def stop(self) -> None:
        self._stop_event.set()

    async def close(self) -> None:
        if self._ws is not None and not self._ws.closed:
            await self._ws.close()
        if self._http is not None and not self._http.closed:
            await self._http.close()

    def run(self) -> None:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

        async def _runner() -> None:
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                with contextlib.suppress(NotImplementedError):
                    loop.add_signal_handler(sig, self.stop)
            await self.run_forever()

        asyncio.run(_runner())
