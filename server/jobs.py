"""Detached background job manager for AgentChat long-running tasks.

Allows agent turns (which keep their short 300s turn timeout) to launch arbitrary
external commands detached from the turn process tree and even surviving server
restarts. Uses a strictly separate single-writer file layout under `data/jobs/`:

- `<id>.json`: metadata written exclusively by `JobManager` (server side).
- `<id>.pid`:  runner/child PID metadata written atomically by the detached runner.
- `<id>.log`:  combined stdout + stderr output written by the detached runner.
- `<id>.exit`: atomic terminal result written by the runner (or server on cancel).

Environment override values (`env`) and unredacted secret CLI flags are NEVER
persisted to disk.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import json
import logging
import os
import re
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .config import AppConfig
from .db import Database, now_ms
from .ws import WsHub

logger = logging.getLogger("agentchat.jobs")

JOB_ID_RE = re.compile(r"^job_[0-9a-f]{12,32}$")
TERMINAL_STATES = frozenset({"exited", "failed", "cancelled", "timeout", "lost"})
ACTIVE_STATES = frozenset({"starting", "running"})

_SENSITIVE_FLAG_NAMES = frozenset(
    {
        "--token",
        "--api-key",
        "--apikey",
        "--key",
        "--secret",
        "--password",
        "--passwd",
        "--auth",
        "--authorization",
        "--bearer",
        "--cookie",
        "--access-token",
        "--refresh-token",
        "--client-secret",
        "-token",
        "-password",
    }
)
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")

_RUNNER_ENV_ARGV = "__AGENTCHAT_JOB_ARGV_JSON__"
_RUNNER_ENV_CWD = "__AGENTCHAT_JOB_CWD__"
_RUNNER_ENV_LOG = "__AGENTCHAT_JOB_LOG__"
_RUNNER_ENV_PID = "__AGENTCHAT_JOB_PID__"
_RUNNER_ENV_EXIT = "__AGENTCHAT_JOB_EXIT__"
_RUNNER_ENV_TIMEOUT = "__AGENTCHAT_JOB_TIMEOUT__"
_RUNNER_ENV_MAX_LOG = "__AGENTCHAT_JOB_MAX_LOG__"
_INTERNAL_RUNNER_ENV_KEYS = frozenset(
    {
        _RUNNER_ENV_ARGV,
        _RUNNER_ENV_CWD,
        _RUNNER_ENV_LOG,
        _RUNNER_ENV_PID,
        _RUNNER_ENV_EXIT,
        _RUNNER_ENV_TIMEOUT,
        _RUNNER_ENV_MAX_LOG,
    }
)

_DEFAULT_SUMMARY_MAX_LINES = 8
_DEFAULT_SUMMARY_MAX_CHARS = 600
_DEFAULT_SUMMARY_LINE_CHARS = 160

# Windows process creation flags
_DETACHED_PROCESS = 0x00000008
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000
_CREATE_NO_WINDOW = 0x08000000
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259


def is_valid_job_id(job_id: str) -> bool:
    return bool(isinstance(job_id, str) and JOB_ID_RE.fullmatch(job_id))


def new_job_id() -> str:
    return f"job_{secrets.token_hex(8)}"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _is_sensitive_flag(flag: str) -> bool:
    lower = flag.strip().lower()
    if lower in _SENSITIVE_FLAG_NAMES:
        return True
    if lower.startswith("--"):
        for suffix in ("-token", "-secret", "-password", "-passwd", "-api-key", "-apikey"):
            if lower.endswith(suffix):
                return True
    return False


def redact_argv(argv: list[str]) -> list[str]:
    """Return a copy of argv with values of sensitive CLI flags masked as '***'."""
    out: list[str] = []
    mask_next = False
    for item in argv:
        text = str(item)
        if mask_next:
            out.append("***")
            mask_next = False
            continue
        if "=" in text and text.startswith("-"):
            flag, _val = text.split("=", 1)
            if _is_sensitive_flag(flag):
                out.append(f"{flag}=***")
                continue
        if _is_sensitive_flag(text):
            out.append(text)
            mask_next = True
            continue
        out.append(text)
    return out


def sanitize_log_text(text: str) -> str:
    cleaned = _ANSI_ESCAPE_RE.sub("", text)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _CTRL_CHARS_RE.sub("", cleaned)
    return cleaned


_SECRET_BEARER_RE = re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+|bearer\s+)([A-Za-z0-9._~+/=-]{8,})")
_SECRET_PREFIX_RE = re.compile(r"\b(aca_|acd_|sk-)[A-Za-z0-9_-]{8,}\b")
_SECRET_KV_RE = re.compile(
    r"(?i)\b([a-z0-9_]*(?:api[_-]?key|access[_-]?token|auth[_-]?token|token|secret|password|passwd)[a-z0-9_]*)"
    r"(\s*[:=]\s*)(['\"]?)([^\s'\",;]{4,})(\3)"
)


def redact_log_secrets(text: str) -> str:
    """Strip ANSI/control chars AND mask likely secrets/tokens before exposing job logs to mobile UI."""
    cleaned = sanitize_log_text(text)
    cleaned = _SECRET_BEARER_RE.sub(r"\1***", cleaned)
    cleaned = _SECRET_PREFIX_RE.sub(r"\1***", cleaned)
    cleaned = _SECRET_KV_RE.sub(r"\1\2\3***\5", cleaned)
    return cleaned


def resolve_console_python(executable: str | None = None) -> str:
    candidate = Path(executable or sys.executable)
    if candidate.name.lower() == "pythonw.exe":
        sibling = candidate.with_name("python.exe")
        if sibling.is_file():
            return str(sibling)
    return str(candidate)


def get_process_create_time(pid: int | None) -> int | None:
    """Return stable OS process creation time token to guard against PID reuse."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    if os.name == "nt":
        class _FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.GetProcessTimes.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
        ]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
        if not handle:
            return None
        try:
            creation = _FILETIME()
            exit_t = _FILETIME()
            kernel_t = _FILETIME()
            user_t = _FILETIME()
            ok = kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_t),
                ctypes.byref(kernel_t),
                ctypes.byref(user_t),
            )
            if not ok:
                return None
            return (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
        finally:
            kernel32.CloseHandle(handle)
    # POSIX / Linux fallback
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            raw = stat_path.read_text(encoding="utf-8", errors="replace")
            rparen = raw.rfind(")")
            if rparen != -1:
                fields = raw[rparen + 2 :].split()
                if len(fields) > 19:
                    return int(fields[19])  # starttime in clock ticks
        except (OSError, ValueError):
            return None
    return None


def is_process_alive(pid: int | None, expected_create_time: int | None = None) -> bool:
    """Return True if `pid` is currently running and matches `expected_create_time` (when known)."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_uint32(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            if int(exit_code.value) != _STILL_ACTIVE:
                return False
        finally:
            kernel32.CloseHandle(handle)
    else:
        try:
            os.kill(pid, 0)
        except OSError:
            return False

    if expected_create_time is not None:
        actual = get_process_create_time(pid)
        if actual is None or int(actual) != int(expected_create_time):
            return False
    return True


def kill_process_tree(pid: int) -> None:
    """Forcefully terminate `pid` and all of its descendants."""
    if not isinstance(pid, int) or pid <= 0:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_CREATE_NO_WINDOW,
            check=False,
        )
    else:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(os.getpgid(pid), signal.SIGKILL)
            return
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.kill(pid, signal.SIGKILL)


def _format_elapsed(started_at_ms: int | None, finished_at_ms: int | None) -> float:
    if not started_at_ms:
        return 0.0
    end_ms = finished_at_ms if finished_at_ms is not None else now_ms()
    return round(max(0.0, (end_ms - started_at_ms) / 1000.0), 2)


def read_log_tail(
    log_path: Path,
    *,
    tail_lines: int = 80,
    max_bytes: int = 64 * 1024,
    offset: int | None = None,
) -> dict[str, Any]:
    """Read tail lines (or from byte offset) from a job log file with a hard byte cap."""
    clamped_lines = max(1, min(500, int(tail_lines)))
    clamped_max_bytes = max(256, min(256 * 1024, int(max_bytes)))
    if not log_path.is_file():
        return {
            "text": "",
            "lines": [],
            "truncated": False,
            "total_bytes": 0,
            "offset": 0,
            "next_offset": 0,
        }

    total_bytes = log_path.stat().st_size
    truncated = False
    with open(log_path, "rb") as fh:
        if offset is not None:
            start = max(0, min(int(offset), total_bytes))
            fh.seek(start)
            raw = fh.read(clamped_max_bytes)
            end_offset = start + len(raw)
            truncated = end_offset < total_bytes
            text = sanitize_log_text(raw.decode("utf-8", errors="replace"))
            lines = text.splitlines()
            if len(lines) > clamped_lines:
                lines = lines[-clamped_lines:]
                text = "\n".join(lines)
                truncated = True
            return {
                "text": text,
                "lines": lines,
                "truncated": truncated,
                "total_bytes": total_bytes,
                "offset": start,
                "next_offset": end_offset,
            }

        read_len = min(total_bytes, clamped_max_bytes)
        start = total_bytes - read_len
        if start > 0:
            truncated = True
        fh.seek(start)
        raw = fh.read(read_len)

    text = sanitize_log_text(raw.decode("utf-8", errors="replace"))
    lines = text.splitlines()
    if start > 0 and lines:
        # First line may be cut mid-UTF8/mid-line when seeking from the tail.
        lines = lines[1:]
    if len(lines) > clamped_lines:
        lines = lines[-clamped_lines:]
        truncated = True
    joined = "\n".join(lines)
    return {
        "text": joined,
        "lines": lines,
        "truncated": truncated,
        "total_bytes": total_bytes,
        "offset": start,
        "next_offset": total_bytes,
    }


def _extract_summary_tail(
    log_path: Path,
    *,
    max_lines: int = _DEFAULT_SUMMARY_MAX_LINES,
    max_chars: int = _DEFAULT_SUMMARY_MAX_CHARS,
) -> str:
    payload = read_log_tail(log_path, tail_lines=max_lines * 3, max_bytes=16 * 1024)
    raw_lines = [ln.strip() for ln in payload["lines"] if ln.strip()]
    if not raw_lines:
        return ""
    kept = raw_lines[-max_lines:]
    formatted: list[str] = []
    total = 0
    for ln in reversed(kept):
        clipped = ln if len(ln) <= _DEFAULT_SUMMARY_LINE_CHARS else ln[: _DEFAULT_SUMMARY_LINE_CHARS - 1] + "…"
        extra = len(clipped) + (1 if formatted else 0)
        if total + extra > max_chars:
            if not formatted:
                formatted.append(clipped[:max_chars])
            break
        formatted.append(clipped)
        total += extra
    formatted.reverse()
    return "\n".join(formatted)


def _format_done_notice(meta: dict[str, Any], log_path: Path) -> tuple[str, str]:
    job_id = str(meta["id"])
    label = str(meta.get("label") or "").strip()
    state = str(meta.get("state") or "lost")
    exit_code = meta.get("exit_code")
    elapsed_s = _format_elapsed(meta.get("started_at"), meta.get("finished_at"))
    log_truncated = bool(meta.get("log_truncated", False))

    title_map = {
        "exited": "长任务已完成",
        "failed": "长任务执行失败",
        "cancelled": "长任务已取消",
        "timeout": "长任务已超时",
        "lost": "长任务已失联",
    }
    level_map = {
        "exited": "success",
        "cancelled": "warning",
        "failed": "error",
        "timeout": "error",
        "lost": "error",
    }
    title = title_map.get(state, "长任务已结束")
    level = level_map.get(state, "info")
    header = f"[{title}] {label} ({job_id})" if label else f"[{title}] {job_id}"
    state_line = f"状态：{state}"
    if exit_code is not None:
        state_line += f" (code={exit_code})"
    state_line += f" | 用时：{elapsed_s}s"
    if log_truncated:
        state_line += " | 日志已达上限截断"

    lines = [header, state_line, f"日志：{log_path}"]
    reason = str(meta.get("reason") or "").strip()
    if reason:
        lines.append(f"原因：{reason}")
    tail = _extract_summary_tail(log_path)
    if tail:
        lines.append("── 日志末尾 ──")
        lines.append(tail)
    return level, "\n".join(lines)


class JobManager:
    """Manages detached long-running jobs scoped per agent."""

    def __init__(
        self,
        db: Database,
        config: AppConfig,
        ws_hub: WsHub,
        *,
        tick_seconds: float = 1.0,
    ) -> None:
        self.db = db
        self.config = config
        self.ws_hub = ws_hub
        self.jobs_dir: Path = config.data_dir / "jobs"
        self.tick_seconds = max(0.05, float(tick_seconds))
        self.internal_url: str | None = None
        self._python_exe = resolve_console_python()
        self._repo_root = Path(__file__).resolve().parent.parent
        self._task: asyncio.Task[None] | None = None
        self._stopped = False

    def _meta_path(self, job_id: str) -> Path:
        return self.jobs_dir / f"{job_id}.json"

    def _pid_path(self, job_id: str) -> Path:
        return self.jobs_dir / f"{job_id}.pid"

    def _log_path(self, job_id: str) -> Path:
        return self.jobs_dir / f"{job_id}.log"

    def _exit_path(self, job_id: str) -> Path:
        return self.jobs_dir / f"{job_id}.exit"

    def _resolve_agent_default_cwd(self, agent_id: str) -> Path | None:
        for entry in self.config.agents:
            if not isinstance(entry, dict) or entry.get("id") != agent_id:
                continue
            bridge = entry.get("bridge")
            if isinstance(bridge, dict) and isinstance(bridge.get("workspace_dir"), str) and bridge["workspace_dir"].strip():
                p = Path(bridge["workspace_dir"].strip())
                return p.resolve() if p.is_absolute() else (self._repo_root / p).resolve()
            ext = entry.get("external")
            if isinstance(ext, dict) and isinstance(ext.get("cwd"), str) and ext["cwd"].strip():
                p = Path(ext["cwd"].strip())
                return p.resolve() if p.is_absolute() else (self._repo_root / p).resolve()
        return None

    def _serialize_job(self, meta: dict[str, Any]) -> dict[str, Any]:
        state = str(meta.get("state") or "starting")
        job_id = str(meta["id"])
        return {
            "job_id": job_id,
            "id": job_id,
            "agent_id": meta.get("agent_id"),
            "room_id": meta.get("room_id"),
            "label": meta.get("label") or "",
            "argv": list(meta.get("argv") or []),
            "cwd": meta.get("cwd"),
            "env_keys": list(meta.get("env_keys") or []),
            "pid": meta.get("pid"),
            "runner_pid": meta.get("runner_pid"),
            "state": state,
            "exit_code": meta.get("exit_code"),
            "elapsed_s": _format_elapsed(meta.get("started_at"), meta.get("finished_at")),
            "started_at": meta.get("started_at"),
            "finished_at": meta.get("finished_at"),
            "finished": state in TERMINAL_STATES,
            "timed_out": bool(meta.get("timed_out", False)),
            "log_truncated": bool(meta.get("log_truncated", False)),
            "timeout_seconds": int(meta.get("timeout_seconds") or 0),
            "on_done": bool(meta.get("on_done", True)),
            "notified": bool(meta.get("notified", False)),
            "reason": meta.get("reason"),
            "log_path": str(self._log_path(job_id)),
        }

    def start(self) -> None:
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self._stopped = False
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run_loop(), name="agentchat-job-reconciler")

    async def stop(self) -> None:
        self._stopped = True
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def _spawn_via_bootstrap(
        self,
        *,
        job_id: str,
        argv: list[str],
        cwd: Path,
        env_overrides: dict[str, str],
        timeout_seconds: int,
    ) -> tuple[int, int | None]:
        spec = {
            "argv": argv,
            "cwd": str(cwd),
            "env_overrides": env_overrides,
            "log_path": str(self._log_path(job_id)),
            "pid_path": str(self._pid_path(job_id)),
            "exit_path": str(self._exit_path(job_id)),
            "timeout_seconds": int(timeout_seconds),
            "max_log_bytes": int(self.config.jobs.max_log_bytes),
            "python_exe": self._python_exe,
            "repo_root": str(self._repo_root),
        }
        bootstrap_env = os.environ.copy()
        bootstrap_env["PYTHONUTF8"] = "1"
        bootstrap_env["PYTHONIOENCODING"] = "utf-8"
        existing_pp = bootstrap_env.get("PYTHONPATH") or ""
        root_str = str(self._repo_root)
        if root_str not in existing_pp.split(os.pathsep):
            bootstrap_env["PYTHONPATH"] = f"{root_str}{os.pathsep}{existing_pp}" if existing_pp else root_str

        creationflags = _CREATE_NO_WINDOW if os.name == "nt" else 0
        proc = subprocess.Popen(
            [self._python_exe, "-m", "server.jobs", "--bootstrap"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(self._repo_root),
            env=bootstrap_env,
            creationflags=creationflags,
        )
        raw_in = json.dumps(spec, ensure_ascii=False).encode("utf-8")
        out_bytes, err_bytes = proc.communicate(input=raw_in, timeout=15.0)
        if proc.returncode != 0:
            detail = err_bytes.decode("utf-8", errors="replace").strip()[:300]
            raise RuntimeError(f"bootstrap_failed (code={proc.returncode}): {detail}")
        out_text = out_bytes.decode("utf-8", errors="replace").strip()
        try:
            info = json.loads(out_text)
        except ValueError as exc:
            raise RuntimeError(f"bootstrap_invalid_output: {out_text[:200]}") from exc
        runner_pid = info.get("runner_pid")
        if not isinstance(runner_pid, int) or runner_pid <= 0:
            raise RuntimeError("bootstrap_missing_runner_pid")
        create_time = info.get("runner_create_time")
        return runner_pid, int(create_time) if isinstance(create_time, int) else None

    async def create_job(
        self,
        *,
        agent_id: str,
        room_id: str,
        argv: list[str],
        cwd: str | None = None,
        label: str | None = None,
        on_done: bool = True,
        timeout_seconds: int = 0,
        env: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        if cwd is not None and cwd.strip():
            cwd_path = Path(cwd.strip())
            if not cwd_path.is_absolute():
                raise ValueError("cwd must be an absolute path")
            cwd_path = cwd_path.resolve()
        else:
            default_cwd = self._resolve_agent_default_cwd(agent_id)
            if default_cwd is None:
                raise ValueError("cwd is required because agent has no configured workspace_dir")
            cwd_path = default_cwd

        if not cwd_path.exists() or not cwd_path.is_dir():
            raise ValueError(f"cwd directory does not exist: {cwd_path}")

        env_overrides: dict[str, str] = {}
        if env:
            for k, v in env.items():
                if not isinstance(k, str) or not k or "\x00" in k or "=" in k:
                    raise ValueError(f"Invalid env key: {k!r}")
                if k in _INTERNAL_RUNNER_ENV_KEYS:
                    raise ValueError(f"Reserved env key not allowed: {k}")
                if not isinstance(v, (str, int, float, bool)):
                    raise ValueError(f"Env value for {k!r} must be string-compatible")
                env_overrides[k] = str(v)

        job_id = new_job_id()
        started_at = now_ms()
        # Create log file upfront so callers immediately see a valid log path.
        self._log_path(job_id).write_bytes(b"")

        runner_pid, runner_create_time = await asyncio.to_thread(
            self._spawn_via_bootstrap,
            job_id=job_id,
            argv=argv,
            cwd=cwd_path,
            env_overrides=env_overrides,
            timeout_seconds=int(timeout_seconds),
        )

        # Wait briefly for the runner to report child PID (non-blocking fallback if still starting).
        child_pid: int | None = None
        for _ in range(10):
            pid_info = _read_json_safe(self._pid_path(job_id))
            if pid_info and isinstance(pid_info.get("pid"), int):
                child_pid = int(pid_info["pid"])
                if runner_create_time is None and isinstance(pid_info.get("runner_create_time"), int):
                    runner_create_time = int(pid_info["runner_create_time"])
                break
            await asyncio.sleep(0.03)

        meta: dict[str, Any] = {
            "id": job_id,
            "agent_id": agent_id,
            "room_id": room_id,
            "argv": redact_argv(argv),
            "cwd": str(cwd_path),
            "env_keys": sorted(env_overrides.keys()),
            "label": (label or "").strip()[:120],
            "pid": child_pid,
            "runner_pid": runner_pid,
            "runner_create_time": runner_create_time,
            "state": "running" if child_pid is not None else "starting",
            "exit_code": None,
            "started_at": started_at,
            "finished_at": None,
            "timed_out": False,
            "log_truncated": False,
            "timeout_seconds": int(timeout_seconds),
            "on_done": bool(on_done),
            "notified": False,
            "reason": None,
        }
        _atomic_write_json(self._meta_path(job_id), meta)
        self.prune_jobs()
        return self._serialize_job(meta)

    def _load_meta(self, job_id: str) -> dict[str, Any] | None:
        if not is_valid_job_id(job_id):
            return None
        return _read_json_safe(self._meta_path(job_id))

    async def _notify_done(self, meta: dict[str, Any]) -> None:
        job_id = str(meta["id"])
        agent_id = str(meta.get("agent_id") or "")
        room_id = str(meta.get("room_id") or "")
        if not meta.get("on_done", True) or meta.get("notified", False):
            return

        # Mark notified BEFORE dispatching so a crash never double-wakes the agent.
        meta["notified"] = True
        _atomic_write_json(self._meta_path(job_id), meta)

        room_row = self.db.get_room(room_id)
        if room_row is None:
            logger.warning("Skipping job done notice for %s: room %s not found", job_id, room_id)
            return

        level, text = _format_done_notice(meta, self._log_path(job_id))
        try:
            msg_row, created = self.db.insert_message(
                room_id=room_id,
                sender_id="system",
                sender_kind="system",
                parts=[{"type": "notice", "level": level, "text": text}],
                client_msg_id=f"job_done_{job_id}",
            )
        except Exception:
            logger.exception("Failed to insert job_done message for %s", job_id)
            return

        if created:
            msg_dict = self.ws_hub.serialize_message(msg_row)
            dispatch_targets: list[str] = []
            prow = self.db.get_principal(agent_id)
            if (
                prow is not None
                and str(prow["kind"]) == "agent"
                and int(prow["enabled"]) == 1
                and self.db.is_principal_in_room(room_id, agent_id)
            ):
                dispatch_targets.append(agent_id)
            job_meta = {
                "job_id": job_id,
                "label": str(meta.get("label") or ""),
                "job_state": str(meta.get("state") or "lost"),
                "exit_code": meta.get("exit_code"),
                "finished_at": meta.get("finished_at"),
                "elapsed_s": _format_elapsed(meta.get("started_at"), meta.get("finished_at")),
            }
            await self.ws_hub.broadcast_message_created(
                room_row,
                msg_dict,
                reply_preview=None,
                command=None,
                sender_display_name="后台任务",
                force_notify=True,
                dispatch_targets=dispatch_targets,
                source="job_done",
                wake_agent=bool(dispatch_targets),
                job_meta=job_meta,
            )

    async def _reconcile_meta(self, meta: dict[str, Any]) -> dict[str, Any]:
        job_id = str(meta["id"])
        changed = False

        if meta.get("state") in ACTIVE_STATES:
            pid_info = _read_json_safe(self._pid_path(job_id))
            if pid_info:
                if meta.get("pid") is None and isinstance(pid_info.get("pid"), int):
                    meta["pid"] = int(pid_info["pid"])
                    changed = True
                if meta.get("runner_create_time") is None and isinstance(pid_info.get("runner_create_time"), int):
                    meta["runner_create_time"] = int(pid_info["runner_create_time"])
                    changed = True
                if meta.get("state") == "starting" and meta.get("pid") is not None:
                    meta["state"] = "running"
                    changed = True

            exit_info = _read_json_safe(self._exit_path(job_id))
            if exit_info is not None:
                new_state = str(exit_info.get("state") or "failed")
                if new_state not in TERMINAL_STATES:
                    new_state = "failed"
                meta["state"] = new_state
                meta["exit_code"] = exit_info.get("exit_code")
                meta["finished_at"] = exit_info.get("finished_at") or now_ms()
                meta["timed_out"] = bool(exit_info.get("timed_out", False))
                meta["log_truncated"] = bool(exit_info.get("log_truncated", False))
                if exit_info.get("reason"):
                    meta["reason"] = str(exit_info["reason"])
                changed = True
            else:
                runner_pid = meta.get("runner_pid")
                expected_ct = meta.get("runner_create_time")
                if not is_process_alive(
                    int(runner_pid) if isinstance(runner_pid, int) else None,
                    int(expected_ct) if isinstance(expected_ct, int) else None,
                ):
                    meta["state"] = "lost"
                    meta["finished_at"] = now_ms()
                    meta["reason"] = "manager restarted / pid mismatch"
                    changed = True

        if changed:
            _atomic_write_json(self._meta_path(job_id), meta)

        if meta.get("state") in TERMINAL_STATES and meta.get("on_done", True) and not meta.get("notified", False):
            await self._notify_done(meta)

        return meta

    async def reconcile_all(self) -> int:
        if not self.jobs_dir.is_dir():
            return 0
        count = 0
        for meta_file in sorted(self.jobs_dir.glob("job_*.json")):
            job_id = meta_file.stem
            if not is_valid_job_id(job_id):
                continue
            meta = _read_json_safe(meta_file)
            if meta is None:
                continue
            await self._reconcile_meta(meta)
            count += 1
        self.prune_jobs()
        return count

    async def get_job(self, job_id: str, *, agent_id: str) -> dict[str, Any] | None:
        meta = self._load_meta(job_id)
        if meta is None:
            return None
        if str(meta.get("agent_id") or "") != agent_id:
            raise PermissionError("forbidden")
        meta = await self._reconcile_meta(meta)
        return self._serialize_job(meta)

    async def list_jobs(self, *, agent_id: str, limit: int = 20) -> list[dict[str, Any]]:
        if not self.jobs_dir.is_dir():
            return []
        clamped = max(1, min(200, int(limit)))
        items: list[dict[str, Any]] = []
        for meta_file in self.jobs_dir.glob("job_*.json"):
            job_id = meta_file.stem
            if not is_valid_job_id(job_id):
                continue
            meta = _read_json_safe(meta_file)
            if meta is None or str(meta.get("agent_id") or "") != agent_id:
                continue
            meta = await self._reconcile_meta(meta)
            items.append(meta)
        # Active jobs first, then newest started_at descending.
        items.sort(
            key=lambda m: (
                0 if m.get("state") in ACTIVE_STATES else 1,
                -int(m.get("started_at") or 0),
            )
        )
        return [self._serialize_job(m) for m in items[:clamped]]

    async def get_logs(
        self,
        job_id: str,
        *,
        agent_id: str,
        tail: int = 80,
        offset: int | None = None,
    ) -> dict[str, Any] | None:
        meta = self._load_meta(job_id)
        if meta is None:
            return None
        if str(meta.get("agent_id") or "") != agent_id:
            raise PermissionError("forbidden")
        payload = read_log_tail(
            self._log_path(job_id),
            tail_lines=tail,
            max_bytes=self.config.jobs.max_tail_bytes,
            offset=offset,
        )
        payload["job_id"] = job_id
        payload["state"] = meta.get("state")
        return payload

    async def get_public_job_tail(self, job_id: str, *, lines: int = 20) -> dict[str, Any] | None:
        """Strictly redacted read-only tail for owner mobile UI (never exposes paths/argv/env/PIDs)."""
        meta = self._load_meta(job_id)
        if meta is None:
            return None
        meta = await self._reconcile_meta(meta)
        clamped_lines = max(1, min(40, int(lines)))
        raw = read_log_tail(
            self._log_path(job_id),
            tail_lines=clamped_lines,
            max_bytes=16 * 1024,
            offset=None,
        )
        redacted_text = redact_log_secrets(str(raw.get("text") or ""))
        return {
            "job_id": job_id,
            "state": str(meta.get("state") or "starting"),
            "lines": clamped_lines,
            "text": redacted_text,
            "truncated": bool(raw.get("truncated", False)),
            "size_bytes": int(raw.get("size_bytes", 0)),
        }

    def serialize_public_job(self, meta: dict[str, Any]) -> dict[str, Any]:
        """Redacted job view safe for owner mobile UI over Tailscale (no argv/cwd/env/paths/PIDs)."""
        state = str(meta.get("state") or "starting")
        job_id = str(meta["id"])
        agent_id = str(meta.get("agent_id") or "")
        prow = self.db.get_principal(agent_id)
        agent_display_name = str(prow["display_name"]) if prow is not None else agent_id
        return {
            "job_id": job_id,
            "id": job_id,
            "agent_id": agent_id,
            "agent_display_name": agent_display_name,
            "room_id": meta.get("room_id"),
            "label": meta.get("label") or "",
            "state": state,
            "exit_code": meta.get("exit_code"),
            "elapsed_s": _format_elapsed(meta.get("started_at"), meta.get("finished_at")),
            "started_at": meta.get("started_at"),
            "finished_at": meta.get("finished_at"),
            "finished": state in TERMINAL_STATES,
            "timed_out": bool(meta.get("timed_out", False)),
            "timeout_seconds": int(meta.get("timeout_seconds") or 0),
            "reason": meta.get("reason"),
        }

    async def list_all_jobs(self, *, active_only: bool = True, limit: int = 20) -> list[dict[str, Any]]:
        if not self.jobs_dir.is_dir():
            return []
        clamped = max(1, min(200, int(limit)))
        items: list[dict[str, Any]] = []
        for meta_file in self.jobs_dir.glob("job_*.json"):
            job_id = meta_file.stem
            if not is_valid_job_id(job_id):
                continue
            meta = _read_json_safe(meta_file)
            if meta is None:
                continue
            meta = await self._reconcile_meta(meta)
            if active_only and meta.get("state") not in ACTIVE_STATES:
                continue
            items.append(meta)
        items.sort(
            key=lambda m: (
                0 if m.get("state") in ACTIVE_STATES else 1,
                -int(m.get("started_at") or 0),
            )
        )
        return [self.serialize_public_job(m) for m in items[:clamped]]

    async def cancel_job(
        self,
        job_id: str,
        *,
        agent_id: str | None = None,
        allow_owner: bool = False,
        public_view: bool = False,
    ) -> dict[str, Any] | None:
        meta = self._load_meta(job_id)
        if meta is None:
            return None
        if not allow_owner and str(meta.get("agent_id") or "") != agent_id:
            raise PermissionError("forbidden")

        def _fmt(m: dict[str, Any]) -> dict[str, Any]:
            return self.serialize_public_job(m) if public_view else self._serialize_job(m)

        meta = await self._reconcile_meta(meta)
        if meta.get("state") in TERMINAL_STATES:
            return {"cancelled": False, **_fmt(meta)}

        runner_pid = meta.get("runner_pid")
        expected_ct = meta.get("runner_create_time")
        pid_int = int(runner_pid) if isinstance(runner_pid, int) else None
        ct_int = int(expected_ct) if isinstance(expected_ct, int) else None

        if not is_process_alive(pid_int, ct_int):
            meta["state"] = "lost"
            meta["finished_at"] = now_ms()
            meta["reason"] = "process exited or pid mismatch before cancel"
            _atomic_write_json(self._meta_path(job_id), meta)
            await self._notify_done(meta)
            return {"cancelled": False, **_fmt(meta)}

        assert pid_int is not None
        await asyncio.to_thread(kill_process_tree, pid_int)
        finished_at = now_ms()
        reason = "cancelled by owner" if allow_owner else "cancelled by agent"
        exit_payload = {
            "exit_code": -1,
            "finished_at": finished_at,
            "state": "cancelled",
            "timed_out": False,
            "log_truncated": bool(meta.get("log_truncated", False)),
            "reason": reason,
        }
        _atomic_write_json(self._exit_path(job_id), exit_payload)
        meta["state"] = "cancelled"
        meta["exit_code"] = -1
        meta["finished_at"] = finished_at
        meta["reason"] = reason
        _atomic_write_json(self._meta_path(job_id), meta)
        await self._notify_done(meta)
        return {"cancelled": True, **_fmt(meta)}

    def _delete_job_files(self, job_id: str) -> None:
        for path in (
            self._meta_path(job_id),
            self._pid_path(job_id),
            self._log_path(job_id),
            self._exit_path(job_id),
        ):
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)

    def prune_jobs(self) -> int:
        if not self.jobs_dir.is_dir():
            return 0
        now = now_ms()
        retention_ms = int(self.config.jobs.retention_days * 86_400_000)
        entries: list[tuple[dict[str, Any], int]] = []
        removed = 0

        for meta_file in self.jobs_dir.glob("job_*.json"):
            job_id = meta_file.stem
            if not is_valid_job_id(job_id):
                continue
            meta = _read_json_safe(meta_file)
            if meta is None:
                continue
            if meta.get("state") not in TERMINAL_STATES:
                continue
            ts = int(meta.get("finished_at") or meta.get("started_at") or 0)
            if retention_ms > 0 and ts > 0 and (now - ts) > retention_ms:
                self._delete_job_files(job_id)
                removed += 1
                continue
            size = 0
            for p in (self._meta_path(job_id), self._pid_path(job_id), self._log_path(job_id), self._exit_path(job_id)):
                with contextlib.suppress(OSError):
                    if p.is_file():
                        size += p.stat().st_size
            entries.append((meta, size))

        # Oldest terminal jobs first
        entries.sort(key=lambda pair: int(pair[0].get("finished_at") or pair[0].get("started_at") or 0))
        while len(entries) > self.config.jobs.max_jobs:
            meta, _sz = entries.pop(0)
            self._delete_job_files(str(meta["id"]))
            removed += 1

        total_bytes = sum(sz for _, sz in entries)
        while entries and total_bytes > self.config.jobs.max_total_bytes:
            meta, sz = entries.pop(0)
            self._delete_job_files(str(meta["id"]))
            total_bytes -= sz
            removed += 1
        return removed

    def count_recent_jobs(self, *, days: int = 7) -> dict[str, int]:
        """Read-only aggregate count of jobs started within the last N days (no paths/argv/logs)."""
        window_ms = max(1, min(90, int(days))) * 86_400_000
        cutoff_ms = now_ms() - window_ms
        counts = {"total": 0, "succeeded": 0, "failed": 0, "cancelled": 0, "active": 0}
        if not self.jobs_dir.is_dir():
            return counts
        for meta_file in self.jobs_dir.glob("job_*.json"):
            if not is_valid_job_id(meta_file.stem):
                continue
            meta = _read_json_safe(meta_file)
            if meta is None:
                continue
            started_at = int(meta.get("started_at") or meta.get("created_at") or 0)
            if started_at < cutoff_ms:
                continue
            counts["total"] += 1
            st = str(meta.get("state") or "")
            if st == "succeeded":
                counts["succeeded"] += 1
            elif st in {"failed", "timed_out"}:
                counts["failed"] += 1
            elif st == "cancelled":
                counts["cancelled"] += 1
            elif st in ACTIVE_STATES:
                counts["active"] += 1
        return counts

    async def _run_loop(self) -> None:
        while not self._stopped:
            try:
                await self.reconcile_all()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unhandled error in job reconciler loop")
            try:
                await asyncio.sleep(self.tick_seconds)
            except asyncio.CancelledError:
                raise


# ---------------------------------------------------------------------------
# Detached bootstrap & runner entrypoints (`python -m server.jobs --...`)
# ---------------------------------------------------------------------------

def _bootstrap_main() -> int:
    raw = sys.stdin.buffer.read()
    spec = json.loads(raw.decode("utf-8"))
    argv = list(spec["argv"])
    cwd = str(spec["cwd"])
    env_overrides = spec.get("env_overrides") or {}
    python_exe = str(spec.get("python_exe") or resolve_console_python())
    repo_root = str(spec.get("repo_root") or Path(__file__).resolve().parent.parent)

    runner_env = os.environ.copy()
    runner_env["PYTHONUTF8"] = "1"
    runner_env["PYTHONIOENCODING"] = "utf-8"
    existing_pp = runner_env.get("PYTHONPATH") or ""
    if repo_root not in existing_pp.split(os.pathsep):
        runner_env["PYTHONPATH"] = f"{repo_root}{os.pathsep}{existing_pp}" if existing_pp else repo_root
    for k, v in env_overrides.items():
        runner_env[str(k)] = str(v)

    runner_env[_RUNNER_ENV_ARGV] = json.dumps(argv, ensure_ascii=False)
    runner_env[_RUNNER_ENV_CWD] = cwd
    runner_env[_RUNNER_ENV_LOG] = str(spec["log_path"])
    runner_env[_RUNNER_ENV_PID] = str(spec["pid_path"])
    runner_env[_RUNNER_ENV_EXIT] = str(spec["exit_path"])
    runner_env[_RUNNER_ENV_TIMEOUT] = str(int(spec.get("timeout_seconds") or 0))
    runner_env[_RUNNER_ENV_MAX_LOG] = str(int(spec.get("max_log_bytes") or 50 * 1024 * 1024))

    runner_cmd = [python_exe, "-m", "server.jobs", "--runner"]
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "cwd": cwd,
        "env": runner_env,
        "close_fds": True,
    }
    if os.name == "nt":
        primary_flags = _DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP | _CREATE_BREAKAWAY_FROM_JOB
        try:
            proc = subprocess.Popen(runner_cmd, creationflags=primary_flags, **kwargs)
        except OSError:
            fallback_flags = _DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP
            proc = subprocess.Popen(runner_cmd, creationflags=fallback_flags, **kwargs)
    else:
        proc = subprocess.Popen(runner_cmd, start_new_session=True, **kwargs)

    ct = get_process_create_time(proc.pid)
    sys.stdout.write(json.dumps({"runner_pid": proc.pid, "runner_create_time": ct}) + "\n")
    sys.stdout.flush()
    return 0


def _runner_main() -> int:
    argv_raw = os.environ.get(_RUNNER_ENV_ARGV, "[]")
    cwd = os.environ.get(_RUNNER_ENV_CWD, ".")
    log_path = Path(os.environ[_RUNNER_ENV_LOG])
    pid_path = Path(os.environ[_RUNNER_ENV_PID])
    exit_path = Path(os.environ[_RUNNER_ENV_EXIT])
    timeout_seconds = int(os.environ.get(_RUNNER_ENV_TIMEOUT, "0") or 0)
    max_log_bytes = int(os.environ.get(_RUNNER_ENV_MAX_LOG, str(50 * 1024 * 1024)) or 50 * 1024 * 1024)

    argv = [str(x) for x in json.loads(argv_raw)]
    child_env = {k: v for k, v in os.environ.items() if k not in _INTERNAL_RUNNER_ENV_KEYS}

    runner_pid = os.getpid()
    runner_ct = get_process_create_time(runner_pid)

    log_path.parent.mkdir(parents=True, exist_ok=True)
    timed_out = False
    log_truncated = False
    exit_code: int | None = None
    state = "failed"
    reason: str | None = None
    child: subprocess.Popen[bytes] | None = None

    try:
        with open(log_path, "ab") as log_fh:
            popen_kwargs: dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": log_fh,
                "stderr": subprocess.STDOUT,
                "cwd": cwd,
                "env": child_env,
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = _CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP
            else:
                popen_kwargs["start_new_session"] = True
            child = subprocess.Popen(argv, **popen_kwargs)
            _atomic_write_json(
                pid_path,
                {
                    "pid": child.pid,
                    "runner_pid": runner_pid,
                    "runner_create_time": runner_ct,
                    "started_at": now_ms(),
                },
            )

            deadline = (time.monotonic() + timeout_seconds) if timeout_seconds > 0 else None
            while True:
                rc = child.poll()
                if rc is not None:
                    exit_code = int(rc)
                    state = "exited" if rc == 0 else "failed"
                    break

                if deadline is not None and time.monotonic() >= deadline:
                    timed_out = True
                    state = "timeout"
                    reason = f"job timed out after {timeout_seconds}s"
                    kill_process_tree(child.pid)
                    with contextlib.suppress(Exception):
                        exit_code = int(child.wait(timeout=5.0))
                    with contextlib.suppress(OSError):
                        log_fh.write(f"\n[AgentChat] job timed out after {timeout_seconds}s\n".encode("utf-8"))
                        log_fh.flush()
                    break

                if max_log_bytes > 0:
                    try:
                        cur_size = log_path.stat().st_size
                    except OSError:
                        cur_size = 0
                    if cur_size > max_log_bytes:
                        log_truncated = True
                        state = "failed"
                        reason = f"log exceeded max_log_bytes ({max_log_bytes})"
                        kill_process_tree(child.pid)
                        with contextlib.suppress(Exception):
                            exit_code = int(child.wait(timeout=5.0))
                        with contextlib.suppress(OSError):
                            log_fh.write(
                                f"\n[AgentChat] log truncated (exceeded max_log_bytes={max_log_bytes})\n".encode("utf-8")
                            )
                            log_fh.flush()
                        break

                time.sleep(0.2)
    except Exception as exc:
        state = "failed"
        reason = f"{type(exc).__name__}: {exc}"
        with contextlib.suppress(OSError):
            with open(log_path, "ab") as log_fh:
                log_fh.write(f"\n[AgentChat] runner error: {reason}\n".encode("utf-8"))
    finally:
        # Never overwrite an already-written cancel exit file.
        if not exit_path.exists():
            _atomic_write_json(
                exit_path,
                {
                    "exit_code": exit_code,
                    "finished_at": now_ms(),
                    "state": state,
                    "timed_out": timed_out,
                    "log_truncated": log_truncated,
                    "reason": reason,
                    "pid": child.pid if child is not None else None,
                    "runner_pid": runner_pid,
                    "runner_create_time": runner_ct,
                },
            )
    return 0


def _main() -> None:
    if len(sys.argv) >= 2 and sys.argv[1] == "--bootstrap":
        raise SystemExit(_bootstrap_main())
    if len(sys.argv) >= 2 and sys.argv[1] == "--runner":
        raise SystemExit(_runner_main())
    raise SystemExit("Usage: python -m server.jobs --bootstrap | --runner")


if __name__ == "__main__":
    _main()
