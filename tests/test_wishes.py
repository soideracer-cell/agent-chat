"""Tests for 心愿 1 (proactive DM-only knock) and 心愿 2 (owner redacted jobs view/cancel)."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from aiohttp import ClientSession, web

from server.app import DB_KEY, JOB_MANAGER_KEY, create_app
from server.auth import create_pairing_code, generate_agent_token, hash_token, pair_device_with_code
from server.config import AppConfig, JobsConfig, KnockConfig, is_in_quiet_hours, load_config


class KnockUnitTests(unittest.TestCase):
    def test_is_in_quiet_hours_wrap_and_same_day(self) -> None:
        dt_late = datetime(2026, 12, 27, 23, 30)
        dt_early = datetime(2026, 12, 27, 7, 59)
        dt_boundary = datetime(2026, 12, 27, 8, 0)
        dt_noon = datetime(2026, 12, 27, 12, 0)
        self.assertTrue(is_in_quiet_hours("23:00", "08:00", now_dt=dt_late))
        self.assertTrue(is_in_quiet_hours("23:00", "08:00", now_dt=dt_early))
        self.assertFalse(is_in_quiet_hours("23:00", "08:00", now_dt=dt_boundary))
        self.assertFalse(is_in_quiet_hours("23:00", "08:00", now_dt=dt_noon))
        self.assertTrue(is_in_quiet_hours("13:00", "14:00", now_dt=datetime(2026, 12, 27, 13, 15)))
        self.assertFalse(is_in_quiet_hours("13:00", "14:00", now_dt=dt_noon))
        self.assertFalse(is_in_quiet_hours("23:00", "23:00", now_dt=dt_late))

    def test_config_deep_merges_and_validates_knock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            cfg.write_text(json.dumps({"knock": {"max_per_hour": 5}}), encoding="utf-8")
            loaded = load_config(cfg, base_dir=Path(tmp))
            self.assertTrue(loaded.knock.enabled)
            self.assertEqual(loaded.knock.quiet_hours_start, "23:00")
            self.assertEqual(loaded.knock.quiet_hours_end, "08:00")
            self.assertEqual(loaded.knock.max_per_hour, 5)
            self.assertEqual(loaded.knock.max_per_day, 10)

            cfg.write_text(json.dumps({"knock": {"quiet_hours_start": "25:00"}}), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(cfg, base_dir=Path(tmp))


class WishesIntegrationTests(unittest.IsolatedAsyncioTestCase):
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
                max_per_hour=2,
                max_per_day=3,
            ),
            agents=({"id": "cat_a", "display_name": "Cat A", "bridge": {"workspace_dir": str(self.ws_a)}},),
        )
        self.app = create_app(self.config, jobs_tick_seconds=0.1)
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, host="127.0.0.1", port=0)
        await self.site.start()
        sock = self.site._server.sockets[0].getsockname()  # type: ignore[union-attr]
        self.main_url = f"http://127.0.0.1:{sock[1]}"
        self.jobs_url = self.app[JOB_MANAGER_KEY].internal_url
        assert self.jobs_url is not None

        db = self.app[DB_KEY]
        self.agent_token = generate_agent_token()
        db.set_principal_token_hash("cat_a", hash_token(self.agent_token))
        issued = create_pairing_code(db, ttl_seconds=300)
        self.owner_token, _ = pair_device_with_code(db, raw_code=issued["code"], device_name="Phone")
        dm_row, _ = db.ensure_dm_room("owner", "cat_a", peer_id="cat_a")
        self.dm_room_id = str(dm_row["id"])
        grp_row = db.create_group_room(name="Group", member_ids=["owner", "cat_a"], trigger_mode="mention_only")
        self.group_id = str(grp_row["id"])
        self.http = ClientSession(trust_env=False)

    async def asyncTearDown(self) -> None:
        await self.http.close()
        await self.runner.cleanup()
        self._tmp.cleanup()

    def _hdr(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    async def test_knock_dm_only_quiet_hours_and_rate_limit(self) -> None:
        # Device/owner token must NOT call agent knock endpoint.
        async with self.http.post(
            f"{self.main_url}/api/agents/self/knock",
            headers=self._hdr(self.owner_token),
            json={"text": "hi"},
        ) as r:
            self.assertEqual(r.status, 403)

        # Quiet hours defers without inserting any message.
        with mock.patch("server.api.is_in_quiet_hours", return_value=True):
            async with self.http.post(
                f"{self.main_url}/api/agents/self/knock",
                headers=self._hdr(self.agent_token),
                json={"text": "深夜彩蛋"},
            ) as r:
                self.assertEqual(r.status, 202)
                data = await r.json()
                self.assertFalse(data["sent"])
                self.assertTrue(data["deferred"])
                self.assertEqual(data["reason"], "quiet_hours")

        self.assertEqual(len(self.app[DB_KEY].list_messages(self.dm_room_id)), 0)

        # Daytime knocks always land in DM room (even if group room_id is passed).
        with mock.patch("server.api.is_in_quiet_hours", return_value=False):
            async with self.http.post(
                f"{self.main_url}/api/agents/self/knock",
                headers=self._hdr(self.agent_token),
                json={"text": "逛 B 站捡到好图喵", "room_id": self.group_id, "client_msg_id": "loot1"},
            ) as r:
                self.assertEqual(r.status, 201)
                first = await r.json()
                self.assertTrue(first["sent"])
                self.assertEqual(first["room_id"], self.dm_room_id)
                self.assertFalse(first["deduplicated"])

            # Group room stays completely clean.
            self.assertEqual(len(self.app[DB_KEY].list_messages(self.group_id)), 0)

            # Same client_msg_id deduplicates cleanly.
            async with self.http.post(
                f"{self.main_url}/api/agents/self/knock",
                headers=self._hdr(self.agent_token),
                json={"text": "逛 B 站捡到好图喵", "client_msg_id": "loot1"},
            ) as r:
                self.assertEqual(r.status, 200)
                self.assertTrue((await r.json())["deduplicated"])

            # Second distinct knock succeeds; third hits hourly rate limit (max_per_hour=2).
            async with self.http.post(
                f"{self.main_url}/api/agents/self/knock",
                headers=self._hdr(self.agent_token),
                json={"text": "第二个彩蛋"},
            ) as r:
                self.assertEqual(r.status, 201)

            async with self.http.post(
                f"{self.main_url}/api/agents/self/knock",
                headers=self._hdr(self.agent_token),
                json={"text": "第三个超频"},
            ) as r:
                self.assertEqual(r.status, 429)
                self.assertEqual((await r.json())["scope"], "hour")

    async def test_owner_jobs_list_redacted_and_cancel_only(self) -> None:
        # Agent token cannot call owner endpoints.
        async with self.http.get(f"{self.main_url}/api/jobs", headers=self._hdr(self.agent_token)) as r:
            self.assertEqual(r.status, 403)

        # Main port MUST NOT expose job creation or raw log reading.
        async with self.http.post(
            f"{self.main_url}/api/jobs",
            headers=self._hdr(self.owner_token),
            json={"argv": ["echo", "hi"]},
        ) as r:
            self.assertIn(r.status, (404, 405))

        # Launch a sleeping job via the internal loopback port.
        async with self.http.post(
            f"{self.jobs_url}/api/agents/self/jobs",
            headers=self._hdr(self.agent_token),
            json={
                "argv": [sys.executable, "-c", "import time; time.sleep(60)", "--token", "SECRET"],
                "room_id": self.dm_room_id,
                "label": "long-render",
                "on_done": False,
                "env": {"SECRET_KEY": "TOP_SECRET"},
            },
        ) as r:
            self.assertEqual(r.status, 201)
            job_id = (await r.json())["job_id"]

        await asyncio.sleep(0.3)

        # Owner lists active jobs — strictly redacted view!
        async with self.http.get(f"{self.main_url}/api/jobs", headers=self._hdr(self.owner_token)) as r:
            self.assertEqual(r.status, 200)
            payload = await r.json()
            self.assertTrue(payload["enabled"])
            items = payload["jobs"]
            self.assertEqual(len(items), 1)
            job = items[0]
            self.assertEqual(job["job_id"], job_id)
            self.assertEqual(job["label"], "long-render")
            self.assertEqual(job["agent_display_name"], "Cat A")
            for forbidden_key in ("argv", "cwd", "env_keys", "log_path", "pid", "runner_pid"):
                self.assertNotIn(forbidden_key, job)

        # Owner cancels the job cleanly.
        async with self.http.post(
            f"{self.main_url}/api/jobs/{job_id}/cancel",
            headers=self._hdr(self.owner_token),
        ) as r:
            self.assertEqual(r.status, 200)
            res = await r.json()
            self.assertTrue(res["cancelled"])
            self.assertEqual(res["state"], "cancelled")
            self.assertNotIn("argv", res)

        # Active list is now empty.
        async with self.http.get(f"{self.main_url}/api/jobs?state=active", headers=self._hdr(self.owner_token)) as r:
            self.assertEqual((await r.json())["jobs"], [])


if __name__ == "__main__":
    unittest.main()
