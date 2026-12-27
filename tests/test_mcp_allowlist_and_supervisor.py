"""Tests for MCP sticker pack allowlist and supervisor external worker config."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from adapters.agentchat_mcp import AgentChatMcpServer
from adapters.agy_bridge import AgySessionRunner, BridgeConfig, SessionStore, load_bridge_config
from scripts.supervisor import _load_runtime_config


class _FakeStickerClient:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def list_stickers(self) -> list[dict[str, Any]]:
        return [
            {
                "id": "gemini-neko",
                "name": "Gemini猫娘",
                "count": 1,
                "items": [{"id": "neko_1", "file": "memes/happy/neko.png", "label": "猫娘摸鱼", "keywords": "摸鱼"}],
            },
            {
                "id": "pack-beta",
                "name": "Bot Beta",
                "count": 1,
                "items": [{"id": "fish_1", "file": "memes/happy/fish.png", "label": "摸鱼贴纸", "keywords": "摸鱼"}],
            },
        ]

    def send_message(self, parts: list[dict[str, Any]], *, room_id: str | None = None, reply_to_id: str | None = None) -> dict[str, Any]:
        self.sent.append({"parts": parts, "room_id": room_id, "reply_to_id": reply_to_id})
        return {"message": {"id": "msg_1", "seq": 1}}


class TestMcpAllowlistAndSupervisor(unittest.TestCase):
    def test_mcp_allowed_packs_filters_search_and_blocks_send(self) -> None:
        client = _FakeStickerClient()
        srv_fish = AgentChatMcpServer(client, allowed_packs="pack-beta, pack-beta-extra")

        res = srv_fish.call_tool("search_sticker", {"query": "摸鱼"})
        self.assertFalse(res["isError"])
        payload = json.loads(res["content"][0]["text"])
        self.assertEqual([p["id"] for p in payload["packs"]], ["pack-beta"])
        self.assertEqual([m["pack"] for m in payload["matches"]], ["pack-beta"])

        # Explicit disallowed pack filter returns zero matches
        res_other = srv_fish.call_tool("search_sticker", {"query": "摸鱼", "pack": "gemini-neko"})
        self.assertFalse(res_other["isError"])
        self.assertEqual(json.loads(res_other["content"][0]["text"])["count"], 0)

        # Sending from disallowed pack is rejected
        bad_send = srv_fish.call_tool("send_sticker", {"pack": "gemini-neko", "id": "neko_1"})
        self.assertTrue(bad_send["isError"])
        self.assertEqual(client.sent, [])

        # Sending from allowed pack succeeds
        ok_send = srv_fish.call_tool("send_sticker", {"pack": "pack-beta", "id": "fish_1"})
        self.assertFalse(ok_send["isError"])
        self.assertEqual(len(client.sent), 1)
        self.assertEqual(client.sent[0]["parts"][0]["pack"], "pack-beta")

        # Empty/None allowlist stays backwards compatible (all packs visible)
        srv_all = AgentChatMcpServer(client, allowed_packs=None)
        res_all = srv_all.call_tool("search_sticker", {"query": "摸鱼"})
        self.assertEqual(json.loads(res_all["content"][0]["text"])["count"], 2)

    def test_agy_bridge_injects_allowed_sticker_packs_into_mcp_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = BridgeConfig(
                server_url="http://127.0.0.1:8780",
                agent_id="agy_nest",
                token="aca_test",
                workspace_dir=root,
                sessions_dir=root / "sessions",
                cache_dir=root / "cache",
                mcp_enabled=True,
                allowed_sticker_packs=("gemini-neko", "chat-loot"),
            )
            runner = AgySessionRunner(cfg, SessionStore(cfg.session_file))
            mcp_path = runner.write_mcp_config("rm_1")
            data = json.loads(mcp_path.read_text(encoding="utf-8"))
            env = data["mcpServers"]["agentchat"]["env"]
            self.assertEqual(env["AGENTCHAT_MCP_ALLOWED_PACKS"], "gemini-neko,chat-loot")

            # Also verify load_bridge_config parses list format
            cfg_file = root / "config.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "host": "127.0.0.1",
                        "port": 8780,
                        "agents": [
                            {
                                "id": "agy_nest",
                                "bridge": {
                                    "workspace_dir": str(root),
                                    "token": "aca_tok",
                                    "mcp_enabled": True,
                                    "allowed_sticker_packs": ["gemini-neko", "patrol-loot"],
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            loaded = load_bridge_config(cfg_file, agent_id="agy_nest")
            self.assertEqual(loaded.allowed_sticker_packs, ("gemini-neko", "patrol-loot"))

    def test_supervisor_parses_external_workers_alongside_agy_bridge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = root / "config.json"
            bot_cwd = root / "bot_beta"
            bot_cwd.mkdir()
            cfg_file.write_text(
                json.dumps(
                    {
                        "host": "100.64.0.10",
                        "port": 8780,
                        "data_dir": "data",
                        "agents": [
                            {"id": "agy_nest", "enabled": True, "meta": {"adapter": "agy_bridge"}, "bridge": {}},
                            {
                                "id": "bot_beta",
                                "enabled": True,
                                "meta": {"adapter": "external"},
                                "external": {
                                    "command": ["{python}", "modules/agentchat/bridge.py"],
                                    "cwd": str(bot_cwd),
                                    "log_name": "../escape.log",
                                    "env": {"FOO": "bar"},
                                },
                            },
                            {
                                "id": "disabled_bot",
                                "enabled": False,
                                "external": {"command": ["{python}", "x.py"]},
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            rt = _load_runtime_config(cfg_file, root)
            self.assertEqual(rt["bridge_agents"], ["agy_nest"])
            self.assertEqual(len(rt["external_workers"]), 1)
            ext = rt["external_workers"][0]
            self.assertEqual(ext["id"], "bot_beta")
            self.assertEqual(ext["command"], ["{python}", "modules/agentchat/bridge.py"])
            self.assertEqual(ext["cwd"], bot_cwd)
            # Traversal log_name must be sanitized
            self.assertEqual(ext["log_name"], "bot_beta_bridge.log")
            self.assertEqual(ext["env"], {"FOO": "bar"})


if __name__ == "__main__":
    unittest.main()
