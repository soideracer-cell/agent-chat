"""Unit & integration tests for M6-C1: search_messages MCP, update_avatar, set_status, external themes."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from aiohttp import FormData, WSMsgType
from aiohttp.test_utils import AioHTTPTestCase

from adapters.agentchat_mcp import AgentChatClient as McpHttpClient
from adapters.agentchat_mcp import AgentChatMcpServer
from server.app import DB_KEY, create_app
from server.auth import create_pairing_code, hash_token, pair_device_with_code
from server.config import AppConfig
from server.db import Database, now_ms


def _make_config(tmp_dir: Path, *, themes_dir: Path | None = None) -> AppConfig:
    return AppConfig(
        host="127.0.0.1",
        port=0,
        data_dir=tmp_dir / "data",
        web_dir=Path(__file__).resolve().parent.parent / "web",
        themes_dir=themes_dir,
        agents=(
            {
                "id": "agy_nest",
                "display_name": "Agent Alpha",
                "avatar_emoji": "🐾",
                "meta": {"adapter": "agy_bridge"},
            },
        ),
    )


_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00"
    b"\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class TestLegacyPrincipalsMigration(unittest.TestCase):
    def test_idempotent_status_columns_migration_preserves_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE principals (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL CHECK (kind IN ('human', 'agent', 'system')),
                    display_name TEXT NOT NULL,
                    avatar_asset_id TEXT,
                    avatar_emoji TEXT,
                    token_hash TEXT,
                    description TEXT,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    meta_json TEXT,
                    created_at INTEGER NOT NULL
                );
                INSERT INTO principals (id, kind, display_name, avatar_emoji, created_at)
                VALUES ('owner', 'human', 'Owner', '😎', 1000);
                INSERT INTO principals (id, kind, display_name, avatar_emoji, created_at)
                VALUES ('agy_nest', 'agent', '猫猫', '🐾', 1001);
                """
            )
            conn.commit()
            conn.close()

            db = Database(db_path)
            try:
                db.init_schema()
                # Re-running must remain idempotent and lossless.
                db.init_schema()
                cols = {
                    str(r["name"])
                    for r in db.query_all("PRAGMA table_info(principals)")
                }
                for expected in (
                    "status_preset",
                    "status_emoji",
                    "status_text",
                    "status_expires_at",
                    "status_updated_at",
                ):
                    self.assertIn(expected, cols)
                owner = db.get_principal("owner")
                self.assertIsNotNone(owner)
                assert owner is not None
                self.assertEqual(owner["avatar_emoji"], "😎")
                agent = db.get_principal("agy_nest")
                self.assertIsNotNone(agent)
                assert agent is not None
                self.assertEqual(agent["display_name"], "猫猫")
            finally:
                db.close()


class TestM6C1ApiWsAndMcp(AioHTTPTestCase):
    async def get_application(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.themes_dir = self.tmp_dir / "themes"
        self.themes_dir.mkdir(parents=True, exist_ok=True)
        (self.themes_dir / "nebula-mint.css").write_text(
            '/* @theme name="星云薄荷" mode=dark bar=#102022 desc="外置测试主题" swatches=#102022,#34d399,#f472b6 */\n'
            ':root[data-theme="nebula-mint"] { --bg: #102022; }\n',
            encoding="utf-8",
        )
        return create_app(_make_config(self.tmp_dir, themes_dir=self.themes_dir))

    async def tearDownAsync(self):
        await super().tearDownAsync()
        self._tmp.cleanup()

    async def _setup_tokens(self) -> tuple[str, str, str, str]:
        db = self.app[DB_KEY]
        issued = create_pairing_code(db, ttl_seconds=300, server_url="http://127.0.0.1")
        owner_token, _ = pair_device_with_code(db, raw_code=issued["code"], device_name="Phone")
        agent_token = "agt_test_m6c1_token"
        db.set_principal_token_hash("agy_nest", hash_token(agent_token))
        other_token = "agt_test_other_token"
        _, _ = db.create_agent_principal(
            principal_id="other_bot",
            display_name="Other",
            token_hash=hash_token(other_token),
        )
        room, _ = db.ensure_dm_room("owner", "agy_nest", peer_id="agy_nest")
        return owner_token, agent_token, other_token, str(room["id"])

    async def _wait_for_event(self, ws, target_type: str, timeout: float = 2.0) -> dict:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise AssertionError(f"Timed out waiting for WS event {target_type}")
            msg = await asyncio.wait_for(ws.receive(), timeout=remaining)
            self.assertEqual(msg.type, WSMsgType.TEXT)
            data = json.loads(msg.data)
            if data.get("type") == target_type:
                return data

    def _mcp_server(self, token: str, room_id: str) -> AgentChatMcpServer:
        base_url = str(self.server.make_url("")).rstrip("/")
        return AgentChatMcpServer(McpHttpClient(base_url, token, default_room_id=room_id))

    async def _call_mcp_in_thread(self, server: AgentChatMcpServer, tool: str, args: dict) -> dict:
        res = await asyncio.to_thread(server.call_tool, tool, args)
        text = res["content"][0]["text"]
        return {"isError": res["isError"], "text": text, "data": json.loads(text) if not res["isError"] else None}

    async def test_search_messages_mcp_tool(self) -> None:
        owner_token, agent_token, _other_token, room_id = await self._setup_tokens()
        resp = await self.client.post(
            f"/api/rooms/{room_id}/messages",
            headers={"Authorization": f"Bearer {owner_token}"},
            json={"parts": [{"type": "text", "text": "还记得昨天买的草莓蛋糕吗"}]},
        )
        self.assertEqual(resp.status, 201)
        resp2 = await self.client.post(
            f"/api/rooms/{room_id}/messages",
            headers={"Authorization": f"Bearer {agent_token}"},
            json={"parts": [{"type": "text", "text": "记得呀，超甜的喵"}]},
        )
        self.assertEqual(resp2.status, 201)

        mcp = self._mcp_server(agent_token, room_id)
        listed = mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tool_names = {t["name"] for t in listed["result"]["tools"]}
        self.assertIn("search_messages", tool_names)
        self.assertIn("update_avatar", tool_names)
        self.assertIn("update_display_name", tool_names)
        self.assertIn("set_status", tool_names)
        self.assertIn("clear_status", tool_names)

        out = await self._call_mcp_in_thread(mcp, "search_messages", {"query": "草莓蛋糕", "limit": 10})
        self.assertFalse(out["isError"], out["text"])
        self.assertEqual(out["data"]["count"], 1)
        hit = out["data"]["results"][0]
        self.assertEqual(hit["seq"], 1)
        self.assertEqual(hit["sender_id"], "owner")
        self.assertIn("草莓蛋糕", hit["snippet"])
        self.assertTrue(hit["time_local"])

        # Short 2-char Chinese query fallback
        out_short = await self._call_mcp_in_thread(mcp, "search_messages", {"query": "蛋糕"})
        self.assertFalse(out_short["isError"], out_short["text"])
        self.assertEqual(out_short["data"]["count"], 1)

    async def test_update_avatar_self_only_restrictions_and_ws_broadcast(self) -> None:
        owner_token, agent_token, other_token, room_id = await self._setup_tokens()
        async with self.client.ws_connect("/ws", headers={"Authorization": f"Bearer {owner_token}"}) as owner_ws:
            await self._wait_for_event(owner_ws, "ready")

            # Forbidden: agent cannot modify another principal or sensitive fields.
            r_other = await self.client.patch(
                "/api/me/profile",
                headers={"Authorization": f"Bearer {agent_token}"},
                json={"id": "owner", "avatar_emoji": "💀"},
            )
            self.assertEqual(r_other.status, 403)

            r_enabled = await self.client.patch(
                "/api/me/profile",
                headers={"Authorization": f"Bearer {agent_token}"},
                json={"enabled": False},
            )
            self.assertEqual(r_enabled.status, 403)

            r_patch_owner = await self.client.patch(
                "/api/principals/owner",
                headers={"Authorization": f"Bearer {agent_token}"},
                json={"avatar_emoji": "💀"},
            )
            self.assertEqual(r_patch_owner.status, 403)

            # Reject non-image avatar asset.
            txt_form = FormData()
            txt_form.add_field("file", b"hello", filename="note.txt", content_type="text/plain")
            txt_up = await self.client.post(
                "/api/assets",
                headers={"Authorization": f"Bearer {agent_token}"},
                data=txt_form,
            )
            txt_aid = (await txt_up.json())["asset_id"]
            r_bad_mime = await self.client.patch(
                "/api/me/profile",
                headers={"Authorization": f"Bearer {agent_token}"},
                json={"avatar_asset_id": txt_aid},
            )
            self.assertEqual(r_bad_mime.status, 400)

            # Reject avatar asset belonging to an unrelated room/agent.
            other_form = FormData()
            other_form.add_field("file", _TINY_PNG, filename="secret.png", content_type="image/png")
            other_up = await self.client.post(
                "/api/assets",
                headers={"Authorization": f"Bearer {other_token}"},
                data=other_form,
            )
            other_aid = (await other_up.json())["asset_id"]
            r_forbidden_asset = await self.client.patch(
                "/api/me/profile",
                headers={"Authorization": f"Bearer {agent_token}"},
                json={"avatar_asset_id": other_aid},
            )
            self.assertEqual(r_forbidden_asset.status, 403)

            # Happy path via MCP: upload image and update own avatar -> WS principal.updated broadcast.
            img_path = self.tmp_dir / "neko_avatar.png"
            img_path.write_bytes(_TINY_PNG)
            mcp = self._mcp_server(agent_token, room_id)
            out_img = await self._call_mcp_in_thread(mcp, "update_avatar", {"image_path": str(img_path)})
            self.assertFalse(out_img["isError"], out_img["text"])
            new_aid = out_img["data"]["avatar_asset_id"]

            ev_img = await self._wait_for_event(owner_ws, "principal.updated")
            self.assertEqual(ev_img["principal_id"], "agy_nest")
            self.assertEqual(ev_img["principal"]["avatar_asset_id"], new_aid)

            # Switch to emoji avatar via MCP (clears image avatar so emoji renders immediately).
            out_emoji = await self._call_mcp_in_thread(mcp, "update_avatar", {"emoji": "🌌"})
            self.assertFalse(out_emoji["isError"], out_emoji["text"])
            ev_emoji = await self._wait_for_event(owner_ws, "principal.updated")
            self.assertEqual(ev_emoji["principal"]["avatar_emoji"], "🌌")
            self.assertIsNone(ev_emoji["principal"]["avatar_asset_id"])

            # Display name validation: empty & too long -> 400
            r_empty_name = await self.client.patch(
                "/api/me/profile",
                headers={"Authorization": f"Bearer {agent_token}"},
                json={"display_name": "   "},
            )
            self.assertEqual(r_empty_name.status, 400)
            r_long_name = await self.client.patch(
                "/api/me/profile",
                headers={"Authorization": f"Bearer {agent_token}"},
                json={"display_name": "星" * 40},
            )
            self.assertEqual(r_long_name.status, 400)

            # Happy path via MCP: agent updates its own display_name -> WS principal.updated broadcast.
            out_name = await self._call_mcp_in_thread(mcp, "update_display_name", {"display_name": "星光猫猫"})
            self.assertFalse(out_name["isError"], out_name["text"])
            self.assertEqual(out_name["data"]["display_name"], "星光猫猫")
            ev_name = await self._wait_for_event(owner_ws, "principal.updated")
            self.assertEqual(ev_name["principal_id"], "agy_nest")
            self.assertEqual(ev_name["principal"]["display_name"], "星光猫猫")

    async def test_custom_status_validation_ttl_expiry_and_mcp(self) -> None:
        owner_token, agent_token, _other_token, room_id = await self._setup_tokens()
        async with self.client.ws_connect("/ws", headers={"Authorization": f"Bearer {owner_token}"}) as owner_ws:
            await self._wait_for_event(owner_ws, "ready")

            # Forbidden extra field
            r_extra = await self.client.patch(
                "/api/me/status",
                headers={"Authorization": f"Bearer {agent_token}"},
                json={"preset": "coding", "principal_id": "owner"},
            )
            self.assertEqual(r_extra.status, 403)

            # Invalid preset & length checks
            r_preset = await self.client.patch(
                "/api/me/status",
                headers={"Authorization": f"Bearer {agent_token}"},
                json={"preset": "not_a_preset"},
            )
            self.assertEqual(r_preset.status, 400)

            r_long = await self.client.patch(
                "/api/me/status",
                headers={"Authorization": f"Bearer {agent_token}"},
                json={"text": "x" * 60},
            )
            self.assertEqual(r_long.status, 400)

            r_long_emoji = await self.client.patch(
                "/api/me/status",
                headers={"Authorization": f"Bearer {agent_token}"},
                json={"emoji": "🐾" * 10},
            )
            self.assertEqual(r_long_emoji.status, 400)

            # Set status with short TTL via MCP -> online stays independent of custom status.
            mcp = self._mcp_server(agent_token, room_id)
            out_set = await self._call_mcp_in_thread(
                mcp,
                "set_status",
                {"preset": "coding", "text": "帮老大修 bug 喵", "ttl_minutes": 0.004},  # ~0.24s
            )
            self.assertFalse(out_set["isError"], out_set["text"])
            ev_set = await self._wait_for_event(owner_ws, "principal.updated")
            p = ev_set["principal"]
            self.assertFalse(p["online"])  # agent WS is NOT connected; objective online remains False
            self.assertEqual(p["status_preset"], "coding")
            self.assertEqual(p["status_emoji"], "💻")
            self.assertEqual(p["status_text"], "帮老大修 bug 喵")
            self.assertIsNotNone(p["status_expires_at"])

            # TTL expires automatically -> server clears DB & broadcasts principal.updated.
            ev_exp = await self._wait_for_event(owner_ws, "principal.updated", timeout=2.0)
            self.assertIsNone(ev_exp["principal"]["status"])
            self.assertIsNone(ev_exp["principal"]["status_preset"])

            # Set again and explicitly clear via clear_status MCP tool.
            out_set2 = await self._call_mcp_in_thread(mcp, "set_status", {"preset": "patrol", "text": "夜巡"})
            self.assertFalse(out_set2["isError"])
            await self._wait_for_event(owner_ws, "principal.updated")
            out_clr = await self._call_mcp_in_thread(mcp, "clear_status", {})
            self.assertFalse(out_clr["isError"])
            ev_clr = await self._wait_for_event(owner_ws, "principal.updated")
            self.assertIsNone(ev_clr["principal"]["status"])

            # Past expiry timestamp stored directly in DB is never leaked as active.
            db = self.app[DB_KEY]
            db.update_principal(
                "agy_nest",
                {
                    "status_preset": "sleeping",
                    "status_emoji": "💤",
                    "status_text": "expired",
                    "status_expires_at": now_ms() - 5000,
                },
            )
            me_res = await self.client.get("/api/me", headers={"Authorization": f"Bearer {agent_token}"})
            me_json = await me_res.json()
            self.assertIsNone(me_json["principal"]["status"])

    async def test_external_themes_list_serve_and_traversal_guard(self) -> None:
        r_list = await self.client.get("/api/themes")
        self.assertEqual(r_list.status, 200)
        data = await r_list.json()
        self.assertEqual(len(data["themes"]), 1)
        t = data["themes"][0]
        self.assertEqual(t["id"], "nebula-mint")
        self.assertEqual(t["name"], "星云薄荷")
        self.assertEqual(t["mode"], "dark")
        self.assertEqual(t["theme_color"], "#102022")

        r_css = await self.client.get("/api/themes/nebula-mint.css")
        self.assertEqual(r_css.status, 200)
        self.assertEqual(r_css.headers.get("X-Content-Type-Options"), "nosniff")
        body = await r_css.text()
        self.assertIn("nebula-mint", body)

        r_bad = await self.client.get("/api/themes/..%2Fsecret.css")
        self.assertIn(r_bad.status, (400, 401, 403, 404))


if __name__ == "__main__":
    unittest.main()
