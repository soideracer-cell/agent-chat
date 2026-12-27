"""Unit & integration tests for M6-B: reminders, persistent STT worker, FTS5 search, retract."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

from aiohttp import WSMsgType
from aiohttp.test_utils import AioHTTPTestCase

from adapters.agentchat_mcp import AgentChatClient as McpHttpClient
from adapters.agentchat_mcp import AgentChatMcpServer
from server.app import DB_KEY, REMINDER_SCHEDULER_KEY, create_app
from server.auth import create_pairing_code, hash_token, pair_device_with_code
from server.config import AppConfig, SttConfig
from server.db import Database, now_ms
from server.stt import PersistentSttWorker


def _make_config(tmp_dir: Path, **kwargs) -> AppConfig:
    return AppConfig(
        host="127.0.0.1",
        port=0,
        data_dir=tmp_dir / "data",
        web_dir=Path(__file__).resolve().parent.parent / "web",
        agents=(
            {
                "id": "agy_nest",
                "display_name": "Agent Alpha",
                "avatar_emoji": "🐾",
                "meta": {"adapter": "agy_bridge", "models": ["gemini-2.5-pro", "gemini-2.5-flash"]},
            },
        ),
        **kwargs,
    )


class TestLegacyFtsBackfillAndRemindersDb(unittest.TestCase):
    def test_legacy_db_backfill_chinese_search_and_retract_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            # Simulate a pre-M6-B database without reminders or messages_fts.
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE principals (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL CHECK (kind IN ('human', 'agent', 'system')),
                    display_name TEXT NOT NULL,
                    avatar_asset_id TEXT,
                    avatar_emoji TEXT,
                    token_hash TEXT,
                    description TEXT,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    meta_json TEXT,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE rooms (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL DEFAULT 'dm' CHECK (kind IN ('dm', 'group')),
                    dm_key TEXT UNIQUE,
                    peer_id TEXT NOT NULL,
                    pinned INTEGER NOT NULL DEFAULT 0,
                    last_seq INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE messages (
                    id TEXT PRIMARY KEY,
                    room_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    sender_id TEXT NOT NULL,
                    sender_kind TEXT NOT NULL,
                    parts_json TEXT NOT NULL,
                    reply_to_id TEXT,
                    client_msg_id TEXT,
                    version INTEGER NOT NULL DEFAULT 1,
                    retracted INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    UNIQUE(room_id, seq)
                );
                INSERT INTO principals (id, kind, display_name, created_at) VALUES ('owner', 'human', 'Owner', 1000);
                INSERT INTO principals (id, kind, display_name, created_at) VALUES ('agy_nest', 'agent', '猫猫', 1000);
                INSERT INTO rooms (id, kind, dm_key, peer_id, last_seq, created_at)
                    VALUES ('rm_1', 'dm', 'agy_nest:owner', 'agy_nest', 3, 1000);
                INSERT INTO messages VALUES (
                    'msg_1', 'rm_1', 1, 'owner', 'human',
                    '[{"type":"text","text":"记得给服务器续费和备份数据库"}]',
                    NULL, NULL, 1, 0, 1001, 1001
                );
                INSERT INTO messages VALUES (
                    'msg_2', 'rm_1', 2, 'agy_nest', 'agent',
                    '[{"type":"voice","asset_id":"ast_1","transcript":"明天早上去吃牛肉面"}]',
                    NULL, NULL, 1, 0, 1002, 1002
                );
                INSERT INTO messages VALUES (
                    'msg_3', 'rm_1', 3, 'owner', 'human',
                    '[{"type":"text","text":"已撤回的秘密口令香蕉"}]',
                    NULL, NULL, 2, 1, 1003, 1003
                );
                """
            )
            conn.commit()
            conn.close()

            db = Database(db_path)
            try:
                db.init_schema()
                self.assertTrue(db.fts_enabled)
                # Re-running init_schema is idempotent.
                db.init_schema()

                # Long Chinese query (FTS5 trigram path)
                hits_long = db.search_messages("rm_1", "备份数据库")
                self.assertEqual([r["row"]["id"] for r in hits_long], ["msg_1"])

                # Short Chinese query (LIKE fallback path)
                hits_short = db.search_messages("rm_1", "牛肉")
                self.assertEqual([r["row"]["id"] for r in hits_short], ["msg_2"])

                # Special FTS characters must never raise OperationalError
                self.assertEqual(db.search_messages("rm_1", '"OR*('), [])

                # Retracted legacy message must be excluded from search
                self.assertEqual(db.search_messages("rm_1", "香蕉"), [])

                # JSON field keys must not falsely match
                self.assertEqual(db.search_messages("rm_1", "asset_id"), [])
            finally:
                db.close()

    def test_reminders_persist_across_db_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "chat.db"
            db1 = Database(db_path)
            db1.init_schema()
            db1.ensure_principal("agy_nest", "agent", "猫猫")
            room, _ = db1.ensure_dm_room("owner", "agy_nest")
            due_ts = now_ms() - 500
            rem = db1.create_reminder(
                room_id=str(room["id"]),
                creator_id="owner",
                text="喝水休息",
                trigger_at_ms=due_ts,
                notify_agent=False,
            )
            rem_id = str(rem["id"])
            db1.close()

            # Simulate server restart by reopening SQLite.
            db2 = Database(db_path)
            try:
                db2.init_schema()
                pending = db2.list_reminders(status="pending")
                self.assertEqual(len(pending), 1)
                self.assertEqual(pending[0]["id"], rem_id)
                claimed = db2.claim_due_reminders(now_ms())
                self.assertEqual([r["id"] for r in claimed], [rem_id])
                # Second claim must not re-fire.
                self.assertEqual(db2.claim_due_reminders(now_ms()), [])
            finally:
                db2.close()


class TestM6BApiWsAndMcp(AioHTTPTestCase):
    async def get_application(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._cfg = _make_config(Path(self._tmp.name))
        return create_app(self._cfg, reminder_tick_seconds=60.0)

    async def asyncTearDown(self):
        await super().asyncTearDown()
        self._tmp.cleanup()

    async def _setup_tokens(self):
        db: Database = self.app[DB_KEY]
        code = create_pairing_code(db, ttl_seconds=300)["code"]
        owner_token, _ = pair_device_with_code(db, raw_code=code, device_name="Owner-Test")
        agent1_token = "tok_agent_nest"
        db.set_principal_token_hash("agy_nest", hash_token(agent1_token))
        agent2_token = "tok_agent_other"
        _, other_room = db.create_agent_principal(
            principal_id="other_bot",
            display_name="Other",
            token_hash=hash_token(agent2_token),
        )
        nest_room, _ = db.ensure_dm_room("owner", "agy_nest")
        return owner_token, agent1_token, agent2_token, str(nest_room["id"]), str(other_room["id"])

    async def test_reminders_api_trigger_ws_and_permissions(self) -> None:
        owner_tok, agent1_tok, agent2_tok, nest_room_id, other_room_id = await self._setup_tokens()
        owner_h = {"Authorization": f"Bearer {owner_tok}"}
        agent2_h = {"Authorization": f"Bearer {agent2_tok}"}

        async with self.client.ws_connect("/ws", headers=owner_h) as ws:
            ready = await ws.receive_json()
            self.assertEqual(ready["type"], "ready")
            # Verify config meta.models merged onto peer principal.
            nest_room_entry = next(r for r in ready["rooms"] if r["id"] == nest_room_id)
            self.assertEqual(
                nest_room_entry["peer"]["meta"]["models"],
                ["gemini-2.5-pro", "gemini-2.5-flash"],
            )

            # Create reminder with notify_agent=False (default)
            r1_resp = await self.client.post(
                "/api/reminders",
                headers=owner_h,
                json={"room_id": nest_room_id, "text": "关火收衣服", "trigger_at_ms": now_ms() - 100},
            )
            self.assertEqual(r1_resp.status, 201)
            r1 = (await r1_resp.json())["reminder"]
            self.assertFalse(r1["notify_agent"])

            # Create reminder with notify_agent=True
            r2_resp = await self.client.post(
                "/api/reminders",
                headers=owner_h,
                json={
                    "room_id": nest_room_id,
                    "text": "帮我汇报进度",
                    "trigger_at_ms": now_ms() - 50,
                    "notify_agent": True,
                },
            )
            self.assertEqual(r2_resp.status, 201)
            r2 = (await r2_resp.json())["reminder"]
            self.assertTrue(r2["notify_agent"])

            # Other agent cannot access or cancel nest_room reminders.
            forbid_list = await self.client.get(
                f"/api/reminders?room_id={nest_room_id}",
                headers=agent2_h,
            )
            self.assertEqual(forbid_list.status, 403)
            forbid_del = await self.client.delete(f"/api/reminders/{r1['id']}", headers=agent2_h)
            self.assertEqual(forbid_del.status, 403)

            # Scheduler is woken immediately on POST /api/reminders; calling fire_due_once()
            # must be strictly idempotent and never double-fire.
            await self.app[REMINDER_SCHEDULER_KEY].fire_due_once()

            events = []
            for _ in range(2):
                frame = await asyncio.wait_for(ws.receive(), timeout=2.0)
                self.assertEqual(frame.type, WSMsgType.TEXT)
                events.append(json.loads(frame.data))

            # Confirm second fire_due_once produces 0 additional fires.
            self.assertEqual(await self.app[REMINDER_SCHEDULER_KEY].fire_due_once(), 0)

            self.assertTrue(all(ev["type"] == "message.created" for ev in events))
            self.assertTrue(all(ev.get("force_notify") is True for ev in events))
            self.assertTrue(all(ev.get("sender_display_name") == "定时提醒" for ev in events))
            by_kind = {ev["message"]["sender_kind"]: ev["message"] for ev in events}
            self.assertIn("system", by_kind)  # notify_agent=False
            self.assertIn("human", by_kind)  # notify_agent=True
            self.assertEqual(by_kind["system"]["parts"][0]["type"], "notice")
            self.assertIn("关火收衣服", by_kind["system"]["parts"][0]["text"])
            self.assertEqual(by_kind["human"]["parts"][0]["type"], "text")
            self.assertIn("帮我汇报进度", by_kind["human"]["parts"][0]["text"])

            # Cancelling already fired reminder returns 409.
            fired_del = await self.client.delete(f"/api/reminders/{r1['id']}", headers=owner_h)
            self.assertEqual(fired_del.status, 409)

            # Future reminder can be listed and cancelled.
            r3_resp = await self.client.post(
                "/api/reminders",
                headers=owner_h,
                json={"room_id": other_room_id, "text": "晚点买菜", "delay_seconds": 3600},
            )
            self.assertEqual(r3_resp.status, 201)
            r3_id = (await r3_resp.json())["reminder"]["id"]
            cancel_resp = await self.client.delete(f"/api/reminders/{r3_id}", headers=owner_h)
            self.assertEqual(cancel_resp.status, 200)
            self.assertEqual((await cancel_resp.json())["reminder"]["status"], "cancelled")

            # Verify MCP reminder tools work end-to-end against real HTTP server.
            server_url = str(self.client.make_url("")).rstrip("/")
            mcp = AgentChatMcpServer(
                McpHttpClient(server_url, agent1_tok, default_room_id=nest_room_id)
            )
            created_res = await asyncio.to_thread(
                mcp.call_tool,
                "create_reminder",
                {"text": "MCP定时测试", "delay_seconds": 1800, "notify_agent": False},
            )
            self.assertFalse(created_res["isError"])
            created_payload = json.loads(created_res["content"][0]["text"])
            mcp_rem_id = created_payload["reminder"]["id"]

            list_res = await asyncio.to_thread(mcp.call_tool, "list_reminders", {"status": "pending"})
            self.assertFalse(list_res["isError"])
            listed = json.loads(list_res["content"][0]["text"])
            self.assertEqual([x["id"] for x in listed["reminders"]], [mcp_rem_id])

            cancel_res = await asyncio.to_thread(
                mcp.call_tool, "cancel_reminder", {"reminder_id": mcp_rem_id}
            )
            self.assertFalse(cancel_res["isError"])
            self.assertEqual(json.loads(cancel_res["content"][0]["text"])["reminder"]["status"], "cancelled")

    async def test_search_and_retract_permissions_and_ws_broadcast(self) -> None:
        owner_tok, agent1_tok, agent2_tok, nest_room_id, _other_room_id = await self._setup_tokens()
        owner_h = {"Authorization": f"Bearer {owner_tok}"}
        agent1_h = {"Authorization": f"Bearer {agent1_tok}"}
        agent2_h = {"Authorization": f"Bearer {agent2_tok}"}

        async with self.client.ws_connect("/ws", headers=owner_h) as ws:
            await ws.receive_json()  # ready

            s1 = await self.client.post(
                f"/api/rooms/{nest_room_id}/messages",
                headers=owner_h,
                json={"parts": [{"type": "text", "text": "周末去爬香山看红叶"}]},
            )
            self.assertEqual(s1.status, 201)
            msg_owner = (await s1.json())["message"]
            await ws.receive_json()  # message.created

            s2 = await self.client.post(
                f"/api/rooms/{nest_room_id}/messages",
                headers=agent1_h,
                json={"parts": [{"type": "text", "text": "好呀，我带相机和奶茶"}]},
            )
            self.assertEqual(s2.status, 201)
            msg_agent = (await s2.json())["message"]
            await ws.receive_json()  # message.created

            # Search hits both Chinese long (FTS5 trigram) and short (LIKE fallback)
            search_long = await self.client.get(
                f"/api/rooms/{nest_room_id}/search?q=看红叶",
                headers=owner_h,
            )
            self.assertEqual(search_long.status, 200)
            data_long = await search_long.json()
            self.assertEqual([r["message"]["id"] for r in data_long["results"]], [msg_owner["id"]])

            search_short = await self.client.get(
                f"/api/rooms/{nest_room_id}/search?q=奶茶",
                headers=agent1_h,
            )
            self.assertEqual(search_short.status, 200)
            data_short = await search_short.json()
            self.assertEqual([r["message"]["id"] for r in data_short["results"]], [msg_agent["id"]])

            # Non-member cannot search room
            search_forbid = await self.client.get(
                f"/api/rooms/{nest_room_id}/search?q=红叶",
                headers=agent2_h,
            )
            self.assertEqual(search_forbid.status, 403)

            # Agent cannot retract owner's message
            retract_forbid = await self.client.post(
                f"/api/rooms/{nest_room_id}/messages/{msg_owner['id']}/retract",
                headers=agent1_h,
            )
            self.assertEqual(retract_forbid.status, 403)

            # Owner retracts own message -> version bumps, message.updated broadcast, removed from search
            retract_ok = await self.client.post(
                f"/api/rooms/{nest_room_id}/messages/{msg_owner['id']}/retract",
                headers=owner_h,
            )
            self.assertEqual(retract_ok.status, 200)
            retracted_payload = await retract_ok.json()
            self.assertTrue(retracted_payload["retracted"])
            self.assertTrue(retracted_payload["changed"])
            self.assertEqual(retracted_payload["message"]["version"], 2)

            upd_ev = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
            self.assertEqual(upd_ev["type"], "message.updated")
            self.assertTrue(upd_ev["message"]["retracted"])
            self.assertEqual(upd_ev["message"]["id"], msg_owner["id"])

            # Retracting again is idempotent (does not bump version further)
            retract_again = await self.client.post(
                f"/api/rooms/{nest_room_id}/messages/{msg_owner['id']}/retract",
                headers=owner_h,
            )
            self.assertEqual(retract_again.status, 200)
            again_payload = await retract_again.json()
            self.assertFalse(again_payload["changed"])
            self.assertEqual(again_payload["message"]["version"], 2)

            # Search no longer finds retracted message
            search_after = await self.client.get(
                f"/api/rooms/{nest_room_id}/search?q=看红叶",
                headers=owner_h,
            )
            self.assertEqual((await search_after.json())["results"], [])


class TestPersistentSttWorkerProtocol(unittest.IsolatedAsyncioTestCase):
    async def test_mock_worker_reuses_hot_process_and_stops_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            mock_script = tmp_dir / "mock_worker.py"
            mock_script.write_text(
                (
                    "import json, os, sys\n"
                    "sys.stdout.write(json.dumps({'event': 'ready', 'pid': os.getpid()}) + '\\n')\n"
                    "sys.stdout.flush()\n"
                    "calls = 0\n"
                    "for line in sys.stdin:\n"
                    "    req = json.loads(line)\n"
                    "    cmd = req.get('cmd')\n"
                    "    if cmd == 'shutdown':\n"
                    "        sys.stdout.write(json.dumps({'id': req.get('id'), 'ok': True}) + '\\n')\n"
                    "        sys.stdout.flush()\n"
                    "        os._exit(0)\n"
                    "    if cmd == 'transcribe':\n"
                    "        calls += 1\n"
                    "        text = f'pid={os.getpid()} call={calls} file={os.path.basename(req[\"audio_path\"])}'\n"
                    "        sys.stdout.write(json.dumps({'id': req.get('id'), 'ok': True, 'text': text}) + '\\n')\n"
                    "        sys.stdout.flush()\n"
                ),
                encoding="utf-8",
            )
            audio1 = tmp_dir / "a.wav"
            audio2 = tmp_dir / "b.wav"
            audio1.write_bytes(b"fake")
            audio2.write_bytes(b"fake")

            cfg = SttConfig(
                enabled=True,
                backend="agentusb_whisper",
                worker_mode=True,
                idle_unload_seconds=60.0,
                worker_command=(sys.executable, str(mock_script)),
                timeout_seconds=10.0,
            )
            worker = PersistentSttWorker(cfg)
            t1 = await worker.transcribe(audio1)
            pid1 = worker.pid
            t2 = await worker.transcribe(audio2)
            pid2 = worker.pid
            self.assertIsNotNone(pid1)
            self.assertEqual(pid1, pid2)
            self.assertIn("call=1", t1)
            self.assertIn("call=2", t2)
            await worker.stop()
            self.assertFalse(worker.is_running)

    async def test_real_stt_worker_ping_and_idle_auto_exit(self) -> None:
        worker_path = Path(__file__).resolve().parent.parent / "server" / "stt_worker.py"
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            str(worker_path),
            "--model",
            "dummy-unused",
            "--idle-unload-seconds",
            "0.25",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert proc.stdin is not None and proc.stdout is not None
        ready = json.loads((await asyncio.wait_for(proc.stdout.readline(), timeout=5.0)).decode("utf-8"))
        self.assertEqual(ready["event"], "ready")

        proc.stdin.write((json.dumps({"id": "p1", "cmd": "ping"}) + "\n").encode("utf-8"))
        await proc.stdin.drain()
        pong = json.loads((await asyncio.wait_for(proc.stdout.readline(), timeout=5.0)).decode("utf-8"))
        self.assertEqual(pong["id"], "p1")
        self.assertTrue(pong["pong"])

        # Wait for automatic idle unload exit via os._exit(0).
        idle_line = await asyncio.wait_for(proc.stdout.readline(), timeout=5.0)
        idle_ev = json.loads(idle_line.decode("utf-8"))
        self.assertEqual(idle_ev["event"], "idle_exit")
        rc = await asyncio.wait_for(proc.wait(), timeout=5.0)
        self.assertEqual(rc, 0)
