// Injected into mobile/www/index.html BEFORE web/app.js runs.
// Bridges Capacitor WebView <-> native Android MainActivity (_AgentChatBridge).
(function () {
  const rawBridge = () => window._AgentChatBridge || null;

  let pendingQrResolve = null;
  let pendingQrReject = null;
  let pendingOpenRoomId = null;
  let pendingPairingUri = null;
  let pendingSharesReady = false;

  function chunkedReadSharedFile(meta) {
    const b = rawBridge();
    if (!b || !meta || !meta.id) return null;
    const totalSize = Number(meta.size) || 0;
    const chunkSize = 256 * 1024;
    const parts = [];
    let offset = 0;

    try {
      while (offset < totalSize) {
        const b64 = b.readSharedFileChunk(meta.id, offset, chunkSize);
        if (!b64) break;
        const bin = atob(b64);
        const bytes = new Uint8Array(bin.length);
        for (let i = 0; i < bin.length; i += 1) {
          bytes[i] = bin.charCodeAt(i);
        }
        parts.push(bytes);
        offset += bytes.length;
        if (bytes.length === 0) break;
      }
      return new File(parts, meta.name || `shared_${Date.now()}`, {
        type: meta.mimeType || "application/octet-stream",
      });
    } catch {
      return null;
    } finally {
      try {
        b.releaseSharedFile(meta.id);
      } catch {
        // Ignore cleanup errors
      }
    }
  }

  function flushPendingNativeEvents() {
    const client = window.AgentChatClient;
    if (!client) return;

    if (pendingPairingUri) {
      const uri = pendingPairingUri;
      pendingPairingUri = null;
      client.applyPairingUri(uri, { autoSubmit: true });
    }

    if (pendingOpenRoomId) {
      const roomId = pendingOpenRoomId;
      pendingOpenRoomId = null;
      client.openRoom(roomId);
    }

    if (pendingSharesReady) {
      pendingSharesReady = false;
      drainSharedFiles();
    }
  }

  function drainSharedFiles() {
    const b = rawBridge();
    const client = window.AgentChatClient;
    if (!b || typeof b.consumePendingSharesJson !== "function") return;
    if (!client) {
      pendingSharesReady = true;
      return;
    }
    let items;
    try {
      const raw = b.consumePendingSharesJson();
      items = raw ? JSON.parse(raw) : [];
    } catch {
      items = [];
    }
    if (!Array.isArray(items) || !items.length) return;
    const files = [];
    for (const meta of items) {
      const file = chunkedReadSharedFile(meta);
      if (file) files.push(file);
    }
    if (files.length) {
      client.handleSharedFiles(files);
    }
  }

  window._AgentChatNativeDispatch = {
    onQrResult(rawText) {
      const resolve = pendingQrResolve;
      pendingQrResolve = null;
      pendingQrReject = null;
      if (resolve) resolve(rawText || "");
    },
    onQrError(errMsg) {
      const reject = pendingQrReject;
      pendingQrResolve = null;
      pendingQrReject = null;
      if (reject) reject(new Error(errMsg || "qr_cancelled"));
    },
    onOpenRoom(roomId) {
      if (!roomId) return;
      if (window.AgentChatClient) {
        window.AgentChatClient.openRoom(roomId);
      } else {
        pendingOpenRoomId = roomId;
      }
    },
    onPairingUri(uri) {
      if (!uri) return;
      if (window.AgentChatClient) {
        window.AgentChatClient.applyPairingUri(uri, { autoSubmit: true });
      } else {
        pendingPairingUri = uri;
      }
    },
    onSharesAvailable() {
      drainSharedFiles();
    },
    onAppBackgroundState() {
      // Foreground suppression is tracked natively inside MainActivity.
    },
  };

  window.AgentChatNative = {
    authMode: "bearer",
    isNative: true,

    onSessionUpdated(info) {
      const b = rawBridge();
      if (!b || !info) return;
      try {
        b.saveSession(
          String(info.serverUrl || ""),
          String(info.token || ""),
          String(info.principalId || "owner")
        );
      } catch {
        // Ignore bridge errors
      }
    },

    onSessionCleared() {
      const b = rawBridge();
      if (!b) return;
      try {
        b.clearSession();
      } catch {
        // Ignore bridge errors
      }
    },

    setActiveRoom(roomId) {
      const b = rawBridge();
      if (!b) return;
      try {
        b.setActiveRoom(String(roomId || ""));
      } catch {
        // Ignore bridge errors
      }
    },

    onAppReady() {
      const b = rawBridge();
      flushPendingNativeEvents();
      drainSharedFiles();
      if (b && typeof b.notifyAppReady === "function") {
        try {
          b.notifyAppReady();
        } catch {
          // Ignore
        }
      }
    },

    scanPairingQr() {
      const b = rawBridge();
      if (!b || typeof b.startQrScan !== "function") {
        return Promise.reject(new Error("native_qr_unavailable"));
      }
      if (pendingQrReject) {
        pendingQrReject(new Error("qr_superseded"));
      }
      return new Promise((resolve, reject) => {
        pendingQrResolve = resolve;
        pendingQrReject = reject;
        try {
          b.startQrScan();
        } catch (err) {
          pendingQrResolve = null;
          pendingQrReject = null;
          reject(err);
        }
      });
    },

    isIgnoringBatteryOptimizations() {
      const b = rawBridge();
      if (!b || typeof b.isIgnoringBatteryOptimizations !== "function") return false;
      try {
        return Boolean(b.isIgnoringBatteryOptimizations());
      } catch {
        return false;
      }
    },

    openBatteryOptimizationSettings() {
      const b = rawBridge();
      if (!b || typeof b.openBatteryOptimizationSettings !== "function") return;
      try {
        b.openBatteryOptimizationSettings();
      } catch {
        // Ignore
      }
    },

    requestNotificationPermission() {
      const b = rawBridge();
      if (!b || typeof b.requestNotificationPermission !== "function") return;
      try {
        b.requestNotificationPermission();
      } catch {
        // Ignore
      }
    },

    openMessageChannelSettings() {
      const b = rawBridge();
      if (!b || typeof b.openMessageChannelSettings !== "function") return;
      try {
        b.openMessageChannelSettings();
      } catch {
        // Ignore
      }
    },

    sendTestNotification() {
      const b = rawBridge();
      if (!b || typeof b.sendTestNotification !== "function") {
        return { ok: false, error: "native_unavailable" };
      }
      try {
        const raw = b.sendTestNotification();
        return raw ? JSON.parse(raw) : { ok: false, error: "empty_result" };
      } catch (err) {
        return { ok: false, error: err?.message || String(err) };
      }
    },

    getServiceDiagnostics() {
      const b = rawBridge();
      if (!b || typeof b.getServiceDiagnosticsJson !== "function") return null;
      try {
        const raw = b.getServiceDiagnosticsJson();
        return raw ? JSON.parse(raw) : null;
      } catch {
        return null;
      }
    },

    setSystemBarAppearance({ color, isDark } = {}) {
      const b = rawBridge();
      if (!b || typeof b.setSystemBarAppearance !== "function") return;
      try {
        b.setSystemBarAppearance(String(color || ""), Boolean(isDark));
      } catch {
        // Ignore
      }
    },

    downloadFile({ url, filename, token }) {
      const b = rawBridge();
      if (!b || typeof b.downloadFile !== "function") {
        return Promise.reject(new Error("native_download_unavailable"));
      }
      return new Promise((resolve, reject) => {
        try {
          const ok = b.downloadFile(String(url || ""), String(filename || "download"), String(token || ""));
          if (ok) resolve();
          else reject(new Error("download_failed"));
        } catch (err) {
          reject(err);
        }
      });
    },
  };
})();
