"""Tests for Wave 1 features: message reactions, poke (silent piggyback, wake, DND push), and MCP tools."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from aiohttp import ClientSession, WSMsgType, web

from adapters.agentchat_mcp import AgentChatClient, AgentChatMcpServer
from adapters.agy_bridge import AgyBridge, BridgeConfig
from server.app import DB_KEY, create_app
from server.auth import create_pairing_code, generate_agent_token, hash_token, pair_device_with_code
from server.config import AppConfig, KnockConfig


class Wave1IntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "data"
        self.web_dir = self.root / "web"
        self.ws_a = self.root / "ws_a"
        self.ws_b = self.root / "ws_b"
        for d in (self.data_dir, self.web_dir, self.ws_a, self.ws_b):
            d.mkdir(parents=True, exist_ok=True)

        self.config = AppConfig(
            host="127.0.0.1",
            port=0,
            data_dir=self.data_dir,
            web_dir=self.web_dir,
            knock=KnockConfig(
                enabled=True,
                quiet_hours_start="23:00",
                quiet_hours_end="08:00",
                max_per_hour=5,
                max_per_day=20,
            ),
            agents=(
                {
                    "id": "cat_a",
                    "display_name": "Cat A",
                    "meta": {"poke_suffix": "的紫粉耳朵"},
                    "bridge": {"workspace_dir": str(self.ws_a)},
                },
                {
                    "id": "fish_b",
                    "display_name": "Fish B",
                    "bridge": {"workspace_dir": str(self.ws_b)},
                },
            ),
        )
        self.app = create_app(self.config)
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, host="127.0.0.1", port=0)
        await self.site.start()
        sock = self.site._server.sockets[0].getsockname()  # type: ignore[union-attr]
        self.base_url = f"http://127.0.0.1:{sock[1]}"

        db = self.app[DB_KEY]
        self.cat_token = generate_agent_token()
        db.set_principal_token_hash("cat_a", hash_token(self.cat_token))
        self.fish_token = generate_agent_token()
        db.set_principal_token_hash("fish_b", hash_token(self.fish_token))
        issued = create_pairing_code(db, ttl_seconds=300)
        self.owner_token, _ = pair_device_with_code(db, raw_code=issued["code"], device_name="Phone")
        dm_a, _ = db.ensure_dm_room("owner", "cat_a", peer_id="cat_a")
        self.dm_a_id = str(dm_a["id"])
        grp = db.create_group_room(name="Tea", member_ids=["owner", "cat_a", "fish_b"], trigger_mode="free_chat")
        self.group_id = str(grp["id"])
        self.http = ClientSession(trust_env=False)

    async def asyncTearDown(self) -> None:
        await self.http.close()
        await self.runner.cleanup()
        self._tmp.cleanup()

    def _hdr(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    async def _recv_until(self, ws: Any, predicate: Any, *, timeout: float = 4.0) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            self.assertGreater(remaining, 0, "Timed out waiting for WS event")
            msg = await asyncio.wait_for(ws.receive(), timeout=remaining)
            self.assertEqual(msg.type, WSMsgType.TEXT)
            payload = json.loads(msg.data)
            if predicate(payload):
                return payload

    async def test_reactions_toggle_allowlist_acl_and_no_seq_or_hop_bump(self) -> None:
        async with self.http.ws_connect(f"{self.base_url}/ws", headers=self._hdr(self.owner_token)) as ws:
            await self._recv_until(ws, lambda e: e.get("type") == "ready")

            async with self.http.post(
                f"{self.base_url}/api/rooms/{self.group_id}/messages",
                headers=self._hdr(self.owner_token),
                json={"parts": [{"type": "text", "text": "hello wave 1"}]},
            ) as r:
                self.assertEqual(r.status, 201)
                msg = (await r.json())["message"]
            msg_id = msg["id"]
            initial_room = self.app[DB_KEY].get_room(self.group_id)
            assert initial_room is not None
            initial_seq = int(initial_room["last_seq"])
            initial_hop = int(initial_room["hop_count"])

            # Reject disallowed emoji
            async with self.http.post(
                f"{self.base_url}/api/rooms/{self.group_id}/messages/{msg_id}/reactions",
                headers=self._hdr(self.owner_token),
                json={"emoji": "💀"},
            ) as r:
                self.assertEqual(r.status, 400)

            # Owner reacts ❤️ -> WS broadcasts message.reactions.updated
            async with self.http.post(
                f"{self.base_url}/api/rooms/{self.group_id}/messages/{msg_id}/reactions",
                headers=self._hdr(self.owner_token),
                json={"emoji": "❤️"},
            ) as r:
                self.assertEqual(r.status, 200)
                data = await r.json()
                self.assertTrue(data["active"])
                self.assertTrue(data["changed"])
                self.assertEqual(data["reactions"], [{"emoji": "❤️", "count": 1, "principal_ids": ["owner"]}])

            ws_ev = await self._recv_until(ws, lambda e: e.get("type") == "message.reactions.updated")
            self.assertEqual(ws_ev["message_id"], msg_id)
            self.assertEqual(ws_ev["reactions"][0]["count"], 1)

            # Agent reacts via MCP react_message tool
            mcp_client = AgentChatClient(self.base_url, self.cat_token, default_room_id=self.group_id)
            mcp = AgentChatMcpServer(mcp_client)
            r_mcp = await asyncio.to_thread(mcp.call_tool, "react_message", {"message_id": msg_id, "emoji": "🐾"})
            self.assertFalse(r_mcp["isError"])
            r_mcp2 = await asyncio.to_thread(
                mcp.call_tool, "react_message", {"message_id": msg_id, "emoji": "❤️", "action": "add"}
            )
            self.assertFalse(r_mcp2["isError"])

            # Batched GET messages returns aggregated reactions in allowlist order
            async with self.http.get(
                f"{self.base_url}/api/rooms/{self.group_id}/messages",
                headers=self._hdr(self.owner_token),
            ) as r:
                listed = (await r.json())["messages"]
            target_msg = next(m for m in listed if m["id"] == msg_id)
            self.assertEqual(
                target_msg["reactions"],
                [
                    {"emoji": "❤️", "count": 2, "principal_ids": ["owner", "cat_a"]},
                    {"emoji": "🐾", "count": 1, "principal_ids": ["cat_a"]},
                ],
            )

            # Owner toggles ❤️ off
            async with self.http.post(
                f"{self.base_url}/api/rooms/{self.group_id}/messages/{msg_id}/reactions",
                headers=self._hdr(self.owner_token),
                json={"emoji": "❤️"},
            ) as r:
                self.assertEqual(r.status, 200)
                toggled = await r.json()
                self.assertFalse(toggled["active"])
                self.assertEqual(toggled["reactions"][0]["principal_ids"], ["cat_a"])

            # Non-member cannot react to DM room
            async with self.http.post(
                f"{self.base_url}/api/rooms/{self.dm_a_id}/messages",
                headers=self._hdr(self.owner_token),
                json={"parts": [{"type": "text", "text": "private"}]},
            ) as r:
                priv_msg_id = (await r.json())["message"]["id"]
            async with self.http.post(
                f"{self.base_url}/api/rooms/{self.dm_a_id}/messages/{priv_msg_id}/reactions",
                headers=self._hdr(self.fish_token),
                json={"emoji": "👍"},
            ) as r:
                self.assertEqual(r.status, 403)

            # Reactions never bump rooms.last_seq or hop_count
            after_room = self.app[DB_KEY].get_room(self.group_id)
            assert after_room is not None
            self.assertEqual(int(after_room["last_seq"]), initial_seq)
            self.assertEqual(int(after_room["hop_count"]), initial_hop)

            # Retracted message rejects reactions (409)
            async with self.http.post(
                f"{self.base_url}/api/rooms/{self.group_id}/messages/{msg_id}/retract",
                headers=self._hdr(self.owner_token),
            ) as r:
                self.assertEqual(r.status, 200)
            async with self.http.post(
                f"{self.base_url}/api/rooms/{self.group_id}/messages/{msg_id}/reactions",
                headers=self._hdr(self.owner_token),
                json={"emoji": "😂"},
            ) as r:
                self.assertEqual(r.status, 409)

    async def test_poke_suffix_cooldown_wake_dnd_and_mcp(self) -> None:
        async with self.http.ws_connect(f"{self.base_url}/ws", headers=self._hdr(self.owner_token)) as owner_ws, \
                   self.http.ws_connect(f"{self.base_url}/ws", headers=self._hdr(self.cat_token)) as cat_ws:
            await self._recv_until(owner_ws, lambda e: e.get("type") == "ready")
            await self._recv_until(cat_ws, lambda e: e.get("type") == "ready")

            # Silent DM poke uses config.agents[].meta.poke_suffix even without DB meta sync
            async with self.http.post(
                f"{self.base_url}/api/rooms/{self.dm_a_id}/poke",
                headers=self._hdr(self.owner_token),
                json={},
            ) as r:
                self.assertEqual(r.status, 201)
                data = await r.json()
                self.assertEqual(data["poke"]["target_id"], "cat_a")
                self.assertFalse(data["poke"]["woke_agent"])
                self.assertFalse(data["force_notify"])
                self.assertIn("的紫粉耳朵", data["poke"]["text"])

            ev_cat = await self._recv_until(cat_ws, lambda e: e.get("type") == "message.created" and e.get("source") == "poke")
            self.assertFalse(ev_cat["should_respond"])
            self.assertFalse(ev_cat.get("wake_agent", False))

            # Immediate repeat hits 4s cooldown (429)
            async with self.http.post(
                f"{self.base_url}/api/rooms/{self.dm_a_id}/poke",
                headers=self._hdr(self.owner_token),
                json={"target_id": "cat_a"},
            ) as r:
                self.assertEqual(r.status, 429)

            # Group requires target_id; human explicit wake_agent=True wakes only target agent
            async with self.http.post(
                f"{self.base_url}/api/rooms/{self.group_id}/poke",
                headers=self._hdr(self.owner_token),
                json={},
            ) as r:
                self.assertEqual(r.status, 400)

            async with self.http.post(
                f"{self.base_url}/api/rooms/{self.group_id}/poke",
                headers=self._hdr(self.owner_token),
                json={"target_id": "cat_a", "wake_agent": True},
            ) as r:
                self.assertEqual(r.status, 201)
                woke = await r.json()
                self.assertTrue(woke["poke"]["woke_agent"])

            ev_wake = await self._recv_until(
                cat_ws,
                lambda e: e.get("type") == "message.created"
                and e.get("source") == "poke"
                and e.get("room_id") == self.group_id,
            )
            self.assertTrue(ev_wake["should_respond"])
            self.assertTrue(ev_wake["wake_agent"])

            # Agent poking owner via MCP outside quiet hours -> force_notify=True
            mcp_client = AgentChatClient(self.base_url, self.cat_token, default_room_id=self.dm_a_id)
            mcp = AgentChatMcpServer(mcp_client)
            with mock.patch("server.api.is_in_quiet_hours", return_value=False):
                res_day = await asyncio.to_thread(mcp.call_tool, "poke", {})
                self.assertFalse(res_day["isError"])
                day_payload = json.loads(res_day["content"][0]["text"])
                self.assertTrue(day_payload["force_notify"])
                self.assertFalse(day_payload["poke"]["woke_agent"])

            # Agent poking owner in group during quiet hours -> force_notify=False
            with mock.patch("server.api.is_in_quiet_hours", return_value=True):
                async with self.http.post(
                    f"{self.base_url}/api/rooms/{self.group_id}/poke",
                    headers=self._hdr(self.cat_token),
                    json={"target_id": "owner"},
                ) as r:
                    self.assertEqual(r.status, 201)
                    self.assertFalse((await r.json())["force_notify"])

            # Agent trying to wake another agent is silently downgraded to wake_agent=False (no loops!)
            async with self.http.post(
                f"{self.base_url}/api/rooms/{self.group_id}/poke",
                headers=self._hdr(self.cat_token),
                json={"target_id": "fish_b", "wake_agent": True},
            ) as r:
                self.assertEqual(r.status, 201)
                self.assertFalse((await r.json())["poke"]["woke_agent"])

            # Hop count stays 0 throughout all pokes
            grp_row = self.app[DB_KEY].get_room(self.group_id)
            assert grp_row is not None
            self.assertEqual(int(grp_row["hop_count"]), 0)

    async def test_bridge_dm_silent_poke_piggyback(self) -> None:
        cfg = BridgeConfig(
            server_url=self.base_url,
            agent_id="cat_a",
            token=self.cat_token,
            workspace_dir=self.ws_a,
            sessions_dir=self.root / "sessions",
            cache_dir=self.root / "cache",
        )
        bridge = AgyBridge(cfg)
        poke_event = {
            "type": "message.created",
            "room_id": self.dm_a_id,
            "room_kind": "dm",
            "source": "poke",
            "wake_agent": False,
            "should_respond": False,
            "poke_meta": {
                "actor_id": "owner",
                "target_id": "cat_a",
                "text": "Owner 拍了拍「Cat A」的紫粉耳朵",
            },
            "message": {
                "id": "msg_p1",
                "seq": 1,
                "sender_id": "system",
                "sender_kind": "system",
                "parts": [{"type": "notice", "level": "info", "text": "Owner 拍了拍「Cat A」的紫粉耳朵"}],
            },
        }
        await bridge._handle_ws_event(poke_event)
        await bridge._handle_ws_event(poke_event)
        # Silent poke must NOT enqueue any LLM turn
        self.assertTrue(bridge._turn_queue.empty())

        # Next real human message piggybacks the merged count and clears the buffer
        human_event = {
            "type": "message.created",
            "room_id": self.dm_a_id,
            "room_kind": "dm",
            "sender_display_name": "Owner",
            "message": {
                "id": "msg_h1",
                "seq": 2,
                "sender_id": "owner",
                "sender_kind": "human",
                "parts": [{"type": "text", "text": "晚安"}],
            },
        }
        prompt1 = await bridge._assemble_prompt(human_event)
        self.assertIn("[刚刚的互动: Owner 拍了拍「Cat A」的紫粉耳朵 ×2]", prompt1)
        self.assertIn("晚安", prompt1)

        prompt2 = await bridge._assemble_prompt(human_event)
        self.assertNotIn("刚刚的互动", prompt2)

    async def test_update_poke_suffix_self_only_preserves_meta_and_overrides_config(self) -> None:
        # Seed an extra meta key to prove update_poke_suffix merges rather than overwrites meta.
        db = self.app[DB_KEY]
        db.update_principal(
            "cat_a",
            {"meta_json": json.dumps({"models": ["gemini-2.5-pro"], "poke_suffix": "旧后缀"}, ensure_ascii=False)},
        )
        mcp_client = AgentChatClient(self.base_url, self.cat_token, default_room_id=self.dm_a_id)
        mcp = AgentChatMcpServer(mcp_client)

        # Reject too-long suffix
        too_long = await asyncio.to_thread(mcp.call_tool, "update_poke_suffix", {"suffix": "啊" * 25})
        self.assertTrue(too_long["isError"])

        # Reject forbidden field via PATCH /api/me/profile directly
        async with self.http.patch(
            f"{self.base_url}/api/me/profile",
            headers=self._hdr(self.cat_token),
            json={"poke_suffix": "的小呆毛", "meta": {"evil": True}},
        ) as r:
            self.assertEqual(r.status, 403)

        # Update suffix live via MCP tool
        upd = await asyncio.to_thread(mcp.call_tool, "update_poke_suffix", {"suffix": "的小呆毛"})
        self.assertFalse(upd["isError"])
        upd_data = json.loads(upd["content"][0]["text"])
        self.assertEqual(upd_data["poke_suffix"], "的小呆毛")
        self.assertEqual(upd_data["principal"]["meta"]["models"], ["gemini-2.5-pro"])

        # Poke immediately reflects the new suffix
        async with self.http.post(
            f"{self.base_url}/api/rooms/{self.dm_a_id}/poke",
            headers=self._hdr(self.owner_token),
            json={},
        ) as r:
            self.assertEqual(r.status, 201)
            self.assertIn("的小呆毛", (await r.json())["poke"]["text"])

        # Clear overrides config.agents[].meta.poke_suffix ("的紫粉耳朵") cleanly
        clr = await asyncio.to_thread(mcp.call_tool, "update_poke_suffix", {"clear": True})
        self.assertFalse(clr["isError"])
        self.assertEqual(json.loads(clr["content"][0]["text"])["poke_suffix"], "")
        async with self.http.post(
            f"{self.base_url}/api/rooms/{self.group_id}/poke",
            headers=self._hdr(self.owner_token),
            json={"target_id": "cat_a"},
        ) as r:
            self.assertEqual(r.status, 201)
            text = (await r.json())["poke"]["text"]
            self.assertNotIn("的小呆毛", text)
            self.assertNotIn("的紫粉耳朵", text)

    async def test_reactions_visible_in_search_blackboard_and_dm_piggyback(self) -> None:
        # Post a message in DM and group, add ❤️ reaction to both
        async with self.http.post(
            f"{self.base_url}/api/rooms/{self.dm_a_id}/messages",
            headers=self._hdr(self.cat_token),
            json={"parts": [{"type": "text", "text": "接好啦喵"}]},
        ) as r:
            self.assertEqual(r.status, 201)
            dm_msg_id = (await r.json())["message"]["id"]

        async with self.http.post(
            f"{self.base_url}/api/rooms/{self.dm_a_id}/messages/{dm_msg_id}/reactions",
            headers=self._hdr(self.owner_token),
            json={"emoji": "❤️", "action": "add"},
        ) as r:
            self.assertEqual(r.status, 200)
            dm_reactions = (await r.json())["reactions"]

        # search_messages returns aggregated reactions
        async with self.http.get(
            f"{self.base_url}/api/rooms/{self.dm_a_id}/search?q=接好啦喵",
            headers=self._hdr(self.cat_token),
        ) as r:
            self.assertEqual(r.status, 200)
            hits = (await r.json())["results"]
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["message"]["reactions"][0]["emoji"], "❤️")
            self.assertEqual(hits[0]["message"]["reactions"][0]["count"], 1)

        # Bridge buffers silent reaction updates for DM piggyback without waking a turn
        cfg = BridgeConfig(
            server_url=self.base_url,
            agent_id="cat_a",
            token=self.cat_token,
            workspace_dir=self.ws_a,
            sessions_dir=self.root / "sessions_rx",
            cache_dir=self.root / "cache_rx",
        )
        bridge = AgyBridge(cfg)
        bridge._principal_names["owner"] = "Owner"
        try:
            await bridge._handle_ws_event(
                {
                    "type": "message.reactions.updated",
                    "room_id": self.dm_a_id,
                    "message_id": dm_msg_id,
                    "reactions": dm_reactions,
                }
            )
            self.assertEqual(bridge._pending_reactions[self.dm_a_id][0]["message_id"], dm_msg_id)
            dm_prompt = await bridge._assemble_prompt(
                {
                    "type": "message.created",
                    "room_id": self.dm_a_id,
                    "room_kind": "dm",
                    "sender_display_name": "Owner",
                    "message": {
                        "id": "msg_next_dm",
                        "sender_id": "owner",
                        "sender_kind": "human",
                        "parts": [{"type": "text", "text": "晚安喵"}],
                    },
                }
            )
            self.assertIn("[近期表情回应:", dm_prompt)
            self.assertIn(dm_msg_id, dm_prompt)
            self.assertIn("❤️×1(Owner)", dm_prompt)
            self.assertNotIn(self.dm_a_id, bridge._pending_reactions)

            # Group blackboard includes message id and reaction suffix
            async with self.http.post(
                f"{self.base_url}/api/rooms/{self.group_id}/messages",
                headers=self._hdr(self.owner_token),
                json={"parts": [{"type": "text", "text": "群聊测试消息"}]},
            ) as r:
                grp_msg = (await r.json())["message"]
            grp_msg_id = grp_msg["id"]
            async with self.http.post(
                f"{self.base_url}/api/rooms/{self.group_id}/messages/{grp_msg_id}/reactions",
                headers=self._hdr(self.owner_token),
                json={"emoji": "🐾", "action": "add"},
            ) as r:
                self.assertEqual(r.status, 200)

            grp_prompt = await bridge._assemble_prompt(
                {
                    "type": "message.created",
                    "room_id": self.group_id,
                    "room_kind": "group",
                    "room_name": "猫鱼茶话会",
                    "trigger_mode": "free_chat",
                    "sender_display_name": "Owner",
                    "message": {
                        "id": "msg_grp_trigger",
                        "seq": int(grp_msg["seq"]) + 1,
                        "sender_id": "owner",
                        "sender_kind": "human",
                        "parts": [{"type": "text", "text": "继续聊"}],
                    },
                }
            )
            self.assertIn(f"[id={grp_msg_id} | Owner]: 群聊测试消息 [反应: 🐾×1]", grp_prompt)
            self.assertIn("[id=msg_grp_trigger | Owner]: 继续聊", grp_prompt)
        finally:
            if bridge._http is not None and not bridge._http.closed:
                await bridge._http.close()


if __name__ == "__main__":
    unittest.main()
