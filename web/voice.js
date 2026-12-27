// Voice recording (MediaRecorder + explicit duration_ms timer) and
// single-active custom audio playback controller with WebM Infinity fallback.

const PREFERRED_AUDIO_TYPES = [
  { mime: "audio/webm;codecs=opus", ext: "webm" },
  { mime: "audio/webm", ext: "webm" },
  { mime: "audio/ogg;codecs=opus", ext: "ogg" },
  { mime: "audio/ogg", ext: "ogg" },
  { mime: "audio/mp4", ext: "m4a" },
];

export function formatVoiceSeconds(durationMs) {
  const totalSec = Math.max(1, Math.round((Number(durationMs) || 0) / 1000));
  if (totalSec < 60) return `${totalSec}"`;
  const min = Math.floor(totalSec / 60);
  const sec = totalSec % 60;
  return `${min}'${String(sec).padStart(2, "0")}"`;
}

export function formatTimerMMSS(ms) {
  const totalSec = Math.max(0, Math.floor((Number(ms) || 0) / 1000));
  const min = Math.floor(totalSec / 60);
  const sec = totalSec % 60;
  return `${String(min).padStart(2, "0")}:${String(sec).padStart(2, "0")}`;
}

function pickSupportedAudioType() {
  if (typeof MediaRecorder === "undefined" || typeof MediaRecorder.isTypeSupported !== "function") {
    return { mime: "", ext: "webm" };
  }
  for (const cand of PREFERRED_AUDIO_TYPES) {
    try {
      if (MediaRecorder.isTypeSupported(cand.mime)) return cand;
    } catch {
      // Ignore
    }
  }
  return { mime: "", ext: "webm" };
}

function extFromMime(mime) {
  const base = String(mime || "").split(";")[0].trim().toLowerCase();
  if (base === "audio/ogg") return "ogg";
  if (base === "audio/mp4" || base === "audio/m4a" || base === "audio/x-m4a") return "m4a";
  if (base === "audio/wav" || base === "audio/x-wav") return "wav";
  if (base === "audio/mpeg" || base === "audio/mp3") return "mp3";
  return "webm";
}

export class VoiceRecorder {
  constructor() {
    this.stream = null;
    this.recorder = null;
    this.chunks = [];
    this.startedAt = 0;
    this.active = false;
    this.selectedMime = "";
    this.selectedExt = "webm";
    this._stopResolve = null;
  }

  get isSupported() {
    return Boolean(
      (window.AgentChatNative && typeof window.AgentChatNative.startVoiceRecord === "function") ||
        (navigator.mediaDevices &&
          typeof navigator.mediaDevices.getUserMedia === "function" &&
          typeof MediaRecorder !== "undefined")
    );
  }

  async start() {
    if (this.active) return;
    if (!this.isSupported) {
      throw new Error("recorder_unsupported");
    }

    const stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        echoCancellation: true,
        noiseSuppression: true,
      },
    });
    const picked = pickSupportedAudioType();
    this.stream = stream;
    this.chunks = [];
    this.selectedMime = picked.mime;
    this.selectedExt = picked.ext;

    let recorder;
    try {
      recorder = picked.mime
        ? new MediaRecorder(stream, { mimeType: picked.mime })
        : new MediaRecorder(stream);
    } catch {
      recorder = new MediaRecorder(stream);
    }
    this.recorder = recorder;
    this.active = true;
    this.startedAt = performance.now();

    recorder.ondataavailable = (ev) => {
      if (ev.data && ev.data.size > 0) {
        this.chunks.push(ev.data);
      }
    };

    recorder.start(120);
  }

  getElapsedMs() {
    if (!this.active) return 0;
    return Math.max(0, Math.round(performance.now() - this.startedAt));
  }

  async stop() {
    if (!this.active || !this.recorder) return null;
    const recorder = this.recorder;
    const elapsedMs = this.getElapsedMs();
    this.active = false;

    const blob = await new Promise((resolve) => {
      let settled = false;
      const finish = () => {
        if (settled) return;
        settled = true;
        const mime = recorder.mimeType || this.selectedMime || "audio/webm";
        resolve(new Blob(this.chunks, { type: mime }));
      };
      recorder.onstop = finish;
      recorder.onerror = finish;
      try {
        if (recorder.state !== "inactive") {
          recorder.stop();
        } else {
          finish();
        }
      } catch {
        finish();
      }
      // Guard against rare browsers never firing onstop
      setTimeout(finish, 800);
    });

    this._cleanup();
    const mimeType = (blob.type || this.selectedMime || "audio/webm").split(";")[0];
    const ext = extFromMime(mimeType || this.selectedExt);
    return {
      blob,
      mimeType,
      durationMs: elapsedMs,
      filename: `voice_${Date.now()}.${ext}`,
    };
  }

  cancel() {
    if (!this.active && !this.recorder && !this.stream) return;
    this.active = false;
    try {
      if (this.recorder && this.recorder.state !== "inactive") {
        this.recorder.onstop = null;
        this.recorder.stop();
      }
    } catch {
      // Ignore
    }
    this._cleanup();
  }

  _cleanup() {
    if (this.stream) {
      for (const track of this.stream.getTracks()) {
        try {
          track.stop();
        } catch {
          // Ignore
        }
      }
    }
    this.stream = null;
    this.recorder = null;
    this.chunks = [];
  }
}

export class VoicePlayerController {
  constructor() {
    this.currentAudio = null;
    this.currentControls = null;
  }

  stopAll() {
    if (this.currentAudio) {
      try {
        this.currentAudio.pause();
        this.currentAudio.currentTime = 0;
      } catch {
        // Ignore
      }
    }
    if (this.currentControls) {
      this.currentControls.setPlaying(false);
      this.currentControls.setProgress(0);
    }
    this.currentAudio = null;
    this.currentControls = null;
  }

  bind(audioEl, controls, fallbackDurationMs) {
    const getEffectiveDurationSec = () => {
      const native = audioEl.duration;
      if (Number.isFinite(native) && native > 0) return native;
      const fb = Number(fallbackDurationMs);
      if (Number.isFinite(fb) && fb > 0) return fb / 1000;
      return 0;
    };

    const syncProgress = () => {
      const dur = getEffectiveDurationSec();
      if (dur <= 0) {
        controls.setProgress(0);
        return;
      }
      const pct = Math.min(100, Math.max(0, (audioEl.currentTime / dur) * 100));
      controls.setProgress(pct);
    };

    audioEl.addEventListener("loadedmetadata", () => {
      if (Number.isFinite(audioEl.duration) && audioEl.duration > 0) {
        controls.setDurationLabel(formatVoiceSeconds(audioEl.duration * 1000));
      }
    });

    audioEl.addEventListener("timeupdate", syncProgress);

    audioEl.addEventListener("play", () => {
      if (this.currentAudio && this.currentAudio !== audioEl) {
        this.stopAll();
      }
      this.currentAudio = audioEl;
      this.currentControls = controls;
      controls.setPlaying(true);
    });

    audioEl.addEventListener("pause", () => {
      if (this.currentAudio === audioEl) {
        controls.setPlaying(false);
      }
    });

    audioEl.addEventListener("ended", () => {
      controls.setPlaying(false);
      controls.setProgress(0);
      if (this.currentAudio === audioEl) {
        this.currentAudio = null;
        this.currentControls = null;
      }
    });

    audioEl.addEventListener("error", () => {
      controls.setPlaying(false);
      if (typeof controls.onError === "function") controls.onError();
    });

    return {
      toggle: async () => {
        if (!audioEl.paused) {
          audioEl.pause();
          return;
        }
        if (this.currentAudio && this.currentAudio !== audioEl) {
          this.stopAll();
        }
        if (typeof controls.ensureSrc === "function") {
          await controls.ensureSrc();
        }
        await audioEl.play();
      },
      seekRatio: (ratio) => {
        const dur = getEffectiveDurationSec();
        if (dur <= 0) return;
        const clamped = Math.min(1, Math.max(0, ratio));
        try {
          audioEl.currentTime = clamped * dur;
          controls.setProgress(clamped * 100);
        } catch {
          // Some WebM streams disallow seeking before metadata loads
        }
      },
    };
  }
}
