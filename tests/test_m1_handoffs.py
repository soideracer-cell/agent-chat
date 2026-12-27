"""Tests for T1.7: rooms.kind migration, WS three-tag contract, and session handoffs."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web
from aiohttp.test_utils import AioHTTPTestCase

from server.app import DB_KEY, create_app
from server.auth import create_pairing_code
from server.config import AppConfig
from server.db import Database


class TestRoomsKindMigration(unittest.TestCase):
    def test_legacy_rooms_dm_check_migrates_losslessly_and_allows_group(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            # Simulate an M0/M1 legacy database with rooms.kind CHECK (kind IN ('dm')).
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                PRAGMA foreign_keys=ON;
                CREATE TABLE principals (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL CHECK (kind IN ('human', 'agent', 'system')),
                    display_name TEXT NOT NULL,
                    avatar_asset_id TEXT,
                    avatar_emoji TEXT,
                    token_hash TEXT,
                    description TEXT,
                    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
                    meta_json TEXT,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE rooms (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL DEFAULT 'dm' CHECK (kind IN ('dm')),
                    dm_key TEXT UNIQUE,
                    peer_id TEXT NOT NULL,
                    pinned INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0, 1)),
                    last_seq INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE messages (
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
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    UNIQUE(room_id, seq)
                );
                INSERT INTO principals (id, kind, display_name, created_at) VALUES ('owner', 'human', 'Owner', 1);
                INSERT INTO principals (id, kind, display_name, created_at) VALUES ('bot', 'agent', 'Bot', 1);
                INSERT INTO rooms (id, kind, dm_key, peer_id, pinned, last_seq, created_at)
                    VALUES ('rm_legacy', 'dm', 'bot:owner', 'bot', 0, 1, 1);
                INSERT INTO messages (id, room_id, seq, sender_id, sender_kind, parts_json, created_at, updated_at)
                    VALUES ('msg_1', 'rm_legacy', 1, 'owner', 'human', '[{"type":"text","text":"old"}]', 1, 1);
                """
            )
            conn.commit()
            conn.close()

            db = Database(db_path)
            try:
                db.init_schema()
                # Idempotent re-run
                db.init_schema()

                # Legacy room & message survived intact
                legacy_room = db.get_room("rm_legacy")
                self.assertIsNotNone(legacy_room)
                self.assertEqual(legacy_room["kind"], "dm")
                legacy_msg = db.get_message("msg_1")
                self.assertIsNotNone(legacy_msg)

                # Inserting a group room now succeeds
                with db.write_tx() as tx:
                    tx.execute(
                        """
                        INSERT INTO rooms (id, kind, dm_key, peer_id, pinned, last_seq, created_at)
                        VALUES ('rm_group_1', 'group', NULL, '', 0, 0, 2)
                        """
                    )
                group_room = db.get_room("rm_group_1")
                self.assertIsNotNone(group_room)
                self.assertEqual(group_room["kind"], "group")

                # session_handoffs table exists and accepts group handoffs
                hof = db.create_handoff(
                    room_id="rm_group_1",
                    room_kind="group",
                    target_principal_id="bot",
                    from_seq=1,
                    to_seq=10,
                    reason="manual",
                )
                self.assertEqual(hof["room_kind"], "group")
                self.assertEqual(hof["status"], "pending")
            finally:
                db.close()


class TestM1HandoffsAndThreeTags(AioHTTPTestCase):
    async def get_application(self) -> web.Application:
        self._tmpdir = tempfile.TemporaryDirectory()
        root = Path(self._tmpdir.name)
        web_dir = root / "web"
        web_dir.mkdir(parents=True, exist_ok=True)
        (web_dir / "index.html").write_text("<h1>AgentChat</h1>", encoding="utf-8")

        config = AppConfig(
            host="127.0.0.1",
            port=0,
            data_dir=root / "data",
            web_dir=web_dir,
        )
        return create_app(config)

    async def tearDownAsync(self) -> None:
        await super().tearDownAsync()
        self._tmpdir.cleanup()

    async def _pair_owner(self) -> str:
        issued = create_pairing_code(self.app[DB_KEY], ttl_seconds=300)
        resp = await self.client.post(
            "/api/auth/pair",
            json={"code": issued["code"], "device_name": "Phone", "set_cookie": False},
        )
        self.assertEqual(resp.status, 201)
        return (await resp.json())["token"]

    async def _create_agent(self, owner_token: str, agent_id: str, display_name: str) -> tuple[str, str]:
        resp = await self.client.post(
            "/api/principals",
            json={"id": agent_id, "display_name": display_name},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        self.assertEqual(resp.status, 201)
        data = await resp.json()
        return data["token"], data["room"]["id"]

    async def _recv_json_type(self, ws: Any, expected_type: str, *, timeout: float = 2.0) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            self.assertGreater(remaining, 0, f"Timed out waiting for '{expected_type}'")
            msg = await asyncio.wait_for(ws.receive(), timeout=remaining)
            self.assertEqual(msg.type, WSMsgType.TEXT)
            payload = json.loads(msg.data)
            if payload.get("type") == expected_type:
                return payload

    async def test_three_tags_new_command_handoffs_and_acl(self) -> None:
        # Unauthenticated handoffs access rejected
        self.assertEqual((await self.client.get("/api/handoffs")).status, 401)
        self.assertEqual((await self.client.post("/api/handoffs/hof_missing/ack")).status, 401)

        owner_token = await self._pair_owner()
        bot_a_token, room_a = await self._create_agent(owner_token, "bot_a", "猫猫A")
        bot_b_token, _room_b = await self._create_agent(owner_token, "bot_b", "猫猫B")
        owner_headers = {"Authorization": f"Bearer {owner_token}"}
        bot_a_headers = {"Authorization": f"Bearer {bot_a_token}"}
        bot_b_headers = {"Authorization": f"Bearer {bot_b_token}"}

        async with self.client.ws_connect("/ws", headers=bot_a_headers) as ws_a:
            await self._recv_json_type(ws_a, "ready")

            # Sending /new before any prior message creates NO handoff
            empty_new = await self.client.post(
                f"/api/rooms/{room_a}/messages",
                json={"parts": [{"type": "text", "text": "/new"}]},
                headers=owner_headers,
            )
            self.assertEqual(empty_new.status, 201)
            empty_body = await empty_new.json()
            self.assertIsNone(empty_body["handoff"])
            evt0 = await self._recv_json_type(ws_a, "message.created")
            self.assertEqual(evt0["room_id"], room_a)
            self.assertEqual(evt0["room_kind"], "dm")
            self.assertEqual(evt0["sender_display_name"], "Owner")
            self.assertEqual(evt0["command"], {"name": "new", "args": ""})

            # Send two regular messages (seq 2, 3)
            for text in ("你好", "聊聊今天"):
                r = await self.client.post(
                    f"/api/rooms/{room_a}/messages",
                    json={"parts": [{"type": "text", "text": text}]},
                    headers=owner_headers,
                )
                self.assertEqual(r.status, 201)
                ev = await self._recv_json_type(ws_a, "message.created")
                self.assertEqual(ev["room_id"], room_a)
                self.assertEqual(ev["room_kind"], "dm")
                self.assertEqual(ev["sender_display_name"], "Owner")

            # Send /new (seq 4) -> handoff [1, 3] + session.closed pushed asynchronously
            new1 = await self.client.post(
                f"/api/rooms/{room_a}/messages",
                json={"parts": [{"type": "text", "text": "/new"}], "client_msg_id": "new-1"},
                headers=owner_headers,
            )
            self.assertEqual(new1.status, 201)
            h1 = (await new1.json())["handoff"]
            self.assertIsNotNone(h1)
            self.assertEqual(h1["room_id"], room_a)
            self.assertEqual(h1["room_kind"], "dm")
            self.assertEqual(h1["target_principal_id"], "bot_a")
            self.assertEqual(h1["from_seq"], 1)
            self.assertEqual(h1["to_seq"], 3)
            self.assertEqual(h1["reason"], "new_command")
            self.assertEqual(h1["status"], "pending")

            await self._recv_json_type(ws_a, "message.created")
            sc1 = await self._recv_json_type(ws_a, "session.closed")
            self.assertEqual(sc1["handoff"]["id"], h1["id"])
            self.assertEqual(sc1["handoff"]["from_seq"], 1)
            self.assertEqual(sc1["handoff"]["to_seq"], 3)

            # Idempotent retry of /new does NOT create duplicate handoff
            new1_retry = await self.client.post(
                f"/api/rooms/{room_a}/messages",
                json={"parts": [{"type": "text", "text": "/new"}], "client_msg_id": "new-1"},
                headers=owner_headers,
            )
            self.assertEqual(new1_retry.status, 200)
            self.assertFalse((await new1_retry.json())["created"])
            self.assertIsNone((await new1_retry.json())["handoff"])

            # More messages (seq 5, 6), then second /new (seq 7) -> handoff [4, 6]
            for text in ("新话题1", "新话题2"):
                r = await self.client.post(
                    f"/api/rooms/{room_a}/messages",
                    json={"parts": [{"type": "text", "text": text}]},
                    headers=owner_headers,
                )
                self.assertEqual(r.status, 201)
                await self._recv_json_type(ws_a, "message.created")

            new2 = await self.client.post(
                f"/api/rooms/{room_a}/messages",
                json={"parts": [{"type": "text", "text": "/new"}]},
                headers=owner_headers,
            )
            self.assertEqual(new2.status, 201)
            h2 = (await new2.json())["handoff"]
            self.assertEqual(h2["from_seq"], 4)
            self.assertEqual(h2["to_seq"], 6)
            await self._recv_json_type(ws_a, "message.created")
            sc2 = await self._recv_json_type(ws_a, "session.closed")
            self.assertEqual(sc2["handoff"]["id"], h2["id"])

        # ACL checks: bot_b cannot see or ack bot_a's handoffs
        bot_b_list = await self.client.get("/api/handoffs", headers=bot_b_headers)
        self.assertEqual(bot_b_list.status, 200)
        self.assertEqual((await bot_b_list.json())["handoffs"], [])

        bot_b_probe = await self.client.get("/api/handoffs?target_principal_id=bot_a", headers=bot_b_headers)
        self.assertEqual(bot_b_probe.status, 403)

        bot_b_ack = await self.client.post(f"/api/handoffs/{h1['id']}/ack", headers=bot_b_headers)
        self.assertEqual(bot_b_ack.status, 403)

        # bot_a sees both pending handoffs
        bot_a_list = await self.client.get("/api/handoffs?status=pending", headers=bot_a_headers)
        self.assertEqual(bot_a_list.status, 200)
        ids = [h["id"] for h in (await bot_a_list.json())["handoffs"]]
        self.assertEqual(ids, [h1["id"], h2["id"]])

        # bot_a acks h1 (idempotent)
        ack1 = await self.client.post(f"/api/handoffs/{h1['id']}/ack", headers=bot_a_headers)
        self.assertEqual(ack1.status, 200)
        ack1_body = (await ack1.json())["handoff"]
        self.assertEqual(ack1_body["status"], "acked")
        self.assertIsNotNone(ack1_body["acked_at"])

        ack1_again = await self.client.post(f"/api/handoffs/{h1['id']}/ack", headers=bot_a_headers)
        self.assertEqual(ack1_again.status, 200)
        self.assertEqual((await ack1_again.json())["handoff"]["acked_at"], ack1_body["acked_at"])

        # owner can filter by target_principal_id and ack h2
        owner_pending = await self.client.get(
            "/api/handoffs?target_principal_id=bot_a&status=pending",
            headers=owner_headers,
        )
        self.assertEqual([h["id"] for h in (await owner_pending.json())["handoffs"]], [h2["id"]])

        owner_ack = await self.client.post(f"/api/handoffs/{h2['id']}/ack", headers=owner_headers)
        self.assertEqual(owner_ack.status, 200)

        # Pending list for bot_a is now empty
        empty_pending = await self.client.get("/api/handoffs?status=pending", headers=bot_a_headers)
        self.assertEqual((await empty_pending.json())["handoffs"], [])

        # status=all still shows both acked handoffs
        all_list = await self.client.get("/api/handoffs?status=all", headers=bot_a_headers)
        self.assertEqual(len((await all_list.json())["handoffs"]), 2)


if __name__ == "__main__":
    unittest.main()
