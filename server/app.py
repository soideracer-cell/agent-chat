"""aiohttp application factory and routes for AgentChat."""

from __future__ import annotations

import json
import mimetypes
import re
import time
from pathlib import Path

from aiohttp import web

from . import __version__
from .api import create_api_handlers
from .assets import AssetStore, cleanup_temp_dir
from .auth import AUTH_CTX_KEY, _normalize_origin, get_auth, is_origin_allowed, resolve_request_auth, validate_origin
from .config import AppConfig, load_config
from .db import Database
from .reminders import ReminderScheduler
from .stt import SttQueue
from .ws import WsHub

CONFIG_KEY = web.AppKey("config", AppConfig)
DB_KEY = web.AppKey("db", Database)
ASSET_STORE_KEY = web.AppKey("asset_store", AssetStore)
WS_HUB_KEY = web.AppKey("ws_hub", WsHub)
STT_QUEUE_KEY = web.AppKey("stt_queue", SttQueue)
REMINDER_SCHEDULER_KEY = web.AppKey("reminder_scheduler", ReminderScheduler)
START_TIME_KEY = web.AppKey("start_time", float)

_PUBLIC_API_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/health"),
        ("HEAD", "/api/health"),
        ("POST", "/api/auth/pair"),
        ("GET", "/api/themes"),
    }
)
_SEED_AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


@web.middleware
async def security_headers_middleware(
    request: web.Request,
    handler: web.typedefs.Handler,
) -> web.StreamResponse:
    response = await handler(request)
    if not response.prepared:
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
    return response


def _apply_cors_headers(request: web.Request, response: web.StreamResponse, config: AppConfig) -> None:
    """Attach strict CORS headers only when Origin is explicitly allowed and cross-origin."""
    origin = request.headers.get("Origin")
    if not origin or not is_origin_allowed(request, config, origin):
        return
    normalized = _normalize_origin(origin)
    if normalized is None:
        return
    same_origin = f"{request.scheme.lower()}://{request.host.lower()}"
    if normalized == same_origin:
        return
    response.headers["Access-Control-Allow-Origin"] = normalized
    response.headers["Access-Control-Expose-Headers"] = (
        "Content-Range, Accept-Ranges, Content-Length, Content-Disposition, Content-Type"
    )
    vary = response.headers.get("Vary")
    if not vary:
        response.headers["Vary"] = "Origin"
    elif "origin" not in vary.lower():
        response.headers["Vary"] = f"{vary}, Origin"


async def _on_response_prepare(request: web.Request, response: web.StreamResponse) -> None:
    if not request.path.startswith("/api/"):
        return
    config = request.app[CONFIG_KEY]
    _apply_cors_headers(request, response, config)


@web.middleware
async def auth_and_origin_middleware(
    request: web.Request,
    handler: web.typedefs.Handler,
) -> web.StreamResponse:
    path = request.path
    # WebSocket endpoint performs its own header/cookie/first-frame auth and Origin check.
    if path == "/ws":
        return await handler(request)

    if not path.startswith("/api/"):
        return await handler(request)

    config = request.app[CONFIG_KEY]
    db = request.app[DB_KEY]

    # Answer CORS preflight only for origins explicitly allowed by config.allowed_origins.
    if request.method == "OPTIONS":
        origin = request.headers.get("Origin")
        if origin and is_origin_allowed(request, config, origin):
            resp = web.Response(status=204)
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = "Authorization, Range, Content-Type"
            resp.headers["Access-Control-Max-Age"] = "600"
            return resp
        return web.json_response({"error": "origin_forbidden"}, status=403)

    if (request.method, path) in _PUBLIC_API_ROUTES or (
        request.method == "GET"
        and path.startswith("/api/themes/")
        and path.endswith(".css")
        and path.count("/") == 3
    ):
        origin_error = validate_origin(request, config, auth_ctx=None, is_ws=False)
        if origin_error is not None:
            return origin_error
        return await handler(request)

    auth_ctx, explicit_bearer_failed = resolve_request_auth(request, db)
    if explicit_bearer_failed or auth_ctx is None:
        return web.json_response({"error": "unauthorized"}, status=401)

    origin_error = validate_origin(request, config, auth_ctx=auth_ctx, is_ws=False)
    if origin_error is not None:
        return origin_error

    request[AUTH_CTX_KEY] = auth_ctx
    return await handler(request)


async def handle_health(request: web.Request) -> web.Response:
    config = request.app[CONFIG_KEY]
    start_time = request.app[START_TIME_KEY]
    uptime_seconds = round(max(0.0, time.monotonic() - start_time), 3)
    return web.json_response(
        {
            "status": "ok",
            "version": __version__,
            "uptime_seconds": uptime_seconds,
            "stt_enabled": config.stt.enabled,
            "stt_backend": config.stt.backend,
            "stt_worker_mode": config.stt.worker_mode,
            "max_upload_bytes": config.max_upload_bytes,
        }
    )


async def handle_asset_upload(request: web.Request) -> web.Response:
    auth = get_auth(request)
    store = request.app[ASSET_STORE_KEY]
    return await store.handle_upload(request, uploaded_by=auth.principal_id)


async def handle_asset_download(request: web.Request) -> web.StreamResponse:
    auth = get_auth(request)
    store = request.app[ASSET_STORE_KEY]
    return await store.handle_download(request, principal_id=auth.principal_id)


async def handle_web_static(request: web.Request) -> web.StreamResponse:
    rel = request.match_info.get("path", "")
    if rel == "api" or rel.startswith("api/") or rel == "ws":
        return web.json_response({"error": "not_found"}, status=404)

    web_root = request.app[CONFIG_KEY].web_path.resolve()
    if not web_root.exists():
        return web.json_response({"error": "web_dir_missing"}, status=404)

    if not rel or rel == "/":
        target = (web_root / "index.html").resolve()
    else:
        if "\x00" in rel or "\\" in rel:
            return web.json_response({"error": "invalid_path"}, status=400)
        parts = Path(rel).parts
        if any(p in ("..", ".") or p.startswith(".") for p in parts):
            return web.json_response({"error": "forbidden"}, status=403)
        target = (web_root / rel).resolve()
        if not target.is_relative_to(web_root):
            return web.json_response({"error": "forbidden"}, status=403)

    if not target.is_file():
        return web.json_response({"error": "not_found"}, status=404)

    content_type, _ = mimetypes.guess_type(target.name)
    if target.suffix.lower() == ".js":
        content_type = "text/javascript"
    response = web.FileResponse(path=target)
    if content_type:
        response.content_type = content_type
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def _seed_configured_agents(db: Database, config: AppConfig) -> None:
    """Idempotently seed configured agent principals and their 1v1 DM rooms."""
    for entry in config.agents:
        agent_id = entry.get("id")
        display_name = entry.get("display_name")
        if not isinstance(agent_id, str) or not _SEED_AGENT_ID_RE.fullmatch(agent_id):
            continue
        if agent_id in {"owner", "system"}:
            continue
        if not isinstance(display_name, str) or not display_name.strip():
            continue
        avatar_emoji = entry.get("avatar_emoji") if isinstance(entry.get("avatar_emoji"), str) else None
        description = entry.get("description") if isinstance(entry.get("description"), str) else None
        meta_raw = entry.get("meta")
        meta_json = json.dumps(meta_raw, ensure_ascii=False) if isinstance(meta_raw, dict) else None
        db.ensure_principal(
            agent_id,
            "agent",
            display_name.strip(),
            avatar_emoji=avatar_emoji,
            description=description,
            meta_json=meta_json,
        )
        db.ensure_dm_room("owner", agent_id, peer_id=agent_id)


async def _on_startup(app: web.Application) -> None:
    config = app[CONFIG_KEY]
    config.ensure_dirs()
    cleanup_temp_dir(config.assets_dir)
    db = app[DB_KEY]
    db.init_schema()
    _seed_configured_agents(db, config)
    app[STT_QUEUE_KEY].start()
    app[REMINDER_SCHEDULER_KEY].start()


async def _on_cleanup(app: web.Application) -> None:
    await app[REMINDER_SCHEDULER_KEY].stop()
    await app[STT_QUEUE_KEY].stop()
    await app[WS_HUB_KEY].shutdown()
    app[DB_KEY].close()


def create_app(
    config: AppConfig | None = None,
    *,
    config_path: Path | None = None,
    stt_transcriber: object | None = None,
    reminder_tick_seconds: float = 1.0,
) -> web.Application:
    """Create and configure the AgentChat aiohttp application."""
    resolved_config = config if config is not None else load_config(config_path)
    resolved_config.ensure_dirs()

    db = Database(resolved_config.db_path)
    asset_store = AssetStore(
        resolved_config.assets_dir,
        db,
        max_upload_bytes=resolved_config.max_upload_bytes,
    )
    ws_hub = WsHub(db, resolved_config)
    stt_queue = SttQueue(db, resolved_config, ws_hub, transcriber=stt_transcriber)  # type: ignore[arg-type]
    reminder_scheduler = ReminderScheduler(db, ws_hub, tick_seconds=reminder_tick_seconds)
    api = create_api_handlers(
        db,
        resolved_config,
        ws_hub,
        stt_queue=stt_queue,
        reminder_scheduler=reminder_scheduler,
    )

    app = web.Application(
        middlewares=[security_headers_middleware, auth_and_origin_middleware]
    )
    app[CONFIG_KEY] = resolved_config
    app[DB_KEY] = db
    app[ASSET_STORE_KEY] = asset_store
    app[WS_HUB_KEY] = ws_hub
    app[STT_QUEUE_KEY] = stt_queue
    app[REMINDER_SCHEDULER_KEY] = reminder_scheduler
    app[START_TIME_KEY] = time.monotonic()

    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)
    app.on_response_prepare.append(_on_response_prepare)

    # Public & auth routes
    app.router.add_get("/api/health", handle_health)
    app.router.add_post("/api/auth/pair", api["pair"])
    app.router.add_post("/api/auth/logout", api["logout"])
    app.router.add_get("/api/me", api["me"])
    app.router.add_patch("/api/me/profile", api["patch_me_profile"])
    app.router.add_patch("/api/me/status", api["patch_me_status"])

    # Pairing & devices
    app.router.add_post("/api/pairing-codes", api["create_pairing_code"])
    app.router.add_get("/api/devices", api["list_devices"])
    app.router.add_delete("/api/devices/{id}", api["revoke_device"])

    # Principals & rooms
    app.router.add_get("/api/principals", api["list_principals"])
    app.router.add_post("/api/principals", api["create_principal"])
    app.router.add_patch("/api/principals/{id}", api["patch_principal"])
    app.router.add_post("/api/principals/{id}/rotate-token", api["rotate_principal_token"])
    app.router.add_get("/api/rooms", api["list_rooms"])
    app.router.add_post("/api/rooms", api["create_room"])
    app.router.add_patch("/api/rooms/{id}", api["patch_room"])
    app.router.add_post("/api/rooms/{id}/members", api["add_room_member"])
    app.router.add_delete("/api/rooms/{id}/members/{principal_id}", api["remove_room_member"])

    # Messages, search, retract & read cursors
    app.router.add_get("/api/rooms/{id}/messages", api["list_messages"])
    app.router.add_post("/api/rooms/{id}/messages", api["send_message"])
    app.router.add_post("/api/rooms/{id}/messages/{msg_id}/retract", api["retract_message"])
    app.router.add_get("/api/rooms/{id}/search", api["search_messages"])
    app.router.add_post("/api/rooms/{id}/read", api["mark_read"])

    # Reminders (persistent external scheduled push)
    app.router.add_get("/api/reminders", api["list_reminders"])
    app.router.add_post("/api/reminders", api["create_reminder"])
    app.router.add_delete("/api/reminders/{id}", api["cancel_reminder"])

    # Session handoffs (/new tickets)
    app.router.add_get("/api/handoffs", api["list_handoffs"])
    app.router.add_post("/api/handoffs/{id}/ack", api["ack_handoff"])

    # Assets (authenticated + ACL)
    app.router.add_post("/api/assets", handle_asset_upload)
    app.router.add_get("/api/assets/{id}", handle_asset_download)

    # Read-only stickers
    app.router.add_get("/api/stickers", api["list_stickers"])
    app.router.add_get("/api/stickers/{pack}/{file:.+}", api["get_sticker"])

    # Read-only external CSS themes
    app.router.add_get("/api/themes", api["list_themes"])
    app.router.add_get("/api/themes/{id}", api["get_theme_css"])

    # WebSocket real-time hub
    app.router.add_get("/ws", ws_hub.handle_ws)

    # Static mobile web UI
    app.router.add_get("/", handle_web_static)
    app.router.add_get("/{path:.*}", handle_web_static)
    return app
