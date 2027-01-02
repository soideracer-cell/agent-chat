import {
  AgentChatClient,
  ApiError,
  WsClient,
  formatAuthError,
  generateClientMsgId,
  normalizeServerUrl,
  parsePairingInput,
} from "./api.js";
import {
  getMeta,
  clearAllCache,
  clearMediaCache,
  deleteOutboxItem,
  getMediaCacheStats,
  getRoomMessages,
  listOutbox,
  loadBootCache,
  putOutboxItem,
  saveRoomMessages,
  setMeta,
  upsertCachedMessage,
} from "./cache.js";
import {
  REACTION_EMOJIS,
  attachDoubleTapHandler,
  buildDeviceCard,
  buildHighlightedSnippetFragment,
  buildMessageRow,
  buildRoomListItem,
  createAvatarEl,
  extractCopyableText,
  formatBytes,
  formatStatusBadgeText,
  formatTimeShort,
  getActiveStatus,
  hydrateIcons,
  runDownloadWithFeedback,
  summarizeParts,
  triggerAvatarBounce,
  triggerHaptic,
  updateReactionsInPlace,
  updateVoiceSttInPlace,
} from "./ui.js";
import { renderMarkdownElement } from "./markdown.js";
import {
  applyTheme,
  findTheme,
  getActiveThemeId,
  getAllThemes,
  initTheme,
  loadExternalThemes,
} from "./themes/registry.js";
import { VoicePlayerController, VoiceRecorder, formatTimerMMSS } from "./voice.js";

const api = new AgentChatClient();
const recorder = new VoiceRecorder();
const voicePlayer = new VoicePlayerController();

const state = {
  view: "boot",
  me: null,
  currentDevice: null,
  authMethod: "cookie",
  health: null,
  rooms: [],
  activeRoomId: null,
  messagesByRoom: new Map(), // roomId -> array of confirmed messages (sorted by seq)
  hydratedRooms: new Set(), // roomIds whose history has been loaded from server
  outboxByRoom: new Map(), // roomId -> array of optimistic/pending/failed outbox items
  pendingUploadBlobs: new Map(), // clientMsgId -> { kind, file, filename, dims, durationMs, previewUrl }
  hasMoreByRoom: new Map(),
  typingByRoom: new Map(), // roomId -> { active, timerId, principalId }
  replyDraft: null, // message object being replied to
  draftsByRoom: new Map(), // roomId -> array of { id, kind, part, previewUrl? }
  stickers: null, // array of packs
  activeStickerPack: null,
  recentStickers: [], // [{ pack, id, file, label, last_used_at }]
  docPreviewState: null, // { part, kind, text, mode: "rendered"|"raw" }
  bookmarkedMsgIds: new Set(),
  bookmarksCategory: "all",
  expandedJobIds: new Set(),
  jobTailCache: new Map(), // jobId -> { text, size_bytes, truncated }
  dndState: null,
  voiceMode: false,
  slashOpen: false,
  searchOpen: false,
  openDrawer: null, // null | "attach" | "sticker"
  menuMessage: null,
  forwardMessage: null,
  lastKnownModelByRoom: new Map(), // roomId -> model string parsed from notices
  mentionOpen: false,
  mentionStartIdx: -1,
  mentionCursorIdx: -1,
  selectedMentionsByRoom: new Map(), // roomId -> Map(label -> { target_id, label })
  principalsCache: [],
  lastCreatedAgent: null,
  wsConnected: false,
  offlineMode: false,
  flushingOutbox: false,
  newScrollCount: 0,
  lastViewBeforeDevices: "rooms",
  lastGeneratedPair: null,
  uploadCount: 0,
  pendingOpenRoomId: null,
  pendingSharedFiles: null,
};

const els = {};

function cacheElements() {
  const ids = [
    "app",
    "view-boot",
    "view-pair",
    "view-rooms",
    "view-bots",
    "btn-bots-back",
    "btn-bots-manage",
    "bots-rooms-list",
    "bots-empty",
    "view-chat",
    "view-devices",
    "pair-form",
    "pair-server-input",
    "pair-code-input",
    "pair-device-input",
    "pair-error",
    "btn-pair-scan",
    "btn-pair-submit",
    "conn-badge",
    "rooms-conn-bar",
    "btn-new-group",
    "btn-open-bookmarks",
    "btn-pending",
    "pending-badge",
    "btn-open-devices",
    "rooms-list",
    "rooms-empty",
    "btn-chat-back",
    "chat-peer-name",
    "chat-peer-dot",
    "chat-peer-status-text",
    "chat-peer-mood",
    "btn-chat-group-settings",
    "btn-chat-search",
    "btn-chat-slash-top",
    "search-panel",
    "search-form",
    "search-input",
    "btn-search-close",
    "search-meta",
    "search-results",
    "chat-conn-bar",
    "devices-conn-bar",
    "chat-scroll",
    "btn-load-more",
    "messages-list",
    "typing-indicator",
    "typing-avatar",
    "btn-scroll-bottom",
    "scroll-bottom-count",
    "mention-menu",
    "slash-bar",
    "reply-bar",
    "reply-bar-author",
    "reply-bar-snippet",
    "btn-reply-cancel",
    "draft-bar",
    "upload-status",
    "upload-status-text",
    "btn-voice-toggle",
    "composer-input",
    "btn-hold-talk",
    "btn-sticker-toggle",
    "btn-attach-toggle",
    "btn-send",
    "drawer-attach",
    "drawer-sticker",
    "sticker-tabs",
    "sticker-grid",
    "input-camera",
    "input-gallery",
    "input-file",
    "btn-devices-back",
    "btn-devices-refresh",
    "me-auth-badge",
    "me-principal-name",
    "me-device-name",
    "me-server-url",
    "me-stt-status",
    "btn-gen-pair-code",
    "btn-logout",
    "new-pair-box",
    "new-pair-code",
    "new-pair-uri",
    "btn-copy-pair-code",
    "btn-copy-pair-uri",
    "theme-active-badge",
    "theme-picker-grid",
    "cache-usage-badge",
    "cache-usage-text",
    "cache-outbox-row",
    "cache-outbox-count",
    "btn-clear-cache",
    "native-keepalive-card",
    "native-battery-badge",
    "btn-native-notif-perm",
    "btn-native-channel-settings",
    "btn-native-battery",
    "btn-native-fgs-restart",
    "btn-native-test-notif",
    "native-diag-box",
    "btn-open-create-agent",
    "agents-summary-list",
    "devices-list",
    "record-overlay",
    "record-card",
    "record-timer",
    "record-hint",
    "lightbox",
    "lightbox-name",
    "lightbox-download",
    "btn-lightbox-close",
    "lightbox-stage",
    "lightbox-img",
    "model-sheet",
    "btn-model-close",
    "model-current-label",
    "model-presets",
    "model-custom-form",
    "model-custom-input",
    "btn-model-query",
    "doc-preview",
    "btn-doc-preview-close",
    "doc-preview-name",
    "doc-preview-meta",
    "btn-doc-preview-mode",
    "btn-doc-preview-copy",
    "doc-preview-download",
    "doc-preview-body",
    "msg-menu",
    "msg-menu-reactions",
    "msg-menu-preview",
    "btn-menu-copy",
    "btn-menu-reply",
    "btn-menu-bookmark",
    "btn-menu-bookmark-label",
    "btn-menu-poke",
    "btn-menu-poke-wake",
    "btn-menu-forward",
    "btn-menu-retract",
    "btn-menu-cancel",
    "forward-sheet",
    "btn-forward-close",
    "forward-rooms-list",
    "create-group-sheet",
    "btn-create-group-close",
    "create-group-form",
    "create-group-name",
    "create-group-max-hops",
    "create-group-members",
    "group-settings-sheet",
    "btn-group-settings-close",
    "group-settings-form",
    "group-settings-name",
    "group-settings-max-hops",
    "pending-sheet",
    "btn-pending-refresh",
    "btn-pending-close",
    "pending-jobs-count",
    "pending-jobs-list",
    "pending-jobs-empty",
    "pending-reminders-count",
    "btn-pending-add-rem",
    "pending-add-rem-form",
    "pending-rem-text",
    "pending-rem-room",
    "pending-rem-datetime",
    "btn-rem-preset-morning",
    "pending-rem-wake",
    "pending-rem-targets-wrap",
    "pending-rem-targets",
    "btn-pending-rem-cancel",
    "pending-reminders-list",
    "pending-reminders-empty",
    "bookmarks-sheet",
    "btn-bookmarks-close",
    "bookmarks-filter-bar",
    "bookmarks-list",
    "bookmarks-empty",
    "btn-open-moments",
    "moments-badge",
    "moments-sheet",
    "btn-moments-refresh",
    "btn-moments-close",
    "moments-composer",
    "moments-text-input",
    "moments-img-previews",
    "moments-pick-label",
    "moments-file-input",
    "btn-moments-post",
    "moments-list",
    "moments-empty",
    "weekly-stats-body",
    "btn-refresh-weekly-stats",
    "dnd-status-badge",
    "dnd-enabled-toggle",
    "dnd-start-input",
    "dnd-end-input",
    "btn-dnd-save",
    "btn-dnd-mute-morning",
    "btn-dnd-unmute",
    "storage-msg-badge",
    "storage-db-size",
    "storage-assets-size",
    "storage-disk-free",
    "storage-last-backup",
    "btn-create-backup",
    "export-room-select",
    "btn-export-md",
    "btn-export-json",
    "group-settings-hop-count",
    "group-settings-members",
    "group-settings-add-wrap",
    "group-settings-add-list",
    "create-agent-sheet",
    "btn-create-agent-close",
    "create-agent-form",
    "create-agent-id",
    "create-agent-name",
    "create-agent-emoji",
    "create-agent-desc",
    "create-agent-error",
    "edit-agent-sheet",
    "edit-agent-title",
    "btn-edit-agent-close",
    "edit-agent-form",
    "edit-agent-id-label",
    "edit-agent-name",
    "edit-agent-emoji",
    "edit-agent-desc",
    "edit-agent-enabled",
    "edit-agent-cmds-box",
    "btn-edit-agent-rotate",
    "btn-edit-agent-delete",
    "edit-agent-token-box",
    "edit-agent-new-token",
    "btn-copy-edit-token",
    "btn-create-agent-submit",
    "create-agent-result",
    "create-agent-token",
    "create-agent-summary",
    "btn-copy-agent-token",
    "btn-copy-agent-summary",
    "toast",
  ];
  for (const id of ids) {
    els[id] = document.getElementById(id);
  }
}

let toastTimer = null;
function showToast(message, durationMs = 2400) {
  if (!els.toast) return;
  els.toast.textContent = String(message || "");
  els.toast.hidden = false;
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    els.toast.hidden = true;
  }, durationMs);
}

function defaultDeviceName() {
  if (typeof window !== "undefined" && window.AgentChatNative?.isNative) {
    return "Android-App";
  }
  const ua = navigator.userAgent || "";
  if (/Android/i.test(ua)) return "Android-Browser";
  if (/iPhone|iPad|iPod/i.test(ua)) return "iOS-Browser";
  if (/Windows/i.test(ua)) return "Windows-Browser";
  if (/Mac/i.test(ua)) return "Mac-Browser";
  return "Mobile-Web";
}

function showView(name) {
  state.view = name;
  const map = {
    boot: els["view-boot"],
    pair: els["view-pair"],
    rooms: els["view-rooms"],
    bots: els["view-bots"],
    chat: els["view-chat"],
    devices: els["view-devices"],
  };
  for (const [key, node] of Object.entries(map)) {
    if (node) node.classList.toggle("is-active", key === name);
  }
  if (name !== "chat") {
    voicePlayer.stopAll();
    closeDrawers();
    closeSearchPanel();
    closeMsgMenu();
    closeModelSheet();
    closeDocPreview();
    closeForwardSheet();
    closeGroupSettingsSheet();
    closeMentionMenu();
  }
  setConnState(state.wsConnected);
}

function updateViewportHeight() {
  const vv = window.visualViewport;
  const height = vv ? vv.height : window.innerHeight;
  const wasNearBottom = state.view === "chat" && isNearBottom(180);
  const composerFocused = document.activeElement === els["composer-input"];
  document.documentElement.style.setProperty("--app-h", `${Math.round(height)}px`);
  if (state.view === "chat" && (wasNearBottom || composerFocused)) {
    requestAnimationFrame(() => scrollToBottom(false));
  }
}

function getRoom(roomId) {
  return state.rooms.find((r) => r.id === roomId) || null;
}

function isNearBottom(thresholdPx = 110) {
  const el = els["chat-scroll"];
  if (!el) return true;
  return el.scrollHeight - el.scrollTop - el.clientHeight <= thresholdPx;
}

function scrollToBottom(smooth = false) {
  const el = els["chat-scroll"];
  if (!el) return;
  if (smooth) {
    el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
  } else {
    el.scrollTop = el.scrollHeight;
  }
  state.newScrollCount = 0;
  updateScrollBottomBtn();
}

function updateScrollBottomBtn() {
  const near = isNearBottom(140);
  els["btn-scroll-bottom"].hidden = near;
  if (state.newScrollCount > 0 && !near) {
    els["scroll-bottom-count"].textContent =
      state.newScrollCount > 99 ? "99+" : String(state.newScrollCount);
    els["scroll-bottom-count"].hidden = false;
  } else {
    els["scroll-bottom-count"].hidden = true;
  }
}

function sortMessages(arr) {
  arr.sort((a, b) => (Number(a.seq) || 0) - (Number(b.seq) || 0));
  return arr;
}

function upsertMessage(roomId, msg, { preserveReplyPreview = true } = {}) {
  let list = state.messagesByRoom.get(roomId);
  if (!list) {
    list = [];
    state.messagesByRoom.set(roomId, list);
  }
  const idx = list.findIndex((m) => m.id === msg.id);
  if (idx >= 0) {
    const prev = list[idx];
    const merged = {
      ...prev,
      ...msg,
      reply_preview:
        msg.reply_preview !== undefined
          ? msg.reply_preview
          : preserveReplyPreview
            ? prev.reply_preview
            : null,
    };
    list[idx] = merged;
    return { message: merged, isNew: false };
  }
  list.push(msg);
  sortMessages(list);
  return { message: msg, isNew: true };
}

function isNetworkOrServerError(err) {
  if (!err) return true;
  if (err instanceof ApiError) {
    return err.status === 0 || err.status >= 500;
  }
  return true;
}

function setConnState(connected, { offlineMode } = {}) {
  state.wsConnected = connected;
  if (typeof offlineMode === "boolean") {
    state.offlineMode = offlineMode;
  } else if (connected) {
    state.offlineMode = false;
  }

  const isAuthView = state.view !== "pair" && state.view !== "boot";
  const showOffline = state.offlineMode && isAuthView;

  if (els["conn-badge"]) {
    els["conn-badge"].hidden = connected || !isAuthView;
    els["conn-badge"].textContent = showOffline ? "离线" : "重连中";
    els["conn-badge"].classList.toggle("is-offline", showOffline);
  }

  if (els["rooms-conn-bar"]) {
    els["rooms-conn-bar"].hidden = !showOffline || state.view !== "rooms";
  }

  if (els["devices-conn-bar"]) {
    els["devices-conn-bar"].hidden = !showOffline || state.view !== "devices";
  }

  if (els["chat-conn-bar"]) {
    const showChatBar = (!connected || showOffline) && state.view === "chat";
    els["chat-conn-bar"].hidden = !showChatBar;
    els["chat-conn-bar"].classList.toggle("is-offline", showOffline);
    const span = els["chat-conn-bar"].querySelector("span");
    if (span) {
      span.textContent = showOffline
        ? "当前离线 · 显示本地缓存"
        : "连接已断开，正在重连…";
    }
  }
}

function getRoomOutbox(roomId) {
  let list = state.outboxByRoom.get(roomId);
  if (!list) {
    list = [];
    state.outboxByRoom.set(roomId, list);
  }
  return list;
}

function countAllOutboxItems() {
  let total = 0;
  for (const list of state.outboxByRoom.values()) {
    total += list.length;
  }
  return total;
}

function outboxItemToRenderMsg(item) {
  const blobInfo = state.pendingUploadBlobs.get(item.client_msg_id);
  const parts = Array.isArray(item.parts)
    ? item.parts.map((p) => {
        if (p && p.type === "image" && !p.asset_id && blobInfo?.previewUrl) {
          return { ...p, _previewUrl: blobInfo.previewUrl };
        }
        return p;
      })
    : [];
  let errorLabel = "发送失败";
  if (item.kind === "pending_upload") {
    errorLabel = blobInfo ? "上传失败，点击重发" : "原文件已释放，请重新选择";
  } else if (item.error === "request_timeout") {
    errorLabel = "发送超时，点击重发";
  } else if (item.error === "offline" || item.error === "network_error") {
    errorLabel = "离线待发送";
  }
  return {
    id: `tmp_${item.client_msg_id}`,
    room_id: item.room_id,
    seq: Number.MAX_SAFE_INTEGER,
    sender_id: item.sender_id || state.me?.id || "owner",
    sender_kind: item.sender_kind || "human",
    parts,
    reply_to_id: item.reply_to_id || null,
    reply_preview: item.reply_preview || null,
    client_msg_id: item.client_msg_id,
    created_at: item.created_at || Date.now(),
    updated_at: item.created_at || Date.now(),
    _optimistic: true,
    _status: item.status || "sending",
    _error: item.error || null,
    _errorLabel: errorLabel,
    _kind: item.kind || "message",
  };
}

function hydrateOutboxMap(items) {
  state.outboxByRoom.clear();
  for (const item of items || []) {
    if (!item || !item.room_id || !item.client_msg_id) continue;
    // After page reload, any "sending" item was interrupted -> mark failed so user/auto-flush handles it cleanly.
    const normalized = {
      ...item,
      status: item.status === "sending" ? "failed" : item.status || "failed",
    };
    const list = getRoomOutbox(item.room_id);
    list.push(normalized);
  }
  for (const list of state.outboxByRoom.values()) {
    list.sort((a, b) => (Number(a.created_at) || 0) - (Number(b.created_at) || 0));
  }
}

function reconcileOutboxWithConfirmed(roomId, msg) {
  const cmsgId = msg?.client_msg_id;
  if (!cmsgId) return false;
  const list = state.outboxByRoom.get(roomId);
  let removed = false;
  if (list) {
    const idx = list.findIndex((it) => it.client_msg_id === cmsgId);
    if (idx >= 0) {
      list.splice(idx, 1);
      removed = true;
    }
  }
  const blobInfo = state.pendingUploadBlobs.get(cmsgId);
  if (blobInfo) {
    if (blobInfo.previewUrl) {
      try {
        URL.revokeObjectURL(blobInfo.previewUrl);
      } catch {
        // Ignore
      }
    }
    state.pendingUploadBlobs.delete(cmsgId);
  }
  if (removed) {
    deleteOutboxItem(cmsgId);
  }
  return removed;
}

function updateRoomPreviewWithOptimistic(roomId, item) {
  const room = getRoom(roomId);
  if (!room) return;
  const fake = outboxItemToRenderMsg(item);
  room.last_message = fake;
  renderRoomsList();
}

function updateUploadStatus(delta, text = "正在上传…") {
  state.uploadCount = Math.max(0, state.uploadCount + delta);
  if (state.uploadCount > 0) {
    els["upload-status-text"].textContent = text;
    els["upload-status"].hidden = false;
  } else {
    els["upload-status"].hidden = true;
  }
}

function isBotDmRoom(room) {
  return Boolean(room && room.kind === "dm" && room.peer && room.peer.role === "bot");
}

function buildBotInboxRow(botRooms) {
  const latestRoom = botRooms[0]; // already sorted newest-first
  const totalUnread = botRooms.reduce((sum, r) => sum + (Number(r.unread_count) || 0), 0);
  const anyBotOnline = botRooms.some((r) => Boolean(r.peer_online));
  const latestTs = latestRoom?.last_message?.created_at || latestRoom?.created_at || 0;

  const li = document.createElement("li");
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "room-item room-item-bots";

  const avatarWrap = document.createElement("div");
  avatarWrap.className = "room-avatar-wrap";
  const av = document.createElement("div");
  av.className = "room-avatar-bots";
  av.textContent = "🤖";
  avatarWrap.appendChild(av);
  const dot = document.createElement("span");
  dot.className = `presence-dot${anyBotOnline ? " is-online" : ""}`;
  avatarWrap.appendChild(dot);

  const body = document.createElement("div");
  body.className = "room-body";

  const top = document.createElement("div");
  top.className = "room-row-top";
  const nameGroup = document.createElement("div");
  nameGroup.className = "room-name-group";
  const nameEl = document.createElement("span");
  nameEl.className = "room-name";
  nameEl.textContent = "机器人";
  nameGroup.appendChild(nameEl);
  const countPill = document.createElement("span");
  countPill.className = "room-group-badge";
  countPill.textContent = `${botRooms.length} 个`;
  nameGroup.appendChild(countPill);
  const timeEl = document.createElement("span");
  timeEl.className = "room-time";
  timeEl.textContent = latestTs ? formatTimeShort(latestTs) : "";
  top.append(nameGroup, timeEl);

  const bottom = document.createElement("div");
  bottom.className = "room-row-bottom";
  const preview = document.createElement("span");
  preview.className = "room-preview";
  if (latestRoom?.last_message) {
    const botName = latestRoom.peer?.display_name || latestRoom.peer_id || "Bot";
    const summary = latestRoom.last_message.retracted
      ? "[消息已撤回]"
      : summarizeParts(latestRoom.last_message.parts);
    preview.textContent = `[${botName}] ${summary}`;
  } else {
    preview.textContent = botRooms.map((r) => r.peer?.display_name || r.peer_id).filter(Boolean).slice(0, 4).join(" · ") || "点击查看机器人列表";
  }
  bottom.appendChild(preview);
  if (totalUnread > 0) {
    const badge = document.createElement("span");
    badge.className = "unread-badge";
    badge.textContent = totalUnread > 99 ? "99+" : String(totalUnread);
    bottom.appendChild(badge);
  }

  body.append(top, bottom);
  btn.append(avatarWrap, body);
  btn.addEventListener("click", () => {
    showView("bots");
    history.replaceState(null, "", "#/bots");
    renderRoomsList();
  });
  li.appendChild(btn);
  return li;
}

function renderRoomsList() {
  const listEl = els["rooms-list"];
  const botsListEl = els["bots-rooms-list"];
  const botsEmptyEl = els["bots-empty"];
  listEl.replaceChildren();
  if (botsListEl) botsListEl.replaceChildren();

  if (!state.rooms.length) {
    els["rooms-empty"].hidden = false;
    if (botsEmptyEl) botsEmptyEl.hidden = false;
    return;
  }
  els["rooms-empty"].hidden = true;

  const sorted = [...state.rooms].sort((a, b) => {
    if (Boolean(a.pinned) !== Boolean(b.pinned)) return a.pinned ? -1 : 1;
    const ta = a.last_message?.created_at || a.created_at || 0;
    const tb = b.last_message?.created_at || b.created_at || 0;
    return tb - ta;
  });

  const regularRooms = [];
  const botRooms = [];
  for (const room of sorted) {
    if (isBotDmRoom(room)) botRooms.push(room);
    else regularRooms.push(room);
  }

  // Natural chronological placement (Option A): merge single Bot Inbox row sorted by latest bot activity.
  const entries = regularRooms.map((r) => ({
    kind: "room",
    pinned: Boolean(r.pinned),
    ts: r.last_message?.created_at || r.created_at || 0,
    room: r,
  }));
  if (botRooms.length > 0) {
    const latestBotTs = Math.max(
      ...botRooms.map((r) => r.last_message?.created_at || r.created_at || 0)
    );
    entries.push({ kind: "bots", pinned: false, ts: latestBotTs, botRooms });
  }
  entries.sort((a, b) => {
    if (a.pinned !== b.pinned) return a.pinned ? -1 : 1;
    return b.ts - a.ts;
  });

  for (const entry of entries) {
    if (entry.kind === "bots") {
      listEl.appendChild(buildBotInboxRow(entry.botRooms));
    } else {
      const room = entry.room;
      const typingState = state.typingByRoom.get(room.id);
      const item = buildRoomListItem(room, {
        api,
        isTyping: Boolean(typingState?.active),
        onOpen: (id) => {
          state.lastListView = "rooms";
          openRoom(id);
        },
      });
      listEl.appendChild(item);
    }
  }

  if (botsListEl) {
    if (!botRooms.length) {
      if (botsEmptyEl) botsEmptyEl.hidden = false;
    } else {
      if (botsEmptyEl) botsEmptyEl.hidden = true;
      for (const room of botRooms) {
        const typingState = state.typingByRoom.get(room.id);
        const item = buildRoomListItem(room, {
          api,
          isTyping: Boolean(typingState?.active),
          onOpen: (id) => {
            state.lastListView = "bots";
            openRoom(id);
          },
        });
        const nameEl = item.querySelector(".room-name");
        if (nameEl) {
          const tag = document.createElement("span");
          tag.className = "bot-role-badge";
          tag.textContent = "BOT";
          nameEl.appendChild(tag);
        }
        botsListEl.appendChild(item);
      }
    }
  }
}

const statusExpiryTimers = new Map();

function syncStatusExpiryTimer(principal) {
  const pid = principal?.id;
  if (!pid) return;
  const prev = statusExpiryTimers.get(pid);
  if (prev) {
    clearTimeout(prev);
    statusExpiryTimers.delete(pid);
  }
  const active = getActiveStatus(principal);
  if (!active || !active.expires_at) return;
  const delay = active.expires_at - Date.now();
  if (delay <= 0) return;
  // Cap single setTimeout safely below 32-bit signed max (~24.8 days)
  const clamped = Math.min(delay + 120, 2_000_000_000);
  const timerId = setTimeout(() => {
    statusExpiryTimers.delete(pid);
    renderRoomsList();
    if (state.view === "chat") updateChatHeader();
  }, clamped);
  statusExpiryTimers.set(pid, timerId);
}

function patchMessageAvatarsInPlace(principal) {
  const pid = principal?.id;
  const listEl = els["messages-list"];
  if (!pid || !listEl) return;
  const nextKey = `${principal.avatar_asset_id || ""}|${principal.avatar_emoji || ""}|${principal.display_name || "?"}`;
  const nodes = listEl.querySelectorAll(`[data-avatar-for="${CSS.escape(pid)}"]`);
  nodes.forEach((node) => {
    if (node.dataset.avatarKey === nextKey) return;
    const isSmall = node.classList.contains("avatar-sm");
    const replacement = createAvatarEl(principal, api, { small: isSmall });
    node.replaceWith(replacement);
  });
}

function applyPrincipalUpdate(updated) {
  if (!updated || !updated.id) return;
  const pid = updated.id;

  // Evict stale avatar media cache entry when asset_id changes.
  const previousVersions = [];
  if (state.me?.id === pid) previousVersions.push(state.me);
  for (const room of state.rooms) {
    if (room.peer?.id === pid) previousVersions.push(room.peer);
    if (Array.isArray(room.members)) {
      for (const m of room.members) {
        if (m?.id === pid) previousVersions.push(m);
      }
    }
  }
  for (const prev of previousVersions) {
    if (prev.avatar_asset_id && prev.avatar_asset_id !== updated.avatar_asset_id) {
      api.invalidateMediaPath(api.assetPath(prev.avatar_asset_id));
    }
  }

  if (state.me?.id === pid) {
    state.me = { ...state.me, ...updated };
    setMeta("me", {
      principal: state.me,
      device: state.currentDevice,
      auth_method: state.authMethod,
      server_url: api.serverUrl,
    });
  }

  let roomsChanged = false;
  for (const room of state.rooms) {
    if (room.peer_id === pid || room.peer?.id === pid) {
      room.peer = { ...(room.peer || {}), ...updated };
      if (typeof updated.online === "boolean") {
        room.peer_online = updated.online;
      }
      roomsChanged = true;
    }
    if (Array.isArray(room.members)) {
      const idx = room.members.findIndex((m) => m?.id === pid);
      if (idx >= 0) {
        room.members[idx] = { ...room.members[idx], ...updated };
        roomsChanged = true;
      }
    }
  }
  if (roomsChanged) {
    setMeta("rooms", state.rooms);
    renderRoomsList();
  }
  if (state.view === "chat") {
    updateChatHeader();
    patchMessageAvatarsInPlace(updated);
  }
  syncStatusExpiryTimer(updated);
}

function getRoomMembersMap(room) {
  const map = new Map();
  if (room && Array.isArray(room.members)) {
    for (const m of room.members) {
      if (m && m.id) map.set(m.id, m);
    }
  }
  if (state.me?.id && !map.has(state.me.id)) {
    map.set(state.me.id, state.me);
  }
  return map;
}

function getSenderDisplayName(room, senderId) {
  if (!senderId) return "对方";
  if (senderId === state.me?.id) return "我";
  if (room?.kind === "group") {
    const m = Array.isArray(room.members) ? room.members.find((x) => x?.id === senderId) : null;
    if (m?.display_name) return m.display_name;
    return senderId;
  }
  return room?.peer?.display_name || senderId;
}

function updateChatHeader() {
  const room = getRoom(state.activeRoomId);
  if (!room) return;
  const isGroup = room.kind === "group";
  const typing = state.typingByRoom.get(room.id);
  const members = Array.isArray(room.members) ? room.members : [];

  if (els["btn-chat-group-settings"]) {
    els["btn-chat-group-settings"].hidden = !isGroup;
  }

  if (isGroup) {
    const onlineAgents = members.filter((m) => m && m.kind === "agent" && m.online).length;
    const modeLabel = room.trigger_mode === "free_chat" ? "吹水群" : "工作群";
    els["chat-peer-name"].textContent = room.name || "群聊";
    els["chat-peer-dot"].classList.toggle("is-online", onlineAgents > 0);
    if (typing?.active) {
      const typer = members.find((m) => m?.id === typing.principalId);
      els["chat-peer-status-text"].textContent = `${typer?.display_name || "成员"} 正在思考…`;
      els["typing-indicator"].hidden = false;
      els["typing-avatar"].replaceChildren(
        createAvatarEl(typer || { id: typing.principalId, display_name: "?" }, api, { small: true })
      );
    } else {
      els["chat-peer-status-text"].textContent = `${members.length || room.member_ids?.length || 1} 人 · ${modeLabel}`;
      els["typing-indicator"].hidden = true;
    }
    if (els["chat-peer-mood"]) {
      els["chat-peer-mood"].hidden = true;
      els["chat-peer-mood"].textContent = "";
    }
    return;
  }

  const peer = room.peer || { display_name: room.peer_id || "好友" };
  els["chat-peer-name"].textContent = peer.display_name || room.peer_id || "好友";
  els["chat-peer-dot"].classList.toggle("is-online", Boolean(room.peer_online));

  if (typing?.active) {
    els["chat-peer-status-text"].textContent = "正在思考…";
  } else {
    els["chat-peer-status-text"].textContent = room.peer_online ? "在线" : "离线";
  }

  const moodEl = els["chat-peer-mood"];
  if (moodEl) {
    const moodText = typing?.active ? "" : formatStatusBadgeText(peer);
    moodEl.textContent = moodText;
    moodEl.title = moodText;
    moodEl.hidden = !moodText;
  }

  els["typing-indicator"].hidden = !typing?.active;
  if (typing?.active) {
    els["typing-avatar"].replaceChildren(createAvatarEl(peer, api, { small: true }));
  }
}

function makeMessageCtx() {
  const room = getRoom(state.activeRoomId);
  const isGroup = room?.kind === "group";
  return {
    myPrincipalId: state.me?.id || "owner",
    peer: room?.peer || { display_name: room?.peer_id || "对方" },
    isGroup,
    membersById: isGroup ? getRoomMembersMap(room) : null,
    api,
    voicePlayer,
    onReply: (msg) => setReplyDraft(msg),
    onJumpToReply: (targetId, targetSeq) => jumpToMessage(targetId, targetSeq),
    onOpenLightbox: (url, name, downloadPath) => openLightbox(url, name, downloadPath),
    onCopyToast: (msg) => showToast(msg),
    onRetry: (msg) => retryOutboxMessage(msg),
    onDiscard: (msg) => discardOutboxMessage(msg),
    onContextMenu: (msg) => openMsgMenu(msg),
    onToggleReaction: (msgId, emoji) => handleToggleReaction(state.activeRoomId, msgId, emoji),
    onPokePrincipal: (principal) => handlePoke(principal?.id, { wakeAgent: false }),
    onPreviewDoc: (part, kind) => openDocPreview(part, kind),
    onActionClick: async (msg, btnDef) => {
      if (!state.activeRoomId || !msg?.id || !btnDef?.id) return;
      triggerHaptic(22);
      try {
        const res = await api.triggerMessageAction(state.activeRoomId, msg.id, btnDef.id);
        if (res && res.delivered === false) {
          showToast("该机器人当前离线");
        }
      } catch (err) {
        showToast(`按钮操作失败：${err?.code || err?.message || err}`);
      }
    },
  };
}

function shouldShowTimeSep(prevMsg, msg) {
  if (!prevMsg) return true;
  const diff = (Number(msg.created_at) || 0) - (Number(prevMsg.created_at) || 0);
  return diff > 5 * 60 * 1000;
}

function formatTimeSeparator(tsMs) {
  const d = new Date(Number(tsMs));
  if (Number.isNaN(d.getTime())) return "";
  const now = new Date();
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  const sameDay =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate();
  if (sameDay) return `${hh}:${mm}`;
  return `${d.getMonth() + 1}月${d.getDate()}日 ${hh}:${mm}`;
}

function renderMessagesList(roomId) {
  const listEl = els["messages-list"];
  const msgs = state.messagesByRoom.get(roomId) || [];
  const confirmedClientIds = new Set(
    msgs.map((m) => m.client_msg_id).filter(Boolean)
  );
  const pending = (state.outboxByRoom.get(roomId) || [])
    .filter((it) => !confirmedClientIds.has(it.client_msg_id))
    .map((it) => outboxItemToRenderMsg(it));
  const combined = [...msgs, ...pending];
  const ctx = makeMessageCtx();
  const frag = document.createDocumentFragment();
  let prev = null;

  for (const msg of combined) {
    if (shouldShowTimeSep(prev, msg)) {
      const sep = document.createElement("div");
      sep.className = "msg-time-sep";
      sep.dataset.sepFor = msg.id;
      sep.textContent = formatTimeSeparator(msg.created_at);
      frag.appendChild(sep);
    }
    frag.appendChild(buildMessageRow(msg, ctx));
    prev = msg;
  }

  listEl.replaceChildren(frag);
  listEl.dataset.renderedRoomId = roomId;
  els["btn-load-more"].hidden = !state.hasMoreByRoom.get(roomId);
}

function prependOlderMessages(roomId, olderMsgs, prevFirstMsg) {
  if (state.activeRoomId !== roomId || !olderMsgs.length) return;
  const listEl = els["messages-list"];
  if (listEl.dataset.renderedRoomId !== roomId) {
    renderMessagesList(roomId);
    return;
  }

  const ctx = makeMessageCtx();
  const frag = document.createDocumentFragment();
  let prev = null;
  for (const msg of olderMsgs) {
    if (shouldShowTimeSep(prev, msg)) {
      const sep = document.createElement("div");
      sep.className = "msg-time-sep";
      sep.dataset.sepFor = msg.id;
      sep.textContent = formatTimeSeparator(msg.created_at);
      frag.appendChild(sep);
    }
    frag.appendChild(buildMessageRow(msg, ctx));
    prev = msg;
  }

  // Drop the old leading separator if the new batch merges into the same 5-minute window.
  if (prevFirstMsg && prev && !shouldShowTimeSep(prev, prevFirstMsg)) {
    const oldSep = listEl.querySelector(`.msg-time-sep[data-sep-for="${CSS.escape(prevFirstMsg.id)}"]`);
    if (oldSep) oldSep.remove();
  }

  listEl.prepend(frag);
  els["btn-load-more"].hidden = !state.hasMoreByRoom.get(roomId);
}

function appendOrPatchMessageEl(roomId, msg) {
  if (state.activeRoomId !== roomId) return;
  const listEl = els["messages-list"];
  if (listEl.dataset.renderedRoomId !== roomId) {
    renderMessagesList(roomId);
    return;
  }
  const existingById = listEl.querySelector(`[data-msg-id="${CSS.escape(msg.id)}"]`);
  if (existingById) {
    // Try surgical STT update first so active audio playback is never interrupted (never for retracted rows).
    if (!msg._optimistic && !msg.retracted && updateVoiceSttInPlace(existingById, msg)) return;
    const replacement = buildMessageRow(msg, makeMessageCtx());
    existingById.replaceWith(replacement);
    return;
  }

  // Reconcile optimistic row in-place by client_msg_id to prevent flicker/duplication.
  if (msg.client_msg_id) {
    const existingByClientId = listEl.querySelector(
      `[data-client-msg-id="${CSS.escape(msg.client_msg_id)}"]`
    );
    if (existingByClientId) {
      const oldTempId = existingByClientId.dataset.msgId;
      const replacement = buildMessageRow(msg, makeMessageCtx());
      existingByClientId.replaceWith(replacement);
      if (oldTempId && oldTempId !== msg.id) {
        const oldSep = listEl.querySelector(`.msg-time-sep[data-sep-for="${CSS.escape(oldTempId)}"]`);
        if (oldSep) oldSep.dataset.sepFor = msg.id;
      }
      return;
    }
  }

  const msgs = state.messagesByRoom.get(roomId) || [];
  let prev = null;
  if (msg._optimistic) {
    prev = msgs.length ? msgs[msgs.length - 1] : null;
  } else {
    const idx = msgs.findIndex((m) => m.id === msg.id);
    prev = idx > 0 ? msgs[idx - 1] : null;
  }
  if (shouldShowTimeSep(prev, msg)) {
    const sep = document.createElement("div");
    sep.className = "msg-time-sep";
    sep.dataset.sepFor = msg.id;
    sep.textContent = formatTimeSeparator(msg.created_at);
    listEl.appendChild(sep);
  }
  listEl.appendChild(buildMessageRow(msg, makeMessageCtx()));
}

async function markRoomRead(roomId, lastSeq) {
  const room = getRoom(roomId);
  if (!room) return;
  const target = Number(lastSeq ?? room.last_seq ?? 0);
  if (target <= (Number(room.last_read_seq) || 0) && (Number(room.unread_count) || 0) === 0) {
    return;
  }
  try {
    const res = await api.markRead(roomId, target);
    room.last_read_seq = res.last_read_seq;
    room.unread_count = res.unread_count;
    renderRoomsList();
  } catch {
    // Non-fatal
  }
}

function isNativeBearerMode() {
  return typeof window !== "undefined" && window.AgentChatNative?.authMode === "bearer";
}

function getDefaultPairServerInput() {
  if (api.serverUrl) return api.serverUrl;
  return isNativeBearerMode() ? "" : window.location.origin;
}

function notifyNativeSessionUpdated() {
  const native = typeof window !== "undefined" ? window.AgentChatNative : null;
  if (native && typeof native.onSessionUpdated === "function" && api.serverUrl && api.bearerToken) {
    native.onSessionUpdated({
      serverUrl: api.serverUrl,
      token: api.bearerToken,
      principalId: state.me?.id || "owner",
    });
  }
}

function notifyNativeSessionCleared() {
  const native = typeof window !== "undefined" ? window.AgentChatNative : null;
  if (native && typeof native.onSessionCleared === "function") {
    native.onSessionCleared();
  }
}

function notifyNativeActiveRoom(roomId) {
  const native = typeof window !== "undefined" ? window.AgentChatNative : null;
  if (native && typeof native.setActiveRoom === "function") {
    native.setActiveRoom(roomId || "");
  }
}

function base64ToFile(base64, name, mimeType) {
  const cleaned = String(base64 || "").replace(/^data:[^;]+;base64,/, "");
  const bin = atob(cleaned);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i += 1) {
    bytes[i] = bin.charCodeAt(i);
  }
  const type = mimeType || "application/octet-stream";
  return new File([bytes], name || `shared_${Date.now()}`, { type });
}

async function processSharedFiles(items) {
  if (!Array.isArray(items) || !items.length) return;
  if (!state.me || state.view === "pair" || state.view === "boot") {
    state.pendingSharedFiles = items;
    showToast("请先完成配对登录，登录后自动导入分享内容");
    return;
  }

  let targetRoomId = state.activeRoomId;
  if (!targetRoomId || !getRoom(targetRoomId)) {
    const first = state.rooms[0];
    if (!first) {
      showToast("暂无可接收分享的会话好友");
      return;
    }
    targetRoomId = first.id;
  }
  if (state.view !== "chat" || state.activeRoomId !== targetRoomId) {
    await openRoom(targetRoomId);
  }

  const imageFiles = [];
  const genericFiles = [];
  for (const item of items) {
    if (!item) continue;
    let file = null;
    if (typeof File !== "undefined" && item instanceof File) {
      file = item;
    } else if (typeof Blob !== "undefined" && item instanceof Blob) {
      file = new File([item], item.name || `shared_${Date.now()}`, { type: item.type || "application/octet-stream" });
    } else if (item.base64) {
      try {
        file = base64ToFile(item.base64, item.name, item.mimeType);
      } catch {
        continue;
      }
    }
    if (!file) continue;
    if (String(file.type || "").startsWith("image/")) {
      imageFiles.push(file);
    } else {
      genericFiles.push(file);
    }
  }

  if (imageFiles.length) await handleImageFiles(imageFiles);
  if (genericFiles.length) await handleGenericFiles(genericFiles);
  if (imageFiles.length || genericFiles.length) {
    showToast(`已导入 ${imageFiles.length + genericFiles.length} 个分享文件`);
  }
}

async function openRoom(roomId, { updateHash = true } = {}) {
  const room = getRoom(roomId);
  if (!room) {
    showToast("会话不存在");
    return;
  }
  state.activeRoomId = roomId;
  notifyNativeActiveRoom(roomId);
  state.newScrollCount = 0;
  clearReplyDraft();
  closeDrawers();
  closeSearchPanel();
  closeMentionMenu();
  setSlashOpen(false);
  showView("chat");
  if (updateHash) {
    history.replaceState(null, "", `#/chat/${encodeURIComponent(roomId)}`);
  }
  updateChatHeader();
  renderDraftBar();
  updateSendButtonVisibility();
  setConnState(state.wsConnected);

  // Hydrate immediately from IndexedDB if this room hasn't been hydrated yet
  // (even if a single live WS message like proactive knock already arrived in memory).
  let isHydrated = state.hydratedRooms.has(roomId);
  if (!isHydrated) {
    const cachedMsgs = await getRoomMessages(roomId, { limit: 100 });
    if (cachedMsgs.length) {
      for (const cm of cachedMsgs) {
        upsertMessage(roomId, cm);
      }
      const mergedCached = state.messagesByRoom.get(roomId) || [];
      if (mergedCached.length && mergedCached[0].seq > 1) {
        state.hasMoreByRoom.set(roomId, true);
      }
    }
  }

  // Render cached + live + outbox immediately.
  if (state.activeRoomId === roomId) {
    renderMessagesList(roomId);
    scrollToBottom(false);
  }

  try {
    let existing = state.messagesByRoom.get(roomId);
    if (!isHydrated || !existing || existing.length === 0) {
      const data = await api.listMessages(roomId, { limit: 50, timeoutMs: 8000 });
      const fetched = sortMessages(data.messages || []);
      const maxFetchedSeq = fetched.length ? Number(fetched[fetched.length - 1].seq) || 0 : 0;
      const newerLive = (state.messagesByRoom.get(roomId) || []).filter(
        (m) => (Number(m.seq) || 0) > maxFetchedSeq
      );
      const merged = sortMessages([...fetched, ...newerLive]);
      for (const m of merged) {
        reconcileOutboxWithConfirmed(roomId, m);
      }
      state.messagesByRoom.set(roomId, merged);
      state.hydratedRooms.add(roomId);
      state.hasMoreByRoom.set(roomId, Boolean(data.has_more));
      room.last_seq = Math.max(Number(room.last_seq) || 0, Number(data.last_seq) || 0);
      saveRoomMessages(roomId, fetched);
      if (state.activeRoomId === roomId) {
        renderMessagesList(roomId);
        scrollToBottom(false);
      }
    } else {
      let cursorSeq = existing[existing.length - 1].seq;
      const added = [];
      for (let page = 0; page < 3; page += 1) {
        const data = await api.listMessages(roomId, { afterSeq: cursorSeq, limit: 200, timeoutMs: 8000 });
        const batch = data.messages || [];
        room.last_seq = Math.max(Number(room.last_seq) || 0, Number(data.last_seq) || 0);
        for (const m of batch) {
          reconcileOutboxWithConfirmed(roomId, m);
          const res = upsertMessage(roomId, m);
          if (res.isNew) added.push(res.message);
        }
        if (batch.length) {
          cursorSeq = batch[batch.length - 1].seq;
        }
        if (!data.has_more || batch.length === 0) break;
      }
      if (added.length) {
        saveRoomMessages(roomId, added);
        if (state.activeRoomId === roomId) {
          for (const m of added) {
            appendOrPatchMessageEl(roomId, m);
          }
          scrollToBottom(false);
        }
      }
    }
    if (state.offlineMode) {
      setConnState(state.wsConnected, { offlineMode: false });
    }
    const msgs = state.messagesByRoom.get(roomId) || [];
    const newestSeq = msgs.length ? msgs[msgs.length - 1].seq : room.last_seq;
    await markRoomRead(roomId, newestSeq);
    setMeta("rooms", state.rooms);
  } catch (err) {
    if (isNetworkOrServerError(err)) {
      setConnState(false, { offlineMode: true });
    } else {
      showToast(`加载消息失败：${err.message || err}`);
    }
  }
}

async function loadOlderMessages() {
  const roomId = state.activeRoomId;
  if (!roomId) return false;
  const msgs = state.messagesByRoom.get(roomId) || [];
  if (!msgs.length) return false;
  const oldestSeq = msgs[0].seq;
  if (oldestSeq <= 1) {
    state.hasMoreByRoom.set(roomId, false);
    els["btn-load-more"].hidden = true;
    return false;
  }

  const scroller = els["chat-scroll"];
  const prevScrollHeight = scroller.scrollHeight;
  const prevScrollTop = scroller.scrollTop;
  els["btn-load-more"].disabled = true;

  try {
    const prevFirstMsg = msgs[0] || null;
    const data = await api.listMessages(roomId, { beforeSeq: oldestSeq, limit: 50 });
    const olderRaw = data.messages || [];
    const added = [];
    for (const m of olderRaw) {
      const res = upsertMessage(roomId, m);
      if (res.isNew) added.push(res.message);
    }
    added.sort((a, b) => (Number(a.seq) || 0) - (Number(b.seq) || 0));
    state.hasMoreByRoom.set(roomId, Boolean(data.has_more));
    if (state.activeRoomId === roomId) {
      prependOlderMessages(roomId, added, prevFirstMsg);
      const delta = scroller.scrollHeight - prevScrollHeight;
      scroller.scrollTop = prevScrollTop + delta;
    }
    return added.length > 0;
  } catch {
    showToast("加载历史消息失败");
    return false;
  } finally {
    els["btn-load-more"].disabled = false;
  }
}

async function jumpToMessage(targetId, targetSeq) {
  const roomId = state.activeRoomId;
  if (!roomId || !targetId) return;

  const findAndFlash = () => {
    const node = els["messages-list"].querySelector(`[data-msg-id="${CSS.escape(targetId)}"]`);
    if (!node) return false;
    node.scrollIntoView({ behavior: "smooth", block: "center" });
    node.classList.remove("is-highlighted");
    void node.offsetWidth;
    node.classList.add("is-highlighted");
    setTimeout(() => node.classList.remove("is-highlighted"), 1600);
    return true;
  };

  if (findAndFlash()) return;

  // Auto-load older pages (bounded) to reach quoted message.
  let attempts = 0;
  while (attempts < 6 && state.hasMoreByRoom.get(roomId)) {
    attempts += 1;
    const loaded = await loadOlderMessages();
    if (findAndFlash()) return;
    if (!loaded) break;
    const msgs = state.messagesByRoom.get(roomId) || [];
    if (targetSeq && msgs.length && msgs[0].seq > targetSeq) continue;
  }
  showToast("未找到被引用的消息");
}

function setReplyDraft(msg) {
  state.replyDraft = msg;
  const room = getRoom(state.activeRoomId);
  const author = getSenderDisplayName(room, msg.sender_id);
  els["reply-bar-author"].textContent = `引用 ${author}`;
  els["reply-bar-snippet"].textContent = summarizeParts(msg.parts);
  els["reply-bar"].hidden = false;
  if (state.voiceMode) setVoiceMode(false);
  els["composer-input"].focus();
}

function clearReplyDraft() {
  state.replyDraft = null;
  els["reply-bar"].hidden = true;
}

function renderDynamicSlashCommands() {
  const bar = els["slash-bar"];
  if (!bar) return;
  bar.querySelectorAll('[data-dynamic-cmd="1"]').forEach((n) => n.remove());
  const room = getRoom(state.activeRoomId);
  if (!room) return;
  const members = room.kind === "group"
    ? (Array.isArray(room.members) ? room.members : [])
    : (room.peer ? [room.peer] : []);
  const seen = new Set(["new", "stop", "model", "status"]);
  for (const m of members) {
    if (!m || m.enabled === false || !Array.isArray(m.commands)) continue;
    for (const c of m.commands) {
      const name = String(c?.name || "").trim().toLowerCase();
      if (!name || seen.has(name)) continue;
      seen.add(name);
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "slash-chip";
      chip.setAttribute("data-dynamic-cmd", "1");
      const strong = document.createElement("strong");
      strong.textContent = `/${name}`;
      const desc = document.createElement("span");
      desc.textContent = c.description || m.display_name || "Bot 命令";
      chip.append(strong, desc);
      chip.addEventListener("click", async () => {
        setSlashOpen(false);
        const usage = String(c.usage || `/${name}`).trim();
        if (usage.includes(" ") && els["composer-input"]) {
          els["composer-input"].value = `/${name} `;
          els["composer-input"].focus();
          updateSendButtonVisibility();
        } else {
          await sendParts([{ type: "text", text: `/${name}` }], {
            clearText: els["composer-input"]?.value.startsWith("/"),
          });
        }
      });
      bar.appendChild(chip);
    }
  }
}

function setSlashOpen(open) {
  state.slashOpen = Boolean(open);
  if (state.slashOpen) renderDynamicSlashCommands();
  els["slash-bar"].hidden = !state.slashOpen;
}

// ---------------------------------------------------------------------------
// M6-B: Model echo tracking & /model switcher sheet (T6.1)
// ---------------------------------------------------------------------------

function extractModelFromNoticeText(text) {
  const s = String(text || "");
  let m = /已切换模型为\s+([^\s─]+)/.exec(s);
  if (m) return m[1];
  m = /当前模型[:：]\s*([^\s─]+)/.exec(s);
  if (m) return m[1];
  m = /模型[:：]\s*([^\s|─]+)/.exec(s);
  if (m) return m[1];
  return null;
}

function recordModelHintFromMessage(roomId, msg) {
  if (!roomId || !msg || !Array.isArray(msg.parts)) return;
  for (const part of msg.parts) {
    if (part && part.type === "notice" && part.text) {
      const detected = extractModelFromNoticeText(part.text);
      if (detected) {
        state.lastKnownModelByRoom.set(roomId, detected);
        if (els["model-sheet"] && !els["model-sheet"].hidden && state.activeRoomId === roomId) {
          els["model-current-label"].textContent = detected;
        }
      }
    }
  }
}

function getRoomCurrentModel(roomId) {
  if (state.lastKnownModelByRoom.has(roomId)) {
    return state.lastKnownModelByRoom.get(roomId);
  }
  const msgs = state.messagesByRoom.get(roomId) || [];
  for (let i = msgs.length - 1; i >= 0; i -= 1) {
    const parts = Array.isArray(msgs[i]?.parts) ? msgs[i].parts : [];
    for (const part of parts) {
      if (part && part.type === "notice" && part.text) {
        const detected = extractModelFromNoticeText(part.text);
        if (detected) {
          state.lastKnownModelByRoom.set(roomId, detected);
          return detected;
        }
      }
    }
  }
  const room = getRoom(roomId);
  const metaModel = room?.peer?.meta?.current_model || room?.peer?.meta?.model;
  return typeof metaModel === "string" && metaModel.trim() ? metaModel.trim() : "默认 / 未查询";
}

function getRoomModelPresets(roomId) {
  const room = getRoom(roomId);
  const raw = room?.peer?.meta?.models;
  if (!Array.isArray(raw)) return [];
  return raw
    .map((entry) => {
      if (typeof entry === "string" && entry.trim()) {
        return { id: entry.trim(), label: entry.trim() };
      }
      if (entry && typeof entry === "object" && typeof entry.id === "string" && entry.id.trim()) {
        return { id: entry.id.trim(), label: String(entry.label || entry.id).trim() };
      }
      return null;
    })
    .filter(Boolean);
}

function openModelSheet() {
  const roomId = state.activeRoomId;
  if (!roomId || !els["model-sheet"]) return;
  setSlashOpen(false);
  closeDrawers();
  const current = getRoomCurrentModel(roomId);
  els["model-current-label"].textContent = current;
  els["model-custom-input"].value = "";

  const presetsEl = els["model-presets"];
  presetsEl.replaceChildren();
  const presets = getRoomModelPresets(roomId);
  if (presets.length) {
    for (const item of presets) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `model-preset-btn${item.id === current ? " is-active" : ""}`;
      btn.textContent = item.label;
      btn.addEventListener("click", async () => {
        closeModelSheet();
        await sendParts([{ type: "text", text: `/model ${item.id}` }], {
          clearText: els["composer-input"].value.startsWith("/"),
        });
      });
      presetsEl.appendChild(btn);
    }
  } else {
    const empty = document.createElement("p");
    empty.className = "model-preset-empty";
    empty.textContent = "未在 config.json -> agents[].meta.models 配置预设列表，可直接在下方手动输入模型名切换。";
    presetsEl.appendChild(empty);
  }
  els["model-sheet"].hidden = false;
}

function closeModelSheet() {
  if (els["model-sheet"]) els["model-sheet"].hidden = true;
}

// ---------------------------------------------------------------------------
// M6-B: Room message search panel (T6.2)
// ---------------------------------------------------------------------------

let searchDebounceTimer = 0;

function openSearchPanel() {
  if (!state.activeRoomId || !els["search-panel"]) return;
  state.searchOpen = true;
  setSlashOpen(false);
  closeDrawers();
  els["search-panel"].hidden = false;
  els["search-input"].focus();
}

function closeSearchPanel() {
  state.searchOpen = false;
  if (searchDebounceTimer) {
    clearTimeout(searchDebounceTimer);
    searchDebounceTimer = 0;
  }
  if (els["search-panel"]) els["search-panel"].hidden = true;
  if (els["search-input"]) els["search-input"].value = "";
  if (els["search-meta"]) els["search-meta"].hidden = true;
  if (els["search-results"]) els["search-results"].replaceChildren();
}

async function runRoomSearch(rawQuery) {
  const roomId = state.activeRoomId;
  const q = String(rawQuery || "").trim();
  const metaEl = els["search-meta"];
  const resultsEl = els["search-results"];
  if (!roomId || !resultsEl || !metaEl) return;

  resultsEl.replaceChildren();
  if (!q) {
    metaEl.hidden = true;
    return;
  }

  metaEl.textContent = "搜索中…";
  metaEl.hidden = false;

  try {
    const data = await api.searchMessages(roomId, q, { limit: 30 });
    if (state.activeRoomId !== roomId || !state.searchOpen) return;
    const matches = Array.isArray(data.results) ? data.results : [];
    const engineLabel = data.engine ? `（${data.engine}）` : "";
    metaEl.textContent = `找到 ${matches.length} 条结果${engineLabel}`;
    if (!matches.length) {
      const empty = document.createElement("div");
      empty.className = "search-empty";
      empty.textContent = "未找到匹配的消息";
      resultsEl.appendChild(empty);
      return;
    }
    const room = getRoom(roomId);
    for (const entry of matches) {
      const msg = entry.message;
      if (!msg) continue;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "search-result-item";

      const top = document.createElement("div");
      top.className = "search-result-top";
      const author = document.createElement("span");
      author.textContent =
        msg.sender_id === state.me?.id
          ? "我"
          : msg.sender_kind === "system"
            ? "系统"
            : getSenderDisplayName(room, msg.sender_id);
      const time = document.createElement("span");
      time.textContent = formatTimeShort(msg.created_at);
      top.append(author, time);

      const snippetEl = document.createElement("div");
      snippetEl.className = "search-result-snippet";
      snippetEl.appendChild(buildHighlightedSnippetFragment(entry.snippet || summarizeParts(msg.parts), q));

      btn.append(top, snippetEl);
      btn.addEventListener("click", async () => {
        closeSearchPanel();
        await jumpToMessage(msg.id, msg.seq);
      });
      resultsEl.appendChild(btn);
    }
  } catch (err) {
    metaEl.textContent = `搜索失败：${err.message || err}`;
  }
}

// ---------------------------------------------------------------------------
// Wave 1: Doc preview (.md/.txt), Reactions, Poke & Recent Stickers
// ---------------------------------------------------------------------------

const RECENT_STICKERS_TAB_ID = "__recent__";
const MAX_RECENT_STICKERS = 24;
const MAX_DOC_PREVIEW_BYTES = 1024 * 1024; // 1 MB

function renderDocPreviewContent() {
  const st = state.docPreviewState;
  const bodyEl = els["doc-preview-body"];
  const modeBtn = els["btn-doc-preview-mode"];
  if (!st || !bodyEl) return;

  bodyEl.replaceChildren();
  if (st.kind === "markdown") {
    if (modeBtn) {
      modeBtn.hidden = false;
      modeBtn.textContent = st.mode === "raw" ? "渲染" : "原文";
    }
    if (st.mode === "raw") {
      const pre = document.createElement("pre");
      pre.className = "doc-preview-raw";
      pre.textContent = st.text;
      bodyEl.appendChild(pre);
    } else {
      bodyEl.appendChild(
        renderMarkdownElement(st.text, {
          onCopy: (ok) => showToast(ok ? "代码已复制" : "复制失败"),
        })
      );
    }
  } else {
    if (modeBtn) modeBtn.hidden = true;
    const pre = document.createElement("pre");
    pre.className = "doc-preview-raw";
    pre.textContent = st.text;
    bodyEl.appendChild(pre);
  }
}

async function openDocPreview(part, kind) {
  if (!part?.asset_id || !els["doc-preview"]) return;
  const path = api.assetPath(part.asset_id);
  const name = part.name || "文档";
  const sizeBytes = Number(part.size_bytes) || 0;

  els["doc-preview-name"].textContent = name;
  els["doc-preview-meta"].textContent = `${kind === "markdown" ? "Markdown" : "纯文本"} · ${formatBytes(sizeBytes)}`;
  els["btn-doc-preview-mode"].hidden = true;
  const dl = els["doc-preview-download"];
  dl.href = api.useCookie ? api.buildUrl(path) : "#";
  dl.download = name;
  dl.onclick = (ev) => {
    ev.preventDefault();
    runDownloadWithFeedback(dl, {
      path,
      filename: name,
      api,
      onToast: (msg) => showToast(msg),
      compact: true,
    });
  };

  state.docPreviewState = { part, kind, text: "", mode: kind === "markdown" ? "rendered" : "raw" };
  els["doc-preview-body"].replaceChildren();
  const loading = document.createElement("div");
  loading.className = "doc-preview-state";
  loading.textContent = sizeBytes > MAX_DOC_PREVIEW_BYTES ? "文件较大，正在检查…" : "正在加载文档…";
  els["doc-preview-body"].appendChild(loading);
  els["doc-preview"].hidden = false;

  if (sizeBytes > MAX_DOC_PREVIEW_BYTES) {
    loading.textContent = `文件超过 ${formatBytes(MAX_DOC_PREVIEW_BYTES)} 预览上限，请点击右上角下载查看`;
    return;
  }
  try {
    const text = await api.fetchTextAsset(path, { maxBytes: MAX_DOC_PREVIEW_BYTES });
    if (!state.docPreviewState || state.docPreviewState.part.asset_id !== part.asset_id) return;
    state.docPreviewState.text = text;
    renderDocPreviewContent();
  } catch (err) {
    if (!state.docPreviewState || state.docPreviewState.part.asset_id !== part.asset_id) return;
    loading.textContent =
      err?.code === "preview_too_large"
        ? `文件超过 ${formatBytes(MAX_DOC_PREVIEW_BYTES)} 预览上限，请点击右上角下载查看`
        : "加载文档失败（可尝试下载查看）";
  }
}

function closeDocPreview() {
  state.docPreviewState = null;
  if (els["doc-preview"]) els["doc-preview"].hidden = true;
  if (els["doc-preview-body"]) els["doc-preview-body"].replaceChildren();
}

function applyMessageReactions(roomId, messageId, reactions) {
  const list = state.messagesByRoom.get(roomId);
  const nextReactions = Array.isArray(reactions) ? reactions : [];
  let updatedMsg = null;
  if (list) {
    const msg = list.find((m) => m.id === messageId);
    if (msg) {
      msg.reactions = nextReactions;
      updatedMsg = msg;
      upsertCachedMessage(roomId, msg);
    }
  }
  if (state.view === "chat" && state.activeRoomId === roomId) {
    const rowEl = els["messages-list"]?.querySelector(`[data-msg-id="${CSS.escape(messageId)}"]`);
    if (rowEl && updatedMsg) {
      updateReactionsInPlace(rowEl, updatedMsg, state.me?.id || "owner", (mid, em) =>
        handleToggleReaction(roomId, mid, em)
      );
    }
  }
}

async function handleToggleReaction(roomId, messageId, emoji) {
  if (!roomId || !messageId || !emoji) return;
  try {
    const res = await api.toggleReaction(roomId, messageId, emoji);
    if (res && Array.isArray(res.reactions)) {
      applyMessageReactions(roomId, messageId, res.reactions);
    }
  } catch (err) {
    showToast(err?.code === "message_retracted" ? "消息已撤回，无法回应" : `回应失败：${err?.code || err?.message || err}`);
  }
}

async function handlePoke(targetId, { wakeAgent = false } = {}) {
  const roomId = state.activeRoomId;
  const room = getRoom(roomId);
  if (!roomId || !room) return;
  const resolvedTarget = targetId || (room.kind === "dm" ? room.peer_id : "");
  if (!resolvedTarget || resolvedTarget === state.me?.id) return;
  triggerAvatarBounce(resolvedTarget);
  try {
    await api.poke(roomId, { targetId: resolvedTarget, wakeAgent });
  } catch (err) {
    if (err?.status === 429) {
      showToast("戳太快啦，先歇一会儿喵");
    } else {
      showToast(`戳一戳失败：${err?.code || err?.message || err}`);
    }
  }
}

function getValidRecentStickers() {
  const packs = state.stickers || [];
  if (!packs.length || !Array.isArray(state.recentStickers) || !state.recentStickers.length) {
    return [];
  }
  const index = new Map();
  for (const pack of packs) {
    for (const item of pack.items || []) {
      index.set(`${pack.id}::${item.file}`, { pack: pack.id, item });
    }
  }
  const valid = [];
  for (const rec of state.recentStickers) {
    if (!rec || !rec.pack || !rec.file) continue;
    const hit = index.get(`${rec.pack}::${rec.file}`);
    if (hit) valid.push(hit);
  }
  return valid;
}

function recordRecentSticker(packId, item) {
  if (!packId || !item?.file) return;
  const key = `${packId}::${item.file}`;
  const current = Array.isArray(state.recentStickers) ? state.recentStickers : [];
  const filtered = current.filter((r) => `${r.pack}::${r.file}` !== key);
  filtered.unshift({
    pack: packId,
    id: item.id || item.file,
    file: item.file,
    label: item.label || item.id || "",
    last_used_at: Date.now(),
  });
  state.recentStickers = filtered.slice(0, MAX_RECENT_STICKERS);
  setMeta("recent_stickers", state.recentStickers);
}

// ---------------------------------------------------------------------------
// M6-B: Long-press / context menu, retract & forward (T6.2)
// ---------------------------------------------------------------------------

function openMsgMenu(msg) {
  if (!msg || msg.retracted || msg._optimistic || !els["msg-menu"]) return;
  state.menuMessage = msg;
  const roomId = state.activeRoomId;
  const room = getRoom(roomId);
  els["msg-menu-preview"].textContent = summarizeParts(msg.parts) || "[消息]";

  const rxWrap = els["msg-menu-reactions"];
  if (rxWrap) {
    rxWrap.replaceChildren();
    const existing = Array.isArray(msg.reactions) ? msg.reactions : [];
    const myId = state.me?.id || "owner";
    for (const emoji of REACTION_EMOJIS) {
      const hit = existing.find((r) => r && r.emoji === emoji);
      const isActive = Boolean(hit && Array.isArray(hit.principal_ids) && hit.principal_ids.includes(myId));
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `menu-reaction-btn${isActive ? " is-active" : ""}`;
      btn.textContent = emoji;
      btn.setAttribute("aria-label", `回应 ${emoji}`);
      btn.addEventListener("click", async () => {
        closeMsgMenu();
        await handleToggleReaction(roomId, msg.id, emoji);
      });
      rxWrap.appendChild(btn);
    }
  }

  const copyText = extractCopyableText(msg);
  els["btn-menu-copy"].hidden = !copyText;
  if (els["btn-menu-bookmark-label"]) {
    els["btn-menu-bookmark-label"].textContent = state.bookmarkedMsgIds.has(msg.id) ? "取消收藏" : "收藏消息";
  }
  const isSelf = msg.sender_id === state.me?.id;
  els["btn-menu-retract"].hidden = !isSelf;

  const pokeBtn = els["btn-menu-poke"];
  const pokeWakeBtn = els["btn-menu-poke-wake"];
  if (pokeBtn) pokeBtn.hidden = isSelf || msg.sender_kind === "system";
  const senderMember =
    room?.kind === "group" && Array.isArray(room.members)
      ? room.members.find((m) => m?.id === msg.sender_id)
      : room?.peer;
  const isTargetAgent = !isSelf && (msg.sender_kind === "agent" || senderMember?.kind === "agent");
  if (pokeWakeBtn) pokeWakeBtn.hidden = !isTargetAgent;

  const forwardable = buildForwardParts(msg).length > 0;
  els["btn-menu-forward"].hidden = !forwardable;
  els["msg-menu"].hidden = false;
}

function closeMsgMenu() {
  state.menuMessage = null;
  if (els["msg-menu"]) els["msg-menu"].hidden = true;
}

function buildForwardParts(msg) {
  const parts = Array.isArray(msg?.parts) ? msg.parts : [];
  const out = [];
  for (const p of parts) {
    if (!p || typeof p !== "object") continue;
    if (p.type === "text" && p.text) {
      out.push({ type: "text", text: String(p.text) });
    } else if (p.type === "image" && p.asset_id) {
      const next = { type: "image", asset_id: p.asset_id, name: p.name };
      if (p.width != null) next.width = p.width;
      if (p.height != null) next.height = p.height;
      out.push(next);
    } else if (p.type === "file" && p.asset_id) {
      out.push({ type: "file", asset_id: p.asset_id, name: p.name });
    } else if (p.type === "voice" && p.asset_id) {
      out.push({
        type: "voice",
        asset_id: p.asset_id,
        duration_ms: p.duration_ms ?? null,
        stt_status: p.stt_status || "disabled",
        transcript: p.transcript ?? null,
      });
    } else if (p.type === "sticker" && p.pack && p.file) {
      out.push({
        type: "sticker",
        pack: p.pack,
        file: p.file,
        id: p.id,
        label: p.label,
      });
    }
  }
  return out;
}

async function handleRetractMessage(msg) {
  const roomId = state.activeRoomId;
  if (!roomId || !msg?.id) return;
  try {
    const res = await api.retractMessage(roomId, msg.id);
    if (res?.message) {
      const { message: stored } = upsertMessage(roomId, res.message, { preserveReplyPreview: true });
      upsertCachedMessage(roomId, stored);
      const room = getRoom(roomId);
      if (room && room.last_message && room.last_message.id === stored.id) {
        room.last_message = stored;
        renderRoomsList();
        setMeta("rooms", state.rooms);
      }
      if (state.activeRoomId === roomId) {
        appendOrPatchMessageEl(roomId, stored);
      }
    }
    showToast("已撤回消息");
  } catch (err) {
    showToast(`撤回失败：${err.message || err}`);
  }
}

function openForwardSheet(msg) {
  if (!msg || !els["forward-sheet"]) return;
  state.forwardMessage = msg;
  const listEl = els["forward-rooms-list"];
  listEl.replaceChildren();
  if (!state.rooms.length) {
    const empty = document.createElement("div");
    empty.className = "search-empty";
    empty.textContent = "暂无可转发的会话房间";
    listEl.appendChild(empty);
  } else {
    for (const room of state.rooms) {
      const isGroup = room.kind === "group";
      const displayLabel = isGroup ? room.name || "群聊" : room.peer?.display_name || room.peer_id || "好友";
      const peerObj = isGroup
        ? { id: room.id, display_name: displayLabel, avatar_emoji: "👥" }
        : room.peer || { display_name: displayLabel };
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "forward-room-btn";
      btn.appendChild(createAvatarEl(peerObj, api, { small: true }));
      const nameEl = document.createElement("span");
      nameEl.className = "forward-room-name";
      nameEl.textContent = displayLabel;
      btn.appendChild(nameEl);
      btn.addEventListener("click", async () => {
        const targetRoomId = room.id;
        const parts = buildForwardParts(state.forwardMessage);
        closeForwardSheet();
        if (!parts.length) {
          showToast("该消息暂无可转发内容");
          return;
        }
        try {
          const res = await api.sendMessage(targetRoomId, { parts });
          if (res?.message) {
            const { message: stored } = upsertMessage(targetRoomId, res.message);
            upsertCachedMessage(targetRoomId, stored);
            room.last_seq = Math.max(Number(room.last_seq) || 0, Number(stored.seq) || 0);
            room.last_message = stored;
            renderRoomsList();
            setMeta("rooms", state.rooms);
            if (state.activeRoomId === targetRoomId) {
              appendOrPatchMessageEl(targetRoomId, stored);
              scrollToBottom(true);
            }
          }
          showToast(`已转发到「${displayLabel}」`);
        } catch (err) {
          showToast(`转发失败：${err.message || err}`);
        }
      });
      listEl.appendChild(btn);
    }
  }
  els["forward-sheet"].hidden = false;
}

function closeForwardSheet() {
  state.forwardMessage = null;
  if (els["forward-sheet"]) els["forward-sheet"].hidden = true;
}

function closeDrawers() {
  state.openDrawer = null;
  els["drawer-attach"].hidden = true;
  els["drawer-sticker"].hidden = true;
}

function toggleDrawer(name) {
  if (state.openDrawer === name) {
    closeDrawers();
    return;
  }
  state.openDrawer = name;
  els["drawer-attach"].hidden = name !== "attach";
  els["drawer-sticker"].hidden = name !== "sticker";
  if (name === "sticker") {
    ensureStickersLoaded();
  }
}

function setVoiceMode(enabled) {
  state.voiceMode = Boolean(enabled);
  els["composer-input"].hidden = state.voiceMode;
  els["btn-hold-talk"].hidden = !state.voiceMode;
  const iconWrap = els["btn-voice-toggle"].querySelector("[data-icon]");
  if (iconWrap) {
    iconWrap.setAttribute("data-icon", state.voiceMode ? "keyboard" : "mic");
    hydrateIcons(els["btn-voice-toggle"]);
  }
  updateSendButtonVisibility();
}

function getRoomDrafts(roomId = state.activeRoomId) {
  if (!roomId) return [];
  if (!state.draftsByRoom.has(roomId)) {
    state.draftsByRoom.set(roomId, []);
  }
  return state.draftsByRoom.get(roomId);
}

function addRoomDraft(roomId, item) {
  const list = getRoomDrafts(roomId);
  list.push(item);
  if (state.activeRoomId === roomId) {
    renderDraftBar();
    updateSendButtonVisibility();
  }
}

function removeRoomDraft(roomId, draftId) {
  const list = state.draftsByRoom.get(roomId);
  if (!list) return;
  const idx = list.findIndex((d) => d.id === draftId);
  if (idx === -1) return;
  const [removed] = list.splice(idx, 1);
  if (removed?.previewUrl) {
    URL.revokeObjectURL(removed.previewUrl);
  }
  if (state.activeRoomId === roomId) {
    renderDraftBar();
    updateSendButtonVisibility();
  }
}

function clearRoomDrafts(roomId) {
  const list = state.draftsByRoom.get(roomId);
  if (!list) return;
  for (const d of list) {
    if (d?.previewUrl) URL.revokeObjectURL(d.previewUrl);
  }
  state.draftsByRoom.set(roomId, []);
  if (state.activeRoomId === roomId) {
    renderDraftBar();
    updateSendButtonVisibility();
  }
}

function renderDraftBar() {
  const bar = els["draft-bar"];
  if (!bar) return;
  const drafts = getRoomDrafts(state.activeRoomId);
  bar.replaceChildren();
  if (!drafts.length) {
    bar.hidden = true;
    return;
  }
  const roomId = state.activeRoomId;
  for (const draft of drafts) {
    const item = document.createElement("div");
    item.className = `draft-item ${draft.kind === "image" ? "is-image" : "is-file"}`;

    if (draft.kind === "image") {
      const img = document.createElement("img");
      img.className = "draft-thumb";
      img.src = draft.previewUrl || "";
      img.alt = draft.part.name || "图片";
      img.decoding = "async";
      item.appendChild(img);
    } else {
      const ext = String(draft.part.name || "").split(".").pop();
      const badge = document.createElement("span");
      badge.className = "draft-file-badge";
      badge.textContent = ext && ext.length <= 5 ? ext.toUpperCase() : "FILE";
      const meta = document.createElement("div");
      meta.className = "draft-file-meta";
      const nameEl = document.createElement("span");
      nameEl.className = "draft-file-name";
      nameEl.textContent = draft.part.name || "未命名文件";
      const sizeEl = document.createElement("span");
      sizeEl.className = "draft-file-size";
      sizeEl.textContent = formatBytes(draft.part.size_bytes);
      meta.append(nameEl, sizeEl);
      item.append(badge, meta);
    }

    const removeBtn = document.createElement("button");
    removeBtn.type = "button";
    removeBtn.className = "draft-remove-btn";
    removeBtn.setAttribute("aria-label", "移除附件");
    removeBtn.textContent = "×";
    removeBtn.addEventListener("click", () => removeRoomDraft(roomId, draft.id));
    item.appendChild(removeBtn);
    bar.appendChild(item);
  }
  bar.hidden = false;
}

function updateSendButtonVisibility() {
  const hasText = !state.voiceMode && els["composer-input"].value.trim().length > 0;
  const hasDrafts = !state.voiceMode && getRoomDrafts(state.activeRoomId).length > 0;
  const showSend = hasText || hasDrafts;
  els["btn-send"].hidden = !showSend;
  els["btn-attach-toggle"].hidden = showSend;
}

let composerResizeRaf = 0;
let composerWatchTimer = 0;
let lastComposerValue = "";
let lastComposerWidth = 0;
let lastComposerRawHeight = 0;

function autoResizeComposer() {
  const ta = els["composer-input"];
  if (!ta) return;
  ta.style.height = "0px";
  const borderY = Math.max(0, ta.offsetHeight - ta.clientHeight);
  const rawHeight = ta.scrollHeight + borderY;
  const nextHeight = Math.min(120, Math.max(40, rawHeight));
  ta.style.height = `${nextHeight}px`;
  ta.style.overflowY = rawHeight > 120 ? "auto" : "hidden";
  lastComposerValue = ta.value;
  lastComposerWidth = ta.clientWidth;
  lastComposerRawHeight = rawHeight;
}

function queueComposerResize() {
  autoResizeComposer();
  if (composerResizeRaf) cancelAnimationFrame(composerResizeRaf);
  composerResizeRaf = requestAnimationFrame(() => {
    composerResizeRaf = 0;
    autoResizeComposer();
  });
}

function syncComposerState({ forceResize = false } = {}) {
  const ta = els["composer-input"];
  if (!ta) return;
  updateSendButtonVisibility();
  const val = ta.value;
  if (val === "/") {
    setSlashOpen(true);
  } else if (!val.startsWith("/")) {
    setSlashOpen(false);
  }
  updateMentionMenu();
  if (forceResize) {
    queueComposerResize();
    return;
  }
  const prevHeight = ta.style.height;
  ta.style.height = "0px";
  const borderY = Math.max(0, ta.offsetHeight - ta.clientHeight);
  const rawHeight = ta.scrollHeight + borderY;
  ta.style.height = prevHeight;
  if (
    val !== lastComposerValue ||
    ta.clientWidth !== lastComposerWidth ||
    rawHeight !== lastComposerRawHeight
  ) {
    queueComposerResize();
  }
}

function startComposerWatch() {
  if (composerWatchTimer) return;
  composerWatchTimer = setInterval(() => {
    const ta = els["composer-input"];
    if (!ta || state.view !== "chat" || document.activeElement !== ta || state.voiceMode) {
      stopComposerWatch();
      return;
    }
    syncComposerState({ forceResize: false });
  }, 120);
}

function stopComposerWatch() {
  if (composerWatchTimer) {
    clearInterval(composerWatchTimer);
    composerWatchTimer = 0;
  }
}

async function dispatchOutboxItem(item, { silentOffline = false } = {}) {
  if (!item || !item.client_msg_id || !item.room_id) return { ok: false, stopQueue: false };
  const roomId = item.room_id;

  // Check if already confirmed locally (e.g. arrived via WS before retry started).
  const confirmedList = state.messagesByRoom.get(roomId) || [];
  const alreadyConfirmed = confirmedList.find((m) => m.client_msg_id === item.client_msg_id);
  if (alreadyConfirmed) {
    reconcileOutboxWithConfirmed(roomId, alreadyConfirmed);
    if (state.activeRoomId === roomId) {
      appendOrPatchMessageEl(roomId, alreadyConfirmed);
    }
    return { ok: true, stopQueue: false };
  }

  item.status = "sending";
  item.error = null;
  await putOutboxItem(item);
  if (state.activeRoomId === roomId) {
    appendOrPatchMessageEl(roomId, outboxItemToRenderMsg(item));
  }

  try {
    // Handle failed un-uploaded media retry when user clicks red `!`.
    if (item.kind === "pending_upload") {
      const blobInfo = state.pendingUploadBlobs.get(item.client_msg_id);
      if (!blobInfo || !blobInfo.file) {
        item.status = "failed";
        item.error = "blob_missing";
        await putOutboxItem(item);
        if (state.activeRoomId === roomId) {
          appendOrPatchMessageEl(roomId, outboxItemToRenderMsg(item));
        }
        if (!silentOffline) showToast("原文件已释放，请删除后重新选择发送");
        return { ok: false, stopQueue: false };
      }

      const uploaded = await api.uploadAsset(blobInfo.file, blobInfo.filename, {
        width: blobInfo.dims?.width,
        height: blobInfo.dims?.height,
        durationMs: blobInfo.durationMs,
      });

      let nextPart;
      if (blobInfo.kind === "image") {
        nextPart = {
          type: "image",
          asset_id: uploaded.asset_id,
          name: uploaded.original_name,
          width: uploaded.width,
          height: uploaded.height,
        };
      } else if (blobInfo.kind === "voice") {
        nextPart = {
          type: "voice",
          asset_id: uploaded.asset_id,
          duration_ms: blobInfo.durationMs,
        };
      } else {
        nextPart = {
          type: "file",
          asset_id: uploaded.asset_id,
          name: uploaded.original_name,
          size_bytes: uploaded.size_bytes,
          mime_type: uploaded.mime_type,
        };
      }
      item.parts = [nextPart];
      item.kind = "message";
      await putOutboxItem(item);
    }

    const res = await api.sendMessage(roomId, {
      parts: item.parts,
      replyToId: item.reply_to_id || null,
      clientMsgId: item.client_msg_id,
    });
    const msg = res.message;
    if (res.reply_preview !== undefined) {
      msg.reply_preview = res.reply_preview;
    }

    const { message: stored } = upsertMessage(roomId, msg);
    reconcileOutboxWithConfirmed(roomId, stored);
    upsertCachedMessage(roomId, stored);

    const room = getRoom(roomId);
    if (room) {
      room.last_seq = Math.max(Number(room.last_seq) || 0, Number(stored.seq) || 0);
      room.last_read_seq = Math.max(Number(room.last_read_seq) || 0, Number(stored.seq) || 0);
      room.unread_count = 0;
      room.last_message = stored;
      renderRoomsList();
      setMeta("rooms", state.rooms);
    }
    if (state.activeRoomId === roomId) {
      appendOrPatchMessageEl(roomId, stored);
    }
    if (state.offlineMode) {
      setConnState(state.wsConnected, { offlineMode: false });
    }
    return { ok: true, stopQueue: false, res };
  } catch (err) {
    if (err && err.status === 401) {
      return { ok: false, stopQueue: true };
    }
    const networkErr = isNetworkOrServerError(err);
    item.status = "failed";
    item.retry_count = (Number(item.retry_count) || 0) + 1;
    item.error = networkErr ? (err?.code || "network_error") : (err?.code || err?.message || "send_failed");
    await putOutboxItem(item);
    if (state.activeRoomId === roomId) {
      appendOrPatchMessageEl(roomId, outboxItemToRenderMsg(item));
    }
    if (networkErr) {
      setConnState(false, { offlineMode: true });
      if (!silentOffline) showToast("当前网络异常，已加入待重发队列");
      return { ok: false, stopQueue: true };
    }
    if (!silentOffline) showToast(`发送失败：${err.message || err}`);
    return { ok: false, stopQueue: false };
  }
}

async function flushOutbox() {
  if (state.flushingOutbox || !state.me) return;
  state.flushingOutbox = true;
  try {
    const queued = [];
    for (const list of state.outboxByRoom.values()) {
      for (const item of list) {
        if (item.kind !== "pending_upload") {
          queued.push(item);
        }
      }
    }
    queued.sort((a, b) => (Number(a.created_at) || 0) - (Number(b.created_at) || 0));
    for (const item of queued) {
      const outcome = await dispatchOutboxItem(item, { silentOffline: true });
      if (outcome.stopQueue) break;
    }
  } finally {
    state.flushingOutbox = false;
  }
}

async function retryOutboxMessage(msg) {
  if (!msg?.client_msg_id || !msg?.room_id) return;
  const list = state.outboxByRoom.get(msg.room_id) || [];
  const item = list.find((it) => it.client_msg_id === msg.client_msg_id);
  if (!item) return;
  await dispatchOutboxItem(item, { silentOffline: false });
}

async function discardOutboxMessage(msg) {
  if (!msg?.client_msg_id || !msg?.room_id) return;
  const roomId = msg.room_id;
  const list = state.outboxByRoom.get(roomId);
  if (list) {
    const idx = list.findIndex((it) => it.client_msg_id === msg.client_msg_id);
    if (idx >= 0) list.splice(idx, 1);
  }
  const blobInfo = state.pendingUploadBlobs.get(msg.client_msg_id);
  if (blobInfo) {
    if (blobInfo.previewUrl) {
      try {
        URL.revokeObjectURL(blobInfo.previewUrl);
      } catch {
        // Ignore
      }
    }
    state.pendingUploadBlobs.delete(msg.client_msg_id);
  }
  await deleteOutboxItem(msg.client_msg_id);
  if (state.activeRoomId === roomId) {
    const row = els["messages-list"].querySelector(
      `[data-client-msg-id="${CSS.escape(msg.client_msg_id)}"]`
    );
    if (row) {
      const tempId = row.dataset.msgId;
      row.remove();
      if (tempId) {
        const sep = els["messages-list"].querySelector(
          `.msg-time-sep[data-sep-for="${CSS.escape(tempId)}"]`
        );
        if (sep) sep.remove();
      }
    }
  }
}

async function queueFailedUpload(roomId, { kind, file, filename, dims, durationMs, previewUrl, part }) {
  const clientMsgId = generateClientMsgId();
  const item = {
    client_msg_id: clientMsgId,
    room_id: roomId,
    parts: [part],
    reply_to_id: null,
    reply_preview: null,
    sender_id: state.me?.id || "owner",
    sender_kind: "human",
    status: "failed",
    error: "upload_failed",
    created_at: Date.now(),
    retry_count: 0,
    kind: "pending_upload",
  };
  state.pendingUploadBlobs.set(clientMsgId, {
    kind,
    file,
    filename,
    dims,
    durationMs,
    previewUrl: previewUrl || null,
  });
  getRoomOutbox(roomId).push(item);
  await putOutboxItem(item);
  if (state.activeRoomId === roomId) {
    appendOrPatchMessageEl(roomId, outboxItemToRenderMsg(item));
    scrollToBottom(true);
  }
  updateRoomPreviewWithOptimistic(roomId, item);
}

async function sendParts(parts, { clearText = false } = {}) {
  const roomId = state.activeRoomId;
  if (!roomId) return;
  const replyMsg = state.replyDraft;
  const replyToId = replyMsg?.id || null;
  const replyPreview = replyMsg
    ? {
        id: replyMsg.id,
        seq: replyMsg.seq,
        sender_id: replyMsg.sender_id,
        sender_kind: replyMsg.sender_kind,
        retracted: Boolean(replyMsg.retracted),
        snippet: summarizeParts(replyMsg.parts),
      }
    : null;
  const clientMsgId = generateClientMsgId();

  if (clearText) {
    els["composer-input"].value = "";
    autoResizeComposer();
    updateSendButtonVisibility();
    setSlashOpen(false);
  }
  clearReplyDraft();

  const item = {
    client_msg_id: clientMsgId,
    room_id: roomId,
    parts,
    reply_to_id: replyToId,
    reply_preview: replyPreview,
    sender_id: state.me?.id || "owner",
    sender_kind: "human",
    status: "sending",
    error: null,
    created_at: Date.now(),
    retry_count: 0,
    kind: "message",
  };

  getRoomOutbox(roomId).push(item);
  await putOutboxItem(item);

  // Immediately render optimistic sending bubble.
  if (state.activeRoomId === roomId) {
    appendOrPatchMessageEl(roomId, outboxItemToRenderMsg(item));
    scrollToBottom(true);
  }
  updateRoomPreviewWithOptimistic(roomId, item);

  const outcome = await dispatchOutboxItem(item, { silentOffline: false });
  return outcome.res || null;
}

// ---------------------------------------------------------------------------
// M6-C2: @ mention autocomplete menu & structured mention tokenization (T6.5)
// ---------------------------------------------------------------------------

function getRoomMentionMap(roomId) {
  let map = state.selectedMentionsByRoom.get(roomId);
  if (!map) {
    map = new Map();
    state.selectedMentionsByRoom.set(roomId, map);
  }
  return map;
}

function closeMentionMenu() {
  state.mentionOpen = false;
  state.mentionStartIdx = -1;
  state.mentionCursorIdx = -1;
  if (els["mention-menu"]) {
    els["mention-menu"].hidden = true;
    els["mention-menu"].replaceChildren();
  }
}

function insertMentionOption(option) {
  const ta = els["composer-input"];
  const roomId = state.activeRoomId;
  if (!ta || !roomId || !option) return;
  const val = ta.value;
  const start = state.mentionStartIdx >= 0 ? state.mentionStartIdx : val.length;
  const end = state.mentionCursorIdx >= start ? state.mentionCursorIdx : start;
  const token = `@${option.label} `;
  ta.value = val.slice(0, start) + token + val.slice(end);
  const nextCaret = start + token.length;
  getRoomMentionMap(roomId).set(option.label, {
    target_id: option.target_id,
    label: option.label,
  });
  closeMentionMenu();
  ta.focus();
  try {
    ta.setSelectionRange(nextCaret, nextCaret);
  } catch {
    // Ignore
  }
  syncComposerState({ forceResize: true });
}

function updateMentionMenu() {
  const menuEl = els["mention-menu"];
  const ta = els["composer-input"];
  const room = getRoom(state.activeRoomId);
  if (!menuEl || !ta || !room || room.kind !== "group" || state.voiceMode) {
    closeMentionMenu();
    return;
  }
  const cursor = typeof ta.selectionStart === "number" ? ta.selectionStart : ta.value.length;
  const before = ta.value.slice(0, cursor);
  const match = /(?:^|\s)@([^\s@]{0,24})$/.exec(before);
  if (!match) {
    closeMentionMenu();
    return;
  }
  const query = match[1].toLowerCase();
  const atIndex = before.lastIndexOf("@");
  const members = Array.isArray(room.members) ? room.members : [];
  const options = [];
  for (const m of members) {
    if (!m || !m.id || m.id === state.me?.id || m.kind === "system" || m.enabled === false) continue;
    const label = m.display_name || m.id;
    if (!query || label.toLowerCase().includes(query) || m.id.toLowerCase().includes(query)) {
      options.push({
        target_id: m.id,
        label,
        emoji: m.avatar_emoji || "",
        avatar_asset_id: m.avatar_asset_id || "",
        sub: m.id,
      });
    }
  }
  if (!query || "全体成员".includes(query) || "all".includes(query)) {
    options.push({ target_id: "all", label: "全体成员", emoji: "📣", avatar_asset_id: "", sub: "all" });
  }
  if (!options.length) {
    closeMentionMenu();
    return;
  }

  state.mentionOpen = true;
  state.mentionStartIdx = atIndex;
  state.mentionCursorIdx = cursor;
  menuEl.replaceChildren();
  for (const opt of options) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "mention-item";
    btn.setAttribute("role", "option");
    btn.appendChild(
      createAvatarEl(
        { id: opt.target_id, display_name: opt.label, avatar_emoji: opt.emoji, avatar_asset_id: opt.avatar_asset_id },
        api,
        { small: true }
      )
    );
    const nameEl = document.createElement("span");
    nameEl.textContent = `@${opt.label}`;
    const subEl = document.createElement("span");
    subEl.className = "mention-item-sub";
    subEl.textContent = opt.sub;
    btn.append(nameEl, subEl);
    btn.addEventListener("pointerdown", (ev) => {
      // Prevent textarea blur on tap so caret position stays clean.
      ev.preventDefault();
      insertMentionOption(opt);
    });
    menuEl.appendChild(btn);
  }
  menuEl.hidden = false;
}

function buildTextAndMentionParts(roomId, rawText) {
  const room = getRoom(roomId);
  const mentionMap = new Map(getRoomMentionMap(roomId));
  // Also recognize explicit @DisplayName tokens for current group members automatically.
  if (room?.kind === "group" && Array.isArray(room.members)) {
    for (const m of room.members) {
      if (!m || !m.id || m.id === state.me?.id) continue;
      if (m.display_name && !mentionMap.has(m.display_name)) {
        mentionMap.set(m.display_name, { target_id: m.id, label: m.display_name });
      }
    }
    if (!mentionMap.has("全体成员")) {
      mentionMap.set("全体成员", { target_id: "all", label: "全体成员" });
    }
  }
  if (!mentionMap.size || !rawText.includes("@")) {
    return [{ type: "text", text: rawText }];
  }

  const labels = Array.from(mentionMap.keys()).sort((a, b) => b.length - a.length);
  const escaped = labels.map((l) => l.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  const pattern = new RegExp(`@(${escaped.join("|")})(?=$|[\\s,，。!！?？/])`, "g");
  const parts = [];
  let cursor = 0;
  let match;
  while ((match = pattern.exec(rawText)) !== null) {
    if (match.index > cursor) {
      const chunk = rawText.slice(cursor, match.index);
      if (chunk.length > 0) parts.push({ type: "text", text: chunk });
    }
    const meta = mentionMap.get(match[1]);
    if (meta) {
      parts.push({ type: "mention", target_id: meta.target_id, label: meta.label });
    }
    cursor = match.index + match[0].length;
  }
  if (cursor < rawText.length) {
    parts.push({ type: "text", text: rawText.slice(cursor) });
  }
  // Never leave only whitespace text parts alongside mentions.
  const filtered = parts.filter((p) => p.type !== "text" || p.text.trim().length > 0 || parts.length === 1);
  return filtered.length ? filtered : [{ type: "text", text: rawText }];
}

async function handleSendText() {
  const roomId = state.activeRoomId;
  if (!roomId) return;
  const text = els["composer-input"].value.trim();
  const drafts = [...getRoomDrafts(roomId)];
  if (!text && !drafts.length) return;
  closeMentionMenu();

  const parts = [];
  if (text) {
    parts.push(...buildTextAndMentionParts(roomId, text));
  }
  for (const d of drafts) {
    parts.push(d.part);
  }
  state.selectedMentionsByRoom.delete(roomId);
  await sendParts(parts, { clearText: Boolean(text) });
  if (drafts.length) {
    clearRoomDrafts(roomId);
  }
}

function readImageDimensions(file) {
  return new Promise((resolve) => {
    const url = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => {
      const dims = { width: img.naturalWidth || undefined, height: img.naturalHeight || undefined };
      URL.revokeObjectURL(url);
      resolve(dims);
    };
    img.onerror = () => {
      URL.revokeObjectURL(url);
      resolve({});
    };
    img.src = url;
  });
}

async function handleImageFiles(fileList) {
  const roomId = state.activeRoomId;
  const files = Array.from(fileList || []).filter((f) => f && f.size >= 0);
  if (!roomId || !files.length) return;
  closeDrawers();
  if (state.voiceMode) setVoiceMode(false);
  for (const file of files) {
    updateUploadStatus(1, `正在上传图片 ${file.name || ""}…`);
    try {
      const dims = await readImageDimensions(file);
      const uploaded = await api.uploadAsset(file, file.name || `photo_${Date.now()}.png`, dims);
      const previewUrl = URL.createObjectURL(file);
      addRoomDraft(roomId, {
        id: `d_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`,
        kind: "image",
        previewUrl,
        part: {
          type: "image",
          asset_id: uploaded.asset_id,
          name: uploaded.original_name,
          width: uploaded.width,
          height: uploaded.height,
        },
      });
    } catch (err) {
      if (err.status === 413) {
        const limitBytes = Number(err.payload?.max_upload_bytes) || 0;
        showToast(
          limitBytes > 0
            ? `图片超出大小上限（当前上限 ${formatBytes(limitBytes)}）`
            : "图片超出大小上限"
        );
      } else {
        const previewUrl = URL.createObjectURL(file);
        await queueFailedUpload(roomId, {
          kind: "image",
          file,
          filename: file.name || `photo_${Date.now()}.png`,
          dims: {},
          previewUrl,
          part: {
            type: "image",
            name: file.name || "图片",
          },
        });
        showToast("图片上传失败，点击红感叹号可重试");
      }
    } finally {
      updateUploadStatus(-1);
    }
  }
}

async function handleGenericFiles(fileList) {
  const roomId = state.activeRoomId;
  const files = Array.from(fileList || []);
  if (!roomId || !files.length) return;
  closeDrawers();
  if (state.voiceMode) setVoiceMode(false);
  for (const file of files) {
    updateUploadStatus(1, `正在上传文件 ${file.name}…`);
    try {
      const uploaded = await api.uploadAsset(file, file.name || "file");
      addRoomDraft(roomId, {
        id: `d_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`,
        kind: "file",
        part: {
          type: "file",
          asset_id: uploaded.asset_id,
          name: uploaded.original_name,
          size_bytes: uploaded.size_bytes,
          mime_type: uploaded.mime_type,
        },
      });
    } catch (err) {
      if (err.status === 413) {
        const limitBytes = Number(err.payload?.max_upload_bytes) || 0;
        showToast(
          limitBytes > 0
            ? `文件超出大小上限（当前上限 ${formatBytes(limitBytes)}）`
            : "文件超出大小上限"
        );
      } else {
        await queueFailedUpload(roomId, {
          kind: "file",
          file,
          filename: file.name || "file",
          part: {
            type: "file",
            name: file.name || "file",
            size_bytes: file.size || 0,
            mime_type: file.type || "application/octet-stream",
          },
        });
        showToast("文件上传失败，点击红感叹号可重试");
      }
    } finally {
      updateUploadStatus(-1);
    }
  }
}

// Stickers (T2.6 + Wave 1 recent tab)
async function ensureStickersLoaded() {
  if (state.stickers !== null) {
    if (!state.activeStickerPack) {
      state.activeStickerPack =
        getValidRecentStickers().length > 0 ? RECENT_STICKERS_TAB_ID : state.stickers[0]?.id || null;
    }
    renderStickerDrawer();
    return;
  }
  els["sticker-grid"].replaceChildren();
  const loading = document.createElement("div");
  loading.className = "sticker-empty";
  loading.textContent = "加载表情包中…";
  els["sticker-grid"].appendChild(loading);

  try {
    const [data, cachedRecent] = await Promise.all([
      api.listStickers(),
      getMeta("recent_stickers").catch(() => null),
    ]);
    if (Array.isArray(cachedRecent) && !state.recentStickers.length) {
      state.recentStickers = cachedRecent;
    }
    state.stickers = Array.isArray(data.packs) ? data.packs : [];
    state.activeStickerPack =
      getValidRecentStickers().length > 0 ? RECENT_STICKERS_TAB_ID : state.stickers[0]?.id || null;
    setMeta("stickers", state.stickers);
  } catch {
    state.stickers = [];
    state.activeStickerPack = null;
  }
  renderStickerDrawer();
}

function renderStickerDrawer() {
  const tabsEl = els["sticker-tabs"];
  const gridEl = els["sticker-grid"];
  tabsEl.replaceChildren();
  gridEl.replaceChildren();

  const packs = state.stickers || [];
  if (!packs.length) {
    const empty = document.createElement("div");
    empty.className = "sticker-empty";
    empty.textContent = "暂无可用表情包（可在 data/config.json 的 stickers 中挂载目录）";
    gridEl.appendChild(empty);
    return;
  }

  const recentEntries = getValidRecentStickers();
  const showingRecent =
    state.activeStickerPack === RECENT_STICKERS_TAB_ID ||
    (!state.activeStickerPack && recentEntries.length > 0);

  if (recentEntries.length > 0) {
    const recentTab = document.createElement("button");
    recentTab.type = "button";
    recentTab.className = `sticker-tab${showingRecent ? " is-active" : ""}`;
    recentTab.textContent = `最近 (${recentEntries.length})`;
    recentTab.addEventListener("click", () => {
      state.activeStickerPack = RECENT_STICKERS_TAB_ID;
      renderStickerDrawer();
    });
    tabsEl.appendChild(recentTab);
  }

  for (const pack of packs) {
    const tab = document.createElement("button");
    tab.type = "button";
    tab.className = `sticker-tab${!showingRecent && pack.id === state.activeStickerPack ? " is-active" : ""}`;
    tab.textContent = `${pack.name || pack.id} (${pack.count ?? pack.items?.length ?? 0})`;
    tab.addEventListener("click", () => {
      state.activeStickerPack = pack.id;
      renderStickerDrawer();
    });
    tabsEl.appendChild(tab);
  }

  const entriesToRender = showingRecent && recentEntries.length > 0
    ? recentEntries
    : ((packs.find((p) => p.id === state.activeStickerPack) || packs[0])?.items || []).map((item) => ({
        pack: (packs.find((p) => p.id === state.activeStickerPack) || packs[0]).id,
        item,
      }));

  if (!entriesToRender.length) {
    const empty = document.createElement("div");
    empty.className = "sticker-empty";
    empty.textContent = "当前贴纸包为空";
    gridEl.appendChild(empty);
    return;
  }

  for (const { pack: packId, item } of entriesToRender) {
    const cell = document.createElement("button");
    cell.type = "button";
    cell.className = "sticker-cell";

    const img = document.createElement("img");
    img.loading = "lazy";
    img.decoding = "async";
    img.alt = item.label || item.id || "贴纸";
    const path = api.stickerPath(packId, item.file);
    api.resolveMediaUrl(path).then(
      (url) => {
        img.src = url;
      },
      () => {
        img.alt = "[无法加载]";
      }
    );

    const label = document.createElement("span");
    label.className = "sticker-label";
    label.textContent = item.label || item.id || "";

    cell.append(img, label);
    cell.addEventListener("click", async () => {
      recordRecentSticker(packId, item);
      closeDrawers();
      await sendParts([
        {
          type: "sticker",
          pack: packId,
          id: item.id || item.file,
          file: item.file,
          label: item.label || item.id || "",
        },
      ]);
    });
    gridEl.appendChild(cell);
  }
}

// Lightbox (T2.4)
function openLightbox(url, name, downloadPath) {
  const safeName = name || "image";
  els["lightbox-name"].textContent = name || "图片预览";
  els["lightbox-img"].src = url;
  els["lightbox-img"].classList.remove("is-zoomed");
  const dl = els["lightbox-download"];
  dl.href = api.useCookie && downloadPath ? api.buildUrl(downloadPath) : url;
  dl.download = safeName;
  dl.onclick = (ev) => {
    if (downloadPath) {
      ev.preventDefault();
      runDownloadWithFeedback(dl, {
        path: downloadPath,
        filename: safeName,
        api,
        onToast: (msg) => showToast(msg),
        compact: true,
      });
    }
  };
  els["lightbox"].hidden = false;
}

function closeLightbox() {
  els["lightbox"].hidden = true;
  els["lightbox-img"].classList.remove("is-zoomed");
  els["lightbox-img"].removeAttribute("src");
}

// Press-and-hold / slide-up-to-cancel voice recording (T2.5)
function bindHoldToTalk() {
  const btn = els["btn-hold-talk"];
  let startY = 0;
  let cancelled = false;
  let pointerId = null;
  let timerInterval = null;
  let activeSession = false;

  const stopTimer = () => {
    if (timerInterval) {
      clearInterval(timerInterval);
      timerInterval = null;
    }
  };

  const resetOverlay = () => {
    stopTimer();
    btn.classList.remove("is-recording");
    btn.textContent = "按住 说话";
    els["record-overlay"].hidden = true;
    els["record-card"].classList.remove("is-cancel");
    els["record-hint"].textContent = "松开发送 · 上滑取消";
    els["record-timer"].textContent = "00:00";
  };

  const finishRecording = async (shouldCancel) => {
    if (!activeSession) return;
    activeSession = false;
    pointerId = null;
    resetOverlay();

    if (shouldCancel) {
      recorder.cancel();
      showToast("已取消录音");
      return;
    }
    const result = await recorder.stop();
    if (!result) return;
    if (result.durationMs < 400 || result.blob.size === 0) {
      showToast("说话时间太短");
      return;
    }
    updateUploadStatus(1, "正在发送语音…");
    try {
      const uploaded = await api.uploadAsset(result.blob, result.filename, {
        durationMs: result.durationMs,
      });
      await sendParts([
        {
          type: "voice",
          asset_id: uploaded.asset_id,
          duration_ms: result.durationMs,
        },
      ]);
    } catch (err) {
      if (state.activeRoomId) {
        await queueFailedUpload(state.activeRoomId, {
          kind: "voice",
          file: result.blob,
          filename: result.filename,
          durationMs: result.durationMs,
          part: {
            type: "voice",
            duration_ms: result.durationMs,
            stt_status: "disabled",
          },
        });
        showToast("语音上传失败，点击红感叹号可重试");
      } else {
        showToast(`语音发送失败：${err.message || err}`);
      }
    } finally {
      updateUploadStatus(-1);
    }
  };

  btn.addEventListener("pointerdown", async (ev) => {
    if (activeSession) return;
    ev.preventDefault();
    pointerId = ev.pointerId;
    startY = ev.clientY;
    cancelled = false;
    try {
      btn.setPointerCapture(pointerId);
    } catch {
      // Ignore
    }

    // Native hook for M4 Capacitor APK if provided
    if (window.AgentChatNative && typeof window.AgentChatNative.startVoiceRecord === "function") {
      try {
        activeSession = true;
        btn.classList.add("is-recording");
        btn.textContent = "松开 发送";
        els["record-overlay"].hidden = false;
        await window.AgentChatNative.startVoiceRecord();
        return;
      } catch (err) {
        activeSession = false;
        resetOverlay();
        showToast(`录音启动失败：${err.message || err}`);
        return;
      }
    }

    try {
      await recorder.start();
      // User might have already released pointer while permission dialog was open
      if (pointerId === null) {
        recorder.cancel();
        return;
      }
      activeSession = true;
      btn.classList.add("is-recording");
      btn.textContent = "松开 发送";
      els["record-overlay"].hidden = false;
      els["record-timer"].textContent = "00:00";
      timerInterval = setInterval(() => {
        els["record-timer"].textContent = formatTimerMMSS(recorder.getElapsedMs());
      }, 150);
    } catch (err) {
      pointerId = null;
      resetOverlay();
      if (err && err.name === "NotAllowedError") {
        showToast("麦克风权限被拒绝，请在系统/浏览器中允许");
      } else if (err && err.message === "recorder_unsupported") {
        showToast("当前浏览器不支持录音（HTTPS 或原生 APK 可用）");
      } else {
        showToast(`无法开始录音：${err.message || err}`);
      }
    }
  });

  btn.addEventListener("pointermove", (ev) => {
    if (!activeSession || ev.pointerId !== pointerId) return;
    const deltaY = startY - ev.clientY;
    const nextCancel = deltaY > 60;
    if (nextCancel !== cancelled) {
      cancelled = nextCancel;
      els["record-card"].classList.toggle("is-cancel", cancelled);
      els["record-hint"].textContent = cancelled ? "松开手指 取消发送" : "松开发送 · 上滑取消";
      btn.textContent = cancelled ? "松开 取消" : "松开 发送";
    }
  });

  btn.addEventListener("pointerup", (ev) => {
    if (ev.pointerId !== pointerId) return;
    if (!activeSession) {
      pointerId = null;
      return;
    }
    finishRecording(cancelled);
  });

  btn.addEventListener("pointercancel", () => {
    if (!activeSession) {
      pointerId = null;
      return;
    }
    finishRecording(true);
  });
}

// WebSocket event handler
const ws = new WsClient(api, {
  onStateChange: (connected) => {
    setConnState(connected);
  },
  onEvent: (event) => {
    switch (event.type) {
      case "ready": {
        setConnState(true, { offlineMode: false });
        if (event.principal) state.me = event.principal;
        if (Array.isArray(event.rooms)) {
          state.rooms = event.rooms;
          for (const r of state.rooms) {
            if (r?.peer) syncStatusExpiryTimer(r.peer);
          }
          renderRoomsList();
          if (state.view === "chat") updateChatHeader();
          setMeta("rooms", state.rooms);
        }
        if (state.me) {
          setMeta("me", {
            principal: state.me,
            device: state.currentDevice,
            auth_method: state.authMethod,
            server_url: api.serverUrl,
          });
        }
        // Sync any missed messages for the currently open room after reconnect.
        if (state.activeRoomId) {
          const msgs = state.messagesByRoom.get(state.activeRoomId) || [];
          const lastSeq = msgs.length ? msgs[msgs.length - 1].seq : 0;
          if (lastSeq > 0) ws.sendSync(state.activeRoomId, lastSeq);
        }
        // Auto-flush offline outbox strictly in order after reconnect.
        flushOutbox();
        break;
      }

      case "message.created": {
        const msg = event.message;
        if (!msg) break;
        if (event.reply_preview !== undefined) {
          msg.reply_preview = event.reply_preview;
        }
        const roomId = msg.room_id || event.room_id;
        reconcileOutboxWithConfirmed(roomId, msg);
        const { message: stored, isNew } = upsertMessage(roomId, msg);
        recordModelHintFromMessage(roomId, stored);
        upsertCachedMessage(roomId, stored);
        if (event.source === "job_done" || (stored.sender_kind === "system" && event.force_notify)) {
          refreshPendingItems({ render: els["pending-sheet"] && !els["pending-sheet"].hidden });
        }
        if (event.source === "poke" && event.poke_meta?.target_id) {
          const isIncomingPoke =
            event.poke_meta.actor_id !== state.me?.id &&
            event.poke_meta.target_id === state.me?.id;
          const viewingRoom = state.view === "chat" && state.activeRoomId === roomId;
          if (viewingRoom) {
            triggerAvatarBounce(event.poke_meta.target_id, {
              vibrate: event.poke_meta.actor_id !== state.me?.id,
            });
          } else if (isIncomingPoke && document.visibilityState === "visible") {
            triggerHaptic(36);
          }
        }
        const room = getRoom(roomId);
        if (room) {
          room.last_seq = Math.max(Number(room.last_seq) || 0, Number(stored.seq) || 0);
          room.last_message = stored;
          const viewingRoom = state.view === "chat" && state.activeRoomId === roomId;
          if (stored.sender_id === state.me?.id) {
            room.last_read_seq = Math.max(Number(room.last_read_seq) || 0, Number(stored.seq) || 0);
            room.unread_count = 0;
          } else if (viewingRoom && isNearBottom(160)) {
            markRoomRead(roomId, stored.seq);
          } else if (isNew) {
            room.unread_count = Math.max(0, Number(room.unread_count) || 0) + 1;
            if (viewingRoom) {
              state.newScrollCount += 1;
            }
          }
          renderRoomsList();
          setMeta("rooms", state.rooms);
        }
        if (state.view === "chat" && state.activeRoomId === roomId) {
          const wasNearBottom = isNearBottom(150);
          appendOrPatchMessageEl(roomId, stored);
          if (isNew && (wasNearBottom || stored.sender_id === state.me?.id)) {
            scrollToBottom(true);
          } else {
            updateScrollBottomBtn();
          }
        }
        break;
      }

      case "message.updated": {
        const msg = event.message;
        if (!msg) break;
        const { message: stored } = upsertMessage(msg.room_id, msg, { preserveReplyPreview: true });
        recordModelHintFromMessage(msg.room_id, stored);
        upsertCachedMessage(msg.room_id, stored);
        const room = getRoom(msg.room_id);
        if (room && room.last_message && room.last_message.id === stored.id) {
          room.last_message = stored;
          renderRoomsList();
          setMeta("rooms", state.rooms);
        }
        if (state.view === "chat" && state.activeRoomId === msg.room_id) {
          appendOrPatchMessageEl(msg.room_id, stored);
        }
        break;
      }

      case "message.reactions.updated": {
        if (event.room_id && event.message_id) {
          applyMessageReactions(event.room_id, event.message_id, event.reactions);
        }
        break;
      }

      case "sync.response": {
        const roomId = event.room_id;
        const incoming = Array.isArray(event.messages) ? event.messages : [];
        let changed = false;
        for (const m of incoming) {
          reconcileOutboxWithConfirmed(roomId, m);
          const res = upsertMessage(roomId, m);
          if (res.isNew) changed = true;
        }
        if (incoming.length) {
          saveRoomMessages(roomId, incoming);
        }
        if (changed && state.view === "chat" && state.activeRoomId === roomId) {
          const wasNear = isNearBottom(160);
          for (const m of incoming) {
            appendOrPatchMessageEl(roomId, m);
          }
          if (wasNear) scrollToBottom(false);
        }
        break;
      }

      case "typing": {
        const roomId = event.room_id;
        if (!roomId || event.principal_id === state.me?.id) break;
        const prev = state.typingByRoom.get(roomId);
        if (prev?.timerId) clearTimeout(prev.timerId);
        if (event.active) {
          const ttl = Math.max(2000, Number(event.ttl_ms) || 15000);
          const timerId = setTimeout(() => {
            state.typingByRoom.delete(roomId);
            renderRoomsList();
            if (state.view === "chat" && state.activeRoomId === roomId) {
              updateChatHeader();
            }
          }, ttl + 500);
          state.typingByRoom.set(roomId, { active: true, principalId: event.principal_id, timerId });
        } else {
          state.typingByRoom.delete(roomId);
        }
        renderRoomsList();
        if (state.view === "chat" && state.activeRoomId === roomId) {
          const wasNear = isNearBottom(160);
          updateChatHeader();
          if (event.active && wasNear) scrollToBottom(true);
        }
        break;
      }

      case "presence": {
        const pid = event.principal_id;
        const online = Boolean(event.online);
        for (const room of state.rooms) {
          if (room.peer_id === pid) {
            room.peer_online = online;
            if (room.peer) room.peer.online = online;
          }
          if (Array.isArray(room.members)) {
            const m = room.members.find((x) => x?.id === pid);
            if (m) m.online = online;
          }
        }
        renderRoomsList();
        if (state.view === "chat") updateChatHeader();
        break;
      }

      case "room.created":
      case "room.updated": {
        const roomObj = event.room;
        if (!roomObj || !roomObj.id) break;
        const idx = state.rooms.findIndex((r) => r.id === roomObj.id);
        if (idx >= 0) {
          const prev = state.rooms[idx];
          state.rooms[idx] = {
            ...prev,
            ...roomObj,
            last_message: roomObj.last_message !== undefined ? roomObj.last_message : prev.last_message,
            unread_count: roomObj.unread_count !== undefined ? roomObj.unread_count : prev.unread_count,
            last_read_seq: roomObj.last_read_seq !== undefined ? roomObj.last_read_seq : prev.last_read_seq,
          };
        } else {
          state.rooms.push({
            ...roomObj,
            last_message: roomObj.last_message || null,
            unread_count: Number(roomObj.unread_count) || 0,
            last_read_seq: Number(roomObj.last_read_seq) || 0,
          });
        }
        setMeta("rooms", state.rooms);
        renderRoomsList();
        if (state.view === "chat" && state.activeRoomId === roomObj.id) {
          updateChatHeader();
          if (els["group-settings-sheet"] && !els["group-settings-sheet"].hidden) {
            renderGroupSettingsSheet(getRoom(roomObj.id));
          }
        }
        break;
      }

      case "room.removed": {
        const rid = event.room_id;
        if (!rid) break;
        state.rooms = state.rooms.filter((r) => r.id !== rid);
        setMeta("rooms", state.rooms);
        renderRoomsList();
        if (state.activeRoomId === rid) {
          state.activeRoomId = null;
          notifyNativeActiveRoom("");
          closeGroupSettingsSheet();
          showView("rooms");
          history.replaceState(null, "", "#/rooms");
          showToast("你已不在该群聊中");
        }
        break;
      }

      case "principal.updated": {
        if (event.principal) {
          applyPrincipalUpdate(event.principal);
        }
        break;
      }

      case "moment.created": {
        const m = event.moment;
        if (m && m.id) {
          momentsCache = [m, ...momentsCache.filter((x) => x.id !== m.id)];
          const isOpen = els["moments-sheet"] && !els["moments-sheet"].hidden;
          if (isOpen) {
            markMomentsSeenNow();
            renderMomentsList();
          } else if (m.author_id !== state.me?.id && els["moments-badge"]) {
            els["moments-badge"].hidden = false;
          }
        }
        break;
      }

      case "moment.updated": {
        const mid = event.moment_id;
        const target = momentsCache.find((x) => x.id === mid);
        if (target) {
          if (Array.isArray(event.likes)) {
            target.likes = event.likes;
            target.like_count = event.likes.length;
            target.liked_by_me = event.likes.some((l) => l.principal_id === state.me?.id);
          }
          if (event.comment && event.comment.id) {
            const list = Array.isArray(target.comments) ? target.comments : [];
            if (!list.some((c) => c.id === event.comment.id)) {
              target.comments = [...list, event.comment];
            }
          }
          if (els["moments-sheet"] && !els["moments-sheet"].hidden) {
            renderMomentsList();
          }
        }
        break;
      }

      case "moment.deleted": {
        const mid = event.moment_id;
        momentsCache = momentsCache.filter((x) => x.id !== mid);
        if (els["moments-sheet"] && !els["moments-sheet"].hidden) {
          renderMomentsList();
        }
        break;
      }

      case "read.updated": {
        if (event.principal_id === state.me?.id) {
          const room = getRoom(event.room_id);
          if (room) {
            room.last_read_seq = Math.max(Number(room.last_read_seq) || 0, Number(event.last_read_seq) || 0);
            room.unread_count = Math.max(0, (Number(room.last_seq) || 0) - room.last_read_seq);
            renderRoomsList();
          }
        }
        break;
      }

      default:
        break;
    }
  },
});

// ---------------------------------------------------------------------------
// M6-C2: Group creation, group settings & Agent friend creation (T6.4 / T6.5)
// ---------------------------------------------------------------------------

async function fetchPrincipalsFresh() {
  try {
    const data = await api.listPrincipals();
    const list = Array.isArray(data?.principals) ? data.principals : [];
    state.principalsCache = list;
    return list;
  } catch {
    return state.principalsCache || [];
  }
}

async function refreshAgentsSummaryCard() {
  const listEl = els["agents-summary-list"];
  if (!listEl) return;
  const principals = await fetchPrincipalsFresh();
  const agents = principals.filter((p) => p && p.kind === "agent");
  listEl.replaceChildren();
  if (!agents.length) {
    const empty = document.createElement("li");
    empty.className = "muted-text";
    empty.textContent = "暂无 Agent 好友位";
    listEl.appendChild(empty);
    return;
  }
  for (const agent of agents) {
    const li = document.createElement("li");
    li.className = "group-member-row";
    li.appendChild(createAvatarEl(agent, api, { small: true }));
    const info = document.createElement("div");
    info.className = "group-member-info";
    const nameEl = document.createElement("span");
    nameEl.className = "group-member-name";
    nameEl.textContent = agent.display_name || agent.id;
    if (agent.role === "bot") {
      const botTag = document.createElement("span");
      botTag.className = "bot-role-badge";
      botTag.textContent = "BOT";
      nameEl.appendChild(botTag);
    }
    const idEl = document.createElement("span");
    idEl.className = "group-member-id";
    const cmdCount = Array.isArray(agent.commands) ? agent.commands.length : 0;
    idEl.textContent = cmdCount > 0 ? `${agent.id} · ${cmdCount} 个命令` : agent.id;
    info.append(nameEl, idEl);
    const badge = document.createElement("span");
    badge.className = agent.enabled === false ? "tag tag-muted" : (agent.online ? "tag tag-success" : "tag tag-muted");
    badge.textContent = agent.enabled === false ? "已停用" : (agent.online ? "在线" : "离线");
    const manageBtn = document.createElement("button");
    manageBtn.type = "button";
    manageBtn.className = "btn btn-secondary btn-sm";
    manageBtn.textContent = "管理";
    manageBtn.addEventListener("click", () => openEditAgentSheet(agent));
    li.append(info, badge, manageBtn);
    listEl.appendChild(li);
  }
}

async function openCreateGroupSheet() {
  if (!els["create-group-sheet"]) return;
  els["create-group-name"].value = "";
  els["create-group-max-hops"].value = "5";
  const defaultRadio = els["create-group-form"]?.querySelector('input[name="create-group-mode"][value="mention_only"]');
  if (defaultRadio) defaultRadio.checked = true;

  const box = els["create-group-members"];
  box.replaceChildren();
  const loading = document.createElement("div");
  loading.className = "muted-text";
  loading.textContent = "加载成员列表…";
  box.appendChild(loading);
  els["create-group-sheet"].hidden = false;

  const principals = await fetchPrincipalsFresh();
  const agents = principals.filter((p) => p && p.kind === "agent" && p.enabled !== false);
  box.replaceChildren();
  if (!agents.length) {
    const empty = document.createElement("div");
    empty.className = "muted-text";
    empty.textContent = "暂无可邀请的 Agent 好友，请先创建好友位。";
    box.appendChild(empty);
    return;
  }
  for (const agent of agents) {
    const label = document.createElement("label");
    label.className = "member-check-row";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.value = agent.id;
    cb.checked = true;
    const avatar = createAvatarEl(agent, api, { small: true });
    const nameEl = document.createElement("span");
    nameEl.textContent = agent.display_name || agent.id;
    const idEl = document.createElement("span");
    idEl.className = "mention-item-sub";
    idEl.textContent = agent.id;
    label.append(cb, avatar, nameEl, idEl);
    box.appendChild(label);
  }
}

function closeCreateGroupSheet() {
  if (els["create-group-sheet"]) els["create-group-sheet"].hidden = true;
}

async function renderGroupSettingsSheet(room) {
  if (!room || !els["group-settings-sheet"]) return;
  els["group-settings-name"].value = room.name || "";
  els["group-settings-max-hops"].value = String(room.max_bot_hops ?? 5);
  els["group-settings-hop-count"].textContent = String(room.hop_count ?? 0);
  const modeVal = room.trigger_mode === "free_chat" ? "free_chat" : "mention_only";
  const radio = els["group-settings-form"]?.querySelector(`input[name="group-settings-mode"][value="${modeVal}"]`);
  if (radio) radio.checked = true;

  const membersList = els["group-settings-members"];
  membersList.replaceChildren();
  const currentMembers = Array.isArray(room.members) ? room.members : [];
  const currentIds = new Set(currentMembers.map((m) => m?.id).filter(Boolean));
  for (const m of currentMembers) {
    if (!m || !m.id) continue;
    const li = document.createElement("li");
    li.className = "group-member-row";
    li.appendChild(createAvatarEl(m, api, { small: true }));
    const info = document.createElement("div");
    info.className = "group-member-info";
    const nameEl = document.createElement("span");
    nameEl.className = "group-member-name";
    nameEl.textContent = m.display_name || m.id;
    const idEl = document.createElement("span");
    idEl.className = "group-member-id";
    idEl.textContent = `${m.id}${m.kind === "agent" ? (m.online ? " · 在线" : " · 离线") : " · 群主"}`;
    info.append(nameEl, idEl);
    li.appendChild(info);
    if (m.id !== state.me?.id && m.id !== "owner") {
      const kickBtn = document.createElement("button");
      kickBtn.type = "button";
      kickBtn.className = "btn btn-danger-outline btn-sm";
      kickBtn.textContent = "移出";
      kickBtn.addEventListener("click", async () => {
        try {
          const res = await api.removeRoomMember(room.id, m.id);
          if (res?.room) {
            const idx = state.rooms.findIndex((r) => r.id === room.id);
            if (idx >= 0) state.rooms[idx] = { ...state.rooms[idx], ...res.room };
            setMeta("rooms", state.rooms);
            renderRoomsList();
            updateChatHeader();
            await renderGroupSettingsSheet(state.rooms[idx] || res.room);
          }
          showToast(`已移出「${m.display_name || m.id}」`);
        } catch (err) {
          showToast(`移出失败：${err.message || err}`);
        }
      });
      li.appendChild(kickBtn);
    }
    membersList.appendChild(li);
  }

  const principals = await fetchPrincipalsFresh();
  const candidates = principals.filter((p) => p && p.kind === "agent" && !currentIds.has(p.id));
  const addWrap = els["group-settings-add-wrap"];
  const addList = els["group-settings-add-list"];
  addList.replaceChildren();
  if (!candidates.length) {
    addWrap.hidden = true;
    return;
  }
  addWrap.hidden = false;
  for (const cand of candidates) {
    const li = document.createElement("li");
    li.className = "group-member-row";
    li.appendChild(createAvatarEl(cand, api, { small: true }));
    const info = document.createElement("div");
    info.className = "group-member-info";
    const nameEl = document.createElement("span");
    nameEl.className = "group-member-name";
    nameEl.textContent = cand.display_name || cand.id;
    const idEl = document.createElement("span");
    idEl.className = "group-member-id";
    idEl.textContent = cand.id;
    info.append(nameEl, idEl);
    const addBtn = document.createElement("button");
    addBtn.type = "button";
    addBtn.className = "btn btn-secondary btn-sm";
    addBtn.textContent = "拉入";
    addBtn.addEventListener("click", async () => {
      try {
        const res = await api.addRoomMember(room.id, cand.id);
        if (res?.room) {
          const idx = state.rooms.findIndex((r) => r.id === room.id);
          if (idx >= 0) state.rooms[idx] = { ...state.rooms[idx], ...res.room };
          setMeta("rooms", state.rooms);
          renderRoomsList();
          updateChatHeader();
          await renderGroupSettingsSheet(state.rooms[idx] || res.room);
        }
        showToast(`已拉入「${cand.display_name || cand.id}」`);
      } catch (err) {
        showToast(`拉入失败：${err.message || err}`);
      }
    });
    li.append(info, addBtn);
    addList.appendChild(li);
  }
}

async function openGroupSettingsSheet() {
  const room = getRoom(state.activeRoomId);
  if (!room || room.kind !== "group" || !els["group-settings-sheet"]) return;
  closeDrawers();
  closeSearchPanel();
  closeMentionMenu();
  els["group-settings-sheet"].hidden = false;
  await renderGroupSettingsSheet(room);
}

function closeGroupSettingsSheet() {
  if (els["group-settings-sheet"]) els["group-settings-sheet"].hidden = true;
}

function openCreateAgentSheet() {
  if (!els["create-agent-sheet"]) return;
  els["create-agent-form"].reset();
  els["create-agent-error"].hidden = true;
  els["create-agent-result"].hidden = true;
  state.lastCreatedAgent = null;
  els["create-agent-sheet"].hidden = false;
}

let editingAgentId = null;

function openEditAgentSheet(agent) {
  if (!els["edit-agent-sheet"] || !agent?.id) return;
  editingAgentId = agent.id;
  if (els["edit-agent-title"]) {
    els["edit-agent-title"].textContent = agent.role === "bot" ? "管理功能 Bot" : "管理 AI 伙伴";
  }
  if (els["edit-agent-id-label"]) els["edit-agent-id-label"].textContent = `ID：${agent.id}`;
  if (els["edit-agent-name"]) els["edit-agent-name"].value = agent.display_name || "";
  if (els["edit-agent-emoji"]) els["edit-agent-emoji"].value = agent.avatar_emoji || "";
  if (els["edit-agent-desc"]) els["edit-agent-desc"].value = agent.description || "";
  if (els["edit-agent-enabled"]) els["edit-agent-enabled"].checked = agent.enabled !== false;
  const roleVal = agent.role === "bot" ? "bot" : "agent";
  const radio = els["edit-agent-form"]?.querySelector(`input[name="edit-agent-role"][value="${roleVal}"]`);
  if (radio) radio.checked = true;
  if (els["edit-agent-cmds-box"]) {
    const cmds = Array.isArray(agent.commands) ? agent.commands : [];
    if (cmds.length) {
      els["edit-agent-cmds-box"].textContent = `已注册命令：${cmds.map((c) => `/${c.name}`).join("、")}`;
      els["edit-agent-cmds-box"].hidden = false;
    } else {
      els["edit-agent-cmds-box"].hidden = true;
    }
  }
  if (els["edit-agent-token-box"]) els["edit-agent-token-box"].hidden = true;
  els["edit-agent-sheet"].hidden = false;
}

function closeEditAgentSheet() {
  editingAgentId = null;
  if (els["edit-agent-sheet"]) els["edit-agent-sheet"].hidden = true;
}

let pendingPollTimer = null;
let pendingTickTimer = null;
let pendingLastJobs = [];
let pendingLastReminders = [];

function getLiveJobElapsedSec(job) {
  const base = Number(job?.elapsed_s) || 0;
  const fetchedAt = Number(job?._fetchedAt) || 0;
  if (!fetchedAt) return base;
  const delta = Math.max(0, (Date.now() - fetchedAt) / 1000);
  return base + delta;
}

function formatJobMetaText(job) {
  const stateLabel = job.state === "starting" ? "启动中" : "运行中";
  const elapsedStr = formatPendingDuration(getLiveJobElapsedSec(job));
  const limitStr = Number(job.timeout_seconds) > 0 ? ` / ${formatPendingDuration(job.timeout_seconds)}` : "";
  const who = job.agent_display_name || job.agent_id || "";
  return [who, stateLabel, `${elapsedStr}${limitStr}`].filter(Boolean).join(" · ");
}

function getRoomShortLabel(room) {
  if (!room) return "未知房间";
  if (room.kind === "group") return room.name || "群聊";
  return room.peer?.display_name || room.peer_id || "私聊";
}

function getRoomAgentMembers(room) {
  if (!room) return [];
  if (room.kind === "group") {
    return (Array.isArray(room.members) ? room.members : []).filter(
      (m) => m && m.kind === "agent" && m.enabled !== false && m.enabled !== 0
    );
  }
  if (room.peer && room.peer.kind === "agent") return [room.peer];
  if (room.peer_id) return [{ id: room.peer_id, display_name: room.peer?.display_name || room.peer_id, kind: "agent" }];
  return [];
}

let pendingSelectedTargetIds = new Set(); // empty = all agents in room

function syncPendingRemRoomOptions(preferredRoomId = null) {
  const select = els["pending-rem-room"];
  if (!select) return;
  const current = preferredRoomId || select.value || state.activeRoomId || state.rooms[0]?.id || "";
  select.textContent = "";
  for (const r of state.rooms) {
    const opt = document.createElement("option");
    opt.value = r.id;
    const label = getRoomShortLabel(r);
    opt.textContent = r.kind === "group" ? `${label}（群聊）` : label;
    select.appendChild(opt);
  }
  if (current && state.rooms.some((r) => r.id === current)) {
    select.value = current;
  } else if (state.rooms[0]?.id) {
    select.value = state.rooms[0].id;
  }
  renderPendingRemTargets();
}

function renderPendingRemTargets() {
  const wrap = els["pending-rem-targets-wrap"];
  const box = els["pending-rem-targets"];
  if (!wrap || !box) return;
  const room = getRoom(els["pending-rem-room"]?.value || "");
  const wake = Boolean(els["pending-rem-wake"]?.checked);
  const agents = getRoomAgentMembers(room);
  const showGroupTargets = Boolean(wake && room?.kind === "group" && agents.length > 0);
  wrap.hidden = !showGroupTargets;
  if (!showGroupTargets) {
    pendingSelectedTargetIds.clear();
    box.textContent = "";
    return;
  }
  for (const id of Array.from(pendingSelectedTargetIds)) {
    if (!agents.some((a) => a.id === id)) pendingSelectedTargetIds.delete(id);
  }
  box.textContent = "";
  const allBtn = document.createElement("button");
  allBtn.type = "button";
  allBtn.className = `btn-chip${pendingSelectedTargetIds.size === 0 ? " is-active" : ""}`;
  allBtn.textContent = "全部 Agent";
  allBtn.addEventListener("click", () => {
    pendingSelectedTargetIds.clear();
    renderPendingRemTargets();
  });
  box.appendChild(allBtn);
  for (const ag of agents) {
    const btn = document.createElement("button");
    btn.type = "button";
    const isSel = pendingSelectedTargetIds.has(ag.id);
    btn.className = `btn-chip${isSel ? " is-active" : ""}`;
    btn.textContent = ag.display_name || ag.id;
    btn.addEventListener("click", () => {
      if (pendingSelectedTargetIds.has(ag.id)) {
        pendingSelectedTargetIds.delete(ag.id);
      } else {
        pendingSelectedTargetIds.add(ag.id);
      }
      renderPendingRemTargets();
    });
    box.appendChild(btn);
  }
}

function formatReminderMetaText(rem) {
  const room = getRoom(rem.room_id);
  const roomLabel = room ? getRoomShortLabel(room) : "";
  let wakeTag = "";
  if (rem.notify_agent) {
    if (room?.kind === "group") {
      if (Array.isArray(rem.target_agent_ids) && rem.target_agent_ids.length > 0) {
        const names = rem.target_agent_ids.map((id) => getSenderDisplayName(room, id));
        wakeTag = `叫醒 ${names.join("、")}`;
      } else {
        wakeTag = "叫醒全部 Agent";
      }
    } else {
      wakeTag = roomLabel ? `叫醒 ${roomLabel}` : "会叫醒 Agent";
    }
  }
  return [roomLabel, formatPendingTrigger(rem.trigger_at_ms), wakeTag].filter(Boolean).join(" · ");
}

function tickPendingSheetClocks() {
  if (!els["pending-sheet"] || els["pending-sheet"].hidden) return;
  const jobMetaNodes = els["pending-jobs-list"]?.querySelectorAll("[data-job-meta-id]");
  if (jobMetaNodes) {
    for (const node of jobMetaNodes) {
      const jid = node.getAttribute("data-job-meta-id");
      const job = pendingLastJobs.find((j) => j.job_id === jid);
      if (job) node.textContent = formatJobMetaText(job);
    }
  }
  const remMetaNodes = els["pending-reminders-list"]?.querySelectorAll("[data-rem-meta-id]");
  if (remMetaNodes) {
    for (const node of remMetaNodes) {
      const rid = node.getAttribute("data-rem-meta-id");
      const rem = pendingLastReminders.find((r) => String(r.id) === rid);
      if (rem) node.textContent = formatReminderMetaText(rem);
    }
  }
}

function formatPendingDuration(sec) {
  const s = Math.max(0, Math.round(Number(sec) || 0));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  const rem = s % 60;
  if (m < 60) return rem ? `${m}分${rem}秒` : `${m}分钟`;
  const h = Math.floor(m / 60);
  return `${h}小时${m % 60}分`;
}

function formatPendingTrigger(tsMs) {
  const ts = Number(tsMs) || 0;
  if (!ts) return "—";
  const d = new Date(ts);
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  const diffSec = Math.round((ts - Date.now()) / 1000);
  if (diffSec <= 0) return `${hh}:${mm} · 即将触发`;
  if (diffSec < 60) return `${hh}:${mm} · ${diffSec}s 后`;
  const diffMin = Math.round(diffSec / 60);
  if (diffMin < 60) return `${hh}:${mm} · ${diffMin}分钟后`;
  const now = new Date();
  const sameDay =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate();
  if (sameDay) return `今天 ${hh}:${mm}`;
  return `${d.getMonth() + 1}-${d.getDate()} ${hh}:${mm}`;
}

function updatePendingBadge(jobsCount, remindersCount) {
  const badge = els["pending-badge"];
  if (!badge) return;
  const total = (Number(jobsCount) || 0) + (Number(remindersCount) || 0);
  if (total > 0) {
    badge.textContent = total > 99 ? "99+" : String(total);
    badge.hidden = false;
  } else {
    badge.textContent = "0";
    badge.hidden = true;
  }
}

function renderPendingSheet(jobs, reminders) {
  const jobsList = els["pending-jobs-list"];
  const jobsEmpty = els["pending-jobs-empty"];
  const jobsCount = els["pending-jobs-count"];
  const remList = els["pending-reminders-list"];
  const remEmpty = els["pending-reminders-empty"];
  const remCount = els["pending-reminders-count"];
  if (!jobsList || !remList) return;

  const tailScrollState = new Map();
  if (jobsList.children.length) {
    for (const pre of jobsList.querySelectorAll("pre.pending-job-tail[data-tail-job-id]")) {
      const jid = pre.getAttribute("data-tail-job-id");
      if (!jid) continue;
      const atBottom = pre.scrollHeight - pre.scrollTop - pre.clientHeight <= 8;
      tailScrollState.set(jid, { top: pre.scrollTop, atBottom });
    }
  }

  if (jobsCount) jobsCount.textContent = String(jobs.length);
  if (remCount) remCount.textContent = String(reminders.length);
  jobsList.textContent = "";
  remList.textContent = "";

  if (!jobs.length) {
    if (jobsEmpty) jobsEmpty.hidden = false;
  } else {
    if (jobsEmpty) jobsEmpty.hidden = true;
    for (const job of jobs) {
      const li = document.createElement("li");
      li.className = "pending-item pending-job-item";

      const topRow = document.createElement("div");
      topRow.className = "pending-job-top";

      const main = document.createElement("div");
      main.className = "pending-item-main";
      const title = document.createElement("div");
      title.className = "pending-item-title";
      title.textContent = job.label || job.job_id || "未命名任务";

      const meta = document.createElement("div");
      meta.className = "pending-item-meta";
      meta.setAttribute("data-job-meta-id", job.job_id);
      meta.textContent = formatJobMetaText(job);
      main.append(title, meta);

      const isExpanded = state.expandedJobIds.has(job.job_id);
      const logBtn = document.createElement("button");
      logBtn.type = "button";
      logBtn.className = "btn btn-secondary btn-sm pending-cancel-btn";
      logBtn.textContent = isExpanded ? "收起" : "日志";
      logBtn.addEventListener("click", async () => {
        if (state.expandedJobIds.has(job.job_id)) {
          state.expandedJobIds.delete(job.job_id);
          renderPendingSheet(pendingLastJobs, pendingLastReminders);
          return;
        }
        state.expandedJobIds.add(job.job_id);
        renderPendingSheet(pendingLastJobs, pendingLastReminders);
        await fetchJobTailIntoCache(job.job_id, { rerender: true });
      });

      const cancelBtn = document.createElement("button");
      cancelBtn.type = "button";
      cancelBtn.className = "btn btn-danger-outline btn-sm pending-cancel-btn";
      cancelBtn.textContent = "取消";
      cancelBtn.addEventListener("click", async () => {
        if (!window.confirm(`确定取消长任务「${job.label || job.job_id}」？`)) return;
        cancelBtn.disabled = true;
        try {
          await api.cancelJob(job.job_id);
          state.expandedJobIds.delete(job.job_id);
          state.jobTailCache.delete(job.job_id);
          showToast("已发送取消请求");
          await refreshPendingItems({ render: true });
        } catch (err) {
          cancelBtn.disabled = false;
          showToast(`取消失败：${err?.message || err?.code || "请重试"}`);
        }
      });

      topRow.append(main, logBtn, cancelBtn);
      li.appendChild(topRow);

      if (isExpanded) {
        const tailPre = document.createElement("pre");
        tailPre.className = "pending-job-tail";
        tailPre.setAttribute("data-tail-job-id", job.job_id);
        const cached = state.jobTailCache.get(job.job_id);
        tailPre.textContent = cached
          ? (cached.text && cached.text.trim() ? cached.text : "（暂无日志输出）")
          : "加载最新 20 行脱敏日志…";
        li.appendChild(tailPre);
        const prevScroll = tailScrollState.get(job.job_id);
        if (prevScroll) {
          requestAnimationFrame(() => {
            tailPre.scrollTop = prevScroll.atBottom ? tailPre.scrollHeight : prevScroll.top;
          });
        }
      }
      jobsList.appendChild(li);
    }
  }

  if (!reminders.length) {
    if (remEmpty) remEmpty.hidden = false;
  } else {
    if (remEmpty) remEmpty.hidden = true;
    for (const rem of reminders) {
      const li = document.createElement("li");
      li.className = "pending-item";

      const main = document.createElement("div");
      main.className = "pending-item-main";
      const title = document.createElement("div");
      title.className = "pending-item-title";
      title.textContent = rem.text || "定时提醒";

      const meta = document.createElement("div");
      meta.className = "pending-item-meta";
      meta.setAttribute("data-rem-meta-id", String(rem.id));
      meta.textContent = formatReminderMetaText(rem);

      main.append(title, meta);

      const cancelBtn = document.createElement("button");
      cancelBtn.type = "button";
      cancelBtn.className = "btn btn-danger-outline btn-sm pending-cancel-btn";
      cancelBtn.textContent = "取消";
      cancelBtn.addEventListener("click", async () => {
        cancelBtn.disabled = true;
        try {
          await api.cancelReminder(rem.id);
          showToast("提醒已取消");
          await refreshPendingItems({ render: true });
        } catch (err) {
          cancelBtn.disabled = false;
          showToast(`取消失败：${err?.message || err?.code || "请重试"}`);
        }
      });

      li.append(main, cancelBtn);
      remList.appendChild(li);
    }
  }
}

async function refreshPendingItems({ render = false } = {}) {
  if (state.offlineMode) return;
  try {
    const [jobsData, remData] = await Promise.all([
      api.listJobs({ state: "active", limit: 30 }).catch(() => ({ jobs: [] })),
      api.listReminders({ status: "pending" }).catch(() => ({ reminders: [] })),
    ]);
    const fetchedAt = Date.now();
    pendingLastJobs = Array.isArray(jobsData?.jobs)
      ? jobsData.jobs.map((j) => ({ ...j, _fetchedAt: fetchedAt }))
      : [];
    pendingLastReminders = Array.isArray(remData?.reminders) ? remData.reminders : [];
    updatePendingBadge(pendingLastJobs.length, pendingLastReminders.length);
    if (render && state.expandedJobIds.size > 0) {
      await Promise.all(
        Array.from(state.expandedJobIds)
          .filter((jid) => pendingLastJobs.some((j) => j.job_id === jid))
          .map((jid) => fetchJobTailIntoCache(jid, { rerender: false }))
      );
    }
    if (render) {
      renderPendingSheet(pendingLastJobs, pendingLastReminders);
    }
  } catch {
    // Best-effort badge refresh
  }
}

function openPendingSheet() {
  if (!els["pending-sheet"]) return;
  els["pending-sheet"].hidden = false;
  renderPendingSheet(pendingLastJobs, pendingLastReminders);
  refreshPendingItems({ render: true });
  if (pendingPollTimer !== null) clearInterval(pendingPollTimer);
  pendingPollTimer = setInterval(() => {
    if (els["pending-sheet"] && !els["pending-sheet"].hidden && document.visibilityState === "visible") {
      refreshPendingItems({ render: true });
    }
  }, 2500);
  if (pendingTickTimer !== null) clearInterval(pendingTickTimer);
  pendingTickTimer = setInterval(() => {
    tickPendingSheetClocks();
  }, 1000);
}

function closePendingSheet() {
  if (pendingPollTimer !== null) {
    clearInterval(pendingPollTimer);
    pendingPollTimer = null;
  }
  if (pendingTickTimer !== null) {
    clearInterval(pendingTickTimer);
    pendingTickTimer = null;
  }
  if (els["pending-sheet"]) els["pending-sheet"].hidden = true;
}

function closeCreateAgentSheet() {
  if (els["create-agent-sheet"]) els["create-agent-sheet"].hidden = true;
}

// ---------------------------------------------------------------------------
// Wave 2: Job tail, Bookmarks, DND settings & Storage health / Backup / Export
// ---------------------------------------------------------------------------

async function fetchJobTailIntoCache(jobId, { rerender = false } = {}) {
  try {
    const res = await api.getJobTail(jobId, { lines: 20 });
    state.jobTailCache.set(jobId, {
      text: String(res?.text || ""),
      size_bytes: Number(res?.size_bytes) || 0,
      truncated: Boolean(res?.truncated),
    });
  } catch (err) {
    state.jobTailCache.set(jobId, {
      text: `读取日志失败：${err?.code || err?.message || "未知错误"}`,
      size_bytes: 0,
      truncated: false,
    });
  }
  if (rerender && els["pending-sheet"] && !els["pending-sheet"].hidden) {
    renderPendingSheet(pendingLastJobs, pendingLastReminders);
  }
}

function toDatetimeLocalValue(ms) {
  const d = new Date(ms);
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

async function syncBookmarkedIds() {
  if (state.offlineMode) return;
  try {
    const data = await api.listBookmarks({ category: "all", limit: 300 });
    const list = Array.isArray(data?.bookmarks) ? data.bookmarks : [];
    state.bookmarkedMsgIds = new Set(list.map((b) => b.message_id).filter(Boolean));
  } catch {
    // Non-fatal
  }
}

async function handleToggleBookmark(msg) {
  const roomId = state.activeRoomId;
  if (!roomId || !msg?.id) return;
  try {
    if (state.bookmarkedMsgIds.has(msg.id)) {
      await api.removeBookmark(msg.id);
      state.bookmarkedMsgIds.delete(msg.id);
      showToast("已取消收藏");
    } else {
      await api.addBookmark(roomId, msg.id);
      state.bookmarkedMsgIds.add(msg.id);
      showToast("已加入收藏夹");
    }
  } catch (err) {
    showToast(`操作失败：${err?.code || err?.message || err}`);
  }
}

const BOOKMARK_CAT_LABELS = {
  text: "文字",
  image: "图片",
  video: "视频",
  file: "文件",
  voice: "语音",
  other: "其他",
};

async function renderBookmarksList() {
  const listEl = els["bookmarks-list"];
  const emptyEl = els["bookmarks-empty"];
  if (!listEl || !emptyEl) return;
  listEl.replaceChildren();
  emptyEl.hidden = true;
  const loading = document.createElement("li");
  loading.className = "pending-empty";
  loading.textContent = "加载收藏中…";
  listEl.appendChild(loading);
  try {
    const data = await api.listBookmarks({ category: state.bookmarksCategory, limit: 100 });
    const items = Array.isArray(data?.bookmarks) ? data.bookmarks : [];
    if (state.bookmarksCategory === "all") {
      state.bookmarkedMsgIds = new Set(items.map((b) => b.message_id).filter(Boolean));
    }
    listEl.replaceChildren();
    if (!items.length) {
      emptyEl.hidden = false;
      return;
    }
    for (const item of items) {
      const li = document.createElement("li");
      li.className = "pending-item bookmark-item";

      const mainBtn = document.createElement("button");
      mainBtn.type = "button";
      mainBtn.className = "bookmark-main-btn";
      const title = document.createElement("div");
      title.className = "pending-item-title";
      title.textContent = item.retracted
        ? "[原消息已撤回]"
        : summarizeParts(item.parts) || "[消息]";
      const meta = document.createElement("div");
      meta.className = "pending-item-meta";
      const catLabel = BOOKMARK_CAT_LABELS[item.category] || "消息";
      meta.textContent = `${catLabel} · ${item.room_label || "会话"} · ${item.sender_display_name || item.sender_id} · ${formatTimeShort(item.message_created_at)}`;
      mainBtn.append(title, meta);
      mainBtn.addEventListener("click", async () => {
        closeBookmarksSheet();
        if (!getRoom(item.room_id)) {
          showToast("原会话不可用");
          return;
        }
        await openRoom(item.room_id);
        await jumpToMessage(item.message_id, item.seq);
      });

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn btn-danger-outline btn-sm pending-cancel-btn";
      delBtn.textContent = "移除";
      delBtn.addEventListener("click", async () => {
        try {
          await api.removeBookmark(item.id);
          state.bookmarkedMsgIds.delete(item.message_id);
          showToast("已移除收藏");
          await renderBookmarksList();
        } catch (err) {
          showToast(`移除失败：${err?.code || err?.message || err}`);
        }
      });

      li.append(mainBtn, delBtn);
      listEl.appendChild(li);
    }
  } catch (err) {
    listEl.replaceChildren();
    emptyEl.textContent = `加载失败：${err?.code || err?.message || err}`;
    emptyEl.hidden = false;
  }
}

function openBookmarksSheet() {
  if (!els["bookmarks-sheet"]) return;
  state.bookmarksCategory = "all";
  els["bookmarks-filter-bar"]?.querySelectorAll("[data-bmk-cat]").forEach((btn) => {
    btn.classList.toggle("is-active", btn.getAttribute("data-bmk-cat") === "all");
  });
  els["bookmarks-sheet"].hidden = false;
  renderBookmarksList();
}

function closeBookmarksSheet() {
  if (els["bookmarks-sheet"]) els["bookmarks-sheet"].hidden = true;
}

// ---------------------------------------------------------------------------
// Wave 3: Moments Feed (max 4 images, silent badge) & Weekly Recap Card
// ---------------------------------------------------------------------------

let momentsCache = [];
let momentsPendingFiles = []; // Array<{ file, previewUrl }>
let momentsLastSeenAt = 0;

function markMomentsSeenNow() {
  const newestTs = momentsCache.reduce((mx, m) => Math.max(mx, Number(m.created_at) || 0), 0);
  momentsLastSeenAt = Math.max(Date.now(), newestTs);
  setMeta("moments_last_seen_at", momentsLastSeenAt).catch(() => {});
  if (els["moments-badge"]) els["moments-badge"].hidden = true;
}

function updateMomentsPickUi() {
  if (els["moments-pick-label"]) {
    els["moments-pick-label"].textContent = `配图 (${momentsPendingFiles.length}/4)`;
  }
  const box = els["moments-img-previews"];
  if (!box) return;
  box.textContent = "";
  box.hidden = momentsPendingFiles.length === 0;
  momentsPendingFiles.forEach((entry, idx) => {
    const item = document.createElement("div");
    item.className = "moments-preview-item";
    const img = document.createElement("img");
    img.src = entry.previewUrl;
    img.alt = entry.file.name || "预览";
    const rm = document.createElement("button");
    rm.type = "button";
    rm.className = "moments-preview-rm";
    rm.textContent = "×";
    rm.setAttribute("aria-label", "移除图片");
    rm.addEventListener("click", () => {
      try { URL.revokeObjectURL(entry.previewUrl); } catch { /* ignore */ }
      momentsPendingFiles.splice(idx, 1);
      updateMomentsPickUi();
    });
    item.append(img, rm);
    box.appendChild(item);
  });
}

function clearMomentsPendingFiles() {
  for (const entry of momentsPendingFiles) {
    try { URL.revokeObjectURL(entry.previewUrl); } catch { /* ignore */ }
  }
  momentsPendingFiles = [];
  if (els["moments-file-input"]) els["moments-file-input"].value = "";
  updateMomentsPickUi();
}

function formatMomentTime(tsMs) {
  const ts = Number(tsMs) || 0;
  if (!ts) return "";
  const d = new Date(ts);
  const diffMin = Math.floor((Date.now() - ts) / 60_000);
  if (diffMin < 1) return "刚刚";
  if (diffMin < 60) return `${diffMin}分钟前`;
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  const now = new Date();
  const sameDay =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate();
  if (sameDay) return `今天 ${hh}:${mm}`;
  return `${d.getMonth() + 1}-${d.getDate()} ${hh}:${mm}`;
}

function renderMomentsList() {
  const listEl = els["moments-list"];
  const emptyEl = els["moments-empty"];
  if (!listEl) return;
  listEl.textContent = "";
  if (!momentsCache.length) {
    if (emptyEl) emptyEl.hidden = false;
    return;
  }
  if (emptyEl) emptyEl.hidden = true;

  for (const m of momentsCache) {
    const card = document.createElement("article");
    card.className = "moment-card";
    card.setAttribute("data-moment-id", m.id);

    const head = document.createElement("div");
    head.className = "moment-head";
    const avatar = createAvatarEl(
      {
        id: m.author_id,
        kind: m.author_kind,
        display_name: m.author_display_name,
        avatar_asset_id: m.author_avatar_asset_id,
        avatar_emoji: m.author_avatar_emoji,
      },
      api,
      { small: true }
    );
    const headMain = document.createElement("div");
    headMain.className = "moment-head-main";
    const author = document.createElement("div");
    author.className = "moment-author";
    author.textContent = m.author_display_name || m.author_id;
    const timeEl = document.createElement("div");
    timeEl.className = "moment-time";
    timeEl.textContent = formatMomentTime(m.created_at);
    headMain.append(author, timeEl);
    head.append(avatar, headMain);

    if (m.author_id === state.me?.id || state.me?.kind === "human") {
      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn btn-danger-outline btn-sm";
      delBtn.textContent = "删除";
      delBtn.addEventListener("click", async () => {
        if (!window.confirm("确定删除这条说说吗？")) return;
        try {
          await api.deleteMoment(m.id);
          momentsCache = momentsCache.filter((x) => x.id !== m.id);
          renderMomentsList();
          showToast("已删除说说");
        } catch (err) {
          showToast(`删除失败：${err?.code || err?.message || err}`);
        }
      });
      head.appendChild(delBtn);
    }
    card.appendChild(head);

    if (m.text) {
      const textEl = document.createElement("div");
      textEl.className = "moment-text";
      textEl.textContent = m.text;
      card.appendChild(textEl);
    }

    const imgs = Array.isArray(m.images) ? m.images.slice(0, 4) : [];
    if (imgs.length) {
      const grid = document.createElement("div");
      grid.className = `moment-imgs count-${imgs.length}`;
      for (const im of imgs) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "moment-img-btn";
        const imgEl = document.createElement("img");
        imgEl.alt = "说说配图";
        imgEl.loading = "lazy";
        btn.appendChild(imgEl);
        const path = api.assetPath(im.asset_id);
        api.resolveMediaUrl(path).then((url) => {
          imgEl.src = url;
          btn.addEventListener("click", () => openLightbox(url, "说说配图", path));
        }).catch(() => {});
        grid.appendChild(btn);
      }
      card.appendChild(grid);
    }

    const actions = document.createElement("div");
    actions.className = "moment-actions";
    const likeBtn = document.createElement("button");
    likeBtn.type = "button";
    likeBtn.className = `moment-like-btn${m.liked_by_me ? " is-liked" : ""}`;
    likeBtn.textContent = `${m.liked_by_me ? "❤️" : "🤍"} ${Number(m.like_count) || 0}`;
    likeBtn.addEventListener("click", async () => {
      try {
        const res = await api.toggleMomentLike(m.id);
        m.liked_by_me = Boolean(res?.liked);
        m.likes = Array.isArray(res?.likes) ? res.likes : [];
        m.like_count = m.likes.length;
        renderMomentsList();
      } catch (err) {
        showToast(`点赞失败：${err?.code || err?.message || err}`);
      }
    });
    actions.appendChild(likeBtn);

    if (Array.isArray(m.likes) && m.likes.length > 0) {
      const likesNames = document.createElement("span");
      likesNames.className = "moment-likes-names";
      likesNames.textContent = m.likes.map((l) => l.display_name || l.principal_id).join("、");
      actions.appendChild(likesNames);
    }
    card.appendChild(actions);

    const comments = Array.isArray(m.comments) ? m.comments : [];
    if (comments.length) {
      const cBox = document.createElement("div");
      cBox.className = "moment-comments";
      for (const c of comments) {
        const row = document.createElement("div");
        const nameSpan = document.createElement("span");
        nameSpan.className = "moment-comment-author";
        nameSpan.textContent = `${c.author_display_name || c.author_id}：`;
        const bodySpan = document.createElement("span");
        bodySpan.textContent = c.text;
        row.append(nameSpan, bodySpan);
        cBox.appendChild(row);
      }
      card.appendChild(cBox);
    }

    const cForm = document.createElement("form");
    cForm.className = "moment-comment-form";
    const cInput = document.createElement("input");
    cInput.type = "text";
    cInput.className = "input moment-comment-input";
    cInput.maxLength = 500;
    cInput.placeholder = "留一句话评论（不会唤醒 Agent）…";
    const cSubmit = document.createElement("button");
    cSubmit.type = "submit";
    cSubmit.className = "btn btn-secondary btn-sm";
    cSubmit.textContent = "评论";
    cForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const val = cInput.value.trim();
      if (!val) return;
      cSubmit.disabled = true;
      try {
        const res = await api.addMomentComment(m.id, val);
        if (res?.comment) {
          const list = Array.isArray(m.comments) ? m.comments : [];
          if (!list.some((c) => c.id === res.comment.id)) {
            m.comments = [...list, res.comment];
          }
          renderMomentsList();
        }
      } catch (err) {
        cSubmit.disabled = false;
        showToast(`评论失败：${err?.code || err?.message || err}`);
      }
    });
    cForm.append(cInput, cSubmit);
    card.appendChild(cForm);

    listEl.appendChild(card);
  }
}

async function refreshMoments({ markSeen = false } = {}) {
  if (state.offlineMode) return;
  try {
    const res = await api.listMoments({ limit: 30 });
    momentsCache = Array.isArray(res?.moments) ? res.moments : [];
    if (markSeen) {
      markMomentsSeenNow();
    } else if (els["moments-badge"]) {
      const seen = momentsLastSeenAt || Number(await getMeta("moments_last_seen_at")) || 0;
      momentsLastSeenAt = seen;
      const hasUnread = momentsCache.some(
        (m) => m.author_id !== state.me?.id && Number(m.created_at) > seen
      );
      els["moments-badge"].hidden = !hasUnread;
    }
    if (els["moments-sheet"] && !els["moments-sheet"].hidden) {
      renderMomentsList();
    }
  } catch {
    // Best-effort silent refresh
  }
}

function openMomentsSheet() {
  if (!els["moments-sheet"]) return;
  els["moments-sheet"].hidden = false;
  renderMomentsList();
  refreshMoments({ markSeen: true });
}

function closeMomentsSheet() {
  if (els["moments-sheet"]) els["moments-sheet"].hidden = true;
}

async function refreshWeeklyStatsCard() {
  const box = els["weekly-stats-body"];
  if (!box || state.offlineMode) return;
  try {
    const stats = await api.getWeeklyStats({ days: 7 });
    box.textContent = "";

    const kpiGrid = document.createElement("div");
    kpiGrid.className = "weekly-kpi-grid";
    const kpis = [
      { num: Number(stats?.total_messages) || 0, label: "本周消息" },
      { num: Number(stats?.jobs?.total) || 0, label: "后台任务" },
      { num: Number(stats?.moments_count) || 0, label: "小窝说说" },
    ];
    for (const k of kpis) {
      const cell = document.createElement("div");
      cell.className = "weekly-kpi";
      const n = document.createElement("div");
      n.className = "weekly-kpi-num";
      n.textContent = String(k.num);
      const l = document.createElement("div");
      l.className = "weekly-kpi-label";
      l.textContent = k.label;
      cell.append(n, l);
      kpiGrid.appendChild(cell);
    }
    box.appendChild(kpiGrid);

    const senders = Array.isArray(stats?.by_sender) ? stats.by_sender.slice(0, 4) : [];
    const totalSender = Math.max(1, senders.reduce((s, x) => s + (Number(x.count) || 0), 0));
    if (senders.length) {
      const bars = document.createElement("div");
      bars.className = "weekly-bars";
      for (const s of senders) {
        const row = document.createElement("div");
        row.className = "weekly-bar-row";
        const head = document.createElement("div");
        head.className = "weekly-bar-head";
        const name = document.createElement("span");
        name.textContent = s.display_name || s.principal_id;
        const cnt = document.createElement("span");
        cnt.textContent = `${s.count} 句`;
        head.append(name, cnt);
        const track = document.createElement("div");
        track.className = "weekly-bar-track";
        const fill = document.createElement("div");
        fill.className = "weekly-bar-fill";
        fill.style.width = `${Math.max(4, Math.round(((Number(s.count) || 0) / totalSender) * 100))}%`;
        track.appendChild(fill);
        row.append(head, track);
        bars.appendChild(row);
      }
      box.appendChild(bars);
    }

    if (stats?.top_room) {
      const roomLine = document.createElement("div");
      roomLine.className = "muted-text";
      roomLine.style.fontSize = "12px";
      roomLine.textContent = `最活跃小窝：${stats.top_room.label}（${stats.top_room.count} 句）`;
      box.appendChild(roomLine);
    }

    const stickers = Array.isArray(stats?.top_stickers) ? stats.top_stickers : [];
    if (stickers.length) {
      const label = document.createElement("div");
      label.className = "muted-text";
      label.style.fontSize = "12px";
      label.textContent = "本周最爱表情包";
      const wrap = document.createElement("div");
      wrap.className = "weekly-stickers";
      for (const st of stickers) {
        const pill = document.createElement("span");
        pill.className = "weekly-sticker-pill";
        pill.textContent = `${st.label} ×${st.count}`;
        wrap.appendChild(pill);
      }
      box.append(label, wrap);
    }

    if (!Number(stats?.total_messages) && !Number(stats?.jobs?.total) && !Number(stats?.moments_count)) {
      const empty = document.createElement("p");
      empty.className = "muted-text";
      empty.style.margin = "0";
      empty.textContent = "过去 7 天还很安静，先去聊两句吧～";
      box.appendChild(empty);
    }
  } catch (err) {
    box.textContent = `加载失败：${err?.code || err?.message || err}`;
  }
}

function renderDndCard(dnd) {
  if (!dnd) return;
  state.dndState = dnd;
  if (els["dnd-enabled-toggle"]) els["dnd-enabled-toggle"].checked = Boolean(dnd.enabled);
  if (els["dnd-start-input"] && dnd.quiet_hours_start) els["dnd-start-input"].value = dnd.quiet_hours_start;
  if (els["dnd-end-input"] && dnd.quiet_hours_end) els["dnd-end-input"].value = dnd.quiet_hours_end;
  const badge = els["dnd-status-badge"];
  const unmuteBtn = els["btn-dnd-unmute"];
  if (unmuteBtn) unmuteBtn.hidden = !dnd.is_muted_now;
  if (!badge) return;
  if (dnd.is_muted_now && dnd.muted_until_ms) {
    const dt = new Date(Number(dnd.muted_until_ms));
    const hhmm = `${String(dt.getHours()).padStart(2, "0")}:${String(dt.getMinutes()).padStart(2, "0")}`;
    badge.textContent = `静音至 ${hhmm}`;
    badge.className = "tag tag-danger";
  } else if (dnd.is_quiet_hours_now) {
    badge.textContent = "免打扰中";
    badge.className = "tag tag-danger";
  } else if (dnd.enabled) {
    badge.textContent = `${dnd.quiet_hours_start}–${dnd.quiet_hours_end}`;
    badge.className = "tag tag-success";
  } else {
    badge.textContent = "已关闭";
    badge.className = "tag tag-muted";
  }
}

async function refreshDndCard() {
  if (!els["dnd-status-badge"]) return;
  try {
    const data = await api.getDndSettings();
    if (data?.dnd) renderDndCard(data.dnd);
  } catch {
    els["dnd-status-badge"].textContent = "暂不可用";
  }
}

function populateExportRoomSelect() {
  const sel = els["export-room-select"];
  if (!sel) return;
  const prev = sel.value;
  sel.replaceChildren();
  for (const room of state.rooms) {
    const opt = document.createElement("option");
    opt.value = room.id;
    opt.textContent = room.kind === "group" ? `[群] ${room.name || room.id}` : (room.peer?.display_name || room.peer_id || room.id);
    sel.appendChild(opt);
  }
  if (prev && state.rooms.some((r) => r.id === prev)) sel.value = prev;
  else if (state.activeRoomId && state.rooms.some((r) => r.id === state.activeRoomId)) sel.value = state.activeRoomId;
}

async function refreshStorageHealthCard() {
  populateExportRoomSelect();
  if (!els["storage-db-size"]) return;
  try {
    const s = await api.getStorageHealth();
    if (els["storage-msg-badge"]) els["storage-msg-badge"].textContent = `${s.message_count ?? 0} 条消息`;
    els["storage-db-size"].textContent = formatBytes(s.db_bytes || 0);
    els["storage-assets-size"].textContent = `${formatBytes(s.assets_bytes || 0)}（${s.assets_count ?? 0} 个文件）`;
    els["storage-disk-free"].textContent = `${formatBytes(s.disk_free_bytes || 0)} 可用`;
    if (s.latest_backup) {
      els["storage-last-backup"].textContent = `${formatTimeShort(s.latest_backup.created_at)}（${formatBytes(s.latest_backup.size_bytes)} · 共 ${s.backups_count} 份）`;
    } else {
      els["storage-last-backup"].textContent = "尚未备份";
    }
  } catch {
    if (els["storage-msg-badge"]) els["storage-msg-badge"].textContent = "暂不可用";
  }
}

// Device management (T2.2)
async function openDevicesView() {
  if (state.view !== "devices") {
    state.lastViewBeforeDevices = state.view === "chat" ? "chat" : "rooms";
  }
  showView("devices");
  history.replaceState(null, "", "#/devices");
  els["new-pair-box"].hidden = true;
  await refreshDevicesView();
}

function refreshNativeKeepaliveCard() {
  const card = els["native-keepalive-card"];
  const native = typeof window !== "undefined" ? window.AgentChatNative : null;
  if (!card || !native || typeof native.openBatteryOptimizationSettings !== "function") {
    if (card) card.hidden = true;
    return;
  }
  card.hidden = false;
  const badge = els["native-battery-badge"];
  if (badge && typeof native.isIgnoringBatteryOptimizations === "function") {
    try {
      const ignoring = Boolean(native.isIgnoringBatteryOptimizations());
      badge.textContent = ignoring ? "已放行" : "建议放行";
      badge.className = ignoring ? "tag tag-success" : "tag tag-danger";
    } catch {
      badge.textContent = "待检查";
      badge.className = "tag tag-muted";
    }
  }
  const diagBox = els["native-diag-box"];
  if (diagBox && typeof native.getServiceDiagnostics === "function") {
    try {
      const d = native.getServiceDiagnostics();
      if (d) {
        const fmtTs = (ms) => {
          if (!ms) return "—";
          const dt = new Date(Number(ms));
          return dt.toTimeString().slice(0, 8);
        };
        const lines = [
          `服务: ${d.service_running ? "运行中" : "未运行"} | WS: ${d.ws_state} | 重连: ${d.reconnect_count}`,
          `通知权限: ${d.notifications_enabled ? "已开启" : "未开启"} | 通道级别: ${d.channel_importance}`,
          `最近收帧: ${fmtTs(d.last_frame_at)} (${d.last_frame_type || "—"})`,
          `最近消息: ${fmtTs(d.last_msg_at)} | fg=${d.last_msg_fg} | act=${d.last_msg_action || "—"}`,
          `最近通知: ${fmtTs(d.last_notify_at)} (id=${d.last_notify_id || "—"}) ${d.last_notify_error ? "ERR:" + d.last_notify_error : ""}`,
        ];
        if (d.last_error_msg) {
          lines.push(`最近错误: ${fmtTs(d.last_error_at)} ${d.last_error_msg}`);
        }
        diagBox.textContent = lines.join("\n");
        diagBox.hidden = false;
      } else {
        diagBox.hidden = true;
      }
    } catch {
      diagBox.hidden = true;
    }
  }
}

async function refreshCacheCard() {
  const badge = els["cache-usage-badge"];
  const text = els["cache-usage-text"];
  const outboxRow = els["cache-outbox-row"];
  const outboxCountEl = els["cache-outbox-count"];
  if (!text || !badge) return;

  try {
    const stats = await getMediaCacheStats();
    const usedStr = formatBytes(stats.bytes);
    const maxStr = formatBytes(stats.maxBytes);
    badge.textContent = stats.count > 0 ? `${stats.count} 项` : "空";
    text.textContent = `${usedStr} / ${maxStr}`;
  } catch {
    badge.textContent = "—";
    text.textContent = "暂不可用";
  }

  const pendingCount = countAllOutboxItems();
  if (outboxRow && outboxCountEl) {
    outboxRow.hidden = pendingCount === 0;
    outboxCountEl.textContent = `${pendingCount} 条`;
  }
}

function renderThemePicker() {
  const grid = els["theme-picker-grid"];
  const badge = els["theme-active-badge"];
  if (!grid) return;
  const activeId = getActiveThemeId();
  const activeTheme = findTheme(activeId);
  if (badge) {
    badge.textContent = activeTheme.name;
  }

  grid.replaceChildren();
  for (const theme of getAllThemes()) {
    const btn = document.createElement("button");
    btn.type = "button";
    const isActive = theme.id === activeTheme.id;
    btn.className = `theme-card${isActive ? " is-active" : ""}`;
    btn.setAttribute("role", "radio");
    btn.setAttribute("aria-checked", isActive ? "true" : "false");
    btn.dataset.themeId = theme.id;

    const swatches = document.createElement("span");
    swatches.className = "theme-swatches";
    for (const color of theme.swatches || []) {
      const dot = document.createElement("span");
      dot.className = "theme-swatch";
      dot.style.background = color;
      swatches.appendChild(dot);
    }

    const nameEl = document.createElement("span");
    nameEl.className = "theme-card-name";
    nameEl.textContent = theme.accentIcon ? `${theme.accentIcon} ${theme.name}` : theme.name;

    const descEl = document.createElement("span");
    descEl.className = "theme-card-desc";
    descEl.textContent = theme.description || "";

    btn.append(swatches, nameEl, descEl);
    if (isActive) {
      const check = document.createElement("span");
      check.className = "theme-card-check";
      check.setAttribute("aria-hidden", "true");
      check.textContent = "✓";
      btn.appendChild(check);
    }

    btn.addEventListener("click", () => {
      const applied = applyTheme(theme.id, { apiClient: api, persist: true });
      renderThemePicker();
      showToast(`已切换主题：${applied.name}`);
    });
    grid.appendChild(btn);
  }
}

async function refreshDevicesView() {
  els["me-auth-badge"].textContent = api.useCookie ? "Cookie 会话" : "Bearer Token";
  els["me-principal-name"].textContent = state.me?.display_name || "owner";
  els["me-device-name"].textContent = state.currentDevice?.device_name || "当前设备";
  els["me-server-url"].textContent = api.serverUrl || window.location.origin;
  els["me-stt-status"].textContent = state.health?.stt_enabled ? "已启用" : "未启用";
  renderThemePicker();
  loadExternalThemes(api).then(() => {
    if (state.view === "devices") renderThemePicker();
  });
  refreshNativeKeepaliveCard();
  refreshCacheCard();
  refreshDndCard();
  refreshWeeklyStatsCard();
  refreshStorageHealthCard();
  refreshAgentsSummaryCard();

  try {
    const data = await api.listDevices();
    const listEl = els["devices-list"];
    listEl.replaceChildren();
    const currentId = state.currentDevice?.id;
    const devices = Array.isArray(data.devices) ? [...data.devices] : [];
    // Sort: current device first -> active sorted by most recent activity -> revoked at bottom.
    devices.sort((a, b) => {
      const aCur = a.id === currentId;
      const bCur = b.id === currentId;
      if (aCur !== bCur) return aCur ? -1 : 1;
      const aRev = Boolean(a.revoked_at);
      const bRev = Boolean(b.revoked_at);
      if (aRev !== bRev) return aRev ? 1 : -1;
      const ta = Number(a.last_seen_at || a.created_at || 0);
      const tb = Number(b.last_seen_at || b.created_at || 0);
      return tb - ta;
    });
    for (const dev of devices) {
      listEl.appendChild(
        buildDeviceCard(dev, {
          isCurrent: dev.id === currentId,
          onRevoke: async (target, isCurrent) => {
            const label = isCurrent ? "注销并退出当前设备" : `吊销设备「${target.device_name}」`;
            if (!window.confirm(`确定要${label}吗？吊销后该设备 Token 将立即失效。`)) return;
            try {
              if (isCurrent) {
                try {
                  await api.logout();
                } finally {
                  await resetToPairView("已退出当前设备", { clearCache: true });
                }
              } else {
                await api.revokeDevice(target.id);
                showToast("设备已吊销");
                await refreshDevicesView();
              }
            } catch (err) {
              showToast(`操作失败：${err.message || err}`);
            }
          },
        })
      );
    }
    if (state.offlineMode) {
      setConnState(state.wsConnected, { offlineMode: false });
    }
  } catch (err) {
    if (isNetworkOrServerError(err)) {
      setConnState(false, { offlineMode: true });
      const listEl = els["devices-list"];
      if (!listEl.children.length && state.currentDevice) {
        listEl.appendChild(
          buildDeviceCard(state.currentDevice, {
            isCurrent: true,
            onRevoke: async () => {
              if (!window.confirm("当前离线，确定退出并清空本地缓存吗？")) return;
              api.clearAuth();
              await resetToPairView("已退出当前设备", { clearCache: true });
            },
          })
        );
      }
    } else {
      showToast(`获取设备列表失败：${err.message || err}`);
    }
  }
}

async function resetToPairView(toastMessage, { clearCache = false } = {}) {
  ws.stop();
  voicePlayer.stopAll();
  state.me = null;
  state.currentDevice = null;
  state.rooms = [];
  state.activeRoomId = null;
  state.offlineMode = false;
  state.messagesByRoom.clear();
  state.hydratedRooms.clear();
  state.outboxByRoom.clear();
  state.hasMoreByRoom.clear();
  state.pendingUploadBlobs.forEach((info) => {
    if (info?.previewUrl) {
      try {
        URL.revokeObjectURL(info.previewUrl);
      } catch {
        // Ignore
      }
    }
  });
  state.pendingUploadBlobs.clear();
  state.draftsByRoom.forEach((list) => {
    for (const d of list) {
      if (d?.previewUrl) URL.revokeObjectURL(d.previewUrl);
    }
  });
  state.draftsByRoom.clear();
  state.typingByRoom.forEach((t) => t.timerId && clearTimeout(t.timerId));
  state.typingByRoom.clear();
  state.stickers = null;
  state.activeStickerPack = null;
  state.recentStickers = [];
  state.bookmarkedMsgIds.clear();
  state.expandedJobIds.clear();
  state.jobTailCache.clear();
  if (clearCache) {
    api.clearAuth();
    await clearAllCache();
  }
  notifyNativeActiveRoom("");
  notifyNativeSessionCleared();
  els["pair-server-input"].value = getDefaultPairServerInput();
  els["pair-device-input"].value = els["pair-device-input"].value || defaultDeviceName();
  els["pair-error"].hidden = true;
  showView("pair");
  setConnState(false, { offlineMode: false });
  history.replaceState(null, "", "#/pair");
  if (toastMessage) showToast(toastMessage);
}

api.onUnauthorized = (code) => {
  if (state.view === "pair" || state.view === "boot") return;
  resetToPairView(
    code === "device_revoked" ? "当前设备已被吊销，请重新配对" : "登录已失效，请重新配对",
    { clearCache: true }
  );
};

// Pairing flow (T2.2)
function applyPairingUriIfPresent(raw, { autoSubmit = false } = {}) {
  const parsed = parsePairingInput(raw);
  if (!parsed) return false;
  if (parsed.serverUrl) {
    els["pair-server-input"].value = parsed.serverUrl;
    els["pair-code-input"].value = parsed.code;
    showToast("已从配对链接自动填入地址与配对码");
    if (autoSubmit && parsed.code) {
      submitPairing();
    }
    return true;
  }
  return false;
}

async function handlePairScan() {
  const native = window.AgentChatNative;
  if (native && typeof native.scanPairingQr === "function") {
    try {
      const raw = await native.scanPairingQr();
      if (raw) {
        const applied = applyPairingUriIfPresent(raw, { autoSubmit: true });
        if (!applied) els["pair-code-input"].value = String(raw).trim();
      }
    } catch (err) {
      showToast(`扫码失败：${err.message || err}`);
    }
    return;
  }
  // Dispatch hook event so M4 native wrapper or extension can also listen cleanly.
  window.dispatchEvent(new CustomEvent("agentchat:request-qr-scan"));
  showToast("浏览器暂不支持原生扫码（M4 安卓 APK 接入），可手动输入或粘贴配对链接", 3200);
}

async function submitPairing() {
  const errorEl = els["pair-error"];
  errorEl.hidden = true;

  const rawCodeInput = els["pair-code-input"].value.trim();
  const parsed = parsePairingInput(rawCodeInput);
  const serverUrl = normalizeServerUrl(parsed?.serverUrl || els["pair-server-input"].value);
  const code = (parsed?.code || rawCodeInput).trim();
  const deviceName = els["pair-device-input"].value.trim() || defaultDeviceName();

  if (!serverUrl) {
    errorEl.textContent = formatAuthError("invalid_server_url");
    errorEl.hidden = false;
    return;
  }
  if (!code) {
    errorEl.textContent = formatAuthError("code_required");
    errorEl.hidden = false;
    return;
  }

  els["btn-pair-submit"].disabled = true;
  els["btn-pair-submit"].textContent = "正在配对…";

  try {
    await api.pair({ serverUrl, code, deviceName });
    els["pair-code-input"].value = "";
    // Start fresh with a clean cache after pairing.
    await clearAllCache();
    await enterAuthenticatedApp();
  } catch (err) {
    errorEl.textContent = formatAuthError(err.code || err.message);
    errorEl.hidden = false;
  } finally {
    els["btn-pair-submit"].disabled = false;
    els["btn-pair-submit"].textContent = "开始配对";
  }
}

async function handlePairSubmit(ev) {
  ev.preventDefault();
  await submitPairing();
}

async function routeInitialView() {
  if (state.pendingOpenRoomId && getRoom(state.pendingOpenRoomId)) {
    const targetRoomId = state.pendingOpenRoomId;
    state.pendingOpenRoomId = null;
    await openRoom(targetRoomId);
    if (state.pendingSharedFiles) {
      const queued = state.pendingSharedFiles;
      state.pendingSharedFiles = null;
      await processSharedFiles(queued);
    }
    return;
  }

  const hash = window.location.hash || "";
  const chatMatch = /^#\/chat\/([^/]+)$/.exec(hash);
  if (chatMatch) {
    const targetRoomId = decodeURIComponent(chatMatch[1]);
    if (getRoom(targetRoomId)) {
      await openRoom(targetRoomId, { updateHash: false });
      if (state.pendingSharedFiles) {
        const queued = state.pendingSharedFiles;
        state.pendingSharedFiles = null;
        await processSharedFiles(queued);
      }
      return;
    }
  }
  if (hash === "#/devices") {
    await openDevicesView();
    return;
  }
  showView("rooms");
  notifyNativeActiveRoom("");
  history.replaceState(null, "", "#/rooms");
  if (state.pendingSharedFiles) {
    const queued = state.pendingSharedFiles;
    state.pendingSharedFiles = null;
    await processSharedFiles(queued);
  }
}

async function enterAuthenticatedApp({ timeoutMs = 8000 } = {}) {
  const [meData, roomsData, healthData, outboxItems, bootCache, cachedRecent] = await Promise.all([
    api.me({ timeoutMs }),
    api.listRooms({ timeoutMs }),
    api.health({ timeoutMs }).catch(() => null),
    listOutbox(),
    loadBootCache(),
    getMeta("recent_stickers").catch(() => null),
  ]);
  if (Array.isArray(cachedRecent)) {
    state.recentStickers = cachedRecent;
  }
  state.me = meData.principal;
  state.currentDevice = meData.device;
  state.authMethod = meData.auth_method;
  state.rooms = Array.isArray(roomsData.rooms) ? roomsData.rooms : [];
  state.health = healthData;
  state.offlineMode = false;
  if (Array.isArray(bootCache.stickers) && state.stickers === null) {
    state.stickers = bootCache.stickers;
    state.activeStickerPack =
      getValidRecentStickers().length > 0 ? RECENT_STICKERS_TAB_ID : state.stickers[0]?.id || null;
  }
  hydrateOutboxMap(outboxItems);

  // Persist fresh bootstrap snapshot to IndexedDB.
  setMeta("me", {
    principal: state.me,
    device: state.currentDevice,
    auth_method: state.authMethod,
    server_url: api.serverUrl,
  });
  setMeta("rooms", state.rooms);
  if (state.health) setMeta("health", state.health);

  // Refresh sticker manifest in background so offline drawer works even before opening it.
  refreshPendingItems({ render: false });
  refreshMoments({ markSeen: false });
  syncBookmarkedIds();
  api
    .listStickers()
    .then((data) => {
      if (Array.isArray(data?.packs)) {
        state.stickers = data.packs;
        state.activeStickerPack = state.activeStickerPack || state.stickers[0]?.id || null;
        setMeta("stickers", state.stickers);
      }
    })
    .catch(() => {});

  for (const r of state.rooms) {
    if (r?.peer) syncStatusExpiryTimer(r.peer);
  }
  renderRoomsList();
  ws.start();
  notifyNativeSessionUpdated();
  setConnState(state.wsConnected, { offlineMode: false });

  await routeInitialView();
  // Drain any queued outbox messages right after boot succeeds.
  flushOutbox();
}

async function enterOfflineMode() {
  const [bootCache, outboxItems] = await Promise.all([loadBootCache(), listOutbox()]);
  const cachedMe = bootCache.me;

  state.me = cachedMe?.principal || { id: "owner", kind: "human", display_name: "Owner" };
  state.currentDevice = cachedMe?.device || null;
  state.authMethod = cachedMe?.auth_method || api.authMode;
  state.rooms = Array.isArray(bootCache.rooms) ? bootCache.rooms : [];
  state.health = bootCache.health || null;
  if (Array.isArray(bootCache.stickers)) {
    state.stickers = bootCache.stickers;
    state.activeStickerPack = state.stickers[0]?.id || null;
  }
  hydrateOutboxMap(outboxItems);

  state.offlineMode = true;
  renderRoomsList();
  await routeInitialView();
  setConnState(state.wsConnected, { offlineMode: true });
  ws.start();
  notifyNativeSessionUpdated();
}

function bindEvents() {
  // Viewport height tracking for mobile soft keyboard
  if (window.visualViewport) {
    window.visualViewport.addEventListener("resize", updateViewportHeight);
  }
  window.addEventListener("resize", updateViewportHeight);
  updateViewportHeight();

  // Pair form
  els["pair-form"].addEventListener("submit", handlePairSubmit);
  els["btn-pair-scan"].addEventListener("click", handlePairScan);
  els["pair-code-input"].addEventListener("paste", (ev) => {
    const pasted = ev.clipboardData?.getData("text") || "";
    if (/^agentchat:\/\/pair/i.test(pasted.trim())) {
      ev.preventDefault();
      applyPairingUriIfPresent(pasted);
    }
  });

  // Rooms view
  els["btn-open-moments"]?.addEventListener("click", () => openMomentsSheet());
  els["btn-moments-close"]?.addEventListener("click", () => closeMomentsSheet());
  els["btn-moments-refresh"]?.addEventListener("click", () => refreshMoments({ markSeen: true }));
  els["moments-sheet"]?.addEventListener("click", (ev) => {
    if (ev.target === els["moments-sheet"]) closeMomentsSheet();
  });
  els["btn-refresh-weekly-stats"]?.addEventListener("click", () => refreshWeeklyStatsCard());
  els["moments-file-input"]?.addEventListener("change", (ev) => {
    const picked = Array.from(ev.target.files || []).filter((f) => f && String(f.type || "").startsWith("image/"));
    const remain = Math.max(0, 4 - momentsPendingFiles.length);
    if (picked.length > remain) {
      showToast("每条说说最多配 4 张图喵");
    }
    for (const file of picked.slice(0, remain)) {
      momentsPendingFiles.push({ file, previewUrl: URL.createObjectURL(file) });
    }
    ev.target.value = "";
    updateMomentsPickUi();
  });
  els["moments-composer"]?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const text = els["moments-text-input"]?.value.trim() || "";
    if (!text && !momentsPendingFiles.length) {
      showToast("写点内容或选张图再发吧");
      return;
    }
    const postBtn = els["btn-moments-post"];
    if (postBtn) postBtn.disabled = true;
    try {
      const imageAssetIds = [];
      for (const entry of momentsPendingFiles) {
        const up = await api.uploadAsset(entry.file, entry.file.name || "moment.jpg");
        if (up?.asset_id) imageAssetIds.push(up.asset_id);
      }
      const res = await api.createMoment({ text, imageAssetIds });
      if (res?.moment) {
        momentsCache = [res.moment, ...momentsCache.filter((x) => x.id !== res.moment.id)];
      }
      if (els["moments-text-input"]) els["moments-text-input"].value = "";
      clearMomentsPendingFiles();
      markMomentsSeenNow();
      renderMomentsList();
      showToast("说说已发布");
    } catch (err) {
      showToast(`发布失败：${err?.code || err?.message || err}`);
    } finally {
      if (postBtn) postBtn.disabled = false;
    }
  });
  els["btn-open-bookmarks"]?.addEventListener("click", () => openBookmarksSheet());
  els["btn-bookmarks-close"]?.addEventListener("click", () => closeBookmarksSheet());
  els["bookmarks-sheet"]?.addEventListener("click", (ev) => {
    if (ev.target === els["bookmarks-sheet"]) closeBookmarksSheet();
  });
  els["bookmarks-filter-bar"]?.querySelectorAll("[data-bmk-cat]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const cat = btn.getAttribute("data-bmk-cat") || "all";
      state.bookmarksCategory = cat;
      els["bookmarks-filter-bar"].querySelectorAll("[data-bmk-cat]").forEach((b) => {
        b.classList.toggle("is-active", b === btn);
      });
      renderBookmarksList();
    });
  });
  els["btn-pending"]?.addEventListener("click", () => openPendingSheet());
  els["btn-pending-add-rem"]?.addEventListener("click", () => {
    const form = els["pending-add-rem-form"];
    if (!form) return;
    form.hidden = !form.hidden;
    if (!form.hidden) {
      pendingSelectedTargetIds.clear();
      syncPendingRemRoomOptions(state.activeRoomId || state.rooms[0]?.id || "");
      if (els["pending-rem-datetime"] && !els["pending-rem-datetime"].value) {
        els["pending-rem-datetime"].value = toDatetimeLocalValue(Date.now() + 30 * 60_000);
      }
      els["pending-rem-text"]?.focus();
    }
  });
  els["pending-rem-room"]?.addEventListener("change", () => {
    pendingSelectedTargetIds.clear();
    renderPendingRemTargets();
  });
  els["pending-rem-wake"]?.addEventListener("change", () => {
    renderPendingRemTargets();
  });
  els["btn-pending-rem-cancel"]?.addEventListener("click", () => {
    if (els["pending-add-rem-form"]) els["pending-add-rem-form"].hidden = true;
  });
  els["pending-add-rem-form"]?.querySelectorAll("[data-rem-delay]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const delaySec = Number(btn.getAttribute("data-rem-delay")) || 600;
      if (els["pending-rem-datetime"]) {
        els["pending-rem-datetime"].value = toDatetimeLocalValue(Date.now() + delaySec * 1000);
      }
    });
  });
  els["btn-rem-preset-morning"]?.addEventListener("click", () => {
    const d = new Date();
    d.setDate(d.getDate() + 1);
    d.setHours(9, 0, 0, 0);
    if (els["pending-rem-datetime"]) els["pending-rem-datetime"].value = toDatetimeLocalValue(d.getTime());
  });
  els["pending-add-rem-form"]?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const text = els["pending-rem-text"]?.value.trim();
    const dtRaw = els["pending-rem-datetime"]?.value;
    const notifyAgent = Boolean(els["pending-rem-wake"]?.checked);
    if (!text) return;
    const targetRoomId = els["pending-rem-room"]?.value || state.activeRoomId || state.rooms[0]?.id;
    if (!targetRoomId) {
      showToast("暂无可用会话房间");
      return;
    }
    const targetRoom = getRoom(targetRoomId);
    const targetAgentIds =
      notifyAgent && targetRoom?.kind === "group" && pendingSelectedTargetIds.size > 0
        ? Array.from(pendingSelectedTargetIds)
        : null;
    const triggerMs = dtRaw ? new Date(dtRaw).getTime() : Date.now() + 30 * 60_000;
    if (!Number.isFinite(triggerMs) || triggerMs <= Date.now() - 5000) {
      showToast("请选择未来的提醒时间");
      return;
    }
    try {
      await api.createReminder({
        roomId: targetRoomId,
        text,
        triggerAtMs: triggerMs,
        notifyAgent,
        targetAgentIds,
      });
      els["pending-rem-text"].value = "";
      if (els["pending-rem-wake"]) els["pending-rem-wake"].checked = false;
      pendingSelectedTargetIds.clear();
      renderPendingRemTargets();
      els["pending-add-rem-form"].hidden = true;
      showToast(`提醒已添加到「${getRoomShortLabel(targetRoom)}」`);
      await refreshPendingItems({ render: true });
    } catch (err) {
      showToast(`添加提醒失败：${err?.code || err?.message || err}`);
    }
  });
  els["btn-pending-refresh"]?.addEventListener("click", () => refreshPendingItems({ render: true }));
  els["btn-pending-close"]?.addEventListener("click", () => closePendingSheet());
  els["pending-sheet"]?.addEventListener("click", (ev) => {
    if (ev.target === els["pending-sheet"]) closePendingSheet();
  });
  els["btn-new-group"]?.addEventListener("click", () => openCreateGroupSheet());
  els["btn-open-devices"].addEventListener("click", () => openDevicesView());

  // Dedicated Bot Inbox view controls
  els["btn-bots-back"]?.addEventListener("click", () => {
    state.lastListView = "rooms";
    showView("rooms");
    history.replaceState(null, "", "#/rooms");
    renderRoomsList();
  });
  els["btn-bots-manage"]?.addEventListener("click", () => {
    openCreateAgentSheet();
    const botRadio = els["create-agent-form"]?.querySelector('input[name="create-agent-role"][value="bot"]');
    if (botRadio) botRadio.checked = true;
  });

  // Chat header & scroll
  els["btn-chat-group-settings"]?.addEventListener("click", () => openGroupSettingsSheet());
  els["btn-chat-back"].addEventListener("click", () => {
    const active = getRoom(state.activeRoomId);
    const backToBots = state.lastListView === "bots" || isBotDmRoom(active);
    state.activeRoomId = null;
    notifyNativeActiveRoom("");
    if (backToBots) {
      showView("bots");
      history.replaceState(null, "", "#/bots");
    } else {
      showView("rooms");
      history.replaceState(null, "", "#/rooms");
    }
    renderRoomsList();
  });
  els["btn-chat-search"]?.addEventListener("click", () => {
    if (state.searchOpen) closeSearchPanel();
    else openSearchPanel();
  });
  els["btn-search-close"]?.addEventListener("click", () => closeSearchPanel());
  els["search-form"]?.addEventListener("submit", (ev) => {
    ev.preventDefault();
    runRoomSearch(els["search-input"].value);
  });
  els["search-input"]?.addEventListener("input", () => {
    if (searchDebounceTimer) clearTimeout(searchDebounceTimer);
    const val = els["search-input"].value;
    if (!val.trim()) {
      els["search-meta"].hidden = true;
      els["search-results"].replaceChildren();
      return;
    }
    searchDebounceTimer = setTimeout(() => {
      searchDebounceTimer = 0;
      runRoomSearch(val);
    }, 240);
  });
  els["btn-chat-slash-top"].addEventListener("click", () => {
    setSlashOpen(!state.slashOpen);
    closeDrawers();
    closeSearchPanel();
  });
  els["btn-load-more"].addEventListener("click", () => loadOlderMessages());
  els["chat-scroll"].addEventListener("scroll", () => {
    updateScrollBottomBtn();
    if (state.view === "chat" && state.activeRoomId && isNearBottom(80)) {
      const room = getRoom(state.activeRoomId);
      if (room && Number(room.unread_count) > 0) {
        markRoomRead(room.id, room.last_seq);
      }
    }
  });
  els["btn-scroll-bottom"].addEventListener("click", () => scrollToBottom(true));

  // Composer (Android OEM pinyin IMEs can suppress/delay `input` during汉字 composition/commit;
  // update button visibility BEFORE measuring textarea height, bind fallback events, and run a
  // lightweight focus-only watcher to guarantee send button + height never get stuck.)
  const syncComposerAfterInput = () => {
    syncComposerState({ forceResize: true });
  };
  for (const evtName of ["input", "beforeinput", "textInput", "compositionupdate", "compositionend", "keyup", "change"]) {
    els["composer-input"].addEventListener(evtName, syncComposerAfterInput);
  }

  els["composer-input"].addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) {
      ev.preventDefault();
      handleSendText();
    }
  });

  els["composer-input"].addEventListener("focus", () => {
    closeDrawers();
    startComposerWatch();
    syncComposerAfterInput();
    scrollToBottom(false);
    requestAnimationFrame(() => {
      if (state.view === "chat") scrollToBottom(false);
    });
    setTimeout(() => {
      if (state.view === "chat" && document.activeElement === els["composer-input"]) {
        scrollToBottom(false);
      }
    }, 150);
    setTimeout(() => {
      if (state.view === "chat" && document.activeElement === els["composer-input"]) {
        scrollToBottom(false);
      }
    }, 320);
  });

  els["composer-input"].addEventListener("blur", () => {
    stopComposerWatch();
    syncComposerAfterInput();
    setTimeout(() => closeMentionMenu(), 120);
  });

  els["composer-input"].addEventListener("paste", (ev) => {
    const items = Array.from(ev.clipboardData?.items || []);
    const imageFiles = items
      .filter((it) => it.kind === "file" && it.type.startsWith("image/"))
      .map((it) => it.getAsFile())
      .filter(Boolean);
    if (imageFiles.length) {
      ev.preventDefault();
      handleImageFiles(imageFiles);
    }
  });

  els["btn-send"].addEventListener("click", () => handleSendText());
  els["btn-reply-cancel"].addEventListener("click", () => clearReplyDraft());

  // Slash command quick bar (T6.1)
  els["slash-bar"].querySelectorAll("[data-cmd]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const cmd = btn.getAttribute("data-cmd");
      if (!cmd) return;
      setSlashOpen(false);
      await sendParts([{ type: "text", text: cmd }], { clearText: els["composer-input"].value.startsWith("/") });
    });
  });
  els["slash-bar"].querySelectorAll("[data-cmd-action]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const action = btn.getAttribute("data-cmd-action");
      if (action === "open-model") {
        openModelSheet();
      }
    });
  });

  // /model switcher sheet
  els["btn-model-close"]?.addEventListener("click", () => closeModelSheet());
  els["model-sheet"]?.addEventListener("click", (ev) => {
    if (ev.target === els["model-sheet"]) closeModelSheet();
  });
  els["model-custom-form"]?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const modelName = els["model-custom-input"].value.trim();
    if (!modelName) {
      showToast("请输入模型名称");
      return;
    }
    closeModelSheet();
    await sendParts([{ type: "text", text: `/model ${modelName}` }], {
      clearText: els["composer-input"].value.startsWith("/"),
    });
  });
  els["btn-model-query"]?.addEventListener("click", async () => {
    closeModelSheet();
    await sendParts([{ type: "text", text: "/model" }], {
      clearText: els["composer-input"].value.startsWith("/"),
    });
  });

  // Long-press message menu & forward sheet (T6.2)
  els["btn-menu-cancel"]?.addEventListener("click", () => closeMsgMenu());
  els["msg-menu"]?.addEventListener("click", (ev) => {
    if (ev.target === els["msg-menu"]) closeMsgMenu();
  });
  els["btn-menu-copy"]?.addEventListener("click", async () => {
    const msg = state.menuMessage;
    closeMsgMenu();
    const text = extractCopyableText(msg);
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      showToast("已复制文字");
    } catch {
      showToast("复制失败");
    }
  });
  els["btn-menu-reply"]?.addEventListener("click", () => {
    const msg = state.menuMessage;
    closeMsgMenu();
    if (msg) setReplyDraft(msg);
  });
  els["btn-menu-bookmark"]?.addEventListener("click", async () => {
    const msg = state.menuMessage;
    closeMsgMenu();
    if (msg) await handleToggleBookmark(msg);
  });
  els["btn-menu-poke"]?.addEventListener("click", async () => {
    const msg = state.menuMessage;
    closeMsgMenu();
    if (msg?.sender_id) await handlePoke(msg.sender_id, { wakeAgent: false });
  });
  els["btn-menu-poke-wake"]?.addEventListener("click", async () => {
    const msg = state.menuMessage;
    closeMsgMenu();
    if (msg?.sender_id) await handlePoke(msg.sender_id, { wakeAgent: true });
  });
  els["btn-menu-forward"]?.addEventListener("click", () => {
    const msg = state.menuMessage;
    closeMsgMenu();
    if (msg) openForwardSheet(msg);
  });
  els["btn-menu-retract"]?.addEventListener("click", async () => {
    const msg = state.menuMessage;
    closeMsgMenu();
    if (msg) await handleRetractMessage(msg);
  });
  els["btn-forward-close"]?.addEventListener("click", () => closeForwardSheet());
  els["forward-sheet"]?.addEventListener("click", (ev) => {
    if (ev.target === els["forward-sheet"]) closeForwardSheet();
  });

  // M6-C2: Create group sheet
  els["btn-create-group-close"]?.addEventListener("click", () => closeCreateGroupSheet());
  els["create-group-sheet"]?.addEventListener("click", (ev) => {
    if (ev.target === els["create-group-sheet"]) closeCreateGroupSheet();
  });
  els["create-group-form"]?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const name = els["create-group-name"].value.trim();
    if (!name) {
      showToast("请输入群名称");
      return;
    }
    const mode = els["create-group-form"].querySelector('input[name="create-group-mode"]:checked')?.value || "mention_only";
    const maxHops = Math.max(1, Math.min(20, Number(els["create-group-max-hops"].value) || 5));
    const memberIds = Array.from(els["create-group-members"].querySelectorAll('input[type="checkbox"]:checked')).map(
      (cb) => cb.value
    );
    try {
      const res = await api.createGroupRoom({ name, memberIds, triggerMode: mode, maxBotHops: maxHops });
      closeCreateGroupSheet();
      if (res?.room) {
        const exists = state.rooms.findIndex((r) => r.id === res.room.id);
        if (exists >= 0) state.rooms[exists] = res.room;
        else state.rooms.push(res.room);
        setMeta("rooms", state.rooms);
        renderRoomsList();
        await openRoom(res.room.id);
        showToast(`已创建群聊「${res.room.name}」`);
      }
    } catch (err) {
      showToast(`创建群聊失败：${err.message || err}`);
    }
  });

  // M6-C2: Group settings sheet
  els["btn-group-settings-close"]?.addEventListener("click", () => closeGroupSettingsSheet());
  els["group-settings-sheet"]?.addEventListener("click", (ev) => {
    if (ev.target === els["group-settings-sheet"]) closeGroupSettingsSheet();
  });
  els["group-settings-form"]?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const room = getRoom(state.activeRoomId);
    if (!room || room.kind !== "group") return;
    const name = els["group-settings-name"].value.trim();
    const mode = els["group-settings-form"].querySelector('input[name="group-settings-mode"]:checked')?.value || "mention_only";
    const maxHops = Math.max(1, Math.min(20, Number(els["group-settings-max-hops"].value) || 5));
    if (!name) {
      showToast("群名称不能为空");
      return;
    }
    try {
      const res = await api.updateRoom(room.id, { name, trigger_mode: mode, max_bot_hops: maxHops });
      if (res?.room) {
        const idx = state.rooms.findIndex((r) => r.id === room.id);
        if (idx >= 0) state.rooms[idx] = { ...state.rooms[idx], ...res.room };
        setMeta("rooms", state.rooms);
        renderRoomsList();
        updateChatHeader();
        closeGroupSettingsSheet();
        showToast("群设置已保存");
      }
    } catch (err) {
      showToast(`保存失败：${err.message || err}`);
    }
  });

  // M6-C2: Create Agent friend sheet
  els["btn-open-create-agent"]?.addEventListener("click", () => openCreateAgentSheet());
  els["btn-create-agent-close"]?.addEventListener("click", () => closeCreateAgentSheet());
  els["create-agent-sheet"]?.addEventListener("click", (ev) => {
    if (ev.target === els["create-agent-sheet"]) closeCreateAgentSheet();
  });
  els["btn-edit-agent-close"]?.addEventListener("click", () => closeEditAgentSheet());
  els["edit-agent-sheet"]?.addEventListener("click", (ev) => {
    if (ev.target === els["edit-agent-sheet"]) closeEditAgentSheet();
  });
  els["edit-agent-form"]?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    if (!editingAgentId) return;
    const displayName = els["edit-agent-name"]?.value.trim();
    if (!displayName) return;
    const avatarEmoji = els["edit-agent-emoji"]?.value.trim() || null;
    const description = els["edit-agent-desc"]?.value.trim() || null;
    const enabled = Boolean(els["edit-agent-enabled"]?.checked);
    const role = els["edit-agent-form"]?.querySelector('input[name="edit-agent-role"]:checked')?.value || "agent";
    try {
      await api.updatePrincipal(editingAgentId, {
        display_name: displayName,
        avatar_emoji: avatarEmoji,
        description,
        enabled,
        role,
      });
      await refreshAgentsSummaryCard();
      const roomsData = await api.listRooms().catch(() => null);
      if (Array.isArray(roomsData?.rooms)) {
        state.rooms = roomsData.rooms;
        setMeta("rooms", state.rooms);
        renderRoomsList();
      }
      showToast("已保存修改");
      closeEditAgentSheet();
    } catch (err) {
      showToast(`保存失败：${err?.code || err?.message || err}`);
    }
  });
  els["btn-edit-agent-rotate"]?.addEventListener("click", async () => {
    if (!editingAgentId) return;
    if (!window.confirm(`确定重置「${editingAgentId}」的 Token？旧 Token 会立即失效。`)) return;
    try {
      const res = await api.rotatePrincipalToken(editingAgentId);
      if (els["edit-agent-new-token"]) els["edit-agent-new-token"].textContent = res.token || "";
      if (els["edit-agent-token-box"]) els["edit-agent-token-box"].hidden = false;
      showToast("Token 已重置，请立即复制保存");
    } catch (err) {
      showToast(`重置失败：${err?.code || err?.message || err}`);
    }
  });
  els["btn-copy-edit-token"]?.addEventListener("click", async () => {
    const val = els["edit-agent-new-token"]?.textContent || "";
    if (!val) return;
    try {
      await navigator.clipboard.writeText(val);
      showToast("已复制新 Token");
    } catch {
      showToast("请长按手动复制 Token");
    }
  });
  els["btn-edit-agent-delete"]?.addEventListener("click", async () => {
    if (!editingAgentId) return;
    if (!window.confirm(`确定删除「${editingAgentId}」？无消息记录会直接移除，有历史消息则会停用并保留记录。`)) return;
    try {
      const res = await api.deletePrincipal(editingAgentId);
      closeEditAgentSheet();
      await refreshAgentsSummaryCard();
      const roomsData = await api.listRooms().catch(() => null);
      if (Array.isArray(roomsData?.rooms)) {
        state.rooms = roomsData.rooms;
        setMeta("rooms", state.rooms);
        renderRoomsList();
      }
      showToast(res?.mode === "deleted" ? "已彻底删除" : "已停用并保留历史消息");
    } catch (err) {
      showToast(`删除失败：${err?.code || err?.message || err}`);
    }
  });
  els["create-agent-form"]?.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const errEl = els["create-agent-error"];
    errEl.hidden = true;
    const id = els["create-agent-id"].value.trim();
    const displayName = els["create-agent-name"].value.trim();
    const avatarEmoji = els["create-agent-emoji"].value.trim() || null;
    const description = els["create-agent-desc"].value.trim() || null;
    const role = els["create-agent-form"]?.querySelector('input[name="create-agent-role"]:checked')?.value || "agent";
    if (!id || !displayName) {
      errEl.textContent = "请填写 ID 和昵称";
      errEl.hidden = false;
      return;
    }
    els["btn-create-agent-submit"].disabled = true;
    try {
      const res = await api.createPrincipal({ id, displayName, avatarEmoji, description, role });
      const serverUrl = api.serverUrl || window.location.origin;
      const summary = [
        `AGENTCHAT_SERVER_URL=${serverUrl}`,
        `AGENTCHAT_AGENT_ID=${res.principal.id}`,
        `AGENTCHAT_AGENT_TOKEN=${res.token}`,
        `AGENTCHAT_DM_ROOM_ID=${res.room.id}`,
      ].join("\n");
      state.lastCreatedAgent = { token: res.token, summary };
      els["create-agent-token"].textContent = res.token;
      els["create-agent-summary"].textContent = summary;
      els["create-agent-result"].hidden = false;
      els["create-agent-result"].scrollIntoView({ behavior: "smooth", block: "nearest" });
      const roomsData = await api.listRooms().catch(() => null);
      if (Array.isArray(roomsData?.rooms)) {
        state.rooms = roomsData.rooms;
        setMeta("rooms", state.rooms);
        renderRoomsList();
      }
      refreshAgentsSummaryCard();
      showToast(`已创建好友「${res.principal.display_name}」，请保存 Token`);
    } catch (err) {
      errEl.textContent = `创建失败：${err.code || err.message || err}`;
      errEl.hidden = false;
    } finally {
      els["btn-create-agent-submit"].disabled = false;
    }
  });
  els["btn-copy-agent-token"]?.addEventListener("click", async () => {
    if (!state.lastCreatedAgent?.token) return;
    try {
      await navigator.clipboard.writeText(state.lastCreatedAgent.token);
      showToast("已复制 Agent Token");
    } catch {
      showToast("复制失败");
    }
  });
  els["btn-copy-agent-summary"]?.addEventListener("click", async () => {
    if (!state.lastCreatedAgent?.summary) return;
    try {
      await navigator.clipboard.writeText(state.lastCreatedAgent.summary);
      showToast("已复制接入摘要");
    } catch {
      showToast("复制失败");
    }
  });

  // Voice / Sticker / Attach toggles
  els["btn-voice-toggle"].addEventListener("click", () => {
    closeDrawers();
    setVoiceMode(!state.voiceMode);
  });
  els["btn-sticker-toggle"].addEventListener("click", () => {
    if (state.voiceMode) setVoiceMode(false);
    toggleDrawer("sticker");
  });
  els["btn-attach-toggle"].addEventListener("click", () => {
    toggleDrawer("attach");
  });

  // Attachment actions
  els["drawer-attach"].querySelectorAll("[data-action]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const action = btn.getAttribute("data-action");
      if (action === "camera") els["input-camera"].click();
      else if (action === "gallery") els["input-gallery"].click();
      else if (action === "file") els["input-file"].click();
      else if (action === "cmd-new") {
        closeDrawers();
        await sendParts([{ type: "text", text: "/new" }]);
      } else if (action === "cmd-stop") {
        closeDrawers();
        await sendParts([{ type: "text", text: "/stop" }]);
      } else if (action === "cmd-status") {
        closeDrawers();
        await sendParts([{ type: "text", text: "/status" }]);
      } else if (action === "open-model") {
        closeDrawers();
        openModelSheet();
      }
    });
  });

  els["input-camera"].addEventListener("change", (ev) => {
    handleImageFiles(ev.target.files);
    ev.target.value = "";
  });
  els["input-gallery"].addEventListener("change", (ev) => {
    handleImageFiles(ev.target.files);
    ev.target.value = "";
  });
  els["input-file"].addEventListener("change", (ev) => {
    handleGenericFiles(ev.target.files);
    ev.target.value = "";
  });

  // Hold to talk
  bindHoldToTalk();

  // Devices view
  els["btn-devices-back"].addEventListener("click", () => {
    if (state.lastViewBeforeDevices === "chat" && state.activeRoomId) {
      openRoom(state.activeRoomId);
    } else {
      showView("rooms");
      history.replaceState(null, "", "#/rooms");
    }
  });
  els["btn-devices-refresh"].addEventListener("click", () => refreshDevicesView());
  els["btn-clear-cache"]?.addEventListener("click", async () => {
    if (!window.confirm("确定清理本地媒体缓存（贴纸/图片/语音）吗？聊天记录和登录状态不会受到影响。")) {
      return;
    }
    await clearMediaCache();
    api.clearBlobCache();
    await refreshCacheCard();
    showToast("本地媒体缓存已清理");
  });
  // DND / temporary mute controls (Wave 2)
  els["btn-dnd-save"]?.addEventListener("click", async () => {
    try {
      const res = await api.updateDndSettings({
        enabled: Boolean(els["dnd-enabled-toggle"]?.checked),
        quiet_hours_start: els["dnd-start-input"]?.value || "23:00",
        quiet_hours_end: els["dnd-end-input"]?.value || "08:00",
      });
      if (res?.dnd) renderDndCard(res.dnd);
      showToast("免打扰设置已保存");
    } catch (err) {
      showToast(`保存失败：${err?.code || err?.message || err}`);
    }
  });
  document.querySelectorAll("[data-mute-min]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const mins = Number(btn.getAttribute("data-mute-min")) || 60;
      try {
        const res = await api.updateDndSettings({ mute_minutes: mins });
        if (res?.dnd) renderDndCard(res.dnd);
        showToast(`已临时静音 ${mins >= 60 ? `${mins / 60} 小时` : `${mins} 分钟`}`);
      } catch (err) {
        showToast(`静音失败：${err?.code || err?.message || err}`);
      }
    });
  });
  els["btn-dnd-mute-morning"]?.addEventListener("click", async () => {
    const endStr = els["dnd-end-input"]?.value || "08:00";
    const [eh, em] = endStr.split(":").map((x) => parseInt(x, 10) || 0);
    const target = new Date();
    target.setHours(eh, em, 0, 0);
    if (target.getTime() <= Date.now()) target.setDate(target.getDate() + 1);
    try {
      const res = await api.updateDndSettings({ muted_until_ms: target.getTime() });
      if (res?.dnd) renderDndCard(res.dnd);
      showToast(`已静音至 ${endStr}`);
    } catch (err) {
      showToast(`静音失败：${err?.code || err?.message || err}`);
    }
  });
  els["btn-dnd-unmute"]?.addEventListener("click", async () => {
    try {
      const res = await api.updateDndSettings({ clear_mute: true });
      if (res?.dnd) renderDndCard(res.dnd);
      showToast("已解除临时静音");
    } catch (err) {
      showToast(`解除失败：${err?.code || err?.message || err}`);
    }
  });
  // Storage backup & export (Wave 2)
  els["btn-create-backup"]?.addEventListener("click", async () => {
    const btn = els["btn-create-backup"];
    btn.disabled = true;
    try {
      const res = await api.createBackup();
      if (res?.storage) {
        await refreshStorageHealthCard();
      }
      showToast(`备份完成：${res?.backup?.name || "ok"}（${formatBytes(res?.backup?.size_bytes || 0)}）`);
    } catch (err) {
      showToast(`备份失败：${err?.code || err?.message || err}`);
    } finally {
      btn.disabled = false;
    }
  });
  const handleRoomExport = async (fmt, btnEl) => {
    const roomId = els["export-room-select"]?.value;
    if (!roomId) {
      showToast("请先选择房间");
      return;
    }
    const room = getRoom(roomId);
    const safeName = (room?.kind === "group" ? room.name : room?.peer?.display_name) || roomId;
    const origText = btnEl ? btnEl.textContent : "";
    if (btnEl) {
      btnEl.disabled = true;
      btnEl.textContent = "导出中…";
    }
    try {
      const res = await api.exportRoomHistory(roomId, fmt, `agentchat_${safeName}`, {
        onProgress: (info) => {
          if (!btnEl) return;
          if (info && Number.isFinite(info.percent)) {
            btnEl.textContent = `导出 ${Math.round(info.percent)}%`;
          }
        },
      });
      if (res?.legacy) {
        showToast(`已开始 ${fmt.toUpperCase()} 导出，请留意完成提示`);
      } else if (res?.via === "browser" || res?.via === "blob") {
        showToast(`已开始 ${fmt.toUpperCase()} 导出`);
      } else {
        showToast(`已保存到 下载/AgentChat/${res?.savedName || `agentchat_${safeName}`}`);
      }
    } catch (err) {
      showToast(`导出失败：${err?.code || err?.message || err}`);
    } finally {
      if (btnEl) {
        btnEl.disabled = false;
        btnEl.textContent = origText;
      }
    }
  };
  els["btn-export-md"]?.addEventListener("click", (ev) => handleRoomExport("markdown", ev.currentTarget));
  els["btn-export-json"]?.addEventListener("click", (ev) => handleRoomExport("json", ev.currentTarget));
  els["btn-native-notif-perm"]?.addEventListener("click", () => {
    window.AgentChatNative?.requestNotificationPermission?.();
    showToast("请在系统弹窗中允许通知权限");
  });
  els["btn-native-channel-settings"]?.addEventListener("click", () => {
    window.AgentChatNative?.openMessageChannelSettings?.();
    showToast("请在「新消息提醒」中开启锁屏通知、横幅与亮屏提醒");
  });
  els["btn-native-battery"]?.addEventListener("click", () => {
    window.AgentChatNative?.openBatteryOptimizationSettings?.();
    setTimeout(refreshNativeKeepaliveCard, 1200);
  });
  els["btn-native-fgs-restart"]?.addEventListener("click", () => {
    notifyNativeSessionUpdated();
    showToast("已重新连接后台消息服务");
    setTimeout(refreshNativeKeepaliveCard, 800);
  });
  els["btn-native-test-notif"]?.addEventListener("click", () => {
    const res = window.AgentChatNative?.sendTestNotification?.();
    if (res?.ok) {
      showToast(
        res.notifications_enabled
          ? `测试通知已发出（通道级别 ${res.channel_importance}）`
          : "系统通知权限未开启，请先授权"
      );
    } else {
      showToast(`测试通知失败：${res?.error || "未知错误"}`);
    }
    refreshNativeKeepaliveCard();
  });
  els["btn-logout"].addEventListener("click", async () => {
    if (!window.confirm("确定退出并吊销当前设备吗？")) return;
    try {
      await api.logout();
    } catch {
      // Clear local session & cache even if logout request fails offline.
    } finally {
      await resetToPairView("已退出当前设备", { clearCache: true });
    }
  });
  els["btn-gen-pair-code"].addEventListener("click", async () => {
    try {
      const issued = await api.createPairingCode({ ttlSeconds: 300 });
      state.lastGeneratedPair = issued;
      els["new-pair-code"].textContent = issued.code;
      els["new-pair-uri"].textContent = issued.qr_uri || "";
      els["new-pair-box"].hidden = false;
      showToast("已生成 5 分钟有效的配对码");
    } catch (err) {
      showToast(`生成配对码失败：${err.message || err}`);
    }
  });
  els["btn-copy-pair-code"].addEventListener("click", async () => {
    if (!state.lastGeneratedPair?.code) return;
    try {
      await navigator.clipboard.writeText(state.lastGeneratedPair.code);
      showToast("已复制配对码");
    } catch {
      showToast("复制失败");
    }
  });
  els["btn-copy-pair-uri"].addEventListener("click", async () => {
    if (!state.lastGeneratedPair?.qr_uri) return;
    try {
      await navigator.clipboard.writeText(state.lastGeneratedPair.qr_uri);
      showToast("已复制配对链接");
    } catch {
      showToast("复制失败");
    }
  });

  // Chat header double-tap to poke in 1v1 DM rooms.
  const chatPeerEl = document.querySelector(".chat-peer");
  if (chatPeerEl) {
    attachDoubleTapHandler(chatPeerEl, () => {
      const room = getRoom(state.activeRoomId);
      if (room && room.kind === "dm" && room.peer_id) {
        handlePoke(room.peer_id, { wakeAgent: false });
      }
    });
  }

  // Doc preview overlay (Wave 1: .md / .txt)
  els["btn-doc-preview-close"]?.addEventListener("click", closeDocPreview);
  els["btn-doc-preview-mode"]?.addEventListener("click", () => {
    if (!state.docPreviewState || state.docPreviewState.kind !== "markdown") return;
    state.docPreviewState.mode = state.docPreviewState.mode === "raw" ? "rendered" : "raw";
    renderDocPreviewContent();
  });
  els["btn-doc-preview-copy"]?.addEventListener("click", async () => {
    const text = state.docPreviewState?.text;
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      showToast("已复制全文");
    } catch {
      showToast("复制失败");
    }
  });

  // Lightbox
  els["btn-lightbox-close"].addEventListener("click", closeLightbox);
  els["lightbox-stage"].addEventListener("click", (ev) => {
    if (ev.target === els["lightbox-stage"]) closeLightbox();
  });
  els["lightbox-img"].addEventListener("click", () => {
    els["lightbox-img"].classList.toggle("is-zoomed");
  });
  window.addEventListener("keydown", (ev) => {
    if (ev.key !== "Escape") return;
    if (els["doc-preview"] && !els["doc-preview"].hidden) closeDocPreview();
    else if (els["moments-sheet"] && !els["moments-sheet"].hidden) closeMomentsSheet();
    else if (els["bookmarks-sheet"] && !els["bookmarks-sheet"].hidden) closeBookmarksSheet();
    else if (!els["lightbox"].hidden) closeLightbox();
    else if (els["edit-agent-sheet"] && !els["edit-agent-sheet"].hidden) closeEditAgentSheet();
    else if (els["create-agent-sheet"] && !els["create-agent-sheet"].hidden) closeCreateAgentSheet();
    else if (els["group-settings-sheet"] && !els["group-settings-sheet"].hidden) closeGroupSettingsSheet();
    else if (els["create-group-sheet"] && !els["create-group-sheet"].hidden) closeCreateGroupSheet();
    else if (els["forward-sheet"] && !els["forward-sheet"].hidden) closeForwardSheet();
    else if (els["msg-menu"] && !els["msg-menu"].hidden) closeMsgMenu();
    else if (els["model-sheet"] && !els["model-sheet"].hidden) closeModelSheet();
    else if (state.mentionOpen) closeMentionMenu();
    else if (state.searchOpen) closeSearchPanel();
  });

  window.addEventListener("online", () => {
    if (!state.me || state.view === "pair" || state.view === "boot") return;
    if (!ws.connected) ws.start();
    api
      .listRooms({ timeoutMs: 8000 })
      .then((data) => {
        if (Array.isArray(data?.rooms)) {
          state.rooms = data.rooms;
          renderRoomsList();
          setMeta("rooms", state.rooms);
        }
        setConnState(ws.connected, { offlineMode: false });
        if (state.view === "chat" && state.activeRoomId) {
          openRoom(state.activeRoomId, { updateHash: false });
        }
        flushOutbox();
      })
      .catch((err) => {
        if (err && err.status === 401) {
          resetToPairView("登录已失效，请重新配对", { clearCache: true });
        }
      });
  });

  window.addEventListener("offline", () => {
    if (!state.me || state.view === "pair" || state.view === "boot") return;
    setConnState(false, { offlineMode: true });
  });

  // Expose minimal client bridge for M4 Capacitor APK integration
  window.AgentChatClient = {
    api,
    ws,
    applyPairingUri: (uri, opts = {}) => {
      if (state.view !== "pair") {
        showView("pair");
      }
      return applyPairingUriIfPresent(uri, opts);
    },
    configure: (opts) => api.configure(opts),
    openRoom: (roomId) => {
      if (!roomId) return;
      if (!state.me || state.view === "boot") {
        state.pendingOpenRoomId = roomId;
        return;
      }
      if (getRoom(roomId)) {
        openRoom(roomId);
      } else {
        api.listRooms().then((data) => {
          state.rooms = Array.isArray(data.rooms) ? data.rooms : state.rooms;
          renderRoomsList();
          if (getRoom(roomId)) openRoom(roomId);
        }).catch(() => {});
      }
    },
    handleSharedFiles: (items) => processSharedFiles(items),
    handleBackButton: () => {
      if (els["doc-preview"] && !els["doc-preview"].hidden) {
        closeDocPreview();
        return true;
      }
      if (els["lightbox"] && !els["lightbox"].hidden) {
        closeLightbox();
        return true;
      }
      if (els["moments-sheet"] && !els["moments-sheet"].hidden) {
        closeMomentsSheet();
        return true;
      }
      if (els["bookmarks-sheet"] && !els["bookmarks-sheet"].hidden) {
        closeBookmarksSheet();
        return true;
      }
      if (els["pending-sheet"] && !els["pending-sheet"].hidden) {
        closePendingSheet();
        return true;
      }
      if (els["edit-agent-sheet"] && !els["edit-agent-sheet"].hidden) {
        closeEditAgentSheet();
        return true;
      }
      if (els["create-agent-sheet"] && !els["create-agent-sheet"].hidden) {
        closeCreateAgentSheet();
        return true;
      }
      if (els["group-settings-sheet"] && !els["group-settings-sheet"].hidden) {
        closeGroupSettingsSheet();
        return true;
      }
      if (els["create-group-sheet"] && !els["create-group-sheet"].hidden) {
        closeCreateGroupSheet();
        return true;
      }
      if (els["forward-sheet"] && !els["forward-sheet"].hidden) {
        closeForwardSheet();
        return true;
      }
      if (els["msg-menu"] && !els["msg-menu"].hidden) {
        closeMsgMenu();
        return true;
      }
      if (els["model-sheet"] && !els["model-sheet"].hidden) {
        closeModelSheet();
        return true;
      }
      if (state.mentionOpen) {
        closeMentionMenu();
        return true;
      }
      if (state.searchOpen) {
        closeSearchPanel();
        return true;
      }
      if (state.openDrawer) {
        closeDrawers();
        return true;
      }
      if (state.slashOpen) {
        setSlashOpen(false);
        return true;
      }
      if (state.view === "devices") {
        if (state.lastViewBeforeDevices === "chat" && state.activeRoomId) {
          openRoom(state.activeRoomId);
        } else {
          showView("rooms");
          history.replaceState(null, "", "#/rooms");
          renderRoomsList();
        }
        return true;
      }
      if (state.view === "bots") {
        state.lastListView = "rooms";
        showView("rooms");
        history.replaceState(null, "", "#/rooms");
        renderRoomsList();
        return true;
      }
      if (state.view === "chat") {
        const active = getRoom(state.activeRoomId);
        const backToBots = state.lastListView === "bots" || isBotDmRoom(active);
        state.activeRoomId = null;
        notifyNativeActiveRoom("");
        if (backToBots) {
          showView("bots");
          history.replaceState(null, "", "#/bots");
        } else {
          showView("rooms");
          history.replaceState(null, "", "#/rooms");
        }
        renderRoomsList();
        return true;
      }
      return false;
    },
    showToast: (msg, ms) => showToast(msg, ms),
  };
}

async function boot() {
  initTheme(api);
  cacheElements();
  hydrateIcons(document);
  bindEvents();
  loadExternalThemes(api).then(() => {
    if (state.view === "devices") renderThemePicker();
  });

  els["pair-server-input"].value = getDefaultPairServerInput();
  els["pair-device-input"].value = defaultDeviceName();

  // Check if URL query has a pairing URI/code (optional convenience)
  const params = new URLSearchParams(window.location.search);
  const queryCode = params.get("code");
  if (queryCode) {
    els["pair-code-input"].value = queryCode;
  }

  // In native Bearer mode without stored credentials, go straight to pairing view.
  if (isNativeBearerMode() && (!api.serverUrl || !api.bearerToken)) {
    await resetToPairView();
    window.AgentChatNative?.onAppReady?.();
    return;
  }

  try {
    await enterAuthenticatedApp({ timeoutMs: 8000 });
  } catch (err) {
    // Only redirect to pairing view when the server explicitly responds HTTP 401.
    if (err && err.status === 401) {
      await resetToPairView("登录已失效，请重新配对", { clearCache: true });
    } else {
      await enterOfflineMode();
    }
  } finally {
    window.AgentChatNative?.onAppReady?.();
  }
}

boot();
