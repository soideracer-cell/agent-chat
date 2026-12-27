"""Pluggable asynchronous local STT queue for voice message parts.

Supported backends (configured via `data/config.json -> stt`):
- `none`: disabled (no transcription)
- `agentusb_whisper`: delegates to an external AgentUSB `tool:audio.transcribe` runner script
- `faster_whisper`: invokes `faster_whisper.WhisperModel` in the current Python environment
- `command`: executes a custom CLI template (supports `{audio_path}` and `{out_dir}` placeholders)

No private filesystem paths are hardcoded in this module.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

from .config import AppConfig, SttConfig
from .db import Database
from .ws import WsHub

logger = logging.getLogger("agentchat.stt")

TranscribeFn = Callable[[Path], Awaitable[str]]


def _extract_transcript_text(payload: Any) -> str:
    """Extract clean transcript text from common Whisper/STT JSON payloads."""
    if isinstance(payload, str):
        return payload.strip()
    if not isinstance(payload, dict):
        return ""
    if isinstance(payload.get("text"), str) and payload["text"].strip():
        return payload["text"].strip()
    segments = payload.get("segments")
    if isinstance(segments, list):
        chunks = [
            str(seg.get("text", "")).strip()
            for seg in segments
            if isinstance(seg, dict) and str(seg.get("text", "")).strip()
        ]
        return " ".join(chunks).strip()
    return ""


def _parse_json_output(raw_text: str) -> Any | None:
    text = raw_text.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        pass
    # Fallback: check the last JSON-like line (for runners that print progress logs).
    for line in reversed(text.splitlines()):
        candidate = line.strip()
        if candidate.startswith("{") and candidate.endswith("}"):
            try:
                return json.loads(candidate)
            except ValueError:
                continue
    return None


def _derive_hub_root(tool_path: Path) -> Path | None:
    """Infer AgentUSB root from `<root>/tools/audio-transcribe/run.py` if structured that way."""
    resolved = tool_path.resolve()
    for parent in resolved.parents:
        if (parent / "hub.py").is_file() and (parent / "tools").is_dir():
            return parent
    return None


def _run_subprocess_sync(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: float = 120.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=timeout,
        check=False,
    )


def _transcribe_agentusb_whisper_sync(audio_path: Path, cfg: SttConfig) -> str:
    if not cfg.tool_path:
        raise RuntimeError("stt.tool_path is required for backend 'agentusb_whisper'")
    tool_path = Path(cfg.tool_path).resolve()
    if not tool_path.is_file():
        raise FileNotFoundError(f"STT tool script not found: {tool_path}")

    python_exe = str(Path(cfg.python_path).resolve()) if cfg.python_path else sys.executable
    if not Path(python_exe).is_file():
        raise FileNotFoundError(f"STT python executable not found: {python_exe}")

    env = os.environ.copy()
    hub_root = _derive_hub_root(tool_path)
    if hub_root is not None:
        env.setdefault("AGENTUSB_HOME", str(hub_root))
        env.setdefault("AGENTUSB_ROOT", str(hub_root))
        bin_dir = hub_root / ".runtimes" / "bin"
        if bin_dir.is_dir():
            env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")

    with tempfile.TemporaryDirectory(prefix="agentchat_stt_") as tmp:
        tmp_dir = Path(tmp)
        input_path = tmp_dir / "input.json"
        out_dir = tmp_dir / "out"
        out_dir.mkdir(parents=True, exist_ok=True)

        payload: dict[str, Any] = {
            "audio_path": str(audio_path.resolve()),
            "language": cfg.language or "auto",
            "device": cfg.device or "auto",
            "compute_type": cfg.compute_type or "int8",
            # Phone voice notes can be quiet (-20 to -26 dB); avoid dropping soft speech as silence
            # while still keeping VAD enabled to filter empty background noise.
            "no_speech_threshold": 0.85,
            "log_prob_threshold": -1.5,
        }
        if cfg.model:
            payload["model"] = cfg.model

        input_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        if hub_root is not None:
            # Keep WhisperModel alive and exit via os._exit to avoid the known Windows
            # CTranslate2 3.24 + CUDA 11.8 destructor crash (0xC0000409 / -1073740791)
            # without modifying the external AgentUSB repository or downgrading the model.
            safe_exit_shim = (
                "import os, runpy, sys\n"
                "tool_path = sys.argv[1]\n"
                "sys.argv = [tool_path] + sys.argv[2:]\n"
                "_keepalive = []\n"
                "try:\n"
                "    _shared = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(tool_path))), '_shared')\n"
                "    if os.path.isdir(_shared) and _shared not in sys.path:\n"
                "        sys.path.insert(0, _shared)\n"
                "    from subflow.ct2_dll import prepare_ct2\n"
                "    prepare_ct2()\n"
                "    import faster_whisper as _fw\n"
                "    _orig_wm = _fw.WhisperModel\n"
                "    def _pinned_wm(*a, **kw):\n"
                "        _m = _orig_wm(*a, **kw)\n"
                "        _keepalive.append(_m)\n"
                "        return _m\n"
                "    _fw.WhisperModel = _pinned_wm\n"
                "except Exception:\n"
                "    pass\n"
                "code = 0\n"
                "try:\n"
                "    runpy.run_path(tool_path, run_name='__main__')\n"
                "except SystemExit as exc:\n"
                "    code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)\n"
                "finally:\n"
                "    for _s in (sys.stdout, sys.stderr):\n"
                "        try:\n"
                "            _s.flush()\n"
                "        except Exception:\n"
                "            pass\n"
                "os._exit(code)\n"
            )
            cmd = [python_exe, "-c", safe_exit_shim, str(tool_path), "--input", str(input_path), "--out-dir", str(out_dir)]
        else:
            cmd = [python_exe, str(tool_path), "--input", str(input_path), "--out-dir", str(out_dir)]

        proc = _run_subprocess_sync(cmd, env=env, timeout=cfg.timeout_seconds)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[-400:]
            raise RuntimeError(f"agentusb_whisper exited with {proc.returncode}: {detail}")

        transcript_file = out_dir / "transcript.json"
        envelope = _parse_json_output(proc.stdout)
        if isinstance(envelope, dict):
            if envelope.get("status") == "error":
                raise RuntimeError(str(envelope.get("error") or "agentusb_whisper failed"))
            outputs = envelope.get("outputs")
            if isinstance(outputs, dict) and isinstance(outputs.get("transcript_path"), str):
                candidate = Path(outputs["transcript_path"])
                if candidate.is_file():
                    transcript_file = candidate

        if not transcript_file.is_file():
            raise RuntimeError("agentusb_whisper did not produce transcript.json")
        data = json.loads(transcript_file.read_text(encoding="utf-8"))
        return _extract_transcript_text(data)


def _transcribe_faster_whisper_sync(audio_path: Path, cfg: SttConfig) -> str:
    try:
        from faster_whisper import WhisperModel  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "faster_whisper is not installed in the current environment; "
            "configure backend 'agentusb_whisper' or 'command' instead"
        ) from exc

    model_name = cfg.model or "small"
    language = None if (cfg.language or "auto").lower() == "auto" else cfg.language
    model = WhisperModel(model_name, device=cfg.device or "auto", compute_type=cfg.compute_type or "int8")
    segments, _info = model.transcribe(str(audio_path), language=language, vad_filter=True)
    return " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()


def _transcribe_command_sync(audio_path: Path, cfg: SttConfig) -> str:
    if not cfg.command:
        raise RuntimeError("stt.command is required for backend 'command'")

    with tempfile.TemporaryDirectory(prefix="agentchat_stt_cmd_") as tmp:
        out_dir = Path(tmp) / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        resolved_cmd = [
            part.replace("{audio_path}", str(audio_path.resolve())).replace("{out_dir}", str(out_dir.resolve()))
            for part in cfg.command
        ]
        proc = _run_subprocess_sync(resolved_cmd, timeout=cfg.timeout_seconds)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[-400:]
            raise RuntimeError(f"STT command exited with {proc.returncode}: {detail}")

        transcript_file = out_dir / "transcript.json"
        if transcript_file.is_file():
            try:
                data = json.loads(transcript_file.read_text(encoding="utf-8"))
                extracted = _extract_transcript_text(data)
                if extracted:
                    return extracted
            except ValueError:
                pass

        parsed = _parse_json_output(proc.stdout)
        if parsed is not None:
            extracted = _extract_transcript_text(parsed)
            if extracted:
                return extracted
        return proc.stdout.strip()


class PersistentSttWorker:
    """Manages an optional persistent hot-model STT subprocess with idle auto-unload.

    Communicates via NDJSON over stdin/stdout so the model stays warm in GPU VRAM
    for fast consecutive transcriptions and automatically exits (via `os._exit(0)`)
    after `idle_unload_seconds` of inactivity.
    """

    def __init__(self, cfg: SttConfig) -> None:
        self.cfg = cfg
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._stderr_task: asyncio.Task[None] | None = None
        self._stopping = False

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self.is_running and self._proc is not None else None

    def _build_worker_command(self) -> tuple[list[str], dict[str, str]]:
        env = os.environ.copy()
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")

        if self.cfg.worker_command:
            return list(self.cfg.worker_command), env

        worker_script = Path(__file__).resolve().parent / "stt_worker.py"
        if not worker_script.is_file():
            raise FileNotFoundError(f"STT worker script not found: {worker_script}")

        python_exe = str(Path(self.cfg.python_path).resolve()) if self.cfg.python_path else sys.executable
        if not Path(python_exe).is_file():
            raise FileNotFoundError(f"STT python executable not found: {python_exe}")

        shared_dir = ""
        ffmpeg_dir = ""
        if self.cfg.tool_path:
            tool_path = Path(self.cfg.tool_path).resolve()
            hub_root = _derive_hub_root(tool_path)
            if hub_root is not None:
                env.setdefault("AGENTUSB_HOME", str(hub_root))
                env.setdefault("AGENTUSB_ROOT", str(hub_root))
                bin_dir = hub_root / ".runtimes" / "bin"
                if bin_dir.is_dir():
                    ffmpeg_dir = str(bin_dir)
                    env["PATH"] = ffmpeg_dir + os.pathsep + env.get("PATH", "")
            candidate_shared = tool_path.parent.parent / "_shared"
            if candidate_shared.is_dir():
                shared_dir = str(candidate_shared)

        cmd = [
            python_exe,
            str(worker_script),
            "--model",
            str(self.cfg.model or "small"),
            "--device",
            str(self.cfg.device or "auto"),
            "--compute-type",
            str(self.cfg.compute_type or "int8"),
            "--language",
            str(self.cfg.language or "auto"),
            "--idle-unload-seconds",
            str(self.cfg.idle_unload_seconds),
        ]
        if shared_dir:
            cmd.extend(["--shared-dir", shared_dir])
        if ffmpeg_dir:
            cmd.extend(["--ffmpeg-dir", ffmpeg_dir])
        return cmd, env

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        if proc.stderr is None:
            return
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    logger.info("[stt_worker] %s", text)
        except asyncio.CancelledError:
            return
        except Exception:
            return

    async def _ensure_started_locked(self) -> asyncio.subprocess.Process:
        if self._proc is not None and self._proc.returncode is None:
            return self._proc
        await self._cleanup_proc_locked()
        cmd, env = self._build_worker_command()
        logger.info("Starting persistent STT worker (idle_unload=%.1fs)", self.cfg.idle_unload_seconds)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            creationflags=creationflags,
        )
        self._proc = proc
        self._stderr_task = asyncio.create_task(self._drain_stderr(proc), name="agentchat-stt-worker-stderr")
        # Wait for initial {"event": "ready"} line.
        assert proc.stdout is not None
        try:
            ready_raw = await asyncio.wait_for(proc.stdout.readline(), timeout=30.0)
        except asyncio.TimeoutError as exc:
            await self._cleanup_proc_locked()
            raise RuntimeError("STT worker timed out waiting for ready event") from exc
        if not ready_raw:
            rc = proc.returncode
            await self._cleanup_proc_locked()
            raise RuntimeError(f"STT worker exited before ready (code={rc})")
        try:
            ready_obj = json.loads(ready_raw.decode("utf-8", errors="replace"))
        except ValueError as exc:
            await self._cleanup_proc_locked()
            raise RuntimeError("STT worker emitted invalid ready JSON") from exc
        if not isinstance(ready_obj, dict) or ready_obj.get("event") != "ready":
            logger.warning("Unexpected STT worker startup frame: %s", ready_obj)
        return proc

    async def _cleanup_proc_locked(self) -> None:
        proc = self._proc
        self._proc = None
        stderr_task = self._stderr_task
        self._stderr_task = None
        if proc is not None:
            if proc.stdin is not None:
                with contextlib.suppress(Exception):
                    proc.stdin.close()
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
        if stderr_task is not None and not stderr_task.done():
            stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stderr_task

    async def transcribe(self, audio_path: Path) -> str:
        async with self._lock:
            if self._stopping:
                raise RuntimeError("STT worker is stopping")
            proc = await self._ensure_started_locked()
            assert proc.stdin is not None and proc.stdout is not None
            req_id = uuid.uuid4().hex[:12]
            payload = {
                "id": req_id,
                "cmd": "transcribe",
                "audio_path": str(audio_path.resolve()),
                "language": self.cfg.language or "auto",
            }
            try:
                proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
                await proc.stdin.drain()
                while True:
                    raw = await asyncio.wait_for(proc.stdout.readline(), timeout=self.cfg.timeout_seconds)
                    if not raw:
                        rc = proc.returncode
                        await self._cleanup_proc_locked()
                        raise RuntimeError(f"STT worker closed unexpectedly (code={rc})")
                    try:
                        resp = json.loads(raw.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    if not isinstance(resp, dict):
                        continue
                    if resp.get("event") == "idle_exit":
                        await self._cleanup_proc_locked()
                        raise RuntimeError("STT worker exited due to idle timeout during request")
                    if resp.get("id") != req_id:
                        continue
                    if not resp.get("ok"):
                        raise RuntimeError(str(resp.get("error") or "stt_worker_error"))
                    return str(resp.get("text") or "").strip()
            except asyncio.TimeoutError as exc:
                await self._cleanup_proc_locked()
                raise RuntimeError("STT worker transcription timed out") from exc
            except (BrokenPipeError, ConnectionResetError) as exc:
                await self._cleanup_proc_locked()
                raise RuntimeError(f"STT worker pipe broken: {exc}") from exc

    async def stop(self) -> None:
        self._stopping = True
        async with self._lock:
            proc = self._proc
            if proc is not None and proc.returncode is None and proc.stdin is not None:
                with contextlib.suppress(Exception):
                    proc.stdin.write((json.dumps({"id": "stop", "cmd": "shutdown"}) + "\n").encode("utf-8"))
                    await proc.stdin.drain()
            await self._cleanup_proc_locked()


def build_transcriber(cfg: SttConfig) -> tuple[TranscribeFn | None, PersistentSttWorker | None]:
    """Create an async transcription callable (and optional worker handle) from config."""
    if not cfg.enabled:
        return None, None
    backend = (cfg.backend or "none").strip().lower()
    if backend == "none":
        return None, None

    if cfg.worker_mode and (cfg.worker_command or backend in {"agentusb_whisper", "faster_whisper"}):
        worker = PersistentSttWorker(cfg)

        async def _run_worker(audio_path: Path) -> str:
            try:
                return await worker.transcribe(audio_path)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Fall back to one-shot subprocess only for real configured backends (not mock commands).
                if not cfg.worker_command and backend == "agentusb_whisper" and cfg.tool_path:
                    logger.warning("Persistent STT worker failed (%s); falling back to one-shot subprocess", exc)
                    return await asyncio.to_thread(_transcribe_agentusb_whisper_sync, audio_path, cfg)
                if not cfg.worker_command and backend == "faster_whisper":
                    logger.warning("Persistent STT worker failed (%s); falling back to in-process faster_whisper", exc)
                    return await asyncio.to_thread(_transcribe_faster_whisper_sync, audio_path, cfg)
                raise

        return _run_worker, worker

    if backend == "agentusb_whisper":
        async def _run(audio_path: Path) -> str:
            return await asyncio.to_thread(_transcribe_agentusb_whisper_sync, audio_path, cfg)
        return _run, None
    if backend == "faster_whisper":
        async def _run(audio_path: Path) -> str:
            return await asyncio.to_thread(_transcribe_faster_whisper_sync, audio_path, cfg)
        return _run, None
    if backend == "command":
        async def _run(audio_path: Path) -> str:
            return await asyncio.to_thread(_transcribe_command_sync, audio_path, cfg)
        return _run, None
    logger.warning("Unknown STT backend '%s'; disabling STT queue", cfg.backend)
    return None, None


class SttQueue:
    """Single-worker async queue that transcribes pending voice parts and broadcasts updates."""

    def __init__(
        self,
        db: Database,
        config: AppConfig,
        ws_hub: WsHub,
        *,
        transcriber: TranscribeFn | None = None,
    ) -> None:
        self.db = db
        self.config = config
        self.ws_hub = ws_hub
        if transcriber is not None:
            self._transcriber: TranscribeFn | None = transcriber
            self._hot_worker: PersistentSttWorker | None = None
        else:
            self._transcriber, self._hot_worker = build_transcriber(config.stt)
        self._queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue()
        self._worker: asyncio.Task[None] | None = None

    @property
    def active(self) -> bool:
        return self.config.stt.enabled and self._transcriber is not None

    @property
    def hot_worker(self) -> PersistentSttWorker | None:
        return self._hot_worker

    def start(self) -> None:
        if not self.active:
            return
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run_worker(), name="agentchat-stt-worker")

    async def stop(self) -> None:
        worker = self._worker
        self._worker = None
        if worker is not None and not worker.done():
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                pass
        if self._hot_worker is not None:
            await self._hot_worker.stop()

    def enqueue_message(self, room_id: str, message_id: str, parts: list[dict[str, Any]]) -> bool:
        """Schedule transcription if the message contains any pending voice part."""
        if not self.active:
            return False
        has_pending = any(
            isinstance(part, dict) and part.get("type") == "voice" and part.get("stt_status") == "pending"
            for part in parts
        )
        if not has_pending:
            return False
        self.start()
        self._queue.put_nowait((room_id, message_id))
        return True

    def _resolve_asset_path(self, asset_id: str) -> Path | None:
        asset_row = self.db.get_asset(asset_id)
        if asset_row is None:
            return None
        rel = str(asset_row["storage_relpath"] or "")
        if not rel:
            return None
        base = self.config.assets_dir.resolve()
        target = (base / rel).resolve()
        if not target.is_relative_to(base) or not target.is_file():
            return None
        return target

    async def _run_worker(self) -> None:
        while True:
            room_id, message_id = await self._queue.get()
            try:
                await self._process_message(room_id, message_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unhandled STT error for message %s", message_id)
            finally:
                self._queue.task_done()

    async def _process_message(self, room_id: str, message_id: str) -> None:
        if self._transcriber is None:
            return
        msg_row = self.db.get_message(message_id)
        if msg_row is None or str(msg_row["room_id"]) != room_id:
            return
        try:
            parts = json.loads(msg_row["parts_json"])
        except (TypeError, ValueError):
            return
        if not isinstance(parts, list):
            return

        changed = False
        updated_parts: list[dict[str, Any]] = []
        for part in parts:
            if not isinstance(part, dict) or part.get("type") != "voice" or part.get("stt_status") != "pending":
                updated_parts.append(part)
                continue

            new_part = dict(part)
            asset_id = str(part.get("asset_id") or "")
            audio_path = self._resolve_asset_path(asset_id)
            if audio_path is None:
                logger.warning("STT asset missing for message=%s asset=%s", message_id, asset_id)
                new_part["stt_status"] = "failed"
                new_part["transcript"] = None
                changed = True
                updated_parts.append(new_part)
                continue

            try:
                text = await asyncio.wait_for(
                    self._transcriber(audio_path),
                    timeout=self.config.stt.timeout_seconds,
                )
                new_part["stt_status"] = "done"
                new_part["transcript"] = text.strip()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("STT failed for message=%s asset=%s: %s", message_id, asset_id, exc)
                new_part["stt_status"] = "failed"
                new_part["transcript"] = None
            changed = True
            updated_parts.append(new_part)

        if not changed:
            return

        updated_row = self.db.update_message_parts(message_id, updated_parts)
        if updated_row is None:
            return
        room_row = self.db.get_room(room_id)
        if room_row is None:
            return
        payload = self.ws_hub.serialize_message(updated_row)
        await self.ws_hub.broadcast_message_updated(room_row, payload)
