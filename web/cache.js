// Local persistence layer for offline browsing, Outbox queue, and LRU media cache.
// - IndexedDB (`agentchat_cache_v1`): me, rooms, messages (recent per room), stickers, health, outbox, media_meta.
// - Cache Storage (`agentchat-media-v1`): token-free normalized keys for sticker/asset Blobs with 200 MB LRU cap.

const DB_NAME = "agentchat_cache_v1";
const DB_VERSION = 1;
const MEDIA_CACHE_NAME = "agentchat-media-v1";
export const MAX_MEDIA_CACHE_BYTES = 200 * 1024 * 1024; // 200 MB
const EVICT_TARGET_BYTES = 170 * 1024 * 1024; // Evict down to ~85% when cap exceeded
const MAX_SINGLE_CACHED_BYTES = 25 * 1024 * 1024; // Skip caching single files > 25 MB
export const DEFAULT_MAX_MESSAGES_PER_ROOM = 100;

const STORES = {
  meta: "meta",
  messages: "messages",
  outbox: "outbox",
  mediaMeta: "media_meta",
};

let dbPromise = null;
let evictRunning = false;

function hasIndexedDb() {
  return typeof indexedDB !== "undefined" && indexedDB !== null;
}

function hasCacheStorage() {
  return typeof caches !== "undefined" && caches !== null && typeof caches.open === "function";
}

function openDb() {
  if (!hasIndexedDb()) return Promise.resolve(null);
  if (dbPromise) return dbPromise;

  dbPromise = new Promise((resolve) => {
    let settled = false;
    const finish = (val) => {
      if (!settled) {
        settled = true;
        resolve(val);
      }
    };

    try {
      const req = indexedDB.open(DB_NAME, DB_VERSION);
      req.onupgradeneeded = (ev) => {
        const db = ev.target.result;
        if (!db.objectStoreNames.contains(STORES.meta)) {
          db.createObjectStore(STORES.meta, { keyPath: "key" });
        }
        if (!db.objectStoreNames.contains(STORES.messages)) {
          const msgStore = db.createObjectStore(STORES.messages, { keyPath: "pk" });
          msgStore.createIndex("by_room", "room_id", { unique: false });
          msgStore.createIndex("by_room_seq", ["room_id", "seq"], { unique: false });
        }
        if (!db.objectStoreNames.contains(STORES.outbox)) {
          const outboxStore = db.createObjectStore(STORES.outbox, { keyPath: "client_msg_id" });
          outboxStore.createIndex("by_room", "room_id", { unique: false });
          outboxStore.createIndex("by_created_at", "created_at", { unique: false });
        }
        if (!db.objectStoreNames.contains(STORES.mediaMeta)) {
          const mediaStore = db.createObjectStore(STORES.mediaMeta, { keyPath: "key" });
          mediaStore.createIndex("by_last_access", "last_access", { unique: false });
        }
      };
      req.onsuccess = () => {
        const db = req.result;
        db.onversionchange = () => {
          db.close();
          dbPromise = null;
        };
        finish(db);
      };
      req.onerror = () => {
        dbPromise = null;
        finish(null);
      };
      req.onblocked = () => {
        finish(null);
      };
    } catch {
      dbPromise = null;
      finish(null);
    }
  });

  return dbPromise;
}

function reqToPromise(req) {
  return new Promise((resolve, reject) => {
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

function txDone(tx) {
  return new Promise((resolve, reject) => {
    tx.oncomplete = () => resolve();
    tx.onabort = () => reject(tx.error || new Error("idb_tx_aborted"));
    tx.onerror = () => reject(tx.error || new Error("idb_tx_error"));
  });
}

// ---------------------------------------------------------------------------
// Meta store (me, rooms, stickers, health)
// ---------------------------------------------------------------------------

export async function setMeta(key, data) {
  const db = await openDb();
  if (!db) return false;
  try {
    const tx = db.transaction(STORES.meta, "readwrite");
    tx.objectStore(STORES.meta).put({ key, data, updated_at: Date.now() });
    await txDone(tx);
    return true;
  } catch {
    return false;
  }
}

export async function getMeta(key) {
  const db = await openDb();
  if (!db) return null;
  try {
    const tx = db.transaction(STORES.meta, "readonly");
    const row = await reqToPromise(tx.objectStore(STORES.meta).get(key));
    return row ? row.data : null;
  } catch {
    return null;
  }
}

export async function loadBootCache() {
  const [me, rooms, stickers, health] = await Promise.all([
    getMeta("me"),
    getMeta("rooms"),
    getMeta("stickers"),
    getMeta("health"),
  ]);
  return { me, rooms, stickers, health };
}

// ---------------------------------------------------------------------------
// Messages store (recent N confirmed messages per room)
// ---------------------------------------------------------------------------

function makeMsgPk(roomId, msgId) {
  return `${roomId}::${msgId}`;
}

function isPersistableMessage(msg) {
  return Boolean(
    msg &&
      typeof msg === "object" &&
      msg.id &&
      !msg._optimistic &&
      Number.isFinite(Number(msg.seq)) &&
      Number(msg.seq) > 0
  );
}

export async function getRoomMessages(roomId, { limit = DEFAULT_MAX_MESSAGES_PER_ROOM } = {}) {
  const db = await openDb();
  if (!db || !roomId) return [];
  try {
    const tx = db.transaction(STORES.messages, "readonly");
    const idx = tx.objectStore(STORES.messages).index("by_room");
    const rows = await reqToPromise(idx.getAll(roomId));
    const list = (rows || [])
      .map((r) => r.message)
      .filter((m) => m && m.id)
      .sort((a, b) => (Number(a.seq) || 0) - (Number(b.seq) || 0));
    if (limit > 0 && list.length > limit) {
      return list.slice(list.length - limit);
    }
    return list;
  } catch {
    return [];
  }
}

export async function saveRoomMessages(
  roomId,
  messages,
  { maxPerRoom = DEFAULT_MAX_MESSAGES_PER_ROOM } = {}
) {
  const db = await openDb();
  if (!db || !roomId || !Array.isArray(messages) || !messages.length) return false;

  const valid = messages.filter(isPersistableMessage);
  if (!valid.length) return false;

  try {
    const tx = db.transaction(STORES.messages, "readwrite");
    const store = tx.objectStore(STORES.messages);
    for (const msg of valid) {
      store.put({
        pk: makeMsgPk(roomId, msg.id),
        room_id: roomId,
        seq: Number(msg.seq) || 0,
        message: msg,
      });
    }

    // Prune older rows beyond maxPerRoom inside the same transaction.
    if (maxPerRoom > 0) {
      const idx = store.index("by_room");
      const existing = await reqToPromise(idx.getAll(roomId));
      if (existing.length > maxPerRoom) {
        existing.sort((a, b) => (Number(a.seq) || 0) - (Number(b.seq) || 0));
        const removeCount = existing.length - maxPerRoom;
        for (let i = 0; i < removeCount; i += 1) {
          store.delete(existing[i].pk);
        }
      }
    }

    await txDone(tx);
    return true;
  } catch {
    return false;
  }
}

export async function upsertCachedMessage(roomId, message, opts) {
  if (!isPersistableMessage(message)) return false;
  return saveRoomMessages(roomId, [message], opts);
}

// ---------------------------------------------------------------------------
// Outbox store (pending & failed optimistic sends)
// ---------------------------------------------------------------------------

export async function listOutbox(roomId = null) {
  const db = await openDb();
  if (!db) return [];
  try {
    const tx = db.transaction(STORES.outbox, "readonly");
    const store = tx.objectStore(STORES.outbox);
    const rows = roomId
      ? await reqToPromise(store.index("by_room").getAll(roomId))
      : await reqToPromise(store.getAll());
    return (rows || []).sort((a, b) => (Number(a.created_at) || 0) - (Number(b.created_at) || 0));
  } catch {
    return [];
  }
}

export async function putOutboxItem(item) {
  const db = await openDb();
  if (!db || !item || !item.client_msg_id) return false;
  try {
    const tx = db.transaction(STORES.outbox, "readwrite");
    tx.objectStore(STORES.outbox).put(item);
    await txDone(tx);
    return true;
  } catch {
    return false;
  }
}

export async function deleteOutboxItem(clientMsgId) {
  const db = await openDb();
  if (!db || !clientMsgId) return false;
  try {
    const tx = db.transaction(STORES.outbox, "readwrite");
    tx.objectStore(STORES.outbox).delete(clientMsgId);
    await txDone(tx);
    return true;
  } catch {
    return false;
  }
}

// ---------------------------------------------------------------------------
// Media Cache Storage (token-free normalized keys + LRU eviction)
// ---------------------------------------------------------------------------

export function buildMediaCacheKey(serverUrl, rawPath) {
  const cleanPath = String(rawPath || "").split("?")[0];
  const normalizedPath = cleanPath.startsWith("/") ? cleanPath : `/${cleanPath}`;
  let originTag = "same-origin";
  if (serverUrl) {
    try {
      originTag = encodeURIComponent(new URL(serverUrl).origin);
    } catch {
      originTag = encodeURIComponent(String(serverUrl));
    }
  } else if (typeof window !== "undefined" && /^https?:$/i.test(window.location.protocol)) {
    originTag = encodeURIComponent(window.location.origin);
  }
  const base =
    typeof window !== "undefined" && /^https?:$/i.test(window.location.protocol)
      ? window.location.origin
      : "http://agentchat.local";
  return `${base}/__agentchat_media__/${originTag}${normalizedPath}`;
}

export function isCacheableMediaPath(rawPath) {
  const clean = String(rawPath || "").split("?")[0];
  return clean.startsWith("/api/assets/") || clean.startsWith("/api/stickers/");
}

async function putMediaMeta(entry) {
  const db = await openDb();
  if (!db) return;
  try {
    const tx = db.transaction(STORES.mediaMeta, "readwrite");
    tx.objectStore(STORES.mediaMeta).put(entry);
    await txDone(tx);
  } catch {
    // Non-fatal
  }
}

async function touchMediaMeta(key) {
  const db = await openDb();
  if (!db) return;
  try {
    const tx = db.transaction(STORES.mediaMeta, "readwrite");
    const store = tx.objectStore(STORES.mediaMeta);
    const existing = await reqToPromise(store.get(key));
    if (existing) {
      existing.last_access = Date.now();
      store.put(existing);
    }
    await txDone(tx);
  } catch {
    // Non-fatal
  }
}

export async function getCachedMediaBlob(serverUrl, rawPath) {
  if (!hasCacheStorage() || !isCacheableMediaPath(rawPath)) return null;
  const key = buildMediaCacheKey(serverUrl, rawPath);
  try {
    const cache = await caches.open(MEDIA_CACHE_NAME);
    const match = await cache.match(key);
    if (!match) return null;
    const blob = await match.blob();
    if (!blob || blob.size === 0) return null;
    // Update LRU access timestamp asynchronously.
    touchMediaMeta(key);
    return blob;
  } catch {
    return null;
  }
}

async function evictMediaCacheIfNeeded() {
  if (evictRunning || !hasCacheStorage()) return;
  const db = await openDb();
  if (!db) return;
  evictRunning = true;
  try {
    const tx = db.transaction(STORES.mediaMeta, "readonly");
    const all = await reqToPromise(tx.objectStore(STORES.mediaMeta).getAll());
    let total = 0;
    for (const item of all) total += Number(item.size) || 0;
    if (total <= MAX_MEDIA_CACHE_BYTES) return;

    all.sort((a, b) => (Number(a.last_access) || 0) - (Number(b.last_access) || 0));
    const cache = await caches.open(MEDIA_CACHE_NAME);
    const toDeleteKeys = [];
    for (const item of all) {
      if (total <= EVICT_TARGET_BYTES) break;
      try {
        await cache.delete(item.key);
      } catch {
        // Ignore single delete error
      }
      toDeleteKeys.push(item.key);
      total -= Number(item.size) || 0;
    }

    if (toDeleteKeys.length) {
      const delTx = db.transaction(STORES.mediaMeta, "readwrite");
      const store = delTx.objectStore(STORES.mediaMeta);
      for (const k of toDeleteKeys) store.delete(k);
      await txDone(delTx);
    }
  } catch {
    // Non-fatal
  } finally {
    evictRunning = false;
  }
}

export async function putCachedMediaBlob(serverUrl, rawPath, blob) {
  if (!hasCacheStorage() || !isCacheableMediaPath(rawPath) || !blob) return false;
  if (blob.size <= 0 || blob.size > MAX_SINGLE_CACHED_BYTES) return false;
  const key = buildMediaCacheKey(serverUrl, rawPath);
  const contentType = blob.type || "application/octet-stream";
  try {
    const cache = await caches.open(MEDIA_CACHE_NAME);
    const response = new Response(blob, {
      status: 200,
      headers: {
        "Content-Type": contentType,
        "Content-Length": String(blob.size),
      },
    });
    await cache.put(key, response);
    await putMediaMeta({
      key,
      size: blob.size,
      content_type: contentType,
      last_access: Date.now(),
    });
    // Fire-and-forget LRU enforcement.
    evictMediaCacheIfNeeded();
    return true;
  } catch {
    return false;
  }
}

export async function getMediaCacheStats() {
  const db = await openDb();
  if (db) {
    try {
      const tx = db.transaction(STORES.mediaMeta, "readonly");
      const all = await reqToPromise(tx.objectStore(STORES.mediaMeta).getAll());
      if (all && all.length > 0) {
        let bytes = 0;
        for (const row of all) bytes += Number(row.size) || 0;
        return { bytes, count: all.length, maxBytes: MAX_MEDIA_CACHE_BYTES };
      }
    } catch {
      // Fallback below
    }
  }
  if (!hasCacheStorage()) {
    return { bytes: 0, count: 0, maxBytes: MAX_MEDIA_CACHE_BYTES };
  }
  try {
    const cache = await caches.open(MEDIA_CACHE_NAME);
    const keys = await cache.keys();
    let bytes = 0;
    for (const req of keys) {
      const res = await cache.match(req);
      if (!res) continue;
      const cl = Number(res.headers.get("Content-Length") || 0);
      if (cl > 0) {
        bytes += cl;
      } else {
        const b = await res.blob();
        bytes += b.size;
      }
    }
    return { bytes, count: keys.length, maxBytes: MAX_MEDIA_CACHE_BYTES };
  } catch {
    return { bytes: 0, count: 0, maxBytes: MAX_MEDIA_CACHE_BYTES };
  }
}

export async function clearMediaCache() {
  if (hasCacheStorage()) {
    try {
      await caches.delete(MEDIA_CACHE_NAME);
    } catch {
      // Ignore
    }
  }
  const db = await openDb();
  if (db) {
    try {
      const tx = db.transaction(STORES.mediaMeta, "readwrite");
      tx.objectStore(STORES.mediaMeta).clear();
      await txDone(tx);
    } catch {
      // Ignore
    }
  }
}

export async function deleteCachedMediaBlob(serverUrl, rawPath) {
  if (!isCacheableMediaPath(rawPath)) return false;
  const key = buildMediaCacheKey(serverUrl, rawPath);
  if (hasCacheStorage()) {
    try {
      const cache = await caches.open(MEDIA_CACHE_NAME);
      await cache.delete(key);
    } catch {
      // Ignore
    }
  }
  const db = await openDb();
  if (db) {
    try {
      const tx = db.transaction(STORES.mediaMeta, "readwrite");
      tx.objectStore(STORES.mediaMeta).delete(key);
      await txDone(tx);
    } catch {
      // Ignore
    }
  }
  return true;
}

export async function clearAllCache() {
  await clearMediaCache();
  const db = await openDb();
  if (db) {
    try {
      const tx = db.transaction(
        [STORES.meta, STORES.messages, STORES.outbox, STORES.mediaMeta],
        "readwrite"
      );
      tx.objectStore(STORES.meta).clear();
      tx.objectStore(STORES.messages).clear();
      tx.objectStore(STORES.outbox).clear();
      tx.objectStore(STORES.mediaMeta).clear();
      await txDone(tx);
    } catch {
      // Ignore
    }
  }
}
