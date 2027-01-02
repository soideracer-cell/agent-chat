"""SQLite WAL database layer with explicit BEGIN IMMEDIATE transactions."""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS principals (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('human', 'agent', 'system')),
    display_name TEXT NOT NULL,
    avatar_asset_id TEXT,
    avatar_emoji TEXT,
    token_hash TEXT,
    description TEXT,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    meta_json TEXT,
    status_preset TEXT,
    status_emoji TEXT,
    status_text TEXT,
    status_expires_at INTEGER,
    status_updated_at INTEGER,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS devices (
    id TEXT PRIMARY KEY,
    principal_id TEXT NOT NULL REFERENCES principals(id) ON DELETE CASCADE,
    device_name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    last_seen_at INTEGER,
    revoked_at INTEGER,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS pairing_codes (
    code_hash TEXT PRIMARY KEY,
    expires_at INTEGER NOT NULL,
    used_at INTEGER,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS rooms (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'dm' CHECK (kind IN ('dm', 'group')),
    dm_key TEXT UNIQUE,
    peer_id TEXT NOT NULL,
    name TEXT,
    trigger_mode TEXT NOT NULL DEFAULT 'mention_only' CHECK (trigger_mode IN ('mention_only', 'free_chat')),
    max_bot_hops INTEGER NOT NULL DEFAULT 5,
    hop_count INTEGER NOT NULL DEFAULT 0,
    hop_root_msg_id TEXT,
    pinned INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0, 1)),
    last_seq INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS room_members (
    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    principal_id TEXT NOT NULL REFERENCES principals(id) ON DELETE CASCADE,
    role TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('owner', 'member')),
    joined_at INTEGER NOT NULL,
    PRIMARY KEY (room_id, principal_id)
);

CREATE INDEX IF NOT EXISTS idx_room_members_principal ON room_members(principal_id);

CREATE TABLE IF NOT EXISTS assets (
    id TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL,
    storage_relpath TEXT NOT NULL,
    original_name TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    width INTEGER,
    height INTEGER,
    duration_ms INTEGER,
    uploaded_by TEXT NOT NULL REFERENCES principals(id),
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_assets_sha256 ON assets(sha256);

CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    sender_id TEXT NOT NULL REFERENCES principals(id),
    sender_kind TEXT NOT NULL CHECK (sender_kind IN ('human', 'agent', 'system')),
    parts_json TEXT NOT NULL,
    reply_to_id TEXT REFERENCES messages(id),
    client_msg_id TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    retracted INTEGER NOT NULL DEFAULT 0 CHECK (retracted IN (0, 1)),
    bot_hop INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE(room_id, seq)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_client_idempotent
    ON messages(sender_id, room_id, client_msg_id)
    WHERE client_msg_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_messages_room_seq ON messages(room_id, seq);

CREATE TABLE IF NOT EXISTS message_assets (
    asset_id TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    PRIMARY KEY (asset_id, message_id)
);

CREATE INDEX IF NOT EXISTS idx_message_assets_room ON message_assets(asset_id, room_id);

CREATE TABLE IF NOT EXISTS read_cursors (
    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    principal_id TEXT NOT NULL REFERENCES principals(id) ON DELETE CASCADE,
    last_read_seq INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (room_id, principal_id)
);

CREATE TABLE IF NOT EXISTS session_handoffs (
    id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    room_kind TEXT NOT NULL CHECK (room_kind IN ('dm', 'group')),
    target_principal_id TEXT NOT NULL REFERENCES principals(id) ON DELETE CASCADE,
    from_seq INTEGER NOT NULL,
    to_seq INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT 'new_command',
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'acked')),
    created_at INTEGER NOT NULL,
    acked_at INTEGER
);

CREATE INDEX IF NOT EXISTS idx_session_handoffs_target_status
    ON session_handoffs(target_principal_id, status, created_at);

CREATE INDEX IF NOT EXISTS idx_session_handoffs_room_target
    ON session_handoffs(room_id, target_principal_id, to_seq);

CREATE TABLE IF NOT EXISTS reminders (
    id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    creator_id TEXT NOT NULL REFERENCES principals(id),
    text TEXT NOT NULL,
    trigger_at_ms INTEGER NOT NULL,
    notify_agent INTEGER NOT NULL DEFAULT 0 CHECK (notify_agent IN (0, 1)),
    target_agent_ids_json TEXT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'fired', 'cancelled')),
    fired_message_id TEXT REFERENCES messages(id),
    created_at INTEGER NOT NULL,
    fired_at INTEGER
);

CREATE INDEX IF NOT EXISTS idx_reminders_status_trigger
    ON reminders(status, trigger_at_ms);

CREATE INDEX IF NOT EXISTS idx_reminders_room_status
    ON reminders(room_id, status, trigger_at_ms);

CREATE TABLE IF NOT EXISTS message_reactions (
    message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    principal_id TEXT NOT NULL REFERENCES principals(id) ON DELETE CASCADE,
    emoji TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (message_id, principal_id, emoji)
);

CREATE INDEX IF NOT EXISTS idx_message_reactions_room
    ON message_reactions(room_id, message_id);

CREATE TABLE IF NOT EXISTS bookmarks (
    id TEXT PRIMARY KEY,
    principal_id TEXT NOT NULL REFERENCES principals(id) ON DELETE CASCADE,
    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    category TEXT NOT NULL CHECK (category IN ('text', 'image', 'video', 'file', 'voice', 'other')),
    created_at INTEGER NOT NULL,
    UNIQUE(principal_id, message_id)
);

CREATE INDEX IF NOT EXISTS idx_bookmarks_principal_cat
    ON bookmarks(principal_id, category, created_at DESC);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS moments (
    id TEXT PRIMARY KEY,
    author_id TEXT NOT NULL REFERENCES principals(id),
    text TEXT NOT NULL DEFAULT '',
    images_json TEXT NOT NULL DEFAULT '[]',
    created_at INTEGER NOT NULL,
    deleted_at INTEGER
);

CREATE INDEX IF NOT EXISTS idx_moments_created
    ON moments(deleted_at, created_at DESC);

CREATE TABLE IF NOT EXISTS moment_likes (
    moment_id TEXT NOT NULL REFERENCES moments(id) ON DELETE CASCADE,
    principal_id TEXT NOT NULL REFERENCES principals(id),
    created_at INTEGER NOT NULL,
    PRIMARY KEY (moment_id, principal_id)
);

CREATE TABLE IF NOT EXISTS moment_comments (
    id TEXT PRIMARY KEY,
    moment_id TEXT NOT NULL REFERENCES moments(id) ON DELETE CASCADE,
    author_id TEXT NOT NULL REFERENCES principals(id),
    text TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_moment_comments_moment
    ON moment_comments(moment_id, created_at ASC);
"""

BOOKMARK_CATEGORIES: tuple[str, ...] = ("text", "image", "video", "file", 'voice', "other")


def classify_message_bookmark_category(parts_json: str | list[dict[str, Any]]) -> str:
    """Derive a primary filter category for a bookmarked message."""
    if isinstance(parts_json, str):
        try:
            parts = json.loads(parts_json)
        except (TypeError, ValueError):
            return "other"
    else:
        parts = parts_json
    if not isinstance(parts, list):
        return "other"
    has_text = False
    for part in parts:
        if not isinstance(part, dict):
            continue
        ptype = part.get("type")
        if ptype == "file":
            mime = str(part.get("mime_type") or "").lower()
            name = str(part.get("name") or "").lower()
            if mime in {"video/mp4", "video/webm"} or name.endswith((".mp4", ".webm")):
                return "video"
            return "file"
        if ptype == "image":
            return "image"
        if ptype == "voice":
            return "voice"
        if ptype == "text" and str(part.get("text") or "").strip():
            has_text = True
    return "text" if has_text else "other"

REACTION_EMOJIS: tuple[str, ...] = (
    "❤️", "😂", "👍", "🐾", "🐟", "🥰",
    "🆗", "🫡", "👌", "✅", "🙏", "👀",
    "🤣", "😭", "😮", "🤯", "🥺", "😡",
    "🤔", "🫠", "😅", "🙄", "😴", "👎",
    "👏", "🎉", "🔥", "✨", "💯", "😎",
    "📌", "❓",
)
_REACTION_ORDER: dict[str, int] = {emoji: idx for idx, emoji in enumerate(REACTION_EMOJIS)}


def extract_searchable_text(parts_json: str | list[dict[str, Any]], *, retracted: bool = False) -> str:
    """Extract clean plain text from message parts for full-text indexing and search."""
    if retracted:
        return ""
    if isinstance(parts_json, str):
        try:
            parts = json.loads(parts_json)
        except (TypeError, ValueError):
            return ""
    else:
        parts = parts_json
    if not isinstance(parts, list):
        return ""
    chunks: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        ptype = part.get("type")
        if ptype == "text":
            val = str(part.get("text") or "").strip()
            if val:
                chunks.append(val)
        elif ptype == "notice":
            val = str(part.get("text") or "").strip()
            if val:
                chunks.append(val)
        elif ptype == "voice":
            tr = part.get("transcript")
            if isinstance(tr, str) and tr.strip():
                chunks.append(tr.strip())
        elif ptype in {"file", "image"}:
            name = str(part.get("name") or "").strip()
            if name:
                chunks.append(name)
        elif ptype == "sticker":
            label = str(part.get("label") or part.get("id") or "").strip()
            if label:
                chunks.append(label)
        elif ptype == "mention":
            label = str(part.get("label") or part.get("target_id") or "").strip()
            if label:
                chunks.append(f"@{label}")
    return " ".join(chunks).strip()


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _build_fts_phrase(query: str) -> str:
    return '"' + query.replace('"', '""') + '"'


def now_ms() -> int:
    """Return current Unix timestamp in milliseconds."""
    return int(time.time() * 1000)


def make_dm_key(principal_a: str, principal_b: str) -> str:
    """Return canonical sorted dm_key preventing duplicate 1v1 rooms."""
    first, second = sorted((principal_a, principal_b))
    return f"{first}:{second}"


def new_id(prefix: str, nbytes: int = 12) -> str:
    """Generate a URL-safe prefixed identifier."""
    return f"{prefix}_{secrets.token_urlsafe(nbytes)}"


def room_members(room: sqlite3.Row | dict[str, Any]) -> tuple[str, ...]:
    """Return member principal IDs for a room row/dict.

    For DM rooms, derives the canonical pair from `dm_key`/`peer_id` so callers
    without a `Database` reference remain compatible. For group rooms, uses an
    attached `member_ids` collection when present.
    """
    if isinstance(room, dict) and room.get("member_ids"):
        return tuple(str(x) for x in room["member_ids"])
    try:
        kind = str(room["kind"])
    except (KeyError, IndexError, TypeError):
        kind = "dm"
    if kind == "group":
        return ()
    dm_key = room["dm_key"]
    if dm_key and ":" in dm_key:
        first, second = dm_key.split(":", 1)
        return (first, second) if first != second else (first,)
    peer_id = str(room["peer_id"])
    return ("owner", peer_id) if peer_id != "owner" else ("owner",)


def is_room_member(room: sqlite3.Row | dict[str, Any], principal_id: str) -> bool:
    """Return True if principal_id belongs to the given room row/dict."""
    return principal_id in room_members(room)


class Database:
    """Thin SQLite wrapper enforcing WAL, foreign keys, and BEGIN IMMEDIATE writes."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None gives full explicit transaction control for BEGIN IMMEDIATE.
        self._conn = sqlite3.connect(
            str(self.db_path),
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._in_write_tx = False
        self.fts_enabled = False
        self.fts_tokenizer = "none"

        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._conn.execute("PRAGMA busy_timeout=5000;")

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    def _migrate_principals_status_columns(self) -> None:
        """Losslessly add custom status/mood columns to legacy principals tables."""
        cols = {
            str(r["name"])
            for r in self._conn.execute("PRAGMA table_info(principals)").fetchall()
        }
        additions = (
            ("status_preset", "TEXT"),
            ("status_emoji", "TEXT"),
            ("status_text", "TEXT"),
            ("status_expires_at", "INTEGER"),
            ("status_updated_at", "INTEGER"),
        )
        for col_name, col_type in additions:
            if col_name not in cols:
                self._conn.execute(f"ALTER TABLE principals ADD COLUMN {col_name} {col_type}")

    def _migrate_rooms_kind_constraint(self) -> None:
        """Losslessly widen legacy rooms.kind CHECK ('dm') constraint to ('dm', 'group')."""
        row = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'rooms'"
        ).fetchone()
        if row is None or not row[0]:
            return
        ddl = str(row[0])
        if "'group'" in ddl:
            return

        self._conn.execute("PRAGMA foreign_keys=OFF;")
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    CREATE TABLE rooms_new (
                        id TEXT PRIMARY KEY,
                        kind TEXT NOT NULL DEFAULT 'dm' CHECK (kind IN ('dm', 'group')),
                        dm_key TEXT UNIQUE,
                        peer_id TEXT NOT NULL,
                        name TEXT,
                        trigger_mode TEXT NOT NULL DEFAULT 'mention_only' CHECK (trigger_mode IN ('mention_only', 'free_chat')),
                        max_bot_hops INTEGER NOT NULL DEFAULT 5,
                        hop_count INTEGER NOT NULL DEFAULT 0,
                        hop_root_msg_id TEXT,
                        pinned INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0, 1)),
                        last_seq INTEGER NOT NULL DEFAULT 0,
                        created_at INTEGER NOT NULL
                    )
                    """
                )
                self._conn.execute(
                    """
                    INSERT INTO rooms_new (id, kind, dm_key, peer_id, pinned, last_seq, created_at)
                    SELECT id, kind, dm_key, peer_id, pinned, last_seq, created_at FROM rooms
                    """
                )
                self._conn.execute("DROP TABLE rooms")
                self._conn.execute("ALTER TABLE rooms_new RENAME TO rooms")
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
        finally:
            self._conn.execute("PRAGMA foreign_keys=ON;")

        fk_issues = self._conn.execute("PRAGMA foreign_key_check;").fetchall()
        if fk_issues:
            raise RuntimeError(f"Foreign key check failed after rooms migration: {fk_issues}")

    def _migrate_group_columns_and_backfill(self) -> None:
        """Losslessly add group chat columns and backfill DM memberships into room_members."""
        room_cols = {
            str(r["name"])
            for r in self._conn.execute("PRAGMA table_info(rooms)").fetchall()
        }
        room_additions = (
            ("name", "TEXT"),
            ("trigger_mode", "TEXT NOT NULL DEFAULT 'mention_only'"),
            ("max_bot_hops", "INTEGER NOT NULL DEFAULT 5"),
            ("hop_count", "INTEGER NOT NULL DEFAULT 0"),
            ("hop_root_msg_id", "TEXT"),
        )
        for col_name, col_def in room_additions:
            if col_name not in room_cols:
                self._conn.execute(f"ALTER TABLE rooms ADD COLUMN {col_name} {col_def}")

        msg_cols = {
            str(r["name"])
            for r in self._conn.execute("PRAGMA table_info(messages)").fetchall()
        }
        if "bot_hop" not in msg_cols:
            self._conn.execute("ALTER TABLE messages ADD COLUMN bot_hop INTEGER NOT NULL DEFAULT 0")

        rem_cols = {
            str(r["name"])
            for r in self._conn.execute("PRAGMA table_info(reminders)").fetchall()
        }
        if "target_agent_ids_json" not in rem_cols:
            self._conn.execute("ALTER TABLE reminders ADD COLUMN target_agent_ids_json TEXT")

        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS room_members (
                room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
                principal_id TEXT NOT NULL REFERENCES principals(id) ON DELETE CASCADE,
                role TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('owner', 'member')),
                joined_at INTEGER NOT NULL,
                PRIMARY KEY (room_id, principal_id)
            )
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_room_members_principal ON room_members(principal_id)"
        )

        # Idempotently backfill existing DM rooms into room_members.
        ts = now_ms()
        with self.write_tx() as conn:
            dm_rows = conn.execute(
                "SELECT id, dm_key, peer_id, created_at FROM rooms WHERE kind = 'dm'"
            ).fetchall()
            valid_principals = {
                str(r["id"])
                for r in conn.execute("SELECT id FROM principals").fetchall()
            }
            for r in dm_rows:
                room_id = str(r["id"])
                joined_at = int(r["created_at"]) if r["created_at"] else ts
                members = room_members(r)
                for mid in members:
                    if mid not in valid_principals:
                        continue
                    role = "owner" if mid == "owner" else "member"
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO room_members (room_id, principal_id, role, joined_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (room_id, mid, role, joined_at),
                    )

    def _init_fts_and_backfill(self) -> None:
        """Idempotently initialize FTS5 index (trigram preferred) and backfill legacy messages."""
        existing = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'messages_fts'"
        ).fetchone()
        if existing is not None and existing[0]:
            ddl = str(existing[0]).lower()
            self.fts_enabled = True
            self.fts_tokenizer = "trigram" if "trigram" in ddl else "unicode61"
        else:
            try:
                self._conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                        msg_id UNINDEXED,
                        room_id UNINDEXED,
                        seq UNINDEXED,
                        content,
                        tokenize='trigram'
                    )
                    """
                )
                self.fts_enabled = True
                self.fts_tokenizer = "trigram"
            except sqlite3.OperationalError:
                try:
                    self._conn.execute(
                        """
                        CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                            msg_id UNINDEXED,
                            room_id UNINDEXED,
                            seq UNINDEXED,
                            content
                        )
                        """
                    )
                    self.fts_enabled = True
                    self.fts_tokenizer = "unicode61"
                except sqlite3.OperationalError:
                    self.fts_enabled = False
                    self.fts_tokenizer = "none"
                    return

        with self.write_tx() as conn:
            # Remove any retracted rows from the index.
            conn.execute(
                "DELETE FROM messages_fts WHERE msg_id IN (SELECT id FROM messages WHERE retracted = 1)"
            )
            missing = conn.execute(
                """
                SELECT m.id, m.room_id, m.seq, m.parts_json, m.retracted
                FROM messages m
                LEFT JOIN messages_fts f ON f.msg_id = m.id
                WHERE m.retracted = 0 AND f.msg_id IS NULL
                """
            ).fetchall()
            for row in missing:
                content = extract_searchable_text(row["parts_json"], retracted=bool(row["retracted"]))
                conn.execute(
                    "INSERT INTO messages_fts (msg_id, room_id, seq, content) VALUES (?, ?, ?, ?)",
                    (str(row["id"]), str(row["room_id"]), int(row["seq"]), content),
                )

    def _sync_fts_row_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        msg_id: str,
        room_id: str,
        seq: int,
        parts_json: str,
        retracted: bool,
    ) -> None:
        if not self.fts_enabled:
            return
        conn.execute("DELETE FROM messages_fts WHERE msg_id = ?", (msg_id,))
        if retracted:
            return
        content = extract_searchable_text(parts_json, retracted=False)
        conn.execute(
            "INSERT INTO messages_fts (msg_id, room_id, seq, content) VALUES (?, ?, ?, ?)",
            (msg_id, room_id, seq, content),
        )

    def init_schema(self) -> None:
        """Idempotently initialize schema and base system/owner principals."""
        with self._lock:
            self._conn.executescript(SCHEMA_SQL)
            # executescript resets pragma behavior in some setups; re-assert FK enforcement.
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._migrate_principals_status_columns()
            self._migrate_rooms_kind_constraint()
            self._migrate_group_columns_and_backfill()
            ts = now_ms()
            with self.write_tx() as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO principals (id, kind, display_name, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    ("system", "system", "System", ts),
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO principals (id, kind, display_name, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    ("owner", "human", "Owner", ts),
                )
            self._init_fts_and_backfill()

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        """Execute a block inside an explicit BEGIN IMMEDIATE transaction."""
        with self._lock:
            if self._in_write_tx:
                raise RuntimeError("Nested write_tx is not allowed")
            self._conn.execute("BEGIN IMMEDIATE")
            self._in_write_tx = True
            try:
                yield self._conn
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
            else:
                if self._conn.in_transaction:
                    self._conn.execute("COMMIT")
            finally:
                self._in_write_tx = False

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def query_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def ensure_principal(
        self,
        principal_id: str,
        kind: str,
        display_name: str,
        *,
        avatar_emoji: str | None = None,
        token_hash: str | None = None,
        description: str | None = None,
        meta_json: str | None = None,
    ) -> sqlite3.Row:
        ts = now_ms()
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO principals (
                    id, kind, display_name, avatar_emoji, token_hash,
                    description, enabled, meta_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    principal_id,
                    kind,
                    display_name,
                    avatar_emoji,
                    token_hash,
                    description,
                    meta_json,
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM principals WHERE id = ?",
                (principal_id,),
            ).fetchone()
            assert row is not None
            return row

    def ensure_dm_room(self, principal_a: str, principal_b: str, *, peer_id: str | None = None) -> tuple[sqlite3.Row, bool]:
        """Atomically get or create a 1v1 DM room identified by canonical dm_key."""
        dm_key = make_dm_key(principal_a, principal_b)
        resolved_peer = peer_id if peer_id is not None else principal_b
        ts = now_ms()
        room_id = new_id("rm")
        with self.write_tx() as conn:
            existing = conn.execute(
                "SELECT * FROM rooms WHERE dm_key = ?",
                (dm_key,),
            ).fetchone()
            if existing is not None:
                for mid in room_members(existing):
                    role = "owner" if mid == "owner" else "member"
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO room_members (room_id, principal_id, role, joined_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (str(existing["id"]), mid, role, int(existing["created_at"]) or ts),
                    )
                return existing, False
            conn.execute(
                """
                INSERT INTO rooms (id, kind, dm_key, peer_id, name, trigger_mode, max_bot_hops, hop_count, pinned, last_seq, created_at)
                VALUES (?, 'dm', ?, ?, NULL, 'mention_only', 5, 0, 0, 0, ?)
                """,
                (room_id, dm_key, resolved_peer, ts),
            )
            for mid in {principal_a, principal_b}:
                role = "owner" if mid == "owner" else "member"
                conn.execute(
                    """
                    INSERT OR IGNORE INTO room_members (room_id, principal_id, role, joined_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (room_id, mid, role, ts),
                )
            row = conn.execute(
                "SELECT * FROM rooms WHERE id = ?",
                (room_id,),
            ).fetchone()
            assert row is not None
            return row, True

    def get_principal(self, principal_id: str) -> sqlite3.Row | None:
        return self.query_one("SELECT * FROM principals WHERE id = ?", (principal_id,))

    def _parse_principal_meta(self, meta_raw: Any) -> dict[str, Any]:
        if not meta_raw:
            return {}
        try:
            parsed = json.loads(meta_raw)
            return parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            return {}

    def _is_bot_meta(self, meta: dict[str, Any]) -> bool:
        return str(meta.get("role") or "").strip().lower() == "bot"

    def _is_deleted_meta(self, meta: dict[str, Any]) -> bool:
        return bool(meta.get("deleted"))

    def _principal_command_names(self, meta: dict[str, Any]) -> set[str]:
        cmds = meta.get("commands")
        if not isinstance(cmds, list):
            return set()
        out: set[str] = set()
        for c in cmds:
            if isinstance(c, dict) and isinstance(c.get("name"), str):
                name = c["name"].strip().lower()
                if name:
                    out.add(name)
        return out

    def list_principals(self, *, include_system: bool = False, include_deleted: bool = False) -> list[sqlite3.Row]:
        if include_system:
            rows = self.query_all("SELECT * FROM principals ORDER BY created_at ASC, id ASC")
        else:
            rows = self.query_all(
                "SELECT * FROM principals WHERE kind != 'system' ORDER BY CASE kind WHEN 'human' THEN 0 ELSE 1 END, created_at ASC, id ASC"
            )
        if include_deleted:
            return rows
        return [r for r in rows if not self._is_deleted_meta(self._parse_principal_meta(r["meta_json"]))]

    def delete_or_archive_principal(self, principal_id: str) -> tuple[str, sqlite3.Row | None]:
        """Delete a bot/agent cleanly if it has no history; otherwise archive as a disabled tombstone."""
        if principal_id in {"owner", "system"}:
            raise PermissionError("cannot_delete_reserved_principal")
        with self.write_tx() as conn:
            row = conn.execute("SELECT * FROM principals WHERE id = ?", (principal_id,)).fetchone()
            if row is None:
                return "not_found", None
            has_msgs = conn.execute(
                "SELECT 1 FROM messages WHERE sender_id = ? LIMIT 1", (principal_id,)
            ).fetchone() is not None
            has_moments = conn.execute(
                "SELECT 1 FROM moments WHERE author_id = ? LIMIT 1", (principal_id,)
            ).fetchone() is not None
            has_comments = conn.execute(
                "SELECT 1 FROM moment_comments WHERE author_id = ? LIMIT 1", (principal_id,)
            ).fetchone() is not None
            if not (has_msgs or has_moments or has_comments):
                # Also drop empty DM rooms pointing to this principal cleanly
                conn.execute("DELETE FROM rooms WHERE kind = 'dm' AND peer_id = ?", (principal_id,))
                conn.execute("DELETE FROM principals WHERE id = ?", (principal_id,))
                return "deleted", None
            meta = self._parse_principal_meta(row["meta_json"])
            meta["deleted"] = True
            meta["commands"] = []
            conn.execute(
                "DELETE FROM room_members WHERE principal_id = ? AND room_id IN (SELECT id FROM rooms WHERE kind = 'group')",
                (principal_id,),
            )
            conn.execute(
                "UPDATE principals SET enabled = 0, token_hash = NULL, meta_json = ? WHERE id = ?",
                (json.dumps(meta, ensure_ascii=False), principal_id),
            )
            updated = conn.execute("SELECT * FROM principals WHERE id = ?", (principal_id,)).fetchone()
            return "archived", updated

    def create_agent_principal(
        self,
        *,
        principal_id: str,
        display_name: str,
        token_hash: str,
        avatar_asset_id: str | None = None,
        avatar_emoji: str | None = None,
        description: str | None = None,
        meta_json: str | None = None,
        enabled: bool = True,
    ) -> tuple[sqlite3.Row, sqlite3.Row]:
        """Atomically create an agent principal and its 1v1 DM room with owner."""
        ts = now_ms()
        dm_key = make_dm_key("owner", principal_id)
        room_id = new_id("rm")
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO principals (
                    id, kind, display_name, avatar_asset_id, avatar_emoji,
                    token_hash, description, enabled, meta_json, created_at
                )
                VALUES (?, 'agent', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    principal_id,
                    display_name,
                    avatar_asset_id,
                    avatar_emoji,
                    token_hash,
                    description,
                    1 if enabled else 0,
                    meta_json,
                    ts,
                ),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO rooms (id, kind, dm_key, peer_id, name, trigger_mode, max_bot_hops, hop_count, pinned, last_seq, created_at)
                VALUES (?, 'dm', ?, ?, NULL, 'mention_only', 5, 0, 0, 0, ?)
                """,
                (room_id, dm_key, principal_id, ts),
            )
            principal_row = conn.execute(
                "SELECT * FROM principals WHERE id = ?",
                (principal_id,),
            ).fetchone()
            room_row = conn.execute(
                "SELECT * FROM rooms WHERE dm_key = ?",
                (dm_key,),
            ).fetchone()
            assert principal_row is not None and room_row is not None
            for mid in ("owner", principal_id):
                role = "owner" if mid == "owner" else "member"
                conn.execute(
                    """
                    INSERT OR IGNORE INTO room_members (room_id, principal_id, role, joined_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (str(room_row["id"]), mid, role, ts),
                )
            return principal_row, room_row

    def update_principal(self, principal_id: str, updates: dict[str, Any]) -> sqlite3.Row | None:
        allowed = {
            "display_name",
            "avatar_asset_id",
            "avatar_emoji",
            "description",
            "enabled",
            "meta_json",
            "status_preset",
            "status_emoji",
            "status_text",
            "status_expires_at",
            "status_updated_at",
        }
        filtered = {k: v for k, v in updates.items() if k in allowed}
        if not filtered:
            return self.get_principal(principal_id)

        assignments = ", ".join(f"{col} = ?" for col in filtered)
        params = tuple(filtered.values()) + (principal_id,)
        with self.write_tx() as conn:
            cur = conn.execute(f"UPDATE principals SET {assignments} WHERE id = ?", params)
            if cur.rowcount == 0:
                return None
            return conn.execute("SELECT * FROM principals WHERE id = ?", (principal_id,)).fetchone()

    def clear_principal_status(
        self,
        principal_id: str,
        *,
        only_if_expired_at: int | None = None,
    ) -> sqlite3.Row | None:
        """Clear a principal's custom status fields atomically.

        When `only_if_expired_at` is provided, clears only if the stored
        `status_expires_at` matches that timestamp and is still expired, avoiding
        races with a newer status update.
        """
        with self.write_tx() as conn:
            if only_if_expired_at is not None:
                cur = conn.execute(
                    """
                    UPDATE principals
                    SET status_preset = NULL,
                        status_emoji = NULL,
                        status_text = NULL,
                        status_expires_at = NULL,
                        status_updated_at = ?
                    WHERE id = ? AND status_expires_at = ?
                    """,
                    (now_ms(), principal_id, int(only_if_expired_at)),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE principals
                    SET status_preset = NULL,
                        status_emoji = NULL,
                        status_text = NULL,
                        status_expires_at = NULL,
                        status_updated_at = ?
                    WHERE id = ?
                    """,
                    (now_ms(), principal_id),
                )
            if cur.rowcount == 0:
                return None
            return conn.execute("SELECT * FROM principals WHERE id = ?", (principal_id,)).fetchone()

    def set_principal_token_hash(self, principal_id: str, token_hash: str) -> sqlite3.Row | None:
        with self.write_tx() as conn:
            cur = conn.execute(
                "UPDATE principals SET token_hash = ? WHERE id = ? AND kind = 'agent'",
                (token_hash, principal_id),
            )
            if cur.rowcount == 0:
                return None
            return conn.execute("SELECT * FROM principals WHERE id = ?", (principal_id,)).fetchone()

    def get_agent_by_token_hash(self, token_hash: str) -> sqlite3.Row | None:
        return self.query_one(
            "SELECT * FROM principals WHERE kind = 'agent' AND enabled = 1 AND token_hash = ?",
            (token_hash,),
        )

    def create_pairing_code(self, code_hash: str, expires_at: int) -> None:
        ts = now_ms()
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO pairing_codes (code_hash, expires_at, used_at, created_at)
                VALUES (?, ?, NULL, ?)
                """,
                (code_hash, expires_at, ts),
            )

    def consume_pairing_code_and_create_device(
        self,
        code_hash: str,
        *,
        device_id: str,
        device_name: str,
        token_hash: str,
        principal_id: str = "owner",
    ) -> sqlite3.Row:
        """Atomically consume a one-time pairing code and register a device.

        Raises ValueError with code 'invalid_code', 'code_used', or 'code_expired'.
        """
        ts = now_ms()
        with self.write_tx() as conn:
            row = conn.execute(
                "SELECT * FROM pairing_codes WHERE code_hash = ?",
                (code_hash,),
            ).fetchone()
            if row is None:
                raise ValueError("invalid_code")
            if row["used_at"] is not None:
                raise ValueError("code_used")
            if int(row["expires_at"]) <= ts:
                raise ValueError("code_expired")

            conn.execute(
                "UPDATE pairing_codes SET used_at = ? WHERE code_hash = ?",
                (ts, code_hash),
            )
            conn.execute(
                """
                INSERT INTO devices (id, principal_id, device_name, token_hash, last_seen_at, revoked_at, created_at)
                VALUES (?, ?, ?, ?, ?, NULL, ?)
                """,
                (device_id, principal_id, device_name, token_hash, ts, ts),
            )
            device_row = conn.execute(
                "SELECT * FROM devices WHERE id = ?",
                (device_id,),
            ).fetchone()
            assert device_row is not None
            return device_row

    def get_active_device_by_token_hash(self, token_hash: str) -> sqlite3.Row | None:
        return self.query_one(
            """
            SELECT
                d.id AS device_id,
                d.principal_id AS principal_id,
                d.device_name AS device_name,
                d.last_seen_at AS last_seen_at,
                d.token_hash AS token_hash,
                p.kind AS principal_kind,
                p.display_name AS display_name,
                p.enabled AS enabled
            FROM devices d
            JOIN principals p ON p.id = d.principal_id
            WHERE d.token_hash = ? AND d.revoked_at IS NULL AND p.enabled = 1
            """,
            (token_hash,),
        )

    def touch_device_last_seen(self, device_id: str, ts: int | None = None) -> None:
        value = ts if ts is not None else now_ms()
        with self.write_tx() as conn:
            conn.execute(
                "UPDATE devices SET last_seen_at = ? WHERE id = ? AND revoked_at IS NULL",
                (value, device_id),
            )

    def list_devices(self, principal_id: str = "owner") -> list[sqlite3.Row]:
        return self.query_all(
            """
            SELECT id, principal_id, device_name, last_seen_at, revoked_at, created_at
            FROM devices
            WHERE principal_id = ?
            ORDER BY created_at DESC, id ASC
            """,
            (principal_id,),
        )

    def revoke_device(self, device_id: str, *, principal_id: str = "owner") -> sqlite3.Row | None:
        ts = now_ms()
        with self.write_tx() as conn:
            cur = conn.execute(
                """
                UPDATE devices
                SET revoked_at = ?
                WHERE id = ? AND principal_id = ? AND revoked_at IS NULL
                """,
                (ts, device_id, principal_id),
            )
            if cur.rowcount == 0:
                return None
            return conn.execute(
                """
                SELECT id, principal_id, device_name, last_seen_at, revoked_at, created_at
                FROM devices
                WHERE id = ?
                """,
                (device_id,),
            ).fetchone()

    def get_room(self, room_id: str) -> sqlite3.Row | None:
        return self.query_one("SELECT * FROM rooms WHERE id = ?", (room_id,))

    def get_room_member_ids(self, room_id: str) -> list[str]:
        """Return ordered principal IDs belonging to the given room."""
        rows = self.query_all(
            """
            SELECT principal_id FROM room_members
            WHERE room_id = ?
            ORDER BY CASE role WHEN 'owner' THEN 0 ELSE 1 END, joined_at ASC, principal_id ASC
            """,
            (room_id,),
        )
        if rows:
            return [str(r["principal_id"]) for r in rows]
        room = self.get_room(room_id)
        if room is not None and str(room["kind"]) == "dm":
            return list(room_members(room))
        return []

    def get_room_member_rows(self, room_id: str) -> list[sqlite3.Row]:
        """Return full principal rows (plus membership role/joined_at) for a room."""
        rows = self.query_all(
            """
            SELECT p.*, rm.role AS member_role, rm.joined_at AS member_joined_at
            FROM room_members rm
            JOIN principals p ON p.id = rm.principal_id
            WHERE rm.room_id = ?
            ORDER BY CASE rm.role WHEN 'owner' THEN 0 ELSE 1 END, rm.joined_at ASC, p.id ASC
            """,
            (room_id,),
        )
        return rows

    def is_principal_in_room(self, room_id: str, principal_id: str) -> bool:
        """Check membership using room_members table (with DM fallback)."""
        hit = self.query_one(
            "SELECT 1 FROM room_members WHERE room_id = ? AND principal_id = ? LIMIT 1",
            (room_id, principal_id),
        )
        if hit is not None:
            return True
        room = self.get_room(room_id)
        if room is not None and str(room["kind"]) == "dm":
            return is_room_member(room, principal_id)
        return False

    def create_group_room(
        self,
        *,
        name: str,
        member_ids: Sequence[str] = (),
        creator_id: str = "owner",
        trigger_mode: str = "mention_only",
        max_bot_hops: int = 5,
    ) -> sqlite3.Row:
        """Atomically create a group room and populate room_members."""
        if trigger_mode not in {"mention_only", "free_chat"}:
            raise ValueError("invalid_trigger_mode")
        hops = int(max_bot_hops)
        if hops < 1 or hops > 20:
            raise ValueError("invalid_max_bot_hops")
        clean_name = name.strip()
        if not clean_name or len(clean_name) > 64:
            raise ValueError("invalid_room_name")

        ts = now_ms()
        room_id = new_id("rm")
        ordered_members: list[str] = []
        seen: set[str] = set()
        for mid in (creator_id, *member_ids):
            s = str(mid).strip()
            if s and s not in seen:
                seen.add(s)
                ordered_members.append(s)

        with self.write_tx() as conn:
            for mid in ordered_members:
                p_row = conn.execute("SELECT id, kind FROM principals WHERE id = ?", (mid,)).fetchone()
                if p_row is None or str(p_row["kind"]) == "system":
                    raise ValueError(f"principal_not_found: {mid}")
            conn.execute(
                """
                INSERT INTO rooms (
                    id, kind, dm_key, peer_id, name, trigger_mode,
                    max_bot_hops, hop_count, hop_root_msg_id, pinned, last_seq, created_at
                )
                VALUES (?, 'group', NULL, '', ?, ?, ?, 0, NULL, 0, 0, ?)
                """,
                (room_id, clean_name, trigger_mode, hops, ts),
            )
            for mid in ordered_members:
                role = "owner" if mid == creator_id else "member"
                conn.execute(
                    """
                    INSERT OR IGNORE INTO room_members (room_id, principal_id, role, joined_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (room_id, mid, role, ts),
                )
            row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
            assert row is not None
            return row

    def update_room(self, room_id: str, updates: dict[str, Any]) -> sqlite3.Row | None:
        allowed = {"name", "trigger_mode", "max_bot_hops", "pinned", "hop_count", "hop_root_msg_id"}
        filtered = {k: v for k, v in updates.items() if k in allowed}
        if not filtered:
            return self.get_room(room_id)
        assignments = ", ".join(f"{col} = ?" for col in filtered)
        params = tuple(filtered.values()) + (room_id,)
        with self.write_tx() as conn:
            cur = conn.execute(f"UPDATE rooms SET {assignments} WHERE id = ?", params)
            if cur.rowcount == 0:
                return None
            return conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()

    def add_room_member(self, room_id: str, principal_id: str, *, role: str = "member") -> bool:
        """Add a principal to a group room. Returns True if newly added."""
        ts = now_ms()
        with self.write_tx() as conn:
            room = conn.execute("SELECT kind FROM rooms WHERE id = ?", (room_id,)).fetchone()
            if room is None:
                raise LookupError("room_not_found")
            if str(room["kind"]) != "group":
                raise ValueError("not_a_group_room")
            p_row = conn.execute("SELECT id, kind FROM principals WHERE id = ?", (principal_id,)).fetchone()
            if p_row is None or str(p_row["kind"]) == "system":
                raise ValueError("principal_not_found")
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO room_members (room_id, principal_id, role, joined_at)
                VALUES (?, ?, ?, ?)
                """,
                (room_id, principal_id, role, ts),
            )
            return cur.rowcount > 0

    def remove_room_member(self, room_id: str, principal_id: str) -> bool:
        """Remove a principal from a group room. Returns True if removed."""
        with self.write_tx() as conn:
            room = conn.execute("SELECT kind FROM rooms WHERE id = ?", (room_id,)).fetchone()
            if room is None:
                raise LookupError("room_not_found")
            if str(room["kind"]) != "group":
                raise ValueError("not_a_group_room")
            if principal_id == "owner":
                raise ValueError("cannot_remove_owner")
            cur = conn.execute(
                "DELETE FROM room_members WHERE room_id = ? AND principal_id = ?",
                (room_id, principal_id),
            )
            return cur.rowcount > 0

    def list_rooms_for_principal(self, principal_id: str) -> list[dict[str, Any]]:
        """List DM and group rooms accessible to principal_id with last message and unread count."""
        rows = self.query_all(
            """
            SELECT
                r.*,
                COALESCE(rc.last_read_seq, 0) AS last_read_seq,
                m.id AS last_msg_id,
                m.seq AS last_msg_seq,
                m.sender_id AS last_msg_sender_id,
                m.sender_kind AS last_msg_sender_kind,
                m.parts_json AS last_msg_parts_json,
                m.retracted AS last_msg_retracted,
                m.created_at AS last_msg_created_at
            FROM rooms r
            LEFT JOIN read_cursors rc
                ON rc.room_id = r.id AND rc.principal_id = ?
            LEFT JOIN messages m
                ON m.room_id = r.id AND m.seq = r.last_seq AND r.last_seq > 0
            ORDER BY r.pinned DESC, COALESCE(m.created_at, r.created_at) DESC, r.id ASC
            """,
            (principal_id,),
        )
        member_rows = self.query_all(
            """
            SELECT room_id, principal_id
            FROM room_members
            ORDER BY CASE role WHEN 'owner' THEN 0 ELSE 1 END, joined_at ASC, principal_id ASC
            """
        )
        members_by_room: dict[str, list[str]] = {}
        for mr in member_rows:
            members_by_room.setdefault(str(mr["room_id"]), []).append(str(mr["principal_id"]))

        deleted_ids = {
            str(r["id"])
            for r in self.query_all("SELECT id, meta_json FROM principals WHERE meta_json IS NOT NULL")
            if self._is_deleted_meta(self._parse_principal_meta(r["meta_json"]))
        }
        result: list[dict[str, Any]] = []
        for row in rows:
            room_id = str(row["id"])
            kind = str(row["kind"])
            mids = members_by_room.get(room_id)
            if not mids and kind == "dm":
                mids = list(room_members(row))
            mids = mids or []
            if principal_id not in mids:
                continue
            other_id = next((m for m in mids if m != principal_id), str(row["peer_id"]))
            if kind == "dm" and other_id in deleted_ids:
                continue
            last_seq = int(row["last_seq"])
            last_read_seq = int(row["last_read_seq"])
            result.append(
                {
                    "row": row,
                    "peer_id": other_id if kind == "dm" else "",
                    "member_ids": mids,
                    "last_seq": last_seq,
                    "last_read_seq": last_read_seq,
                    "unread_count": max(0, last_seq - last_read_seq),
                }
            )
        return result

    def can_access_asset(self, asset_row: sqlite3.Row, principal_id: str) -> bool:
        """Check whether principal_id is allowed to access the given asset."""
        if principal_id == "owner":
            return True
        if str(asset_row["uploaded_by"]) == principal_id:
            return True
        asset_id = str(asset_row["id"])
        # Any authenticated principal may load a principal's avatar image.
        avatar_hit = self.query_one(
            "SELECT 1 FROM principals WHERE avatar_asset_id = ? LIMIT 1",
            (asset_id,),
        )
        if avatar_hit is not None:
            return True
        # Any authenticated principal may view images attached to active moments.
        moment_hit = self.query_one(
            "SELECT 1 FROM moments WHERE deleted_at IS NULL AND images_json LIKE ? LIMIT 1",
            (f'%"{asset_id}"%',),
        )
        if moment_hit is not None:
            return True
        # Check lightweight message_assets join table against room_members.
        hit = self.query_one(
            """
            SELECT 1
            FROM message_assets ma
            JOIN room_members rm ON rm.room_id = ma.room_id
            WHERE ma.asset_id = ? AND rm.principal_id = ?
            LIMIT 1
            """,
            (asset_id, principal_id),
        )
        if hit is not None:
            return True
        # Legacy DM fallback if room_members row is absent.
        room_rows = self.query_all(
            """
            SELECT r.kind, r.dm_key, r.peer_id
            FROM message_assets ma
            JOIN rooms r ON r.id = ma.room_id
            WHERE ma.asset_id = ? AND r.kind = 'dm'
            """,
            (asset_id,),
        )
        return any(is_room_member(r, principal_id) for r in room_rows)

    def get_message(self, message_id: str) -> sqlite3.Row | None:
        return self.query_one("SELECT * FROM messages WHERE id = ?", (message_id,))

    def get_messages_by_ids(self, room_id: str, message_ids: Sequence[str]) -> dict[str, sqlite3.Row]:
        unique_ids = list(dict.fromkeys(mid for mid in message_ids if mid))
        if not unique_ids:
            return {}
        placeholders = ",".join("?" for _ in unique_ids)
        rows = self.query_all(
            f"SELECT * FROM messages WHERE room_id = ? AND id IN ({placeholders})",
            (room_id, *unique_ids),
        )
        return {str(row["id"]): row for row in rows}

    def list_messages(
        self,
        room_id: str,
        *,
        before_seq: int | None = None,
        after_seq: int | None = None,
        limit: int = 50,
    ) -> list[sqlite3.Row]:
        clamped_limit = max(1, min(200, int(limit)))
        if after_seq is not None and before_seq is not None:
            return self.query_all(
                """
                SELECT * FROM messages
                WHERE room_id = ? AND seq > ? AND seq < ?
                ORDER BY seq ASC
                LIMIT ?
                """,
                (room_id, after_seq, before_seq, clamped_limit),
            )
        if after_seq is not None:
            return self.query_all(
                """
                SELECT * FROM messages
                WHERE room_id = ? AND seq > ?
                ORDER BY seq ASC
                LIMIT ?
                """,
                (room_id, after_seq, clamped_limit),
            )
        if before_seq is not None:
            rows = self.query_all(
                """
                SELECT * FROM messages
                WHERE room_id = ? AND seq < ?
                ORDER BY seq DESC
                LIMIT ?
                """,
                (room_id, before_seq, clamped_limit),
            )
            rows.reverse()
            return rows
        rows = self.query_all(
            """
            SELECT * FROM messages
            WHERE room_id = ?
            ORDER BY seq DESC
            LIMIT ?
            """,
            (room_id, clamped_limit),
        )
        rows.reverse()
        return rows

    def advance_read_cursor(self, room_id: str, principal_id: str, last_read_seq: int) -> tuple[int, bool]:
        """Advance read cursor monotonically up to room.last_seq. Returns (effective_seq, changed)."""
        ts = now_ms()
        with self.write_tx() as conn:
            room_row = conn.execute("SELECT last_seq FROM rooms WHERE id = ?", (room_id,)).fetchone()
            if room_row is None:
                raise LookupError(f"Room not found: {room_id}")
            target_seq = max(0, min(int(last_read_seq), int(room_row["last_seq"])))

            existing = conn.execute(
                "SELECT last_read_seq FROM read_cursors WHERE room_id = ? AND principal_id = ?",
                (room_id, principal_id),
            ).fetchone()
            prev_seq = int(existing["last_read_seq"]) if existing is not None else 0
            new_seq = max(prev_seq, target_seq)

            if existing is None or new_seq > prev_seq:
                conn.execute(
                    """
                    INSERT INTO read_cursors (room_id, principal_id, last_read_seq, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(room_id, principal_id) DO UPDATE SET
                        last_read_seq = MAX(read_cursors.last_read_seq, excluded.last_read_seq),
                        updated_at = excluded.updated_at
                    """,
                    (room_id, principal_id, new_seq, ts),
                )
                return new_seq, (existing is None or new_seq != prev_seq)
            return prev_seq, False

    def create_handoff(
        self,
        *,
        room_id: str,
        room_kind: str,
        target_principal_id: str,
        from_seq: int,
        to_seq: int,
        reason: str = "new_command",
    ) -> sqlite3.Row:
        """Create a pending session handoff ticket for an agent."""
        handoff_id = new_id("hof")
        ts = now_ms()
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO session_handoffs (
                    id, room_id, room_kind, target_principal_id,
                    from_seq, to_seq, reason, status, created_at, acked_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, NULL)
                """,
                (handoff_id, room_id, room_kind, target_principal_id, from_seq, to_seq, reason, ts),
            )
            row = conn.execute(
                "SELECT * FROM session_handoffs WHERE id = ?",
                (handoff_id,),
            ).fetchone()
            assert row is not None
            return row

    def create_handoff_for_new_command(
        self,
        *,
        room_id: str,
        target_principal_id: str,
        before_seq: int,
        reason: str = "new_command",
    ) -> sqlite3.Row | None:
        """Atomically create a non-overlapping handoff covering up to `before_seq`.

        Computes `from_seq` as the previous handoff's `to_seq + 1` (or `1` if none).
        Returns `None` when there are no messages in the interval (`before_seq < from_seq`).
        """
        ts = now_ms()
        with self.write_tx() as conn:
            room_row = conn.execute("SELECT kind FROM rooms WHERE id = ?", (room_id,)).fetchone()
            if room_row is None:
                return None
            prev = conn.execute(
                """
                SELECT MAX(to_seq) AS max_to
                FROM session_handoffs
                WHERE room_id = ? AND target_principal_id = ?
                """,
                (room_id, target_principal_id),
            ).fetchone()
            from_seq = int(prev["max_to"]) + 1 if prev is not None and prev["max_to"] is not None else 1
            to_seq = int(before_seq)
            if to_seq < from_seq:
                return None

            handoff_id = new_id("hof")
            conn.execute(
                """
                INSERT INTO session_handoffs (
                    id, room_id, room_kind, target_principal_id,
                    from_seq, to_seq, reason, status, created_at, acked_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, NULL)
                """,
                (handoff_id, room_id, str(room_row["kind"]), target_principal_id, from_seq, to_seq, reason, ts),
            )
            row = conn.execute(
                "SELECT * FROM session_handoffs WHERE id = ?",
                (handoff_id,),
            ).fetchone()
            assert row is not None
            return row

    def list_handoffs(
        self,
        target_principal_id: str | None = None,
        status: str | None = "pending",
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if target_principal_id is not None:
            clauses.append("target_principal_id = ?")
            params.append(target_principal_id)
        if status is not None and status != "all":
            clauses.append("status = ?")
            params.append(status)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return self.query_all(
            f"SELECT * FROM session_handoffs {where_sql} ORDER BY created_at ASC, id ASC",
            tuple(params),
        )

    def ack_handoff(self, handoff_id: str, principal_id: str) -> sqlite3.Row | None:
        """Idempotently acknowledge a handoff ticket.

        Raises PermissionError if principal_id is neither the target agent nor owner.
        Returns None when the handoff does not exist.
        """
        ts = now_ms()
        with self.write_tx() as conn:
            row = conn.execute(
                "SELECT * FROM session_handoffs WHERE id = ?",
                (handoff_id,),
            ).fetchone()
            if row is None:
                return None
            if principal_id != "owner" and str(row["target_principal_id"]) != principal_id:
                raise PermissionError("forbidden")
            if row["status"] != "acked":
                conn.execute(
                    "UPDATE session_handoffs SET status = 'acked', acked_at = ? WHERE id = ?",
                    (ts, handoff_id),
                )
                row = conn.execute(
                    "SELECT * FROM session_handoffs WHERE id = ?",
                    (handoff_id,),
                ).fetchone()
                assert row is not None
            return row

    def insert_asset(
        self,
        *,
        asset_id: str,
        sha256: str,
        storage_relpath: str,
        original_name: str,
        mime_type: str,
        size_bytes: int,
        uploaded_by: str,
        width: int | None = None,
        height: int | None = None,
        duration_ms: int | None = None,
    ) -> sqlite3.Row:
        ts = now_ms()
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO assets (
                    id, sha256, storage_relpath, original_name, mime_type,
                    size_bytes, width, height, duration_ms, uploaded_by, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    asset_id,
                    sha256,
                    storage_relpath,
                    original_name,
                    mime_type,
                    size_bytes,
                    width,
                    height,
                    duration_ms,
                    uploaded_by,
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM assets WHERE id = ?",
                (asset_id,),
            ).fetchone()
            assert row is not None
            return row

    def get_asset(self, asset_id: str) -> sqlite3.Row | None:
        return self.query_one("SELECT * FROM assets WHERE id = ?", (asset_id,))

    def insert_message(
        self,
        *,
        room_id: str,
        sender_id: str,
        sender_kind: str,
        parts: list[dict[str, Any]],
        reply_to_id: str | None = None,
        client_msg_id: str | None = None,
        asset_ids: Sequence[str] = (),
        bot_hop: int = 0,
    ) -> tuple[sqlite3.Row, bool]:
        """Atomically insert a message, bump rooms.last_seq, and advance sender read cursor.

        Returns `(row, created)`. When `client_msg_id` matches an existing message from
        the same sender in the same room, returns `(existing_row, False)` without
        incrementing `rooms.last_seq`.
        """
        parts_json = json.dumps(parts, ensure_ascii=False)
        ts = now_ms()
        with self.write_tx() as conn:
            if client_msg_id is not None:
                existing = conn.execute(
                    """
                    SELECT * FROM messages
                    WHERE sender_id = ? AND room_id = ? AND client_msg_id = ?
                    """,
                    (sender_id, room_id, client_msg_id),
                ).fetchone()
                if existing is not None:
                    return existing, False

            if reply_to_id is not None:
                target = conn.execute(
                    "SELECT id FROM messages WHERE id = ? AND room_id = ?",
                    (reply_to_id, room_id),
                ).fetchone()
                if target is None:
                    raise ValueError("reply_to_id does not exist in the specified room")

            seq_row = conn.execute(
                "UPDATE rooms SET last_seq = last_seq + 1 WHERE id = ? RETURNING last_seq",
                (room_id,),
            ).fetchone()
            if seq_row is None:
                raise LookupError(f"Room not found: {room_id}")
            seq = int(seq_row["last_seq"])

            msg_id = new_id("msg")
            conn.execute(
                """
                INSERT INTO messages (
                    id, room_id, seq, sender_id, sender_kind, parts_json,
                    reply_to_id, client_msg_id, version, retracted, bot_hop, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?, ?)
                """,
                (
                    msg_id,
                    room_id,
                    seq,
                    sender_id,
                    sender_kind,
                    parts_json,
                    reply_to_id,
                    client_msg_id,
                    int(bot_hop),
                    ts,
                    ts,
                ),
            )
            for asset_id in dict.fromkeys(asset_ids):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO message_assets (asset_id, room_id, message_id)
                    VALUES (?, ?, ?)
                    """,
                    (asset_id, room_id, msg_id),
                )
            conn.execute(
                """
                INSERT INTO read_cursors (room_id, principal_id, last_read_seq, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(room_id, principal_id) DO UPDATE SET
                    last_read_seq = MAX(read_cursors.last_read_seq, excluded.last_read_seq),
                    updated_at = excluded.updated_at
                """,
                (room_id, sender_id, seq, ts),
            )
            self._sync_fts_row_in_tx(
                conn,
                msg_id=msg_id,
                room_id=room_id,
                seq=seq,
                parts_json=parts_json,
                retracted=False,
            )
            row = conn.execute(
                "SELECT * FROM messages WHERE id = ?",
                (msg_id,),
            ).fetchone()
            assert row is not None
            return row, True

    def insert_message_with_dispatch(
        self,
        *,
        room_id: str,
        sender_id: str,
        sender_kind: str,
        parts: list[dict[str, Any]],
        reply_to_id: str | None = None,
        client_msg_id: str | None = None,
        asset_ids: Sequence[str] = (),
        mentioned_targets: Sequence[str] = (),
        command_name: str | None = None,
    ) -> dict[str, Any]:
        """Atomically insert a message, compute dispatch_targets, and enforce server-side group hop brake.

        Never trusts client-supplied hop counts. All hop accounting happens inside BEGIN IMMEDIATE.
        """
        parts_json = json.dumps(parts, ensure_ascii=False)
        ts = now_ms()
        with self.write_tx() as conn:
            if client_msg_id is not None:
                existing = conn.execute(
                    """
                    SELECT * FROM messages
                    WHERE sender_id = ? AND room_id = ? AND client_msg_id = ?
                    """,
                    (sender_id, room_id, client_msg_id),
                ).fetchone()
                if existing is not None:
                    return {
                        "row": existing,
                        "created": False,
                        "dispatch_targets": [],
                        "extra_notices": [],
                        "member_ids": [],
                        "room_row": conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone(),
                        "brake_triggered": False,
                    }

            if reply_to_id is not None:
                target = conn.execute(
                    "SELECT id FROM messages WHERE id = ? AND room_id = ?",
                    (reply_to_id, room_id),
                ).fetchone()
                if target is None:
                    raise ValueError("reply_to_id does not exist in the specified room")

            room_row = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
            if room_row is None:
                raise LookupError(f"Room not found: {room_id}")

            room_kind = str(room_row["kind"])
            trigger_mode = str(room_row["trigger_mode"] or "mention_only")
            max_bot_hops = max(1, int(room_row["max_bot_hops"] if room_row["max_bot_hops"] is not None else 5))
            prev_hop = max(0, int(room_row["hop_count"] or 0))

            m_rows = conn.execute(
                """
                SELECT rm.principal_id, p.kind, p.enabled, p.meta_json
                FROM room_members rm
                JOIN principals p ON p.id = rm.principal_id
                WHERE rm.room_id = ?
                ORDER BY CASE rm.role WHEN 'owner' THEN 0 ELSE 1 END, rm.joined_at ASC, rm.principal_id ASC
                """,
                (room_id,),
            ).fetchall()
            agent_meta_by_id: dict[str, dict[str, Any]] = {}
            if m_rows:
                member_ids = [str(r["principal_id"]) for r in m_rows]
                enabled_agents = []
                for r in m_rows:
                    if str(r["kind"]) != "agent" or int(r["enabled"]) != 1:
                        continue
                    meta_obj = self._parse_principal_meta(r["meta_json"])
                    if self._is_deleted_meta(meta_obj):
                        continue
                    aid = str(r["principal_id"])
                    enabled_agents.append(aid)
                    agent_meta_by_id[aid] = meta_obj
            elif room_kind == "dm":
                member_ids = list(room_members(room_row))
                enabled_agents = []
                for mid in member_ids:
                    prow = conn.execute("SELECT kind, enabled, meta_json FROM principals WHERE id = ?", (mid,)).fetchone()
                    if prow is not None and str(prow["kind"]) == "agent" and int(prow["enabled"]) == 1:
                        meta_obj = self._parse_principal_meta(prow["meta_json"])
                        if not self._is_deleted_meta(meta_obj):
                            enabled_agents.append(mid)
                            agent_meta_by_id[mid] = meta_obj
            else:
                member_ids = []
                enabled_agents = []

            sender_prow = conn.execute("SELECT meta_json FROM principals WHERE id = ?", (sender_id,)).fetchone()
            sender_is_bot = (
                sender_kind == "agent"
                and sender_prow is not None
                and self._is_bot_meta(self._parse_principal_meta(sender_prow["meta_json"]))
            )
            ai_agents = [aid for aid in enabled_agents if not self._is_bot_meta(agent_meta_by_id.get(aid, {}))]
            cmd_key = (command_name or "").strip().lower()
            cmd_handlers = (
                [
                    aid
                    for aid in enabled_agents
                    if aid != sender_id and cmd_key in self._principal_command_names(agent_meta_by_id.get(aid, {}))
                ]
                if cmd_key
                else []
            )

            enabled_agent_set = set(enabled_agents)
            has_all_mention = any(str(t) == "all" for t in mentioned_targets)
            explicit_agents: list[str] = []
            seen_exp: set[str] = set()
            if has_all_mention:
                for aid in ai_agents:
                    if aid != sender_id and aid not in seen_exp:
                        seen_exp.add(aid)
                        explicit_agents.append(aid)
            for t in mentioned_targets:
                ts_id = str(t)
                if ts_id in enabled_agent_set and ts_id != sender_id and ts_id not in seen_exp:
                    seen_exp.add(ts_id)
                    explicit_agents.append(ts_id)

            dispatch_targets: list[str] = []
            msg_bot_hop = 0
            new_hop = prev_hop
            new_hop_root = room_row["hop_root_msg_id"]
            brake_triggered = False

            msg_id = new_id("msg")
            if room_kind == "group":
                if sender_kind == "system":
                    dispatch_targets = []
                    msg_bot_hop = 0
                elif sender_kind == "human":
                    # Human message always resets group hop counter.
                    new_hop = 0
                    new_hop_root = msg_id
                    msg_bot_hop = 0
                    if cmd_key in {"new", "stop"}:
                        dispatch_targets = explicit_agents if explicit_agents else [
                            aid for aid in ai_agents if aid != sender_id
                        ]
                    elif cmd_handlers:
                        explicit_handlers = [aid for aid in explicit_agents if aid in cmd_handlers]
                        dispatch_targets = explicit_handlers if explicit_handlers else cmd_handlers
                    elif trigger_mode == "free_chat":
                        # Script bots stay silent on ordinary free-chat chatter unless @mentioned or command-matched.
                        free_targets = [aid for aid in ai_agents if aid != sender_id]
                        for aid in explicit_agents:
                            if aid not in free_targets:
                                free_targets.append(aid)
                        dispatch_targets = free_targets
                    else:
                        dispatch_targets = explicit_agents
                elif sender_kind == "agent":
                    bot_cmd_targets: list[str] = []
                    if sender_is_bot:
                        # Script bots do NOT wake AI teammates in free_chat unless explicitly @mentioned.
                        candidate_targets = explicit_agents
                    elif cmd_handlers:
                        explicit_handlers = [aid for aid in explicit_agents if aid in cmd_handlers]
                        selected_handlers = explicit_handlers if explicit_handlers else cmd_handlers
                        bot_cmd_targets = [
                            aid for aid in selected_handlers if self._is_bot_meta(agent_meta_by_id.get(aid, {}))
                        ]
                        candidate_targets = [
                            aid for aid in selected_handlers if not self._is_bot_meta(agent_meta_by_id.get(aid, {}))
                        ]
                    elif trigger_mode == "free_chat":
                        candidate_targets = [aid for aid in ai_agents if aid != sender_id]
                        for aid in explicit_agents:
                            if aid not in candidate_targets:
                                candidate_targets.append(aid)
                    else:
                        candidate_targets = explicit_agents

                    if candidate_targets:
                        if prev_hop >= max_bot_hops:
                            msg_bot_hop = prev_hop
                            dispatch_targets = []
                        else:
                            new_hop = prev_hop + 1
                            msg_bot_hop = new_hop
                            if new_hop >= max_bot_hops:
                                dispatch_targets = []
                                brake_triggered = True
                            else:
                                dispatch_targets = candidate_targets
                    else:
                        msg_bot_hop = prev_hop if bot_cmd_targets else 0
                        dispatch_targets = []

                    # Explicit script-bot /commands must still be dispatched even when AI-to-AI hop brake triggers.
                    if bot_cmd_targets:
                        for bid in bot_cmd_targets:
                            if bid not in dispatch_targets:
                                dispatch_targets.append(bid)
            else:
                # 1v1 DM: human triggers the peer enabled agent; agent/system do not loop.
                if sender_kind == "human":
                    dispatch_targets = [aid for aid in enabled_agents if aid != sender_id]

            seq = int(room_row["last_seq"]) + 1
            if room_kind == "group" and sender_kind in {"human", "agent"}:
                conn.execute(
                    "UPDATE rooms SET last_seq = ?, hop_count = ?, hop_root_msg_id = ? WHERE id = ?",
                    (seq, new_hop, new_hop_root, room_id),
                )
            else:
                conn.execute("UPDATE rooms SET last_seq = ? WHERE id = ?", (seq, room_id))

            conn.execute(
                """
                INSERT INTO messages (
                    id, room_id, seq, sender_id, sender_kind, parts_json,
                    reply_to_id, client_msg_id, version, retracted, bot_hop, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?, ?)
                """,
                (
                    msg_id,
                    room_id,
                    seq,
                    sender_id,
                    sender_kind,
                    parts_json,
                    reply_to_id,
                    client_msg_id,
                    msg_bot_hop,
                    ts,
                    ts,
                ),
            )
            for asset_id in dict.fromkeys(asset_ids):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO message_assets (asset_id, room_id, message_id)
                    VALUES (?, ?, ?)
                    """,
                    (asset_id, room_id, msg_id),
                )
            conn.execute(
                """
                INSERT INTO read_cursors (room_id, principal_id, last_read_seq, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(room_id, principal_id) DO UPDATE SET
                    last_read_seq = MAX(read_cursors.last_read_seq, excluded.last_read_seq),
                    updated_at = excluded.updated_at
                """,
                (room_id, sender_id, seq, ts),
            )
            self._sync_fts_row_in_tx(
                conn,
                msg_id=msg_id,
                room_id=room_id,
                seq=seq,
                parts_json=parts_json,
                retracted=False,
            )

            extra_notices: list[sqlite3.Row] = []

            def _append_notice_in_tx(text: str, level: str = "info") -> None:
                nonlocal seq
                seq += 1
                notice_id = new_id("msg")
                notice_parts_json = json.dumps(
                    [{"type": "notice", "level": level, "text": text}],
                    ensure_ascii=False,
                )
                conn.execute("UPDATE rooms SET last_seq = ? WHERE id = ?", (seq, room_id))
                conn.execute(
                    """
                    INSERT INTO messages (
                        id, room_id, seq, sender_id, sender_kind, parts_json,
                        reply_to_id, client_msg_id, version, retracted, bot_hop, created_at, updated_at
                    )
                    VALUES (?, ?, ?, 'system', 'system', ?, NULL, NULL, 1, 0, 0, ?, ?)
                    """,
                    (notice_id, room_id, seq, notice_parts_json, ts, ts),
                )
                self._sync_fts_row_in_tx(
                    conn,
                    msg_id=notice_id,
                    room_id=room_id,
                    seq=seq,
                    parts_json=notice_parts_json,
                    retracted=False,
                )
                nrow = conn.execute("SELECT * FROM messages WHERE id = ?", (notice_id,)).fetchone()
                if nrow is not None:
                    extra_notices.append(nrow)

            if brake_triggered:
                _append_notice_in_tx(f"── 已连续互动 {max_bot_hops} 轮，先歇会儿喵 ──", level="warning")

            if (
                room_kind == "group"
                and sender_kind == "human"
                and command_name == "new"
                and not explicit_agents
            ):
                _append_notice_in_tx("── 新话题开始 ──", level="info")

            row = conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
            updated_room = conn.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
            assert row is not None and updated_room is not None
            return {
                "row": row,
                "created": True,
                "dispatch_targets": dispatch_targets,
                "explicit_agents": explicit_agents,
                "extra_notices": extra_notices,
                "member_ids": member_ids,
                "room_row": updated_room,
                "brake_triggered": brake_triggered,
            }

    def update_message_parts(
        self,
        message_id: str,
        parts: list[dict[str, Any]],
    ) -> sqlite3.Row | None:
        """Atomically replace message parts_json, increment version, and refresh updated_at."""
        parts_json = json.dumps(parts, ensure_ascii=False)
        ts = now_ms()
        with self.write_tx() as conn:
            cur = conn.execute(
                """
                UPDATE messages
                SET parts_json = ?, version = version + 1, updated_at = ?
                WHERE id = ?
                """,
                (parts_json, ts, message_id),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            if row is not None:
                self._sync_fts_row_in_tx(
                    conn,
                    msg_id=str(row["id"]),
                    room_id=str(row["room_id"]),
                    seq=int(row["seq"]),
                    parts_json=parts_json,
                    retracted=bool(row["retracted"]),
                )
            return row

    def retract_message(
        self,
        room_id: str,
        message_id: str,
        *,
        requester_id: str,
        is_owner: bool = False,
    ) -> tuple[sqlite3.Row | None, bool]:
        """Atomically retract a message (sender or owner only), bump version, and drop from FTS.

        Returns `(row, changed)`. Returns `(None, False)` if message does not exist in room.
        Raises `PermissionError` if caller is neither owner nor sender.
        """
        ts = now_ms()
        with self.write_tx() as conn:
            row = conn.execute(
                "SELECT * FROM messages WHERE id = ? AND room_id = ?",
                (message_id, room_id),
            ).fetchone()
            if row is None:
                return None, False
            if not is_owner and str(row["sender_id"]) != requester_id:
                raise PermissionError("forbidden")
            if bool(row["retracted"]):
                return row, False
            conn.execute(
                """
                UPDATE messages
                SET retracted = 1, version = version + 1, updated_at = ?
                WHERE id = ? AND room_id = ?
                """,
                (ts, message_id, room_id),
            )
            updated = conn.execute(
                "SELECT * FROM messages WHERE id = ?",
                (message_id,),
            ).fetchone()
            assert updated is not None
            self._sync_fts_row_in_tx(
                conn,
                msg_id=message_id,
                room_id=room_id,
                seq=int(updated["seq"]),
                parts_json=str(updated["parts_json"]),
                retracted=True,
            )
            return updated, True

    def search_messages(
        self,
        room_id: str,
        query: str,
        *,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        """Search non-retracted messages in a room using FTS5 trigram with LIKE fallback."""
        q = query.strip()
        if not q:
            return []
        clamped_limit = max(1, min(100, int(limit)))
        q_lower = q.lower()
        rows: list[sqlite3.Row] = []

        use_fts = self.fts_enabled and (
            (self.fts_tokenizer == "trigram" and len(q) >= 3)
            or (self.fts_tokenizer == "unicode61" and q.isascii() and len(q) >= 2)
        )
        if use_fts:
            try:
                fts_rows = self.query_all(
                    """
                    SELECT m.*
                    FROM messages_fts f
                    JOIN messages m ON m.id = f.msg_id
                    WHERE f.room_id = ? AND m.room_id = ? AND m.retracted = 0
                      AND messages_fts MATCH ?
                    ORDER BY m.seq DESC
                    LIMIT ?
                    """,
                    (room_id, room_id, _build_fts_phrase(q), clamped_limit),
                )
                rows = fts_rows
            except sqlite3.OperationalError:
                rows = []

        if not rows:
            # Fallback for short Chinese queries (1-2 chars) or FTS-unavailable environments.
            pattern = f"%{_escape_like(q)}%"
            candidates = self.query_all(
                """
                SELECT * FROM messages
                WHERE room_id = ? AND retracted = 0 AND parts_json LIKE ? ESCAPE '\\'
                ORDER BY seq DESC
                LIMIT ?
                """,
                (room_id, pattern, max(clamped_limit * 5, 200)),
            )
            for row in candidates:
                text = extract_searchable_text(row["parts_json"], retracted=False)
                if q_lower in text.lower():
                    rows.append(row)
                    if len(rows) >= clamped_limit:
                        break

        results: list[dict[str, Any]] = []
        for row in rows:
            text = extract_searchable_text(row["parts_json"], retracted=False)
            if not text:
                continue
            idx = text.lower().find(q_lower)
            if idx >= 0:
                start = max(0, idx - 24)
                end = min(len(text), idx + len(q) + 48)
                snippet = ("…" if start > 0 else "") + text[start:end] + ("…" if end < len(text) else "")
            else:
                snippet = text[:80]
            results.append({"row": row, "snippet": snippet})
        return results

    def create_reminder(
        self,
        *,
        room_id: str,
        creator_id: str,
        text: str,
        trigger_at_ms: int,
        notify_agent: bool = False,
        target_agent_ids: list[str] | None = None,
    ) -> sqlite3.Row:
        reminder_id = new_id("rem")
        ts = now_ms()
        targets_json: str | None = None
        if notify_agent and target_agent_ids:
            deduped = list(dict.fromkeys(str(x).strip() for x in target_agent_ids if str(x).strip()))
            if deduped:
                targets_json = json.dumps(deduped, ensure_ascii=False)
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO reminders (
                    id, room_id, creator_id, text, trigger_at_ms,
                    notify_agent, target_agent_ids_json, status, fired_message_id, created_at, fired_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', NULL, ?, NULL)
                """,
                (
                    reminder_id,
                    room_id,
                    creator_id,
                    text,
                    int(trigger_at_ms),
                    1 if notify_agent else 0,
                    targets_json,
                    ts,
                ),
            )
            row = conn.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,)).fetchone()
            assert row is not None
            return row

    def get_reminder(self, reminder_id: str) -> sqlite3.Row | None:
        return self.query_one("SELECT * FROM reminders WHERE id = ?", (reminder_id,))

    def list_reminders(
        self,
        *,
        room_id: str | None = None,
        status: str = "pending",
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if room_id:
            clauses.append("room_id = ?")
            params.append(room_id)
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return self.query_all(
            f"SELECT * FROM reminders {where_sql} ORDER BY trigger_at_ms ASC, created_at ASC",
            tuple(params),
        )

    def cancel_reminder(
        self,
        reminder_id: str,
        *,
        requester_id: str,
        is_owner: bool = False,
    ) -> sqlite3.Row | None:
        """Cancel a pending reminder. Raises PermissionError or ValueError('reminder_already_fired')."""
        with self.write_tx() as conn:
            row = conn.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,)).fetchone()
            if row is None:
                return None
            if not is_owner and str(row["creator_id"]) != requester_id:
                if not self.is_principal_in_room(str(row["room_id"]), requester_id):
                    raise PermissionError("forbidden")
            if row["status"] == "fired":
                raise ValueError("reminder_already_fired")
            if row["status"] == "cancelled":
                return row
            conn.execute("UPDATE reminders SET status = 'cancelled' WHERE id = ?", (reminder_id,))
            updated = conn.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,)).fetchone()
            assert updated is not None
            return updated

    def claim_due_reminders(self, now_ts: int | None = None) -> list[sqlite3.Row]:
        """Atomically transition due pending reminders to fired and return them."""
        ts = now_ms() if now_ts is None else int(now_ts)
        with self.write_tx() as conn:
            due = conn.execute(
                """
                SELECT * FROM reminders
                WHERE status = 'pending' AND trigger_at_ms <= ?
                ORDER BY trigger_at_ms ASC, created_at ASC
                """,
                (ts,),
            ).fetchall()
            if not due:
                return []
            ids = [str(r["id"]) for r in due]
            placeholders = ",".join("?" for _ in ids)
            conn.execute(
                f"UPDATE reminders SET status = 'fired', fired_at = ? WHERE id IN ({placeholders})",
                (ts, *ids),
            )
            return conn.execute(
                f"SELECT * FROM reminders WHERE id IN ({placeholders}) ORDER BY trigger_at_ms ASC, created_at ASC",
                tuple(ids),
            ).fetchall()

    def set_reminder_fired_message(self, reminder_id: str, message_id: str) -> None:
        with self.write_tx() as conn:
            conn.execute(
                "UPDATE reminders SET fired_message_id = ? WHERE id = ?",
                (message_id, reminder_id),
            )

    def count_agent_knocks_since(self, sender_id: str, since_ms: int) -> int:
        row = self.query_one(
            """
            SELECT COUNT(*) AS cnt FROM messages
            WHERE sender_id = ?
              AND client_msg_id LIKE 'knock_%'
              AND created_at >= ?
            """,
            (sender_id, int(since_ms)),
        )
        return int(row["cnt"]) if row is not None else 0

    def _aggregate_reaction_rows(self, rows: Sequence[sqlite3.Row]) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, dict[str, list[str]]] = {}
        for r in rows:
            mid = str(r["message_id"])
            emoji = str(r["emoji"])
            pid = str(r["principal_id"])
            grouped.setdefault(mid, {}).setdefault(emoji, []).append(pid)
        out: dict[str, list[dict[str, Any]]] = {}
        for mid, emoji_map in grouped.items():
            items = [
                {
                    "emoji": emoji,
                    "count": len(pids),
                    "principal_ids": pids,
                }
                for emoji, pids in sorted(
                    emoji_map.items(),
                    key=lambda kv: (_REACTION_ORDER.get(kv[0], 999), kv[0]),
                )
            ]
            out[mid] = items
        return out

    def get_reactions_for_messages(
        self,
        room_id: str,
        message_ids: Sequence[str],
    ) -> dict[str, list[dict[str, Any]]]:
        """Batch-fetch aggregated reactions for a page of messages in a room."""
        unique_ids = list(dict.fromkeys(str(mid) for mid in message_ids if mid))
        if not unique_ids:
            return {}
        placeholders = ",".join("?" for _ in unique_ids)
        rows = self.query_all(
            f"""
            SELECT message_id, principal_id, emoji, created_at
            FROM message_reactions
            WHERE room_id = ? AND message_id IN ({placeholders})
            ORDER BY created_at ASC, principal_id ASC
            """,
            (room_id, *unique_ids),
        )
        return self._aggregate_reaction_rows(rows)

    def set_message_reaction(
        self,
        room_id: str,
        message_id: str,
        principal_id: str,
        emoji: str,
        *,
        action: str = "toggle",
    ) -> tuple[list[dict[str, Any]] | None, bool, bool]:
        """Atomically toggle/add/remove a reaction without touching rooms.last_seq or hop_count.

        Returns `(reactions, changed, active)`.
        Returns `(None, False, False)` if the message does not exist in `room_id`.
        Raises `ValueError('message_retracted')` when attempting to react to a retracted message.
        """
        if emoji not in _REACTION_ORDER:
            raise ValueError("invalid_reaction_emoji")
        if action not in {"toggle", "add", "remove"}:
            raise ValueError("invalid_reaction_action")
        ts = now_ms()
        with self.write_tx() as conn:
            msg_row = conn.execute(
                "SELECT id, retracted FROM messages WHERE id = ? AND room_id = ?",
                (message_id, room_id),
            ).fetchone()
            if msg_row is None:
                return None, False, False
            if bool(msg_row["retracted"]):
                raise ValueError("message_retracted")

            existing = conn.execute(
                """
                SELECT 1 FROM message_reactions
                WHERE message_id = ? AND principal_id = ? AND emoji = ?
                """,
                (message_id, principal_id, emoji),
            ).fetchone()
            currently_active = existing is not None

            changed = False
            next_active = currently_active
            if action == "toggle":
                if currently_active:
                    conn.execute(
                        "DELETE FROM message_reactions WHERE message_id = ? AND principal_id = ? AND emoji = ?",
                        (message_id, principal_id, emoji),
                    )
                    changed = True
                    next_active = False
                else:
                    conn.execute(
                        """
                        INSERT INTO message_reactions (message_id, room_id, principal_id, emoji, created_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (message_id, room_id, principal_id, emoji, ts),
                    )
                    changed = True
                    next_active = True
            elif action == "add" and not currently_active:
                conn.execute(
                    """
                    INSERT INTO message_reactions (message_id, room_id, principal_id, emoji, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (message_id, room_id, principal_id, emoji, ts),
                )
                changed = True
                next_active = True
            elif action == "remove" and currently_active:
                conn.execute(
                    "DELETE FROM message_reactions WHERE message_id = ? AND principal_id = ? AND emoji = ?",
                    (message_id, principal_id, emoji),
                )
                changed = True
                next_active = False

            rows = conn.execute(
                """
                SELECT message_id, principal_id, emoji, created_at
                FROM message_reactions
                WHERE room_id = ? AND message_id = ?
                ORDER BY created_at ASC, principal_id ASC
                """,
                (room_id, message_id),
            ).fetchall()
            aggregated = self._aggregate_reaction_rows(rows).get(message_id, [])
            return aggregated, changed, next_active

    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self.query_one("SELECT value_json FROM settings WHERE key = ?", (key,))
        if row is None:
            return default
        try:
            return json.loads(row["value_json"])
        except (TypeError, ValueError):
            return default

    def set_settings(self, updates: dict[str, Any]) -> None:
        if not updates:
            return
        ts = now_ms()
        with self.write_tx() as conn:
            for key, value in updates.items():
                conn.execute(
                    """
                    INSERT INTO settings (key, value_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value_json = excluded.value_json,
                        updated_at = excluded.updated_at
                    """,
                    (str(key), json.dumps(value, ensure_ascii=False), ts),
                )

    def add_bookmark(self, principal_id: str, room_id: str, message_id: str) -> tuple[sqlite3.Row, bool]:
        """Idempotently bookmark a non-retracted message in a room. Returns `(row, created)`."""
        ts = now_ms()
        with self.write_tx() as conn:
            msg_row = conn.execute(
                "SELECT id, room_id, parts_json, retracted FROM messages WHERE id = ? AND room_id = ?",
                (message_id, room_id),
            ).fetchone()
            if msg_row is None:
                raise LookupError("message_not_found")
            if bool(msg_row["retracted"]):
                raise ValueError("message_retracted")
            existing = conn.execute(
                "SELECT * FROM bookmarks WHERE principal_id = ? AND message_id = ?",
                (principal_id, message_id),
            ).fetchone()
            if existing is not None:
                return existing, False
            bookmark_id = new_id("bmk")
            category = classify_message_bookmark_category(str(msg_row["parts_json"]))
            conn.execute(
                """
                INSERT INTO bookmarks (id, principal_id, room_id, message_id, category, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (bookmark_id, principal_id, room_id, message_id, category, ts),
            )
            row = conn.execute("SELECT * FROM bookmarks WHERE id = ?", (bookmark_id,)).fetchone()
            assert row is not None
            return row, True

    def remove_bookmark(self, principal_id: str, id_or_message_id: str) -> bool:
        """Delete a bookmark by either bookmark ID or message ID owned by principal_id."""
        with self.write_tx() as conn:
            cur = conn.execute(
                "DELETE FROM bookmarks WHERE principal_id = ? AND (id = ? OR message_id = ?)",
                (principal_id, id_or_message_id, id_or_message_id),
            )
            return cur.rowcount > 0

    def list_bookmarks(
        self,
        principal_id: str,
        *,
        category: str | None = None,
        limit: int = 100,
    ) -> list[sqlite3.Row]:
        clamped = max(1, min(300, int(limit)))
        params: list[Any] = [principal_id]
        cat_sql = ""
        if category and category != "all":
            cat_sql = " AND b.category = ?"
            params.append(category)
        params.append(clamped)
        return self.query_all(
            f"""
            SELECT
                b.id AS bookmark_id,
                b.room_id AS room_id,
                b.message_id AS message_id,
                b.category AS category,
                b.created_at AS bookmarked_at,
                m.seq AS seq,
                m.sender_id AS sender_id,
                m.sender_kind AS sender_kind,
                m.parts_json AS parts_json,
                m.retracted AS retracted,
                m.created_at AS message_created_at,
                r.kind AS room_kind,
                r.name AS room_name,
                r.peer_id AS room_peer_id,
                p.display_name AS sender_display_name
            FROM bookmarks b
            JOIN messages m ON m.id = b.message_id
            JOIN rooms r ON r.id = b.room_id
            LEFT JOIN principals p ON p.id = m.sender_id
            WHERE b.principal_id = ?{cat_sql}
            ORDER BY b.created_at DESC, b.id DESC
            LIMIT ?
            """,
            tuple(params),
        )

    def backup_to_file(self, target_path: Path) -> Path:
        """Perform an online SQLite backup (WAL-safe, non-blocking) to `target_path`."""
        import os

        target_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target_path.with_name(f"{target_path.name}.{secrets.token_hex(4)}.tmp")
        with self._lock:
            dest = sqlite3.connect(str(tmp_path))
            try:
                self._conn.backup(dest)
                dest.commit()
            finally:
                dest.close()
        os.replace(tmp_path, target_path)
        return target_path

    def list_all_room_messages_for_export(self, room_id: str, *, limit: int = 5000) -> list[sqlite3.Row]:
        clamped = max(1, min(10_000, int(limit)))
        return self.query_all(
            """
            SELECT m.*, p.display_name AS sender_display_name
            FROM messages m
            LEFT JOIN principals p ON p.id = m.sender_id
            WHERE m.room_id = ? AND m.retracted = 0
            ORDER BY m.seq ASC
            LIMIT ?
            """,
            (room_id, clamped),
        )

    # ------------------------------------------------------------------
    # Moments (Wave 3) & Weekly Stats
    # ------------------------------------------------------------------

    def create_moment(
        self,
        *,
        author_id: str,
        text: str = "",
        image_asset_ids: Sequence[str] = (),
    ) -> sqlite3.Row:
        mid = new_id("mom")
        ts = now_ms()
        cleaned_images = list(dict.fromkeys(str(x).strip() for x in image_asset_ids if str(x).strip()))[:4]
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO moments (id, author_id, text, images_json, created_at, deleted_at)
                VALUES (?, ?, ?, ?, ?, NULL)
                """,
                (mid, author_id, str(text or "").strip(), json.dumps(cleaned_images, ensure_ascii=False), ts),
            )
            row = conn.execute("SELECT * FROM moments WHERE id = ?", (mid,)).fetchone()
            assert row is not None
            return row

    def get_moment(self, moment_id: str) -> sqlite3.Row | None:
        return self.query_one(
            "SELECT * FROM moments WHERE id = ? AND deleted_at IS NULL",
            (moment_id,),
        )

    def list_moments(
        self,
        *,
        limit: int = 30,
        before_ts: int | None = None,
    ) -> list[sqlite3.Row]:
        clamped = max(1, min(100, int(limit)))
        if before_ts is not None:
            return self.query_all(
                """
                SELECT m.*, p.kind AS author_kind, p.display_name AS author_display_name,
                       p.avatar_asset_id AS author_avatar_asset_id, p.avatar_emoji AS author_avatar_emoji
                FROM moments m
                JOIN principals p ON p.id = m.author_id
                WHERE m.deleted_at IS NULL AND m.created_at < ?
                ORDER BY m.created_at DESC
                LIMIT ?
                """,
                (int(before_ts), clamped),
            )
        return self.query_all(
            """
            SELECT m.*, p.kind AS author_kind, p.display_name AS author_display_name,
                   p.avatar_asset_id AS author_avatar_asset_id, p.avatar_emoji AS author_avatar_emoji
            FROM moments m
            JOIN principals p ON p.id = m.author_id
            WHERE m.deleted_at IS NULL
            ORDER BY m.created_at DESC
            LIMIT ?
            """,
            (clamped,),
        )

    def delete_moment(self, moment_id: str, *, requester_id: str, is_owner: bool = False) -> bool:
        with self.write_tx() as conn:
            row = conn.execute(
                "SELECT id, author_id FROM moments WHERE id = ? AND deleted_at IS NULL",
                (moment_id,),
            ).fetchone()
            if row is None:
                return False
            if not is_owner and str(row["author_id"]) != requester_id:
                raise PermissionError("forbidden")
            conn.execute("UPDATE moments SET deleted_at = ? WHERE id = ?", (now_ms(), moment_id))
            return True

    def get_likes_for_moments(self, moment_ids: Sequence[str]) -> dict[str, list[dict[str, str]]]:
        ids = [str(x) for x in moment_ids if x]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = self.query_all(
            f"""
            SELECT ml.moment_id, ml.principal_id, p.display_name
            FROM moment_likes ml
            JOIN principals p ON p.id = ml.principal_id
            WHERE ml.moment_id IN ({placeholders})
            ORDER BY ml.created_at ASC
            """,
            tuple(ids),
        )
        out: dict[str, list[dict[str, str]]] = {mid: [] for mid in ids}
        for r in rows:
            out.setdefault(str(r["moment_id"]), []).append(
                {
                    "principal_id": str(r["principal_id"]),
                    "display_name": str(r["display_name"] or r["principal_id"]),
                }
            )
        return out

    def toggle_moment_like(self, moment_id: str, principal_id: str) -> tuple[bool, list[dict[str, str]]]:
        """Toggle like on a moment. Returns (liked, updated_likes_list)."""
        with self.write_tx() as conn:
            exists = conn.execute(
                "SELECT 1 FROM moments WHERE id = ? AND deleted_at IS NULL",
                (moment_id,),
            ).fetchone()
            if exists is None:
                raise LookupError("moment_not_found")
            hit = conn.execute(
                "SELECT 1 FROM moment_likes WHERE moment_id = ? AND principal_id = ?",
                (moment_id, principal_id),
            ).fetchone()
            if hit is not None:
                conn.execute(
                    "DELETE FROM moment_likes WHERE moment_id = ? AND principal_id = ?",
                    (moment_id, principal_id),
                )
                liked = False
            else:
                conn.execute(
                    "INSERT INTO moment_likes (moment_id, principal_id, created_at) VALUES (?, ?, ?)",
                    (moment_id, principal_id, now_ms()),
                )
                liked = True
        likes_map = self.get_likes_for_moments([moment_id])
        return liked, likes_map.get(moment_id, [])

    def get_comments_for_moments(self, moment_ids: Sequence[str]) -> dict[str, list[dict[str, Any]]]:
        ids = [str(x) for x in moment_ids if x]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = self.query_all(
            f"""
            SELECT c.id, c.moment_id, c.author_id, c.text, c.created_at,
                   p.kind AS author_kind, p.display_name AS author_display_name
            FROM moment_comments c
            JOIN principals p ON p.id = c.author_id
            WHERE c.moment_id IN ({placeholders})
            ORDER BY c.created_at ASC
            """,
            tuple(ids),
        )
        out: dict[str, list[dict[str, Any]]] = {mid: [] for mid in ids}
        for r in rows:
            out.setdefault(str(r["moment_id"]), []).append(
                {
                    "id": str(r["id"]),
                    "moment_id": str(r["moment_id"]),
                    "author_id": str(r["author_id"]),
                    "author_kind": str(r["author_kind"]),
                    "author_display_name": str(r["author_display_name"] or r["author_id"]),
                    "text": str(r["text"]),
                    "created_at": int(r["created_at"]),
                }
            )
        return out

    def add_moment_comment(self, moment_id: str, author_id: str, text: str) -> dict[str, Any]:
        cid = new_id("mc")
        ts = now_ms()
        clean_text = str(text or "").strip()
        with self.write_tx() as conn:
            exists = conn.execute(
                "SELECT 1 FROM moments WHERE id = ? AND deleted_at IS NULL",
                (moment_id,),
            ).fetchone()
            if exists is None:
                raise LookupError("moment_not_found")
            conn.execute(
                """
                INSERT INTO moment_comments (id, moment_id, author_id, text, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (cid, moment_id, author_id, clean_text, ts),
            )
            prow = conn.execute("SELECT kind, display_name FROM principals WHERE id = ?", (author_id,)).fetchone()
        return {
            "id": cid,
            "moment_id": moment_id,
            "author_id": author_id,
            "author_kind": str(prow["kind"]) if prow else "human",
            "author_display_name": str(prow["display_name"] or author_id) if prow else author_id,
            "text": clean_text,
            "created_at": ts,
        }

    def get_weekly_stats(self, *, days: int = 7) -> dict[str, Any]:
        """Read-only chat recap for the last N days."""
        safe_days = max(1, min(90, int(days)))
        cutoff_ms = now_ms() - safe_days * 86_400_000
        total_row = self.query_one(
            """
            SELECT COUNT(*) AS cnt
            FROM messages
            WHERE created_at >= ? AND retracted = 0 AND sender_kind != 'system'
            """,
            (cutoff_ms,),
        )
        total_messages = int(total_row["cnt"]) if total_row is not None else 0

        sender_rows = self.query_all(
            """
            SELECT m.sender_id, m.sender_kind, p.display_name, COUNT(*) AS cnt
            FROM messages m
            LEFT JOIN principals p ON p.id = m.sender_id
            WHERE m.created_at >= ? AND m.retracted = 0 AND m.sender_kind != 'system'
            GROUP BY m.sender_id, m.sender_kind, p.display_name
            ORDER BY cnt DESC
            """,
            (cutoff_ms,),
        )
        by_sender = [
            {
                "principal_id": str(r["sender_id"]),
                "kind": str(r["sender_kind"]),
                "display_name": str(r["display_name"] or r["sender_id"]),
                "count": int(r["cnt"]),
            }
            for r in sender_rows
        ]

        room_rows = self.query_all(
            """
            SELECT m.room_id, r.kind, r.name, r.peer_id, p.display_name AS peer_name, COUNT(*) AS cnt
            FROM messages m
            JOIN rooms r ON r.id = m.room_id
            LEFT JOIN principals p ON p.id = r.peer_id
            WHERE m.created_at >= ? AND m.retracted = 0 AND m.sender_kind != 'system'
            GROUP BY m.room_id, r.kind, r.name, r.peer_id, p.display_name
            ORDER BY cnt DESC
            LIMIT 1
            """,
            (cutoff_ms,),
        )
        top_room: dict[str, Any] | None = None
        if room_rows:
            rr = room_rows[0]
            label = str(rr["name"] or "群聊") if str(rr["kind"]) == "group" else str(rr["peer_name"] or rr["peer_id"] or "私聊")
            top_room = {
                "room_id": str(rr["room_id"]),
                "kind": str(rr["kind"]),
                "label": label,
                "count": int(rr["cnt"]),
            }

        sticker_rows = self.query_all(
            """
            SELECT parts_json
            FROM messages
            WHERE created_at >= ? AND retracted = 0 AND parts_json LIKE '%"sticker"%'
            """,
            (cutoff_ms,),
        )
        sticker_counts: dict[tuple[str, str], dict[str, Any]] = {}
        for sr in sticker_rows:
            try:
                parts = json.loads(sr["parts_json"])
            except (TypeError, ValueError):
                continue
            if not isinstance(parts, list):
                continue
            for part in parts:
                if not isinstance(part, dict) or part.get("type") != "sticker":
                    continue
                pack = str(part.get("pack") or "").strip()
                file_name = str(part.get("file") or "").strip()
                if not pack or not file_name:
                    continue
                key = (pack, file_name)
                entry = sticker_counts.get(key)
                if entry is None:
                    entry = {
                        "pack": pack,
                        "file": file_name,
                        "label": str(part.get("label") or file_name),
                        "count": 0,
                    }
                    sticker_counts[key] = entry
                entry["count"] += 1
        top_stickers = sorted(sticker_counts.values(), key=lambda x: (-x["count"], x["label"]))[:3]

        moments_row = self.query_one(
            "SELECT COUNT(*) AS cnt FROM moments WHERE deleted_at IS NULL AND created_at >= ?",
            (cutoff_ms,),
        )
        moments_count = int(moments_row["cnt"]) if moments_row is not None else 0

        return {
            "days": safe_days,
            "since_ms": cutoff_ms,
            "total_messages": total_messages,
            "moments_count": moments_count,
            "by_sender": by_sender,
            "top_room": top_room,
            "top_stickers": top_stickers,
        }

    def close(self) -> None:
        with self._lock:
            self._conn.close()
