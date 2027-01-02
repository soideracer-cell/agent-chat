"""WebSocket real-time hub with multi-connection presence, typing TTL, and sync."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import Any

from aiohttp import WSMsgType, web
from aiohttp.client_exceptions import ClientConnectionResetError

from .auth import AuthContext, authenticate_token, resolve_request_auth, validate_origin
from .config import AppConfig
from .db import Database, is_room_member, now_ms, room_members
from .status import serialize_principal as _serialize_principal_row

logger = logging.getLogger("agentchat.ws")

WS_AUTH_TIMEOUT_SECONDS = 5.0
WS_CLOSE_UNAUTHORIZED = 4001
WS_CLOSE_FORBIDDEN = 4003
TYPING_TTL_MS = 15_000


@dataclass(eq=False)
class WsClient:
    ws: web.WebSocketResponse
    auth: AuthContext

    @property
    def principal_id(self) -> str:
        return self.auth.principal_id

    @property
    def device_id(self) -> str | None:
        return self.auth.device_id


class WsHub:
    """Tracks multi-connection presence and dispatches room/principal events."""

    def __init__(
        self,
        db: Database,
        config: AppConfig,
        *,
        typing_ttl_ms: int = TYPING_TTL_MS,
        auth_timeout_seconds: float = WS_AUTH_TIMEOUT_SECONDS,
    ) -> None:
        self.db = db
        self.config = config
        self.typing_ttl_ms = typing_ttl_ms
        self.auth_timeout_seconds = auth_timeout_seconds
        self._connections: dict[str, set[WsClient]] = {}
        self._typing_tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._status_expiry_tasks: dict[str, asyncio.Task[None]] = {}

    def is_online(self, principal_id: str) -> bool:
        return bool(self._connections.get(principal_id))

    def connection_count(self, principal_id: str) -> int:
        return len(self._connections.get(principal_id, ()))

    def _merge_config_agent_meta(self, principal_id: str, meta: dict[str, Any] | None) -> dict[str, Any] | None:
        agent_entry = next(
            (a for a in self.config.agents if isinstance(a, dict) and a.get("id") == principal_id),
            None,
        )
        cfg_meta = agent_entry.get("meta") if isinstance(agent_entry, dict) and isinstance(agent_entry.get("meta"), dict) else None
        if not cfg_meta:
            return meta
        merged = dict(meta) if isinstance(meta, dict) else {}
        for key, val in cfg_meta.items():
            if key not in merged or merged[key] is None:
                merged[key] = val
        return merged

    def _serialize_principal(self, row: Any) -> dict[str, Any]:
        return _serialize_principal_row(
            row,
            online=self.is_online(str(row["id"])),
            config=self.config,
        )

    def serialize_room(
        self,
        row: Any,
        *,
        viewer_id: str | None = None,
        member_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        room_id = str(row["id"])
        kind = str(row["kind"])
        mids = list(member_ids) if member_ids is not None else self.db.get_room_member_ids(room_id)
        try:
            name = row["name"]
        except (KeyError, IndexError, TypeError):
            name = None
        try:
            trigger_mode = str(row["trigger_mode"] or "mention_only")
        except (KeyError, IndexError, TypeError):
            trigger_mode = "mention_only"
        try:
            max_bot_hops = int(row["max_bot_hops"] if row["max_bot_hops"] is not None else 5)
        except (KeyError, IndexError, TypeError):
            max_bot_hops = 5
        try:
            hop_count = int(row["hop_count"] or 0)
        except (KeyError, IndexError, TypeError):
            hop_count = 0

        peer_id = ""
        peer_payload = None
        peer_online = False
        if kind == "dm":
            if viewer_id:
                peer_id = next((m for m in mids if m != viewer_id), str(row["peer_id"]))
            else:
                peer_id = str(row["peer_id"])
            peer_row = self.db.get_principal(peer_id)
            if peer_row is not None:
                peer_payload = self._serialize_principal(peer_row)
            peer_online = self.is_online(peer_id)

        members_payload: list[dict[str, Any]] = []
        if kind == "group":
            for mid in mids:
                mrow = self.db.get_principal(mid)
                if mrow is not None:
                    members_payload.append(self._serialize_principal(mrow))

        return {
            "id": room_id,
            "kind": kind,
            "dm_key": row["dm_key"],
            "peer_id": peer_id,
            "peer": peer_payload,
            "peer_online": peer_online,
            "name": name,
            "trigger_mode": trigger_mode,
            "max_bot_hops": max_bot_hops,
            "hop_count": hop_count,
            "member_ids": mids,
            "members": members_payload,
            "pinned": bool(row["pinned"]),
            "last_seq": int(row["last_seq"]),
            "created_at": row["created_at"],
        }

    def build_rooms_payload(self, principal_id: str) -> list[dict[str, Any]]:
        entries = self.db.list_rooms_for_principal(principal_id)
        rooms: list[dict[str, Any]] = []
        for entry in entries:
            row = entry["row"]
            mids = entry.get("member_ids") or self.db.get_room_member_ids(str(row["id"]))
            base = self.serialize_room(row, viewer_id=principal_id, member_ids=mids)
            last_msg = None
            if row["last_msg_id"] is not None:
                try:
                    parts = json.loads(row["last_msg_parts_json"])
                except (TypeError, ValueError):
                    parts = []
                last_msg = {
                    "id": row["last_msg_id"],
                    "seq": row["last_msg_seq"],
                    "sender_id": row["last_msg_sender_id"],
                    "sender_kind": row["last_msg_sender_kind"],
                    "parts": parts,
                    "retracted": bool(row["last_msg_retracted"]),
                    "created_at": row["last_msg_created_at"],
                }
            base["last_seq"] = entry["last_seq"]
            base["last_read_seq"] = entry["last_read_seq"]
            base["unread_count"] = entry["unread_count"]
            base["last_message"] = last_msg
            rooms.append(base)
        return rooms

    @staticmethod
    def serialize_message(row: Any) -> dict[str, Any]:
        return WsHub._serialize_message(row)

    @staticmethod
    def _serialize_message(row: Any) -> dict[str, Any]:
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

    async def _send_json(self, client: WsClient, payload: dict[str, Any]) -> bool:
        if client.ws.closed:
            return False
        try:
            await client.ws.send_json(payload)
            return True
        except (ConnectionResetError, RuntimeError):
            return False

    async def send_to_principal(self, principal_id: str, payload: dict[str, Any]) -> None:
        clients = list(self._connections.get(principal_id, ()))
        for client in clients:
            await self._send_json(client, payload)

    async def send_to_room(
        self,
        room_row: Any,
        payload: dict[str, Any],
        *,
        exclude_client: WsClient | None = None,
        member_ids: list[str] | None = None,
    ) -> None:
        recipients = member_ids if member_ids is not None else self.db.get_room_member_ids(str(room_row["id"]))
        for member_id in recipients:
            clients = list(self._connections.get(member_id, ()))
            for client in clients:
                if exclude_client is not None and client is exclude_client:
                    continue
                await self._send_json(client, payload)

    async def broadcast_room_event(
        self,
        event_type: str,
        room_row: Any,
        *,
        extra_recipients: list[str] | None = None,
    ) -> None:
        room_id = str(room_row["id"])
        mids = self.db.get_room_member_ids(room_id)
        recipients = list(dict.fromkeys([*mids, *(extra_recipients or ())]))
        for member_id in recipients:
            clients = list(self._connections.get(member_id, ()))
            if not clients:
                continue
            if event_type == "room.removed":
                payload: dict[str, Any] = {"type": "room.removed", "room_id": room_id}
            else:
                payload = {
                    "type": event_type,
                    "room": self.serialize_room(room_row, viewer_id=member_id, member_ids=mids),
                }
            for client in clients:
                await self._send_json(client, payload)

    async def _broadcast_presence(
        self,
        principal_id: str,
        online: bool,
        *,
        exclude_client: WsClient | None = None,
    ) -> None:
        event = {
            "type": "presence",
            "principal_id": principal_id,
            "online": online,
        }
        # Notify all currently connected principals (small private 1v1 hub).
        targets = {
            pid
            for pid, conns in self._connections.items()
            if conns
        }
        for target_id in targets:
            for client in list(self._connections.get(target_id, ())):
                if exclude_client is not None and client is exclude_client:
                    continue
                await self._send_json(client, event)

    async def _set_typing(
        self,
        room_row: Any,
        principal_id: str,
        active: bool,
        *,
        ttl_ms: int | None = None,
    ) -> None:
        room_id = str(room_row["id"])
        key = (room_id, principal_id)
        existing_task = self._typing_tasks.pop(key, None)
        if existing_task is not None and not existing_task.done():
            existing_task.cancel()

        effective_ttl = self.typing_ttl_ms if ttl_ms is None else max(50, int(ttl_ms))
        await self.send_to_room(
            room_row,
            {
                "type": "typing",
                "room_id": room_id,
                "principal_id": principal_id,
                "active": active,
                "ttl_ms": effective_ttl if active else 0,
            },
        )

        if active:
            async def _expire() -> None:
                try:
                    await asyncio.sleep(effective_ttl / 1000.0)
                except asyncio.CancelledError:
                    return
                if self._typing_tasks.get(key) is asyncio.current_task():
                    self._typing_tasks.pop(key, None)
                current_room = self.db.get_room(room_id)
                if current_room is not None:
                    await self.send_to_room(
                        current_room,
                        {
                            "type": "typing",
                            "room_id": room_id,
                            "principal_id": principal_id,
                            "active": False,
                            "ttl_ms": 0,
                        },
                    )

            self._typing_tasks[key] = asyncio.create_task(_expire())

    async def clear_typing(self, room_row: Any, principal_id: str) -> None:
        key = (str(room_row["id"]), principal_id)
        if key in self._typing_tasks:
            await self._set_typing(room_row, principal_id, False)

    async def _clear_all_typing_for_principal(self, principal_id: str) -> None:
        keys = [k for k in self._typing_tasks if k[1] == principal_id]
        for room_id, _pid in keys:
            task = self._typing_tasks.pop((room_id, principal_id), None)
            if task is not None and not task.done():
                task.cancel()
            room_row = self.db.get_room(room_id)
            if room_row is not None:
                await self.send_to_room(
                    room_row,
                    {
                        "type": "typing",
                        "room_id": room_id,
                        "principal_id": principal_id,
                        "active": False,
                        "ttl_ms": 0,
                    },
                )

    async def broadcast_message_created(
        self,
        room_row: Any,
        message: dict[str, Any],
        reply_preview: dict[str, Any] | None,
        command: dict[str, str] | None,
        *,
        sender_display_name: str | None = None,
        force_notify: bool = False,
        mentions: list[str] | None = None,
        dispatch_targets: list[str] | None = None,
        member_ids: list[str] | None = None,
        source: str | None = None,
        wake_agent: bool = False,
        job_meta: dict[str, Any] | None = None,
        poke_meta: dict[str, Any] | None = None,
    ) -> None:
        sender_id = str(message["sender_id"])
        room_id = str(room_row["id"])
        room_kind = str(room_row["kind"])
        await self.clear_typing(room_row, sender_id)
        if sender_display_name is None:
            sender_row = self.db.get_principal(sender_id)
            sender_display_name = str(sender_row["display_name"]) if sender_row is not None else sender_id
        try:
            room_name = room_row["name"]
        except (KeyError, IndexError, TypeError):
            room_name = None
        try:
            trigger_mode = str(room_row["trigger_mode"] or "mention_only")
        except (KeyError, IndexError, TypeError):
            trigger_mode = "mention_only"

        targets = list(dispatch_targets) if dispatch_targets is not None else []
        target_set = set(targets)
        mention_list = list(mentions) if mentions is not None else []
        recipients = member_ids if member_ids is not None else self.db.get_room_member_ids(room_id)

        base_payload: dict[str, Any] = {
            "type": "message.created",
            "room_id": room_id,
            "room_kind": room_kind,
            "room_name": room_name,
            "trigger_mode": trigger_mode if room_kind == "group" else None,
            "sender_display_name": sender_display_name,
            "message": message,
            "reply_preview": reply_preview,
            "command": command,
            "mentions": mention_list,
            "dispatch_targets": targets,
        }
        if force_notify:
            base_payload["force_notify"] = True
        if source:
            base_payload["source"] = source
        if wake_agent:
            base_payload["wake_agent"] = True
        if isinstance(job_meta, dict):
            base_payload["job_meta"] = job_meta
        if isinstance(poke_meta, dict):
            base_payload["poke_meta"] = poke_meta

        for member_id in recipients:
            clients = list(self._connections.get(member_id, ()))
            if not clients:
                continue
            per_client_payload = {
                **base_payload,
                "should_respond": member_id in target_set,
            }
            for client in clients:
                await self._send_json(client, per_client_payload)

    async def broadcast_session_closed(
        self,
        target_principal_id: str,
        handoff: dict[str, Any],
    ) -> None:
        await self.send_to_principal(
            target_principal_id,
            {
                "type": "session.closed",
                "handoff": handoff,
            },
        )

    async def broadcast_message_updated(self, room_row: Any, message: dict[str, Any]) -> None:
        await self.send_to_room(
            room_row,
            {
                "type": "message.updated",
                "message": message,
            },
        )

    async def broadcast_message_reactions_updated(
        self,
        room_row: Any,
        message_id: str,
        reactions: list[dict[str, Any]],
    ) -> None:
        await self.send_to_room(
            room_row,
            {
                "type": "message.reactions.updated",
                "room_id": str(room_row["id"]),
                "message_id": message_id,
                "reactions": reactions,
            },
        )

    async def broadcast_read_updated(self, room_row: Any, principal_id: str, last_read_seq: int) -> None:
        await self.send_to_room(
            room_row,
            {
                "type": "read.updated",
                "room_id": str(room_row["id"]),
                "principal_id": principal_id,
                "last_read_seq": last_read_seq,
            },
        )

    async def disconnect_device(self, device_id: str, *, message: str = "device_revoked") -> None:
        to_close: list[WsClient] = []
        for conns in self._connections.values():
            for client in conns:
                if client.device_id == device_id:
                    to_close.append(client)
        for client in to_close:
            if not client.ws.closed:
                await client.ws.close(code=WS_CLOSE_UNAUTHORIZED, message=message.encode("utf-8"))

    async def disconnect_principal(self, principal_id: str, *, message: str = "token_revoked") -> None:
        to_close = list(self._connections.get(principal_id, ()))
        for client in to_close:
            if not client.ws.closed:
                await client.ws.close(code=WS_CLOSE_UNAUTHORIZED, message=message.encode("utf-8"))

    async def broadcast_principal_updated(self, principal_row: Any) -> None:
        """Broadcast updated principal profile/avatar/status to all connected clients."""
        serialized = self._serialize_principal(principal_row)
        event = {
            "type": "principal.updated",
            "principal_id": str(serialized["id"]),
            "principal": serialized,
        }
        for target_id in list(self._connections.keys()):
            for client in list(self._connections.get(target_id, ())):
                await self._send_json(client, event)

    async def broadcast_moment_event(self, event_type: str, payload: dict[str, Any]) -> None:
        """Broadcast lightweight moment feed changes to all connected clients (silent, no agent wake)."""
        event = {"type": event_type, **payload}
        for target_id in list(self._connections.keys()):
            for client in list(self._connections.get(target_id, ())):
                await self._send_json(client, event)

    async def broadcast_action_clicked(self, target_principal_id: str, payload: dict[str, Any]) -> None:
        """Send an interactive message button click strictly to the message author bot/agent."""
        event = {"type": "action.clicked", **payload}
        await self.send_to_principal(target_principal_id, event)

    def schedule_status_expiry(self, principal_id: str, expires_at_ms: int | None) -> None:
        """Schedule automatic status clearing & broadcast when TTL expires."""
        existing = self._status_expiry_tasks.pop(principal_id, None)
        if existing is not None and not existing.done():
            existing.cancel()
        if expires_at_ms is None:
            return
        delay_sec = max(0.05, (int(expires_at_ms) - now_ms()) / 1000.0)
        target_exp = int(expires_at_ms)

        async def _expire_status() -> None:
            try:
                await asyncio.sleep(delay_sec)
            except asyncio.CancelledError:
                return
            if self._status_expiry_tasks.get(principal_id) is asyncio.current_task():
                self._status_expiry_tasks.pop(principal_id, None)
            cleared = self.db.clear_principal_status(principal_id, only_if_expired_at=target_exp)
            if cleared is not None:
                await self.broadcast_principal_updated(cleared)

        self._status_expiry_tasks[principal_id] = asyncio.create_task(_expire_status())

    async def shutdown(self) -> None:
        for task in list(self._typing_tasks.values()):
            task.cancel()
        self._typing_tasks.clear()
        for task in list(self._status_expiry_tasks.values()):
            task.cancel()
        self._status_expiry_tasks.clear()
        for conns in list(self._connections.values()):
            for client in list(conns):
                if not client.ws.closed:
                    await client.ws.close(code=1001, message=b"server_shutdown")
        self._connections.clear()

    async def _register_client(self, client: WsClient) -> bool:
        bucket = self._connections.setdefault(client.principal_id, set())
        became_online = len(bucket) == 0
        bucket.add(client)
        return became_online

    async def _unregister_client(self, client: WsClient) -> bool:
        bucket = self._connections.get(client.principal_id)
        if not bucket:
            return False
        bucket.discard(client)
        if not bucket:
            self._connections.pop(client.principal_id, None)
            return True
        return False

    async def _await_first_frame_auth(self, ws: web.WebSocketResponse) -> AuthContext | None:
        try:
            msg = await asyncio.wait_for(ws.receive(), timeout=self.auth_timeout_seconds)
        except asyncio.TimeoutError:
            return None
        if msg.type != WSMsgType.TEXT:
            return None
        try:
            data = json.loads(msg.data)
        except ValueError:
            return None
        if not isinstance(data, dict) or data.get("type") != "auth":
            return None
        raw_token = data.get("token")
        if not isinstance(raw_token, str) or not raw_token.strip():
            return None
        return authenticate_token(self.db, raw_token.strip(), via_cookie=False)

    async def _handle_client_frame(self, client: WsClient, data: dict[str, Any]) -> None:
        msg_type = data.get("type")
        if msg_type == "ping":
            await self._send_json(client, {"type": "pong", "ts": data.get("ts", int(time.time() * 1000))})
            return

        if msg_type == "typing":
            room_id = data.get("room_id")
            if not isinstance(room_id, str) or not room_id:
                await self._send_json(client, {"type": "error", "code": "invalid_room", "message": "room_id is required"})
                return
            room_row = self.db.get_room(room_id)
            if room_row is None or not self.db.is_principal_in_room(room_id, client.principal_id):
                await self._send_json(client, {"type": "error", "code": "forbidden", "message": "not a member of room"})
                return
            active = bool(data.get("active", False))
            await self._set_typing(room_row, client.principal_id, active)
            return

        if msg_type == "sync":
            room_id = data.get("room_id")
            after_seq = data.get("after_seq", 0)
            if not isinstance(room_id, str) or not room_id:
                await self._send_json(client, {"type": "error", "code": "invalid_room", "message": "room_id is required"})
                return
            if isinstance(after_seq, bool) or not isinstance(after_seq, int) or after_seq < 0:
                await self._send_json(client, {"type": "error", "code": "invalid_seq", "message": "after_seq must be >= 0"})
                return
            room_row = self.db.get_room(room_id)
            if room_row is None or not self.db.is_principal_in_room(room_id, client.principal_id):
                await self._send_json(client, {"type": "error", "code": "forbidden", "message": "not a member of room"})
                return
            rows = self.db.list_messages(room_id, after_seq=after_seq, limit=200)
            await self._send_json(
                client,
                {
                    "type": "sync.response",
                    "room_id": room_id,
                    "messages": [self._serialize_message(r) for r in rows],
                },
            )
            return

        await self._send_json(client, {"type": "error", "code": "unknown_type", "message": f"Unsupported type: {msg_type}"})

    async def handle_ws(self, request: web.Request) -> web.StreamResponse:
        # Resolve header/cookie auth before upgrade (URL query tokens are never accepted).
        auth_ctx, explicit_bearer_failed = resolve_request_auth(request, self.db)
        if explicit_bearer_failed:
            return web.json_response({"error": "unauthorized"}, status=401)

        origin_error = validate_origin(request, self.config, auth_ctx=auth_ctx, is_ws=True)
        if origin_error is not None:
            return origin_error

        ws = web.WebSocketResponse(heartbeat=30.0)
        await ws.prepare(request)

        if auth_ctx is None:
            auth_ctx = await self._await_first_frame_auth(ws)
            if auth_ctx is None:
                await ws.send_json({"type": "error", "code": "unauthorized", "message": "Authentication required"})
                await ws.close(code=WS_CLOSE_UNAUTHORIZED, message=b"unauthorized")
                return ws

        client = WsClient(ws=ws, auth=auth_ctx)
        became_online = await self._register_client(client)
        try:
            principal_row = self.db.get_principal(auth_ctx.principal_id)
            ready_payload = {
                "type": "ready",
                "principal": self._serialize_principal(principal_row) if principal_row is not None else {
                    "id": auth_ctx.principal_id,
                    "kind": auth_ctx.principal_kind,
                    "display_name": auth_ctx.display_name,
                    "online": True,
                },
                "rooms": self.build_rooms_payload(auth_ctx.principal_id),
            }
            await self._send_json(client, ready_payload)

            if became_online:
                await self._broadcast_presence(auth_ctx.principal_id, True, exclude_client=client)

            try:
                async for msg in ws:
                    if msg.type == WSMsgType.TEXT:
                        try:
                            data = json.loads(msg.data)
                        except ValueError:
                            await self._send_json(client, {"type": "error", "code": "invalid_json", "message": "Invalid JSON"})
                            continue
                        if not isinstance(data, dict):
                            await self._send_json(client, {"type": "error", "code": "invalid_payload", "message": "Expected JSON object"})
                            continue
                        await self._handle_client_frame(client, data)
                    elif msg.type == WSMsgType.ERROR:
                        break
            except (ConnectionResetError, ClientConnectionResetError) as exc:
                logger.debug("WS connection reset for principal=%s: %s", auth_ctx.principal_id, exc)
        finally:
            went_offline = await self._unregister_client(client)
            if went_offline:
                await self._clear_all_typing_for_principal(auth_ctx.principal_id)
                await self._broadcast_presence(auth_ctx.principal_id, False)

        return ws
