"""Tests for Wave 2 features: bookmarks, DND/mute settings, redacted job tail, backup & export."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from aiohttp import ClientSession, web

from server.app import DB_KEY, JOB_MANAGER_KEY, create_app
from server.auth import create_pairing_code, generate_agent_token, hash_token, pair_device_with_code
from server.config import AppConfig, JobsConfig, KnockConfig
from server.db import now_ms
from server.jobs import redact_log_secrets


class RedactSecretsUnitTests(unittest.TestCase):
    def test_redact_log_secrets_masks_tokens_and_passwords(self) -> None:
        raw = (
            "starting job\n"
            "Authorization: Bearer super_secret_bearer_token_1234\n"
            "AGENT_TOKEN=aca_1234567890abcdef\n"
            "OPENAI_API_KEY=sk-abcdefghijklmnop\n"
            "password='my_password_99'\n"
            "normal progress: 42%\n"
        )
        cleaned = redact_log_secrets(raw)
        self.assertNotIn("super_secret_bearer_token_1234", cleaned)
        self.assertNotIn("aca_1234567890abcdef", cleaned)
        self.assertNotIn("sk-abcdefghijklmnop", cleaned)
        self.assertNotIn("my_password_99", cleaned)
        self.assertIn("normal progress: 42%", cleaned)
        self.assertIn("***", cleaned)


class Wave2IntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "data"
        self.web_dir = self.root / "web"
        self.ws_a = self.root / "ws_a"
        for d in (self.data_dir, self.web_dir, self.ws_a):
            d.mkdir(parents=True, exist_ok=True)

        self.config = AppConfig(
            host="127.0.0.1",
            port=0,
            data_dir=self.data_dir,
            web_dir=self.web_dir,
            jobs=JobsConfig(enabled=True, internal_bind="127.0.0.1", internal_port=0),
            knock=KnockConfig(
                enabled=True,
                quiet_hours_start="23:00",
                quiet_hours_end="08:00",
                max_per_hour=10,
                max_per_day=50,
            ),
            agents=({"id": "cat_a", "display_name": "Cat A", "bridge": {"workspace_dir": str(self.ws_a)}},),
        )
        self.app = create_app(self.config, jobs_tick_seconds=0.1)
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, host="127.0.0.1", port=0)
        await self.site.start()
        sock = self.site._server.sockets[0].getsockname()  # type: ignore[union-attr]
        self.base_url = f"http://127.0.0.1:{sock[1]}"
        self.jobs_url = self.app[JOB_MANAGER_KEY].internal_url
        assert self.jobs_url is not None

        db = self.app[DB_KEY]
        self.cat_token = generate_agent_token()
        db.set_principal_token_hash("cat_a", hash_token(self.cat_token))
        issued = create_pairing_code(db, ttl_seconds=300)
        self.owner_token, _ = pair_device_with_code(db, raw_code=issued["code"], device_name="Phone")
        dm_a, _ = db.ensure_dm_room("owner", "cat_a", peer_id="cat_a")
        self.dm_a_id = str(dm_a["id"])
        self.http = ClientSession(trust_env=False)

    async def asyncTearDown(self) -> None:
        await self.http.close()
        await self.runner.cleanup()
        self._tmp.cleanup()

    def _hdr(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    async def test_bookmarks_categories_idempotency_acl_and_remove(self) -> None:
        # Insert text + video-file messages
        async with self.http.post(
            f"{self.base_url}/api/rooms/{self.dm_a_id}/messages",
            headers=self._hdr(self.owner_token),
            json={"parts": [{"type": "text", "text": "收藏一条文字喵"}]},
        ) as r:
            text_msg_id = (await r.json())["message"]["id"]

        db = self.app[DB_KEY]
        asset_row = db.insert_asset(
            asset_id="ast_vidtest1234",
            sha256="a" * 64,
            storage_relpath="aa/" + "a" * 64 + ".bin",
            original_name="clip.mp4",
            mime_type="video/mp4",
            size_bytes=123,
            uploaded_by="owner",
        )
        async with self.http.post(
            f"{self.base_url}/api/rooms/{self.dm_a_id}/messages",
            headers=self._hdr(self.owner_token),
            json={"parts": [{"type": "file", "asset_id": str(asset_row["id"]), "name": "clip.mp4"}]},
        ) as r:
            vid_msg_id = (await r.json())["message"]["id"]

        # Bookmark both (second call idempotent -> 200)
        async with self.http.post(
            f"{self.base_url}/api/bookmarks",
            headers=self._hdr(self.owner_token),
            json={"room_id": self.dm_a_id, "message_id": text_msg_id},
        ) as r:
            self.assertEqual(r.status, 201)
            self.assertEqual((await r.json())["bookmark"]["category"], "text")

        async with self.http.post(
            f"{self.base_url}/api/bookmarks",
            headers=self._hdr(self.owner_token),
            json={"room_id": self.dm_a_id, "message_id": text_msg_id},
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertFalse((await r.json())["created"])

        async with self.http.post(
            f"{self.base_url}/api/bookmarks",
            headers=self._hdr(self.owner_token),
            json={"room_id": self.dm_a_id, "message_id": vid_msg_id},
        ) as r:
            self.assertEqual(r.status, 201)
            bmk_vid_id = (await r.json())["bookmark"]["id"]

        # Filter by video
        async with self.http.get(
            f"{self.base_url}/api/bookmarks?category=video",
            headers=self._hdr(self.owner_token),
        ) as r:
            items = (await r.json())["bookmarks"]
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["message_id"], vid_msg_id)

        # Remove by bookmark_id and by message_id
        async with self.http.delete(
            f"{self.base_url}/api/bookmarks/{bmk_vid_id}",
            headers=self._hdr(self.owner_token),
        ) as r:
            self.assertEqual(r.status, 200)
        async with self.http.delete(
            f"{self.base_url}/api/bookmarks/{text_msg_id}",
            headers=self._hdr(self.owner_token),
        ) as r:
            self.assertEqual(r.status, 200)
        async with self.http.get(f"{self.base_url}/api/bookmarks", headers=self._hdr(self.owner_token)) as r:
            self.assertEqual((await r.json())["bookmarks"], [])

    async def test_dnd_settings_mute_knock_and_poke(self) -> None:
        # Agent cannot modify owner DND settings
        async with self.http.patch(
            f"{self.base_url}/api/settings/dnd",
            headers=self._hdr(self.cat_token),
            json={"enabled": False},
        ) as r:
            self.assertEqual(r.status, 403)

        # Enable temp mute during daytime -> knock deferred (muted) & agent poke force_notify=False
        with mock.patch("server.api.is_in_quiet_hours", return_value=False):
            async with self.http.patch(
                f"{self.base_url}/api/settings/dnd",
                headers=self._hdr(self.owner_token),
                json={"enabled": True, "quiet_hours_start": "22:30", "quiet_hours_end": "07:30", "mute_minutes": 60},
            ) as r:
                self.assertEqual(r.status, 200)
                dnd = (await r.json())["dnd"]
                self.assertTrue(dnd["is_muted_now"])
                self.assertEqual(dnd["quiet_hours_start"], "22:30")

            async with self.http.post(
                f"{self.base_url}/api/agents/self/knock",
                headers=self._hdr(self.cat_token),
                json={"text": "敲门测试"},
            ) as r:
                self.assertEqual(r.status, 202)
                self.assertEqual((await r.json())["reason"], "muted")

            async with self.http.post(
                f"{self.base_url}/api/rooms/{self.dm_a_id}/poke",
                headers=self._hdr(self.cat_token),
                json={},
            ) as r:
                self.assertEqual(r.status, 201)
                self.assertFalse((await r.json())["force_notify"])

            # Clear mute -> knock allowed again
            async with self.http.patch(
                f"{self.base_url}/api/settings/dnd",
                headers=self._hdr(self.owner_token),
                json={"clear_mute": True},
            ) as r:
                self.assertEqual(r.status, 200)
                self.assertFalse((await r.json())["dnd"]["is_muted_now"])

            async with self.http.post(
                f"{self.base_url}/api/agents/self/knock",
                headers=self._hdr(self.cat_token),
                json={"text": "解除后敲门"},
            ) as r:
                self.assertEqual(r.status, 201)

    async def test_storage_health_backup_pruning_and_room_export(self) -> None:
        # Agent forbidden from admin endpoints
        async with self.http.get(
            f"{self.base_url}/api/admin/health-storage",
            headers=self._hdr(self.cat_token),
        ) as r:
            self.assertEqual(r.status, 403)

        async with self.http.post(
            f"{self.base_url}/api/rooms/{self.dm_a_id}/messages",
            headers=self._hdr(self.owner_token),
            json={"parts": [{"type": "text", "text": "导出测试消息"}]},
        ) as r:
            self.assertEqual(r.status, 201)

        # Create 6 backups -> only latest 5 retained, and backup file is valid readable SQLite
        for i in range(6):
            async with self.http.post(
                f"{self.base_url}/api/admin/backup",
                headers=self._hdr(self.owner_token),
            ) as r:
                self.assertEqual(r.status, 201)
                payload = await r.json()
            time.sleep(0.02)

        self.assertLessEqual(payload["storage"]["backups_count"], 5)
        backup_name = payload["backup"]["name"]
        backup_path = self.data_dir / "backups" / backup_name
        self.assertTrue(backup_path.is_file())
        check_conn = sqlite3.connect(str(backup_path))
        try:
            cnt = check_conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            self.assertEqual(cnt, 1)
        finally:
            check_conn.close()

        # Export Markdown & JSON with attachment + nosniff
        async with self.http.get(
            f"{self.base_url}/api/rooms/{self.dm_a_id}/export?format=markdown",
            headers=self._hdr(self.owner_token),
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertTrue(r.headers.get("Content-Disposition", "").startswith("attachment;"))
            md_text = await r.text()
            self.assertIn("导出测试消息", md_text)

        async with self.http.get(
            f"{self.base_url}/api/rooms/{self.dm_a_id}/export?format=json",
            headers=self._hdr(self.owner_token),
        ) as r:
            self.assertEqual(r.status, 200)
            data = await r.json()
            self.assertEqual(data["message_count"], 1)

    async def test_owner_job_tail_is_redacted_and_owner_only(self) -> None:
        script = (
            "import time; "
            "print('progress=50%', flush=True); "
            "print('Authorization: Bearer secret_tok_987654321', flush=True); "
            "print('MY_TOKEN=aca_abcdef123456', flush=True); "
            "time.sleep(5)"
        )
        async with self.http.post(
            f"{self.jobs_url}/api/agents/self/jobs",
            headers=self._hdr(self.cat_token),
            json={
                "argv": [sys.executable, "-c", script],
                "room_id": self.dm_a_id,
                "label": "tail-test",
                "on_done": False,
            },
        ) as r:
            self.assertEqual(r.status, 201)
            job_id = (await r.json())["job_id"]

        await asyncio.sleep(0.5)

        # Agent cannot hit owner tail endpoint
        async with self.http.get(
            f"{self.base_url}/api/jobs/{job_id}/tail",
            headers=self._hdr(self.cat_token),
        ) as r:
            self.assertEqual(r.status, 403)

        async with self.http.get(
            f"{self.base_url}/api/jobs/{job_id}/tail?lines=20",
            headers=self._hdr(self.owner_token),
        ) as r:
            self.assertEqual(r.status, 200)
            tail = await r.json()
            for forbidden in ("log_path", "argv", "cwd", "env_keys", "pid", "runner_pid"):
                self.assertNotIn(forbidden, tail)
            self.assertIn("progress=50%", tail["text"])
            self.assertNotIn("secret_tok_987654321", tail["text"])
            self.assertNotIn("aca_abcdef123456", tail["text"])

        # Clean up job
        async with self.http.post(
            f"{self.base_url}/api/jobs/{job_id}/cancel",
            headers=self._hdr(self.owner_token),
        ) as r:
            self.assertEqual(r.status, 200)

    async def test_group_reminder_targeted_agents_vs_all(self) -> None:
        from server.app import REMINDER_SCHEDULER_KEY

        db = self.app[DB_KEY]
        db.ensure_principal("cat_b", kind="agent", display_name="Cat B")
        cat_b_token = generate_agent_token()
        db.set_principal_token_hash("cat_b", hash_token(cat_b_token))
        grp_row = db.create_group_room(
            name="茶话会",
            member_ids=["owner", "cat_a", "cat_b"],
            creator_id="owner",
            trigger_mode="mention_only",
        )
        grp_id = str(grp_row["id"])

        # Validation: non-agent or empty list rejected
        async with self.http.post(
            f"{self.base_url}/api/reminders",
            headers=self._hdr(self.owner_token),
            json={"room_id": grp_id, "text": "bad1", "delay_seconds": 1, "notify_agent": True, "target_agent_ids": []},
        ) as r:
            self.assertEqual(r.status, 400)
        async with self.http.post(
            f"{self.base_url}/api/reminders",
            headers=self._hdr(self.owner_token),
            json={"room_id": grp_id, "text": "bad2", "delay_seconds": 1, "notify_agent": True, "target_agent_ids": ["owner"]},
        ) as r:
            self.assertEqual(r.status, 400)
        async with self.http.post(
            f"{self.base_url}/api/reminders",
            headers=self._hdr(self.owner_token),
            json={"room_id": grp_id, "text": "bad3", "delay_seconds": 1, "notify_agent": True, "target_agent_ids": ["ghost"]},
        ) as r:
            self.assertEqual(r.status, 400)

        # Create targeted reminder (cat_a only) and all-agent reminder in the future,
        # then trigger explicitly after both WebSockets connect.
        future_ms = now_ms() + 60_000
        async with self.http.post(
            f"{self.base_url}/api/reminders",
            headers=self._hdr(self.owner_token),
            json={
                "room_id": grp_id,
                "text": "只叫 cat_a",
                "trigger_at_ms": future_ms,
                "notify_agent": True,
                "target_agent_ids": ["cat_a"],
            },
        ) as r:
            self.assertEqual(r.status, 201)
            r1 = (await r.json())["reminder"]
            self.assertEqual(r1["target_agent_ids"], ["cat_a"])

        async with self.http.post(
            f"{self.base_url}/api/reminders",
            headers=self._hdr(self.owner_token),
            json={
                "room_id": grp_id,
                "text": "叫全部",
                "trigger_at_ms": future_ms,
                "notify_agent": True,
            },
        ) as r:
            self.assertEqual(r.status, 201)
            r2 = (await r.json())["reminder"]
            self.assertIsNone(r2["target_agent_ids"])

        ws_url = self.base_url.replace("http://", "ws://") + "/ws"
        async with self.http.ws_connect(ws_url, headers=self._hdr(self.cat_token)) as ws_a, \
                   self.http.ws_connect(ws_url, headers=self._hdr(cat_b_token)) as ws_b:
            await ws_a.receive_json()  # hello
            await ws_b.receive_json()  # hello

            fired = await self.app[REMINDER_SCHEDULER_KEY].fire_due_once(at_ms=future_ms + 1000)
            self.assertEqual(fired, 2)

            async def _recv_two_msgs(ws):
                out = []
                while len(out) < 2:
                    ev = await ws.receive_json(timeout=2.0)
                    if ev.get("type") == "message.created":
                        out.append(ev)
                return out

            events_a = await _recv_two_msgs(ws_a)
            events_b = await _recv_two_msgs(ws_b)

        by_text_a = {e["message"]["parts"][0]["text"]: e for e in events_a if e.get("type") == "message.created"}
        by_text_b = {e["message"]["parts"][0]["text"]: e for e in events_b if e.get("type") == "message.created"}

        ev1_a = next(v for k, v in by_text_a.items() if "只叫 cat_a" in k)
        ev1_b = next(v for k, v in by_text_b.items() if "只叫 cat_a" in k)
        self.assertEqual(ev1_a["dispatch_targets"], ["cat_a"])
        self.assertTrue(ev1_a["should_respond"])
        self.assertFalse(ev1_b["should_respond"])

        ev2_a = next(v for k, v in by_text_a.items() if "叫全部" in k)
        ev2_b = next(v for k, v in by_text_b.items() if "叫全部" in k)
        self.assertCountEqual(ev2_a["dispatch_targets"], ["cat_a", "cat_b"])
        self.assertTrue(ev2_a["should_respond"])
        self.assertTrue(ev2_b["should_respond"])

    async def test_mcp_bookmark_tools_isolated_per_agent(self) -> None:
        from adapters.agentchat_mcp import AgentChatClient, AgentChatMcpServer

        async with self.http.post(
            f"{self.base_url}/api/rooms/{self.dm_a_id}/messages",
            headers=self._hdr(self.owner_token),
            json={"parts": [{"type": "text", "text": "共享对话消息"}]},
        ) as r:
            msg_id = (await r.json())["message"]["id"]

        # Owner bookmarks it too
        async with self.http.post(
            f"{self.base_url}/api/bookmarks",
            headers=self._hdr(self.owner_token),
            json={"room_id": self.dm_a_id, "message_id": msg_id},
        ) as r:
            owner_bm_id = (await r.json())["bookmark"]["id"]

        mcp_srv = AgentChatMcpServer(
            AgentChatClient(self.base_url, self.cat_token, default_room_id=self.dm_a_id)
        )
        add_res = await asyncio.to_thread(mcp_srv.call_tool, "bookmark_message", {"message_id": msg_id})
        self.assertFalse(add_res["isError"])
        cat_bm = json.loads(add_res["content"][0]["text"])["bookmark"]
        self.assertNotEqual(cat_bm["id"], owner_bm_id)

        list_res = await asyncio.to_thread(mcp_srv.call_tool, "list_bookmarks", {"category": "text"})
        self.assertFalse(list_res["isError"])
        listed = json.loads(list_res["content"][0]["text"])
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["bookmarks"][0]["id"], cat_bm["id"])

        # Agent cannot delete owner's bookmark
        del_owner_res = await asyncio.to_thread(mcp_srv.call_tool, "remove_bookmark", {"bookmark_id": owner_bm_id})
        self.assertTrue(del_owner_res["isError"])

        # Agent can remove its own bookmark
        del_self_res = await asyncio.to_thread(mcp_srv.call_tool, "remove_bookmark", {"bookmark_id": cat_bm["id"]})
        self.assertFalse(del_self_res["isError"])


if __name__ == "__main__":
    unittest.main()
