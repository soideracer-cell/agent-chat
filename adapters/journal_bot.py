"""通用「随手记」小记事本 Bot（热插拔脚本 Bot，基于 `adapters.bot_sdk`）。

设计目标：
- 不绑定具体场景（学车 / 工作 / 日常碎碎念都行），只收「日期 + 人话」原文。
- 数据独立存放：`<data-dir>/journal.db`（SQLite，WAL），绝不碰任何 AI 的向量记忆库。
- 每晚轻提醒一次（当天没记录才提醒），内联按钮可一键「今天先歇着」或「看最近7天」。
- 旧记录随时 `/week` `/month` 原文导出；加 `--at agent_a` / `--at all`
  由 bot_sdk 自动唤醒同房间的 AI 在当次对话里帮看（不写入长期记忆）。

命令：
- 私聊直接发一句话 = 记下今天
- `/note [yesterday|YYYY-MM-DD] <内容>`：记录 / 补记
- `/today`、`/recent [N]`
- `/week`、`/month`（支持 `--at ...`）
- `/remind <HH:MM|off>`
- `/todo [内容 | list | done <编号> | del <编号>]`：轻待办（可带「明天 9:00」这种到点时间）
- `/help`

到点提醒：后台循环每 tick 扫一遍 due_at 已到、还没推过的待办，私聊推一张带
「做完了 / 推后 1 小时 / 明天再说」按钮的卡片。

运行：
    python -m adapters.journal_bot --server-url http://127.0.0.1:8780 --token-file data/journal_bot_token.txt
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import re
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable

from .bot_sdk import ActionContext, AgentChatBot, CommandContext, make_actions_part

logger = logging.getLogger("agentchat.journal_bot")

DEFAULT_DATA_DIR = Path("data") / "journal_bot"
DEFAULT_REMIND_TIME = "21:30"
DEFAULT_OWNER_ID = "owner"
# 允许代主人 /note 的受信任记录员（AI 队友）。默认为空，按需通过 --note-helpers 或 JOURNAL_BOT_NOTE_HELPERS 配置。
DEFAULT_NOTE_HELPERS: tuple[str, ...] = ()
REMIND_CARD_TEXT = "今天过得咋样，想记点啥直接回我就行～"
REMIND_BUTTONS = [
    {"id": "journal_rest", "label": "今天先歇着", "style": "default"},
    {"id": "journal_week", "label": "看最近7天", "style": "primary"},
]
REST_ENTRY_TEXT = "今天先歇着"
REST_REPLY_TEXT = "好呀，今天好好休息。"
MAX_REPLY_CHARS = 3500

HELP_TEXT = (
    "我是随手记小本本：\n"
    "· 直接私聊发我一句话 = 记下今天\n"
    "· /note [yesterday|YYYY-MM-DD] <内容>：补记某天\n"
    "· /today、/recent [N]：看今天 / 最近 N 天（默认 7）\n"
    "· /week、/month：最近 7 / 30 天原文；加 --at <AI名称或ID> 让 AI 当场理一理"
    "（只在当次对话里，不写长期记忆）\n"
    "· /todo：看待办；/todo 买酱油 记一条；/todo 明天 9:00 交东西 到点提醒你\n"
    "· /todo done <编号> 划掉、/todo del <编号> 删掉；到点会私聊推你一条，带按钮\n"
    "· /remind <HH:MM|off>：每晚提醒时间（当天没记录才提醒）\n"
    "· 主人与已配置的受信任 AI 队友都能用 /note 帮你代记一条（/remind 仍只认主人）\n"
    "· /help：这条"
)

_DATE_TOKEN_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SHORT_DATE_RE = re.compile(r"^(\d{1,2})-(\d{1,2})$")
_HHMM_RE = re.compile(r"^(\d{1,2})[:：](\d{2})$")
_REMIND_OFF_TOKENS = frozenset({"off", "关", "关闭", "关掉", "none"})
_DAY_TOKENS = {"今天": 0, "today": 0, "明天": 1, "tomorrow": 1, "后天": 2}
TODO_SNOOZE_DELTA = timedelta(hours=1)
TODO_TOMORROW_TIME = (9, 0)
TODO_LIST_TOKENS = frozenset({"list", "ls", "列表"})
TODO_DONE_TOKENS = frozenset({"done", "完成", "完了", "划掉"})
TODO_DEL_TOKENS = frozenset({"del", "delete", "删", "删掉"})
TODO_USAGE = (
    "用法：/todo 买酱油（普通一条）；/todo 明天 9:00 交东西（到点提醒）；"
    "/todo done <编号> 划掉；/todo del <编号> 删掉"
)
TODO_REMIND_BUTTONS: tuple[tuple[str, str, str], ...] = (
    ("done", "做完了", "primary"),
    ("snooze", "推后 1 小时", "default"),
    ("tomorrow", "明天再说", "default"),
)


# ---------------------------------------------------------------------------
# 纯函数：日期 / 解析 / 格式化（方便单测，不碰网络）
# ---------------------------------------------------------------------------


def parse_note_input(raw: str, today: date | None = None) -> tuple[str, str] | None:
    """Parse `/note` / plain-note text into (entry_date ISO, text).

    Supported leading date tokens: `yesterday` / `昨天` / `YYYY-MM-DD`.
    Returns None when there is no actual text to store.
    Raises ValueError for an invalid explicit `YYYY-MM-DD` date.
    """
    text = (raw or "").strip()
    if not text:
        return None
    base_day = today or date.today()
    first, _sep, rest = text.partition(" ")
    token = first.strip()
    entry_day = base_day
    body = text
    if token in {"yesterday", "昨天"}:
        entry_day = base_day - timedelta(days=1)
        body = rest.strip()
    elif _DATE_TOKEN_RE.match(token):
        try:
            entry_day = date.fromisoformat(token)
        except ValueError as exc:
            raise ValueError(f"日期 {token} 不存在") from exc
        body = rest.strip()
    if not body:
        return None
    return entry_day.isoformat(), body


def parse_remind_time(value: str) -> str | None:
    """Parse `/remind` argument into normalized 'HH:MM' or None (meaning off)."""
    raw = (value or "").strip().lower()
    if raw in _REMIND_OFF_TOKENS:
        return None
    m = re.fullmatch(r"(\d{1,2})[:：](\d{2})", raw)
    if not m:
        raise ValueError("时间格式用 HH:MM，比如 21:30；关闭用 off")
    hour, minute = int(m.group(1)), int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("时间超出范围了，时钟只有 00:00–23:59")
    return f"{hour:02d}:{minute:02d}"


def due_stamp(moment: datetime) -> str:
    """Normalize a datetime to the minute-precision stamp stored in todos.due_at."""
    return moment.strftime("%Y-%m-%dT%H:%M")


def _parse_hhmm(token: str) -> tuple[int, int]:
    m = _HHMM_RE.fullmatch((token or "").strip())
    if not m:
        raise ValueError(f"时间 {token} 没看懂，用 9:00 或 21:30 这种")
    hour, minute = int(m.group(1)), int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("时间超出范围了，时钟只有 00:00–23:59")
    return hour, minute


def parse_todo_input(raw: str, *, now: datetime) -> tuple[str, str | None] | None:
    """Split `/todo` args into (text, due_at stamp or None).

    Leading time specs (before the task text) are recognised:
      今天/明天/后天 9:00 | YYYY-MM-DD 9:00 | MM-DD 9:00 | 9:00 (today, or tomorrow if already past)
    Returns None for empty input; raises ValueError when the time is malformed or the text is empty.
    """
    text = (raw or "").strip()
    if not text:
        return None
    parts = text.split()
    head = parts[0]
    head_lower = head.lower()
    tail = " ".join(parts[1:]).strip()
    if head_lower in _DAY_TOKENS and len(parts) >= 2 and _HHMM_RE.fullmatch(parts[1]):
        hour, minute = _parse_hhmm(parts[1])
        body = " ".join(parts[2:]).strip()
        if not body:
            raise ValueError("光给了时间，没写要做啥")
        day = now.date() + timedelta(days=_DAY_TOKENS[head_lower])
        return body, due_stamp(datetime(day.year, day.month, day.day, hour, minute))
    if _DATE_TOKEN_RE.fullmatch(head) and len(parts) >= 2 and _HHMM_RE.fullmatch(parts[1]):
        try:
            day_date = date.fromisoformat(head)
        except ValueError as exc:
            raise ValueError(f"日期 {head} 不存在") from exc
        hour, minute = _parse_hhmm(parts[1])
        body = " ".join(parts[2:]).strip()
        if not body:
            raise ValueError("光给了时间，没写要做啥")
        return body, due_stamp(datetime(day_date.year, day_date.month, day_date.day, hour, minute))
    short = _SHORT_DATE_RE.fullmatch(head)
    if short and len(parts) >= 2 and _HHMM_RE.fullmatch(parts[1]):
        month, day_num = int(short.group(1)), int(short.group(2))
        try:
            day_date = date(now.year, month, day_num)
        except ValueError as exc:
            raise ValueError(f"日期 {head} 不存在") from exc
        hour, minute = _parse_hhmm(parts[1])
        body = " ".join(parts[2:]).strip()
        if not body:
            raise ValueError("光给了时间，没写要做啥")
        return body, due_stamp(datetime(day_date.year, day_date.month, day_date.day, hour, minute))
    if _HHMM_RE.fullmatch(head):
        hour, minute = _parse_hhmm(head)
        if not tail:
            raise ValueError("光给了时间，没写要做啥")
        due_dt = datetime(now.year, now.month, now.day, hour, minute)
        if due_dt <= now:
            due_dt = due_dt + timedelta(days=1)
        return tail, due_stamp(due_dt)
    return text, None


def parse_todo_id(value: str) -> int | None:
    token = (value or "").strip().lstrip("#")
    if not token.isdigit():
        return None
    number = int(token)
    return number if number > 0 else None


def format_due(due_at: str, now: datetime) -> str:
    """Render a due stamp relative to `now`: 今天 20:30 / 明天 09:00 / 2026-12-31 20:00."""
    try:
        due = datetime.fromisoformat(due_at)
    except ValueError:
        return due_at
    delta_days = (due.date() - now.date()).days
    label = {0: "今天", 1: "明天", 2: "后天"}.get(delta_days)
    if label:
        return f"{label} {due.strftime('%H:%M')}"
    return due.strftime("%Y-%m-%d %H:%M")


def format_todos(todos: list[dict[str, Any]], now: datetime) -> str:
    """Render open todos as `#12 文本 · 明天 09:00` lines."""
    if not todos:
        return "没有待办，清清爽爽。"
    now_stamp = due_stamp(now)
    lines: list[str] = []
    for todo in todos:
        line = f"#{todo.get('id')} {str(todo.get('text') or '').strip()}"
        due_at = str(todo.get("due_at") or "").strip()
        if due_at:
            suffix = "（已到点）" if due_at <= now_stamp else ""
            line += f" · {format_due(due_at, now)}{suffix}"
        lines.append(line)
    return "\n".join(lines)


def date_window(today: date, days: int) -> tuple[str, str]:
    """Inclusive [start, end] ISO dates covering the last `days` days (including today)."""
    span = max(1, int(days))
    start = today - timedelta(days=span - 1)
    return start.isoformat(), today.isoformat()


def truncate_text(text: str, limit: int = MAX_REPLY_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n…（后面还有，想全看可以缩小天数的范围）"


def format_grouped(entries: list[dict[str, Any]]) -> str:
    """Render entries grouped by `entry_date` with `- HH:MM text` lines."""
    lines: list[str] = []
    current_date: str | None = None
    for entry in entries:
        entry_date = str(entry.get("entry_date") or "")
        if entry_date != current_date:
            if lines:
                lines.append("")
            lines.append(f"【{entry_date}】")
            current_date = entry_date
        created_at = str(entry.get("created_at") or "")
        hhmm = created_at[11:16] if len(created_at) >= 16 and created_at[10] == "T" else ""
        prefix = f"- {hhmm} " if hhmm else "- "
        text = str(entry.get("text") or "").strip()
        if str(entry.get("kind") or "note") == "rest":
            text = text or REST_ENTRY_TEXT
        lines.append(prefix + text)
    return "\n".join(lines)


def normalize_created_at(now: datetime) -> str:
    return now.isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# 独立 SQLite 存储
# ---------------------------------------------------------------------------


class JournalStore:
    """Tiny SQLite store for journal entries + settings (independent from AI memory DBs)."""

    def __init__(self, data_dir: str | Path = DEFAULT_DATA_DIR) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "journal.db"
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id TEXT NOT NULL,
                entry_date TEXT NOT NULL,
                created_at TEXT NOT NULL,
                text TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'note',
                room_id TEXT,
                msg_id TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_entries_owner_date
                ON entries(owner_id, entry_date);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_entries_msg
                ON entries(msg_id) WHERE msg_id IS NOT NULL;
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS todos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id TEXT NOT NULL,
                text TEXT NOT NULL,
                created_at TEXT NOT NULL,
                due_at TEXT,
                done_at TEXT,
                notified_at TEXT,
                room_id TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_todos_owner_done
                ON todos(owner_id, done_at);
            """
        )
        self._conn.commit()

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._conn.close()

    # -- entries ---------------------------------------------------------

    def add_entry(
        self,
        *,
        text: str,
        entry_date: str | None = None,
        kind: str = "note",
        room_id: str | None = None,
        msg_id: str | None = None,
        owner_id: str = DEFAULT_OWNER_ID,
        created_at: str | None = None,
    ) -> int | None:
        """Insert one entry; returns row id, or None if skipped (duplicate msg_id / empty)."""
        clean_text = (text or "").strip()
        if not clean_text:
            return None
        day = (entry_date or date.today().isoformat()).strip() or date.today().isoformat()
        ts = created_at or normalize_created_at(datetime.now())
        try:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO entries
                    (owner_id, entry_date, created_at, text, kind, room_id, msg_id)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (owner_id, day, ts, clean_text, kind, room_id, msg_id),
            )
            self._conn.commit()
        except sqlite3.Error:
            self._conn.rollback()
            raise
        if cur.rowcount <= 0:
            return None
        return int(cur.lastrowid or 0)

    def entries_between(
        self,
        start_date: str,
        end_date: str,
        *,
        owner_id: str = DEFAULT_OWNER_ID,
    ) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT id, owner_id, entry_date, created_at, text, kind, room_id, msg_id
            FROM entries
            WHERE owner_id = ? AND entry_date >= ? AND entry_date <= ?
            ORDER BY entry_date ASC, created_at ASC, id ASC
            """,
            (owner_id, start_date, end_date),
        ).fetchall()
        return [dict(r) for r in rows]

    def entries_on(self, entry_date: str, *, owner_id: str = DEFAULT_OWNER_ID) -> list[dict[str, Any]]:
        return self.entries_between(entry_date, entry_date, owner_id=owner_id)

    # -- todos -----------------------------------------------------------

    _TODO_COLUMNS = "id, owner_id, text, created_at, due_at, done_at, notified_at, room_id"

    def add_todo(
        self,
        *,
        text: str,
        due_at: str | None = None,
        room_id: str | None = None,
        owner_id: str = DEFAULT_OWNER_ID,
        created_at: str | None = None,
    ) -> int | None:
        clean = (text or "").strip()
        if not clean:
            return None
        ts = created_at or normalize_created_at(datetime.now())
        due = (due_at or "").strip() or None
        try:
            cur = self._conn.execute(
                """
                INSERT INTO todos (owner_id, text, created_at, due_at, room_id)
                VALUES (?, ?, ?, ?, ?)
                """,
                (owner_id, clean, ts, due, room_id),
            )
            self._conn.commit()
        except sqlite3.Error:
            self._conn.rollback()
            raise
        return int(cur.lastrowid or 0)

    def open_todos(self, *, owner_id: str = DEFAULT_OWNER_ID) -> list[dict[str, Any]]:
        """Open todos: due ones first (soonest due first), then undated by id."""
        rows = self._conn.execute(
            f"""
            SELECT {self._TODO_COLUMNS}
            FROM todos
            WHERE owner_id = ? AND done_at IS NULL
            ORDER BY (due_at IS NULL) ASC, due_at ASC, id ASC
            """,
            (owner_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_todo(self, todo_id: int, *, owner_id: str = DEFAULT_OWNER_ID) -> dict[str, Any] | None:
        row = self._conn.execute(
            f"SELECT {self._TODO_COLUMNS} FROM todos WHERE id = ? AND owner_id = ?",
            (int(todo_id), owner_id),
        ).fetchone()
        return dict(row) if row is not None else None

    def complete_todo(
        self, todo_id: int, *, done_at: str | None = None, owner_id: str = DEFAULT_OWNER_ID
    ) -> bool:
        ts = done_at or normalize_created_at(datetime.now())
        cur = self._conn.execute(
            """
            UPDATE todos SET done_at = ?, notified_at = COALESCE(notified_at, ?)
            WHERE id = ? AND owner_id = ? AND done_at IS NULL
            """,
            (ts, ts, int(todo_id), owner_id),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def delete_todo(self, todo_id: int, *, owner_id: str = DEFAULT_OWNER_ID) -> bool:
        cur = self._conn.execute(
            "DELETE FROM todos WHERE id = ? AND owner_id = ?",
            (int(todo_id), owner_id),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def snooze_todo(self, todo_id: int, *, due_at: str, owner_id: str = DEFAULT_OWNER_ID) -> bool:
        """Move an open todo's due time and allow it to be pushed again."""
        cur = self._conn.execute(
            """
            UPDATE todos SET due_at = ?, notified_at = NULL
            WHERE id = ? AND owner_id = ? AND done_at IS NULL
            """,
            (due_at, int(todo_id), owner_id),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def due_todos(self, now_stamp: str, *, owner_id: str = DEFAULT_OWNER_ID) -> list[dict[str, Any]]:
        """Open, timed, not-yet-pushed todos whose due_at <= now_stamp."""
        rows = self._conn.execute(
            f"""
            SELECT {self._TODO_COLUMNS}
            FROM todos
            WHERE owner_id = ? AND done_at IS NULL AND due_at IS NOT NULL
              AND notified_at IS NULL AND due_at <= ?
            ORDER BY due_at ASC, id ASC
            """,
            (owner_id, now_stamp),
        ).fetchall()
        return [dict(r) for r in rows]

    def mark_todo_notified(
        self, todo_id: int, *, notified_at: str, owner_id: str = DEFAULT_OWNER_ID
    ) -> None:
        self._conn.execute(
            "UPDATE todos SET notified_at = ? WHERE id = ? AND owner_id = ?",
            (notified_at, int(todo_id), owner_id),
        )
        self._conn.commit()

    # -- settings --------------------------------------------------------

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if row is None:
            return default
        return str(row["value"])

    def set_setting(self, key: str, value: str) -> None:
        self._conn.execute(
            """
            INSERT INTO settings(key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, str(value)),
        )
        self._conn.commit()

    def get_remind_time(self) -> str | None:
        """Return 'HH:MM', or None when reminders are turned off."""
        raw = self.get_setting("remind_time")
        if raw is None:
            return DEFAULT_REMIND_TIME
        value = raw.strip().lower()
        if not value or value in _REMIND_OFF_TOKENS:
            return None
        return raw.strip()


# ---------------------------------------------------------------------------
# Bot 本体
# ---------------------------------------------------------------------------


class JournalBot(AgentChatBot):
    """AgentChatBot + 后台提醒循环（每 tick_seconds 秒查一次：每晚提醒 + 到点待办）。"""

    def __init__(
        self,
        *,
        server_url: str,
        token: str,
        store: JournalStore,
        owner_id: str = DEFAULT_OWNER_ID,
        tick_seconds: float = 30.0,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        super().__init__(server_url=server_url, token=token)
        self.store = store
        self.owner_id = owner_id
        self.tick_seconds = max(1.0, float(tick_seconds))
        self._now = now_fn or datetime.now
        self._reminder_task: asyncio.Task[None] | None = None

    # convenience ------------------------------------------------------

    def now(self) -> datetime:
        return self._now()

    def today_iso(self) -> str:
        return self._now().date().isoformat()

    async def ensure_target_room(self) -> str:
        """Find (and persist) the owner's DM room with this bot when not yet known."""
        saved = (self.store.get_setting("target_room_id") or "").strip()
        if saved:
            return saved
        try:
            http = await self._ensure_http()
            async with http.get(f"{self.server_url}/api/rooms") as resp:
                if resp.status >= 400:
                    return ""
                data = await resp.json()
        except Exception as exc:  # noqa: BLE001 - discovery is best-effort
            logger.warning("journal bot: failed to list rooms for target discovery: %s", exc)
            return ""
        rooms = data.get("rooms") if isinstance(data, dict) else None
        for room in rooms or []:
            if not isinstance(room, dict) or str(room.get("kind") or "") != "dm":
                continue
            peer = room.get("peer") if isinstance(room.get("peer"), dict) else {}
            peer_id = str(room.get("peer_id") or peer.get("id") or "")
            if peer_id == self.owner_id and room.get("id"):
                room_id = str(room["id"])
                self.store.set_setting("target_room_id", room_id)
                return room_id
        return ""

    # nightly reminder -------------------------------------------------

    async def tick_reminder(self) -> bool:
        """Send tonight's light reminder card at most once (only if nothing logged today)."""
        if not self.self_id:
            return False
        now = self._now()
        today = now.date().isoformat()
        remind_time = self.store.get_remind_time()
        if not remind_time:
            return False
        if now.strftime("%H:%M") < remind_time:
            return False
        if (self.store.get_setting("last_reminded_date") or "") == today:
            return False
        if self.store.entries_on(today, owner_id=self.owner_id):
            return False
        room_id = await self.ensure_target_room()
        if not room_id:
            return False
        parts = [
            {"type": "text", "text": REMIND_CARD_TEXT},
            make_actions_part(REMIND_BUTTONS),
        ]
        await self.send_parts(room_id, parts)
        self.store.set_setting("last_reminded_date", today)
        logger.info("journal bot: sent nightly reminder for %s into %s", today, room_id)
        return True

    # due todo pushes --------------------------------------------------

    async def tick_todos(self) -> int:
        """Push a reminder card for every due-and-unpushed todo; returns how many were sent."""
        if not self.self_id:
            return 0
        now = self._now()
        due = self.store.due_todos(due_stamp(now), owner_id=self.owner_id)
        if not due:
            return 0
        room_id = await self.ensure_target_room()
        if not room_id:
            return 0
        pushed = 0
        for todo in due:
            todo_id = int(todo["id"])
            text = str(todo.get("text") or "").strip()
            due_at = str(todo.get("due_at") or "")
            buttons = [
                {"id": f"todo_{kind}:{todo_id}", "label": label, "style": style}
                for kind, label, style in TODO_REMIND_BUTTONS
            ]
            parts = [
                {"type": "text", "text": f"到点了：{text}（{format_due(due_at, now)}）"},
                make_actions_part(buttons),
            ]
            await self.send_parts(room_id, parts)
            self.store.mark_todo_notified(
                todo_id, notified_at=normalize_created_at(now), owner_id=self.owner_id
            )
            pushed += 1
        logger.info("journal bot: pushed %d todo reminder(s) into %s", pushed, room_id)
        return pushed

    async def _reminder_loop(self) -> None:
        while True:
            try:
                await self.tick_reminder()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep the loop alive
                logger.exception("journal bot: nightly reminder tick failed")
            try:
                await self.tick_todos()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep the loop alive
                logger.exception("journal bot: todo reminder tick failed")
            await asyncio.sleep(self.tick_seconds)

    async def run_forever(self) -> None:
        self._reminder_task = asyncio.create_task(self._reminder_loop())
        try:
            await super().run_forever()
        finally:
            task = self._reminder_task
            self._reminder_task = None
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task


# ---------------------------------------------------------------------------
# 组装 Bot：命令 + 内联按钮 + 私聊直记
# ---------------------------------------------------------------------------


def build_journal_bot(
    *,
    server_url: str,
    token: str,
    data_dir: str | Path | None = None,
    store: JournalStore | None = None,
    owner_id: str = DEFAULT_OWNER_ID,
    note_helpers: Iterable[str] | None = None,
    tick_seconds: float = 30.0,
    now_fn: Callable[[], datetime] | None = None,
) -> JournalBot:
    store = store if store is not None else JournalStore(data_dir or DEFAULT_DATA_DIR)
    helpers = frozenset(
        str(uid).strip()
        for uid in (DEFAULT_NOTE_HELPERS if note_helpers is None else note_helpers)
        if str(uid).strip()
    )
    bot = JournalBot(
        server_url=server_url,
        token=token,
        store=store,
        owner_id=owner_id,
        tick_seconds=tick_seconds,
        now_fn=now_fn,
    )

    def _is_owner(user_id: str) -> bool:
        # 写操作 / 按钮只认本子主人；群聊里别人乱敲 /note、/remind 不收。
        return bool(bot.owner_id) and str(user_id or "") == bot.owner_id

    def _can_note(user_id: str) -> bool:
        # /note 额外放行受信任的 AI 队友（主人喊一句就能帮忙代记）。
        return _is_owner(user_id) or str(user_id or "") in helpers

    NON_OWNER_REPLY = "这本子只认主人，别人改的我不收。"
    NON_OWNER_NOTE_REPLY = "这本子只认主人和受信任的 AI 队友，别人写的我不收。"

    def _recent_text(days: int, *, title: str) -> str:
        start, end = date_window(bot.now().date(), days)
        entries = store.entries_between(start, end, owner_id=bot.owner_id)
        if not entries:
            return f"{title}还没有记录。"
        return truncate_text(format_grouped(entries))

    @bot.command(
        "note",
        description="记一条（今天；可前缀 yesterday 或 YYYY-MM-DD 补记）",
        usage="/note [yesterday|YYYY-MM-DD] <内容>",
    )
    async def cmd_note(ctx: CommandContext) -> None:
        if not _can_note(ctx.sender_id):
            await ctx.reply(NON_OWNER_NOTE_REPLY, include_reply_mentions=False)
            return
        today = bot.now().date()
        try:
            parsed = parse_note_input(ctx.args, today=today)
        except ValueError as exc:
            await ctx.reply(f"日期没看懂：{exc}\n用法：/note [yesterday|YYYY-MM-DD] <内容>", include_reply_mentions=False)
            return
        if parsed is None:
            await ctx.reply("用法：/note [yesterday|YYYY-MM-DD] <内容>", include_reply_mentions=False)
            return
        entry_date, text = parsed
        added = store.add_entry(
            text=text,
            entry_date=entry_date,
            kind="note",
            room_id=ctx.room_id,
            msg_id=ctx.message_id,
            owner_id=bot.owner_id,
            created_at=normalize_created_at(bot.now()),
        )
        if added is None:
            return
        if entry_date == today.isoformat():
            await ctx.reply("记下了。")
        else:
            await ctx.reply(f"补记到 {entry_date} 了。")

    @bot.command("today", description="看看今天记了什么")
    async def cmd_today(ctx: CommandContext) -> None:
        today = bot.today_iso()
        entries = store.entries_on(today, owner_id=bot.owner_id)
        if not entries:
            await ctx.reply("今天还没记东西。想记就直接发我一句。")
            return
        await ctx.reply(truncate_text(format_grouped(entries)))

    @bot.command("recent", description="看最近 N 天的记录（默认 7 天）", usage="/recent [N]")
    async def cmd_recent(ctx: CommandContext) -> None:
        raw = ctx.args.strip()
        days = 7
        if raw:
            try:
                days = int(raw.split()[0])
            except ValueError:
                await ctx.reply("用法：/recent [N]，N 是 1 到 90 的整数。")
                return
        days = max(1, min(90, days))
        await ctx.reply(_recent_text(days, title=f"最近 {days} 天"))

    @bot.command(
        "week",
        description="最近 7 天原文记录（加 --at <AI名称或ID> 可让 AI 当场帮看）",
        usage="/week [--at agent_a|all]",
    )
    async def cmd_week(ctx: CommandContext) -> None:
        await ctx.reply(_recent_text(7, title="最近 7 天"))

    @bot.command(
        "month",
        description="最近 30 天原文记录（加 --at <AI名称或ID> 可让 AI 当场帮看）",
        usage="/month [--at agent_a|all]",
    )
    async def cmd_month(ctx: CommandContext) -> None:
        await ctx.reply(_recent_text(30, title="最近 30 天"))

    @bot.command(
        "remind",
        description="设置每晚提醒时间（如 /remind 21:30；/remind off 关闭）",
        usage="/remind <HH:MM|off>",
    )
    async def cmd_remind(ctx: CommandContext) -> None:
        if not _is_owner(ctx.sender_id):
            await ctx.reply(NON_OWNER_REPLY, include_reply_mentions=False)
            return
        raw = ctx.args.strip()
        if not raw:
            current = store.get_remind_time()
            state = f"每晚 {current}" if current else "已关闭"
            await ctx.reply(f"现在提醒时间：{state}。用法：/remind 21:30 或 /remind off")
            return
        try:
            value = parse_remind_time(raw)
        except ValueError as exc:
            await ctx.reply(f"{exc}\n（用法：/remind 21:30 或 /remind off）")
            return
        if value is None:
            store.set_setting("remind_time", "off")
            await ctx.reply("好，每晚的提醒关掉了。想开就 /remind 21:30。")
        else:
            store.set_setting("remind_time", value)
            await ctx.reply(f"行，以后每晚 {value} 问你一句（当天已经记过就不打扰）。")

    @bot.command("help", description="看看随手记小本本会啥")
    async def cmd_help(ctx: CommandContext) -> None:
        await ctx.reply(HELP_TEXT)

    @bot.command(
        "todo",
        description="待办：/todo 内容；/todo 明天 9:00 交东西；/todo done|del <编号>",
        usage="/todo [内容 | list | done <编号> | del <编号>]",
    )
    async def cmd_todo(ctx: CommandContext) -> None:
        if not _can_note(ctx.sender_id):
            await ctx.reply(NON_OWNER_NOTE_REPLY, include_reply_mentions=False)
            return
        raw = (ctx.args or "").strip()
        head, _sep, rest = raw.partition(" ")
        head = head.strip().lower()
        now = bot.now()
        if not raw or head in TODO_LIST_TOKENS:
            todos = store.open_todos(owner_id=bot.owner_id)
            await ctx.reply(format_todos(todos, now), include_reply_mentions=False)
            return
        if head in TODO_DONE_TOKENS:
            todo_id = parse_todo_id(rest)
            if todo_id is None:
                await ctx.reply("用法：/todo done <编号>（编号看 /todo）", include_reply_mentions=False)
                return
            if store.complete_todo(todo_id, done_at=normalize_created_at(now), owner_id=bot.owner_id):
                await ctx.reply(f"划掉了：#{todo_id}。", include_reply_mentions=False)
            else:
                await ctx.reply(f"没找到没做完的 #{todo_id}。", include_reply_mentions=False)
            return
        if head in TODO_DEL_TOKENS:
            todo_id = parse_todo_id(rest)
            if todo_id is None:
                await ctx.reply("用法：/todo del <编号>", include_reply_mentions=False)
                return
            if store.delete_todo(todo_id, owner_id=bot.owner_id):
                await ctx.reply(f"删了 #{todo_id}。", include_reply_mentions=False)
            else:
                await ctx.reply(f"没找到 #{todo_id}。", include_reply_mentions=False)
            return
        try:
            parsed = parse_todo_input(raw, now=now)
        except ValueError as exc:
            await ctx.reply(f"{exc}\n{TODO_USAGE}", include_reply_mentions=False)
            return
        if parsed is None:
            await ctx.reply(TODO_USAGE, include_reply_mentions=False)
            return
        text, due_at = parsed
        todo_id = store.add_todo(
            text=text,
            due_at=due_at,
            room_id=ctx.room_id,
            owner_id=bot.owner_id,
            created_at=normalize_created_at(now),
        )
        if todo_id is None:
            return
        if due_at:
            await ctx.reply(
                f"记下了（#{todo_id}），{format_due(due_at, now)} 提醒你：{text}",
                include_reply_mentions=False,
            )
        else:
            await ctx.reply(f"记下了（#{todo_id}）。", include_reply_mentions=False)

    def _parse_todo_action(action_id: str) -> tuple[str, int] | None:
        kind, _sep, raw_id = (action_id or "").partition(":")
        if not kind.startswith("todo_"):
            return None
        todo_id = parse_todo_id(raw_id)
        if todo_id is None:
            return None
        return kind, todo_id

    @bot.on_action()
    async def act_todo(ctx: ActionContext) -> None:
        parsed_action = _parse_todo_action(ctx.action_id)
        if parsed_action is None:
            return
        kind, todo_id = parsed_action
        if not _is_owner(ctx.actor_id):
            await ctx.reply(NON_OWNER_REPLY)
            return
        now = bot.now()
        todo = store.get_todo(todo_id, owner_id=bot.owner_id)
        if todo is None:
            await ctx.edit(f"这条待办找不到了（#{todo_id}）。")
            return
        text = str(todo.get("text") or "").strip()
        if kind == "todo_done":
            store.complete_todo(todo_id, done_at=normalize_created_at(now), owner_id=bot.owner_id)
            await ctx.edit(f"✅ 做完了：{text}")
            return
        if kind == "todo_snooze":
            new_due = now + TODO_SNOOZE_DELTA
            store.snooze_todo(todo_id, due_at=due_stamp(new_due), owner_id=bot.owner_id)
            await ctx.edit(f"⏰ 推后 1 小时：{text}（{format_due(due_stamp(new_due), now)} 再叫你）")
            return
        if kind == "todo_tomorrow":
            tomorrow = now.date() + timedelta(days=1)
            new_due = datetime(tomorrow.year, tomorrow.month, tomorrow.day, *TODO_TOMORROW_TIME)
            store.snooze_todo(todo_id, due_at=due_stamp(new_due), owner_id=bot.owner_id)
            await ctx.edit(f"⏰ 改到明天 {TODO_TOMORROW_TIME[0]:02d}:{TODO_TOMORROW_TIME[1]:02d}：{text}")
            return

    @bot.on_action("journal_rest")
    async def act_rest(ctx: ActionContext) -> None:
        if not _is_owner(ctx.actor_id):
            await ctx.reply(NON_OWNER_REPLY)
            return
        today = bot.today_iso()
        store.add_entry(
            text=REST_ENTRY_TEXT,
            entry_date=today,
            kind="rest",
            room_id=ctx.room_id,
            msg_id=f"{ctx.message_id}#rest",
            owner_id=bot.owner_id,
            created_at=normalize_created_at(bot.now()),
        )
        await ctx.edit(REST_REPLY_TEXT)

    @bot.on_action("journal_week")
    async def act_week(ctx: ActionContext) -> None:
        await ctx.reply(_recent_text(7, title="最近 7 天"))

    @bot.on_mention
    async def on_plain(ctx: CommandContext) -> None:
        room_kind = str(ctx.event.get("room_kind") or "")
        text = ctx.args.strip()
        if room_kind == "dm":
            if not text:
                return
            if text.startswith("/"):
                await ctx.reply("没这命令，/help 看看我会啥。", include_reply_mentions=False)
                return
            added = store.add_entry(
                text=text,
                entry_date=bot.today_iso(),
                kind="note",
                room_id=ctx.room_id,
                msg_id=ctx.message_id,
                owner_id=bot.owner_id,
                created_at=normalize_created_at(bot.now()),
            )
            if added is None:
                return
            await ctx.reply("记下了。", include_reply_mentions=False)
            return
        # 群聊里不吞普通消息，只有显式 @ 才轻轻提醒一句。
        await ctx.reply("群里的我不抄。要记就私聊我，或者直接 /note 那句。", include_reply_mentions=False)

    return bot


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _resolve_token(args: argparse.Namespace) -> str:
    token = (args.token or "").strip()
    if not token and args.token_file:
        token_path = Path(args.token_file)
        if token_path.is_file():
            token = token_path.read_text(encoding="utf-8").strip()
    if not token:
        raise SystemExit("--token, --token-file, or AGENTCHAT_BOT_TOKEN is required")
    return token


def main() -> None:
    parser = argparse.ArgumentParser(description="AgentChat generic journal/notebook bot")
    parser.add_argument("--server-url", default=os.environ.get("AGENTCHAT_SERVER_URL", "http://127.0.0.1:8780"))
    parser.add_argument("--token", default=os.environ.get("AGENTCHAT_BOT_TOKEN", ""))
    parser.add_argument("--token-file", default=os.environ.get("AGENTCHAT_BOT_TOKEN_FILE", ""))
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("JOURNAL_BOT_DATA_DIR", str(DEFAULT_DATA_DIR)),
        help="独立数据目录（默认 data/journal_bot）",
    )
    parser.add_argument("--owner-id", default=DEFAULT_OWNER_ID)
    parser.add_argument(
        "--note-helpers",
        default=os.environ.get("JOURNAL_BOT_NOTE_HELPERS", ",".join(DEFAULT_NOTE_HELPERS)),
        help="允许代主人 /note 的受信任 AI 队友 id，逗号分隔（默认为空）",
    )
    args = parser.parse_args()
    token = _resolve_token(args)
    store = JournalStore(args.data_dir)
    note_helpers = [part.strip() for part in str(args.note_helpers or "").split(",") if part.strip()]
    bot = build_journal_bot(
        server_url=args.server_url,
        token=token,
        store=store,
        owner_id=args.owner_id,
        note_helpers=note_helpers,
    )
    try:
        bot.run()
    finally:
        store.close()


if __name__ == "__main__":
    main()
