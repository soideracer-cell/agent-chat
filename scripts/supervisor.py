"""Headless watchdog supervisor for AgentChat server and agy_bridge adapters.

Designed to run via `pythonw.exe` on Windows with zero console windows:
- Holds an OS-level exclusive lock on `data/run/supervisor.lock` (single instance).
- Spawns `python -m server` and enabled `python -m adapters.agy_bridge` workers
  with `CREATE_NO_WINDOW` and UTF-8 unbuffered I/O.
- Streams child stdout/stderr into size-rotated UTF-8 logs under `data/logs/`
  and supports on-demand rotation via `data/run/rotate.flag`.
- Polls `GET /api/health`; restarts hung or crashed processes with backoff.
- Stops cleanly when `data/run/stop.flag` appears, terminating only its own
  child process tree.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

if os.name == "nt":
    import msvcrt

DEFAULT_MAX_LOG_BYTES = 5 * 1024 * 1024  # 5 MiB
DEFAULT_BACKUP_COUNT = 5
DEFAULT_HEALTH_INTERVAL_SECONDS = 10.0
DEFAULT_HEALTH_GRACE_SECONDS = 15.0
DEFAULT_HEALTH_TIMEOUT_SECONDS = 4.0
DEFAULT_HEALTH_FAIL_THRESHOLD = 3
DEFAULT_STABLE_UPTIME_SECONDS = 60.0
DEFAULT_BACKOFF_MIN_SECONDS = 2.0
DEFAULT_BACKOFF_MAX_SECONDS = 30.0
DEFAULT_LOOP_SLEEP_SECONDS = 0.5
DEFAULT_STOP_WAIT_SECONDS = 6.0


def _iso_now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _ts_now() -> float:
    return time.time()


def _creation_flags() -> int:
    if os.name != "nt":
        return 0
    return int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)) | int(
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    )


def _resolve_console_python(executable: str | None = None) -> str:
    """Resolve `python.exe` (not `pythonw.exe`) so piped stdout/stderr are captured cleanly."""
    candidate = Path(executable or sys.executable)
    if candidate.name.lower() == "pythonw.exe":
        sibling = candidate.with_name("python.exe")
        if sibling.is_file():
            return str(sibling)
    return str(candidate)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


class RotatingLogWriter:
    """Thread-safe UTF-8 file logger with size-based and on-demand rotation."""

    def __init__(
        self,
        path: Path,
        *,
        max_bytes: int = DEFAULT_MAX_LOG_BYTES,
        backup_count: int = DEFAULT_BACKUP_COUNT,
    ) -> None:
        self.path = path
        self.max_bytes = max(64 * 1024, int(max_bytes))
        self.backup_count = max(1, int(backup_count))
        self._lock = threading.Lock()
        self._fh: Any = None
        self._current_bytes = 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._open_locked()

    def _open_locked(self) -> None:
        self._fh = open(self.path, "a", encoding="utf-8", errors="replace", newline="\n")
        try:
            self._current_bytes = self.path.stat().st_size
        except OSError:
            self._current_bytes = 0

    def _rotate_locked(self, *, force: bool = False) -> bool:
        if not force and self._current_bytes < self.max_bytes:
            return False
        if force and self._current_bytes == 0:
            return False
        if self._fh is not None:
            try:
                self._fh.flush()
                self._fh.close()
            except OSError:
                pass
            self._fh = None

        for idx in range(self.backup_count - 1, 0, -1):
            src = self.path.with_name(f"{self.path.name}.{idx}")
            dst = self.path.with_name(f"{self.path.name}.{idx + 1}")
            if src.exists():
                try:
                    if dst.exists():
                        dst.unlink()
                    os.replace(src, dst)
                except OSError:
                    pass

        first_backup = self.path.with_name(f"{self.path.name}.1")
        if self.path.exists():
            try:
                if first_backup.exists():
                    first_backup.unlink()
                os.replace(self.path, first_backup)
            except OSError:
                pass

        self._open_locked()
        return True

    def write_line(self, line: str) -> None:
        text = line if line.endswith("\n") else line + "\n"
        encoded_len = len(text.encode("utf-8", errors="replace"))
        with self._lock:
            if self._fh is None:
                self._open_locked()
            if self._current_bytes > 0 and self._current_bytes + encoded_len > self.max_bytes:
                self._rotate_locked(force=True)
            self._fh.write(text)
            self._fh.flush()
            self._current_bytes += encoded_len

    def rotate_now(self) -> bool:
        with self._lock:
            return self._rotate_locked(force=True)

    def close(self) -> None:
        with self._lock:
            if self._fh is not None:
                try:
                    self._fh.flush()
                    self._fh.close()
                except OSError:
                    pass
                self._fh = None


class InstanceLock:
    """Single-instance OS advisory lock that releases automatically on exit/crash."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh: Any = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+", encoding="utf-8")
        try:
            fh.seek(0)
            if os.name == "nt":
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        try:
            fh.seek(0)
            fh.truncate()
            fh.write(str(os.getpid()))
            fh.flush()
        except OSError:
            pass
        self._fh = fh
        return True

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            if os.name == "nt":
                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            self._fh.close()
        except OSError:
            pass
        self._fh = None


@dataclass
class ManagedProcess:
    name: str
    cmd: list[str]
    cwd: Path
    log: RotatingLogWriter
    env: dict[str, str]
    proc: subprocess.Popen[bytes] | None = None
    started_at: float | None = None
    next_start_at: float = 0.0
    restart_count: int = 0
    backoff_seconds: float = DEFAULT_BACKOFF_MIN_SECONDS
    last_exit_code: int | None = None
    last_error: str | None = None
    consecutive_health_failures: int = 0
    last_health_check_at: float = 0.0
    last_health_ok: bool | None = None
    last_health_detail: str | None = None
    reader_threads: list[threading.Thread] = field(default_factory=list)

    def is_running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def to_status(self) -> dict[str, Any]:
        running = self.is_running()
        uptime = round(max(0.0, _ts_now() - self.started_at), 1) if (running and self.started_at) else 0.0
        return {
            "name": self.name,
            "pid": self.proc.pid if running and self.proc is not None else None,
            "running": running,
            "started_at": datetime.fromtimestamp(self.started_at, tz=timezone.utc).astimezone().isoformat(timespec="seconds")
            if self.started_at
            else None,
            "uptime_seconds": uptime,
            "restart_count": self.restart_count,
            "backoff_seconds": round(self.backoff_seconds, 1),
            "last_exit_code": self.last_exit_code,
            "last_error": self.last_error,
            "last_health_ok": self.last_health_ok,
            "last_health_detail": self.last_health_detail,
            "consecutive_health_failures": self.consecutive_health_failures,
        }


def _pump_stream(stream: Any, log: RotatingLogWriter, prefix: str) -> None:
    try:
        while True:
            raw = stream.readline()
            if not raw:
                break
            text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            log.write_line(f"[{_iso_now()}] {prefix}{text}")
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _probe_health(url: str, timeout: float) -> tuple[bool, str]:
    req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
    try:
        with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
            status = int(resp.status)
            body = resp.read(4096).decode("utf-8", errors="replace")
            if status != 200:
                return False, f"http_{status}"
            try:
                data = json.loads(body)
                if isinstance(data, dict) and data.get("status") == "ok":
                    return True, f"ok (uptime={data.get('uptime_seconds', '?')}s)"
                return False, f"bad_payload:{body[:120]}"
            except json.JSONDecodeError:
                return False, "invalid_json"
    except urllib.error.HTTPError as exc:
        return False, f"http_{exc.code}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _terminate_process_tree(proc: subprocess.Popen[bytes], wait_seconds: float) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
    else:
        try:
            proc.terminate()
        except Exception:
            pass

    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.2)

    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)),
            check=False,
        )
    else:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=3.0)
    except Exception:
        pass


def _load_runtime_config(config_path: Path, project_root: Path) -> dict[str, Any]:
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Config must be a JSON object: {config_path}")

    host = str(raw.get("host") or "127.0.0.1").strip()
    port = int(raw.get("port") or 8780)
    data_dir_raw = str(raw.get("data_dir") or "data").strip()
    data_dir = Path(data_dir_raw)
    if not data_dir.is_absolute():
        data_dir = (project_root / data_dir).resolve()

    probe_host = "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host
    probe_url = f"http://{probe_host}:{port}/api/health"
    server_url = f"http://{probe_host}:{port}"

    bridge_agents: list[str] = []
    external_workers: list[dict[str, Any]] = []
    for entry in raw.get("agents") or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("enabled") is False:
            continue
        agent_id = str(entry.get("id") or "").strip()
        if not agent_id:
            continue
        meta = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
        adapter = str(meta.get("adapter") or "").strip()
        ext = entry.get("external") if isinstance(entry.get("external"), dict) else None
        if ext is not None and isinstance(ext.get("command"), list) and ext["command"]:
            cmd_items = [str(x) for x in ext["command"] if isinstance(x, (str, int, float)) and str(x).strip()]
            if cmd_items:
                cwd_raw = str(ext.get("cwd") or "").strip()
                cwd_path = Path(cwd_raw) if cwd_raw else project_root
                if not cwd_path.is_absolute():
                    cwd_path = (project_root / cwd_path).resolve()
                log_name = str(ext.get("log_name") or f"{agent_id}_bridge.log").strip()
                if "/" in log_name or "\\" in log_name or ".." in log_name:
                    log_name = f"{agent_id}_bridge.log"
                ext_env = {
                    str(k): str(v)
                    for k, v in (ext.get("env") or {}).items()
                    if isinstance(k, str) and isinstance(v, (str, int, float))
                }
                external_workers.append(
                    {
                        "id": agent_id,
                        "command": cmd_items,
                        "cwd": cwd_path,
                        "log_name": log_name,
                        "env": ext_env,
                    }
                )
        elif adapter == "agy_bridge" or isinstance(entry.get("bridge"), dict):
            bridge_agents.append(agent_id)

    return {
        "host": host,
        "port": port,
        "data_dir": data_dir,
        "probe_url": probe_url,
        "server_url": server_url,
        "bridge_agents": bridge_agents,
        "external_workers": external_workers,
    }


def _enable_windows_dpi_quiet() -> None:
    if os.name == "nt":
        try:
            ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002)
        except Exception:
            pass


class Supervisor:
    def __init__(
        self,
        *,
        project_root: Path,
        config_path: Path,
        max_log_bytes: int = DEFAULT_MAX_LOG_BYTES,
        backup_count: int = DEFAULT_BACKUP_COUNT,
        health_interval: float = DEFAULT_HEALTH_INTERVAL_SECONDS,
        health_grace: float = DEFAULT_HEALTH_GRACE_SECONDS,
        health_timeout: float = DEFAULT_HEALTH_TIMEOUT_SECONDS,
        health_fail_threshold: int = DEFAULT_HEALTH_FAIL_THRESHOLD,
        no_bridges: bool = False,
    ) -> None:
        self.project_root = project_root.resolve()
        self.config_path = config_path.resolve()
        self.runtime = _load_runtime_config(self.config_path, self.project_root)
        self.data_dir: Path = self.runtime["data_dir"]
        self.run_dir = self.data_dir / "run"
        self.logs_dir = self.data_dir / "logs"
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)

        self.lock_file = self.run_dir / "supervisor.lock"
        self.state_file = self.run_dir / "state.json"
        self.stop_flag = self.run_dir / "stop.flag"
        self.rotate_flag = self.run_dir / "rotate.flag"

        self.max_log_bytes = max_log_bytes
        self.backup_count = backup_count
        self.health_interval = max(1.0, float(health_interval))
        self.health_grace = max(1.0, float(health_grace))
        self.health_timeout = max(0.5, float(health_timeout))
        self.health_fail_threshold = max(1, int(health_fail_threshold))
        self.no_bridges = no_bridges

        self.sup_log = RotatingLogWriter(
            self.logs_dir / "supervisor.log",
            max_bytes=max_log_bytes,
            backup_count=backup_count,
        )
        self._python_exe = _resolve_console_python()
        self._lock = InstanceLock(self.lock_file)
        self._started_at = _ts_now()
        self._stopping = False
        self._workers: list[ManagedProcess] = []
        self._server_worker: ManagedProcess | None = None

    def _log(self, msg: str) -> None:
        self.sup_log.write_line(f"[{_iso_now()}] [supervisor] {msg}")

    def _build_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        # Preserve HTTP_PROXY/HTTPS_PROXY for agy.exe while bypassing proxy for AgentChat itself.
        host = str(self.runtime.get("host") or "").strip()
        probe_host = "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host
        existing = env.get("NO_PROXY") or env.get("no_proxy") or ""
        items = [x.strip() for x in existing.split(",") if x.strip()]
        for entry in ("localhost", "127.0.0.1", "::1", probe_host):
            if entry and entry not in items:
                items.append(entry)
        merged = ",".join(items)
        env["NO_PROXY"] = merged
        env["no_proxy"] = merged
        return env

    def _build_workers(self) -> None:
        env = self._build_env()
        server_log = RotatingLogWriter(
            self.logs_dir / "server.log",
            max_bytes=self.max_log_bytes,
            backup_count=self.backup_count,
        )
        self._server_worker = ManagedProcess(
            name="server",
            cmd=[self._python_exe, "-m", "server", "--config", str(self.config_path)],
            cwd=self.project_root,
            log=server_log,
            env=env,
        )
        self._workers = [self._server_worker]

        if not self.no_bridges:
            for agent_id in self.runtime["bridge_agents"]:
                log_name = "agy_bridge.log" if len(self.runtime["bridge_agents"]) == 1 else f"agy_bridge_{agent_id}.log"
                bridge_log = RotatingLogWriter(
                    self.logs_dir / log_name,
                    max_bytes=self.max_log_bytes,
                    backup_count=self.backup_count,
                )
                self._workers.append(
                    ManagedProcess(
                        name=f"agy_bridge:{agent_id}",
                        cmd=[
                            self._python_exe,
                            "-m",
                            "adapters.agy_bridge",
                            "--config",
                            str(self.config_path),
                            "--agent-id",
                            agent_id,
                            "--server-url",
                            str(self.runtime["server_url"]),
                        ],
                        cwd=self.project_root,
                        log=bridge_log,
                        env=env,
                    )
                )
            for ext in self.runtime.get("external_workers") or []:
                ext_cmd = [
                    self._python_exe if part == "{python}" else part
                    for part in ext["command"]
                ]
                ext_env = dict(env)
                ext_env.update(ext.get("env") or {})
                ext_log = RotatingLogWriter(
                    self.logs_dir / str(ext["log_name"]),
                    max_bytes=self.max_log_bytes,
                    backup_count=self.backup_count,
                )
                self._workers.append(
                    ManagedProcess(
                        name=f"external:{ext['id']}",
                        cmd=ext_cmd,
                        cwd=ext["cwd"],
                        log=ext_log,
                        env=ext_env,
                    )
                )

    def _spawn(self, worker: ManagedProcess) -> None:
        try:
            proc = subprocess.Popen(
                worker.cmd,
                cwd=str(worker.cwd),
                env=worker.env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=_creation_flags(),
            )
        except Exception as exc:
            worker.last_error = f"spawn_failed: {exc}"
            worker.next_start_at = time.monotonic() + worker.backoff_seconds
            worker.backoff_seconds = min(DEFAULT_BACKOFF_MAX_SECONDS, worker.backoff_seconds * 2.0)
            self._log(f"{worker.name} failed to start: {exc}")
            return

        worker.proc = proc
        worker.started_at = _ts_now()
        worker.consecutive_health_failures = 0
        worker.last_health_check_at = 0.0
        worker.last_health_ok = None
        worker.last_error = None
        worker.reader_threads = []
        if proc.stdout is not None:
            t_out = threading.Thread(
                target=_pump_stream, args=(proc.stdout, worker.log, ""), daemon=True
            )
            t_out.start()
            worker.reader_threads.append(t_out)
        if proc.stderr is not None:
            t_err = threading.Thread(
                target=_pump_stream, args=(proc.stderr, worker.log, "[stderr] "), daemon=True
            )
            t_err.start()
            worker.reader_threads.append(t_err)

        self._log(f"started {worker.name} pid={proc.pid}")
        worker.log.write_line(f"[{_iso_now()}] [supervisor] process started pid={proc.pid}")

    def _handle_exit(self, worker: ManagedProcess) -> None:
        assert worker.proc is not None
        code = worker.proc.poll()
        uptime = max(0.0, _ts_now() - (worker.started_at or _ts_now()))
        worker.last_exit_code = code
        worker.proc = None
        worker.last_health_ok = False
        worker.last_health_detail = f"exited (code={code})"
        if uptime >= DEFAULT_STABLE_UPTIME_SECONDS:
            worker.backoff_seconds = DEFAULT_BACKOFF_MIN_SECONDS
        if not self._stopping:
            worker.restart_count += 1
            delay = worker.backoff_seconds
            worker.next_start_at = time.monotonic() + delay
            worker.backoff_seconds = min(DEFAULT_BACKOFF_MAX_SECONDS, worker.backoff_seconds * 2.0)
            worker.last_error = f"exited with code {code}; restart in {delay:.1f}s"
            self._log(f"{worker.name} exited code={code} after {uptime:.1f}s; restarting in {delay:.1f}s")
            worker.log.write_line(
                f"[{_iso_now()}] [supervisor] exited code={code}; restarting in {delay:.1f}s"
            )
        else:
            self._log(f"{worker.name} exited code={code} during shutdown")

    def _check_server_health(self) -> None:
        srv = self._server_worker
        if srv is None or not srv.is_running() or srv.started_at is None:
            return
        now = time.monotonic()
        if (_ts_now() - srv.started_at) < self.health_grace:
            return
        if (now - srv.last_health_check_at) < self.health_interval:
            return
        srv.last_health_check_at = now
        ok, detail = _probe_health(str(self.runtime["probe_url"]), self.health_timeout)
        srv.last_health_ok = ok
        srv.last_health_detail = detail
        if ok:
            if srv.consecutive_health_failures > 0:
                self._log(f"server health recovered: {detail}")
            srv.consecutive_health_failures = 0
            if (_ts_now() - srv.started_at) >= DEFAULT_STABLE_UPTIME_SECONDS:
                srv.backoff_seconds = DEFAULT_BACKOFF_MIN_SECONDS
            return

        srv.consecutive_health_failures += 1
        self._log(
            f"server health check failed ({srv.consecutive_health_failures}/{self.health_fail_threshold}): {detail}"
        )
        if srv.consecutive_health_failures >= self.health_fail_threshold:
            self._log("server exceeded health failure threshold; restarting")
            srv.last_error = f"health_check_failed: {detail}"
            proc = srv.proc
            if proc is not None:
                _terminate_process_tree(proc, DEFAULT_STOP_WAIT_SECONDS)
            self._handle_exit(srv)

    def _rotate_all_logs(self) -> None:
        rotated: list[str] = []
        if self.sup_log.rotate_now():
            rotated.append("supervisor.log")
        for worker in self._workers:
            if worker.log.rotate_now():
                rotated.append(worker.log.path.name)
        self._log(f"log rotation complete: {', '.join(rotated) if rotated else 'nothing to rotate'}")

    def _write_state(self, status: str = "running") -> None:
        payload = {
            "status": status,
            "supervisor_pid": os.getpid(),
            "started_at": datetime.fromtimestamp(self._started_at, tz=timezone.utc)
            .astimezone()
            .isoformat(timespec="seconds"),
            "updated_at": _iso_now(),
            "host": self.runtime["host"],
            "port": self.runtime["port"],
            "probe_url": self.runtime["probe_url"],
            "config_path": str(self.config_path),
            "python_exe": self._python_exe,
            "workers": [w.to_status() for w in self._workers],
        }
        try:
            _atomic_write_json(self.state_file, payload)
        except OSError:
            pass

    def _shutdown_workers(self) -> None:
        self._stopping = True
        for worker in reversed(self._workers):
            if worker.proc is not None and worker.is_running():
                self._log(f"stopping {worker.name} pid={worker.proc.pid}")
                _terminate_process_tree(worker.proc, DEFAULT_STOP_WAIT_SECONDS)
                self._handle_exit(worker)
            for t in worker.reader_threads:
                t.join(timeout=1.0)
            worker.log.close()

    def run(self) -> int:
        _enable_windows_dpi_quiet()
        if not self._lock.acquire():
            return 2

        try:
            if self.stop_flag.exists():
                self.stop_flag.unlink(missing_ok=True)
            if self.rotate_flag.exists():
                self.rotate_flag.unlink(missing_ok=True)

            self._build_workers()
            self._log(
                f"supervisor started pid={os.getpid()} host={self.runtime['host']} "
                f"port={self.runtime['port']} workers={[w.name for w in self._workers]}"
            )

            for sig_name in ("SIGINT", "SIGTERM"):
                sig = getattr(signal, sig_name, None)
                if sig is not None:
                    try:
                        signal.signal(sig, lambda *_: setattr(self, "_stopping", True))
                    except Exception:
                        pass

            self._write_state("running")

            while not self._stopping:
                if self.stop_flag.exists():
                    self._log("stop.flag detected; shutting down")
                    self.stop_flag.unlink(missing_ok=True)
                    self._stopping = True
                    break

                if self.rotate_flag.exists():
                    self.rotate_flag.unlink(missing_ok=True)
                    self._rotate_all_logs()

                now = time.monotonic()
                server_ready = bool(
                    self._server_worker is not None
                    and self._server_worker.is_running()
                    and (
                        self._server_worker.last_health_ok is True
                        or (
                            self._server_worker.started_at is not None
                            and (_ts_now() - self._server_worker.started_at) >= 3.0
                        )
                    )
                )

                for worker in self._workers:
                    if worker.proc is not None and not worker.is_running():
                        self._handle_exit(worker)
                    if worker.proc is None and now >= worker.next_start_at:
                        if worker is self._server_worker or server_ready:
                            self._spawn(worker)

                self._check_server_health()
                self._write_state("running")
                time.sleep(DEFAULT_LOOP_SLEEP_SECONDS)

            self._write_state("stopping")
            self._shutdown_workers()
            self._write_state("stopped")
            self._log("supervisor stopped cleanly")
            return 0
        except Exception as exc:
            self._log(f"fatal supervisor error: {exc!r}")
            try:
                self._shutdown_workers()
            except Exception:
                pass
            self._write_state("error")
            return 1
        finally:
            self.sup_log.close()
            self._lock.release()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Headless watchdog supervisor for AgentChat")
    parser.add_argument("--config", type=Path, default=None, help="Path to data/config.json")
    parser.add_argument("--max-log-bytes", type=int, default=DEFAULT_MAX_LOG_BYTES)
    parser.add_argument("--backup-count", type=int, default=DEFAULT_BACKUP_COUNT)
    parser.add_argument("--health-interval", type=float, default=DEFAULT_HEALTH_INTERVAL_SECONDS)
    parser.add_argument("--health-grace", type=float, default=DEFAULT_HEALTH_GRACE_SECONDS)
    parser.add_argument("--health-timeout", type=float, default=DEFAULT_HEALTH_TIMEOUT_SECONDS)
    parser.add_argument("--health-fail-threshold", type=int, default=DEFAULT_HEALTH_FAIL_THRESHOLD)
    parser.add_argument("--no-bridges", action="store_true", help="Only supervise server (testing)")
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    project_root = Path(__file__).resolve().parent.parent
    config_path = (args.config or (project_root / "data" / "config.json")).resolve()
    sup = Supervisor(
        project_root=project_root,
        config_path=config_path,
        max_log_bytes=args.max_log_bytes,
        backup_count=args.backup_count,
        health_interval=args.health_interval,
        health_grace=args.health_grace,
        health_timeout=args.health_timeout,
        health_fail_threshold=args.health_fail_threshold,
        no_bridges=args.no_bridges,
    )
    raise SystemExit(sup.run())


if __name__ == "__main__":
    main()
