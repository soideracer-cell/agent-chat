"""Tests for M0: config, health endpoint, SQLite schema/transactions, and safe asset storage."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from aiohttp import FormData, web
from aiohttp.test_utils import AioHTTPTestCase

from server.app import DB_KEY, create_app
from server.auth import create_pairing_code, pair_device_with_code
from server.assets import (
    build_content_disposition,
    resolve_storage_path,
    sanitize_filename,
)
from server.config import DEFAULT_MAX_UPLOAD_BYTES, AppConfig, load_config
from server.db import Database, make_dm_key


class TestConfigAndDb(unittest.TestCase):
    def test_default_config_auto_init_and_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "data" / "config.json"
            self.assertFalse(cfg_path.exists())

            cfg = load_config(cfg_path, base_dir=root)
            self.assertTrue(cfg_path.exists())
            self.assertEqual(cfg.host, "127.0.0.1")
            self.assertEqual(cfg.port, 8780)
            self.assertEqual(cfg.max_upload_bytes, DEFAULT_MAX_UPLOAD_BYTES)
            self.assertFalse(cfg.stt.enabled)
            self.assertEqual(cfg.stickers, {})

            # Partial override merges cleanly with defaults
            cfg_path.write_text(
                json.dumps({"port": 9090, "stt": {"enabled": True}}),
                encoding="utf-8",
            )
            cfg2 = load_config(cfg_path, base_dir=root)
            self.assertEqual(cfg2.port, 9090)
            self.assertEqual(cfg2.host, "127.0.0.1")
            self.assertTrue(cfg2.stt.enabled)
            self.assertEqual(cfg2.stt.backend, "none")

            # Invalid port rejected
            cfg_path.write_text(json.dumps({"port": 70000}), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(cfg_path, base_dir=root)

    def test_sqlite_schema_wal_fk_and_indexes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "chat.db")
            try:
                db.init_schema()
                # Re-running init_schema is idempotent
                db.init_schema()

                journal = db.query_one("PRAGMA journal_mode;")
                self.assertIsNotNone(journal)
                self.assertEqual(str(journal[0]).lower(), "wal")

                fk = db.query_one("PRAGMA foreign_keys;")
                self.assertIsNotNone(fk)
                self.assertEqual(int(fk[0]), 1)

                tables = {
                    row[0]
                    for row in db.query_all(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                expected_tables = {
                    "principals",
                    "devices",
                    "pairing_codes",
                    "rooms",
                    "assets",
                    "messages",
                    "read_cursors",
                }
                self.assertTrue(expected_tables.issubset(tables))

                idx = db.query_one(
                    "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_messages_client_idempotent'"
                )
                self.assertIsNotNone(idx)
                self.assertIn("WHERE client_msg_id IS NOT NULL", str(idx[0]))

                # Foreign key violation rejected
                with self.assertRaises(sqlite3.IntegrityError):
                    with db.write_tx() as conn:
                        conn.execute(
                            """
                            INSERT INTO devices (id, principal_id, device_name, token_hash, created_at)
                            VALUES ('dev_1', 'missing_user', 'phone', 'hash_1', 1)
                            """
                        )
            finally:
                db.close()

    def test_dm_key_unique_and_message_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "chat.db")
            try:
                db.init_schema()
                db.ensure_principal("agy_nest", "agent", "Cat Nest")

                room_a, created_a = db.ensure_dm_room("owner", "agy_nest", peer_id="agy_nest")
                room_b, created_b = db.ensure_dm_room("agy_nest", "owner", peer_id="agy_nest")
                self.assertTrue(created_a)
                self.assertFalse(created_b)
                self.assertEqual(room_a["id"], room_b["id"])
                self.assertEqual(room_a["dm_key"], make_dm_key("owner", "agy_nest"))

                # Direct duplicate dm_key insert fails due to UNIQUE constraint
                with self.assertRaises(sqlite3.IntegrityError):
                    with db.write_tx() as conn:
                        conn.execute(
                            """
                            INSERT INTO rooms (id, kind, dm_key, peer_id, created_at)
                            VALUES ('rm_dup', 'dm', ?, 'agy_nest', 1)
                            """,
                            (room_a["dm_key"],),
                        )

                # First message -> seq=1, sender read cursor advances to 1
                msg1, c1 = db.insert_message(
                    room_id=room_a["id"],
                    sender_id="owner",
                    sender_kind="human",
                    parts=[{"type": "text", "text": "hello"}],
                    client_msg_id="cli-1",
                )
                self.assertTrue(c1)
                self.assertEqual(msg1["seq"], 1)

                # Duplicate client_msg_id -> same row, no seq bump
                msg1_dup, c1_dup = db.insert_message(
                    room_id=room_a["id"],
                    sender_id="owner",
                    sender_kind="human",
                    parts=[{"type": "text", "text": "hello retry"}],
                    client_msg_id="cli-1",
                )
                self.assertFalse(c1_dup)
                self.assertEqual(msg1_dup["id"], msg1["id"])
                room_row = db.query_one("SELECT last_seq FROM rooms WHERE id = ?", (room_a["id"],))
                self.assertEqual(room_row["last_seq"], 1)

                # Same client_msg_id from different sender IS allowed -> seq=2
                msg2, c2 = db.insert_message(
                    room_id=room_a["id"],
                    sender_id="agy_nest",
                    sender_kind="agent",
                    parts=[{"type": "text", "text": "hi"}],
                    reply_to_id=msg1["id"],
                    client_msg_id="cli-1",
                )
                self.assertTrue(c2)
                self.assertEqual(msg2["seq"], 2)

                # Multiple NULL client_msg_id values are permitted
                msg3, _ = db.insert_message(
                    room_id=room_a["id"],
                    sender_id="owner",
                    sender_kind="human",
                    parts=[{"type": "text", "text": "no key 1"}],
                )
                msg4, _ = db.insert_message(
                    room_id=room_a["id"],
                    sender_id="owner",
                    sender_kind="human",
                    parts=[{"type": "text", "text": "no key 2"}],
                )
                self.assertEqual((msg3["seq"], msg4["seq"]), (3, 4))

                owner_cursor = db.query_one(
                    "SELECT last_read_seq FROM read_cursors WHERE room_id = ? AND principal_id = ?",
                    (room_a["id"], "owner"),
                )
                agent_cursor = db.query_one(
                    "SELECT last_read_seq FROM read_cursors WHERE room_id = ? AND principal_id = ?",
                    (room_a["id"], "agy_nest"),
                )
                self.assertEqual(owner_cursor["last_read_seq"], 4)
                self.assertEqual(agent_cursor["last_read_seq"], 2)

                # Cross-room reply_to_id rejected
                db.ensure_principal("other_bot", "agent", "Other")
                other_room, _ = db.ensure_dm_room("owner", "other_bot", peer_id="other_bot")
                with self.assertRaises(ValueError):
                    db.insert_message(
                        room_id=other_room["id"],
                        sender_id="owner",
                        sender_kind="human",
                        parts=[{"type": "text", "text": "bad reply"}],
                        reply_to_id=msg1["id"],
                    )
            finally:
                db.close()

    def test_filename_and_storage_path_helpers(self) -> None:
        self.assertEqual(sanitize_filename("../../evil/path\\test.txt"), "test.txt")
        self.assertEqual(sanitize_filename(".."), "file")
        self.assertEqual(sanitize_filename("bad\r\nname.png"), "badname.png")

        disp = build_content_disposition('a"b.html', inline=False)
        self.assertTrue(disp.startswith("attachment;"))
        self.assertNotIn('a"b', disp)

        with tempfile.TemporaryDirectory() as tmp:
            assets_dir = Path(tmp)
            digest = "a" * 64
            valid = resolve_storage_path(assets_dir, f"aa/{digest}.bin")
            self.assertTrue(valid.is_relative_to(assets_dir.resolve()))

            for bad in (
                "../chat.db",
                "aa/../../chat.db",
                "/etc/passwd",
                f"aa\\{digest}.bin",
                f"aa/{digest}.html",
                f"zz/{digest}.bin",
            ):
                with self.assertRaises(ValueError, msg=bad):
                    resolve_storage_path(assets_dir, bad)


class TestServerM0(AioHTTPTestCase):
    async def get_application(self) -> web.Application:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.web_dir = self.root / "web"
        self.web_dir.mkdir(parents=True, exist_ok=True)
        (self.web_dir / "index.html").write_text("<h1>AgentChat Test</h1>", encoding="utf-8")

        self.data_dir = self.root / "data"
        self.config = AppConfig(
            host="127.0.0.1",
            port=0,
            data_dir=self.data_dir,
            web_dir=self.web_dir,
            max_upload_bytes=1024,
        )
        return create_app(self.config)

    async def setUpAsync(self) -> None:
        await super().setUpAsync()
        db = self.app[DB_KEY]
        issued = create_pairing_code(db, ttl_seconds=300)
        token, _ = pair_device_with_code(db, raw_code=issued["code"], device_name="M0-Test")
        self.auth_headers = {"Authorization": f"Bearer {token}"}

    async def tearDownAsync(self) -> None:
        await super().tearDownAsync()
        self._tmpdir.cleanup()

    def _upload_form(
        self,
        data: bytes,
        *,
        filename: str,
        content_type: str,
        extra: dict[str, str] | None = None,
    ) -> FormData:
        form = FormData()
        form.add_field("file", data, filename=filename, content_type=content_type)
        if extra:
            for k, v in extra.items():
                form.add_field(k, v)
        return form

    async def test_health_and_static_web(self) -> None:
        resp = await self.client.get("/api/health")
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
        body = await resp.json()
        self.assertEqual(body["status"], "ok")
        self.assertIn("version", body)
        self.assertIn("uptime_seconds", body)
        self.assertFalse(body["stt_enabled"])
        self.assertEqual(body["max_upload_bytes"], 1024)

        root_resp = await self.client.get("/")
        self.assertEqual(root_resp.status, 200)
        self.assertEqual(root_resp.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertIn("AgentChat Test", await root_resp.text())

        dot_resp = await self.client.get("/.hidden")
        self.assertIn(dot_resp.status, (403, 404))

    async def test_asset_dedup_and_safe_headers(self) -> None:
        payload = b"<html><script>alert(1)</script></html>"
        expected_sha = hashlib.sha256(payload).hexdigest()

        r1 = await self.client.post(
            "/api/assets",
            data=self._upload_form(payload, filename="page.html", content_type="text/html"),
            headers=self.auth_headers,
        )
        self.assertEqual(r1.status, 201)
        a1 = await r1.json()
        self.assertEqual(a1["sha256"], expected_sha)
        self.assertEqual(a1["mime_type"], "text/html")
        self.assertFalse(a1["inline_safe"])

        r2 = await self.client.post(
            "/api/assets",
            data=self._upload_form(
                payload,
                filename="notes.txt",
                content_type="text/plain",
                extra={"duration_ms": "4200", "width": "100", "height": "200"},
            ),
            headers=self.auth_headers,
        )
        self.assertEqual(r2.status, 201)
        a2 = await r2.json()
        self.assertEqual(a2["sha256"], expected_sha)
        self.assertEqual(a2["mime_type"], "text/plain")
        self.assertTrue(a2["inline_safe"])
        self.assertEqual(a2["duration_ms"], 4200)
        self.assertEqual(a2["width"], 100)
        self.assertEqual(a2["height"], 200)
        self.assertNotEqual(a1["asset_id"], a2["asset_id"])

        # Only ONE .bin file on disk due to SHA-256 content addressing
        bin_files = list(self.config.assets_dir.rglob("*.bin"))
        self.assertEqual(len(bin_files), 1)
        self.assertEqual(
            bin_files[0].relative_to(self.config.assets_dir).as_posix(),
            f"{expected_sha[:2]}/{expected_sha}.bin",
        )

        # Downloading .html forces attachment + nosniff
        d1 = await self.client.get(f"/api/assets/{a1['asset_id']}", headers=self.auth_headers)
        self.assertEqual(d1.status, 200)
        self.assertEqual(d1.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertTrue(d1.headers.get("Content-Disposition", "").startswith("attachment;"))
        self.assertEqual(d1.content_type, "text/html")
        self.assertEqual(await d1.read(), payload)

        # Downloading .txt serves inline + nosniff from its own DB metadata
        d2 = await self.client.get(f"/api/assets/{a2['asset_id']}", headers=self.auth_headers)
        self.assertEqual(d2.status, 200)
        self.assertEqual(d2.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertTrue(d2.headers.get("Content-Disposition", "").startswith("inline;"))
        self.assertEqual(d2.content_type, "text/plain")
        self.assertEqual(await d2.read(), payload)

    async def test_dangerous_extension_spoofing_and_whitelist(self) -> None:
        cases = [
            ("evil.html", "text/plain", "text/html", "attachment;"),
            ("evil.svg", "image/png", "image/svg+xml", "attachment;"),
            ("evil.js", "text/plain", "text/javascript", "attachment;"),
            ("doc.pdf", "application/pdf", "application/pdf", "attachment;"),
            ("pic.png", "image/png", "image/png", "inline;"),
        ]
        for idx, (fname, declared, expected_mime, expected_disp) in enumerate(cases):
            data = f"sample-{idx}".encode("utf-8")
            up = await self.client.post(
                "/api/assets",
                data=self._upload_form(data, filename=fname, content_type=declared),
                headers=self.auth_headers,
            )
            self.assertEqual(up.status, 201, fname)
            meta = await up.json()
            self.assertEqual(meta["mime_type"], expected_mime, fname)

            dl = await self.client.get(f"/api/assets/{meta['asset_id']}", headers=self.auth_headers)
            self.assertEqual(dl.status, 200, fname)
            self.assertEqual(dl.headers.get("X-Content-Type-Options"), "nosniff", fname)
            self.assertTrue(dl.headers.get("Content-Disposition", "").startswith(expected_disp), fname)
            self.assertEqual(dl.content_type, expected_mime, fname)

    async def test_upload_limit_returns_413_and_cleans_tmp(self) -> None:
        ok_resp = await self.client.post(
            "/api/assets",
            data=self._upload_form(b"x" * 1024, filename="ok.bin", content_type="application/octet-stream"),
            headers=self.auth_headers,
        )
        self.assertEqual(ok_resp.status, 201)

        too_big = await self.client.post(
            "/api/assets",
            data=self._upload_form(b"x" * 1025, filename="big.bin", content_type="application/octet-stream"),
            headers=self.auth_headers,
        )
        self.assertEqual(too_big.status, 413)

        # Ensure no temp .part files leaked
        tmp_files = list((self.config.assets_dir / ".tmp").glob("*"))
        self.assertEqual(tmp_files, [])

    async def test_asset_traversal_rejected_and_range_supported(self) -> None:
        for bad_url in (
            "/api/assets/..%2F..%2Fchat.db",
            "/api/assets/ast_..bad",
            "/api/assets/invalid",
        ):
            r = await self.client.get(bad_url, headers=self.auth_headers)
            self.assertIn(r.status, (400, 403, 404), bad_url)

        # Poisoned DB row storage_relpath must be blocked
        db = self.app[DB_KEY]
        db.insert_asset(
            asset_id="ast_poisoned1234",
            sha256="0" * 64,
            storage_relpath="../chat.db",
            original_name="leak.db",
            mime_type="application/octet-stream",
            size_bytes=10,
            uploaded_by="owner",
        )
        poison = await self.client.get("/api/assets/ast_poisoned1234", headers=self.auth_headers)
        self.assertEqual(poison.status, 403)

        # Byte range & HEAD checks
        up = await self.client.post(
            "/api/assets",
            data=self._upload_form(b"0123456789", filename="range.txt", content_type="text/plain"),
            headers=self.auth_headers,
        )
        self.assertEqual(up.status, 201)
        aid = (await up.json())["asset_id"]

        rng = await self.client.get(
            f"/api/assets/{aid}",
            headers={**self.auth_headers, "Range": "bytes=2-5"},
        )
        self.assertEqual(rng.status, 206)
        self.assertEqual(rng.headers.get("Content-Range"), "bytes 2-5/10")
        self.assertEqual(rng.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(await rng.read(), b"2345")

        bad_rng = await self.client.get(
            f"/api/assets/{aid}",
            headers={**self.auth_headers, "Range": "bytes=99-"},
        )
        self.assertEqual(bad_rng.status, 416)

        head = await self.client.head(f"/api/assets/{aid}", headers=self.auth_headers)
        self.assertEqual(head.status, 200)
        self.assertEqual(head.headers.get("Content-Length"), "10")
        self.assertEqual(await head.read(), b"")


if __name__ == "__main__":
    unittest.main()
