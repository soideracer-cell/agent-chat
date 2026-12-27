"""Persistent hot-model STT worker process (NDJSON over stdin/stdout).

Designed to run inside the configured STT Python runtime (e.g. faster-whisper + CUDA)
without modifying any external tool repository. Uses `os._exit(0)` on shutdown/idle
unload to avoid the known Windows CTranslate2 3.24 + CUDA 11.8 destructor crash
(0xC0000409 / -1073740791) while reliably releasing GPU VRAM immediately.

No private filesystem paths are hardcoded in this module.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Any


def _hard_exit(code: int = 0) -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    os._exit(code)


def _normalize_to_wav_16k(src: Path, target: Path) -> None:
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(src),
        "-vn",
        "-ar",
        "16000",
        "-ac",
        "1",
        "-c:a",
        "pcm_s16le",
        str(target),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0 or not target.is_file() or target.stat().st_size <= 44:
        detail = (proc.stderr or "").strip()[:240]
        raise RuntimeError(f"ffmpeg failed (exit={proc.returncode}): {detail}")


def _read_wav_float32(wav_path: Path) -> Any:
    import numpy as np  # type: ignore[import-not-found]

    with wave.open(str(wav_path), "rb") as wf:
        if wf.getframerate() != 16000 or wf.getnchannels() != 1:
            raise RuntimeError("normalized wav must be 16kHz mono")
        raw = wf.readframes(wf.getnframes())
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def _pick_device_and_compute(want_device: str, want_compute: str) -> tuple[str, str]:
    dev = (want_device or "auto").strip().lower()
    ctype = (want_compute or "int8").strip().lower()
    if dev == "cpu":
        return "cpu", ("int8" if ctype == "auto" else ctype)
    try:
        import ctranslate2  # type: ignore[import-not-found]

        if ctranslate2.get_cuda_device_count() >= 1:
            return "cuda", ("int8_float16" if ctype == "auto" else ctype)
    except Exception:
        pass
    return "cpu", ("int8" if ctype == "auto" else ctype)


class _HotWhisperRunner:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self._model: Any = None
        self._keepalive: list[Any] = []
        self._device: str = "unknown"
        self._compute_type: str = "unknown"

    @property
    def model_loaded(self) -> bool:
        return self._model is not None

    def ensure_loaded(self) -> Any:
        if self._model is not None:
            return self._model
        os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
        if self.args.shared_dir:
            shared_path = str(Path(self.args.shared_dir).resolve())
            if os.path.isdir(shared_path) and shared_path not in sys.path:
                sys.path.insert(0, shared_path)
            try:
                from subflow.ct2_dll import prepare_ct2  # type: ignore[import-not-found]

                prepare_ct2()
            except Exception as exc:
                sys.stderr.write(f"[stt_worker] prepare_ct2 skipped: {exc}\n")
                sys.stderr.flush()

        from faster_whisper import WhisperModel  # type: ignore[import-not-found]

        model_ref = str(self.args.model or "small")
        local_only = False
        model_path = Path(model_ref)
        if model_path.is_dir() and (model_path / "model.bin").is_file():
            model_ref = str(model_path.resolve())
            local_only = True

        device, compute_type = _pick_device_and_compute(self.args.device, self.args.compute_type)
        t0 = time.monotonic()
        try:
            model = WhisperModel(
                model_ref,
                device=device,
                compute_type=compute_type,
                local_files_only=local_only,
            )
        except Exception as exc:
            if device == "cpu":
                raise
            sys.stderr.write(f"[stt_worker] GPU load failed ({exc}); falling back to CPU/int8\n")
            sys.stderr.flush()
            device, compute_type = "cpu", "int8"
            model = WhisperModel(
                model_ref,
                device=device,
                compute_type=compute_type,
                local_files_only=local_only,
            )

        self._model = model
        self._keepalive.append(model)
        self._device = device
        self._compute_type = compute_type
        sys.stderr.write(
            f"[stt_worker] loaded model={model_ref} device={device}/{compute_type} in {time.monotonic() - t0:.2f}s\n"
        )
        sys.stderr.flush()
        return model

    def transcribe(self, audio_path: Path, *, language: str | None = None) -> tuple[str, dict[str, Any]]:
        if not audio_path.is_file():
            raise FileNotFoundError(f"audio file not found: {audio_path}")
        model = self.ensure_loaded()
        eff_lang = (language if language is not None else self.args.language or "auto").strip().lower()
        whisper_lang = None if eff_lang == "auto" else eff_lang

        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="agentchat_stt_w_") as tmp:
            wav_path = Path(tmp) / "audio.wav"
            _normalize_to_wav_16k(audio_path, wav_path)
            audio_arr = _read_wav_float32(wav_path)

        segments, _info = model.transcribe(
            audio_arr,
            language=whisper_lang,
            beam_size=5,
            vad_filter=True,
            condition_on_previous_text=False,
            no_speech_threshold=self.args.no_speech_threshold,
            log_prob_threshold=self.args.log_prob_threshold,
        )
        text = " ".join(seg.text.strip() for seg in segments if seg.text and seg.text.strip()).strip()
        meta = {
            "device": self._device,
            "compute_type": self._compute_type,
            "elapsed_ms": int(round((time.monotonic() - t0) * 1000.0)),
        }
        return text, meta


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Persistent NDJSON STT worker")
    parser.add_argument("--model", required=True)
    parser.add_argument("--device", default="auto")
    parser.add_argument("--compute-type", default="int8")
    parser.add_argument("--language", default="auto")
    parser.add_argument("--idle-unload-seconds", type=float, default=600.0)
    parser.add_argument("--no-speech-threshold", type=float, default=0.85)
    parser.add_argument("--log-prob-threshold", type=float, default=-1.5)
    parser.add_argument("--shared-dir", default="")
    parser.add_argument("--ffmpeg-dir", default="")
    parser.add_argument("--preload", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)

    # Isolate the NDJSON protocol pipe from any stdout chatter by CTranslate2/Whisper.
    proto_out = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr

    if args.ffmpeg_dir and os.path.isdir(args.ffmpeg_dir):
        os.environ["PATH"] = str(Path(args.ffmpeg_dir).resolve()) + os.pathsep + os.environ.get("PATH", "")

    emit_lock = threading.Lock()

    def emit(obj: dict[str, Any]) -> None:
        line = json.dumps(obj, ensure_ascii=False) + "\n"
        with emit_lock:
            proto_out.write(line)
            proto_out.flush()

    state_lock = threading.Lock()
    state = {
        "last_active": time.monotonic(),
        "busy": False,
        "stopping": False,
    }
    idle_limit = max(0.05, float(args.idle_unload_seconds))

    def _idle_watchdog() -> None:
        poll = min(1.0, max(0.05, idle_limit / 4.0))
        while True:
            time.sleep(poll)
            with state_lock:
                if state["stopping"]:
                    return
                if state["busy"]:
                    continue
                idle_for = time.monotonic() - state["last_active"]
                if idle_for >= idle_limit:
                    state["stopping"] = True
                    emit({"event": "idle_exit", "idle_seconds": round(idle_for, 3)})
                    _hard_exit(0)

    runner = _HotWhisperRunner(args)
    if args.preload:
        try:
            runner.ensure_loaded()
        except Exception as exc:
            emit({"event": "load_error", "error": str(exc)})

    watchdog = threading.Thread(target=_idle_watchdog, daemon=True)
    watchdog.start()
    emit({"event": "ready", "pid": os.getpid(), "model_loaded": runner.model_loaded})

    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except ValueError:
                emit({"ok": False, "error": "invalid_json"})
                continue
            if not isinstance(req, dict):
                continue

            req_id = req.get("id")
            cmd = str(req.get("cmd") or "").strip().lower()

            if cmd == "shutdown":
                with state_lock:
                    state["stopping"] = True
                emit({"id": req_id, "ok": True, "event": "shutdown"})
                _hard_exit(0)

            if cmd == "ping":
                with state_lock:
                    state["last_active"] = time.monotonic()
                emit({"id": req_id, "ok": True, "pong": True, "model_loaded": runner.model_loaded})
                continue

            if cmd == "transcribe":
                audio_raw = req.get("audio_path")
                if not isinstance(audio_raw, str) or not audio_raw.strip():
                    emit({"id": req_id, "ok": False, "error": "audio_path_required"})
                    continue
                with state_lock:
                    state["busy"] = True
                    state["last_active"] = time.monotonic()
                try:
                    lang = req.get("language") if isinstance(req.get("language"), str) else None
                    text, meta = runner.transcribe(Path(audio_raw), language=lang)
                    emit({"id": req_id, "ok": True, "text": text, **meta})
                except Exception as exc:
                    emit({"id": req_id, "ok": False, "error": str(exc)})
                finally:
                    with state_lock:
                        state["busy"] = False
                        state["last_active"] = time.monotonic()
                continue

            emit({"id": req_id, "ok": False, "error": f"unknown_cmd:{cmd}"})
    finally:
        with state_lock:
            state["stopping"] = True
        _hard_exit(0)


if __name__ == "__main__":
    main()
