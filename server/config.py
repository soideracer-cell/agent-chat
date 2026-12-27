"""Configuration loading and default initialization for AgentChat server."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MiB

DEFAULT_CONFIG: dict[str, Any] = {
    "host": "127.0.0.1",
    "port": 8780,
    "data_dir": "data",
    "web_dir": "web",
    "max_upload_bytes": DEFAULT_MAX_UPLOAD_BYTES,
    "stickers": {},
    "sticker_roots": [],
    "themes_dir": None,
    "stt": {
        "enabled": False,
        "backend": "none",
        "model": None,
        "language": "auto",
        "device": "auto",
        "compute_type": "int8",
        "python_path": None,
        "tool_path": None,
        "command": [],
        "timeout_seconds": 120.0,
        "worker_mode": False,
        "idle_unload_seconds": 600.0,
        "worker_command": [],
    },
    "allowed_origins": [],
    "agents": [],
}


def get_project_root() -> Path:
    """Return the repository root directory (parent of `server/`)."""
    return Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class SttConfig:
    enabled: bool = False
    backend: str = "none"
    model: str | None = None
    language: str = "auto"
    device: str = "auto"
    compute_type: str = "int8"
    python_path: str | None = None
    tool_path: str | None = None
    command: tuple[str, ...] = ()
    timeout_seconds: float = 120.0
    worker_mode: bool = False
    idle_unload_seconds: float = 600.0
    worker_command: tuple[str, ...] = ()


@dataclass(frozen=True)
class AppConfig:
    host: str = "127.0.0.1"
    port: int = 8780
    data_dir: Path = field(default_factory=lambda: get_project_root() / "data")
    web_dir: Path = field(default_factory=lambda: get_project_root() / "web")
    max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES
    stickers: dict[str, str] = field(default_factory=dict)
    sticker_roots: tuple[str, ...] = ()
    themes_dir: Path | None = None
    stt: SttConfig = field(default_factory=SttConfig)
    allowed_origins: tuple[str, ...] = ()
    agents: tuple[dict[str, Any], ...] = ()
    config_path: Path | None = None

    @property
    def db_path(self) -> Path:
        return self.data_dir / "chat.db"

    @property
    def assets_dir(self) -> Path:
        return self.data_dir / "assets"

    @property
    def web_path(self) -> Path:
        return self.web_dir

    @property
    def themes_path(self) -> Path:
        return self.themes_dir if self.themes_dir is not None else (self.data_dir / "themes")

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.assets_dir.mkdir(parents=True, exist_ok=True)
        (self.assets_dir / ".tmp").mkdir(parents=True, exist_ok=True)


def _resolve_dir(raw: Any, base_dir: Path, default_name: str) -> Path:
    value = raw if isinstance(raw, str) and raw.strip() else default_name
    path = Path(value)
    if not path.is_absolute():
        path = base_dir / path
    return path.resolve()


def _merge_config(defaults: dict[str, Any], loaded: dict[str, Any]) -> dict[str, Any]:
    merged = dict(defaults)
    for key, value in loaded.items():
        if key == "stt" and isinstance(value, dict):
            stt_merged = dict(defaults["stt"])
            stt_merged.update(value)
            merged["stt"] = stt_merged
        else:
            merged[key] = value
    return merged


def _validate_and_build(raw: dict[str, Any], *, base_dir: Path, config_path: Path | None) -> AppConfig:
    host = raw.get("host", DEFAULT_CONFIG["host"])
    if not isinstance(host, str) or not host.strip():
        raise ValueError("config.host must be a non-empty string")

    port = raw.get("port", DEFAULT_CONFIG["port"])
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise ValueError("config.port must be an integer between 1 and 65535")

    max_upload_bytes = raw.get("max_upload_bytes", DEFAULT_MAX_UPLOAD_BYTES)
    if isinstance(max_upload_bytes, bool) or not isinstance(max_upload_bytes, int) or max_upload_bytes <= 0:
        raise ValueError("config.max_upload_bytes must be a positive integer")

    stickers_raw = raw.get("stickers", {})
    if not isinstance(stickers_raw, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in stickers_raw.items()
    ):
        raise ValueError("config.stickers must be a mapping of pack name to directory path")

    sticker_roots_raw = raw.get("sticker_roots", [])
    if not isinstance(sticker_roots_raw, list) or not all(isinstance(x, str) for x in sticker_roots_raw):
        raise ValueError("config.sticker_roots must be a list of directory paths")
    sticker_roots: list[str] = []
    for entry in sticker_roots_raw:
        cleaned = entry.strip()
        if not cleaned:
            continue
        p = Path(cleaned)
        if not p.is_absolute():
            p = base_dir / p
        sticker_roots.append(str(p.resolve()))

    stt_raw = raw.get("stt", {})
    if not isinstance(stt_raw, dict):
        raise ValueError("config.stt must be an object")
    stt_command_raw = stt_raw.get("command", [])
    if not isinstance(stt_command_raw, list) or not all(isinstance(x, str) for x in stt_command_raw):
        raise ValueError("config.stt.command must be a list of strings")
    stt_timeout_raw = stt_raw.get("timeout_seconds", 120.0)
    if (
        isinstance(stt_timeout_raw, bool)
        or not isinstance(stt_timeout_raw, (int, float))
        or stt_timeout_raw <= 0
    ):
        raise ValueError("config.stt.timeout_seconds must be a positive number")
    idle_raw = stt_raw.get("idle_unload_seconds", 600.0)
    if isinstance(idle_raw, bool) or not isinstance(idle_raw, (int, float)) or idle_raw <= 0:
        raise ValueError("config.stt.idle_unload_seconds must be a positive number")
    worker_cmd_raw = stt_raw.get("worker_command", [])
    if not isinstance(worker_cmd_raw, list) or not all(isinstance(x, str) for x in worker_cmd_raw):
        raise ValueError("config.stt.worker_command must be a list of strings")
    stt = SttConfig(
        enabled=bool(stt_raw.get("enabled", False)),
        backend=str(stt_raw.get("backend", "none")),
        model=stt_raw.get("model") if isinstance(stt_raw.get("model"), str) else None,
        language=str(stt_raw.get("language") or "auto").strip() or "auto",
        device=str(stt_raw.get("device") or "auto").strip() or "auto",
        compute_type=str(stt_raw.get("compute_type") or "int8").strip() or "int8",
        python_path=stt_raw.get("python_path") if isinstance(stt_raw.get("python_path"), str) else None,
        tool_path=stt_raw.get("tool_path") if isinstance(stt_raw.get("tool_path"), str) else None,
        command=tuple(stt_command_raw),
        timeout_seconds=float(stt_timeout_raw),
        worker_mode=bool(stt_raw.get("worker_mode", False)),
        idle_unload_seconds=float(idle_raw),
        worker_command=tuple(worker_cmd_raw),
    )

    allowed_origins_raw = raw.get("allowed_origins", [])
    if not isinstance(allowed_origins_raw, list) or not all(isinstance(x, str) for x in allowed_origins_raw):
        raise ValueError("config.allowed_origins must be a list of strings")

    agents_raw = raw.get("agents", [])
    if not isinstance(agents_raw, list) or not all(isinstance(x, dict) for x in agents_raw):
        raise ValueError("config.agents must be a list of objects")

    themes_dir_raw = raw.get("themes_dir")
    themes_dir: Path | None = None
    if isinstance(themes_dir_raw, str) and themes_dir_raw.strip():
        themes_dir = _resolve_dir(themes_dir_raw, base_dir, "themes")

    return AppConfig(
        host=host.strip(),
        port=port,
        data_dir=_resolve_dir(raw.get("data_dir"), base_dir, "data"),
        web_dir=_resolve_dir(raw.get("web_dir"), base_dir, "web"),
        max_upload_bytes=max_upload_bytes,
        stickers=dict(stickers_raw),
        sticker_roots=tuple(sticker_roots),
        themes_dir=themes_dir,
        stt=stt,
        allowed_origins=tuple(allowed_origins_raw),
        agents=tuple(dict(a) for a in agents_raw),
        config_path=config_path,
    )


def load_config(
    config_path: Path | None = None,
    *,
    base_dir: Path | None = None,
    auto_init: bool = True,
) -> AppConfig:
    """Load config from JSON file, optionally initializing defaults if missing."""
    root = (base_dir or get_project_root()).resolve()
    target = (config_path or (root / "data" / "config.json")).resolve()

    if not target.exists():
        if auto_init:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        return _validate_and_build(DEFAULT_CONFIG, base_dir=root, config_path=target)

    loaded = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError(f"Config file must contain a JSON object: {target}")

    merged = _merge_config(DEFAULT_CONFIG, loaded)
    return _validate_and_build(merged, base_dir=root, config_path=target)
