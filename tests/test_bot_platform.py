"""Tests for pluggable Bot platform base: roles, self-registered /commands, inline actions, Bot SDK & CRUD ACL."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from aiohttp import ClientSession, web

from adapters.agentchat_mcp import AgentChatClient, AgentChatMcpServer
from adapters.bot_sdk import ActionContext, AgentChatBot, CommandContext
from server.app import DB_KEY, create_app
from server.auth import create_pairing_code, generate_agent_token, hash_token, pair_device_with_code
from server.config import AppConfig, JobsConfig


class BotPlatformTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.data_dir = root / "data"
        self.web_dir = root / "web"
        self.web_dir.mkdir(parents=True)
        (self.web_dir / "index.html").write_text("<h1>test</h1>", encoding="utf-8")
        self.ws_a = root / "ws_a"
        self.ws_a.mkdir()

        self.config = AppConfig(
            data_dir=self.data_dir,
            web_dir=self.web_dir,
            jobs=JobsConfig(enabled=False, internal_bind="127.0.0.1", internal_port=0),
            agents=({"id": "cat_a", "display_name": "星光猫猫", "bridge": {"workspace_dir": str(self.ws_a)}},),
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
        db.ensure_principal("cat_b", kind="agent", display_name="大肥鱼")
        self.cat_b_token = generate_agent_token()
        db.set_principal_token_hash("cat_b", hash_token(self.cat_b_token))
        issued = create_pairing_code(db, ttl_seconds=300)
        self.owner_token, _ = pair_device_with_code(db, raw_code=issued["code"], device_name="Phone")
        self.dm_a_id = str(db.ensure_dm_room("owner", "cat_a", peer_id="cat_a")[0]["id"])
        self.http = ClientSession(trust_env=False)

    async def asyncTearDown(self) -> None:
        await self.http.close()
        await self.runner.cleanup()
        self._tmp.cleanup()

    def _hdr(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    async def test_bot_crud_permissions_mcp_and_safe_delete(self) -> None:
        mcp = AgentChatMcpServer(
            AgentChatClient(self.base_url, self.cat_token, default_room_id=self.dm_a_id)
        )

        # AI agent can create, list, edit, and delete a role=bot principal via MCP
        c_res = await asyncio.to_thread(
            mcp.call_tool,
            "create_bot",
            {"bot_id": "helper_empty", "display_name": "空壳小Bot", "avatar_emoji": "🤖", "description": "demo"},
        )
        self.assertFalse(c_res["isError"])
        created = json.loads(c_res["content"][0]["text"])
        bot_token = created["token"]
        self.assertEqual(created["principal"]["role"], "bot")

        # AI agent CANNOT create a full AI teammate or touch another AI teammate
        async with self.http.post(
            f"{self.base_url}/api/principals",
            headers=self._hdr(self.cat_token),
            json={"id": "evil_ai", "display_name": "Evil", "role": "agent"},
        ) as r:
            self.assertEqual(r.status, 403)
        async with self.http.delete(
            f"{self.base_url}/api/principals/cat_b",
            headers=self._hdr(self.cat_token),
        ) as r:
            self.assertEqual(r.status, 403)

        # Script bot CANNOT manage any principals
        async with self.http.post(
            f"{self.base_url}/api/principals",
            headers=self._hdr(bot_token),
            json={"id": "sub_bot", "display_name": "Sub", "role": "bot"},
        ) as r:
            self.assertEqual(r.status, 403)
        async with self.http.delete(
            f"{self.base_url}/api/principals/helper_empty",
            headers=self._hdr(bot_token),
        ) as r:
            self.assertEqual(r.status, 403)

        # Update & list via MCP
        u_res = await asyncio.to_thread(
            mcp.call_tool,
            "update_bot",
            {"bot_id": "helper_empty", "display_name": "改名小Bot", "enabled": False},
        )
        self.assertFalse(u_res["isError"])
        self.assertEqual(json.loads(u_res["content"][0]["text"])["principal"]["display_name"], "改名小Bot")

        l_res = await asyncio.to_thread(mcp.call_tool, "list_bots", {})
        self.assertFalse(l_res["isError"])
        self.assertEqual(json.loads(l_res["content"][0]["text"])["count"], 1)

        # Bot with NO messages is physically deleted
        d_res = await asyncio.to_thread(mcp.call_tool, "delete_bot", {"bot_id": "helper_empty"})
        self.assertFalse(d_res["isError"])
        self.assertEqual(json.loads(d_res["content"][0]["text"])["mode"], "deleted")
        self.assertIsNone(self.app[DB_KEY].get_principal("helper_empty"))

        # Bot WITH message history is safely archived (hidden from lists, token wiped, message preserved)
        async with self.http.post(
            f"{self.base_url}/api/principals",
            headers=self._hdr(self.owner_token),
            json={"id": "helper_hist", "display_name": "历史Bot", "role": "bot"},
        ) as r:
            self.assertEqual(r.status, 201)
            hist_data = await r.json()
            hist_token = hist_data["token"]
            hist_dm = hist_data["room"]["id"]

        async with self.http.post(
            f"{self.base_url}/api/rooms/{hist_dm}/messages",
            headers=self._hdr(hist_token),
            json={"parts": [{"type": "text", "text": "留一条历史记录"}]},
        ) as r:
            self.assertEqual(r.status, 201)

        async with self.http.delete(
            f"{self.base_url}/api/principals/helper_hist",
            headers=self._hdr(self.owner_token),
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual((await r.json())["mode"], "archived")

        # Archived bot disappears from list_principals and cannot auth anymore
        async with self.http.get(
            f"{self.base_url}/api/principals",
            headers=self._hdr(self.owner_token),
        ) as r:
            ids = [p["id"] for p in (await r.json())["principals"]]
            self.assertNotIn("helper_hist", ids)
        async with self.http.get(
            f"{self.base_url}/api/me",
            headers=self._hdr(hist_token),
        ) as r:
            self.assertEqual(r.status, 401)
        # History remains intact in SQLite
        self.assertEqual(len(self.app[DB_KEY].list_messages(hist_dm)), 1)

    async def test_bot_sdk_custom_command_routing_free_chat_silence_and_action_edit(self) -> None:
        # Owner creates a script bot and puts it into a free_chat group with cat_a
        async with self.http.post(
            f"{self.base_url}/api/principals",
            headers=self._hdr(self.owner_token),
            json={"id": "sys_bot", "display_name": "小窝管家", "role": "bot"},
        ) as r:
            self.assertEqual(r.status, 201)
            bot_token = (await r.json())["token"]

        db = self.app[DB_KEY]
        grp = db.create_group_room(
            name="吹水测试群",
            member_ids=["owner", "cat_a", "sys_bot"],
            creator_id="owner",
            trigger_mode="free_chat",
        )
        grp_id = str(grp["id"])

        # Start real AgentChatBot SDK instance
        bot = AgentChatBot(server_url=self.base_url, token=bot_token)
        clicks = []

        @bot.command("ping", description="测试延迟")
        async def cmd_ping(ctx: CommandContext) -> None:
            await ctx.reply(
                f"pong:{ctx.args}",
                buttons=[{"id": "refresh", "label": "刷新", "style": "primary"}],
            )

        @bot.on_action("refresh")
        async def act_refresh(ctx: ActionContext) -> None:
            clicks.append(ctx.action_id)
            await ctx.edit(
                "pong:已刷新",
                buttons=[{"id": "refresh", "label": "再次刷新", "style": "primary"}],
            )

        bot_task = asyncio.create_task(bot.run_forever())
        try:
            # Wait for bot to connect and self-register /ping
            for _ in range(40):
                p = db.get_principal("sys_bot")
                meta = db._parse_principal_meta(p["meta_json"]) if p else {}
                if meta.get("commands"):
                    break
                await asyncio.sleep(0.05)

            # 1. Ordinary free_chat chatter: wakes cat_a ONLY, does NOT wake sys_bot
            async with self.http.post(
                f"{self.base_url}/api/rooms/{grp_id}/messages",
                headers=self._hdr(self.owner_token),
                json={"parts": [{"type": "text", "text": "今晚吃啥呀"}]},
            ) as r:
                self.assertEqual(r.status, 201)
                d1 = (await r.json())["dispatch_targets"]
                self.assertEqual(d1, ["cat_a"])

            # 2. Custom /ping command: routes strictly to sys_bot, does NOT wake cat_a
            async with self.http.post(
                f"{self.base_url}/api/rooms/{grp_id}/messages",
                headers=self._hdr(self.owner_token),
                json={"parts": [{"type": "text", "text": "/ping hello"}]},
            ) as r:
                self.assertEqual(r.status, 201)
                d2 = (await r.json())["dispatch_targets"]
                self.assertEqual(d2, ["sys_bot"])

            # Wait for bot reply message with inline button
            bot_msg = None
            for _ in range(40):
                msgs = db.list_messages(grp_id)
                found = [m for m in msgs if str(m["sender_id"]) == "sys_bot"]
                if found:
                    bot_msg = found[-1]
                    break
                await asyncio.sleep(0.05)
            assert bot_msg is not None
            bot_msg_id = str(bot_msg["id"])
            parts = json.loads(bot_msg["parts_json"])
            self.assertEqual(parts[0]["text"], "pong:hello")
            self.assertEqual(parts[1]["type"], "actions")
            # Script bot message in free_chat MUST NOT wake cat_a
            last_seq_before_click = int(bot_msg["seq"])

            # 3. Click inline button -> bot edits message IN PLACE (seq unchanged, version bumped)
            async with self.http.post(
                f"{self.base_url}/api/rooms/{grp_id}/messages/{bot_msg_id}/action",
                headers=self._hdr(self.owner_token),
                json={"action_id": "refresh"},
            ) as r:
                self.assertEqual(r.status, 200)
                self.assertTrue((await r.json())["delivered"])

            for _ in range(40):
                cur = db.get_message(bot_msg_id)
                if cur is not None and "已刷新" in str(cur["parts_json"]):
                    break
                await asyncio.sleep(0.05)

            updated = db.get_message(bot_msg_id)
            assert updated is not None
            self.assertEqual(clicks, ["refresh"])
            self.assertEqual(int(updated["seq"]), last_seq_before_click)
            self.assertGreaterEqual(int(updated["version"]), 2)
            self.assertIn("pong:已刷新", str(updated["parts_json"]))

            # 4. Also verify bot posting directly does NOT wake AI teammate in free_chat
            async with self.http.post(
                f"{self.base_url}/api/rooms/{grp_id}/messages",
                headers=self._hdr(bot_token),
                json={"parts": [{"type": "text", "text": "定时天气播报：晴"}]},
            ) as r:
                self.assertEqual(r.status, 201)
                self.assertEqual((await r.json())["dispatch_targets"], [])
        finally:
            bot.stop()
            bot_task.cancel()
            try:
                await bot_task
            except asyncio.CancelledError:
                pass

    def test_parse_reply_mentions_flag_cases(self) -> None:
        from adapters.bot_sdk import parse_reply_mentions_flag

        self.assertEqual(parse_reply_mentions_flag(""), ("", []))
        self.assertEqual(parse_reply_mentions_flag("米饭 面条"), ("米饭 面条", []))
        self.assertEqual(parse_reply_mentions_flag("--at me"), ("", ["me"]))
        self.assertEqual(parse_reply_mentions_flag("米饭 面条 --at all"), ("米饭 面条", ["all"]))
        self.assertEqual(
            parse_reply_mentions_flag("a b --at cat_a，大肥鱼,cat_a --at me"),
            ("a b", ["cat_a", "大肥鱼", "me"]),
        )
        self.assertEqual(
            parse_reply_mentions_flag("--at=cat_a hello world"),
            ("hello world", ["cat_a"]),
        )
        # `--` terminates flag parsing so literal `--at` stays in args
        self.assertEqual(
            parse_reply_mentions_flag("opt --at cat_a -- literal --at notflag"),
            ("opt literal --at notflag", ["cat_a"]),
        )
        # Trailing dangling `--at` without value is safely dropped
        self.assertEqual(parse_reply_mentions_flag("hello --at"), ("hello", []))

    async def test_bot_sdk_at_flag_e2e_and_owner_room_events(self) -> None:
        ws_url = self.base_url.replace("http://", "ws://") + "/ws"
        async with self.http.ws_connect(ws_url, headers=self._hdr(self.owner_token)) as owner_ws:
            await owner_ws.receive_json()  # ready

            # Create bot -> owner receives real-time room.created for its DM room
            async with self.http.post(
                f"{self.base_url}/api/principals",
                headers=self._hdr(self.owner_token),
                json={"id": "pick_bot", "display_name": "点餐姬", "role": "bot"},
            ) as r:
                self.assertEqual(r.status, 201)
                created = await r.json()
                bot_token = created["token"]
                bot_dm_id = created["room"]["id"]

            got_room_created = False
            for _ in range(8):
                ev = await owner_ws.receive_json(timeout=2.0)
                if ev.get("type") == "room.created" and (ev.get("room") or {}).get("id") == bot_dm_id:
                    got_room_created = True
                    break
            self.assertTrue(got_room_created, "Expected owner WS room.created on bot creation")

            db = self.app[DB_KEY]
            grp = db.create_group_room(
                name="测试点餐群",
                member_ids=["owner", "cat_a", "cat_b", "pick_bot"],
                creator_id="owner",
                trigger_mode="free_chat",
            )
            grp_id = str(grp["id"])

            bot = AgentChatBot(server_url=self.base_url, token=bot_token)
            seen_args: list[str] = []

            @bot.command("pick", description="随机挑一个")
            async def cmd_pick(ctx: CommandContext) -> None:
                seen_args.append(ctx.args)
                await ctx.reply(f"选中：{ctx.args}")

            bot_task = asyncio.create_task(bot.run_forever())
            try:
                for _ in range(40):
                    p = db.get_principal("pick_bot")
                    if p and db._parse_principal_meta(p["meta_json"]).get("commands"):
                        break
                    await asyncio.sleep(0.05)

                # 1. `--at me` from cat_a -> wakes cat_a only, clean args exclude `--at me`
                async with self.http.ws_connect(ws_url, headers=self._hdr(self.cat_token)) as ws_a, \
                           self.http.ws_connect(ws_url, headers=self._hdr(self.cat_b_token)) as ws_b:
                    await ws_a.receive_json()
                    await ws_b.receive_json()

                    async with self.http.post(
                        f"{self.base_url}/api/rooms/{grp_id}/messages",
                        headers=self._hdr(self.cat_token),
                        json={"parts": [{"type": "text", "text": "/pick 米饭 面条 --at me"}]},
                    ) as r:
                        self.assertEqual(r.status, 201)

                    async def _wait_bot_msg(ws):
                        for _ in range(15):
                            ev = await ws.receive_json(timeout=2.0)
                            if (
                                ev.get("type") == "message.created"
                                and (ev.get("message") or {}).get("sender_id") == "pick_bot"
                            ):
                                return ev
                        raise AssertionError("Timed out waiting for pick_bot message")

                    ev_a1 = await _wait_bot_msg(ws_a)
                    ev_b1 = await _wait_bot_msg(ws_b)
                    self.assertEqual(ev_a1["dispatch_targets"], ["cat_a"])
                    self.assertTrue(ev_a1["should_respond"])
                    self.assertFalse(ev_b1["should_respond"])
                    self.assertEqual(seen_args[-1], "米饭 面条")

                    # 2. `--at 大肥鱼` by display name (with unknown token safely skipped)
                    async with self.http.post(
                        f"{self.base_url}/api/rooms/{grp_id}/messages",
                        headers=self._hdr(self.owner_token),
                        json={"parts": [{"type": "text", "text": "/pick 寿司 拉面 --at 不存在的名，大肥鱼"}]},
                    ) as r:
                        self.assertEqual(r.status, 201)

                    ev_a2 = await _wait_bot_msg(ws_a)
                    ev_b2 = await _wait_bot_msg(ws_b)
                    self.assertEqual(ev_a2["dispatch_targets"], ["cat_b"])
                    self.assertFalse(ev_a2["should_respond"])
                    self.assertTrue(ev_b2["should_respond"])
                    self.assertEqual(seen_args[-1], "寿司 拉面")

                    # 3. `--at all,cat_a` simplifies to `all` and wakes both AI agents
                    async with self.http.post(
                        f"{self.base_url}/api/rooms/{grp_id}/messages",
                        headers=self._hdr(self.owner_token),
                        json={"parts": [{"type": "text", "text": "/pick 火锅 烧烤 --at all,cat_a"}]},
                    ) as r:
                        self.assertEqual(r.status, 201)

                    ev_a3 = await _wait_bot_msg(ws_a)
                    self.assertCountEqual(ev_a3["dispatch_targets"], ["cat_a", "cat_b"])
                    mentions3 = [p for p in ev_a3["message"]["parts"] if p.get("type") == "mention"]
                    self.assertEqual(mentions3, [{"type": "mention", "target_id": "all", "label": "全体成员"}])
                    self.assertEqual(seen_args[-1], "火锅 烧烤")

                    # 4. `--at me` from owner -> stays silent (no self-wake to owner or AI)
                    async with self.http.post(
                        f"{self.base_url}/api/rooms/{grp_id}/messages",
                        headers=self._hdr(self.owner_token),
                        json={"parts": [{"type": "text", "text": "/pick 茶 咖啡 --at me"}]},
                    ) as r:
                        self.assertEqual(r.status, 201)

                    ev_a4 = await _wait_bot_msg(ws_a)
                    self.assertEqual(ev_a4["dispatch_targets"], [])
                    self.assertFalse(any(p.get("type") == "mention" for p in ev_a4["message"]["parts"]))
                    self.assertEqual(seen_args[-1], "茶 咖啡")
            finally:
                bot.stop()
                bot_task.cancel()
                try:
                    await bot_task
                except asyncio.CancelledError:
                    pass

            # Delete bot -> owner receives real-time room.removed for its DM room
            async with self.http.delete(
                f"{self.base_url}/api/principals/pick_bot",
                headers=self._hdr(self.owner_token),
            ) as r:
                self.assertEqual(r.status, 200)
                self.assertEqual((await r.json())["mode"], "archived")

            got_room_removed = False
            for _ in range(40):
                ev = await owner_ws.receive_json(timeout=2.0)
                if ev.get("type") == "room.removed" and ev.get("room_id") == bot_dm_id:
                    got_room_removed = True
                    break
            self.assertTrue(got_room_removed, "Expected owner WS room.removed on bot deletion")

    async def test_bot_sdk_rich_parts_upload_and_throttle(self) -> None:
        from adapters.bot_sdk import (
            FrameThrottle,
            make_file_part,
            make_image_part,
            make_notice_part,
            make_sticker_part,
            make_voice_part,
        )

        # Pure part constructors sanity
        self.assertEqual(make_image_part("ast_1", name="a.gif", width=10, height=10)["type"], "image")
        self.assertEqual(make_sticker_part("gemini-neko", "hi.png", label="hi")["type"], "sticker")
        self.assertEqual(make_file_part("ast_2", name="doc.md")["type"], "file")
        self.assertEqual(make_voice_part("ast_3", duration_ms=1200, transcript="hi")["duration_ms"], 1200)
        self.assertEqual(make_notice_part("ok", level="success")["level"], "success")

        async with self.http.post(
            f"{self.base_url}/api/principals",
            headers=self._hdr(self.owner_token),
            json={"id": "media_bot", "display_name": "素材Bot", "role": "bot"},
        ) as r:
            self.assertEqual(r.status, 201)
            created = await r.json()
            bot_token = created["token"]
            bot_dm = created["room"]["id"]

        bot = AgentChatBot(server_url=self.base_url, token=bot_token)
        try:
            tiny_gif = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
            asset = await bot.upload_asset(tiny_gif, filename="anim.gif", content_type="image/gif")
            self.assertEqual(asset["mime_type"], "image/gif")

            ctx = CommandContext(
                bot=bot,
                room_id=bot_dm,
                message_id="msg_dummy",
                command="gif",
                args="",
                sender_id="cat_a",
                sender_name="星光猫猫",
                reply_mentions=[{"type": "mention", "target_id": "cat_a", "label": "星光猫猫"}],
            )
            res = await ctx.reply_image(tiny_gif, caption="动图来啦", filename="anim2.gif")
            msg_id = res["message"]["id"]
            parts = res["message"]["parts"]
            self.assertEqual(parts[0]["type"], "mention")
            self.assertEqual(parts[1]["type"], "text")
            self.assertEqual(parts[2]["type"], "image")

            act = ActionContext(
                bot=bot,
                room_id=bot_dm,
                message_id=msg_id,
                action_id="next",
                action_label="下一帧",
                actor_id="owner",
                actor_name="Owner",
            )
            await act.edit_parts([{"type": "text", "text": "帧1"}])
            throttle = FrameThrottle(bot, bot_dm, msg_id, min_interval=0.5)
            self.assertTrue(await throttle.edit_frame([{"type": "text", "text": "帧2"}]))
            self.assertFalse(await throttle.edit_frame([{"type": "text", "text": "帧3-throttled"}]))
            self.assertTrue(await throttle.edit_frame([{"type": "text", "text": "帧4-forced"}], force=True))

            updated = self.app[DB_KEY].get_message(msg_id)
            assert updated is not None
            self.assertIn("帧4-forced", str(updated["parts_json"]))
        finally:
            await bot.close()

    async def test_free_chat_breaker_does_not_swallow_bot_commands(self) -> None:
        db = self.app[DB_KEY]
        # Register a script bot with /ping command in a free_chat group capped at max_bot_hops=2
        async with self.http.post(
            f"{self.base_url}/api/principals",
            headers=self._hdr(self.owner_token),
            json={
                "id": "cmd_bot",
                "display_name": "命令助手",
                "role": "bot",
                "commands": [{"name": "ping", "description": "测延迟"}],
            },
        ) as r:
            self.assertEqual(r.status, 201)

        grp = db.create_group_room(
            name="BreakerTest",
            member_ids=["owner", "cat_a", "cat_b", "cmd_bot"],
            trigger_mode="free_chat",
            max_bot_hops=2,
        )
        grp_id = grp["id"]

        # Exhaust AI-to-AI hop counter via ordinary free_chat chatter
        m1 = db.insert_message_with_dispatch(
            room_id=grp_id, sender_id="cat_a", sender_kind="agent", parts=[{"type": "text", "text": "聊1"}]
        )
        self.assertIn("cat_b", m1["dispatch_targets"])
        m2 = db.insert_message_with_dispatch(
            room_id=grp_id, sender_id="cat_b", sender_kind="agent", parts=[{"type": "text", "text": "聊2"}]
        )
        self.assertEqual(m2["dispatch_targets"], [])
        self.assertTrue(m2["extra_notices"])  # brake notice fired at hop 2

        # Even while braked (prev_hop == max_bot_hops == 2), an AI sending /ping MUST still reach cmd_bot
        cmd_res = db.insert_message_with_dispatch(
            room_id=grp_id,
            sender_id="cat_a",
            sender_kind="agent",
            parts=[{"type": "text", "text": "/ping"}],
            command_name="ping",
        )
        self.assertEqual(cmd_res["dispatch_targets"], ["cmd_bot"])
        self.assertEqual(cmd_res["extra_notices"], [])


if __name__ == "__main__":
    unittest.main()
