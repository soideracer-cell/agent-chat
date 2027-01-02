"""Tests for Wave 3 features (Moments feed, Weekly stats) and group reminder wake fix."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from aiohttp import ClientSession, FormData, web

from adapters.agentchat_mcp import AgentChatClient, AgentChatMcpServer
from adapters.agy_bridge import AgyBridge, BridgeConfig
from server.app import DB_KEY, REMINDER_SCHEDULER_KEY, create_app
from server.auth import create_pairing_code, generate_agent_token, hash_token, pair_device_with_code
from server.config import AppConfig, JobsConfig
from server.db import now_ms

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


class Wave3IntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.data_dir = root / "data"
        self.web_dir = root / "web"
        self.web_dir.mkdir(parents=True)
        (self.web_dir / "index.html").write_text("<h1>test</h1>", encoding="utf-8")
        self.ws_a = root / "ws_a"
        self.ws_a.mkdir()
        self.root = root

        self.config = AppConfig(
            data_dir=self.data_dir,
            web_dir=self.web_dir,
            jobs=JobsConfig(enabled=True, internal_bind="127.0.0.1", internal_port=0),
            agents=({"id": "cat_a", "display_name": "星光猫猫", "bridge": {"workspace_dir": str(self.ws_a)}},),
        )
        self.app = create_app(self.config, jobs_tick_seconds=0.1)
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
        dm_a, _ = db.ensure_dm_room("owner", "cat_a", peer_id="cat_a")
        self.dm_a_id = str(dm_a["id"])
        grp = db.create_group_room(
            name="猫鱼茶话会",
            member_ids=["owner", "cat_a", "cat_b"],
            creator_id="owner",
            trigger_mode="free_chat",
        )
        self.grp_id = str(grp["id"])
        self.http = ClientSession(trust_env=False)

    async def asyncTearDown(self) -> None:
        await self.http.close()
        await self.runner.cleanup()
        self._tmp.cleanup()

    def _hdr(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    async def _upload_png(self, token: str, name: str = "pic.png") -> str:
        form = FormData()
        form.add_field("file", _TINY_PNG, filename=name, content_type="image/png")
        async with self.http.post(
            f"{self.base_url}/api/assets",
            headers=self._hdr(token),
            data=form,
        ) as r:
            self.assertEqual(r.status, 201)
            return (await r.json())["asset_id"]

    async def test_group_reminder_mentions_targets_and_sets_reminder_source(self) -> None:
        future_ms = now_ms() + 60_000
        async with self.http.post(
            f"{self.base_url}/api/reminders",
            headers=self._hdr(self.owner_token),
            json={
                "room_id": self.grp_id,
                "text": "该喝水啦",
                "trigger_at_ms": future_ms,
                "notify_agent": True,
                "target_agent_ids": ["cat_a"],
            },
        ) as r:
            self.assertEqual(r.status, 201)

        ws_url = self.base_url.replace("http://", "ws://") + "/ws"
        async with self.http.ws_connect(ws_url, headers=self._hdr(self.cat_token)) as ws_a:
            await ws_a.receive_json()  # hello
            fired = await self.app[REMINDER_SCHEDULER_KEY].fire_due_once(at_ms=future_ms + 1000)
            self.assertEqual(fired, 1)
            msg_ev = None
            for _ in range(5):
                ev = await ws_a.receive_json(timeout=2.0)
                if ev.get("type") == "message.created":
                    msg_ev = ev
                    break
            assert msg_ev is not None
            self.assertEqual(msg_ev["source"], "reminder")
            self.assertEqual(msg_ev["mentions"], ["cat_a"])
            self.assertEqual(msg_ev["dispatch_targets"], ["cat_a"])
            self.assertTrue(msg_ev["should_respond"])
            body = msg_ev["message"]["parts"][0]["text"]
            self.assertIn("点名唤醒 @星光猫猫", body)
            self.assertIn("该喝水啦", body)

        # Verify AgyBridge prompt tells the model NOT to [PASS] on reminder wakes
        bridge = AgyBridge(
            BridgeConfig(
                server_url=self.base_url,
                agent_id="cat_a",
                token=self.cat_token,
                workspace_dir=self.ws_a,
                sessions_dir=self.root / "sessions",
                cache_dir=self.root / "cache",
            )
        )
        prompt = await bridge._assemble_prompt(msg_ev)
        self.assertIn("定时提醒", prompt)
        self.assertIn("不要输出 `[PASS]` 潜水", prompt)

    async def test_moments_crud_max4_images_acl_and_mcp_tools(self) -> None:
        img_ids = [await self._upload_png(self.owner_token, f"p{i}.png") for i in range(5)]

        # Reject > 4 images
        async with self.http.post(
            f"{self.base_url}/api/moments",
            headers=self._hdr(self.owner_token),
            json={"text": "太多图", "image_asset_ids": img_ids},
        ) as r:
            self.assertEqual(r.status, 400)
            self.assertEqual((await r.json())["error"], "too_many_images")

        # Owner posts 4-image moment
        async with self.http.post(
            f"{self.base_url}/api/moments",
            headers=self._hdr(self.owner_token),
            json={"text": "夜宵打卡喵", "image_asset_ids": img_ids[:4]},
        ) as r:
            self.assertEqual(r.status, 201)
            owner_mom = (await r.json())["moment"]
            self.assertEqual(len(owner_mom["images"]), 4)

        # Another agent (cat_b) can view moment image via ACL
        async with self.http.get(
            f"{self.base_url}/api/assets/{img_ids[0]}",
            headers=self._hdr(self.cat_b_token),
        ) as r:
            self.assertEqual(r.status, 200)

        # cat_a cannot delete owner's moment
        async with self.http.delete(
            f"{self.base_url}/api/moments/{owner_mom['id']}",
            headers=self._hdr(self.cat_token),
        ) as r:
            self.assertEqual(r.status, 403)

        # MCP tools end-to-end (post with local image, list, like, comment)
        img_path = self.root / "mcp_pic.png"
        img_path.write_bytes(_TINY_PNG)
        mcp = AgentChatMcpServer(
            AgentChatClient(self.base_url, self.cat_token, default_room_id=self.dm_a_id)
        )
        post_res = await asyncio.to_thread(
            mcp.call_tool, "post_moment", {"text": "猫猫发动态啦", "image_paths": [str(img_path)]}
        )
        self.assertFalse(post_res["isError"])
        cat_mom = json.loads(post_res["content"][0]["text"])["moment"]
        self.assertEqual(len(cat_mom["images"]), 1)

        list_res = await asyncio.to_thread(mcp.call_tool, "list_moments", {"limit": 10})
        self.assertFalse(list_res["isError"])
        listed = json.loads(list_res["content"][0]["text"])
        self.assertEqual(listed["count"], 2)

        like_res = await asyncio.to_thread(mcp.call_tool, "like_moment", {"moment_id": owner_mom["id"]})
        self.assertFalse(like_res["isError"])
        self.assertTrue(json.loads(like_res["content"][0]["text"])["liked"])

        cmt_res = await asyncio.to_thread(
            mcp.call_tool, "comment_moment", {"moment_id": owner_mom["id"], "text": "看起来好香喵！"}
        )
        self.assertFalse(cmt_res["isError"])
        self.assertEqual(json.loads(cmt_res["content"][0]["text"])["comment"]["text"], "看起来好香喵！")

        # Owner can delete agent's moment
        async with self.http.delete(
            f"{self.base_url}/api/moments/{cat_mom['id']}",
            headers=self._hdr(self.owner_token),
        ) as r:
            self.assertEqual(r.status, 200)

    async def test_weekly_stats_owner_only_and_aggregates(self) -> None:
        # Agent cannot read weekly recap
        async with self.http.get(
            f"{self.base_url}/api/stats/weekly?days=7",
            headers=self._hdr(self.cat_token),
        ) as r:
            self.assertEqual(r.status, 403)

        # Seed messages + stickers + moment
        for i in range(2):
            async with self.http.post(
                f"{self.base_url}/api/rooms/{self.dm_a_id}/messages",
                headers=self._hdr(self.owner_token),
                json={"parts": [{"type": "text", "text": f"hi {i}"}]},
            ) as r:
                self.assertEqual(r.status, 201)

        db = self.app[DB_KEY]
        db.insert_message(
            room_id=self.dm_a_id,
            sender_id="cat_a",
            sender_kind="agent",
            parts=[{"type": "sticker", "pack": "gemini-neko", "file": "love.png", "label": "猫娘比心"}],
        )
        db.create_moment(author_id="owner", text="周报说说测试")

        async with self.http.get(
            f"{self.base_url}/api/stats/weekly?days=7",
            headers=self._hdr(self.owner_token),
        ) as r:
            self.assertEqual(r.status, 200)
            stats = await r.json()
            self.assertEqual(stats["total_messages"], 3)
            self.assertEqual(stats["moments_count"], 1)
            self.assertEqual(stats["top_stickers"][0]["label"], "猫娘比心")
            self.assertEqual(stats["top_stickers"][0]["count"], 1)
            self.assertEqual(stats["top_room"]["room_id"], self.dm_a_id)
            self.assertIn("jobs", stats)
            self.assertEqual(set(stats["jobs"].keys()), {"total", "succeeded", "failed", "cancelled", "active"})


if __name__ == "__main__":
    unittest.main()
