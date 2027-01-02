// API & WebSocket client abstraction.
// Supports same-origin HttpOnly Cookie auth by default (browser) and
// Bearer Token auth seamlessly for M4 Capacitor Android APK.

import {
  deleteCachedMediaBlob,
  getCachedMediaBlob,
  isCacheableMediaPath,
  putCachedMediaBlob,
} from "./cache.js";

const STORAGE_KEYS = {
  serverUrl: "agentchat.server_url",
  authMode: "agentchat.auth_mode",
  bearerToken: "agentchat.bearer_token",
};

function safeStorageGet(key) {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

function safeStorageSet(key, value) {
  try {
    if (value == null || value === "") {
      window.localStorage.removeItem(key);
    } else {
      window.localStorage.setItem(key, value);
    }
  } catch {
    // Ignore storage quota/privacy failures
  }
}

export function normalizeServerUrl(raw) {
  const nativeBearer =
    typeof window !== "undefined" && window.AgentChatNative?.authMode === "bearer";
  const fallback =
    !nativeBearer &&
    typeof window !== "undefined" &&
    /^https?:$/i.test(window.location.protocol)
      ? window.location.origin
      : "";
  const input = String(raw || fallback || "").trim();
  if (!input) return "";
  try {
    const url = new URL(input);
    if (url.protocol !== "http:" && url.protocol !== "https:") return "";
    return url.origin;
  } catch {
    return "";
  }
}

export function parsePairingInput(raw) {
  const trimmed = String(raw || "").trim();
  if (!trimmed) return null;
  if (/^agentchat:\/\/pair/i.test(trimmed)) {
    try {
      const normalized = trimmed.replace(/^agentchat:\/\//i, "https://");
      const url = new URL(normalized);
      const server = url.searchParams.get("server") || "";
      const code = url.searchParams.get("code") || "";
      return {
        serverUrl: server ? normalizeServerUrl(server) : "",
        code: code.trim(),
      };
    } catch {
      return null;
    }
  }
  return { serverUrl: "", code: trimmed };
}

export function generateClientMsgId() {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return `cmsg_${crypto.randomUUID()}`;
  }
  return `cmsg_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 12)}`;
}

export function isSameOriginUrl(serverUrl) {
  if (!serverUrl) return true;
  if (typeof window === "undefined") return false;
  try {
    return new URL(serverUrl).origin === window.location.origin;
  } catch {
    return false;
  }
}

function detectInitialAuthMode(serverUrl) {
  const native = typeof window !== "undefined" ? window.AgentChatNative : null;
  if (native && native.authMode === "bearer") return "bearer";
  const stored = safeStorageGet(STORAGE_KEYS.authMode);
  if (stored === "bearer" || stored === "cookie") {
    if (stored === "bearer" && safeStorageGet(STORAGE_KEYS.bearerToken)) return "bearer";
    if (stored === "cookie" && isSameOriginUrl(serverUrl)) return "cookie";
  }
  if (!isSameOriginUrl(serverUrl)) return "bearer";
  return "cookie";
}

export class ApiError extends Error {
  constructor(status, code, payload = null) {
    super(code || `HTTP ${status}`);
    this.name = "ApiError";
    this.status = status;
    this.code = code || `http_${status}`;
    this.payload = payload;
  }
}

export class AgentChatClient {
  constructor() {
    const nativeBearer =
      typeof window !== "undefined" && window.AgentChatNative?.authMode === "bearer";
    const defaultOrigin =
      !nativeBearer &&
      typeof window !== "undefined" &&
      /^https?:$/i.test(window.location.protocol)
        ? window.location.origin
        : "";
    const storedServer = safeStorageGet(STORAGE_KEYS.serverUrl);
    const initialServer = storedServer || defaultOrigin;
    this.serverUrl = initialServer ? normalizeServerUrl(initialServer) : "";
    this.authMode = detectInitialAuthMode(this.serverUrl);
    this.bearerToken = safeStorageGet(STORAGE_KEYS.bearerToken) || "";
    this._blobCache = new Map(); // path -> objectUrl
    this._blobInflight = new Map();
    this.onUnauthorized = null;
  }

  configure({ serverUrl, authMode, bearerToken } = {}) {
    if (serverUrl !== undefined) {
      const next = normalizeServerUrl(serverUrl);
      if (next && next !== this.serverUrl) {
        this.clearBlobCache();
      }
      this.serverUrl = next;
      safeStorageSet(STORAGE_KEYS.serverUrl, this.serverUrl);
    }
    if (authMode === "bearer" || authMode === "cookie") {
      this.authMode = authMode;
      safeStorageSet(STORAGE_KEYS.authMode, authMode);
    }
    if (bearerToken !== undefined) {
      this.bearerToken = String(bearerToken || "");
      safeStorageSet(STORAGE_KEYS.bearerToken, this.bearerToken);
      this.clearBlobCache();
    }
  }

  setServerUrl(url) {
    const normalized = normalizeServerUrl(url);
    if (!normalized) return false;
    const sameOrigin = isSameOriginUrl(normalized);
    this.configure({
      serverUrl: normalized,
      authMode: sameOrigin && !(window.AgentChatNative?.authMode === "bearer") ? "cookie" : "bearer",
    });
    return true;
  }

  clearAuth() {
    this.bearerToken = "";
    safeStorageSet(STORAGE_KEYS.bearerToken, "");
    this.clearBlobCache();
  }

  get useCookie() {
    return this.authMode === "cookie" && isSameOriginUrl(this.serverUrl);
  }

  buildUrl(path) {
    if (/^https?:\/\//i.test(path)) return path;
    const cleanPath = path.startsWith("/") ? path : `/${path}`;
    if (this.useCookie) return cleanPath;
    return `${this.serverUrl}${cleanPath}`;
  }

  buildWsUrl() {
    const base = this.useCookie ? window.location.origin : this.serverUrl;
    const url = new URL("/ws", base);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    return url.toString();
  }

  _authHeaders(extra = {}) {
    const headers = { ...extra };
    if (!this.useCookie && this.bearerToken) {
      headers.Authorization = `Bearer ${this.bearerToken}`;
    }
    return headers;
  }

  async request(
    method,
    path,
    { json = undefined, body = undefined, headers = {}, skipAuthRedirect = false, timeoutMs = 0 } = {}
  ) {
    if (!this.useCookie && !this.serverUrl) {
      throw new ApiError(400, "server_url_required");
    }
    const reqHeaders = this._authHeaders(headers);
    let reqBody = body;
    if (json !== undefined) {
      reqHeaders["Content-Type"] = "application/json";
      reqBody = JSON.stringify(json);
    }

    const controller = timeoutMs > 0 && typeof AbortController !== "undefined" ? new AbortController() : null;
    const timerId = controller
      ? setTimeout(() => {
          controller.abort();
        }, timeoutMs)
      : null;

    let res;
    try {
      res = await fetch(this.buildUrl(path), {
        method,
        headers: reqHeaders,
        body: reqBody,
        credentials: this.useCookie ? "same-origin" : "omit",
        signal: controller ? controller.signal : undefined,
      });
    } catch (err) {
      if (err && err.name === "AbortError") {
        throw new ApiError(0, "request_timeout");
      }
      throw err;
    } finally {
      if (timerId !== null) clearTimeout(timerId);
    }

    const contentType = res.headers.get("Content-Type") || "";
    let payload = null;
    if (contentType.includes("application/json")) {
      try {
        payload = await res.json();
      } catch {
        payload = null;
      }
    } else if (!res.ok) {
      try {
        payload = { message: await res.text() };
      } catch {
        payload = null;
      }
    }

    if (!res.ok) {
      const code = (payload && (payload.error || payload.message)) || `http_${res.status}`;
      if (res.status === 401 && !skipAuthRedirect && typeof this.onUnauthorized === "function") {
        this.onUnauthorized(code);
      }
      throw new ApiError(res.status, code, payload);
    }
    return payload;
  }

  // Public & auth
  health({ timeoutMs = 0 } = {}) {
    return this.request("GET", "/api/health", { skipAuthRedirect: true, timeoutMs });
  }

  async pair({ serverUrl, code, deviceName }) {
    const normalized = normalizeServerUrl(serverUrl);
    if (!normalized) {
      throw new ApiError(400, "invalid_server_url");
    }
    const nativeBearer = window.AgentChatNative?.authMode === "bearer";
    const sameOrigin = isSameOriginUrl(normalized);
    const shouldUseCookie = sameOrigin && !nativeBearer;

    this.configure({
      serverUrl: normalized,
      authMode: shouldUseCookie ? "cookie" : "bearer",
    });

    const res = await fetch(`${shouldUseCookie ? "" : normalized}/api/auth/pair`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: shouldUseCookie ? "same-origin" : "omit",
      body: JSON.stringify({
        code,
        device_name: deviceName,
        set_cookie: shouldUseCookie,
      }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new ApiError(res.status, data.error || `http_${res.status}`, data);
    }
    if (!shouldUseCookie && data.token) {
      this.configure({ bearerToken: data.token });
    } else {
      // Clear any stale bearer token when operating purely via HttpOnly cookie.
      this.configure({ bearerToken: "" });
    }
    return data;
  }

  async logout() {
    try {
      await this.request("POST", "/api/auth/logout", { skipAuthRedirect: true });
    } finally {
      this.clearAuth();
    }
  }

  me({ timeoutMs = 0 } = {}) {
    return this.request("GET", "/api/me", { skipAuthRedirect: true, timeoutMs });
  }

  // Devices & pairing codes
  listDevices() {
    return this.request("GET", "/api/devices");
  }

  revokeDevice(deviceId) {
    return this.request("DELETE", `/api/devices/${encodeURIComponent(deviceId)}`);
  }

  createPairingCode({ ttlSeconds = 300, serverUrl } = {}) {
    return this.request("POST", "/api/pairing-codes", {
      json: {
        ttl_seconds: ttlSeconds,
        server_url: serverUrl || this.serverUrl,
      },
    });
  }

  // Rooms & messages
  listPrincipals() {
    return this.request("GET", "/api/principals");
  }

  createPrincipal({ id, displayName, avatarEmoji = null, description = null, role = "agent", meta = null } = {}) {
    const body = { id, display_name: displayName, role };
    if (avatarEmoji) body.avatar_emoji = avatarEmoji;
    if (description) body.description = description;
    if (meta && typeof meta === "object") body.meta = meta;
    return this.request("POST", "/api/principals", { json: body });
  }

  updatePrincipal(id, updates = {}) {
    return this.request("PATCH", `/api/principals/${encodeURIComponent(id)}`, { json: updates });
  }

  deletePrincipal(id) {
    return this.request("DELETE", `/api/principals/${encodeURIComponent(id)}`);
  }

  rotatePrincipalToken(id) {
    return this.request("POST", `/api/principals/${encodeURIComponent(id)}/rotate-token`, { json: {} });
  }

  triggerMessageAction(roomId, msgId, actionId) {
    return this.request(
      "POST",
      `/api/rooms/${encodeURIComponent(roomId)}/messages/${encodeURIComponent(msgId)}/action`,
      { json: { action_id: actionId } }
    );
  }

  listRooms({ timeoutMs = 0 } = {}) {
    return this.request("GET", "/api/rooms", { timeoutMs });
  }

  createGroupRoom({ name, memberIds = [], triggerMode = "mention_only", maxBotHops = 5 } = {}) {
    return this.request("POST", "/api/rooms", {
      json: {
        kind: "group",
        name,
        member_ids: memberIds,
        trigger_mode: triggerMode,
        max_bot_hops: Number(maxBotHops) || 5,
      },
    });
  }

  updateRoom(roomId, updates = {}) {
    return this.request("PATCH", `/api/rooms/${encodeURIComponent(roomId)}`, { json: updates });
  }

  addRoomMember(roomId, principalId) {
    return this.request("POST", `/api/rooms/${encodeURIComponent(roomId)}/members`, {
      json: { principal_id: principalId },
    });
  }

  removeRoomMember(roomId, principalId) {
    return this.request(
      "DELETE",
      `/api/rooms/${encodeURIComponent(roomId)}/members/${encodeURIComponent(principalId)}`
    );
  }

  listMessages(roomId, { beforeSeq, afterSeq, limit = 50, timeoutMs = 0 } = {}) {
    const params = new URLSearchParams();
    if (beforeSeq != null) params.set("before_seq", String(beforeSeq));
    if (afterSeq != null) params.set("after_seq", String(afterSeq));
    if (limit != null) params.set("limit", String(limit));
    const qs = params.toString();
    return this.request("GET", `/api/rooms/${encodeURIComponent(roomId)}/messages${qs ? `?${qs}` : ""}`, {
      timeoutMs,
    });
  }

  sendMessage(roomId, { parts, replyToId = null, clientMsgId = null, timeoutMs = 15000 } = {}) {
    const body = {
      parts,
      client_msg_id: clientMsgId || generateClientMsgId(),
    };
    if (replyToId) body.reply_to_id = replyToId;
    return this.request("POST", `/api/rooms/${encodeURIComponent(roomId)}/messages`, {
      json: body,
      timeoutMs,
    });
  }

  markRead(roomId, lastReadSeq) {
    return this.request("POST", `/api/rooms/${encodeURIComponent(roomId)}/read`, {
      json: { last_read_seq: lastReadSeq },
    });
  }

  searchMessages(roomId, query, { limit = 30 } = {}) {
    const params = new URLSearchParams();
    params.set("q", String(query || ""));
    if (limit != null) params.set("limit", String(limit));
    return this.request("GET", `/api/rooms/${encodeURIComponent(roomId)}/search?${params.toString()}`);
  }

  retractMessage(roomId, messageId) {
    return this.request(
      "POST",
      `/api/rooms/${encodeURIComponent(roomId)}/messages/${encodeURIComponent(messageId)}/retract`
    );
  }

  toggleReaction(roomId, messageId, emoji, { action = "toggle" } = {}) {
    return this.request(
      "POST",
      `/api/rooms/${encodeURIComponent(roomId)}/messages/${encodeURIComponent(messageId)}/reactions`,
      { json: { emoji, action } }
    );
  }

  poke(roomId, { targetId = null, wakeAgent = false } = {}) {
    const body = { wake_agent: Boolean(wakeAgent) };
    if (targetId) body.target_id = String(targetId);
    return this.request("POST", `/api/rooms/${encodeURIComponent(roomId)}/poke`, {
      json: body,
    });
  }

  async fetchTextAsset(path, { maxBytes = 1024 * 1024, timeoutMs = 15000 } = {}) {
    const serverOrigin = this.serverUrl || (typeof window !== "undefined" ? window.location.origin : "");
    if (isCacheableMediaPath(path)) {
      const cachedBlob = await getCachedMediaBlob(serverOrigin, path);
      if (cachedBlob) {
        if (cachedBlob.size > maxBytes) {
          throw new ApiError(413, "preview_too_large", { size: cachedBlob.size, maxBytes });
        }
        const buf = await cachedBlob.arrayBuffer();
        return new TextDecoder("utf-8", { fatal: false }).decode(buf);
      }
    }
    const controller = timeoutMs > 0 && typeof AbortController !== "undefined" ? new AbortController() : null;
    const timerId = controller ? setTimeout(() => controller.abort(), timeoutMs) : null;
    let res;
    try {
      res = await fetch(this.buildUrl(path), {
        headers: this._authHeaders(),
        credentials: this.useCookie ? "same-origin" : "omit",
        signal: controller ? controller.signal : undefined,
      });
    } catch (err) {
      if (err && err.name === "AbortError") throw new ApiError(0, "request_timeout");
      throw err;
    } finally {
      if (timerId !== null) clearTimeout(timerId);
    }
    if (!res.ok) throw new ApiError(res.status, `media_${res.status}`);
    const contentLen = Number(res.headers.get("Content-Length") || 0);
    if (contentLen > maxBytes) {
      throw new ApiError(413, "preview_too_large", { size: contentLen, maxBytes });
    }
    const blob = await res.blob();
    if (blob.size > maxBytes) {
      throw new ApiError(413, "preview_too_large", { size: blob.size, maxBytes });
    }
    if (isCacheableMediaPath(path) && res.status === 200) {
      putCachedMediaBlob(serverOrigin, path, blob);
    }
    const buf = await blob.arrayBuffer();
    return new TextDecoder("utf-8", { fatal: false }).decode(buf);
  }

  listReminders({ roomId = null, status = "pending" } = {}) {
    const params = new URLSearchParams();
    if (roomId) params.set("room_id", String(roomId));
    if (status) params.set("status", String(status));
    return this.request("GET", `/api/reminders?${params.toString()}`);
  }

  createReminder({ roomId, text, triggerAtMs, delaySeconds, notifyAgent = false, targetAgentIds = null } = {}) {
    const body = { room_id: roomId, text, notify_agent: Boolean(notifyAgent) };
    if (notifyAgent && Array.isArray(targetAgentIds) && targetAgentIds.length > 0) {
      body.target_agent_ids = targetAgentIds;
    }
    if (triggerAtMs != null) body.trigger_at_ms = triggerAtMs;
    else if (delaySeconds != null) body.delay_seconds = delaySeconds;
    return this.request("POST", "/api/reminders", { json: body });
  }

  cancelReminder(reminderId) {
    return this.request("DELETE", `/api/reminders/${encodeURIComponent(reminderId)}`);
  }

  listJobs({ state = "active", limit = 20 } = {}) {
    const params = new URLSearchParams();
    if (state) params.set("state", String(state));
    if (limit != null) params.set("limit", String(limit));
    return this.request("GET", `/api/jobs?${params.toString()}`);
  }

  cancelJob(jobId) {
    return this.request("POST", `/api/jobs/${encodeURIComponent(jobId)}/cancel`);
  }

  getJobTail(jobId, { lines = 20 } = {}) {
    const params = new URLSearchParams({ lines: String(lines) });
    return this.request("GET", `/api/jobs/${encodeURIComponent(jobId)}/tail?${params.toString()}`);
  }

  // Bookmarks
  listBookmarks({ category = "all", limit = 100 } = {}) {
    const params = new URLSearchParams({ category: String(category || "all"), limit: String(limit) });
    return this.request("GET", `/api/bookmarks?${params.toString()}`);
  }

  addBookmark(roomId, messageId) {
    return this.request("POST", "/api/bookmarks", {
      json: { room_id: roomId, message_id: messageId },
    });
  }

  removeBookmark(idOrMessageId) {
    return this.request("DELETE", `/api/bookmarks/${encodeURIComponent(idOrMessageId)}`);
  }

  // Runtime DND / quiet hours / temporary mute
  getDndSettings() {
    return this.request("GET", "/api/settings/dnd");
  }

  updateDndSettings(updates = {}) {
    return this.request("PATCH", "/api/settings/dnd", { json: updates });
  }

  // Storage health, online backup & room export (owner)
  getStorageHealth() {
    return this.request("GET", "/api/admin/health-storage");
  }

  createBackup() {
    return this.request("POST", "/api/admin/backup");
  }

  exportRoomHistory(roomId, format = "markdown", fallbackName = "chat-export", options = {}) {
    const ext = format === "json" ? "json" : "md";
    const path = `/api/rooms/${encodeURIComponent(roomId)}/export?format=${encodeURIComponent(format)}`;
    return this.downloadFile(path, `${fallbackName}.${ext}`, options);
  }

  // Assets
  uploadAsset(blob, filename, { width, height, durationMs } = {}) {
    const form = new FormData();
    form.append("file", blob, filename || "upload.bin");
    if (width != null && Number.isFinite(width)) form.append("width", String(Math.round(width)));
    if (height != null && Number.isFinite(height)) form.append("height", String(Math.round(height)));
    if (durationMs != null && Number.isFinite(durationMs)) {
      form.append("duration_ms", String(Math.max(0, Math.round(durationMs))));
    }
    return this.request("POST", "/api/assets", { body: form });
  }

  assetPath(assetId) {
    return `/api/assets/${encodeURIComponent(assetId)}`;
  }

  // Stickers
  listStickers() {
    return this.request("GET", "/api/stickers");
  }

  // Wave 3: Moments feed & Weekly stats
  listMoments({ limit = 30, beforeTs = null } = {}) {
    const params = new URLSearchParams();
    params.set("limit", String(limit));
    if (beforeTs != null) params.set("before_ts", String(beforeTs));
    return this.request("GET", `/api/moments?${params.toString()}`);
  }

  createMoment({ text = "", imageAssetIds = [] } = {}) {
    return this.request("POST", "/api/moments", {
      json: { text, image_asset_ids: imageAssetIds },
    });
  }

  deleteMoment(momentId) {
    return this.request("DELETE", `/api/moments/${encodeURIComponent(momentId)}`);
  }

  toggleMomentLike(momentId) {
    return this.request("POST", `/api/moments/${encodeURIComponent(momentId)}/like`, { json: {} });
  }

  addMomentComment(momentId, text) {
    return this.request("POST", `/api/moments/${encodeURIComponent(momentId)}/comments`, {
      json: { text },
    });
  }

  getWeeklyStats({ days = 7 } = {}) {
    return this.request("GET", `/api/stats/weekly?days=${encodeURIComponent(days)}`);
  }

  // External theme CSS discovery (optional, read-only)
  listThemes({ timeoutMs = 5000 } = {}) {
    return this.request("GET", "/api/themes", { skipAuthRedirect: true, timeoutMs });
  }

  invalidateMediaPath(path) {
    const existing = this._blobCache.get(path);
    if (existing) {
      try {
        URL.revokeObjectURL(existing);
      } catch {
        // Ignore
      }
      this._blobCache.delete(path);
    }
    this._blobInflight.delete(path);
    const serverOrigin = this.serverUrl || (typeof window !== "undefined" ? window.location.origin : "");
    deleteCachedMediaBlob(serverOrigin, path);
  }

  stickerPath(pack, file) {
    const encodedPack = encodeURIComponent(pack);
    const encodedFile = String(file || "")
      .split("/")
      .map((seg) => encodeURIComponent(seg))
      .join("/");
    return `/api/stickers/${encodedPack}/${encodedFile}`;
  }

  // Cache-first media resolver: checks in-memory objectURL -> disk Cache Storage -> network.
  // Works uniformly for both Cookie mode and Bearer mode (M4 APK) so offline browsing shows cached media.
  async resolveMediaUrl(path) {
    const cacheable = isCacheableMediaPath(path);
    if (!cacheable && this.useCookie) return this.buildUrl(path);
    if (this._blobCache.has(path)) return this._blobCache.get(path);
    if (this._blobInflight.has(path)) return this._blobInflight.get(path);

    const serverOrigin = this.serverUrl || (typeof window !== "undefined" ? window.location.origin : "");

    const promise = (async () => {
      try {
        if (cacheable) {
          const cachedBlob = await getCachedMediaBlob(serverOrigin, path);
          if (cachedBlob) {
            const cachedUrl = URL.createObjectURL(cachedBlob);
            this._blobCache.set(path, cachedUrl);
            return cachedUrl;
          }
        }
        const res = await fetch(this.buildUrl(path), {
          headers: this._authHeaders(),
          credentials: this.useCookie ? "same-origin" : "omit",
        });
        if (!res.ok) throw new ApiError(res.status, `media_${res.status}`);
        const blob = await res.blob();
        if (cacheable && res.status === 200) {
          putCachedMediaBlob(serverOrigin, path, blob);
        }
        const url = URL.createObjectURL(blob);
        this._blobCache.set(path, url);
        return url;
      } finally {
        this._blobInflight.delete(path);
      }
    })();

    this._blobInflight.set(path, promise);
    return promise;
  }

  async downloadFile(path, filename, { onProgress } = {}) {
    const safeName = filename || "download";
    const native = typeof window !== "undefined" ? window.AgentChatNative : null;
    if (!this.useCookie && native && typeof native.downloadFile === "function") {
      const result = await native.downloadFile({
        url: this.buildUrl(path),
        filename: safeName,
        token: this.bearerToken,
        onProgress,
      });
      return result || { state: "done", savedName: safeName, via: "native" };
    }
    if (this.useCookie) {
      if (typeof onProgress === "function") {
        onProgress({ state: "started", loaded: 0, total: -1, percent: null });
      }
      const a = document.createElement("a");
      a.href = this.buildUrl(path);
      a.download = safeName;
      document.body.appendChild(a);
      a.click();
      a.remove();
      return { state: "queued", savedName: safeName, via: "browser" };
    }
    if (typeof onProgress === "function") {
      onProgress({ state: "started", loaded: 0, total: -1, percent: null });
    }
    const blobUrl = await this.resolveMediaUrl(path);
    const a = document.createElement("a");
    a.href = blobUrl;
    a.download = safeName;
    document.body.appendChild(a);
    a.click();
    a.remove();
    return { state: "queued", savedName: safeName, via: "blob" };
  }

  clearBlobCache() {
    for (const url of this._blobCache.values()) {
      try {
        URL.revokeObjectURL(url);
      } catch {
        // Ignore
      }
    }
    this._blobCache.clear();
    this._blobInflight.clear();
  }
}

export class WsClient {
  constructor(apiClient, { onEvent, onStateChange } = {}) {
    this.api = apiClient;
    this.onEvent = onEvent || (() => {});
    this.onStateChange = onStateChange || (() => {});
    this.ws = null;
    this.connected = false;
    this._stopped = true;
    this._retryTimer = null;
    this._pingTimer = null;
    this._backoffMs = 1000;
  }

  start() {
    this._stopped = false;
    this._clearTimers();
    this._connect();
  }

  stop() {
    this._stopped = true;
    this._clearTimers();
    if (this.ws) {
      try {
        this.ws.onclose = null;
        this.ws.close(1000, "client_stop");
      } catch {
        // Ignore
      }
      this.ws = null;
    }
    this._setConnected(false);
  }

  _setConnected(next) {
    if (this.connected !== next) {
      this.connected = next;
      this.onStateChange(next);
    }
  }

  _clearTimers() {
    if (this._retryTimer) {
      clearTimeout(this._retryTimer);
      this._retryTimer = null;
    }
    if (this._pingTimer) {
      clearInterval(this._pingTimer);
      this._pingTimer = null;
    }
  }

  _connect() {
    if (this._stopped) return;
    let url;
    try {
      url = this.api.buildWsUrl();
    } catch {
      this._scheduleReconnect();
      return;
    }

    let ws;
    try {
      ws = new WebSocket(url);
    } catch {
      this._scheduleReconnect();
      return;
    }
    this.ws = ws;

    ws.onopen = () => {
      if (this._stopped || ws !== this.ws) return;
      // In Bearer mode, authenticate via first frame (never URL query).
      if (!this.api.useCookie && this.api.bearerToken) {
        this.send({ type: "auth", token: this.api.bearerToken });
      }
      this._backoffMs = 1000;
      this._startPing();
    };

    ws.onmessage = (ev) => {
      if (this._stopped || ws !== this.ws) return;
      let data;
      try {
        data = JSON.parse(ev.data);
      } catch {
        return;
      }
      if (!data || typeof data !== "object") return;
      if (data.type === "ready") {
        this._setConnected(true);
      }
      this.onEvent(data);
    };

    ws.onerror = () => {
      // Close event handles reconnect
    };

    ws.onclose = (ev) => {
      if (ws !== this.ws) return;
      this.ws = null;
      this._clearTimers();
      this._setConnected(false);
      if (this._stopped) return;
      if (ev.code === 4001) {
        if (typeof this.api.onUnauthorized === "function") {
          this.api.onUnauthorized(ev.reason || "ws_unauthorized");
        }
        return;
      }
      this._scheduleReconnect();
    };
  }

  _startPing() {
    if (this._pingTimer) clearInterval(this._pingTimer);
    this._pingTimer = setInterval(() => {
      this.send({ type: "ping", ts: Date.now() });
    }, 25000);
  }

  _scheduleReconnect() {
    if (this._stopped || this._retryTimer) return;
    const delay = Math.min(this._backoffMs, 15000);
    this._backoffMs = Math.min(this._backoffMs * 1.8, 15000);
    this._retryTimer = setTimeout(() => {
      this._retryTimer = null;
      this._connect();
    }, delay);
  }

  send(payload) {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return false;
    try {
      this.ws.send(JSON.stringify(payload));
      return true;
    } catch {
      return false;
    }
  }

  sendTyping(roomId, active) {
    return this.send({ type: "typing", room_id: roomId, active: Boolean(active) });
  }

  sendSync(roomId, afterSeq) {
    return this.send({ type: "sync", room_id: roomId, after_seq: Math.max(0, Number(afterSeq) || 0) });
  }
}

export function formatAuthError(code) {
  switch (code) {
    case "invalid_code":
      return "配对码无效，请检查是否输入正确";
    case "code_expired":
    case "expired_code":
      return "配对码已过期，请在电脑端重新生成";
    case "code_used":
    case "code_already_used":
      return "配对码已被使用，请重新生成";
    case "code_required":
      return "请输入配对码";
    case "invalid_server_url":
      return "服务器地址格式不正确（需以 http:// 或 https:// 开头）";
    case "origin_forbidden":
    case "origin_required":
      return "Origin 校验失败，请通过同源地址或配置 allowed_origins 访问";
    default:
      return `配对失败：${code}`;
  }
}
