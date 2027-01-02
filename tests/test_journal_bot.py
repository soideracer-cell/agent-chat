"""Unit tests for the generic `adapters/journal_bot.py` notebook bot (pure storage/parse/window + handlers)."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

from adapters.bot_sdk import ActionContext, CommandContext
from adapters.journal_bot import (
    DEFAULT_REMIND_TIME,
    HELP_TEXT,
    REMIND_CARD_TEXT,
    REST_ENTRY_TEXT,
    REST_REPLY_TEXT,
    JournalStore,
    build_journal_bot,
    date_window,
    due_stamp,
    format_due,
    format_grouped,
    format_todos,
    parse_note_input,
    parse_remind_time,
    parse_todo_id,
    parse_todo_input,
    truncate_text,
)


class JournalParseTests(unittest.TestCase):
    def test_parse_note_input(self) -> None:
        today = date(2026, 12, 31)
        self.assertIsNone(parse_note_input("", today=today))
        self.assertIsNone(parse_note_input("   ", today=today))
        self.assertEqual(parse_note_input("练了坡起", today=today), ("2026-12-31", "练了坡起"))
        self.assertEqual(parse_note_input("yesterday 倒车入库", today=today), ("2026-12-30", "倒车入库"))
        self.assertEqual(parse_note_input("昨天 侧方停车", today=today), ("2026-12-30", "侧方停车"))
        self.assertEqual(parse_note_input("2026-12-28 体检", today=today), ("2026-12-28", "体检"))
        self.assertEqual(parse_note_input("  2026-12-28   教练吐槽  ", today=today), ("2026-12-28", "教练吐槽"))
        # date token without body -> usage hint marker
        self.assertIsNone(parse_note_input("yesterday", today=today))
        self.assertIsNone(parse_note_input("2026-12-30", today=today))
        # multiline body preserved
        self.assertEqual(
            parse_note_input("yesterday 第一行\n第二行", today=today),
            ("2026-12-30", "第一行\n第二行"),
        )
        with self.assertRaises(ValueError):
            parse_note_input("2026-13-40 不存在的日期", today=today)

    def test_parse_remind_time(self) -> None:
        self.assertEqual(parse_remind_time("21:30"), "21:30")
        self.assertEqual(parse_remind_time("9:05"), "09:05")
        self.assertEqual(parse_remind_time("21：30"), "21:30")
        self.assertIsNone(parse_remind_time("off"))
        self.assertIsNone(parse_remind_time("关闭"))
        self.assertIsNone(parse_remind_time("off "))
        for bad in ("25:00", "abc", "21:5", "21", ""):
            with self.assertRaises(ValueError):
                parse_remind_time(bad)

    def test_date_window(self) -> None:
        today = date(2026, 12, 31)
        self.assertEqual(date_window(today, 7), ("2026-12-25", "2026-12-31"))
        self.assertEqual(date_window(today, 30), ("2026-12-02", "2026-12-31"))
        self.assertEqual(date_window(today, 1), ("2026-12-31", "2026-12-31"))
        # out-of-range days clamp to 1
        self.assertEqual(date_window(today, 0), ("2026-12-31", "2026-12-31"))

    def test_parse_todo_input(self) -> None:
        now = datetime(2026, 12, 31, 16, 30, 0)
        self.assertIsNone(parse_todo_input("", now=now))
        self.assertIsNone(parse_todo_input("   ", now=now))
        # plain todo (no time)
        self.assertEqual(parse_todo_input("买酱油", now=now), ("买酱油", None))
        self.assertEqual(parse_todo_input("明天开会", now=now), ("明天开会", None))
        # relative day + HH:MM
        self.assertEqual(parse_todo_input("明天 9:00 交东西", now=now), ("交东西", "2027-01-01T09:00"))
        self.assertEqual(parse_todo_input("今天21：30 吃药", now=now), ("今天21：30 吃药", None))
        self.assertEqual(parse_todo_input("今天 21：30 吃药", now=now), ("吃药", "2026-12-31T21:30"))
        self.assertEqual(parse_todo_input("后天 8:05 体检 带上单子", now=now), ("体检 带上单子", "2027-01-02T08:05"))
        # absolute dates
        self.assertEqual(parse_todo_input("2027-02-01 10:00 报名", now=now), ("报名", "2027-02-01T10:00"))
        self.assertEqual(parse_todo_input("12-31 20:00 看片", now=now), ("看片", "2026-12-31T20:00"))
        # bare HH:MM -> today when still ahead, otherwise tomorrow
        self.assertEqual(parse_todo_input("20:15 倒垃圾", now=now), ("倒垃圾", "2026-12-31T20:15"))
        self.assertEqual(parse_todo_input("9:00 起床", now=now), ("起床", "2027-01-01T09:00"))
        # malformed / empty-after-time
        for bad in ("明天 9:00", "2027-01-01 9:00", "20:30", "13-40 9:00 不存在"):
            with self.assertRaises(ValueError):
                parse_todo_input(bad, now=now)
        with self.assertRaises(ValueError):
            parse_todo_input("明天 25:99 交东西", now=now)
        with self.assertRaises(ValueError):
            parse_todo_input("2026-13-40 9:00 不存在", now=now)

    def test_todo_helpers(self) -> None:
        self.assertEqual(parse_todo_id("12"), 12)
        self.assertEqual(parse_todo_id("#7 "), 7)
        for bad in ("", "abc", "0", "-2", "1.5"):
            self.assertIsNone(parse_todo_id(bad))

        now = datetime(2026, 12, 31, 16, 30, 0)
        self.assertEqual(due_stamp(now), "2026-12-31T16:30")
        self.assertEqual(format_due("2026-12-31T20:30", now), "今天 20:30")
        self.assertEqual(format_due("2027-01-01T09:00", now), "明天 09:00")
        self.assertEqual(format_due("2027-01-02T09:00", now), "后天 09:00")
        self.assertEqual(format_due("2027-02-01T09:00", now), "2027-02-01 09:00")
        self.assertEqual(format_due("garbage", now), "garbage")

        self.assertEqual(format_todos([], now), "没有待办，清清爽爽。")
        todos = [
            {"id": 3, "text": "吃药", "due_at": "2026-12-31T16:00"},
            {"id": 4, "text": "交东西", "due_at": "2027-01-01T09:00"},
            {"id": 5, "text": "买酱油", "due_at": None},
        ]
        out = format_todos(todos, now)
        self.assertIn("#3 吃药 · 今天 16:00（已到点）", out)
        self.assertIn("#4 交东西 · 明天 09:00", out)
        self.assertIn("#5 买酱油", out)
        self.assertNotIn("（已到点）", out.splitlines()[1])

    def test_format_grouped_and_truncate(self) -> None:
        self.assertEqual(format_grouped([]), "")
        entries = [
            {"entry_date": "2026-12-30", "created_at": "2026-12-30T09:12:03", "text": "倒车入库", "kind": "note"},
            {"entry_date": "2026-12-30", "created_at": "2026-12-30T21:40:00", "text": "", "kind": "rest"},
            {"entry_date": "2026-12-31", "created_at": "2026-12-31T08:00:00", "text": "坡起老熄火", "kind": "note"},
        ]
        out = format_grouped(entries)
        self.assertIn("【2026-12-30】", out)
        self.assertIn("- 09:12 倒车入库", out)
        self.assertIn(f"- 21:40 {REST_ENTRY_TEXT}", out)
        self.assertIn("【2026-12-31】", out)
        self.assertIn("- 08:00 坡起老熄火", out)

        long_text = "字" * 50
        clipped = truncate_text(long_text, limit=20)
        self.assertTrue(clipped.startswith("字" * 20))
        self.assertIn("后面还有", clipped)
        self.assertEqual(truncate_text("短句", limit=20), "短句")


class JournalStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "journal_bot"
        self.store = JournalStore(self.data_dir)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_schema_lives_in_isolated_data_dir(self) -> None:
        self.assertTrue((self.data_dir / "journal.db").is_file())
        mode = self.store._conn.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(str(mode).lower(), "wal")
        tables = {
            r[0]
            for r in self.store._conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        self.assertTrue({"entries", "settings"}.issubset(tables))

    def test_add_list_and_dedupe(self) -> None:
        first = self.store.add_entry(
            text="倒车入库", entry_date="2026-12-30", msg_id="msg_1", created_at="2026-12-30T09:12:00"
        )
        self.assertIsNotNone(first)
        # same msg_id -> ignored (replay-safe)
        dup = self.store.add_entry(
            text="倒车入库", entry_date="2026-12-30", msg_id="msg_1", created_at="2026-12-30T09:12:00"
        )
        self.assertIsNone(dup)
        # empty text ignored
        self.assertIsNone(self.store.add_entry(text="   "))
        # same text from a *different* message is a legitimate second entry
        second = self.store.add_entry(
            text="又练倒车入库", entry_date="2026-12-30", msg_id="msg_2", created_at="2026-12-30T10:00:00"
        )
        self.assertIsNotNone(second)
        rest = self.store.add_entry(
            text=REST_ENTRY_TEXT, entry_date="2026-12-31", kind="rest", msg_id="msg_9#rest"
        )
        self.assertIsNotNone(rest)
        self.assertIsNone(
            self.store.add_entry(text=REST_ENTRY_TEXT, entry_date="2026-12-31", kind="rest", msg_id="msg_9#rest")
        )

        day = self.store.entries_on("2026-12-30")
        self.assertEqual([e["text"] for e in day], ["倒车入库", "又练倒车入库"])
        self.assertEqual(len(self.store.entries_between("2026-12-30", "2026-12-31")), 3)
        self.assertEqual(len(self.store.entries_between("2026-12-01", "2026-12-29")), 0)
        rest_row = self.store.entries_on("2026-12-31")[0]
        self.assertEqual(rest_row["kind"], "rest")

    def test_settings_and_remind_time(self) -> None:
        self.assertIsNone(self.store.get_setting("target_room_id"))
        self.assertEqual(self.store.get_setting("nope", "fallback"), "fallback")
        self.store.set_setting("target_room_id", "rm_dm1")
        self.store.set_setting("target_room_id", "rm_dm2")
        self.assertEqual(self.store.get_setting("target_room_id"), "rm_dm2")
        # default reminder time when unset
        self.assertEqual(self.store.get_remind_time(), DEFAULT_REMIND_TIME)
        self.store.set_setting("remind_time", "22:15")
        self.assertEqual(self.store.get_remind_time(), "22:15")
        self.store.set_setting("remind_time", "off")
        self.assertIsNone(self.store.get_remind_time())

    def test_entries_persist_across_reopen(self) -> None:
        self.store.add_entry(text="体检", entry_date="2026-12-31", msg_id="msg_p1")
        self.store.set_setting("remind_time", "20:00")
        self.store.close()
        reopened = JournalStore(self.data_dir)
        try:
            self.assertEqual([e["text"] for e in reopened.entries_on("2026-12-31")], ["体检"])
            self.assertEqual(reopened.get_remind_time(), "20:00")
        finally:
            reopened.close()

    def test_todo_store_flow(self) -> None:
        plain = self.store.add_todo(text="买酱油", owner_id="owner")
        self.assertIsNotNone(plain)
        self.assertIsNone(self.store.add_todo(text="   ", owner_id="owner"))
        timed = self.store.add_todo(text="交报告", due_at="2026-12-31T20:30", owner_id="owner")
        self.assertIsNotNone(timed)

        # due ones come first (soonest due first), then undated by id
        self.assertEqual([t["text"] for t in self.store.open_todos()], ["交报告", "买酱油"])

        # due scan: only when due_at <= now, then dedupe until snoozed or reset
        self.assertEqual(self.store.due_todos("2026-12-31T20:29"), [])
        self.assertEqual([t["id"] for t in self.store.due_todos("2026-12-31T20:30")], [timed])
        self.store.mark_todo_notified(timed, notified_at="2026-12-31T20:30:05", owner_id="owner")
        self.assertEqual(self.store.due_todos("2026-12-31T21:00"), [])

        self.assertTrue(self.store.snooze_todo(timed, due_at="2026-12-31T21:30", owner_id="owner"))
        self.assertEqual([t["id"] for t in self.store.due_todos("2026-12-31T21:30")], [timed])

        # complete hides it from open list and from due scan; second click is a no-op
        self.assertTrue(
            self.store.complete_todo(timed, done_at="2026-12-31T21:31:00", owner_id="owner")
        )
        self.assertFalse(self.store.complete_todo(timed, owner_id="owner"))
        self.assertEqual([t["text"] for t in self.store.open_todos()], ["买酱油"])
        self.assertEqual(self.store.due_todos("2026-12-31T23:59"), [])

        # delete
        self.assertTrue(self.store.delete_todo(plain, owner_id="owner"))
        self.assertFalse(self.store.delete_todo(plain, owner_id="owner"))
        self.assertEqual(self.store.open_todos(), [])

        # owner isolation
        other = self.store.add_todo(text="别人的待办", owner_id="someone")
        self.assertEqual(self.store.open_todos(owner_id="owner"), [])
        self.assertIsNotNone(self.store.get_todo(timed, owner_id="owner"))
        self.assertIsNone(self.store.get_todo(other, owner_id="owner"))
        self.assertFalse(self.store.complete_todo(other, owner_id="owner"))
        self.assertFalse(self.store.snooze_todo(other, due_at="2027-01-01T09:00", owner_id="owner"))
        self.assertFalse(self.store.delete_todo(other, owner_id="owner"))
        self.assertEqual(self.store.due_todos("2027-01-01T10:00", owner_id="owner"), [])

    def test_todos_persist_across_reopen(self) -> None:
        added = self.store.add_todo(text="交报告", due_at="2027-01-01T09:00", owner_id="owner")
        self.store.close()
        reopened = JournalStore(self.data_dir)
        try:
            rows = reopened.open_todos(owner_id="owner")
            self.assertEqual([(r["id"], r["text"], r["due_at"]) for r in rows], [(added, "交报告", "2027-01-01T09:00")])
        finally:
            reopened.close()


class _FakeResp:
    def __init__(self, data: dict) -> None:
        self.status = 200
        self._data = data

    async def json(self) -> dict:
        return self._data

    async def __aenter__(self) -> "_FakeResp":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeHttp:
    def __init__(self, data: dict) -> None:
        self._data = data

    def get(self, _url: str) -> _FakeResp:
        return _FakeResp(self._data)


class JournalBotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "journal_bot"
        self.store = JournalStore(self.data_dir)
        self.clock = datetime(2026, 12, 31, 21, 0, 0)
        self.bot = build_journal_bot(
            server_url="http://127.0.0.1:1",
            token="aca_unit",
            store=self.store,
            note_helpers=("helper_a", "helper_b"),
            tick_seconds=30.0,
            now_fn=lambda: self.clock,
        )
        self.bot.self_id = "journal_bot"
        self.sent: list[dict] = []
        self.edits: list[dict] = []

        async def fake_send(room_id: str, parts: list[dict], *, reply_to_id: str | None = None) -> dict:
            record = {"room_id": room_id, "parts": parts, "reply_to_id": reply_to_id}
            self.sent.append(record)
            return {"message": {"id": f"msg_sent_{len(self.sent)}"}}

        async def fake_edit(room_id: str, message_id: str, parts: list[dict]) -> dict:
            record = {"room_id": room_id, "message_id": message_id, "parts": parts}
            self.edits.append(record)
            return {"message": {"id": message_id}}

        self.bot.send_parts = fake_send  # type: ignore[method-assign]
        self.bot.edit_parts = fake_edit  # type: ignore[method-assign]

    async def asyncTearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    # helpers ----------------------------------------------------------

    def _cmd_ctx(
        self,
        command: str,
        args: str = "",
        *,
        room_kind: str = "dm",
        msg_id: str = "msg_in",
        reply_mentions: list[dict] | None = None,
        sender_id: str = "owner",
    ) -> CommandContext:
        return CommandContext(
            bot=self.bot,
            room_id="rm_dm1",
            message_id=msg_id,
            command=command,
            args=args,
            sender_id=sender_id,
            sender_name="Owner",
            reply_mentions=reply_mentions or [],
            event={"room_kind": room_kind},
        )

    def _action_ctx(self, action_id: str, *, message_id: str = "msg_card1") -> ActionContext:
        return ActionContext(
            bot=self.bot,
            room_id="rm_dm1",
            message_id=message_id,
            action_id=action_id,
            action_label="",
            actor_id="owner",
            actor_name="Owner",
        )

    def _handler(self, name: str):
        return self.bot._commands[name][1]

    def _sent_text(self, idx: int = -1) -> str:
        parts = self.sent[idx]["parts"]
        return "\n".join(str(p.get("text") or "") for p in parts if p.get("type") == "text")

    # nightly reminder -------------------------------------------------

    async def test_reminder_card_once_per_day_and_skips_when_logged(self) -> None:
        self.store.set_setting("target_room_id", "rm_dm1")

        # before remind time -> nothing
        self.assertFalse(await self.bot.tick_reminder())
        self.assertEqual(self.sent, [])

        # hits 21:30 with no entries -> one card with two inline buttons
        self.clock = datetime(2026, 12, 31, 21, 30, 0)
        self.assertTrue(await self.bot.tick_reminder())
        self.assertEqual(len(self.sent), 1)
        first = self.sent[0]
        self.assertEqual(first["room_id"], "rm_dm1")
        self.assertEqual(first["parts"][0], {"type": "text", "text": REMIND_CARD_TEXT})
        self.assertEqual(first["parts"][1]["type"], "actions")
        self.assertEqual([b["id"] for b in first["parts"][1]["items"]], ["journal_rest", "journal_week"])
        self.assertEqual(self.store.get_setting("last_reminded_date"), "2026-12-31")

        # repeated tick same day -> deduped
        self.clock = datetime(2026, 12, 31, 21, 31, 0)
        self.assertFalse(await self.bot.tick_reminder())
        self.assertEqual(len(self.sent), 1)

        # next day, still nothing logged -> reminds once more
        self.clock = datetime(2027, 1, 1, 21, 30, 0)
        self.assertTrue(await self.bot.tick_reminder())
        self.assertEqual(len(self.sent), 2)

        # next day, already logged something -> no reminder
        self.store.add_entry(text="练车", entry_date="2027-01-02", msg_id="msg_x")
        self.clock = datetime(2027, 1, 2, 21, 30, 0)
        self.assertFalse(await self.bot.tick_reminder())
        self.assertEqual(len(self.sent), 2)

        # reminders turned off -> silent even on a blank day
        self.store.set_setting("remind_time", "off")
        self.clock = datetime(2027, 1, 3, 21, 30, 0)
        self.assertFalse(await self.bot.tick_reminder())
        self.assertEqual(len(self.sent), 2)

    async def test_reminder_waits_for_connection_and_discovers_dm_room(self) -> None:
        self.clock = datetime(2026, 12, 31, 21, 30, 0)
        self.bot.self_id = ""
        self.assertFalse(await self.bot.tick_reminder())
        self.bot.self_id = "journal_bot"

        fake_http = _FakeHttp(
            {
                "rooms": [
                    {"id": "rm_group", "kind": "group"},
                    {"id": "rm_dm_owner", "kind": "dm", "peer_id": "owner", "peer": {"id": "owner"}},
                ]
            }
        )

        async def fake_ensure_http() -> _FakeHttp:
            return fake_http

        self.bot._ensure_http = fake_ensure_http  # type: ignore[method-assign]
        self.assertTrue(await self.bot.tick_reminder())
        self.assertEqual(self.sent[-1]["room_id"], "rm_dm_owner")
        self.assertEqual(self.store.get_setting("target_room_id"), "rm_dm_owner")

    # commands ---------------------------------------------------------

    async def test_plain_dm_text_saves_today_and_group_does_not(self) -> None:
        handler = self.bot._mention_handler
        assert handler is not None

        # DM plain text -> noted for today, light reply
        await handler(self._cmd_ctx("", "今天科二练了坡起", msg_id="msg_dm_1"))
        self.assertEqual(self._sent_text(), "记下了。")
        entries = self.store.entries_on("2026-12-31")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["text"], "今天科二练了坡起")
        self.assertEqual(entries[0]["msg_id"], "msg_dm_1")
        self.assertEqual(entries[0]["room_id"], "rm_dm1")

        # duplicated event (same msg_id) -> no duplicate row, no extra bubble
        await handler(self._cmd_ctx("", "今天科二练了坡起", msg_id="msg_dm_1"))
        self.assertEqual(len(self.store.entries_on("2026-12-31")), 1)
        self.assertEqual(len(self.sent), 1)

        # unknown slash command in DM -> gentle hint, nothing stored
        await handler(self._cmd_ctx("", "/whatever", msg_id="msg_dm_2"))
        self.assertIn("没这命令", self._sent_text())
        self.assertEqual(len(self.store.entries_on("2026-12-31")), 1)

        # group plain message -> not swallowed
        await handler(self._cmd_ctx("", "群里瞎聊一句", room_kind="group", msg_id="msg_grp_1"))
        self.assertIn("群里的我不抄", self._sent_text())
        self.assertEqual(len(self.store.entries_on("2026-12-31")), 1)

    async def test_note_command_today_and_backfill(self) -> None:
        note = self._handler("note")
        await note(self._cmd_ctx("note", "教练说我坡起还得练", msg_id="msg_n1"))
        self.assertEqual(self._sent_text(), "记下了。")
        self.assertEqual(
            [e["text"] for e in self.store.entries_on("2026-12-31")], ["教练说我坡起还得练"]
        )

        # yesterday backfill
        await note(self._cmd_ctx("note", "yesterday 第一次摸到真车", msg_id="msg_n2"))
        self.assertEqual(self._sent_text(), "补记到 2026-12-30 了。")
        self.assertEqual([e["text"] for e in self.store.entries_on("2026-12-30")], ["第一次摸到真车"])

        # explicit date backfill
        await note(self._cmd_ctx("note", "2026-12-28 报名体检", msg_id="msg_n3"))
        self.assertEqual([e["text"] for e in self.store.entries_on("2026-12-28")], ["报名体检"])

        # empty args -> usage hint, nothing stored
        before = len(self.store.entries_between("2026-12-01", "2026-12-31"))
        await note(self._cmd_ctx("note", "", msg_id="msg_n4"))
        self.assertIn("用法", self._sent_text())
        # invalid date -> clear error, nothing stored
        await note(self._cmd_ctx("note", "2026-13-40 昨夜梦游", msg_id="msg_n5"))
        self.assertIn("日期没看懂", self._sent_text())
        self.assertEqual(len(self.store.entries_between("2026-12-01", "2026-12-31")), before)

    async def test_today_recent_week_month_views(self) -> None:
        self.store.add_entry(
            text="倒车入库一把过", entry_date="2026-12-26", msg_id="m_old", created_at="2026-12-26T09:00:00"
        )
        self.store.add_entry(
            text="坡起又熄火", entry_date="2026-12-31", msg_id="m_today", created_at="2026-12-31T10:15:00"
        )

        # /today
        await self._handler("today")(self._cmd_ctx("today"))
        out = self._sent_text()
        self.assertIn("坡起又熄火", out)
        self.assertNotIn("倒车入库", out)

        # /recent default 7 days (2026-12-25 .. 2026-12-31) includes both
        await self._handler("recent")(self._cmd_ctx("recent", ""))
        out7 = self._sent_text()
        self.assertIn("倒车入库一把过", out7)
        self.assertIn("坡起又熄火", out7)

        # /recent 2 -> only 12-30/12-31
        await self._handler("recent")(self._cmd_ctx("recent", "2"))
        out2 = self._sent_text()
        self.assertNotIn("倒车入库一把过", out2)
        self.assertIn("坡起又熄火", out2)

        # /recent bogus -> hint, no crash
        await self._handler("recent")(self._cmd_ctx("recent", "abc"))
        self.assertIn("用法", self._sent_text())

        # /week and /month share the same window formatter
        await self._handler("week")(self._cmd_ctx("week"))
        self.assertIn("【2026-12-26】", self._sent_text())
        await self._handler("month")(self._cmd_ctx("month"))
        self.assertIn("坡起又熄火", self._sent_text())

    async def test_week_at_flag_prepends_mention_to_wake_ai(self) -> None:
        self.store.add_entry(text="练了侧方", entry_date="2026-12-31", msg_id="m_w1")
        mention = {"type": "mention", "target_id": "cat_b", "label": "大肥鱼"}
        await self._handler("week")(self._cmd_ctx("week", "fmt-free", reply_mentions=[mention]))
        parts = self.sent[-1]["parts"]
        self.assertEqual(parts[0], mention)
        self.assertEqual(parts[1]["type"], "text")
        self.assertIn("练了侧方", parts[1]["text"])

        # /today without --at must not mention anyone
        await self._handler("today")(self._cmd_ctx("today"))
        self.assertFalse(any(p.get("type") == "mention" for p in self.sent[-1]["parts"]))

    async def test_remind_and_help_commands(self) -> None:
        remind = self._handler("remind")
        await remind(self._cmd_ctx("remind", "22:05"))
        self.assertEqual(self.store.get_remind_time(), "22:05")
        self.assertIn("22:05", self._sent_text())

        await remind(self._cmd_ctx("remind", "off"))
        self.assertIsNone(self.store.get_remind_time())
        self.assertIn("关掉了", self._sent_text())

        await remind(self._cmd_ctx("remind", "25:99"))
        self.assertIn("超出范围", self._sent_text())

        # empty args shows current state
        self.store.set_setting("remind_time", "21:30")
        await remind(self._cmd_ctx("remind", ""))
        self.assertIn("21:30", self._sent_text())

        await self._handler("help")(self._cmd_ctx("help"))
        self.assertEqual(self._sent_text(), HELP_TEXT)
        # help mentions isolation promise for AI follow-up
        self.assertIn("不写长期记忆", HELP_TEXT)
        self.assertIn("/todo", HELP_TEXT)

    # inline buttons ---------------------------------------------------

    async def test_inline_buttons_rest_and_week(self) -> None:
        rest = self.bot._actions["journal_rest"]
        await rest(self._action_ctx("journal_rest", message_id="msg_cardX"))
        self.assertEqual(len(self.edits), 1)
        edit = self.edits[-1]
        self.assertEqual(edit["message_id"], "msg_cardX")
        self.assertEqual(edit["parts"], [{"type": "text", "text": REST_REPLY_TEXT}])
        rest_entries = self.store.entries_on("2026-12-31")
        self.assertEqual(len(rest_entries), 1)
        self.assertEqual(rest_entries[0]["kind"], "rest")
        self.assertEqual(rest_entries[0]["text"], REST_ENTRY_TEXT)

        # clicking the same card again is idempotent
        await rest(self._action_ctx("journal_rest", message_id="msg_cardX"))
        self.assertEqual(len(self.store.entries_on("2026-12-31")), 1)
        self.assertEqual(len(self.edits), 2)

        # week button replies with recent 7 days
        self.store.add_entry(text="今天太阳好晒", entry_date="2026-12-30", msg_id="m_rest_w")
        await self.bot._actions["journal_week"](self._action_ctx("journal_week"))
        out = self._sent_text()
        self.assertIn("今天太阳好晒", out)
        self.assertIn(REST_ENTRY_TEXT, out)

    async def test_write_commands_and_rest_button_are_owner_only(self) -> None:
        # non-owner /note in a group room is rejected, nothing stored
        await self._handler("note")(self._cmd_ctx("note", "乱写一条", room_kind="group", sender_id="stranger"))
        self.assertIn("只认主人", self._sent_text())
        self.assertEqual(self.store.entries_between("2026-01-01", "2027-12-31"), [])

        # non-owner /remind cannot change the schedule
        await self._handler("remind")(self._cmd_ctx("remind", "23:59", room_kind="group", sender_id="stranger"))
        self.assertIn("只认主人", self._sent_text())
        self.assertEqual(self.store.get_remind_time(), DEFAULT_REMIND_TIME)

        # non-owner clicking the rest button does not write nor edit the card
        rest = self.bot._actions["journal_rest"]
        bad_ctx = ActionContext(
            bot=self.bot,
            room_id="rm_group",
            message_id="msg_cardZ",
            action_id="journal_rest",
            action_label="",
            actor_id="stranger",
            actor_name="路人",
        )
        await rest(bad_ctx)
        self.assertIn("只认主人", self._sent_text())
        self.assertEqual(self.edits, [])
        self.assertEqual(self.store.entries_on("2026-12-31"), [])

        # read-only commands stay open to everyone
        await self._handler("today")(self._cmd_ctx("today", room_kind="group", sender_id="stranger"))
        self.assertIn("今天还没记东西", self._sent_text())

    async def test_trusted_agents_can_help_note_but_not_change_schedule(self) -> None:
        # helper_a in group can /note on owner's behalf; reply wakes nobody
        await self._handler("note")(
            self._cmd_ctx("note", "今天练了倒车入库", room_kind="group", sender_id="helper_a")
        )
        self.assertEqual(self._sent_text(), "记下了。")
        self.assertEqual([e["text"] for e in self.store.entries_on("2026-12-31")], ["今天练了倒车入库"])
        self.assertFalse(any(p.get("type") == "mention" for p in self.sent[-1]["parts"]))

        # helper_b can backfill too
        await self._handler("note")(
            self._cmd_ctx(
                "note",
                "yesterday 教练夸了一次",
                room_kind="group",
                msg_id="msg_h2",
                sender_id="helper_b",
            )
        )
        self.assertEqual(self._sent_text(), "补记到 2026-12-30 了。")
        self.assertEqual([e["text"] for e in self.store.entries_on("2026-12-30")], ["教练夸了一次"])

        # /remind stays owner-only even for trusted helpers
        await self._handler("remind")(
            self._cmd_ctx("remind", "23:00", room_kind="group", sender_id="helper_b")
        )
        self.assertIn("只认主人", self._sent_text())
        self.assertEqual(self.store.get_remind_time(), DEFAULT_REMIND_TIME)

        # other AI agents are still rejected
        await self._handler("note")(
            self._cmd_ctx("note", "乱写一条", room_kind="group", msg_id="msg_h3", sender_id="other_agent")
        )
        self.assertIn("只认主人", self._sent_text())
        self.assertEqual(len(self.store.entries_between("2026-12-01", "2026-12-31")), 2)

    # todos ------------------------------------------------------------

    async def test_todo_command_add_list_done_del(self) -> None:
        todo = self._handler("todo")

        # plain todo
        await todo(self._cmd_ctx("todo", "买酱油", msg_id="msg_t1"))
        self.assertEqual(self._sent_text(), "记下了（#1）。")
        # timed todo (leading 明天 9:00)
        await todo(self._cmd_ctx("todo", "明天 9:00 交东西 报告", msg_id="msg_t2"))
        self.assertIn("记下了（#2）", self._sent_text())
        self.assertIn("明天 09:00 提醒你：交东西 报告", self._sent_text())

        # listing: due first, then undated
        await todo(self._cmd_ctx("todo", ""))
        out = self._sent_text()
        self.assertIn("#1 买酱油", out)
        self.assertIn("#2 交东西 报告 · 明天 09:00", out)
        self.assertLess(out.index("#2"), out.index("#1"))
        await todo(self._cmd_ctx("todo", "list"))
        self.assertEqual(self._sent_text(), out)

        # done / del by id
        await todo(self._cmd_ctx("todo", "done 1"))
        self.assertEqual(self._sent_text(), "划掉了：#1。")
        await todo(self._cmd_ctx("todo", "del #2"))
        self.assertEqual(self._sent_text(), "删了 #2。")
        await todo(self._cmd_ctx("todo", ""))
        self.assertEqual(self._sent_text(), "没有待办，清清爽爽。")

        # bad inputs never crash nor write
        await todo(self._cmd_ctx("todo", "明天 25:99 交东西"))
        self.assertIn("用法", self._sent_text())
        await todo(self._cmd_ctx("todo", "明天 9:00"))
        self.assertIn("光给了时间", self._sent_text())
        await todo(self._cmd_ctx("todo", "done"))
        self.assertIn("用法", self._sent_text())
        await todo(self._cmd_ctx("todo", "del"))
        self.assertIn("用法", self._sent_text())
        await todo(self._cmd_ctx("todo", "done 99"))
        self.assertIn("没找到", self._sent_text())
        await todo(self._cmd_ctx("todo", "del 99"))
        self.assertIn("没找到", self._sent_text())
        self.assertEqual(self.store.open_todos(), [])

        # trusted helpers may add, strangers may not
        await todo(
            self._cmd_ctx("todo", "队友帮记的", room_kind="group", msg_id="msg_t3", sender_id="helper_b")
        )
        self.assertIn("记下了", self._sent_text())
        await todo(self._cmd_ctx("todo", "路人乱塞", room_kind="group", msg_id="msg_t4", sender_id="stranger"))
        self.assertIn("只认主人", self._sent_text())
        self.assertEqual([t["text"] for t in self.store.open_todos()], ["队友帮记的"])

    async def test_todo_reminder_tick_pushes_once_with_buttons(self) -> None:
        self.store.set_setting("target_room_id", "rm_dm1")
        await self._handler("todo")(self._cmd_ctx("todo", "21:05 吃药", msg_id="msg_td1"))
        self.assertIn("今天 21:05", self._sent_text())

        # before due time -> nothing
        self.assertEqual(await self.bot.tick_todos(), 0)
        self.assertEqual(len(self.sent), 1)

        # due -> one card into the owner's DM with three inline buttons
        self.clock = datetime(2026, 12, 31, 21, 5, 0)
        self.assertEqual(await self.bot.tick_todos(), 1)
        self.assertEqual(len(self.sent), 2)
        card = self.sent[-1]
        self.assertEqual(card["room_id"], "rm_dm1")
        self.assertIn("到点了：吃药", self._sent_text())
        self.assertEqual(card["parts"][1]["type"], "actions")
        self.assertEqual(
            [b["id"] for b in card["parts"][1]["items"]],
            ["todo_done:1", "todo_snooze:1", "todo_tomorrow:1"],
        )

        # same tick again -> no duplicate push
        self.assertEqual(await self.bot.tick_todos(), 0)
        self.assertEqual(len(self.sent), 2)

        # waits for the WS connection like the nightly reminder does
        self.store.add_todo(text="喝水", due_at="2026-12-31T21:06", owner_id="owner")
        self.bot.self_id = ""
        self.clock = datetime(2026, 12, 31, 21, 6, 0)
        self.assertEqual(await self.bot.tick_todos(), 0)
        self.bot.self_id = "journal_bot"

    async def test_todo_buttons_done_snooze_tomorrow(self) -> None:
        self.store.set_setting("target_room_id", "rm_dm1")
        handler = self.bot._default_action_handler
        assert handler is not None
        done_id = self.store.add_todo(text="吃药", due_at="2026-12-31T21:05", owner_id="owner")
        snooze_id = self.store.add_todo(text="交报告", due_at="2026-12-31T21:05", owner_id="owner")
        tomorrow_id = self.store.add_todo(text="倒垃圾", due_at="2026-12-31T21:05", owner_id="owner")

        # non-owner click is rejected and changes nothing
        await handler(
            ActionContext(
                bot=self.bot,
                room_id="rm_group",
                message_id="msg_cardQ",
                action_id=f"todo_done:{done_id}",
                action_label="",
                actor_id="stranger",
                actor_name="路人",
            )
        )
        self.assertIn("只认主人", self._sent_text())
        self.assertEqual(self.edits, [])
        self.assertEqual(len(self.store.open_todos()), 3)

        # done button edits the card and hides the todo
        await handler(self._action_ctx(f"todo_done:{done_id}", message_id="msg_card1"))
        self.assertEqual(self.edits[-1]["parts"], [{"type": "text", "text": "✅ 做完了：吃药"}])
        self.assertEqual(len(self.store.open_todos()), 2)
        await handler(self._action_ctx(f"todo_done:{done_id}", message_id="msg_card1"))
        self.assertEqual(len(self.store.open_todos()), 2)

        # snooze button: +1 hour, notified reset so it fires again later
        self.store.mark_todo_notified(snooze_id, notified_at="2026-12-31T21:05:00", owner_id="owner")
        await handler(self._action_ctx(f"todo_snooze:{snooze_id}", message_id="msg_card2"))
        self.assertIn("推后 1 小时", self.edits[-1]["parts"][0]["text"])
        row = self.store.get_todo(snooze_id, owner_id="owner")
        assert row is not None
        self.assertEqual(row["due_at"], "2026-12-31T22:00")
        self.assertIsNone(row["notified_at"])
        self.assertEqual(await self.bot.tick_todos(), 0)

        # tomorrow button: back to 09:00 tomorrow
        await handler(self._action_ctx(f"todo_tomorrow:{tomorrow_id}", message_id="msg_card3"))
        self.assertIn("改到明天 09:00", self.edits[-1]["parts"][0]["text"])
        row3 = self.store.get_todo(tomorrow_id, owner_id="owner")
        assert row3 is not None
        self.assertEqual(row3["due_at"], "2027-01-01T09:00")
        self.assertIsNone(row3["notified_at"])

        # at 22:00 only the snoozed one fires again
        self.clock = datetime(2026, 12, 31, 22, 0, 0)
        self.assertEqual(await self.bot.tick_todos(), 1)
        self.assertIn("到点了：交报告", self._sent_text())

        # unknown / malformed action ids are ignored quietly
        before = len(self.edits)
        await handler(self._action_ctx("something_else:1"))
        await handler(self._action_ctx("todo_done:"))
        await handler(self._action_ctx(f"todo_done:{done_id}", message_id="msg_card1"))
        self.assertEqual(len(self.edits), before + 1)  # only the known id edits


if __name__ == "__main__":
    unittest.main()
