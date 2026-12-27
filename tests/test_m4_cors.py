"""Tests for strict opt-in CORS preflight and headers used by the Capacitor APK."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import AioHTTPTestCase

from server.app import create_app
from server.auth import create_pairing_code
from server.config import AppConfig


class TestStrictCorsForApk(AioHTTPTestCase):
    async def get_application(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        root = Path(self._tmpdir.name)
        config = AppConfig(
            host="127.0.0.1",
            port=0,
            data_dir=root / "data",
            web_dir=root / "web",
            allowed_origins=["http://localhost"],
        )
        config.ensure_dirs()
        return create_app(config)

    async def asyncTearDown(self):
        await super().asyncTearDown()
        self._tmpdir.cleanup()

    async def test_allowed_origin_preflight_and_pair_bearer_flow(self):
        # Allowed cross-origin preflight returns 204 with strict origin echo.
        resp = await self.client.request(
            "OPTIONS",
            "/api/auth/pair",
            headers={"Origin": "http://localhost"},
        )
        self.assertEqual(resp.status, 204)
        self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "http://localhost")
        self.assertIn("Origin", resp.headers.get("Vary", ""))
        allow_headers = resp.headers.get("Access-Control-Allow-Headers", "")
        self.assertIn("Authorization", allow_headers)
        self.assertIn("Range", allow_headers)
        self.assertIn("Content-Type", allow_headers)
        self.assertIsNone(resp.headers.get("Access-Control-Allow-Credentials"))

        # Disallowed origin preflight is rejected.
        bad = await self.client.request(
            "OPTIONS",
            "/api/auth/pair",
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(bad.status, 403)
        self.assertIsNone(bad.headers.get("Access-Control-Allow-Origin"))

        # Pairing with allowed Origin succeeds and returns CORS header.
        from server.app import DB_KEY

        issued = create_pairing_code(self.app[DB_KEY])
        pair_resp = await self.client.post(
            "/api/auth/pair",
            json={"code": issued["code"], "device_name": "Android-Test", "set_cookie": False},
            headers={"Origin": "http://localhost"},
        )
        self.assertEqual(pair_resp.status, 201)
        self.assertEqual(pair_resp.headers.get("Access-Control-Allow-Origin"), "http://localhost")
        data = await pair_resp.json()
        token = data["token"]

        # Authenticated Bearer request with allowed Origin succeeds with CORS header.
        me_resp = await self.client.get(
            "/api/me",
            headers={"Origin": "http://localhost", "Authorization": f"Bearer {token}"},
        )
        self.assertEqual(me_resp.status, 200)
        self.assertEqual(me_resp.headers.get("Access-Control-Allow-Origin"), "http://localhost")

        # Unauthorized request still carries CORS header for allowed Origin so WebView can read 401.
        unauth_resp = await self.client.get(
            "/api/me",
            headers={"Origin": "http://localhost"},
        )
        self.assertEqual(unauth_resp.status, 401)
        self.assertEqual(unauth_resp.headers.get("Access-Control-Allow-Origin"), "http://localhost")

        # Upload a binary asset and verify StreamResponse GET /api/assets/{id} (200 & Range 206) carry CORS.
        from aiohttp import FormData

        form = FormData()
        payload = b"0123456789ABCDEF" * 64
        form.add_field("file", payload, filename="sample.bin", content_type="application/octet-stream")
        upload_resp = await self.client.post(
            "/api/assets",
            data=form,
            headers={"Origin": "http://localhost", "Authorization": f"Bearer {token}"},
        )
        self.assertEqual(upload_resp.status, 201)
        self.assertEqual(upload_resp.headers.get("Access-Control-Allow-Origin"), "http://localhost")
        asset_id = (await upload_resp.json())["asset_id"]

        dl_200 = await self.client.get(
            f"/api/assets/{asset_id}",
            headers={"Origin": "http://localhost", "Authorization": f"Bearer {token}"},
        )
        self.assertEqual(dl_200.status, 200)
        self.assertEqual(dl_200.headers.get("Access-Control-Allow-Origin"), "http://localhost")
        self.assertIn("Origin", dl_200.headers.get("Vary", ""))
        expose_200 = dl_200.headers.get("Access-Control-Expose-Headers", "")
        for hdr in ("Content-Range", "Accept-Ranges", "Content-Length", "Content-Disposition"):
            self.assertIn(hdr, expose_200)
        self.assertEqual(await dl_200.read(), payload)

        dl_206 = await self.client.get(
            f"/api/assets/{asset_id}",
            headers={
                "Origin": "http://localhost",
                "Authorization": f"Bearer {token}",
                "Range": "bytes=0-15",
            },
        )
        self.assertEqual(dl_206.status, 206)
        self.assertEqual(dl_206.headers.get("Access-Control-Allow-Origin"), "http://localhost")
        self.assertIn("Origin", dl_206.headers.get("Vary", ""))
        self.assertEqual(dl_206.headers.get("Content-Range"), f"bytes 0-15/{len(payload)}")
        expose_206 = dl_206.headers.get("Access-Control-Expose-Headers", "")
        for hdr in ("Content-Range", "Accept-Ranges", "Content-Length", "Content-Disposition"):
            self.assertIn(hdr, expose_206)
        self.assertEqual(await dl_206.read(), payload[:16])

        # Disallowed origin on Bearer asset download must NOT echo CORS headers
        # (WebView/browser blocks reading the response even though Bearer auth is non-CSRF).
        dl_bad = await self.client.get(
            f"/api/assets/{asset_id}",
            headers={"Origin": "https://evil.example", "Authorization": f"Bearer {token}"},
        )
        self.assertEqual(dl_bad.status, 200)
        self.assertIsNone(dl_bad.headers.get("Access-Control-Allow-Origin"))
        await dl_bad.read()


if __name__ == "__main__":
    unittest.main()
