"""CLI entrypoint for `python -m server` and `python -m server pair`."""

from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path

from aiohttp import web

from .app import create_app
from .auth import create_pairing_code, render_terminal_qr
from .config import load_config
from .db import Database


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run or manage the AgentChat server")
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to config.json (defaults to data/config.json)",
    )
    parser.add_argument("--host", type=str, default=None, help="Override bind host")
    parser.add_argument("--port", type=int, default=None, help="Override bind port")

    subparsers = parser.add_subparsers(dest="command")
    pair_parser = subparsers.add_parser("pair", help="Generate a one-time pairing code and QR")
    pair_parser.add_argument(
        "--server-url",
        type=str,
        default=None,
        help="Server base URL to embed in the QR URI (defaults to http://<host>:<port>)",
    )
    pair_parser.add_argument(
        "--ttl",
        type=int,
        default=300,
        help="Pairing code TTL in seconds (default: 300)",
    )
    pair_parser.add_argument(
        "--config",
        type=Path,
        default=argparse.SUPPRESS,
        help="Path to config.json (defaults to data/config.json)",
    )
    return parser


def _cmd_pair(args: argparse.Namespace) -> None:
    config = load_config(args.config)
    config.ensure_dirs()
    db = Database(config.db_path)
    try:
        db.init_schema()
        server_url = args.server_url or f"http://{config.host}:{config.port}"
        issued = create_pairing_code(db, ttl_seconds=args.ttl, server_url=server_url)
    finally:
        db.close()

    code = issued["code"]
    qr_uri = issued["qr_uri"]
    ttl_seconds = issued["ttl_seconds"]
    print(f"Pairing code: {code}")
    print(f"Expires in:   {ttl_seconds}s")
    print(f"QR URI:       {qr_uri}")
    qr_text = render_terminal_qr(qr_uri)
    if qr_text:
        print()
        print(qr_text)
    else:
        print("(Install optional `segno` or `qrcode` to render an ASCII QR code in terminal.)")


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    if args.command == "pair":
        _cmd_pair(args)
        return

    config = load_config(args.config)
    if args.host is not None:
        config = replace(config, host=args.host)
    if args.port is not None:
        if not (1 <= args.port <= 65535):
            raise SystemExit("Error: --port must be between 1 and 65535")
        config = replace(config, port=args.port)

    app = create_app(config)
    web.run_app(app, host=config.host, port=config.port)


if __name__ == "__main__":
    main()
