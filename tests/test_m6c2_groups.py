"""Tests for M6-C2 (T6.4 & T6.5): group chats, hop brake, [PASS], slash cmds, echo_bot, and per-room SessionStore."""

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

from adapters.agy_bridge import AgyBridge, BridgeConfig, SessionStore, _is_pass_sentinel
from adapters.echo_bot import EchoBot, EchoBotConfig
from server.app import DB_KEY, create_app
from server.auth import create_pairing_code
from server.config import AppConfig
from server.db import Database


class TestGroupSchemaMigration(unittest.TestCase):
    def test_legacy_dm_backfills_room_members_losslessly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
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
                    kind TEXT NOT NULL DEFAULT 'dm' CHECK (kind IN ('dm', 'group')),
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
                INSERT INTO principals (id, kind, display_name, created_at) VALUES ('cat', 'agent', 'Cat', 1);
                INSERT INTO rooms (id, kind, dm_key, peer_id, pinned, last_seq, created_at)
                    VALUES ('rm_old_dm', 'dm', 'cat:owner', 'cat', 0, 1, 100);
                INSERT INTO messages (id, room_id, seq, sender_id, sender_kind, parts_json, created_at, updated_at)
                    VALUES ('msg_old', 'rm_old_dm', 1, 'owner', 'human', '[{"type":"text","text":"hi legacy"}]', 100, 100);
                """
            )
            conn.commit()
            conn.close()

            db = Database(db_path)
            try:
                db.init_schema()
                # Re-running must stay completely idempotent
                db.init_schema()

                room = db.get_room("rm_old_dm")
                self.assertIsNotNone(room)
                self.assertEqual(room["trigger_mode"], "mention_only")
                self.assertEqual(int(room["max_bot_hops"]), 5)
                self.assertEqual(int(room["hop_count"]), 0)

                msg = db.get_message("msg_old")
                self.assertIsNotNone(msg)
                self.assertEqual(int(msg["bot_hop"]), 0)

                members = db.get_room_member_ids("rm_old_dm")
                self.assertEqual(set(members), {"owner", "cat"})
                self.assertTrue(db.is_principal_in_room("rm_old_dm", "owner"))
                self.assertTrue(db.is_principal_in_room("rm_old_dm", "cat"))
            finally:
                db.close()


class TestSessionStoreMultiRoom(unittest.TestCase):
    def test_legacy_session_upgrades_to_per_room_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "agy_nest.json"
            path.write_text(
                json.dumps({"conversation_id": "conv-dm-legacy", "model": "m1", "effort": "high"}),
                encoding="utf-8",
            )
            store = SessionStore(path)
            self.assertEqual(store.conversation_id, "conv-dm-legacy")
            self.assertIsNone(store.get_conversation_id("rm_dm"))
            self.assertIsNone(store.get_conversation_id("rm_group_1"))

            # First DM room inherits legacy conversation_id; group rooms start completely fresh.
            store.bind_legacy_dm_room("rm_dm")
            self.assertEqual(store.get_conversation_id("rm_dm"), "conv-dm-legacy")
            self.assertIsNone(store.get_conversation_id("rm_group_1"))

            store.set_conversation_id("conv-g1", room_id="rm_group_1", room_kind="group")
            store.set_conversation_id("conv-g2", room_id="rm_group_2", room_kind="group")
            store.set_last_seen_seq("rm_group_1", 12)
            store.set_last_seen_seq("rm_group_2", 3)

            # Resetting group 1 must NOT affect DM or group 2.
            store.set_conversation_id(None, room_id="rm_group_1", room_kind="group")

            reloaded = SessionStore(path)
            self.assertEqual(reloaded.get_conversation_id("rm_dm"), "conv-dm-legacy")
            self.assertIsNone(reloaded.get_conversation_id("rm_group_1"))
            self.assertEqual(reloaded.get_conversation_id("rm_group_2"), "conv-g2")
            self.assertEqual(reloaded.get_last_seen_seq("rm_group_1"), 12)
            self.assertEqual(reloaded.get_last_seen_seq("rm_group_2"), 3)

    def test_pass_sentinel_detection(self) -> None:
        self.assertTrue(_is_pass_sentinel("[PASS]"))
        self.assertTrue(_is_pass_sentinel("  `[pass]`  "))
        self.assertFalse(_is_pass_sentinel("[PASS] 但我还是想说一句"))


class TestGroupApiAndDualEchoBot(AioHTTPTestCase):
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
            json={"code": issued["code"], "device_name": "OwnerPhone", "set_cookie": False},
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

    async def _recv_type(self, ws: Any, expected_type: str, *, timeout: float = 2.0) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            self.assertGreater(remaining, 0, f"Timed out waiting for WS '{expected_type}'")
            msg = await asyncio.wait_for(ws.receive(), timeout=remaining)
            self.assertEqual(msg.type, WSMsgType.TEXT)
            payload = json.loads(msg.data)
            if payload.get("type") == expected_type:
                return payload

    async def test_group_acl_mention_only_free_chat_slash_commands(self) -> None:
        owner_tok = await self._pair_owner()
        bot_a_tok, _dm_a = await self._create_agent(owner_tok, "bot_a", "猫猫A")
        bot_b_tok, _dm_b = await self._create_agent(owner_tok, "bot_b", "Bot Beta")
        oh = {"Authorization": f"Bearer {owner_tok}"}
        ah = {"Authorization": f"Bearer {bot_a_tok}"}
        bh = {"Authorization": f"Bearer {bot_b_tok}"}

        # DM creation stays idempotent
        dm1 = await self.client.post("/api/rooms", json={"kind": "dm", "peer_id": "bot_a"}, headers=oh)
        self.assertIn(dm1.status, (200, 201))
        self.assertFalse((await dm1.json())["created"])

        # Non-owner forbidden from creating group
        bad_create = await self.client.post(
            "/api/rooms",
            json={"kind": "group", "name": "越权群", "member_ids": ["bot_a"]},
            headers=ah,
        )
        self.assertEqual(bad_create.status, 403)

        # Owner creates mention_only work group with bot_a only first
        g_resp = await self.client.post(
            "/api/rooms",
            json={
                "kind": "group",
                "name": "工作群",
                "member_ids": ["bot_a"],
                "trigger_mode": "mention_only",
                "max_bot_hops": 5,
            },
            headers=oh,
        )
        self.assertEqual(g_resp.status, 201)
        group = (await g_resp.json())["room"]
        gid = group["id"]
        self.assertEqual(group["kind"], "group")
        self.assertEqual(group["trigger_mode"], "mention_only")
        self.assertEqual(group["max_bot_hops"], 5)
        self.assertEqual(set(group["member_ids"]), {"owner", "bot_a"})

        # Non-owner forbidden from PATCH / members add/delete
        self.assertEqual(
            (await self.client.patch(f"/api/rooms/{gid}", json={"name": "hack"}, headers=ah)).status,
            403,
        )
        self.assertEqual(
            (await self.client.post(f"/api/rooms/{gid}/members", json={"principal_id": "bot_b"}, headers=ah)).status,
            403,
        )
        self.assertEqual(
            (await self.client.delete(f"/api/rooms/{gid}/members/bot_a", headers=ah)).status,
            403,
        )

        # Owner adds bot_b
        add_r = await self.client.post(f"/api/rooms/{gid}/members", json={"principal_id": "bot_b"}, headers=oh)
        self.assertEqual(add_r.status, 200)
        self.assertEqual(set((await add_r.json())["room"]["member_ids"]), {"owner", "bot_a", "bot_b"})

        async with (
            self.client.ws_connect("/ws", headers=ah) as ws_a,
            self.client.ws_connect("/ws", headers=bh) as ws_b,
        ):
            await self._recv_type(ws_a, "ready")
            await self._recv_type(ws_b, "ready")

            # 1) mention_only: bare message triggers NEITHER bot
            r1 = await self.client.post(
                f"/api/rooms/{gid}/messages",
                json={"parts": [{"type": "text", "text": "大家好"}]},
                headers=oh,
            )
            self.assertEqual(r1.status, 201)
            self.assertEqual((await r1.json())["dispatch_targets"], [])
            ev_a1 = await self._recv_type(ws_a, "message.created")
            ev_b1 = await self._recv_type(ws_b, "message.created")
            self.assertFalse(ev_a1["should_respond"])
            self.assertFalse(ev_b1["should_respond"])
            self.assertEqual(ev_a1["room_kind"], "group")
            self.assertEqual(ev_a1["room_id"], gid)

            # 2) mention_only: @bot_a triggers ONLY bot_a
            r2 = await self.client.post(
                f"/api/rooms/{gid}/messages",
                json={
                    "parts": [
                        {"type": "mention", "target_id": "bot_a", "label": "猫猫A"},
                        {"type": "text", "text": " 帮我看下"},
                    ]
                },
                headers=oh,
            )
            self.assertEqual((await r2.json())["dispatch_targets"], ["bot_a"])
            ev_a2 = await self._recv_type(ws_a, "message.created")
            ev_b2 = await self._recv_type(ws_b, "message.created")
            self.assertTrue(ev_a2["should_respond"])
            self.assertFalse(ev_b2["should_respond"])

            # 3) @bot_a /new -> handoff ONLY for bot_a, NO topic divider
            r_new_a = await self.client.post(
                f"/api/rooms/{gid}/messages",
                json={
                    "parts": [
                        {"type": "mention", "target_id": "bot_a", "label": "猫猫A"},
                        {"type": "text", "text": " /new"},
                    ]
                },
                headers=oh,
            )
            new_a_body = await r_new_a.json()
            self.assertEqual(new_a_body["command"]["name"], "new")
            self.assertEqual(new_a_body["dispatch_targets"], ["bot_a"])
            self.assertEqual(len(new_a_body["handoffs"]), 1)
            self.assertEqual(new_a_body["handoffs"][0]["target_principal_id"], "bot_a")
            self.assertEqual(new_a_body["handoffs"][0]["from_seq"], 1)
            # Trigger msg seq is 4 -> to_seq = 3
            self.assertEqual(new_a_body["handoffs"][0]["to_seq"], 3)
            sc_a = await self._recv_type(ws_a, "session.closed")
            self.assertEqual(sc_a["handoff"]["target_principal_id"], "bot_a")
            # bot_b has NO handoffs
            b_hofs = await self.client.get("/api/handoffs", headers=bh)
            self.assertEqual((await b_hofs.json())["handoffs"], [])

            # 4) Bare /new -> handoffs for BOTH bots + centered divider gray bar
            r_new_all = await self.client.post(
                f"/api/rooms/{gid}/messages",
                json={"parts": [{"type": "text", "text": "/new"}]},
                headers=oh,
            )
            new_all_body = await r_new_all.json()
            self.assertEqual(set(new_all_body["dispatch_targets"]), {"bot_a", "bot_b"})
            hofs_by_target = {h["target_principal_id"]: h for h in new_all_body["handoffs"]}
            self.assertEqual(set(hofs_by_target.keys()), {"bot_a", "bot_b"})
            # bot_a continues from seq 4 -> 4 (no overlap!); bot_b starts from seq 1 -> 4
            self.assertEqual(hofs_by_target["bot_a"]["from_seq"], 4)
            self.assertEqual(hofs_by_target["bot_a"]["to_seq"], 4)
            self.assertEqual(hofs_by_target["bot_b"]["from_seq"], 1)
            self.assertEqual(hofs_by_target["bot_b"]["to_seq"], 4)

            msgs_resp = await self.client.get(f"/api/rooms/{gid}/messages", headers=oh)
            all_msgs = (await msgs_resp.json())["messages"]
            divider_texts = [
                p.get("text")
                for m in all_msgs
                if m.get("sender_kind") == "system"
                for p in m.get("parts", [])
            ]
            self.assertIn("── 新话题开始 ──", divider_texts)

            # 5) @bot_b /stop triggers only bot_b
            r_stop_b = await self.client.post(
                f"/api/rooms/{gid}/messages",
                json={
                    "parts": [
                        {"type": "mention", "target_id": "bot_b", "label": "Bot Beta"},
                        {"type": "text", "text": " /stop"},
                    ]
                },
                headers=oh,
            )
            self.assertEqual((await r_stop_b.json())["dispatch_targets"], ["bot_b"])

            # 6) Switch to free_chat -> bare human message dispatches to BOTH
            patch_r = await self.client.patch(
                f"/api/rooms/{gid}",
                json={"trigger_mode": "free_chat", "name": "吹水群"},
                headers=oh,
            )
            self.assertEqual(patch_r.status, 200)
            self.assertEqual((await patch_r.json())["room"]["trigger_mode"], "free_chat")

            r_free = await self.client.post(
                f"/api/rooms/{gid}/messages",
                json={"parts": [{"type": "text", "text": "今天吃啥"}]},
                headers=oh,
            )
            self.assertEqual(set((await r_free.json())["dispatch_targets"]), {"bot_a", "bot_b"})

            # 7) Client-supplied bot_hop=0 is ignored; server tracks real hop_count
            r_spoof = await self.client.post(
                f"/api/rooms/{gid}/messages",
                json={"parts": [{"type": "text", "text": "我接话1"}], "bot_hop": 0},
                headers=ah,
            )
            self.assertEqual((await r_spoof.json())["message"]["bot_hop"], 1)

            # 8) Kick bot_b -> bot_b loses access (403)
            del_r = await self.client.delete(f"/api/rooms/{gid}/members/bot_b", headers=oh)
            self.assertEqual(del_r.status, 200)
            self.assertEqual((await self.client.get(f"/api/rooms/{gid}/messages", headers=bh)).status, 403)

    async def test_dual_echo_bot_5_round_brake_human_reset_and_pass(self) -> None:
        owner_tok = await self._pair_owner()
        bot_a_tok, _ = await self._create_agent(owner_tok, "echo_a", "回声A")
        bot_b_tok, _ = await self._create_agent(owner_tok, "echo_b", "回声B")
        oh = {"Authorization": f"Bearer {owner_tok}"}

        g_resp = await self.client.post(
            "/api/rooms",
            json={
                "kind": "group",
                "name": "刹车演练群",
                "member_ids": ["echo_a", "echo_b"],
                "trigger_mode": "free_chat",
                "max_bot_hops": 5,
            },
            headers=oh,
        )
        gid = (await g_resp.json())["room"]["id"]
        server_url = str(self.client.make_url("")).rstrip("/")

        bot_a = EchoBot(
            EchoBotConfig(
                server_url=server_url,
                token=bot_a_tok,
                agent_id="echo_a",
                prefix="[A]",
                reply_delay=0.02,
                mention_peer="echo_b",
                mention_peer_label="回声B",
            )
        )
        bot_b = EchoBot(
            EchoBotConfig(
                server_url=server_url,
                token=bot_b_tok,
                agent_id="echo_b",
                prefix="[B]",
                reply_delay=0.02,
                mention_peer="echo_a",
                mention_peer_label="回声A",
            )
        )
        task_a = asyncio.create_task(bot_a.run())
        task_b = asyncio.create_task(bot_b.run())
        try:
            # Wait briefly for both EchoBots to connect WS
            await asyncio.sleep(0.35)

            # First test [PASS] diving in free_chat: NO bubbles, hop_count remains 0!
            await self.client.post(
                f"/api/rooms/{gid}/messages",
                json={"parts": [{"type": "text", "text": "这段先潜水 [PASS]"}]},
                headers=oh,
            )
            await asyncio.sleep(0.3)
            self.assertEqual(bot_a.sent_count, 0)
            self.assertEqual(bot_b.sent_count, 0)
            self.assertGreaterEqual(bot_a.pass_count, 1)
            self.assertGreaterEqual(bot_b.pass_count, 1)
            room_row = self.app[DB_KEY].get_room(gid)
            self.assertEqual(int(room_row["hop_count"]), 0)

            # Now kick off ping-pong via explicit @echo_a in mention_only mode for deterministic 1-by-1 hops!
            await self.client.patch(f"/api/rooms/{gid}", json={"trigger_mode": "mention_only"}, headers=oh)
            await self.client.post(
                f"/api/rooms/{gid}/messages",
                json={
                    "parts": [
                        {"type": "mention", "target_id": "echo_a", "label": "回声A"},
                        {"type": "text", "text": " 开始接龙"},
                    ]
                },
                headers=oh,
            )

            # Wait for brake notice to land
            deadline = asyncio.get_running_loop().time() + 4.0
            brake_seen = False
            while asyncio.get_running_loop().time() < deadline:
                msgs = (await (await self.client.get(f"/api/rooms/{gid}/messages", headers=oh)).json())["messages"]
                notices = [
                    p.get("text", "")
                    for m in msgs
                    if m.get("sender_kind") == "system"
                    for p in m.get("parts", [])
                ]
                if any("已连续互动 5 轮，先歇会儿喵" in t for t in notices):
                    brake_seen = True
                    break
                await asyncio.sleep(0.08)

            self.assertTrue(brake_seen, "Expected 5-round hard brake notice")
            await asyncio.sleep(0.25)  # Confirm no extra runaway bubbles arrive

            msgs = (await (await self.client.get(f"/api/rooms/{gid}/messages", headers=oh)).json())["messages"]
            agent_msgs = [m for m in msgs if m.get("sender_kind") == "agent"]
            self.assertEqual(len(agent_msgs), 5)
            self.assertEqual([m["bot_hop"] for m in agent_msgs], [1, 2, 3, 4, 5])

            # Human message resets hop_count back to 0 so agents can reply again!
            await self.client.post(
                f"/api/rooms/{gid}/messages",
                json={
                    "parts": [
                        {"type": "mention", "target_id": "echo_b", "label": "回声B"},
                        {"type": "text", "text": " 继续聊聊"},
                    ]
                },
                headers=oh,
            )
            await asyncio.sleep(0.8)
            msgs_after = (await (await self.client.get(f"/api/rooms/{gid}/messages", headers=oh)).json())["messages"]
            agent_msgs_after = [m for m in msgs_after if m.get("sender_kind") == "agent"]
            self.assertEqual(len(agent_msgs_after), 10)  # Second cycle also braked cleanly at 5!
        finally:
            await bot_a.shutdown()
            await bot_b.shutdown()
            task_a.cancel()
            task_b.cancel()
            await asyncio.gather(task_a, task_b, return_exceptions=True)

    async def test_agy_bridge_respects_should_respond_and_group_blackboard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = BridgeConfig(
                server_url=str(self.client.make_url("")).rstrip("/"),
                agent_id="agy_test",
                token="tok_dummy",
                workspace_dir=root,
                sessions_dir=root / "sessions",
                cache_dir=root / "cache",
            )
            bridge = AgyBridge(cfg)
            # Event with should_respond=False must NOT enqueue a turn
            await bridge._handle_ws_event(
                {
                    "type": "message.created",
                    "room_id": "rm_g1",
                    "room_kind": "group",
                    "sender_display_name": "Owner",
                    "should_respond": False,
                    "message": {
                        "id": "m1",
                        "room_id": "rm_g1",
                        "seq": 1,
                        "sender_id": "owner",
                        "sender_kind": "human",
                        "parts": [{"type": "text", "text": "not for you"}],
                    },
                }
            )
            self.assertTrue(bridge._turn_queue.empty())

            # Event with should_respond=True enqueues cleanly
            await bridge._handle_ws_event(
                {
                    "type": "message.created",
                    "room_id": "rm_g1",
                    "room_kind": "group",
                    "room_name": "测试群",
                    "trigger_mode": "free_chat",
                    "sender_display_name": "Owner",
                    "should_respond": True,
                    "message": {
                        "id": "m2",
                        "room_id": "rm_g1",
                        "seq": 2,
                        "sender_id": "owner",
                        "sender_kind": "human",
                        "parts": [{"type": "text", "text": "hello group"}],
                    },
                }
            )
            self.assertEqual(bridge._turn_queue.qsize(), 1)
            await bridge.shutdown()


class TestStickerDownloadAndMetadata(AioHTTPTestCase):
    async def get_application(self) -> web.Application:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.sticker_bytes = b"\x89PNG\r\n\x1a\nsticker-demo"
        self.requested_paths: list[str] = []
        app = web.Application()

        async def handle_sticker(request: web.Request) -> web.Response:
            self.requested_paths.append(request.path)
            if request.headers.get("Authorization") != "Bearer tok_cat":
                return web.Response(status=401)
            pack = request.match_info["pack"]
            raw_file = request.match_info["file"]
            if pack == "pack-beta" and raw_file == "sub/fish.png":
                return web.Response(body=self.sticker_bytes, content_type="image/png")
            return web.Response(status=404)

        async def handle_messages(request: web.Request) -> web.Response:
            return web.json_response(
                {
                    "messages": [
                        {
                            "id": "m_prev",
                            "room_id": "rm_g1",
                            "seq": 1,
                            "sender_id": "fish",
                            "sender_kind": "agent",
                            "retracted": False,
                            "parts": [
                                {
                                    "type": "sticker",
                                    "pack": "pack-beta",
                                    "id": "s1",
                                    "file": "sub/fish.png",
                                    "label": "探头",
                                }
                            ],
                        }
                    ]
                }
            )

        app.router.add_get("/api/stickers/{pack}/{file:.+}", handle_sticker)
        app.router.add_get("/api/rooms/{id}/messages", handle_messages)
        return app

    async def tearDownAsync(self) -> None:
        await super().tearDownAsync()
        self._tmpdir.cleanup()

    async def test_agy_bridge_downloads_sticker_and_passes_metadata(self) -> None:
        root = Path(self._tmpdir.name)
        cfg = BridgeConfig(
            server_url=str(self.client.make_url("")).rstrip("/"),
            agent_id="cat",
            token="tok_cat",
            workspace_dir=root,
            sessions_dir=root / "sessions",
            cache_dir=root / "cache",
            wait_for_stt=False,
        )
        bridge = AgyBridge(cfg)
        try:
            bridge._principal_names["fish"] = "Bot Beta"
            event = {
                "room_id": "rm_g1",
                "room_kind": "group",
                "room_name": "猫鱼茶话会",
                "trigger_mode": "free_chat",
                "sender_display_name": "Bot Beta",
                "message": {
                    "id": "m2",
                    "room_id": "rm_g1",
                    "seq": 2,
                    "sender_id": "fish",
                    "sender_kind": "agent",
                    "parts": [
                        {
                            "type": "sticker",
                            "pack": "pack-beta",
                            "id": "s1",
                            "file": "sub/fish.png",
                            "label": "探头",
                        }
                    ],
                },
            }
            prompt = await bridge._assemble_prompt(event)
            self.assertIn("[表情包: 探头 | pack=pack-beta id=s1 file=sub/fish.png | 本地路径:", prompt)
            self.assertIn("[表情: 探头 | pack=pack-beta id=s1 file=sub/fish.png | 本地路径:", prompt)
            self.assertEqual(len(self.requested_paths), 1, "sticker should be cached after first download")
            cached = cfg.agent_cache_dir / "stickers" / "pack-beta" / "sub" / "fish.png"
            self.assertTrue(cached.is_file())
            self.assertEqual(cached.read_bytes(), self.sticker_bytes)
            # Traversal attempts must be rejected locally without hitting the server
            self.assertIsNone(await bridge._download_sticker("pack-beta", "../secret.png"))
            self.assertIsNone(await bridge._download_sticker("../bad", "fish.png"))
            self.assertEqual(len(self.requested_paths), 1)
        finally:
            await bridge.shutdown()


if __name__ == "__main__":
    unittest.main()
