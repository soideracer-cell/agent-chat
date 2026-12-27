"""Tests for detached background job manager, loopback-only API, MCP tools, and targeted wake."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

from aiohttp import ClientSession, web

from adapters.agentchat_mcp import AgentChatClient, AgentChatMcpServer
from adapters.agy_bridge import AgyBridge, BridgeConfig, load_bridge_config
from server.app import DB_KEY, JOB_MANAGER_KEY, create_app
from server.auth import create_pairing_code, generate_agent_token, hash_token, pair_device_with_code
from server.config import AppConfig, JobsConfig, load_config
from server.jobs import is_valid_job_id, redact_argv, sanitize_log_text


class JobsUnitTests(unittest.TestCase):
    def test_redact_argv_masks_secrets(self) -> None:
        raw = [
            "python",
            "script.py",
            "--token",
            "super-secret-1",
            "--api-key=super-secret-2",
            "--password",
            "pw123",
            "--custom-secret=xyz",
            "--safe",
            "hello",
        ]
        redacted = redact_argv(raw)
        self.assertNotIn("super-secret-1", redacted)
        self.assertNotIn("super-secret-2", " ".join(redacted))
        self.assertNotIn("pw123", redacted)
        self.assertNotIn("xyz", " ".join(redacted))
        self.assertEqual(
            redacted,
            [
                "python",
                "script.py",
                "--token",
                "***",
                "--api-key=***",
                "--password",
                "***",
                "--custom-secret=***",
                "--safe",
                "hello",
            ],
        )

    def test_job_id_validation_and_log_sanitize(self) -> None:
        self.assertTrue(is_valid_job_id("job_0123456789abcdef"))
        self.assertFalse(is_valid_job_id("../job_0123456789abcdef"))
        self.assertFalse(is_valid_job_id("job_short"))
        self.assertFalse(is_valid_job_id("not_a_job"))
        self.assertEqual(sanitize_log_text("\x1b[32mOK\x1b[0m\r\nhi\x07\n"), "OK\nhi\n")

    def test_config_rejects_non_loopback_internal_bind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(
                json.dumps({"jobs": {"enabled": True, "internal_bind": "0.0.0.0"}}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_config(cfg_path, base_dir=Path(tmp))

    def test_config_deep_merges_jobs_and_bridge_reads_jobs_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir()
            ws_dir = root / "ws"
            ws_dir.mkdir()
            tok_file = data_dir / "a.token"
            tok_file.write_text("aca_testtoken", encoding="utf-8")
            cfg_path = data_dir / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "host": "100.64.0.10",
                        "port": 8780,
                        "jobs": {"enabled": True, "internal_port": 9911},
                        "agents": [
                            {
                                "id": "agent_a",
                                "display_name": "Agent A",
                                "bridge": {
                                    "workspace_dir": str(ws_dir),
                                    "token_file": str(tok_file),
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            app_cfg = load_config(cfg_path, base_dir=root)
            self.assertTrue(app_cfg.jobs.enabled)
            self.assertEqual(app_cfg.jobs.internal_bind, "127.0.0.1")
            self.assertEqual(app_cfg.jobs.internal_port, 9911)
            self.assertEqual(app_cfg.jobs.max_jobs, 200)

            b_cfg = load_bridge_config(cfg_path, agent_id="agent_a")
            self.assertEqual(b_cfg.jobs_url, "http://127.0.0.1:9911")


class JobsIntegrationTests(unittest.IsolatedAsyncioTestCase):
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
            jobs=JobsConfig(
                enabled=True,
                internal_bind="127.0.0.1",
                internal_port=0,
                max_log_bytes=256 * 1024,
                max_total_bytes=4 * 1024 * 1024,
                retention_days=7.0,
                max_jobs=50,
                max_tail_bytes=64 * 1024,
            ),
            agents=(
                {"id": "agent_a", "display_name": "Agent A", "bridge": {"workspace_dir": str(self.ws_a)}},
                {"id": "agent_b", "display_name": "Agent B", "bridge": {"workspace_dir": str(self.ws_b)}},
            ),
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
        self.token_a = generate_agent_token()
        self.token_b = generate_agent_token()
        db.set_principal_token_hash("agent_a", hash_token(self.token_a))
        db.set_principal_token_hash("agent_b", hash_token(self.token_b))

        issued = create_pairing_code(db, ttl_seconds=300)
        self.device_token, _ = pair_device_with_code(db, raw_code=issued["code"], device_name="Phone")

        dm_a, _ = db.ensure_dm_room("owner", "agent_a", peer_id="agent_a")
        self.room_a = str(dm_a["id"])
        dm_b, _ = db.ensure_dm_room("owner", "agent_b", peer_id="agent_b")
        self.room_b = str(dm_b["id"])
        group_row = db.create_group_room(name="Work", member_ids=["owner", "agent_a", "agent_b"], trigger_mode="mention_only")
        self.group_id = str(group_row["id"])

        self.http = ClientSession(trust_env=False)

    async def asyncTearDown(self) -> None:
        await self.http.close()
        await self.runner.cleanup()
        self._tmp.cleanup()

    def _headers(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    async def _recv_until(self, ws, predicate, timeout: float = 8.0) -> dict:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for WS event")
            msg = await asyncio.wait_for(ws.receive_json(), timeout=remaining)
            if predicate(msg):
                return msg

    async def test_main_port_does_not_expose_jobs_api_and_auth_guards(self) -> None:
        # Health exposes only boolean jobs_enabled.
        async with self.http.get(f"{self.main_url}/api/health") as resp:
            self.assertEqual(resp.status, 200)
            health = await resp.json()
            self.assertTrue(health["jobs_enabled"])

        # Main port returns 404/405 for jobs endpoints.
        async with self.http.get(f"{self.main_url}/api/agents/self/jobs", headers=self._headers(self.token_a)) as resp:
            self.assertEqual(resp.status, 404)

        # Device token rejected on internal jobs port.
        async with self.http.get(f"{self.jobs_url}/api/agents/self/jobs", headers=self._headers(self.device_token)) as resp:
            self.assertEqual(resp.status, 403)

        # Missing auth rejected.
        async with self.http.get(f"{self.jobs_url}/api/agents/self/jobs") as resp:
            self.assertEqual(resp.status, 401)

        # Non-member room_id rejected.
        async with self.http.post(
            f"{self.jobs_url}/api/agents/self/jobs",
            headers=self._headers(self.token_a),
            json={"argv": [sys.executable, "-c", "print('x')"], "room_id": self.room_b},
        ) as resp:
            self.assertEqual(resp.status, 403)

    async def test_job_lifecycle_env_redaction_targeted_wake_and_isolation(self) -> None:
        async with (
            self.http.ws_connect(f"{self.main_url.replace('http', 'ws', 1)}/ws", headers=self._headers(self.token_a)) as ws_a,
            self.http.ws_connect(f"{self.main_url.replace('http', 'ws', 1)}/ws", headers=self._headers(self.token_b)) as ws_b,
        ):
            await self._recv_until(ws_a, lambda e: e.get("type") == "ready")
            await self._recv_until(ws_b, lambda e: e.get("type") == "ready")

            secret_val = "ULTRA_SECRET_VALUE_987654"
            import hashlib
            secret_sha = hashlib.sha256(secret_val.encode("utf-8")).hexdigest()
            script = (
                "import hashlib, os, sys; "
                "print('line1'); "
                f"print('secret_ok=' + str(hashlib.sha256(os.environ.get('MY_API_KEY','').encode()).hexdigest() == '{secret_sha}')); "
                "print('line3_done'); sys.stdout.flush()"
            )
            async with self.http.post(
                f"{self.jobs_url}/api/agents/self/jobs",
                headers=self._headers(self.token_a),
                json={
                    "argv": [sys.executable, "-c", script, "--token", "CLI_SECRET_123"],
                    "room_id": self.group_id,
                    "label": "demo-job",
                    "on_done": True,
                    "env": {"MY_API_KEY": secret_val},
                },
            ) as resp:
                self.assertEqual(resp.status, 201)
                created = await resp.json()

            job_id = created["job_id"]
            self.assertTrue(is_valid_job_id(job_id))
            self.assertEqual(created["env_keys"], ["MY_API_KEY"])

            # Ensure neither env value nor raw CLI secret touched jobs/<id>.json.
            meta_text = (self.data_dir / "jobs" / f"{job_id}.json").read_text(encoding="utf-8")
            self.assertNotIn(secret_val, meta_text)
            self.assertNotIn("CLI_SECRET_123", meta_text)

            # Agent B cannot inspect, read logs, or cancel Agent A's job.
            for method, path in (
                ("GET", f"/api/agents/self/jobs/{job_id}"),
                ("GET", f"/api/agents/self/jobs/{job_id}/logs"),
                ("POST", f"/api/agents/self/jobs/{job_id}/cancel"),
            ):
                async with self.http.request(method, f"{self.jobs_url}{path}", headers=self._headers(self.token_b)) as r:
                    self.assertEqual(r.status, 403)

            # Path traversal rejected cleanly.
            async with self.http.get(
                f"{self.jobs_url}/api/agents/self/jobs/..%2Fsecret/logs",
                headers=self._headers(self.token_a),
            ) as r:
                self.assertIn(r.status, (400, 404))

            # Wait for completion events in BOTH sockets inside the shared group room.
            ev_a = await self._recv_until(
                ws_a,
                lambda e: e.get("type") == "message.created" and e.get("source") == "job_done",
            )
            ev_b = await self._recv_until(
                ws_b,
                lambda e: e.get("type") == "message.created" and e.get("source") == "job_done",
            )
            self.assertTrue(ev_a["should_respond"])
            self.assertTrue(ev_a["wake_agent"])
            self.assertTrue(ev_a["force_notify"])
            self.assertEqual(ev_a["dispatch_targets"], ["agent_a"])
            self.assertEqual(ev_a["message"]["sender_kind"], "system")
            self.assertIn("secret_ok=True", ev_a["message"]["parts"][0]["text"])
            self.assertEqual(ev_a["job_meta"]["job_id"], job_id)
            self.assertEqual(ev_a["job_meta"]["job_state"], "exited")
            self.assertEqual(ev_a["job_meta"]["exit_code"], 0)
            self.assertIsInstance(ev_a["job_meta"]["finished_at"], int)
            # Agent B sees the message in the group room, but must NOT be woken.
            self.assertFalse(ev_b["should_respond"])

            # Logs endpoint returns expected lines.
            async with self.http.get(
                f"{self.jobs_url}/api/agents/self/jobs/{job_id}/logs?tail=10",
                headers=self._headers(self.token_a),
            ) as resp:
                self.assertEqual(resp.status, 200)
                logs = await resp.json()
                self.assertIn("line3_done", logs["text"])
                self.assertIn("secret_ok=True", logs["text"])

            # Status shows exited code 0 and notified=True.
            async with self.http.get(
                f"{self.jobs_url}/api/agents/self/jobs/{job_id}",
                headers=self._headers(self.token_a),
            ) as resp:
                self.assertEqual(resp.status, 200)
                st = await resp.json()
                self.assertEqual(st["state"], "exited")
                self.assertEqual(st["exit_code"], 0)
                self.assertTrue(st["notified"])

    async def test_cancel_job_and_timeout_and_pid_mismatch_reconcile(self) -> None:
        # 1. Cancel a long-running sleeping job.
        async with self.http.post(
            f"{self.jobs_url}/api/agents/self/jobs",
            headers=self._headers(self.token_a),
            json={
                "argv": [sys.executable, "-c", "import time; print('sleeping', flush=True); time.sleep(60)"],
                "room_id": self.room_a,
                "label": "sleep-cancel",
                "on_done": False,
            },
        ) as resp:
            self.assertEqual(resp.status, 201)
            job_id = (await resp.json())["job_id"]

        await asyncio.sleep(0.35)
        async with self.http.post(
            f"{self.jobs_url}/api/agents/self/jobs/{job_id}/cancel",
            headers=self._headers(self.token_a),
        ) as resp:
            self.assertEqual(resp.status, 200)
            res = await resp.json()
            self.assertTrue(res["cancelled"])
            self.assertEqual(res["state"], "cancelled")

        # 2. Job timeout marks state=timeout.
        async with self.http.post(
            f"{self.jobs_url}/api/agents/self/jobs",
            headers=self._headers(self.token_a),
            json={
                "argv": [sys.executable, "-c", "import time; time.sleep(30)"],
                "room_id": self.room_a,
                "label": "sleep-timeout",
                "timeout_seconds": 1,
                "on_done": False,
            },
        ) as resp:
            self.assertEqual(resp.status, 201)
            t_job_id = (await resp.json())["job_id"]

        for _ in range(40):
            await asyncio.sleep(0.2)
            async with self.http.get(f"{self.jobs_url}/api/agents/self/jobs/{t_job_id}", headers=self._headers(self.token_a)) as r:
                st = await r.json()
                if st["finished"]:
                    break
        self.assertEqual(st["state"], "timeout")
        self.assertTrue(st["timed_out"])

        # 3. PID creation-time mismatch during reconcile marks job lost without killing anything.
        fake_id = "job_deadbeefdeadbeef"
        fake_meta = {
            "id": fake_id,
            "agent_id": "agent_a",
            "room_id": self.room_a,
            "argv": ["fake"],
            "cwd": str(self.ws_a),
            "env_keys": [],
            "label": "mismatch",
            "pid": None,
            "runner_pid": 999999,
            "runner_create_time": 12345,
            "state": "running",
            "exit_code": None,
            "started_at": 1000,
            "finished_at": None,
            "timed_out": False,
            "log_truncated": False,
            "timeout_seconds": 0,
            "on_done": False,
            "notified": False,
            "reason": None,
        }
        (self.data_dir / "jobs" / f"{fake_id}.json").write_text(json.dumps(fake_meta), encoding="utf-8")
        await self.app[JOB_MANAGER_KEY].reconcile_all()
        async with self.http.get(f"{self.jobs_url}/api/agents/self/jobs/{fake_id}", headers=self._headers(self.token_a)) as r:
            lost = await r.json()
            self.assertEqual(lost["state"], "lost")
            self.assertIn("pid mismatch", lost["reason"])

    async def test_mcp_job_tools_end_to_end_and_agy_bridge_wake(self) -> None:
        client = AgentChatClient(self.main_url, self.token_a, default_room_id=self.room_a, jobs_url=self.jobs_url)
        mcp = AgentChatMcpServer(client)

        run_res = await asyncio.to_thread(
            mcp.call_tool,
            "run_job",
            {"argv": [sys.executable, "-c", "print('mcp_job_ok')"], "label": "mcp-demo"},
        )
        self.assertFalse(run_res["isError"])
        job_id = json.loads(run_res["content"][0]["text"])["job_id"]

        listed = await asyncio.to_thread(mcp.call_tool, "list_jobs", {"limit": 10})
        self.assertFalse(listed["isError"])
        self.assertTrue(any(j["job_id"] == job_id for j in json.loads(listed["content"][0]["text"])["jobs"]))

        for _ in range(30):
            st_res = await asyncio.to_thread(mcp.call_tool, "job_status", {"job_id": job_id})
            st = json.loads(st_res["content"][0]["text"])
            if st["finished"]:
                break
            await asyncio.sleep(0.15)
        self.assertEqual(st["state"], "exited")

        log_res = await asyncio.to_thread(mcp.call_tool, "job_logs", {"job_id": job_id, "tail": 20})
        self.assertFalse(log_res["isError"])
        self.assertIn("mcp_job_ok", json.loads(log_res["content"][0]["text"])["text"])

        # Verify AgyBridge accepts ONLY wake-tagged system events and preserves notice text in prompt.
        b_cfg = BridgeConfig(
            server_url=self.main_url,
            agent_id="agent_a",
            token=self.token_a,
            workspace_dir=self.ws_a,
            sessions_dir=self.data_dir / "sessions",
            cache_dir=self.data_dir / "cache",
            jobs_url=self.jobs_url,
        )
        bridge = AgyBridge(b_cfg)
        ordinary_sys = {
            "type": "message.created",
            "room_id": self.room_a,
            "room_kind": "dm",
            "should_respond": False,
            "message": {"id": "m1", "seq": 1, "sender_id": "system", "sender_kind": "system", "parts": [{"type": "notice", "text": "plain"}]},
        }
        await bridge._handle_ws_event(ordinary_sys)
        self.assertEqual(bridge._turn_queue.qsize(), 0)

        wake_sys = {
            "type": "message.created",
            "room_id": self.room_a,
            "room_kind": "dm",
            "source": "job_done",
            "wake_agent": True,
            "should_respond": True,
            "sender_display_name": "后台任务",
            "message": {
                "id": "m2",
                "seq": 2,
                "sender_id": "system",
                "sender_kind": "system",
                "parts": [{"type": "notice", "level": "success", "text": "[长任务已完成] demo"}],
            },
        }
        await bridge._handle_ws_event(wake_sys)
        self.assertEqual(bridge._turn_queue.qsize(), 1)
        prompt = await bridge._assemble_prompt(wake_sys)
        self.assertIn("[系统事件通知]", prompt)
        self.assertIn("[长任务已完成] demo", prompt)
        await bridge.shutdown()

    async def test_agy_bridge_job_dedup_stale_and_human_priority(self) -> None:
        import time

        b_cfg = BridgeConfig(
            server_url=self.main_url,
            agent_id="agent_a",
            token=self.token_a,
            workspace_dir=self.ws_a,
            sessions_dir=self.data_dir / "sessions",
            cache_dir=self.data_dir / "cache",
            jobs_url=self.jobs_url,
            job_wake_max_age_seconds=60.0,
        )
        bridge = AgyBridge(b_cfg)
        now_ms = int(time.time() * 1000)

        def make_job_ev(msg_id: str, seq: int, job_id: str, finished_at: int) -> dict:
            return {
                "type": "message.created",
                "room_id": self.room_a,
                "room_kind": "dm",
                "source": "job_done",
                "wake_agent": True,
                "should_respond": True,
                "sender_display_name": "后台任务",
                "job_meta": {"job_id": job_id, "finished_at": finished_at, "job_state": "exited"},
                "message": {
                    "id": msg_id,
                    "seq": seq,
                    "sender_id": "system",
                    "sender_kind": "system",
                    "parts": [{"type": "notice", "level": "success", "text": f"done {job_id}"}],
                },
            }

        def make_human_ev(msg_id: str, seq: int, text: str) -> dict:
            return {
                "type": "message.created",
                "room_id": self.room_a,
                "room_kind": "dm",
                "should_respond": True,
                "sender_display_name": "Owner",
                "message": {
                    "id": msg_id,
                    "seq": seq,
                    "sender_id": "owner",
                    "sender_kind": "human",
                    "parts": [{"type": "text", "text": text}],
                },
            }

        # Stale job_done event is dropped.
        await bridge._handle_ws_event(make_job_ev("m_stale", 1, "job_old", now_ms - 120_000))
        self.assertEqual(bridge._turn_queue.qsize(), 0)

        # Fresh job_done event is accepted once; duplicate job_id is ignored.
        await bridge._handle_ws_event(make_job_ev("m_j1", 2, "job_1", now_ms - 1_000))
        await bridge._handle_ws_event(make_job_ev("m_j1_dup", 3, "job_1", now_ms - 500))
        self.assertEqual(bridge._turn_queue.qsize(), 1)

        # Human messages jump ahead of queued job_done while preserving FIFO among humans.
        await bridge._handle_ws_event(make_human_ev("m_h1", 4, "first"))
        await bridge._handle_ws_event(make_human_ev("m_h2", 5, "second"))
        order = []
        while not bridge._turn_queue.empty():
            ev = bridge._turn_queue.get_nowait()
            bridge._turn_queue.task_done()
            order.append(ev["message"]["id"])
        self.assertEqual(order, ["m_h1", "m_h2", "m_j1"])

        await bridge.shutdown()


if __name__ == "__main__":
    unittest.main()
