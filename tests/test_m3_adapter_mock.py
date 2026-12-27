"""Tests for M3: local async STT queue and external `adapters/agy_bridge.py`."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from aiohttp import FormData, WSMsgType, web
from aiohttp.test_utils import AioHTTPTestCase

from adapters.agy_bridge import (
    AgyBridge,
    BridgeConfig,
    load_bridge_config,
    serialize_messages_for_handoff,
)
from server.app import DB_KEY, create_app
from server.auth import create_pairing_code
from server.config import AppConfig, SttConfig, load_config
from server.stickers import list_sticker_packs

MOCK_AGY_SCRIPT = r"""
import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
log_path = os.environ.get("MOCK_AGY_LOG")
def record(entry):
    if log_path:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

def get_arg(flag):
    if flag in args:
        idx = args.index(flag)
        if idx + 1 < len(args):
            return args[idx + 1]
    return None

# Single-turn handoff archival mode (--print <prompt>)
if "--print" in args:
    prompt = get_arg("--print") or ""
    record({"mode": "print", "args": args, "prompt": prompt, "cwd": os.getcwd()})
    delay = float(os.environ.get("MOCK_HANDOFF_DELAY", "0"))
    if delay > 0:
        time.sleep(delay)
    behavior = os.environ.get("MOCK_HANDOFF_BEHAVIOR", "ARCHIVED")
    if behavior == "FAIL":
        sys.stderr.write("mock handoff boom\n")
        sys.exit(2)
    print(json.dumps({"status": "SUCCESS", "response": behavior}, ensure_ascii=False), flush=True)
    sys.exit(0)

# Interactive stream-json mode
conv_id = get_arg("--conversation") or f"conv-{os.getpid()}-1"
model = get_arg("--model")
record({"mode": "stream", "args": args, "conversation_arg": get_arg("--conversation"), "model": model, "cwd": os.getcwd()})

init_event = {"event": "init", "conversation_id": conv_id, "init": {"cwd": os.getcwd(), "tools": []}}
print(json.dumps(init_event, ensure_ascii=False), flush=True)

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    record({"mode": "stdin", "payload": msg, "conversation_id": conv_id, "model": model})
    if msg.get("event") != "user" or not isinstance(msg.get("message"), dict):
        print(json.dumps({"event": "result", "result": {"conversation_id": conv_id, "status": "ERROR", "error": "bad event"}}), flush=True)
        continue
    content = str(msg["message"].get("content") or "")

    if "后台静默会话归档任务" in content:
        record({"mode": "print", "args": args, "conversation_arg": get_arg("--conversation"), "prompt": content, "cwd": os.getcwd()})
        delay = float(os.environ.get("MOCK_HANDOFF_DELAY", "0"))
        if delay > 0:
            time.sleep(delay)
        behavior = os.environ.get("MOCK_HANDOFF_BEHAVIOR", "ARCHIVED")
        if behavior == "FAIL":
            print(json.dumps({"event": "result", "result": {"conversation_id": conv_id, "status": "ERROR", "error": "mock handoff boom"}}), flush=True)
            continue
        reply = behavior
    elif "TRIGGER_SLOW" in content:
        print(json.dumps({"event": "step_update", "step_update": {"conversation_id": conv_id, "step_type": "agent_response", "state": "ACTIVE", "text_delta": "working..."}}), flush=True)
        time.sleep(10)
        reply = "SLOW_DONE"
    elif "TRIGGER_COMPACT" in content:
        print(json.dumps({"event": "step_update", "step_update": {"conversation_id": conv_id, "step_type": "context_compaction", "state": "DONE"}}), flush=True)
        reply = "COMPACT_OK"
    elif "MENTION_WORD" in content:
        reply = "The word compact in normal text should not emit a notice."
    else:
        reply = f"ECHO[{conv_id}|{model or 'default'}]: {content}"

    print(json.dumps({"event": "step_update", "step_update": {"conversation_id": conv_id, "step_type": "agent_response", "state": "ACTIVE", "text_delta": reply}}, ensure_ascii=False), flush=True)
    print(json.dumps({"event": "result", "result": {"conversation_id": conv_id, "status": "SUCCESS", "response": reply, "num_turns": 1}}, ensure_ascii=False), flush=True)
"""

MOCK_STT_CMD_SCRIPT = r"""
import json, sys
print(json.dumps({"text": "你好喵这是命令转写测试"}, ensure_ascii=False))
"""


class TestM3SttAndBridge(AioHTTPTestCase):
    async def get_application(self) -> web.Application:
        self._tmpdir = tempfile.TemporaryDirectory()
        root = Path(self._tmpdir.name)
        self._root = root

        web_dir = root / "web"
        web_dir.mkdir(parents=True, exist_ok=True)
        (web_dir / "index.html").write_text("<h1>AgentChat</h1>", encoding="utf-8")

        self._workspace = root / "workspace"
        self._workspace.mkdir(parents=True, exist_ok=True)

        self._mock_agy = root / "mock_agy.py"
        self._mock_agy.write_text(MOCK_AGY_SCRIPT, encoding="utf-8")
        self._mock_log = root / "mock_agy.log"

        self._mock_stt = root / "mock_stt.py"
        self._mock_stt.write_text(MOCK_STT_CMD_SCRIPT, encoding="utf-8")

        self._stickers_dir = root / "stickers" / "demo-pack"
        (self._stickers_dir / "memes" / "happy").mkdir(parents=True, exist_ok=True)
        (self._stickers_dir / "memes" / "happy" / "ok.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (self._stickers_dir / "memes.json").write_text(
            json.dumps(
                {
                    "manifest": {"id": "demo-pack", "name": "DemoPack"},
                    "memes": [
                        {
                            "path": "memes/happy/ok.png",
                            "tag": "happy",
                            "caption": "好耶",
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        # Configure command-backed STT using a fast local stub script.
        self._config = AppConfig(
            host="127.0.0.1",
            port=0,
            data_dir=root / "data",
            web_dir=web_dir,
            stickers={"demo-pack": str(self._stickers_dir)},
            stt=SttConfig(
                enabled=True,
                backend="command",
                command=(sys.executable, str(self._mock_stt), "{audio_path}", "{out_dir}"),
                timeout_seconds=10.0,
            ),
        )
        return create_app(self._config)

    async def tearDownAsync(self) -> None:
        await super().tearDownAsync()
        self._tmpdir.cleanup()

    def _server_url(self) -> str:
        return str(self.client.make_url("")).rstrip("/")

    def _read_mock_log(self) -> list[dict[str, Any]]:
        if not self._mock_log.is_file():
            return []
        return [json.loads(line) for line in self._mock_log.read_text(encoding="utf-8").splitlines() if line.strip()]

    async def _pair_owner(self) -> str:
        issued = create_pairing_code(self.app[DB_KEY], ttl_seconds=300)
        resp = await self.client.post(
            "/api/auth/pair",
            json={"code": issued["code"], "device_name": "Phone", "set_cookie": False},
        )
        self.assertEqual(resp.status, 201)
        return (await resp.json())["token"]

    async def _create_agent(self, owner_token: str, agent_id: str = "agy_nest") -> tuple[str, str]:
        resp = await self.client.post(
            "/api/principals",
            json={"id": agent_id, "display_name": "Agent Alpha"},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        self.assertEqual(resp.status, 201)
        data = await resp.json()
        return data["token"], data["room"]["id"]

    async def _upload_asset(self, token: str, filename: str, content: bytes, content_type: str, **extra: str) -> str:
        data = FormData()
        data.add_field("file", content, filename=filename, content_type=content_type)
        for k, v in extra.items():
            data.add_field(k, v)
        resp = await self.client.post(
            "/api/assets",
            data=data,
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(resp.status, 201)
        return (await resp.json())["asset_id"]

    def _make_wrapper_bin(self) -> Path:
        """Create a cross-platform Python wrapper script executed as `agy_bin`."""
        wrapper = self._root / "agy_wrapper.cmd"
        wrapper.write_text(
            f'@echo off\r\n"{sys.executable}" "{self._mock_agy}" %*\r\n',
            encoding="utf-8",
        )
        return wrapper

    def _make_bridge_with_wrapper(self, agent_token: str, *, extra_env: dict[str, str] | None = None, **overrides: Any) -> AgyBridge:
        wrapper = self._make_wrapper_bin()
        env = {"MOCK_AGY_LOG": str(self._mock_log)}
        if extra_env:
            env.update(extra_env)
        cfg = BridgeConfig(
            server_url=self._server_url(),
            agent_id="agy_nest",
            token=agent_token,
            workspace_dir=self._workspace,
            agy_bin=str(wrapper),
            sessions_dir=self._root / "sessions",
            cache_dir=self._root / "cache",
            typing_interval_seconds=0.25,
            stt_wait_seconds=overrides.pop("stt_wait_seconds", 3.0),
            turn_timeout_seconds=15.0,
            handoff_timeout_seconds=10.0,
            reconnect_min_delay=0.1,
            reconnect_max_delay=0.4,
            extra_env=env,
            **overrides,
        )
        return AgyBridge(cfg)

    async def _recv_until(
        self,
        ws: Any,
        predicate: Any,
        *,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            self.assertGreater(remaining, 0, "Timed out waiting for matching WS event")
            msg = await asyncio.wait_for(ws.receive(), timeout=remaining)
            self.assertEqual(msg.type, WSMsgType.TEXT)
            payload = json.loads(msg.data)
            if predicate(payload):
                return payload

    async def test_stt_command_backend_updates_message_and_broadcasts(self) -> None:
        owner_token = await self._pair_owner()
        owner_headers = {"Authorization": f"Bearer {owner_token}"}
        _agent_token, room_id = await self._create_agent(owner_token)
        audio_id = await self._upload_asset(owner_token, "voice.wav", b"RIFF0000WAVE", "audio/wav", duration_ms="2400")

        async with self.client.ws_connect("/ws", headers=owner_headers) as ws:
            await self._recv_until(ws, lambda e: e.get("type") == "ready")

            resp = await self.client.post(
                f"/api/rooms/{room_id}/messages",
                json={"parts": [{"type": "voice", "asset_id": audio_id, "duration_ms": 2400}]},
                headers=owner_headers,
            )
            self.assertEqual(resp.status, 201)
            msg = (await resp.json())["message"]
            self.assertEqual(msg["version"], 1)
            self.assertEqual(msg["parts"][0]["stt_status"], "pending")

            updated_evt = await self._recv_until(
                ws,
                lambda e: e.get("type") == "message.updated" and e["message"]["id"] == msg["id"],
            )
            updated = updated_evt["message"]
            self.assertEqual(updated["version"], 2)
            self.assertEqual(updated["parts"][0]["stt_status"], "done")
            self.assertEqual(updated["parts"][0]["transcript"], "你好喵这是命令转写测试")

        # Sticker pack check in the same app config
        packs = list_sticker_packs(self._config)
        self.assertEqual(len(packs), 1)
        self.assertEqual(packs[0]["items"][0]["label"], "好耶")

    async def test_bridge_persistence_commands_compaction_multimodal_and_handoff_rules(self) -> None:
        owner_token = await self._pair_owner()
        owner_headers = {"Authorization": f"Bearer {owner_token}"}
        agent_token, room_id = await self._create_agent(owner_token)

        img_id = await self._upload_asset(owner_token, "shot.png", b"\x89PNG\r\n\x1a\nimg", "image/png")
        file_id = await self._upload_asset(owner_token, "report.pdf", b"%PDF-1.4", "application/pdf")
        voice_id = await self._upload_asset(owner_token, "voice.wav", b"RIFF0000WAVE", "audio/wav", duration_ms="1500")

        bridge = self._make_bridge_with_wrapper(agent_token)
        bridge_task = asyncio.create_task(bridge.run())
        try:
            async with self.client.ws_connect("/ws", headers=owner_headers) as ws:
                await self._recv_until(ws, lambda e: e.get("type") == "ready")
                # Wait for bridge online presence
                if not self.app[DB_KEY].get_principal("agy_nest") or True:
                    # Wait briefly via /api/principals until online
                    for _ in range(40):
                        p = await self.client.get("/api/principals", headers=owner_headers)
                        plist = (await p.json())["principals"]
                        nest = next((x for x in plist if x["id"] == "agy_nest"), None)
                        if nest and nest["online"]:
                            break
                        await asyncio.sleep(0.05)

                # 1. Multimodal message (text + image + file + voice pending STT + sticker)
                send_resp = await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={
                        "parts": [
                            {"type": "text", "text": "帮我看看这些"},
                            {"type": "image", "asset_id": img_id, "name": "shot.png"},
                            {"type": "file", "asset_id": file_id, "name": "report.pdf"},
                            {"type": "voice", "asset_id": voice_id, "duration_ms": 1500},
                            {"type": "sticker", "pack": "demo-pack", "id": "ok", "file": "memes/happy/ok.png", "label": "好耶"},
                        ]
                    },
                    headers=owner_headers,
                )
                self.assertEqual(send_resp.status, 201)

                typing_evt = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "typing" and e.get("principal_id") == "agy_nest" and e.get("active") is True,
                )
                self.assertEqual(typing_evt["room_id"], room_id)

                reply1 = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created" and e["message"]["sender_id"] == "agy_nest" and e["message"]["sender_kind"] == "agent",
                )
                reply_text1 = reply1["message"]["parts"][0]["text"]
                self.assertIn("帮我看看这些", reply_text1)
                self.assertIn("shot.png", reply_text1)
                self.assertIn("report.pdf", reply_text1)
                self.assertIn("你好喵这是命令转写测试", reply_text1)
                self.assertIn("好耶", reply_text1)
                self.assertIn(str(self._root / "cache" / "agy_nest"), reply_text1)

                # Session persisted
                session_file = self._root / "sessions" / "agy_nest.json"
                self.assertTrue(session_file.is_file())
                saved_conv = json.loads(session_file.read_text(encoding="utf-8"))["conversation_id"]
                self.assertTrue(saved_conv)

                # 2. Normal text containing word "compact" MUST NOT trigger compaction notice
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "MENTION_WORD"}]},
                    headers=owner_headers,
                )
                r_word = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created" and e["message"]["sender_id"] == "agy_nest",
                )
                self.assertEqual(r_word["message"]["sender_kind"], "agent")
                self.assertIn("compact", r_word["message"]["parts"][0]["text"])

                # 3. Structured compaction event emits notice bar
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "TRIGGER_COMPACT"}]},
                    headers=owner_headers,
                )
                compact_notice = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created"
                    and e["message"]["sender_kind"] == "system"
                    and "压缩" in e["message"]["parts"][0]["text"],
                )
                self.assertEqual(compact_notice["message"]["parts"][0]["type"], "notice")
                await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created"
                    and e["message"]["sender_kind"] == "agent"
                    and "COMPACT_OK" in e["message"]["parts"][0]["text"],
                )

                # 4. /model switches model and persists
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "/model gemini-test"}]},
                    headers=owner_headers,
                )
                model_notice = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created"
                    and e["message"]["sender_kind"] == "system"
                    and "gemini-test" in e["message"]["parts"][0]["text"],
                )
                self.assertIn("模型", model_notice["message"]["parts"][0]["text"])
                self.assertEqual(json.loads(session_file.read_text(encoding="utf-8"))["model"], "gemini-test")

                # 5. /stop aborts slow generation while keeping conversation_id
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "TRIGGER_SLOW"}]},
                    headers=owner_headers,
                )
                await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "typing" and e.get("principal_id") == "agy_nest" and e.get("active") is True,
                )
                await asyncio.sleep(0.25)
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "/stop"}]},
                    headers=owner_headers,
                )
                stop_notice = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created"
                    and e["message"]["sender_kind"] == "system"
                    and "中止" in e["message"]["parts"][0]["text"],
                )
                self.assertIn("已中止", stop_notice["message"]["parts"][0]["text"])
                self.assertEqual(json.loads(session_file.read_text(encoding="utf-8"))["conversation_id"], saved_conv)

                # 6. /new switches immediately and archives handoff in background (with placeholders & rules)
                bridge.cfg.extra_env["MOCK_HANDOFF_DELAY"] = "0.35"
                bridge.cfg.extra_env["MOCK_HANDOFF_BEHAVIOR"] = "ARCHIVED"
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "/new"}]},
                    headers=owner_headers,
                )
                new_notice = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created"
                    and e["message"]["sender_kind"] == "system"
                    and "新会话" in e["message"]["parts"][0]["text"],
                    timeout=1.5,
                )
                self.assertIn("新会话", new_notice["message"]["parts"][0]["text"])
                self.assertIsNone(json.loads(session_file.read_text(encoding="utf-8"))["conversation_id"])

                archived_notice = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created"
                    and e["message"]["sender_kind"] == "system"
                    and "已归档" in e["message"]["parts"][0]["text"],
                    timeout=5.0,
                )
                self.assertIn("记忆已归档", archived_notice["message"]["parts"][0]["text"])

                # Verify handoff was acked and prompt obeyed all 3 archival rules
                hof_resp = await self.client.get("/api/handoffs?status=pending", headers=owner_headers)
                self.assertEqual((await hof_resp.json())["handoffs"], [])
                print_entries = [e for e in self._read_mock_log() if e.get("mode") == "print"]
                self.assertGreaterEqual(len(print_entries), 1)
                self.assertIsNone(print_entries[-1]["conversation_arg"])
                prompt = print_entries[-1]["prompt"]
                self.assertIn("[发图片: shot.png]", prompt)
                self.assertIn("[发文件: report.pdf]", prompt)
                self.assertIn("[语音: 你好喵这是命令转写测试]", prompt)
                self.assertIn("[表情: 好耶]", prompt)
                self.assertIn("diary/", prompt)
                self.assertIn("SKIPPED", prompt)
                self.assertIn("禁止输出任何闲聊", prompt)
        finally:
            await bridge.shutdown()
            bridge_task.cancel()
            try:
                await bridge_task
            except asyncio.CancelledError:
                pass

        # 7. Restarting bridge reuses persisted conversation_id and polls pending offline handoffs
        self._mock_log.unlink(missing_ok=True)
        # First send a message and /new while bridge is offline, leaving a pending handoff.
        await self.client.post(
            f"/api/rooms/{room_id}/messages",
            json={"parts": [{"type": "text", "text": "离线消息"}]},
            headers=owner_headers,
        )
        new_offline = await self.client.post(
            f"/api/rooms/{room_id}/messages",
            json={"parts": [{"type": "text", "text": "/new"}]},
            headers=owner_headers,
        )
        offline_hof = (await new_offline.json())["handoff"]
        self.assertIsNotNone(offline_hof)

        # Write a fake persisted conversation_id to verify restart resumes it.
        (self._root / "sessions" / "agy_nest.json").write_text(
            json.dumps({"conversation_id": "conv-resumed-xyz", "model": "gemini-test"}),
            encoding="utf-8",
        )
        bridge2 = self._make_bridge_with_wrapper(
            agent_token,
            extra_env={"MOCK_HANDOFF_BEHAVIOR": "SKIPPED"},
        )
        task2 = asyncio.create_task(bridge2.run())
        try:
            async with self.client.ws_connect("/ws", headers=owner_headers) as ws:
                await self._recv_until(ws, lambda e: e.get("type") == "ready")
                # Wait for offline handoff to be processed and acked (SKIPPED -> acked silently)
                for _ in range(50):
                    r = await self.client.get("/api/handoffs?status=pending", headers=owner_headers)
                    if not (await r.json())["handoffs"]:
                        break
                    await asyncio.sleep(0.05)
                r_all = await self.client.get("/api/handoffs?status=acked", headers=owner_headers)
                acked_ids = [h["id"] for h in (await r_all.json())["handoffs"]]
                self.assertIn(offline_hof["id"], acked_ids)

                # Send next message and verify resumed --conversation flag was passed
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "重启后继续聊"}]},
                    headers=owner_headers,
                )
                r2 = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created"
                    and e["message"]["sender_id"] == "agy_nest"
                    and e["message"]["sender_kind"] == "agent",
                )
                self.assertIn("conv-resumed-xyz", r2["message"]["parts"][0]["text"])
                stream_entries = [e for e in self._read_mock_log() if e.get("mode") == "stream"]
                self.assertTrue(any(e.get("conversation_arg") == "conv-resumed-xyz" for e in stream_entries))
        finally:
            await bridge2.shutdown()
            task2.cancel()
            try:
                await task2
            except asyncio.CancelledError:
                pass

    async def test_failed_handoff_is_not_acked_and_stt_timeout_attaches_audio_path(self) -> None:
        # Use a slow STT stub by patching queue transcriber to sleep beyond stt_wait_seconds.
        owner_token = await self._pair_owner()
        owner_headers = {"Authorization": f"Bearer {owner_token}"}
        agent_token, room_id = await self._create_agent(owner_token)

        # Send a voice message directly with stt_status='pending' via DB bypass? No, use a sleeping command.
        slow_stt = self._root / "slow_stt.py"
        slow_stt.write_text("import time; time.sleep(5); print('late')", encoding="utf-8")
        # Override app STT command temporarily
        from server.app import STT_QUEUE_KEY
        from server.stt import SttQueue

        async def _slow(_path: Path) -> str:
            await asyncio.sleep(3.0)
            return "late"

        self.app[STT_QUEUE_KEY]._transcriber = _slow
        audio_id = await self._upload_asset(owner_token, "late.wav", b"RIFF0000WAVE", "audio/wav", duration_ms="900")

        bridge = self._make_bridge_with_wrapper(
            agent_token,
            stt_wait_seconds=0.2,
            extra_env={"MOCK_HANDOFF_BEHAVIOR": "FAIL"},
        )
        task = asyncio.create_task(bridge.run())
        try:
            async with self.client.ws_connect("/ws", headers=owner_headers) as ws:
                await self._recv_until(ws, lambda e: e.get("type") == "ready")
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "voice", "asset_id": audio_id, "duration_ms": 900}]},
                    headers=owner_headers,
                )
                reply = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created" and e["message"]["sender_kind"] == "agent",
                    timeout=5.0,
                )
                text = reply["message"]["parts"][0]["text"]
                self.assertIn("未转写", text)
                self.assertIn("本地音频路径", text)

                # Trigger /new -> failing handoff must remain pending (not acked)
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "/new"}]},
                    headers=owner_headers,
                )
                await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created"
                    and e["message"]["sender_kind"] == "system"
                    and "新会话" in e["message"]["parts"][0]["text"],
                )
                await asyncio.sleep(0.5)
                pending = (await (await self.client.get("/api/handoffs?status=pending", headers=owner_headers)).json())["handoffs"]
                self.assertEqual(len(pending), 1)
        finally:
            await bridge.shutdown()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def test_ws_reconnect_after_forced_disconnect(self) -> None:
        from server.app import WS_HUB_KEY

        owner_token = await self._pair_owner()
        owner_headers = {"Authorization": f"Bearer {owner_token}"}
        agent_token, room_id = await self._create_agent(owner_token)

        bridge = self._make_bridge_with_wrapper(agent_token)
        task = asyncio.create_task(bridge.run())
        try:
            async with self.client.ws_connect("/ws", headers=owner_headers) as ws:
                await self._recv_until(ws, lambda e: e.get("type") == "ready")
                for _ in range(40):
                    if self.app[WS_HUB_KEY].is_online("agy_nest"):
                        break
                    await asyncio.sleep(0.05)
                self.assertTrue(self.app[WS_HUB_KEY].is_online("agy_nest"))

                # Force-drop the adapter's WS connection from the server side.
                await self.app[WS_HUB_KEY].disconnect_principal("agy_nest", message="simulated_drop")
                await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "presence" and e.get("principal_id") == "agy_nest" and e.get("online") is False,
                )

                # Wait for automatic reconnect.
                await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "presence" and e.get("principal_id") == "agy_nest" and e.get("online") is True,
                    timeout=5.0,
                )

                # Verify message exchange works normally after reconnect.
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "重连后你好"}]},
                    headers=owner_headers,
                )
                reply = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created" and e["message"]["sender_kind"] == "agent",
                    timeout=5.0,
                )
                self.assertIn("重连后你好", reply["message"]["parts"][0]["text"])
        finally:
            await bridge.shutdown()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


class TestSerializeAndConfigLoaders(unittest.TestCase):
    def test_serialize_messages_preserves_non_text_placeholders(self) -> None:
        text = serialize_messages_for_handoff(
            [
                {
                    "seq": 1,
                    "sender_id": "owner",
                    "sender_kind": "human",
                    "parts": [
                        {"type": "text", "text": "看这个"},
                        {"type": "image", "name": "a.png"},
                        {"type": "file", "name": "b.pdf"},
                        {"type": "voice", "duration_ms": 2300, "transcript": "语音内容"},
                        {"type": "voice", "duration_ms": 1100, "transcript": None},
                        {"type": "sticker", "label": "贴贴"},
                        {"type": "notice", "text": "灰条"},
                    ],
                }
            ],
            room_kind="dm",
            room_id="rm_1",
        )
        self.assertIn("[发图片: a.png]", text)
        self.assertIn("[发文件: b.pdf]", text)
        self.assertIn("[语音: 语音内容]", text)
        self.assertIn("[语音: 1.1s 未转写]", text)
        self.assertIn("[表情: 贴贴]", text)
        self.assertIn("[系统提示: 灰条]", text)

    def test_load_bridge_config_from_server_config_shape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            sess_dir = data_dir / "agy_sessions"
            sess_dir.mkdir(parents=True)
            (sess_dir / "bot1.token").write_text("secret-token-123\n", encoding="utf-8")
            cfg_path = data_dir / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "host": "127.0.0.1",
                        "port": 8780,
                        "agents": [
                            {
                                "id": "bot1",
                                "display_name": "Bot1",
                                "bridge": {
                                    "agy_bin": "agy.exe",
                                    "workspace_dir": "ws",
                                    "token_file": "data/agy_sessions/bot1.token",
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            server_cfg = load_config(cfg_path, base_dir=Path(tmp))
            self.assertEqual(len(server_cfg.agents), 1)
            bridge_cfg = load_bridge_config(cfg_path, agent_id="bot1")
            self.assertEqual(bridge_cfg.agent_id, "bot1")
            self.assertEqual(bridge_cfg.token, "secret-token-123")
            self.assertEqual(bridge_cfg.server_url, "http://127.0.0.1:8780")


if __name__ == "__main__":
    unittest.main()
