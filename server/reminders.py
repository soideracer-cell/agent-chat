"""Lightweight persistent async scheduler for external reminders (T6.6)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any

from .db import Database, now_ms
from .ws import WsHub

logger = logging.getLogger("agentchat.reminders")


def _parse_target_agent_ids(row: Any) -> list[str] | None:
    try:
        raw = row["target_agent_ids_json"]
    except (KeyError, IndexError):
        return None
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, list):
        return None
    cleaned = [str(x).strip() for x in parsed if isinstance(x, str) and str(x).strip()]
    return cleaned or None


def serialize_reminder(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "room_id": row["room_id"],
        "creator_id": row["creator_id"],
        "text": row["text"],
        "trigger_at_ms": int(row["trigger_at_ms"]),
        "notify_agent": bool(row["notify_agent"]),
        "target_agent_ids": _parse_target_agent_ids(row),
        "status": row["status"],
        "fired_message_id": row["fired_message_id"],
        "created_at": int(row["created_at"]),
        "fired_at": int(row["fired_at"]) if row["fired_at"] is not None else None,
    }


class ReminderScheduler:
    """Polls SQLite `reminders` table and delivers due reminders via message + WS push."""

    def __init__(
        self,
        db: Database,
        ws_hub: WsHub,
        *,
        tick_seconds: float = 1.0,
    ) -> None:
        self.db = db
        self.ws_hub = ws_hub
        self.tick_seconds = max(0.05, float(tick_seconds))
        self._task: asyncio.Task[None] | None = None
        self._wake_event = asyncio.Event()
        self._stopped = False

    def start(self) -> None:
        self._stopped = False
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run_loop(), name="agentchat-reminder-scheduler")

    async def stop(self) -> None:
        self._stopped = True
        self._wake_event.set()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def wake(self) -> None:
        """Hint the scheduler loop to check for due reminders sooner."""
        self._wake_event.set()

    async def fire_due_once(self, *, at_ms: int | None = None) -> int:
        """Atomically claim and dispatch all reminders due at or before `at_ms`."""
        due_rows = self.db.claim_due_reminders(now_ms() if at_ms is None else int(at_ms))
        if not due_rows:
            return 0

        fired_count = 0
        for row in due_rows:
            reminder_id = str(row["id"])
            room_id = str(row["room_id"])
            text = str(row["text"]).strip()
            notify_agent = bool(row["notify_agent"])

            room_row = self.db.get_room(room_id)
            if room_row is None:
                logger.warning("Skipping reminder %s: room %s no longer exists", reminder_id, room_id)
                continue

            target_agent_ids_for_msg: list[str] = []
            if notify_agent:
                selected_targets = _parse_target_agent_ids(row)
                allowed_set = set(selected_targets) if selected_targets else None
                for mid in self.db.get_room_member_ids(room_id):
                    if allowed_set is not None and mid not in allowed_set:
                        continue
                    prow = self.db.get_principal(mid)
                    if prow is not None and str(prow["kind"]) == "agent" and int(prow["enabled"]) == 1:
                        target_agent_ids_for_msg.append(mid)

            if notify_agent:
                # Emit as owner human text so bridge adapters naturally wake a turn.
                sender_id = "owner"
                sender_kind = "human"
                if str(room_row["kind"]) == "group" and target_agent_ids_for_msg:
                    selected_targets = _parse_target_agent_ids(row)
                    mention_names: list[str] = []
                    for mid in target_agent_ids_for_msg:
                        prow = self.db.get_principal(mid)
                        name = str(prow["display_name"]).strip() if prow is not None and prow["display_name"] else mid
                        mention_names.append(f"@{name}")
                    scope_label = "点名唤醒" if selected_targets else "唤醒全员"
                    msg_text = f"⏰ 定时提醒（{scope_label} {' '.join(mention_names)}）：{text}"
                else:
                    msg_text = f"⏰ 定时提醒：{text}"
                parts: list[dict[str, Any]] = [{"type": "text", "text": msg_text}]
            else:
                # Emit as system notice so bridge adapters stay silent and do not start a turn.
                sender_id = "system"
                sender_kind = "system"
                parts = [{"type": "notice", "level": "info", "text": f"⏰ 提醒：{text}"}]

            try:
                msg_row, created = self.db.insert_message(
                    room_id=room_id,
                    sender_id=sender_id,
                    sender_kind=sender_kind,
                    parts=parts,
                    client_msg_id=f"reminder_{reminder_id}",
                )
            except Exception:
                logger.exception("Failed to insert reminder message for %s", reminder_id)
                continue

            self.db.set_reminder_fired_message(reminder_id, str(msg_row["id"]))
            if created:
                msg_dict = self.ws_hub.serialize_message(msg_row)
                await self.ws_hub.broadcast_message_created(
                    room_row,
                    msg_dict,
                    reply_preview=None,
                    command=None,
                    sender_display_name="定时提醒",
                    force_notify=True,
                    source="reminder",
                    mentions=target_agent_ids_for_msg if notify_agent else None,
                    dispatch_targets=target_agent_ids_for_msg if notify_agent else [],
                )
            fired_count += 1
        return fired_count

    async def _run_loop(self) -> None:
        while not self._stopped:
            try:
                await self.fire_due_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unhandled error in reminder scheduler tick")

            self._wake_event.clear()
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=self.tick_seconds)
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                raise
