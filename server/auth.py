"""Authentication, pairing codes, device/agent tokens, Cookie & Origin CSRF guards."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

from aiohttp import web

from .config import AppConfig
from .db import Database, new_id, now_ms

SESSION_COOKIE_NAME = "agentchat_session"
SESSION_COOKIE_MAX_AGE = 365 * 24 * 3600  # 1 year
DEFAULT_PAIRING_TTL_SECONDS = 300  # 5 minutes
PAIRING_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
PAIRING_CODE_LEN = 12
STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
LAST_SEEN_THROTTLE_MS = 60_000


@dataclass(frozen=True)
class AuthContext:
    principal_id: str
    principal_kind: str
    display_name: str
    device_id: str | None
    auth_method: str  # "bearer_device" | "bearer_agent" | "cookie"

    @property
    def is_owner(self) -> bool:
        return self.principal_id == "owner" and self.principal_kind == "human"


AUTH_CTX_KEY = web.RequestKey("auth_ctx", AuthContext)


def hash_token(raw: str) -> str:
    """Return lowercase SHA-256 hex digest for tokens and pairing codes."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def generate_device_token() -> str:
    return f"acd_{secrets.token_urlsafe(32)}"


def generate_agent_token() -> str:
    return f"aca_{secrets.token_urlsafe(32)}"


def generate_pairing_code() -> str:
    chars = "".join(secrets.choice(PAIRING_CODE_ALPHABET) for _ in range(PAIRING_CODE_LEN))
    return f"{chars[0:4]}-{chars[4:8]}-{chars[8:12]}"


def normalize_pairing_code(raw: str) -> str:
    return "".join(ch for ch in raw.upper() if ch.isalnum())


def format_pairing_qr_uri(server_url: str, code: str) -> str:
    cleaned = server_url.rstrip("/")
    return f"agentchat://pair?server={quote(cleaned, safe='')}&code={quote(code, safe='')}"


def render_terminal_qr(payload: str) -> str | None:
    """Render an ASCII/Unicode QR code if optional `segno` or `qrcode` is installed."""
    try:
        import io

        import segno  # type: ignore[import-not-found]

        buf = io.StringIO()
        qr = segno.make(payload, error="m")
        qr.terminal(out=buf, compact=True)
        return buf.getvalue()
    except ImportError:
        pass

    try:
        import io

        import qrcode  # type: ignore[import-not-found]

        qr = qrcode.QRCode(border=2)
        qr.add_data(payload)
        qr.make(fit=True)
        buf = io.StringIO()
        qr.print_ascii(out=buf, invert=True)
        return buf.getvalue()
    except ImportError:
        return None


def create_pairing_code(
    db: Database,
    *,
    ttl_seconds: int = DEFAULT_PAIRING_TTL_SECONDS,
    server_url: str | None = None,
) -> dict[str, Any]:
    """Create and persist a hashed one-time pairing code, returning plaintext once."""
    if ttl_seconds <= 0 or ttl_seconds > 3600:
        raise ValueError("ttl_seconds must be between 1 and 3600")
    code = generate_pairing_code()
    normalized = normalize_pairing_code(code)
    expires_at = now_ms() + ttl_seconds * 1000
    db.create_pairing_code(hash_token(normalized), expires_at)
    result: dict[str, Any] = {
        "code": code,
        "expires_at": expires_at,
        "ttl_seconds": ttl_seconds,
    }
    if server_url:
        result["qr_uri"] = format_pairing_qr_uri(server_url, code)
    return result


def authenticate_token(
    db: Database,
    raw_token: str,
    *,
    via_cookie: bool = False,
) -> AuthContext | None:
    """Resolve a plaintext device or agent token against stored SHA-256 hashes."""
    if not raw_token or len(raw_token) > 512:
        return None
    digest = hash_token(raw_token)

    dev_row = db.get_active_device_by_token_hash(digest)
    if dev_row is not None and hmac.compare_digest(str(dev_row["token_hash"]), digest):
        ts = now_ms()
        last_seen = dev_row["last_seen_at"]
        if last_seen is None or ts - int(last_seen) >= LAST_SEEN_THROTTLE_MS:
            db.touch_device_last_seen(str(dev_row["device_id"]), ts)
        return AuthContext(
            principal_id=str(dev_row["principal_id"]),
            principal_kind=str(dev_row["principal_kind"]),
            display_name=str(dev_row["display_name"]),
            device_id=str(dev_row["device_id"]),
            auth_method="cookie" if via_cookie else "bearer_device",
        )

    # Cookies are strictly for paired human browser sessions, never agent tokens.
    if via_cookie:
        return None

    agent_row = db.get_agent_by_token_hash(digest)
    if agent_row is not None and agent_row["token_hash"] and hmac.compare_digest(str(agent_row["token_hash"]), digest):
        return AuthContext(
            principal_id=str(agent_row["id"]),
            principal_kind=str(agent_row["kind"]),
            display_name=str(agent_row["display_name"]),
            device_id=None,
            auth_method="bearer_agent",
        )
    return None


def _extract_bearer_token(request: web.Request) -> tuple[bool, str | None]:
    """Return `(header_present, token_or_none)` for the Authorization header."""
    header = request.headers.get("Authorization")
    if header is None:
        return False, None
    parts = header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return True, None
    token = parts[1].strip()
    return True, token or None


def resolve_request_auth(request: web.Request, db: Database) -> tuple[AuthContext | None, bool]:
    """Authenticate an HTTP/WS request from Authorization Bearer or session Cookie.

    Returns `(auth_ctx, explicit_bearer_failed)`.
    If an Authorization header is present but invalid, returns `(None, True)` without
    falling back to cookies.
    """
    has_auth_header, bearer_token = _extract_bearer_token(request)
    if has_auth_header:
        if not bearer_token:
            return None, True
        ctx = authenticate_token(db, bearer_token, via_cookie=False)
        return ctx, (ctx is None)

    cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
    if cookie_token:
        ctx = authenticate_token(db, cookie_token, via_cookie=True)
        return ctx, False

    return None, False


def _normalize_origin(raw: str) -> str | None:
    stripped = raw.strip()
    if not stripped or stripped.lower() == "null":
        return None
    parsed = urlsplit(stripped)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return None
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def is_origin_allowed(request: web.Request, config: AppConfig, raw_origin: str) -> bool:
    """Return True if raw_origin matches the request host or configured allowed_origins."""
    normalized = _normalize_origin(raw_origin)
    if normalized is None:
        return False
    same_origin = f"{request.scheme.lower()}://{request.host.lower()}"
    if hmac.compare_digest(normalized, same_origin):
        return True
    for entry in config.allowed_origins:
        allowed = _normalize_origin(entry)
        if allowed is not None and hmac.compare_digest(normalized, allowed):
            return True
    return False


def validate_origin(
    request: web.Request,
    config: AppConfig,
    *,
    auth_ctx: AuthContext | None,
    is_ws: bool = False,
) -> web.Response | None:
    """Validate Origin header to prevent CSRF and CSWSH.

    Returns a 403 JSON response when rejected, or None when allowed.
    """
    origin = request.headers.get("Origin")
    check_required = is_ws or request.method in STATE_CHANGING_METHODS
    if not check_required:
        return None

    if origin is not None:
        if not is_origin_allowed(request, config, origin):
            return web.json_response({"error": "origin_forbidden"}, status=403)
        return None

    # Cookie-authenticated mutations and WS handshakes must carry a valid Origin.
    if auth_ctx is not None and auth_ctx.auth_method == "cookie":
        return web.json_response({"error": "origin_required"}, status=403)
    return None


def set_session_cookie(response: web.StreamResponse, request: web.Request, raw_token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE_NAME,
        raw_token,
        max_age=SESSION_COOKIE_MAX_AGE,
        path="/",
        httponly=True,
        samesite="Strict",
        secure=bool(request.secure),
    )


def clear_session_cookie(response: web.StreamResponse) -> None:
    response.del_cookie(SESSION_COOKIE_NAME, path="/")


def get_auth(request: web.Request) -> AuthContext:
    ctx = request.get(AUTH_CTX_KEY)
    if ctx is None:
        raise web.HTTPUnauthorized(
            text='{"error":"unauthorized"}',
            content_type="application/json",
        )
    return ctx


def require_owner(request: web.Request) -> AuthContext:
    ctx = get_auth(request)
    if not ctx.is_owner:
        raise web.HTTPForbidden(
            text='{"error":"owner_required"}',
            content_type="application/json",
        )
    return ctx


def serialize_device(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "principal_id": row["principal_id"],
        "device_name": row["device_name"],
        "last_seen_at": row["last_seen_at"],
        "revoked_at": row["revoked_at"],
        "created_at": row["created_at"],
    }


def pair_device_with_code(
    db: Database,
    *,
    raw_code: str,
    device_name: str,
) -> tuple[str, Any]:
    """Consume a pairing code and create a new owner device. Returns `(raw_token, device_row)`."""
    normalized = normalize_pairing_code(raw_code)
    if not normalized:
        raise ValueError("invalid_code")
    raw_token = generate_device_token()
    device_id = new_id("dev")
    device_row = db.consume_pairing_code_and_create_device(
        hash_token(normalized),
        device_id=device_id,
        device_name=device_name,
        token_hash=hash_token(raw_token),
        principal_id="owner",
    )
    return raw_token, device_row
