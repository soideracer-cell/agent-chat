"""Tests for M1: pairing auth, tokens, CSRF/Origin, REST API, asset ACL, stickers, and WS hub."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from aiohttp import FormData, WSMsgType, web
from aiohttp.test_utils import AioHTTPTestCase

from server.app import DB_KEY, WS_HUB_KEY, create_app
from server.auth import SESSION_COOKIE_NAME, create_pairing_code, hash_token, normalize_pairing_code
from server.config import AppConfig
from server.db import now_ms


class TestM1ApiAndWs(AioHTTPTestCase):
    async def get_application(self) -> web.Application:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.web_dir = self.root / "web"
        self.web_dir.mkdir(parents=True, exist_ok=True)
        (self.web_dir / "index.html").write_text("<h1>AgentChat</h1>", encoding="utf-8")

        # Prepare two sticker packs: one agy-meme format, one plain folder.
        self.neko_dir = self.root / "stickers" / "gemini-neko"
        (self.neko_dir / "memes" / "happy").mkdir(parents=True, exist_ok=True)
        (self.neko_dir / "memes" / "happy" / "ok.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
        (self.neko_dir / "memes" / "happy" / "evil.html").write_text("<script>x</script>", encoding="utf-8")
        (self.neko_dir / "memes.json").write_text(
            json.dumps(
                {
                    "manifest": {"id": "gemini-neko", "name": "Gemini猫娘", "description": "test pack"},
                    "memes": [
                        {
                            "path": "memes/happy/ok.png",
                            "tag": "happy",
                            "file_name": "ok.png",
                            "caption": "好耶",
                        },
                        {
                            "path": "../../secret.png",
                            "tag": "bad",
                            "file_name": "secret.png",
                            "caption": "nope",
                        },
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self.plain_dir = self.root / "stickers" / "plain"
        self.plain_dir.mkdir(parents=True, exist_ok=True)
        (self.plain_dir / "wave.webp").write_bytes(b"RIFFxxxxWEBP")
        (self.plain_dir / ".hidden.png").write_bytes(b"secret")

        self.config = AppConfig(
            host="127.0.0.1",
            port=0,
            data_dir=self.root / "data",
            web_dir=self.web_dir,
            max_upload_bytes=1024 * 1024,
            stickers={
                "gemini-neko": str(self.neko_dir),
                "plain": str(self.plain_dir),
            },
            allowed_origins=("https://trusted.local:8443",),
            agents=(
                {
                    "id": "seeded_cat",
                    "display_name": "Agent Alpha",
                    "avatar_emoji": "🐱",
                    "description": "默认种子好友",
                },
            ),
        )
        return create_app(self.config)

    async def tearDownAsync(self) -> None:
        await super().tearDownAsync()
        self._tmpdir.cleanup()

    def _same_origin(self) -> str:
        return f"http://{self.client.host}:{self.client.port}"

    async def _pair_owner(self, *, device_name: str = "Phone", set_cookie: bool = False) -> tuple[str, dict[str, Any]]:
        issued = create_pairing_code(self.app[DB_KEY], ttl_seconds=300)
        resp = await self.client.post(
            "/api/auth/pair",
            json={"code": issued["code"], "device_name": device_name, "set_cookie": set_cookie},
        )
        self.assertEqual(resp.status, 201)
        data = await resp.json()
        return data["token"], data

    async def _create_agent(self, owner_token: str, agent_id: str, display_name: str) -> tuple[str, str]:
        resp = await self.client.post(
            "/api/principals",
            json={"id": agent_id, "display_name": display_name, "description": f"{display_name} desc"},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        self.assertEqual(resp.status, 201)
        data = await resp.json()
        return data["token"], data["room"]["id"]

    async def _upload_asset(self, token: str, payload: bytes, *, filename: str, content_type: str) -> dict[str, Any]:
        form = FormData()
        form.add_field("file", payload, filename=filename, content_type=content_type)
        resp = await self.client.post(
            "/api/assets",
            data=form,
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(resp.status, 201)
        return await resp.json()

    async def _recv_json_type(
        self,
        ws: Any,
        expected_type: str,
        *,
        timeout: float = 2.0,
        predicate: Any = None,
    ) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            self.assertGreater(remaining, 0, f"Timed out waiting for WS event '{expected_type}'")
            msg = await asyncio.wait_for(ws.receive(), timeout=remaining)
            self.assertEqual(msg.type, WSMsgType.TEXT, f"Unexpected WS frame: {msg.type} ({msg.data})")
            payload = json.loads(msg.data)
            if payload.get("type") == expected_type and (predicate is None or predicate(payload)):
                return payload

    async def test_unauthenticated_access_rejected(self) -> None:
        endpoints = [
            ("GET", "/api/me"),
            ("GET", "/api/devices"),
            ("DELETE", "/api/devices/dev_missing"),
            ("POST", "/api/pairing-codes"),
            ("POST", "/api/auth/logout"),
            ("GET", "/api/principals"),
            ("POST", "/api/principals"),
            ("PATCH", "/api/principals/owner"),
            ("POST", "/api/principals/seeded_cat/rotate-token"),
            ("GET", "/api/rooms"),
            ("GET", "/api/rooms/rm_missing/messages"),
            ("POST", "/api/rooms/rm_missing/messages"),
            ("POST", "/api/rooms/rm_missing/read"),
            ("POST", "/api/assets"),
            ("GET", "/api/assets/ast_12345678"),
            ("GET", "/api/stickers"),
            ("GET", "/api/stickers/plain/wave.webp"),
        ]
        for method, path in endpoints:
            resp = await self.client.request(method, path)
            self.assertEqual(resp.status, 401, f"{method} {path}")

        # Bad bearer header rejected even with valid query param
        bad_bearer = await self.client.get("/api/me", headers={"Authorization": "Bearer wrong"})
        self.assertEqual(bad_bearer.status, 401)

        # WS without auth closes with 4001 on short timeout
        ws_hub = self.app[WS_HUB_KEY]
        orig_timeout = ws_hub.auth_timeout_seconds
        ws_hub.auth_timeout_seconds = 0.2
        try:
            async with self.client.ws_connect("/ws?token=ignored") as ws:
                err_frame = await asyncio.wait_for(ws.receive_json(), timeout=1.0)
                self.assertEqual(err_frame["type"], "error")
                close_msg = await asyncio.wait_for(ws.receive(), timeout=1.0)
                self.assertEqual(close_msg.type, WSMsgType.CLOSE)
                self.assertEqual(ws.close_code, 4001)
        finally:
            ws_hub.auth_timeout_seconds = orig_timeout

    async def test_pairing_code_single_use_expiry_and_device_revocation(self) -> None:
        db = self.app[DB_KEY]
        # Verify pairing code is stored hashed only
        issued = create_pairing_code(db, ttl_seconds=300)
        raw_code = issued["code"]
        code_row = db.query_one("SELECT code_hash FROM pairing_codes")
        self.assertIsNotNone(code_row)
        self.assertEqual(code_row["code_hash"], hash_token(normalize_pairing_code(raw_code)))
        self.assertNotIn(raw_code, code_row["code_hash"])

        # Expired pairing code rejected
        expired_hash = hash_token("EXPIRED12345")
        db.create_pairing_code(expired_hash, now_ms() - 1000)
        exp_resp = await self.client.post(
            "/api/auth/pair",
            json={"code": "EXPIRED-12345", "device_name": "Old"},
        )
        self.assertEqual(exp_resp.status, 401)

        # First use succeeds (case/hyphen-insensitive) and sets HttpOnly; SameSite=Strict cookie
        ok_resp = await self.client.post(
            "/api/auth/pair",
            json={"code": raw_code.lower().replace("-", " "), "device_name": "Pixel"},
        )
        self.assertEqual(ok_resp.status, 201)
        set_cookie_hdr = ok_resp.headers.get("Set-Cookie", "")
        self.assertIn(f"{SESSION_COOKIE_NAME}=", set_cookie_hdr)
        self.assertIn("HttpOnly", set_cookie_hdr)
        self.assertIn("SameSite=Strict", set_cookie_hdr)

        pair_data = await ok_resp.json()
        dev_token = pair_data["token"]
        dev_id = pair_data["device"]["id"]

        # Token stored hashed only in devices table
        dev_row = db.query_one("SELECT token_hash FROM devices WHERE id = ?", (dev_id,))
        self.assertEqual(dev_row["token_hash"], hash_token(dev_token))
        self.assertNotEqual(dev_row["token_hash"], dev_token)

        # Replay rejected
        replay_resp = await self.client.post(
            "/api/auth/pair",
            json={"code": raw_code, "device_name": "Attacker"},
        )
        self.assertEqual(replay_resp.status, 401)

        # Device list omits token_hash
        list_resp = await self.client.get("/api/devices", headers={"Authorization": f"Bearer {dev_token}"})
        self.assertEqual(list_resp.status, 200)
        devices_body = await list_resp.json()
        self.assertEqual(len(devices_body["devices"]), 1)
        self.assertNotIn("token_hash", devices_body["devices"][0])

        # Second owner device revokes first device -> immediate 401 + open WS closed
        admin_token, _ = await self._pair_owner(device_name="Admin")
        async with self.client.ws_connect(
            "/ws",
            headers={"Authorization": f"Bearer {dev_token}"},
        ) as ws:
            ready = await self._recv_json_type(ws, "ready")
            self.assertEqual(ready["principal"]["id"], "owner")

            rev_resp = await self.client.delete(
                f"/api/devices/{dev_id}",
                headers={"Authorization": f"Bearer {admin_token}"},
            )
            self.assertEqual(rev_resp.status, 200)

            close_msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
            self.assertEqual(close_msg.type, WSMsgType.CLOSE)
            self.assertEqual(ws.close_code, 4001)

        after_rev = await self.client.get("/api/me", headers={"Authorization": f"Bearer {dev_token}"})
        self.assertEqual(after_rev.status, 401)

        # Logout revokes current device & clears cookie
        logout_resp = await self.client.post(
            "/api/auth/logout",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        self.assertEqual(logout_resp.status, 200)
        after_logout = await self.client.get("/api/me", headers={"Authorization": f"Bearer {admin_token}"})
        self.assertEqual(after_logout.status, 401)

    async def test_cookie_csrf_and_origin_guards(self) -> None:
        issued = create_pairing_code(self.app[DB_KEY], ttl_seconds=300)
        # Login CSRF with evil origin rejected
        evil_pair = await self.client.post(
            "/api/auth/pair",
            json={"code": issued["code"], "device_name": "Browser"},
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(evil_pair.status, 403)

        # Valid pairing sets cookie
        pair_resp = await self.client.post(
            "/api/auth/pair",
            json={"code": issued["code"], "device_name": "Browser", "set_cookie": True},
            headers={"Origin": self._same_origin()},
        )
        self.assertEqual(pair_resp.status, 201)
        cookie_val = pair_resp.cookies[SESSION_COOKIE_NAME].value
        cookie_hdr = {"Cookie": f"{SESSION_COOKIE_NAME}={cookie_val}"}

        # Cookie GET works without Origin
        me_resp = await self.client.get("/api/me", headers=cookie_hdr)
        self.assertEqual(me_resp.status, 200)
        self.assertEqual((await me_resp.json())["auth_method"], "cookie")

        # Invalid Bearer must NOT fall back to valid Cookie
        fallback_resp = await self.client.get(
            "/api/me",
            headers={**cookie_hdr, "Authorization": "Bearer bad_token"},
        )
        self.assertEqual(fallback_resp.status, 401)

        # Cookie mutation without Origin -> 403
        no_origin = await self.client.post("/api/pairing-codes", headers=cookie_hdr)
        self.assertEqual(no_origin.status, 403)

        # Cookie mutation with evil Origin or null Origin -> 403
        for bad_origin in ("https://evil.example", "null"):
            evil = await self.client.post(
                "/api/pairing-codes",
                headers={**cookie_hdr, "Origin": bad_origin},
            )
            self.assertEqual(evil.status, 403, bad_origin)

        # Cookie mutation with same-origin -> 201
        ok_same = await self.client.post(
            "/api/pairing-codes",
            headers={**cookie_hdr, "Origin": self._same_origin()},
        )
        self.assertEqual(ok_same.status, 201)

        # Allowed configured origin also passes
        ok_allowed = await self.client.post(
            "/api/pairing-codes",
            headers={**cookie_hdr, "Origin": "https://trusted.local:8443"},
        )
        self.assertEqual(ok_allowed.status, 201)

        # Cookie WS without Origin or with evil Origin -> 403
        for bad_headers in (cookie_hdr, {**cookie_hdr, "Origin": "https://evil.example"}):
            ws_bad = await self.client.get("/ws", headers=bad_headers)
            self.assertEqual(ws_bad.status, 403)

        # Cookie WS with same-origin succeeds
        async with self.client.ws_connect(
            "/ws",
            headers={**cookie_hdr, "Origin": self._same_origin()},
        ) as ws:
            ready = await self._recv_json_type(ws, "ready")
            self.assertEqual(ready["principal"]["id"], "owner")

    async def test_principals_rooms_messages_idempotency_and_read_cursors(self) -> None:
        owner_token, _ = await self._pair_owner(device_name="Owner")
        owner_headers = {"Authorization": f"Bearer {owner_token}"}

        # Seeded agent room is automatically present
        rooms_resp = await self.client.get("/api/rooms", headers=owner_headers)
        self.assertEqual(rooms_resp.status, 200)
        rooms = (await rooms_resp.json())["rooms"]
        self.assertEqual(len(rooms), 1)
        self.assertEqual(rooms[0]["peer_id"], "seeded_cat")

        # Create two new agents
        bot_a_token, room_a = await self._create_agent(owner_token, "bot_a", "Bot A")
        bot_b_token, room_b = await self._create_agent(owner_token, "bot_b", "Bot B")
        bot_a_headers = {"Authorization": f"Bearer {bot_a_token}"}
        bot_b_headers = {"Authorization": f"Bearer {bot_b_token}"}

        # Agent cannot call owner-only APIs
        for method, path, body in (
            ("POST", "/api/principals", {"id": "evil", "display_name": "Evil"}),
            ("GET", "/api/devices", None),
            ("POST", "/api/pairing-codes", None),
            ("PATCH", "/api/principals/bot_a", {"display_name": "Hack"}),
            ("POST", "/api/principals/bot_a/rotate-token", None),
        ):
            r = await self.client.request(method, path, json=body, headers=bot_a_headers)
            self.assertEqual(r.status, 403, f"{method} {path}")

        # Agent B cannot access Room A
        self.assertEqual((await self.client.get(f"/api/rooms/{room_a}/messages", headers=bot_b_headers)).status, 403)
        self.assertEqual(
            (
                await self.client.post(
                    f"/api/rooms/{room_a}/messages",
                    json={"parts": [{"type": "text", "text": "sneak"}]},
                    headers=bot_b_headers,
                )
            ).status,
            403,
        )

        # Idempotent message send + unread count + slash command detection
        async with self.client.ws_connect("/ws", headers=bot_a_headers) as ws_a:
            await self._recv_json_type(ws_a, "ready")

            m1 = await self.client.post(
                f"/api/rooms/{room_a}/messages",
                json={"parts": [{"type": "text", "text": "hello bot A"}], "client_msg_id": "c-1"},
                headers=owner_headers,
            )
            self.assertEqual(m1.status, 201)
            m1_body = await m1.json()
            self.assertTrue(m1_body["created"])
            self.assertEqual(m1_body["message"]["seq"], 1)

            evt = await self._recv_json_type(ws_a, "message.created")
            self.assertEqual(evt["message"]["id"], m1_body["message"]["id"])

            # Duplicate client_msg_id returns 200 created=False with same ID and no seq jump
            m1_dup = await self.client.post(
                f"/api/rooms/{room_a}/messages",
                json={"parts": [{"type": "text", "text": "hello retry"}], "client_msg_id": "c-1"},
                headers=owner_headers,
            )
            self.assertEqual(m1_dup.status, 200)
            dup_body = await m1_dup.json()
            self.assertFalse(dup_body["created"])
            self.assertEqual(dup_body["message"]["id"], m1_body["message"]["id"])

            # Check unread counts: owner=0, bot_a=1
            owner_room_a = next(
                r for r in (await (await self.client.get("/api/rooms", headers=owner_headers)).json())["rooms"]
                if r["id"] == room_a
            )
            bot_a_room = (await (await self.client.get("/api/rooms", headers=bot_a_headers)).json())["rooms"][0]
            self.assertEqual(owner_room_a["unread_count"], 0)
            self.assertEqual(bot_a_room["unread_count"], 1)

            # Slash command message -> seq=2, command parsed
            cmd_resp = await self.client.post(
                f"/api/rooms/{room_a}/messages",
                json={"parts": [{"type": "text", "text": "/model gemini-pro"}], "reply_to_id": m1_body["message"]["id"]},
                headers=owner_headers,
            )
            self.assertEqual(cmd_resp.status, 201)
            cmd_body = await cmd_resp.json()
            self.assertEqual(cmd_body["command"], {"name": "model", "args": "gemini-pro"})
            self.assertEqual(cmd_body["reply_preview"]["snippet"], "hello bot A")

            cmd_evt = await self._recv_json_type(ws_a, "message.created")
            self.assertEqual(cmd_evt["command"], {"name": "model", "args": "gemini-pro"})

            # Cross-room reply_to_id rejected
            cross_reply = await self.client.post(
                f"/api/rooms/{room_b}/messages",
                json={"parts": [{"type": "text", "text": "bad"}], "reply_to_id": m1_body["message"]["id"]},
                headers=owner_headers,
            )
            self.assertEqual(cross_reply.status, 400)

            # Mark read BEFORE bot_a sends seq=3 -> advances cursor from 0 to 2 and broadcasts read.updated
            read_resp = await self.client.post(
                f"/api/rooms/{room_a}/read",
                json={"last_read_seq": 2},
                headers=bot_a_headers,
            )
            self.assertEqual(read_resp.status, 200)
            self.assertEqual((await read_resp.json())["unread_count"], 0)
            read_evt = await self._recv_json_type(ws_a, "read.updated")
            self.assertEqual(read_evt["last_read_seq"], 2)

            # Backwards cursor does not regress
            back_resp = await self.client.post(
                f"/api/rooms/{room_a}/read",
                json={"last_read_seq": 1},
                headers=bot_a_headers,
            )
            self.assertEqual((await back_resp.json())["last_read_seq"], 2)

            # System sender requires notice parts
            bad_sys = await self.client.post(
                f"/api/rooms/{room_a}/messages",
                json={"sender_kind": "system", "parts": [{"type": "text", "text": "forged"}]},
                headers=bot_a_headers,
            )
            self.assertEqual(bad_sys.status, 403)

            good_sys = await self.client.post(
                f"/api/rooms/{room_a}/messages",
                json={"sender_kind": "system", "parts": [{"type": "notice", "level": "info", "text": "上下文已压缩"}]},
                headers=bot_a_headers,
            )
            self.assertEqual(good_sys.status, 201)
            self.assertEqual((await good_sys.json())["message"]["sender_kind"], "system")
            sys_evt = await self._recv_json_type(ws_a, "message.created")
            self.assertEqual(sys_evt["message"]["sender_kind"], "system")

            # Sending seq=3 automatically advanced bot_a's own read cursor to 3
            bot_a_room_after = (await (await self.client.get("/api/rooms", headers=bot_a_headers)).json())["rooms"][0]
            self.assertEqual(bot_a_room_after["last_read_seq"], 3)
            self.assertEqual(bot_a_room_after["unread_count"], 0)

            # Pagination: after_seq=1 returns seq 2,3; before_seq=3 limit=1 returns seq 2
            after_resp = await self.client.get(
                f"/api/rooms/{room_a}/messages?after_seq=1&limit=50",
                headers=owner_headers,
            )
            after_seqs = [m["seq"] for m in (await after_resp.json())["messages"]]
            self.assertEqual(after_seqs, [2, 3])

            before_resp = await self.client.get(
                f"/api/rooms/{room_a}/messages?before_seq=3&limit=1",
                headers=owner_headers,
            )
            before_seqs = [m["seq"] for m in (await before_resp.json())["messages"]]
            self.assertEqual(before_seqs, [2])

            # Rotate token invalidates old token & disconnects WS immediately
            rot_resp = await self.client.post(
                "/api/principals/bot_a/rotate-token",
                headers=owner_headers,
            )
            self.assertEqual(rot_resp.status, 200)
            new_bot_a_token = (await rot_resp.json())["token"]
            close_msg = await asyncio.wait_for(ws_a.receive(), timeout=2.0)
            self.assertEqual(close_msg.type, WSMsgType.CLOSE)
            self.assertEqual(ws_a.close_code, 4001)

        self.assertEqual((await self.client.get("/api/me", headers=bot_a_headers)).status, 401)
        self.assertEqual(
            (await self.client.get("/api/me", headers={"Authorization": f"Bearer {new_bot_a_token}"})).status,
            200,
        )

        # Patch & disable agent
        patch_resp = await self.client.patch(
            "/api/principals/bot_a",
            json={"display_name": "Bot A Pro", "enabled": False},
            headers=owner_headers,
        )
        self.assertEqual(patch_resp.status, 200)
        self.assertEqual((await patch_resp.json())["principal"]["display_name"], "Bot A Pro")
        self.assertEqual(
            (await self.client.get("/api/me", headers={"Authorization": f"Bearer {new_bot_a_token}"})).status,
            401,
        )

    async def test_asset_acl_and_message_asset_links(self) -> None:
        owner_token, _ = await self._pair_owner(device_name="Owner")
        bot_a_token, room_a = await self._create_agent(owner_token, "bot_a", "Bot A")
        bot_b_token, room_b = await self._create_agent(owner_token, "bot_b", "Bot B")

        # Bot A uploads an image
        asset = await self._upload_asset(bot_a_token, b"imgdata-0123456789", filename="pic.png", content_type="image/png")
        aid = asset["asset_id"]

        # Uploader & owner can download; Bot B gets 403
        self.assertEqual(
            (await self.client.get(f"/api/assets/{aid}", headers={"Authorization": f"Bearer {bot_a_token}"})).status,
            200,
        )
        self.assertEqual(
            (await self.client.get(f"/api/assets/{aid}", headers={"Authorization": f"Bearer {owner_token}"})).status,
            200,
        )
        self.assertEqual(
            (await self.client.get(f"/api/assets/{aid}", headers={"Authorization": f"Bearer {bot_b_token}"})).status,
            403,
        )

        # Bot B cannot steal Bot A's asset by referencing it in Room B
        steal = await self.client.post(
            f"/api/rooms/{room_b}/messages",
            json={"parts": [{"type": "image", "asset_id": aid}]},
            headers={"Authorization": f"Bearer {bot_b_token}"},
        )
        self.assertEqual(steal.status, 403)

        # Owner shares the asset in Room B -> message_assets link grants Bot B read access
        share = await self.client.post(
            f"/api/rooms/{room_b}/messages",
            json={"parts": [{"type": "image", "asset_id": aid}]},
            headers={"Authorization": f"Bearer {owner_token}"},
        )
        self.assertEqual(share.status, 201)

        dl_b = await self.client.get(
            f"/api/assets/{aid}",
            headers={"Authorization": f"Bearer {bot_b_token}", "Range": "bytes=0-6"},
        )
        self.assertEqual(dl_b.status, 206)
        self.assertEqual(await dl_b.read(), b"imgdata")

        # Verify lightweight message_assets join row exists
        link_row = self.app[DB_KEY].query_one(
            "SELECT * FROM message_assets WHERE asset_id = ? AND room_id = ?",
            (aid, room_b),
        )
        self.assertIsNotNone(link_row)

        # Ensure room_a stays unused-free sanity check
        self.assertNotEqual(room_a, room_b)

    async def test_stickers_readonly_and_traversal_blocked(self) -> None:
        owner_token, _ = await self._pair_owner(device_name="Owner")
        headers = {"Authorization": f"Bearer {owner_token}"}

        lst = await self.client.get("/api/stickers", headers=headers)
        self.assertEqual(lst.status, 200)
        packs = {p["id"]: p for p in (await lst.json())["packs"]}
        self.assertIn("gemini-neko", packs)
        self.assertIn("plain", packs)
        # Traversal entry in memes.json is filtered out
        self.assertEqual(packs["gemini-neko"]["count"], 1)
        self.assertEqual(packs["gemini-neko"]["items"][0]["label"], "好耶")
        # Hidden file in plain folder is filtered out
        self.assertEqual(packs["plain"]["count"], 1)

        img = await self.client.get("/api/stickers/gemini-neko/memes/happy/ok.png", headers=headers)
        self.assertEqual(img.status, 200)
        self.assertEqual(img.content_type, "image/png")
        self.assertEqual(img.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(img.headers.get("Content-Disposition"), "inline")

        for bad_url in (
            "/api/stickers/gemini-neko/..%2F..%2Fsecret.png",
            "/api/stickers/gemini-neko/memes/happy/evil.html",
            "/api/stickers/plain/.hidden.png",
            "/api/stickers/missing/ok.png",
        ):
            r = await self.client.get(bad_url, headers=headers)
            self.assertIn(r.status, (400, 403, 404), bad_url)

    async def test_ws_multi_conn_presence_typing_ttl_and_sync(self) -> None:
        ws_hub = self.app[WS_HUB_KEY]
        ws_hub.typing_ttl_ms = 120

        owner_token, _ = await self._pair_owner(device_name="Phone")
        bot_token, room_id = await self._create_agent(owner_token, "watcher", "Watcher")

        # Seed one message for sync test
        await self.client.post(
            f"/api/rooms/{room_id}/messages",
            json={"parts": [{"type": "text", "text": "msg 1"}]},
            headers={"Authorization": f"Bearer {owner_token}"},
        )

        # Watcher connects via first-frame auth
        ws_bot = await self.client.ws_connect("/ws")
        await ws_bot.send_json({"type": "auth", "token": bot_token})
        await self._recv_json_type(ws_bot, "ready")

        # Owner connects first socket -> watcher sees presence online
        ws_o1 = await self.client.ws_connect("/ws", headers={"Authorization": f"Bearer {owner_token}"})
        await self._recv_json_type(ws_o1, "ready")
        pres_on = await self._recv_json_type(ws_bot, "presence", predicate=lambda p: p["principal_id"] == "owner")
        self.assertTrue(pres_on["online"])

        # Owner connects second socket (e.g. UI + Foreground Service)
        ws_o2 = await self.client.ws_connect("/ws", headers={"Authorization": f"Bearer {owner_token}"})
        await self._recv_json_type(ws_o2, "ready")
        self.assertEqual(ws_hub.connection_count("owner"), 2)

        # Closing one owner socket keeps owner online
        await ws_o1.close()
        await asyncio.sleep(0.05)
        self.assertTrue(ws_hub.is_online("owner"))

        # Typing starts and auto-expires after TTL
        await ws_bot.send_json({"type": "typing", "room_id": room_id, "active": True})
        t_on = await self._recv_json_type(ws_o2, "typing")
        self.assertTrue(t_on["active"])
        self.assertEqual(t_on["principal_id"], "watcher")
        t_off = await self._recv_json_type(ws_o2, "typing", timeout=1.0)
        self.assertFalse(t_off["active"])

        # Ping / pong & sync
        await ws_o2.send_json({"type": "ping", "ts": 12345})
        pong = await self._recv_json_type(ws_o2, "pong")
        self.assertEqual(pong["ts"], 12345)

        await ws_o2.send_json({"type": "sync", "room_id": room_id, "after_seq": 0})
        sync_resp = await self._recv_json_type(ws_o2, "sync.response")
        self.assertEqual(len(sync_resp["messages"]), 1)
        self.assertEqual(sync_resp["messages"][0]["parts"][0]["text"], "msg 1")

        # Closing the LAST owner socket emits presence offline
        await ws_o2.close()
        pres_off = await self._recv_json_type(ws_bot, "presence", predicate=lambda p: p["principal_id"] == "owner")
        self.assertFalse(pres_off["online"])
        await ws_bot.close()


if __name__ == "__main__":
    unittest.main()
