"""Content-addressed SHA-256 asset store with strict MIME and path safety."""

from __future__ import annotations

import hashlib
import mimetypes
import os
import re
import secrets
from pathlib import Path
from typing import Any
from urllib.parse import quote

from aiohttp import web

from .db import Database, new_id

STREAM_CHUNK_SIZE = 64 * 1024
MULTIPART_ENVELOPE_OVERHEAD = 1024 * 1024  # 1 MiB slack on outer Content-Length check

INLINE_SAFE_MIME_TYPES: frozenset[str] = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/gif",
        "audio/webm",
        "audio/ogg",
        "audio/mpeg",
        "audio/wav",
        "audio/mp4",
        "video/mp4",
        "video/webm",
        "text/plain",
    }
)

# Extensions that must never be served inline even if the uploader claims a safe MIME type.
DANGEROUS_EXTENSION_MIME: dict[str, str] = {
    ".html": "text/html",
    ".htm": "text/html",
    ".xhtml": "application/xhtml+xml",
    ".svg": "image/svg+xml",
    ".svgz": "image/svg+xml",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".cjs": "text/javascript",
    ".xml": "application/xml",
    ".xsl": "application/xml",
    ".xslt": "application/xml",
}

EXTENSION_MIME_FALLBACK: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".webm": "audio/webm",
    ".ogg": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".mp4": "video/mp4",
    ".txt": "text/plain",
    ".pdf": "application/pdf",
    **DANGEROUS_EXTENSION_MIME,
}

_ASSET_ID_RE = re.compile(r"^ast_[A-Za-z0-9_-]{8,64}$")
_STORAGE_RELPATH_RE = re.compile(r"^[0-9a-f]{2}/[0-9a-f]{64}\.bin$")
_MIME_RE = re.compile(r"^[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def is_valid_asset_id(asset_id: str) -> bool:
    return bool(_ASSET_ID_RE.fullmatch(asset_id))


def sanitize_filename(raw_name: str | None, *, max_len: int = 180) -> str:
    """Strip paths, control chars, and traversal segments from an uploaded filename."""
    if not raw_name:
        return "file"
    # Strip both POSIX and Windows directory components regardless of host OS.
    name = re.split(r"[/\\]", raw_name)[-1]
    name = _CONTROL_CHARS_RE.sub("", name).strip()
    if not name or name in {".", ".."}:
        return "file"
    if len(name) > max_len:
        stem, dot, ext = name.rpartition(".")
        if dot and stem and len(ext) <= 16:
            keep = max_len - len(ext) - 1
            name = f"{stem[:keep]}.{ext}" if keep > 0 else name[:max_len]
        else:
            name = name[:max_len]
    return name


def build_content_disposition(filename: str, *, inline: bool) -> str:
    """Build a safe RFC 6266 / RFC 5987 Content-Disposition header."""
    disposition = "inline" if inline else "attachment"
    clean = sanitize_filename(filename)
    ascii_fallback = re.sub(r'[^A-Za-z0-9._ -]', "_", clean).strip() or "file"
    encoded = quote(clean, safe="")
    return f'{disposition}; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


def normalize_mime_type(raw_mime: str | None, filename: str) -> str:
    """Determine the canonical stored MIME type safely from filename and declared header."""
    ext = Path(filename).suffix.lower()
    if ext in DANGEROUS_EXTENSION_MIME:
        return DANGEROUS_EXTENSION_MIME[ext]

    declared = ""
    if raw_mime:
        declared = raw_mime.split(";", 1)[0].strip().lower()
        if not _MIME_RE.fullmatch(declared):
            declared = ""

    if declared and declared != "application/octet-stream":
        return declared

    if ext in EXTENSION_MIME_FALLBACK:
        return EXTENSION_MIME_FALLBACK[ext]

    guessed, _ = mimetypes.guess_type(filename)
    if guessed:
        guessed_lower = guessed.lower()
        if _MIME_RE.fullmatch(guessed_lower):
            return guessed_lower

    return "application/octet-stream"


def make_storage_relpath(sha256_hex: str) -> str:
    digest = sha256_hex.lower()
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Invalid sha256 digest")
    return f"{digest[:2]}/{digest}.bin"


def resolve_storage_path(assets_dir: Path, storage_relpath: str) -> Path:
    """Strictly validate and resolve a content-addressed asset path inside assets_dir."""
    if not isinstance(storage_relpath, str) or not _STORAGE_RELPATH_RE.fullmatch(storage_relpath):
        raise ValueError("Invalid storage_relpath")
    base = assets_dir.resolve()
    target = (base / storage_relpath).resolve()
    if not target.is_relative_to(base):
        raise ValueError("Asset path escapes assets directory")
    return target


def cleanup_temp_dir(assets_dir: Path) -> None:
    """Remove leftover partial upload temp files."""
    tmp_dir = assets_dir / ".tmp"
    if not tmp_dir.exists():
        return
    for entry in tmp_dir.iterdir():
        if entry.is_file():
            try:
                entry.unlink()
            except OSError:
                pass


def _parse_optional_nonneg_int(raw: str | None, field_name: str) -> int | None:
    if raw is None:
        return None
    stripped = raw.strip()
    if stripped == "":
        return None
    try:
        value = int(stripped)
    except ValueError as exc:
        raise web.HTTPBadRequest(text=f"Invalid integer for {field_name}") from exc
    if value < 0:
        raise web.HTTPBadRequest(text=f"{field_name} must be non-negative")
    return value


def _serialize_asset_row(row: Any) -> dict[str, Any]:
    mime_type = row["mime_type"]
    return {
        "asset_id": row["id"],
        "sha256": row["sha256"],
        "original_name": row["original_name"],
        "mime_type": mime_type,
        "size_bytes": row["size_bytes"],
        "width": row["width"],
        "height": row["height"],
        "duration_ms": row["duration_ms"],
        "inline_safe": mime_type in INLINE_SAFE_MIME_TYPES,
        "created_at": row["created_at"],
    }


def _parse_byte_range(header: str, file_size: int) -> tuple[int, int] | None:
    """Parse a single HTTP byte range header. Returns (start, end) inclusive, or None if invalid."""
    match = _RANGE_RE.fullmatch(header.strip())
    if not match or file_size <= 0:
        return None
    start_s, end_s = match.groups()
    if not start_s and not end_s:
        return None
    if not start_s:
        suffix_len = int(end_s)
        if suffix_len <= 0:
            return None
        start = max(0, file_size - suffix_len)
        end = file_size - 1
    else:
        start = int(start_s)
        if start >= file_size:
            return None
        end = int(end_s) if end_s else file_size - 1
        end = min(end, file_size - 1)
        if end < start:
            return None
    return start, end


class AssetStore:
    """Manages content-addressed streaming uploads and safe downloads."""

    def __init__(self, assets_dir: Path, db: Database, *, max_upload_bytes: int) -> None:
        self.assets_dir = assets_dir.resolve()
        self.tmp_dir = self.assets_dir / ".tmp"
        self.db = db
        self.max_upload_bytes = max_upload_bytes

    def ensure_dirs(self) -> None:
        self.assets_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)

    async def handle_upload(self, request: web.Request, *, uploaded_by: str = "owner") -> web.Response:
        if not request.content_type.startswith("multipart/"):
            raise web.HTTPBadRequest(text="Expected multipart/form-data upload")

        if request.content_length is not None and request.content_length > self.max_upload_bytes + MULTIPART_ENVELOPE_OVERHEAD:
            return web.json_response(
                {"error": "payload_too_large", "max_upload_bytes": self.max_upload_bytes},
                status=413,
            )

        self.ensure_dirs()
        reader = await request.multipart()

        tmp_path: Path | None = None
        sha256_hex: str | None = None
        size_bytes = 0
        original_name: str | None = None
        declared_mime: str | None = None
        meta_fields: dict[str, str] = {}

        try:
            async for field in reader:
                name = field.name or ""
                if name == "file":
                    if tmp_path is not None:
                        raise web.HTTPBadRequest(text="Multiple file fields are not supported")
                    original_name = sanitize_filename(field.filename)
                    declared_mime = field.headers.get("Content-Type")
                    tmp_path = self.tmp_dir / f"{secrets.token_hex(16)}.part"
                    hasher = hashlib.sha256()
                    with tmp_path.open("wb") as fh:
                        while True:
                            chunk = await field.read_chunk(STREAM_CHUNK_SIZE)
                            if not chunk:
                                break
                            size_bytes += len(chunk)
                            if size_bytes > self.max_upload_bytes:
                                return web.json_response(
                                    {"error": "payload_too_large", "max_upload_bytes": self.max_upload_bytes},
                                    status=413,
                                )
                            hasher.update(chunk)
                            fh.write(chunk)
                    sha256_hex = hasher.hexdigest()
                elif name in {"width", "height", "duration_ms"}:
                    raw = await field.read(decode=True)
                    meta_fields[name] = raw[:64].decode("utf-8", errors="replace")
                else:
                    # Drain unknown non-file fields boundedly to keep parser aligned.
                    drained = 0
                    while True:
                        chunk = await field.read_chunk(STREAM_CHUNK_SIZE)
                        if not chunk:
                            break
                        drained += len(chunk)
                        if drained > 64 * 1024:
                            raise web.HTTPBadRequest(text=f"Field '{name}' is too large")

            if tmp_path is None or sha256_hex is None or original_name is None:
                raise web.HTTPBadRequest(text="Missing required 'file' field")

            width = _parse_optional_nonneg_int(meta_fields.get("width"), "width")
            height = _parse_optional_nonneg_int(meta_fields.get("height"), "height")
            duration_ms = _parse_optional_nonneg_int(meta_fields.get("duration_ms"), "duration_ms")

            mime_type = normalize_mime_type(declared_mime, original_name)
            relpath = make_storage_relpath(sha256_hex)
            final_path = resolve_storage_path(self.assets_dir, relpath)
            final_path.parent.mkdir(parents=True, exist_ok=True)

            if final_path.exists():
                tmp_path.unlink(missing_ok=True)
            else:
                os.replace(tmp_path, final_path)
            tmp_path = None

            asset_id = new_id("ast")
            row = self.db.insert_asset(
                asset_id=asset_id,
                sha256=sha256_hex,
                storage_relpath=relpath,
                original_name=original_name,
                mime_type=mime_type,
                size_bytes=size_bytes,
                uploaded_by=uploaded_by,
                width=width,
                height=height,
                duration_ms=duration_ms,
            )
            return web.json_response(_serialize_asset_row(row), status=201)
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    async def handle_download(
        self,
        request: web.Request,
        *,
        principal_id: str | None = None,
    ) -> web.StreamResponse:
        asset_id = request.match_info.get("id", "")
        if not is_valid_asset_id(asset_id):
            return web.json_response({"error": "invalid_asset_id"}, status=400)

        row = self.db.get_asset(asset_id)
        if row is None:
            return web.json_response({"error": "not_found"}, status=404)

        if principal_id is not None and not self.db.can_access_asset(row, principal_id):
            return web.json_response({"error": "forbidden"}, status=403)

        try:
            file_path = resolve_storage_path(self.assets_dir, row["storage_relpath"])
        except ValueError:
            return web.json_response({"error": "invalid_storage_path"}, status=403)

        if not file_path.is_file():
            return web.json_response({"error": "file_missing"}, status=404)

        file_size = file_path.stat().st_size
        mime_type = str(row["mime_type"])
        original_name = str(row["original_name"])
        inline = mime_type in INLINE_SAFE_MIME_TYPES
        headers = {
            "Content-Type": mime_type,
            "Content-Disposition": build_content_disposition(original_name, inline=inline),
            "X-Content-Type-Options": "nosniff",
            "Accept-Ranges": "bytes",
            "Cache-Control": "private, max-age=3600",
        }

        range_header = request.headers.get("Range")
        if range_header:
            parsed = _parse_byte_range(range_header, file_size)
            if parsed is None:
                headers["Content-Range"] = f"bytes */{file_size}"
                return web.Response(status=416, headers=headers)
            start, end = parsed
            length = end - start + 1
            headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
            headers["Content-Length"] = str(length)
            response = web.StreamResponse(status=206, headers=headers)
            await response.prepare(request)
            await self._stream_file(response, file_path, start=start, remaining=length)
            await response.write_eof()
            return response

        headers["Content-Length"] = str(file_size)
        response = web.StreamResponse(status=200, headers=headers)
        await response.prepare(request)
        if request.method != "HEAD":
            await self._stream_file(response, file_path, start=0, remaining=file_size)
        await response.write_eof()
        return response

    @staticmethod
    async def _stream_file(
        response: web.StreamResponse,
        file_path: Path,
        *,
        start: int,
        remaining: int,
    ) -> None:
        with file_path.open("rb") as fh:
            if start:
                fh.seek(start)
            while remaining > 0:
                chunk = fh.read(min(STREAM_CHUNK_SIZE, remaining))
                if not chunk:
                    break
                await response.write(chunk)
                remaining -= len(chunk)
