"""Unit and integration tests for bridge permission/error handling, STT wait, and outbound media."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from aiohttp import ClientSession, WSMsgType, web
from aiohttp.test_utils import AioHTTPTestCase

from adapters.agy_bridge import (
    DEFAULT_OUTBOUND_MEDIA_HINT,
    AgyBridge,
    AgySessionRunner,
    BridgeConfig,
    SessionStore,
    load_bridge_config,
)
from adapters.outbound_media import OutboundMediaResolver
from server.app import DB_KEY, create_app
from server.auth import create_pairing_code
from server.config import AppConfig

MOCK_PERMISSION_AGY_SCRIPT = r"""
import json, os, sys

args = sys.argv[1:]
conv_id = "conv-perm-1"
print(json.dumps({"event": "init", "conversation_id": conv_id, "init": {"cwd": os.getcwd()}}), flush=True)

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    content = str((msg.get("message") or {}).get("content") or "")

    if "TRIGGER_DENY_EMPTY" in content:
        # Exact shape observed from real agy.exe stream-json when permission is denied.
        print(json.dumps({
            "event": "step_update",
            "step_update": {
                "conversation_id": conv_id,
                "step_index": 2,
                "state": "ERROR",
                "step_type": "tool",
                "tool_name": "run_command",
                "tool_info": {
                    "name": "run_command",
                    "error": {
                        "type": "TOOL_ERROR",
                        "message": "permission check failed for unsandboxed \"echo hi\": user denied permission",
                    },
                },
            },
        }), flush=True)
        sys.stderr.write("agy: no output produced — a tool required the \"command\" permission\n")
        sys.stderr.flush()
        print(json.dumps({
            "event": "result",
            "result": {
                "conversation_id": conv_id,
                "status": "SUCCESS",
                "response": "",
                "denied_actions": [{"action": "command", "display_name": "Bash"}],
            },
        }), flush=True)
    elif "TRIGGER_TOOL_ERR_EMPTY" in content:
        print(json.dumps({
            "event": "step_update",
            "step_update": {
                "conversation_id": conv_id,
                "step_index": 2,
                "state": "ERROR",
                "step_type": "tool",
                "tool_name": "write_file",
                "tool_info": {"name": "write_file", "error": {"type": "TOOL_ERROR", "message": "disk full"}},
            },
        }), flush=True)
        print(json.dumps({
            "event": "result",
            "result": {"conversation_id": conv_id, "status": "SUCCESS", "response": ""},
        }), flush=True)
    elif "TRIGGER_EMPTY" in content:
        print(json.dumps({
            "event": "result",
            "result": {"conversation_id": conv_id, "status": "SUCCESS", "response": ""},
        }), flush=True)
    elif "TRIGGER_DENY_PARTIAL" in content:
        reply = "虽然命令被拒了，但我还是先告诉你结果喵"
        print(json.dumps({
            "event": "result",
            "result": {
                "conversation_id": conv_id,
                "status": "SUCCESS",
                "response": reply,
                "denied_actions": [{"action": "command", "display_name": "Bash"}],
            },
        }, ensure_ascii=False), flush=True)
    elif "TRIGGER_MEDIA_REPLY" in content:
        img_path = os.environ["MOCK_OUTBOUND_IMAGE"]
        file_path = os.environ["MOCK_OUTBOUND_FILE"]
        reply = (
            f"给你看结果喵\n"
            f"[表情: 比心]\n"
            f"[[image: {img_path}]]\n"
            f"[[file: {file_path}]]\n"
            f"还有这个未匹配 [表情: 根本不存在的表情xyz]"
        )
        print(json.dumps({
            "event": "result",
            "result": {"conversation_id": conv_id, "status": "SUCCESS", "response": reply},
        }, ensure_ascii=False), flush=True)
    else:
        has_hint = "AgentChat" in content and "[[image:" in content
        reply = f"OK(hint={has_hint}): {content}"
        print(json.dumps({
            "event": "result",
            "result": {"conversation_id": conv_id, "status": "SUCCESS", "response": reply},
        }, ensure_ascii=False), flush=True)
"""


class TestBridgeCommandAndConfig(unittest.TestCase):
    def test_build_command_adds_cache_and_extra_dirs_deduplicated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "workspace"
            cache = root / "cache"
            extra1 = root / "shared_docs"
            ws.mkdir()
            extra1.mkdir()

            cfg = BridgeConfig(
                server_url="http://127.0.0.1:8780",
                agent_id="bot1",
                token="tok",
                workspace_dir=ws,
                cache_dir=cache,
                sessions_dir=root / "sessions",
                extra_dirs=(ws, extra1, extra1, cache / "bot1"),
                skip_permissions=True,
            )
            store = SessionStore(cfg.session_file)
            runner = AgySessionRunner(cfg, store)
            cmd = runner._build_command()

            add_dirs: list[str] = []
            for i, arg in enumerate(cmd):
                if arg == "--add-dir":
                    add_dirs.append(cmd[i + 1])

            self.assertEqual(
                [Path(p).resolve() for p in add_dirs],
                [(cache / "bot1").resolve(), extra1.resolve()],
            )
            self.assertIn("--dangerously-skip-permissions", cmd)

    def test_load_bridge_config_defaults_and_extra_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            sess_dir = data_dir / "agy_sessions"
            sess_dir.mkdir(parents=True)
            (sess_dir / "bot1.token").write_text("tok-123\n", encoding="utf-8")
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
                                    "extra_dirs": ["docs", "tools"],
                                    "token_file": "data/agy_sessions/bot1.token",
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_bridge_config(cfg_path, agent_id="bot1")
            self.assertEqual(cfg.stt_wait_seconds, 45.0)
            self.assertEqual(cfg.extra_dirs, ((root / "docs").resolve(), (root / "tools").resolve()))
            self.assertTrue(cfg.outbound_media_enabled)
            self.assertEqual(cfg.system_hint, DEFAULT_OUTBOUND_MEDIA_HINT)


class TestOutboundMediaAndFallbacks(AioHTTPTestCase):
    async def get_application(self) -> web.Application:
        self._tmpdir = tempfile.TemporaryDirectory()
        root = Path(self._tmpdir.name)
        self._root = root

        web_dir = root / "web"
        web_dir.mkdir()
        (web_dir / "index.html").write_text("<h1>test</h1>", encoding="utf-8")

        self._workspace = root / "workspace"
        self._workspace.mkdir()

        self._stickers_dir = root / "stickers" / "gemini-neko"
        (self._stickers_dir / "memes" / "happy").mkdir(parents=True)
        (self._stickers_dir / "memes" / "happy" / "big-heart-love.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (self._stickers_dir / "memes" / "happy" / "all-checks-pass.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (self._stickers_dir / "memes.json").write_text(
            json.dumps(
                {
                    "manifest": {"id": "gemini-neko", "name": "Gemini猫娘"},
                    "memes": [
                        {
                            "path": "memes/happy/big-heart-love.png",
                            "tag": "happy",
                            "caption": "猫娘捧心发射",
                            "keywords": "比心 爱心 喜欢 贴贴 heart love",
                        },
                        {
                            "path": "memes/happy/all-checks-pass.png",
                            "tag": "happy",
                            "caption": "测试全绿通过",
                            "keywords": "通过 对勾 绿灯 LGTM pass",
                        },
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        self._sample_img = root / "sample.png"
        self._sample_img.write_bytes(b"\x89PNG\r\n\x1a\nSAMPLE")
        self._sample_file = root / "notes.txt"
        self._sample_file.write_text("hello agentchat", encoding="utf-8")

        self._mock_agy = root / "mock_perm_agy.py"
        self._mock_agy.write_text(MOCK_PERMISSION_AGY_SCRIPT, encoding="utf-8")

        cfg = AppConfig(
            host="127.0.0.1",
            port=0,
            data_dir=root / "data",
            web_dir=web_dir,
            stickers={"gemini-neko": str(self._stickers_dir)},
        )
        return create_app(cfg)

    async def tearDownAsync(self) -> None:
        await super().tearDownAsync()
        self._tmpdir.cleanup()

    def _server_url(self) -> str:
        return str(self.client.make_url("")).rstrip("/")

    async def _pair_owner(self) -> str:
        issued = create_pairing_code(self.app[DB_KEY], ttl_seconds=300)
        resp = await self.client.post(
            "/api/auth/pair",
            json={"code": issued["code"], "device_name": "Phone", "set_cookie": False},
        )
        self.assertEqual(resp.status, 201)
        return (await resp.json())["token"]

    async def _create_agent(self, owner_token: str) -> tuple[str, str]:
        resp = await self.client.post(
            "/api/principals",
            json={"id": "agy_nest", "display_name": "Agent Alpha"},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        self.assertEqual(resp.status, 201)
        data = await resp.json()
        return data["token"], data["room"]["id"]

    async def _recv_until(self, ws: Any, predicate: Any, *, timeout: float = 5.0) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            self.assertGreater(remaining, 0, "Timed out waiting for WS event")
            msg = await asyncio.wait_for(ws.receive(), timeout=remaining)
            self.assertEqual(msg.type, WSMsgType.TEXT)
            payload = json.loads(msg.data)
            if predicate(payload):
                return payload

    async def test_outbound_media_parser_stickers_uploads_and_fallbacks(self) -> None:
        owner_token = await self._pair_owner()
        agent_token, _room_id = await self._create_agent(owner_token)
        resolver = OutboundMediaResolver(
            self._server_url(),
            {"Authorization": f"Bearer {agent_token}"},
        )

        async with ClientSession() as session:
            # 1. Exact/keyword sticker matching, standalone + inline, no empty text parts.
            parts = await resolver.parse_text_to_parts(
                session,
                "[表情: 比心]\n[表情: all-checks-pass]\n",
            )
            self.assertEqual(len(parts), 2)
            self.assertEqual(parts[0]["type"], "sticker")
            self.assertEqual(parts[0]["pack"], "gemini-neko")
            self.assertEqual(parts[0]["id"], "big-heart-love")
            self.assertEqual(parts[1]["type"], "sticker")
            self.assertEqual(parts[1]["id"], "all-checks-pass")

            # 2. Unmatched sticker preserved verbatim; inline order preserved.
            mixed = await resolver.parse_text_to_parts(
                session,
                "前文 [表情: 比心] 中间 [表情: 没有这张图] 后文",
            )
            self.assertEqual(len(mixed), 3)
            self.assertEqual(mixed[0], {"type": "text", "text": "前文"})
            self.assertEqual(mixed[1]["type"], "sticker")
            self.assertEqual(mixed[1]["id"], "big-heart-love")
            self.assertEqual(mixed[2], {"type": "text", "text": "中间 [表情: 没有这张图] 后文"})

            # 3. Code spans and fenced code blocks are ignored.
            code_text = "示例 `[表情: 比心]` 和\n```\n[[image: " + str(self._sample_img) + "]]\n```"
            code_parts = await resolver.parse_text_to_parts(session, code_text)
            self.assertEqual(code_parts, [{"type": "text", "text": code_text}])

            # 4. Real image/file upload + missing/relative/directory graceful degradation.
            missing = self._root / "missing.png"
            media_parts = await resolver.parse_text_to_parts(
                session,
                (
                    f"先看图\n[[image: {self._sample_img}]]\n"
                    f"再看文件\n[[file: {self._sample_file}]]\n"
                    f"失败1 [[image: {missing}]]\n"
                    f"失败2 [[file: relative/path.txt]]\n"
                    f"失败3 [[file: {self._root}]]"
                ),
            )
            self.assertEqual(media_parts[0], {"type": "text", "text": "先看图"})
            self.assertEqual(media_parts[1]["type"], "image")
            self.assertTrue(media_parts[1]["asset_id"].startswith("ast_"))
            self.assertEqual(media_parts[1]["name"], "sample.png")
            self.assertEqual(media_parts[2], {"type": "text", "text": "再看文件"})
            self.assertEqual(media_parts[3]["type"], "file")
            self.assertTrue(media_parts[3]["asset_id"].startswith("ast_"))
            self.assertEqual(media_parts[3]["name"], "notes.txt")
            self.assertEqual(media_parts[4]["type"], "text")
            self.assertIn("图片发送失败", media_parts[4]["text"])
            self.assertIn("文件不存在", media_parts[4]["text"])
            self.assertIn("绝对路径", media_parts[4]["text"])
            self.assertIn("普通文件", media_parts[4]["text"])

    async def test_bridge_permission_denial_fallbacks_and_outbound_media_e2e(self) -> None:
        owner_token = await self._pair_owner()
        owner_headers = {"Authorization": f"Bearer {owner_token}"}
        agent_token, room_id = await self._create_agent(owner_token)

        wrapper = self._root / "agy_perm_wrapper.cmd"
        wrapper.write_text(
            f'@echo off\r\n"{sys.executable}" "{self._mock_agy}" %*\r\n',
            encoding="utf-8",
        )
        cfg = BridgeConfig(
            server_url=self._server_url(),
            agent_id="agy_nest",
            token=agent_token,
            workspace_dir=self._workspace,
            agy_bin=str(wrapper),
            sessions_dir=self._root / "sessions",
            cache_dir=self._root / "cache",
            typing_interval_seconds=0.3,
            turn_timeout_seconds=10.0,
            extra_env={
                "MOCK_OUTBOUND_IMAGE": str(self._sample_img),
                "MOCK_OUTBOUND_FILE": str(self._sample_file),
            },
        )
        bridge = AgyBridge(cfg)
        task = asyncio.create_task(bridge.run())
        try:
            async with self.client.ws_connect("/ws", headers=owner_headers) as ws:
                await self._recv_until(ws, lambda e: e.get("type") == "ready")
                for _ in range(40):
                    resp = await self.client.get("/api/principals", headers=owner_headers)
                    plist = (await resp.json())["principals"]
                    nest = next((p for p in plist if p["id"] == "agy_nest"), None)
                    if nest and nest["online"]:
                        break
                    await asyncio.sleep(0.05)

                # 1. Permission denial with empty response must emit warning notice (never silent).
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "TRIGGER_DENY_EMPTY"}]},
                    headers=owner_headers,
                )
                deny_notice = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created" and e["message"]["sender_kind"] == "system",
                )
                self.assertEqual(deny_notice["message"]["parts"][0]["type"], "notice")
                self.assertIn("权限被拒", deny_notice["message"]["parts"][0]["text"])
                self.assertIn("Bash", deny_notice["message"]["parts"][0]["text"])

                # 2. Subsequent normal message must continue working seamlessly.
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "继续聊天"}]},
                    headers=owner_headers,
                )
                ok_reply = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created" and e["message"]["sender_kind"] == "agent",
                )
                self.assertIn("继续聊天", ok_reply["message"]["parts"][0]["text"])

                # 3. Tool error with empty response emits error notice.
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "TRIGGER_TOOL_ERR_EMPTY"}]},
                    headers=owner_headers,
                )
                err_notice = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created" and e["message"]["sender_kind"] == "system",
                )
                self.assertEqual(err_notice["message"]["parts"][0]["level"], "error")
                self.assertIn("磁盘空间不足", err_notice["message"]["parts"][0]["text"])
                self.assertIn("disk_full", err_notice["message"]["parts"][0]["text"])

                # 4. Completely empty response emits warning notice.
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "TRIGGER_EMPTY"}]},
                    headers=owner_headers,
                )
                empty_notice = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created" and e["message"]["sender_kind"] == "system",
                )
                self.assertIn("未产出文字回复", empty_notice["message"]["parts"][0]["text"])

                # 5. Partial denial with non-empty reply emits warning notice AND sends the reply.
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "TRIGGER_DENY_PARTIAL"}]},
                    headers=owner_headers,
                )
                partial_notice = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created" and e["message"]["sender_kind"] == "system",
                )
                self.assertIn("部分工具权限被拒", partial_notice["message"]["parts"][0]["text"])
                partial_reply = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created" and e["message"]["sender_kind"] == "agent",
                )
                self.assertIn("虽然命令被拒了", partial_reply["message"]["parts"][0]["text"])

                # 6. Outbound media end-to-end: text + sticker + image + file + unmatched sticker.
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "TRIGGER_MEDIA_REPLY"}]},
                    headers=owner_headers,
                )
                media_reply = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created" and e["message"]["sender_kind"] == "agent",
                )
                parts = media_reply["message"]["parts"]
                self.assertEqual([p["type"] for p in parts], ["text", "sticker", "image", "file", "text"])
                self.assertEqual(parts[0]["text"], "给你看结果喵")
                self.assertEqual(parts[1]["id"], "big-heart-love")
                self.assertEqual(parts[2]["name"], "sample.png")
                self.assertEqual(parts[3]["name"], "notes.txt")
                self.assertIn("[表情: 根本不存在的表情xyz]", parts[4]["text"])
        finally:
            await bridge.shutdown()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def test_resumed_conversation_receives_hint_with_sticker_list_once(self) -> None:
        owner_token = await self._pair_owner()
        owner_headers = {"Authorization": f"Bearer {owner_token}"}
        agent_token, room_id = await self._create_agent(owner_token)

        sessions_dir = self._root / "sessions_resumed"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        (sessions_dir / "agy_nest.json").write_text(
            json.dumps({"conversation_id": "conv-existing-999"}),
            encoding="utf-8",
        )

        wrapper = self._root / "agy_perm_wrapper2.cmd"
        wrapper.write_text(
            f'@echo off\r\n"{sys.executable}" "{self._mock_agy}" %*\r\n',
            encoding="utf-8",
        )
        cfg = BridgeConfig(
            server_url=self._server_url(),
            agent_id="agy_nest",
            token=agent_token,
            workspace_dir=self._workspace,
            agy_bin=str(wrapper),
            sessions_dir=sessions_dir,
            cache_dir=self._root / "cache2",
            typing_interval_seconds=0.3,
            turn_timeout_seconds=10.0,
        )
        bridge = AgyBridge(cfg)
        task = asyncio.create_task(bridge.run())
        try:
            async with self.client.ws_connect("/ws", headers=owner_headers) as ws:
                await self._recv_until(ws, lambda e: e.get("type") == "ready")
                for _ in range(40):
                    resp = await self.client.get("/api/principals", headers=owner_headers)
                    plist = (await resp.json())["principals"]
                    nest = next((p for p in plist if p["id"] == "agy_nest"), None)
                    if nest and nest["online"]:
                        break
                    await asyncio.sleep(0.05)

                # First turn on a resumed conversation MUST carry hint + live sticker labels.
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "第一句"}]},
                    headers=owner_headers,
                )
                first_reply = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created" and e["message"]["sender_kind"] == "agent",
                )
                first_text = first_reply["message"]["parts"][0]["text"]
                self.assertIn("hint=True", first_text)
                self.assertIn("猫娘捧心发射", first_text)
                self.assertIn("测试全绿通过", first_text)

                # Second turn in the same conversation must NOT repeat the hint.
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "第二句"}]},
                    headers=owner_headers,
                )
                second_reply = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created" and e["message"]["sender_kind"] == "agent",
                )
                second_text = second_reply["message"]["parts"][0]["text"]
                self.assertIn("hint=False", second_text)
                self.assertNotIn("猫娘捧心发射", second_text)
        finally:
            await bridge.shutdown()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


class TestNoReplySentinelFiltering(unittest.TestCase):
    def test_multiline_and_backtick_sentinels(self):
        from adapters.agy_bridge import _is_no_reply_sentinel, _strip_no_reply_lines

        for sample in (
            "NO_REPLY",
            "no_reply",
            "`NO_REPLY`",
            "``NO_REPLY``",
            "NO_REPLY\nNO_REPLY",
            "  `NO_REPLY` \n\n  NO_REPLY  \n",
            "`no_reply`\r\n`NO_REPLY`",
        ):
            self.assertTrue(_is_no_reply_sentinel(sample), msg=f"expected sentinel for {sample!r}")

        for sample in (
            "",
            "   \n  ",
            "收到喵\nNO_REPLY",
            "NO_REPLY 不是真的",
            "```text\nNO_REPLY\n```",
        ):
            self.assertFalse(_is_no_reply_sentinel(sample), msg=f"unexpected sentinel for {sample!r}")

        self.assertEqual(_strip_no_reply_lines("NO_REPLY\nNO_REPLY"), "")
        self.assertEqual(_strip_no_reply_lines("第一行喵\nNO_REPLY\n第二行喵\n`NO_REPLY`"), "第一行喵\n第二行喵")
        self.assertEqual(
            _strip_no_reply_lines("说明：\n```txt\nNO_REPLY\n```\nNO_REPLY"),
            "说明：\n```txt\nNO_REPLY\n```",
        )


class TestOptimizationBatchFixes(unittest.IsolatedAsyncioTestCase):
    def test_humanize_turn_error_mappings(self):
        from adapters.agy_bridge import humanize_turn_error

        msg, code = humanize_turn_error("invalid model selection: foo-bar")
        self.assertEqual(code, "model_invalid")
        self.assertIn("模型", msg)

        msg, code = humanize_turn_error("read ECONNRESET at TLSWrap")
        self.assertEqual(code, "net_reset")
        self.assertIn("网络", msg)

        msg, code = humanize_turn_error("upstream proxy 502 Bad Gateway")
        self.assertEqual(code, "net_unavailable")
        self.assertIn("代理", msg)

        msg, code = humanize_turn_error("something completely weird")
        self.assertEqual(code, "turn_error")
        self.assertNotIn("weird", msg)

    async def test_dm_incremental_context_includes_external_self_sent_message(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import AsyncMock
        from adapters.agy_bridge import AgyBridge, BridgeConfig

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = BridgeConfig(
                server_url="http://127.0.0.1:1",
                agent_id="cat_a",
                token="tok",
                workspace_dir=root,
                sessions_dir=root / "sessions",
                cache_dir=root / "cache",
                wait_for_stt=False,
            )
            bridge = AgyBridge(cfg)
            bridge._principal_names["cat_a"] = "星光猫猫"
            bridge.store.set_last_seen_seq("rm_dm", 2)

            bridge._fetch_room_range = AsyncMock(
                return_value=[
                    {
                        "id": "msg_patrol_3",
                        "seq": 3,
                        "sender_id": "cat_a",
                        "retracted": False,
                        "parts": [{"type": "text", "text": "巡检报告：一切正常喵"}],
                    }
                ]
            )
            prompt = await bridge._assemble_prompt(
                {
                    "room_id": "rm_dm",
                    "room_kind": "dm",
                    "sender_display_name": "老大",
                    "message": {
                        "id": "msg_user_4",
                        "seq": 4,
                        "sender_id": "owner",
                        "parts": [{"type": "text", "text": "刚才那条看到了"}],
                    },
                }
            )
            self.assertIn("=== 期间上下文增量 ===", prompt)
            self.assertIn("星光猫猫（己方外部已发）", prompt)
            self.assertIn("巡检报告：一切正常喵", prompt)
            self.assertIn("刚才那条看到了", prompt)


if __name__ == "__main__":
    unittest.main()
