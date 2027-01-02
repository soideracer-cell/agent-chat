"""Tests for Batch A (smart reply, wait_for_stt=False, sticker metadata) and Batch B (agentchat_mcp)."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from typing import Any

from aiohttp import ClientSession, WSMsgType, web
from aiohttp.test_utils import AioHTTPTestCase

from adapters.agentchat_mcp import AgentChatClient, AgentChatMcpServer
from adapters.agy_bridge import (
    DEFAULT_MCP_SYSTEM_HINT,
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


def _write_test_wav(path: Path, duration_sec: float = 1.25, sample_rate: int = 8000) -> None:
    num_frames = int(duration_sec * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * num_frames)


MOCK_BATCH_AB_AGY_SCRIPT = r"""
import json, os, sys, time, urllib.request

conv_id = "conv-ab-1"
print(json.dumps({"event": "init", "conversation_id": conv_id, "init": {"cwd": os.getcwd()}}), flush=True)

def post_msg(text):
    url = os.environ["MOCK_SERVER_URL"] + "/api/rooms/" + os.environ["MOCK_ROOM_ID"] + "/messages"
    body = json.dumps({"parts": [{"type": "text", "text": text}]}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": "Bearer " + os.environ["MOCK_AGENT_TOKEN"],
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        resp.read()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    content = str((msg.get("message") or {}).get("content") or "")

    if "TRIGGER_MCP_ONLY" in content:
        post_msg("我是通过MCP发出的气泡喵")
        print(json.dumps({"event": "result", "result": {"conversation_id": conv_id, "status": "SUCCESS", "response": ""}}), flush=True)
    elif "TRIGGER_MCP_NO_REPLY_BACKTICKS" in content:
        post_msg("纯表情包MCP收尾")
        print(json.dumps({"event": "result", "result": {"conversation_id": conv_id, "status": "SUCCESS", "response": " `no_reply` "}}), flush=True)
    elif "TRIGGER_NO_REPLY_WITHOUT_MCP" in content:
        print(json.dumps({"event": "result", "result": {"conversation_id": conv_id, "status": "SUCCESS", "response": "NO_REPLY"}}), flush=True)
    elif "TRIGGER_MCP_AND_TEXT" in content:
        post_msg("进度通知：先干一半")
        print(json.dumps({"event": "result", "result": {"conversation_id": conv_id, "status": "SUCCESS", "response": "全部搞定啦"}}), flush=True)
    elif "TRIGGER_WAIT_FOR_INTERLEAVE" in content:
        time.sleep(0.45)
        print(json.dumps({"event": "result", "result": {"conversation_id": conv_id, "status": "SUCCESS", "response": "迟到的回复"}}), flush=True)
    elif "TRIGGER_VOICE_PASS" in content:
        print(json.dumps({"event": "result", "result": {"conversation_id": conv_id, "status": "SUCCESS", "response": "ECHO: " + content}}), flush=True)
    elif "TRIGGER_NO_BRACKET_STICKER" in content:
        print(json.dumps({"event": "result", "result": {"conversation_id": conv_id, "status": "SUCCESS", "response": "普通文本 [表情: 猫娘捧心发射] 保持原样"}}), flush=True)
    else:
        print(json.dumps({"event": "result", "result": {"conversation_id": conv_id, "status": "SUCCESS", "response": "正常顺聊回复"}}), flush=True)
"""


class TestBatchAAndMcp(AioHTTPTestCase):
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
        (self._stickers_dir / "memes" / "happy" / "caption-meme.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (self._stickers_dir / "memes.json").write_text(
            json.dumps(
                {
                    "manifest": {"id": "gemini-neko", "name": "Gemini猫娘"},
                    "memes": [
                        {
                            "path": "memes/happy/big-heart-love.png",
                            "tag": "happy",
                            "caption": "猫娘捧心发射",
                            "keywords": "比心 爱心 heart",
                            "scene": "眯眼甜笑双手捧大爱心",
                            "text_overlay": "",
                        },
                        {
                            "path": "memes/happy/caption-meme.png",
                            "tag": "happy",
                            "caption": "加班猫猫",
                            "keywords": "加班 熬夜",
                            "scene": "敲键盘喊救命",
                            "text_overlay": "马上改好",
                        },
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        self._wav_path = root / "tts.wav"
        _write_test_wav(self._wav_path, duration_sec=1.25)
        self._img_path = root / "pic.png"
        self._img_path.write_bytes(b"\x89PNG\r\n\x1a\nPIC")
        self._file_path = root / "report.md"
        self._file_path.write_text("# report", encoding="utf-8")

        self._mock_agy = root / "mock_ab_agy.py"
        self._mock_agy.write_text(MOCK_BATCH_AB_AGY_SCRIPT, encoding="utf-8")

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

    async def test_stickers_metadata_and_outbound_voice(self) -> None:
        owner_token = await self._pair_owner()
        agent_token, _room_id = await self._create_agent(owner_token)

        resp = await self.client.get("/api/stickers", headers={"Authorization": f"Bearer {owner_token}"})
        self.assertEqual(resp.status, 200)
        items = (await resp.json())["packs"][0]["items"]
        heart = next(i for i in items if i["id"] == "big-heart-love")
        self.assertEqual(heart["scene"], "眯眼甜笑双手捧大爱心")
        self.assertEqual(heart["text_overlay"], "")
        cap = next(i for i in items if i["id"] == "caption-meme")
        self.assertEqual(cap["text_overlay"], "马上改好")

        resolver = OutboundMediaResolver(self._server_url(), {"Authorization": f"Bearer {agent_token}"})
        async with ClientSession() as session:
            parts = await resolver.parse_text_to_parts(
                session,
                f"听这个\n[[voice: {self._wav_path}]]\n[表情: 比心]",
                allow_stickers=False,
            )
            self.assertEqual([p["type"] for p in parts], ["text", "voice", "text"])
            self.assertEqual(parts[1]["stt_status"], "disabled")
            self.assertEqual(parts[1]["duration_ms"], 1250)
            self.assertIn("[表情: 比心]", parts[2]["text"])

    async def test_agentchat_mcp_tools_end_to_end(self) -> None:
        owner_token = await self._pair_owner()
        agent_token, room_id = await self._create_agent(owner_token)

        client = AgentChatClient(self._server_url(), agent_token, default_room_id=room_id)
        server = AgentChatMcpServer(client)

        # Protocol checks
        disc = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "server/discover"})
        self.assertEqual(disc["error"]["code"], -32601)
        init_resp = server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "initialize"})
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "agentchat")
        tools_resp = server.handle_request({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        tool_names = [t["name"] for t in tools_resp["result"]["tools"]]
        self.assertEqual(
            tool_names,
            [
                "search_sticker",
                "send_sticker",
                "send_voice",
                "send_image",
                "send_file",
                "send_message",
                "create_reminder",
                "list_reminders",
                "cancel_reminder",
                "search_messages",
                "update_avatar",
                "update_display_name",
                "set_status",
                "clear_status",
                "run_job",
                "job_status",
                "job_logs",
                "list_jobs",
                "cancel_job",
                "knock",
                "react_message",
                "poke",
                "update_poke_suffix",
                "bookmark_message",
                "list_bookmarks",
                "remove_bookmark",
                "post_moment",
                "list_moments",
                "like_moment",
                "comment_moment",
                "list_bots",
                "create_bot",
                "update_bot",
                "delete_bot",
                "click_action",
                "get_messages",
            ],
        )

        # Run blocking urllib MCP calls in threads so aiohttp event loop stays responsive.
        sr = await asyncio.to_thread(server.call_tool, "search_sticker", {"query": "马上改好"})
        self.assertFalse(sr["isError"])
        sr_data = json.loads(sr["content"][0]["text"])
        self.assertEqual(sr_data["matches"][0]["id"], "caption-meme")
        self.assertTrue(sr_data["matches"][0]["has_text_overlay"])
        self.assertEqual(sr_data["matches"][0]["text_overlay"], "马上改好")

        st_res = await asyncio.to_thread(
            server.call_tool, "send_sticker", {"pack": "gemini-neko", "id": "big-heart-love"}
        )
        self.assertFalse(st_res["isError"])

        v_res = await asyncio.to_thread(server.call_tool, "send_voice", {"path": str(self._wav_path)})
        self.assertFalse(v_res["isError"])
        v_data = json.loads(v_res["content"][0]["text"])
        self.assertEqual(v_data["voice"]["duration_ms"], 1250)

        i_res = await asyncio.to_thread(
            server.call_tool, "send_image", {"path": str(self._img_path), "caption": "看图"}
        )
        self.assertFalse(i_res["isError"])

        f_res = await asyncio.to_thread(server.call_tool, "send_file", {"path": str(self._file_path)})
        self.assertFalse(f_res["isError"])

        m_res = await asyncio.to_thread(server.call_tool, "send_message", {"text": "主动发一条"})
        self.assertFalse(m_res["isError"])

        # Verify all 5 messages persisted in the room with exact part types.
        listed = await self.client.get(
            f"/api/rooms/{room_id}/messages",
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        msgs = (await listed.json())["messages"]
        self.assertEqual(len(msgs), 5)
        self.assertEqual([p["type"] for p in msgs[0]["parts"]], ["sticker"])
        self.assertEqual([p["type"] for p in msgs[1]["parts"]], ["voice"])
        self.assertEqual([p["type"] for p in msgs[2]["parts"]], ["text", "image"])
        self.assertEqual([p["type"] for p in msgs[3]["parts"]], ["file"])
        self.assertEqual([p["type"] for p in msgs[4]["parts"]], ["text"])

        # Exercise get_messages + click_action on a message card with an inline action button.
        card_res = await asyncio.to_thread(
            server.call_tool,
            "send_message",
            {
                "parts": [
                    {"type": "text", "text": "测试卡片"},
                    {"type": "actions", "items": [{"id": "btn_ok", "label": "确定"}]},
                ]
            },
        )
        self.assertFalse(card_res["isError"])
        card_id = json.loads(card_res["content"][0]["text"])["message_id"]

        gm_res = await asyncio.to_thread(server.call_tool, "get_messages", {"limit": 2})
        self.assertFalse(gm_res["isError"])
        gm_data = json.loads(gm_res["content"][0]["text"])
        self.assertEqual(gm_data["count"], 2)
        self.assertEqual(gm_data["messages"][-1]["id"], card_id)
        self.assertEqual(gm_data["messages"][-1]["parts"][1]["items"][0]["id"], "btn_ok")

        ca_res = await asyncio.to_thread(
            server.call_tool,
            "click_action",
            {"message_id": card_id, "action_id": "btn_ok"},
        )
        self.assertFalse(ca_res["isError"])
        ca_data = json.loads(ca_res["content"][0]["text"])
        self.assertTrue(ca_data["ok"])
        self.assertEqual(ca_data["action_id"], "btn_ok")
        self.assertEqual(ca_data["target_id"], "agy_nest")

    async def test_bridge_smart_reply_wait_for_stt_and_mcp_dedup(self) -> None:
        owner_token = await self._pair_owner()
        owner_headers = {"Authorization": f"Bearer {owner_token}"}
        agent_token, room_id = await self._create_agent(owner_token)

        wrapper = self._root / "agy_ab_wrapper.cmd"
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
            wait_for_stt=False,
            mcp_enabled=True,
            system_hint=DEFAULT_MCP_SYSTEM_HINT,
            extra_env={
                "MOCK_SERVER_URL": self._server_url(),
                "MOCK_ROOM_ID": room_id,
                "MOCK_AGENT_TOKEN": agent_token,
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

                # 1. Normal 1v1 reply must NOT attach reply_to_id.
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "你好"}]},
                    headers=owner_headers,
                )
                r1 = await self._recv_until(
                    ws, lambda e: e.get("type") == "message.created" and e["message"]["sender_kind"] == "agent"
                )
                self.assertIsNone(r1["message"]["reply_to_id"])

                # Verify isolated MCP config was written under cache dir, NOT workspace dir.
                self.assertTrue((cfg.agent_cache_dir / ".agents" / "mcp_config.json").is_file())
                self.assertFalse((self._workspace / ".agents" / "mcp_config.json").exists())

                # 2. When another message arrives while thinking, reply_to_id MUST be attached.
                s_resp = await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "TRIGGER_WAIT_FOR_INTERLEAVE"}]},
                    headers=owner_headers,
                )
                trigger_id = (await s_resp.json())["message"]["id"]
                await asyncio.sleep(0.1)
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "插话一条"}]},
                    headers=owner_headers,
                )
                r2 = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created"
                    and e["message"]["sender_kind"] == "agent"
                    and "迟到的回复" in e["message"]["parts"][0]["text"],
                )
                self.assertEqual(r2["message"]["reply_to_id"], trigger_id)

                # 3. MCP-only send with empty final response must NOT emit fallback notice.
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "TRIGGER_MCP_ONLY"}]},
                    headers=owner_headers,
                )
                r3 = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created"
                    and e["message"]["sender_kind"] == "agent"
                    and "通过MCP发出" in e["message"]["parts"][0]["text"],
                )
                self.assertEqual(r3["message"]["parts"][0]["type"], "text")
                # Also verify no system notice appeared right after.
                listed = await self.client.get(
                    f"/api/rooms/{room_id}/messages?after_seq={r3['message']['seq']}",
                    headers=owner_headers,
                )
                after = (await listed.json())["messages"]
                self.assertEqual([m for m in after if m["sender_kind"] == "system"], [])

                # 4. MCP send + non-empty final prose delivers BOTH messages cleanly.
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "TRIGGER_MCP_AND_TEXT"}]},
                    headers=owner_headers,
                )
                await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created"
                    and e["message"]["sender_kind"] == "agent"
                    and "进度通知" in e["message"]["parts"][0]["text"],
                )
                await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created"
                    and e["message"]["sender_kind"] == "agent"
                    and "全部搞定啦" in e["message"]["parts"][0]["text"],
                )

                # 5. mcp_enabled disables bracket `[表情: ...]` rewriting (no conflict with agy-meme lock).
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "TRIGGER_NO_BRACKET_STICKER"}]},
                    headers=owner_headers,
                )
                r5 = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created"
                    and e["message"]["sender_kind"] == "agent"
                    and "保持原样" in e["message"]["parts"][0]["text"],
                )
                self.assertEqual([p["type"] for p in r5["message"]["parts"]], ["text"])

                # 6. `NO_REPLY` (even backtick-wrapped/lowercase) is swallowed ONLY when agent_already_sent is True.
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "TRIGGER_MCP_NO_REPLY_BACKTICKS"}]},
                    headers=owner_headers,
                )
                r6 = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created"
                    and e["message"]["sender_kind"] == "agent"
                    and "纯表情包MCP收尾" in e["message"]["parts"][0]["text"],
                )
                # Next turn WITHOUT MCP sending (e.g. after react_message / poke / moment):
                # standalone `NO_REPLY` sentinel MUST also be swallowed silently.
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "TRIGGER_NO_REPLY_WITHOUT_MCP"}]},
                    headers=owner_headers,
                )
                await self.client.post(
                    f"/api/rooms/{room_id}/messages",
                    json={"parts": [{"type": "text", "text": "FOLLOWUP_AFTER_SILENT_NO_REPLY"}]},
                    headers=owner_headers,
                )
                r7 = await self._recv_until(
                    ws,
                    lambda e: e.get("type") == "message.created"
                    and e["message"]["sender_kind"] == "agent"
                    and e["message"]["seq"] > r6["message"]["seq"],
                )
                self.assertEqual(r7["message"]["parts"], [{"type": "text", "text": "正常顺聊回复"}])
        finally:
            await bridge.shutdown()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


class TestMcpConfigLoader(unittest.TestCase):
    def test_mcp_enabled_selects_mcp_system_hint_and_wait_for_stt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            sess_dir = data_dir / "agy_sessions"
            sess_dir.mkdir(parents=True)
            (sess_dir / "b1.token").write_text("tok\n", encoding="utf-8")
            cfg_path = data_dir / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "host": "127.0.0.1",
                        "port": 8780,
                        "agents": [
                            {
                                "id": "b1",
                                "display_name": "B1",
                                "bridge": {
                                    "workspace_dir": "ws",
                                    "token_file": "data/agy_sessions/b1.token",
                                    "mcp_enabled": True,
                                    "wait_for_stt": False,
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_bridge_config(cfg_path, agent_id="b1")
            self.assertTrue(cfg.mcp_enabled)
            self.assertFalse(cfg.wait_for_stt)
            self.assertEqual(cfg.system_hint, DEFAULT_MCP_SYSTEM_HINT)
            self.assertIn("NO_REPLY", cfg.system_hint or "")
            self.assertIn("schedule", cfg.system_hint or "")
            self.assertNotIn("留空", (cfg.system_hint or "").replace("不要留空", ""))


if __name__ == "__main__":
    unittest.main()
