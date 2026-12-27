"""Unit tests for M6-A backend enhancements (sticker_roots & terminal QR)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

from server.app import DB_KEY, create_app
from server.auth import create_pairing_code, render_terminal_qr
from server.config import AppConfig, load_config
from server.stickers import list_sticker_packs, resolve_sticker_packs


class TestStickerRoots(unittest.TestCase):
    def test_load_config_resolves_relative_sticker_roots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "data" / "config.json"
            cfg_path.parent.mkdir(parents=True)
            cfg_path.write_text(
                json.dumps({"sticker_roots": ["packs", "  "]}),
                encoding="utf-8",
            )
            cfg = load_config(cfg_path, base_dir=root)
            self.assertEqual(cfg.sticker_roots, (str((root / "packs").resolve()),))

    def test_load_config_rejects_invalid_sticker_roots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "data" / "config.json"
            cfg_path.parent.mkdir(parents=True)
            cfg_path.write_text(json.dumps({"sticker_roots": "not-a-list"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(cfg_path, base_dir=root)

    def test_auto_discovery_precedence_and_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            packs_root = root / "packs"
            override_dir = root / "override-alpha"
            override_dir.mkdir(parents=True)
            (override_dir / "custom.png").write_bytes(b"\x89PNG\r\n\x1a\n")

            # Pack alpha exists in both explicit stickers and sticker_roots -> explicit wins.
            alpha = packs_root / "alpha"
            alpha.mkdir(parents=True)
            (alpha / "root.png").write_bytes(b"\x89PNG\r\n\x1a\n")

            # Pack beta has memes.json manifest -> discovered automatically.
            beta = packs_root / "beta"
            (beta / "imgs").mkdir(parents=True)
            (beta / "imgs" / "hi.webp").write_bytes(b"RIFF\x00\x00\x00\x00WEBP")
            (beta / "memes.json").write_text(
                json.dumps(
                    {
                        "manifest": {"name": "Beta Pack", "description": "auto"},
                        "memes": [{"path": "imgs/hi.webp", "caption": "打招呼"}],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # Plain folder with an image -> discovered automatically.
            gamma = packs_root / "gamma"
            gamma.mkdir(parents=True)
            (gamma / "ok.gif").write_bytes(b"GIF89a")

            # Hidden folder, empty folder, non-image folder, invalid name folder -> skipped.
            hidden = packs_root / ".hidden"
            hidden.mkdir(parents=True)
            (hidden / "x.png").write_bytes(b"\x89PNG\r\n\x1a\n")

            empty = packs_root / "empty-dir"
            empty.mkdir(parents=True)

            docs_only = packs_root / "docs-only"
            docs_only.mkdir(parents=True)
            (docs_only / "readme.txt").write_text("hi", encoding="utf-8")

            bad_name = packs_root / "bad name with spaces"
            bad_name.mkdir(parents=True)
            (bad_name / "x.png").write_bytes(b"\x89PNG\r\n\x1a\n")

            cfg = AppConfig(
                data_dir=root / "data",
                web_dir=root / "web",
                stickers={"alpha": str(override_dir)},
                sticker_roots=(str(packs_root), str(root / "missing-root")),
            )
            resolved = resolve_sticker_packs(cfg)
            self.assertEqual(set(resolved.keys()), {"alpha", "beta", "gamma"})
            self.assertEqual(resolved["alpha"], override_dir.resolve())

            catalog = {p["id"]: p for p in list_sticker_packs(cfg)}
            self.assertEqual([i["file"] for i in catalog["alpha"]["items"]], ["custom.png"])
            self.assertEqual(catalog["beta"]["name"], "Beta Pack")
            self.assertEqual(catalog["gamma"]["count"], 1)


class TestStickerRootsApiAndQr(AioHTTPTestCase):
    async def get_application(self) -> web.Application:
        self._tmpdir = tempfile.TemporaryDirectory()
        root = Path(self._tmpdir.name)
        web_dir = root / "web"
        web_dir.mkdir()
        (web_dir / "index.html").write_text("<h1>ok</h1>", encoding="utf-8")

        packs_root = root / "packs"
        auto_pack = packs_root / "auto-pack"
        auto_pack.mkdir(parents=True)
        (auto_pack / "meow.png").write_bytes(b"\x89PNG\r\n\x1a\nMEOW")

        cfg = AppConfig(
            host="127.0.0.1",
            port=0,
            data_dir=root / "data",
            web_dir=web_dir,
            stickers={},
            sticker_roots=(str(packs_root),),
        )
        return create_app(cfg)

    async def tearDownAsync(self) -> None:
        await super().tearDownAsync()
        self._tmpdir.cleanup()

    async def test_serve_auto_discovered_sticker_and_device_last_seen(self) -> None:
        issued = create_pairing_code(self.app[DB_KEY], ttl_seconds=300)
        pair_resp = await self.client.post(
            "/api/auth/pair",
            json={"code": issued["code"], "device_name": "Phone-M6A", "set_cookie": False},
        )
        self.assertEqual(pair_resp.status, 201)
        pair_data = await pair_resp.json()
        headers = {"Authorization": f"Bearer {pair_data['token']}"}

        # Verify sticker root pack listing & file serving.
        lst = await self.client.get("/api/stickers", headers=headers)
        self.assertEqual(lst.status, 200)
        packs = (await lst.json())["packs"]
        self.assertEqual([p["id"] for p in packs], ["auto-pack"])

        img = await self.client.get("/api/stickers/auto-pack/meow.png", headers=headers)
        self.assertEqual(img.status, 200)
        self.assertEqual(img.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(await img.read(), b"\x89PNG\r\n\x1a\nMEOW")

        # Verify devices endpoint exposes last_seen_at for active device.
        devs = await self.client.get("/api/devices", headers=headers)
        self.assertEqual(devs.status, 200)
        devices = (await devs.json())["devices"]
        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0]["id"], pair_data["device"]["id"])
        self.assertIsNotNone(devices[0]["last_seen_at"])

    def test_terminal_qr_renders_with_segno(self) -> None:
        qr_text = render_terminal_qr("agentchat://pair?server=http%3A%2F%2F127.0.0.1%3A8780&code=ABCD-EFGH-JKLM")
        self.assertIsNotNone(qr_text)
        assert qr_text is not None
        self.assertGreater(len(qr_text.strip()), 50)
        self.assertIn("█", qr_text)


if __name__ == "__main__":
    unittest.main()
