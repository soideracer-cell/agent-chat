// Pure DOM rendering helpers and static SVG icon registry.
// Untrusted text is always rendered via textContent / DOM nodes (never innerHTML).

import { renderMarkdownElement } from "./markdown.js";
import { formatVoiceSeconds } from "./voice.js";

const ICONS = {
  back: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><path d="M15 18l-6-6 6-6"/></svg>',
  close: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><path d="M18 6L6 18M6 6l12 12"/></svg>',
  plus: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><path d="M12 5v14M5 12h14"/></svg>',
  send: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><path d="M22 2L11 13"/><path d="M22 2l-7 20-4-9-9-4 20-7z"/></svg>',
  mic: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 10a7 7 0 0 0 14 0M12 17v4M8 21h8"/></svg>',
  keyboard: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="5" width="20" height="14" rx="2"/><path d="M6 9h.01M10 9h.01M14 9h.01M18 9h.01M6 13h.01M10 13h.01M14 13h.01M18 13h.01M8 16h8"/></svg>',
  sticker: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M8.5 14.5s1.3 2 3.5 2 3.5-2 3.5-2"/><path d="M9 10h.01M15 10h.01"/></svg>',
  camera: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z"/><circle cx="12" cy="13" r="4"/></svg>',
  image: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="M21 15l-5-5L5 21"/></svg>',
  file: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6M8 13h8M8 17h5"/></svg>',
  download: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="M7 10l5 5 5-5M12 15V3"/></svg>',
  check: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6L9 17l-5-5"/></svg>',
  alert: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 8v4M12 16h.01"/></svg>',
  devices: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="4" width="14" height="10" rx="2"/><path d="M6 18h6M9 14v4"/><rect x="16" y="9" width="6" height="11" rx="1.5"/></svg>',
  refresh: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/></svg>',
  qr: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><path d="M14 14h3v3h-3zM19 14h2v2h-2zM14 19h2v2h-2zM18 18h3v3h-3z"/></svg>',
  slash: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="4"/><path d="M14.5 7.5l-5 9"/></svg>',
  down: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9l6 6 6-6"/></svg>',
  play: '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>',
  pause: '<svg viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="5" width="4" height="14" rx="1"/><rect x="14" y="5" width="4" height="14" rx="1"/></svg>',
  sparkles: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8L12 3z"/><path d="M19 16l.8 2.2L22 19l-2.2.8L19 22l-.8-2.2L16 19l2.2-.8L19 16z"/></svg>',
  stop: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>',
  search: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/></svg>',
  copy: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>',
  reply: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 17l-5-5 5-5"/><path d="M20 18v-2a4 4 0 0 0-4-4H4"/></svg>',
  forward: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 17l5-5-5-5"/><path d="M4 18v-2a4 4 0 0 1 4-4h12"/></svg>',
  undo: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7v6h6"/><path d="M21 17a9 9 0 0 0-9-9 9 9 0 0 0-6 2.3L3 13"/></svg>',
  info: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 16v-4M12 8h.01"/></svg>',
  cpu: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="6" y="6" width="12" height="12" rx="2"/><path d="M9 1v5M15 1v5M9 18v5M15 18v5M1 9h5M1 15h5M18 9h5M18 15h5"/></svg>',
  users: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>',
  clock: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>',
  poke: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 11V6a2 2 0 0 0-4 0v4"/><path d="M14 10V4a2 2 0 0 0-4 0v6"/><path d="M10 10.5V6a2 2 0 0 0-4 0v8"/><path d="M18 8a2 2 0 1 1 4 0v6a8 8 0 0 1-8 8h-2a8 8 0 0 1-8-8v-2"/></svg>',
  bookmark: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"/></svg>',
  moments: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 3a9 9 0 0 1 0 18"/><path d="M12 8l1.2 2.8L16 12l-2.8 1.2L12 16l-1.2-2.8L8 12l2.8-1.2z"/></svg>',
  heart: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"/></svg>',
};

export const REACTION_EMOJIS = [
  "❤️", "😂", "👍", "🐾", "🐟", "🥰",
  "🆗", "🫡", "👌", "✅", "🙏", "👀",
  "🤣", "😭", "😮", "🤯", "🥺", "😡",
  "🤔", "🫠", "😅", "🙄", "😴", "👎",
  "👏", "🎉", "🔥", "✨", "💯", "😎",
  "📌", "❓",
];
const VIDEO_LARGE_WARN_BYTES = 25 * 1024 * 1024;

export function isVideoFilePart(part) {
  if (!part || part.type !== "file") return false;
  const mime = String(part.mime_type || "").toLowerCase();
  if (mime === "video/mp4" || mime === "video/webm") return true;
  const name = String(part.name || "").toLowerCase();
  return name.endsWith(".mp4") || name.endsWith(".webm");
}

export function getTextPreviewKind(part) {
  if (!part || part.type !== "file") return null;
  const mime = String(part.mime_type || "").toLowerCase();
  const name = String(part.name || "").toLowerCase();
  if (mime === "text/markdown" || name.endsWith(".md") || name.endsWith(".markdown")) return "markdown";
  if (mime === "text/plain" || name.endsWith(".txt")) return "text";
  return null;
}

export function triggerHaptic(durationMs = 32) {
  if (typeof window === "undefined") return;
  const ms = Math.max(5, Math.min(120, Math.round(Number(durationMs) || 32)));
  try {
    if (window.AgentChatNative && typeof window.AgentChatNative.vibrate === "function") {
      if (window.AgentChatNative.vibrate(ms)) return;
    }
  } catch {
    // Fall through to Web Vibration API
  }
  try {
    navigator.vibrate?.(ms);
  } catch {
    // Ignore unsupported vibration
  }
}

export function triggerAvatarBounce(principalId, { vibrate = true } = {}) {
  if (!principalId || typeof document === "undefined") return;
  const escaped = typeof CSS !== "undefined" && CSS.escape ? CSS.escape(principalId) : principalId;
  const nodes = document.querySelectorAll(`[data-avatar-for="${escaped}"]`);
  nodes.forEach((node) => {
    node.classList.remove("is-poking");
    void node.offsetWidth;
    node.classList.add("is-poking");
    setTimeout(() => node.classList.remove("is-poking"), 520);
  });
  if (vibrate && typeof document !== "undefined" && document.visibilityState === "visible") {
    triggerHaptic(32);
  }
}

export function attachDoubleTapHandler(el, handler) {
  if (!el || typeof handler !== "function") return;
  let lastTapAt = 0;
  let lastTouchHandledAt = 0;
  el.addEventListener("pointerup", (ev) => {
    if (ev.pointerType !== "touch") return;
    const now = Date.now();
    if (now - lastTapAt <= 320 && now - lastTouchHandledAt > 450) {
      lastTapAt = 0;
      lastTouchHandledAt = now;
      ev.stopPropagation();
      handler(ev);
    } else {
      lastTapAt = now;
    }
  });
  el.addEventListener("dblclick", (ev) => {
    if (Date.now() - lastTouchHandledAt < 500) return;
    ev.stopPropagation();
    handler(ev);
  });
}

function buildReactionsEl(msg, myPrincipalId, onToggleReaction) {
  const list = Array.isArray(msg?.reactions) ? msg.reactions : [];
  if (!list.length) return null;
  const wrap = document.createElement("div");
  wrap.className = "msg-reactions";
  for (const item of list) {
    if (!item || !item.emoji || !Number(item.count)) continue;
    const pids = Array.isArray(item.principal_ids) ? item.principal_ids : [];
    const mine = Boolean(myPrincipalId && pids.includes(myPrincipalId));
    const pill = document.createElement("button");
    pill.type = "button";
    pill.className = `reaction-pill${mine ? " is-mine" : ""}`;
    pill.setAttribute("aria-pressed", mine ? "true" : "false");
    pill.title = mine ? "点击取消" : "点击同款回应";
    const emSpan = document.createElement("span");
    emSpan.textContent = String(item.emoji);
    const cntSpan = document.createElement("span");
    cntSpan.textContent = String(item.count);
    pill.append(emSpan, cntSpan);
    if (typeof onToggleReaction === "function") {
      pill.addEventListener("click", (ev) => {
        ev.stopPropagation();
        onToggleReaction(msg.id, String(item.emoji));
      });
    }
    wrap.appendChild(pill);
  }
  return wrap.children.length ? wrap : null;
}

export function updateReactionsInPlace(rowEl, msg, myPrincipalId, onToggleReaction) {
  if (!rowEl) return false;
  const col = rowEl.querySelector(".msg-col");
  if (!col) return false;
  const oldWrap = col.querySelector(".msg-reactions");
  const nextWrap = buildReactionsEl(msg, myPrincipalId, onToggleReaction);
  if (oldWrap && nextWrap) {
    oldWrap.replaceWith(nextWrap);
  } else if (oldWrap && !nextWrap) {
    oldWrap.remove();
  } else if (!oldWrap && nextWrap) {
    const meta = col.querySelector(".msg-meta");
    if (meta) col.insertBefore(nextWrap, meta);
    else col.appendChild(nextWrap);
  }
  return true;
}

export function hydrateIcons(root = document) {
  root.querySelectorAll("[data-icon]").forEach((el) => {
    const name = el.getAttribute("data-icon");
    if (name && ICONS[name]) {
      el.innerHTML = ICONS[name];
    }
  });
}

export function createIconSpan(name) {
  const span = document.createElement("span");
  span.className = "icon-svg";
  span.innerHTML = ICONS[name] || "";
  return span;
}

const downloadResetTimers = new WeakMap();

export async function runDownloadWithFeedback(
  el,
  { path, filename, api, onToast, labelEl = null, baseLabel = "", compact = true } = {}
) {
  if (!el || !api || !path) return;
  if (el.dataset.dlState === "loading") {
    if (typeof onToast === "function") onToast("正在下载中…");
    return;
  }

  const prevTimer = downloadResetTimers.get(el);
  if (prevTimer) {
    clearTimeout(prevTimer);
    downloadResetTimers.delete(el);
  }

  const safeName = filename || "file";
  const initialLabel = labelEl ? (baseLabel || labelEl.textContent || "") : "";
  const iconEl = el.querySelector(".icon-svg");
  let pctEl = el.querySelector(".dl-pct");

  const setIcon = (name) => {
    if (!iconEl) return;
    iconEl.classList.remove("dl-spinner");
    iconEl.innerHTML = ICONS[name] || "";
  };

  const setSpinner = () => {
    if (!iconEl) return;
    iconEl.innerHTML = "";
    iconEl.classList.add("dl-spinner");
  };

  const restore = () => {
    downloadResetTimers.delete(el);
    delete el.dataset.dlState;
    el.classList.remove("is-downloading", "is-downloaded", "is-download-failed");
    el.removeAttribute("aria-busy");
    if (pctEl) {
      pctEl.remove();
      pctEl = null;
    }
    setIcon("download");
    if (labelEl) {
      labelEl.textContent = initialLabel;
    }
  };

  el.dataset.dlState = "loading";
  el.classList.remove("is-downloaded", "is-download-failed");
  el.classList.add("is-downloading");
  el.setAttribute("aria-busy", "true");
  setSpinner();
  if (labelEl) {
    labelEl.textContent = "正在下载…";
  }

  const updateProgress = (info) => {
    if (el.dataset.dlState !== "loading") return;
    const pct = info && Number.isFinite(info.percent) ? Math.max(0, Math.min(100, Math.round(info.percent))) : null;
    const loaded = Number(info?.loaded) || 0;
    const total = Number(info?.total) || -1;

    if (labelEl) {
      if (pct !== null && total > 0) {
        labelEl.textContent = `正在下载 ${pct}%（${formatBytes(loaded)} / ${formatBytes(total)}）`;
      } else if (loaded > 0) {
        labelEl.textContent = `正在下载 ${formatBytes(loaded)}`;
      } else {
        labelEl.textContent = "正在下载…";
      }
      return;
    }

    if (compact) {
      if (pct !== null) {
        if (!pctEl) {
          pctEl = document.createElement("span");
          pctEl.className = "dl-pct";
          el.appendChild(pctEl);
        }
        pctEl.textContent = `${pct}%`;
      }
    }
  };

  try {
    const res = await api.downloadFile(path, safeName, { onProgress: updateProgress });
    if (pctEl) {
      pctEl.remove();
      pctEl = null;
    }
    el.dataset.dlState = "done";
    el.classList.remove("is-downloading");
    el.classList.add("is-downloaded");
    el.removeAttribute("aria-busy");
    setIcon("check");

    if (res?.legacy) {
      if (labelEl) labelEl.textContent = "已开始下载…";
      if (typeof onToast === "function") onToast("已开始下载，请留意完成提示");
    } else if (res?.via === "browser" || res?.via === "blob") {
      if (labelEl) labelEl.textContent = initialLabel ? `已触发下载 · ${initialLabel}` : "已触发下载";
      if (typeof onToast === "function") onToast("已开始下载");
    } else {
      const saved = res?.savedName || safeName;
      if (labelEl) labelEl.textContent = initialLabel ? `已保存 · ${initialLabel}` : "已保存";
      if (typeof onToast === "function") onToast(`已保存到 下载/AgentChat/${saved}`);
    }
    downloadResetTimers.set(el, setTimeout(restore, 2600));
  } catch (err) {
    if (pctEl) {
      pctEl.remove();
      pctEl = null;
    }
    el.dataset.dlState = "error";
    el.classList.remove("is-downloading");
    el.classList.add("is-download-failed");
    el.removeAttribute("aria-busy");
    setIcon("alert");
    const reason = err?.message || "network_error";
    if (labelEl) {
      labelEl.textContent = "下载失败，点击重试";
    }
    if (typeof onToast === "function") {
      onToast(`下载失败：${reason}`);
    }
    downloadResetTimers.set(el, setTimeout(restore, 3500));
  }
}

export function formatTimeShort(tsMs) {
  if (!tsMs) return "";
  const d = new Date(Number(tsMs));
  if (Number.isNaN(d.getTime())) return "";
  const now = new Date();
  const sameDay =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate();
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  if (sameDay) return `${hh}:${mm}`;
  const mon = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${mon}-${day}`;
}

export function formatDateTime(tsMs) {
  if (!tsMs) return "—";
  const d = new Date(Number(tsMs));
  if (Number.isNaN(d.getTime())) return "—";
  const mon = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  return `${d.getFullYear()}-${mon}-${day} ${hh}:${mm}`;
}

export function formatRelativeTime(tsMs) {
  if (!tsMs) return "";
  const diff = Date.now() - Number(tsMs);
  if (!Number.isFinite(diff) || diff < 0) return "刚刚";
  const sec = Math.floor(diff / 1000);
  if (sec < 60) return "刚刚";
  const min = Math.floor(sec / 60);
  if (min < 60) return `${min} 分钟前`;
  const hr = Math.floor(min / 60);
  if (hr < 24) return `${hr} 小时前`;
  const days = Math.floor(hr / 24);
  if (days < 30) return `${days} 天前`;
  return "";
}

export function formatBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export function summarizeParts(parts) {
  if (!Array.isArray(parts) || parts.length === 0) return "";
  let mentionPrefix = "";
  for (const part of parts) {
    if (!part || typeof part !== "object") continue;
    switch (part.type) {
      case "mention": {
        const label = String(part.label || part.target_id || "").trim();
        if (label) mentionPrefix += `@${label} `;
        break;
      }
      case "text":
        return `${mentionPrefix}${String(part.text || "")}`.replace(/\s+/g, " ").trim().slice(0, 80);
      case "image":
        return `${mentionPrefix}[图片]`.trim();
      case "file":
        return `${mentionPrefix}[文件] ${part.name || ""}`.trim();
      case "voice":
        return `${mentionPrefix}${part.transcript ? `[语音] ${String(part.transcript).slice(0, 60)}` : "[语音]"}`.trim();
      case "sticker":
        return `${mentionPrefix}[表情] ${part.label || ""}`.trim();
      case "notice":
        return String(part.text || "").slice(0, 80);
      default:
        break;
    }
  }
  return mentionPrefix.trim() || "[消息]";
}

const STATUS_PRESET_LABELS = {
  idle: "空闲",
  online: "在线",
  coding: "敲代码中",
  busy: "忙碌中",
  patrol: "巡逻中",
  gaming: "打游戏中",
  eating: "干饭中",
  sleeping: "打盹中",
  away: "离开一下",
};

export function getActiveStatus(principal, nowMs = Date.now()) {
  if (!principal || typeof principal !== "object") return null;
  const st = principal.status && typeof principal.status === "object" ? principal.status : null;
  const preset = st?.preset ?? principal.status_preset ?? null;
  const emoji = st?.emoji ?? principal.status_emoji ?? null;
  const text = st?.text ?? principal.status_text ?? null;
  const expiresAt = st?.expires_at ?? principal.status_expires_at ?? null;
  if (expiresAt != null && Number(expiresAt) <= nowMs) return null;
  if (!preset && !emoji && !text) return null;
  return {
    preset: preset || null,
    emoji: emoji || "",
    text: text || "",
    label: st?.label || (preset ? STATUS_PRESET_LABELS[preset] || preset : ""),
    expires_at: expiresAt != null ? Number(expiresAt) : null,
  };
}

export function formatStatusBadgeText(principal, nowMs = Date.now()) {
  const active = getActiveStatus(principal, nowMs);
  if (!active) return "";
  const label = active.text || active.label || "";
  if (active.emoji && label) return `${active.emoji} ${label}`;
  return active.emoji || label || "";
}

export function createAvatarEl(principal, api, { small = false } = {}) {
  const avatar = document.createElement("div");
  avatar.className = small ? "avatar avatar-sm" : "avatar";
  const pid = principal?.id || "";
  const emoji = principal?.avatar_emoji || "";
  const displayName = principal?.display_name || "?";
  const assetId = principal?.avatar_asset_id || "";
  if (pid) avatar.dataset.avatarFor = pid;
  avatar.dataset.avatarKey = `${assetId}|${emoji}|${displayName}`;

  if (assetId) {
    const img = document.createElement("img");
    img.alt = displayName;
    img.loading = "lazy";
    img.decoding = "async";
    api.resolveMediaUrl(api.assetPath(assetId)).then(
      (url) => {
        img.src = url;
      },
      () => {
        avatar.textContent = emoji || displayName.slice(0, 1).toUpperCase();
      }
    );
    avatar.appendChild(img);
  } else {
    avatar.textContent = emoji || displayName.slice(0, 1).toUpperCase();
  }
  return avatar;
}

export function extractCopyableText(msg) {
  const parts = Array.isArray(msg?.parts) ? msg.parts : [];
  const chunks = [];
  for (const p of parts) {
    if (!p || typeof p !== "object") continue;
    if (p.type === "mention" && (p.label || p.target_id)) chunks.push(`@${p.label || p.target_id}`);
    else if (p.type === "text" && p.text) chunks.push(String(p.text));
    else if (p.type === "voice" && p.transcript) chunks.push(String(p.transcript));
    else if (p.type === "notice" && p.text) chunks.push(String(p.text));
  }
  return chunks.join("").trim();
}

export function buildHighlightedSnippetFragment(snippet, query) {
  const frag = document.createDocumentFragment();
  const text = String(snippet || "");
  const q = String(query || "").trim();
  if (!q) {
    frag.appendChild(document.createTextNode(text));
    return frag;
  }
  const lowerText = text.toLowerCase();
  const lowerQ = q.toLowerCase();
  let cursor = 0;
  while (cursor < text.length) {
    const idx = lowerText.indexOf(lowerQ, cursor);
    if (idx < 0) {
      frag.appendChild(document.createTextNode(text.slice(cursor)));
      break;
    }
    if (idx > cursor) {
      frag.appendChild(document.createTextNode(text.slice(cursor, idx)));
    }
    const mark = document.createElement("mark");
    mark.className = "search-hl";
    mark.textContent = text.slice(idx, idx + q.length);
    frag.appendChild(mark);
    cursor = idx + q.length;
  }
  return frag;
}

export function buildRoomListItem(room, { api, isTyping, onOpen }) {
  const li = document.createElement("li");
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "room-item";
  btn.dataset.roomId = room.id;

  const isGroup = room.kind === "group";
  const members = Array.isArray(room.members) ? room.members : [];
  const peer = isGroup
    ? { id: room.id, display_name: room.name || "群聊", avatar_emoji: "👥" }
    : room.peer || { id: room.peer_id, display_name: room.peer_id || "未知好友" };
  const anyMemberOnline = isGroup
    ? members.some((m) => m && m.kind === "agent" && m.online)
    : Boolean(room.peer_online);

  const avatarWrap = document.createElement("div");
  avatarWrap.className = "room-avatar-wrap";
  const avatarEl = createAvatarEl(peer, api);
  if (isGroup) avatarEl.classList.add("is-group-avatar");
  avatarWrap.appendChild(avatarEl);
  const dot = document.createElement("span");
  dot.className = `presence-dot${anyMemberOnline ? " is-online" : ""}`;
  avatarWrap.appendChild(dot);

  const body = document.createElement("div");
  body.className = "room-body";

  const top = document.createElement("div");
  top.className = "room-row-top";
  const nameGroup = document.createElement("div");
  nameGroup.className = "room-name-group";
  const nameEl = document.createElement("span");
  nameEl.className = "room-name";
  if (room.pinned) {
    const pin = document.createElement("span");
    pin.className = "room-pin";
    pin.textContent = "📌";
    nameEl.appendChild(pin);
  }
  nameEl.appendChild(document.createTextNode(isGroup ? room.name || "群聊" : peer.display_name || room.peer_id || "好友"));
  nameGroup.appendChild(nameEl);
  if (isGroup) {
    const groupTag = document.createElement("span");
    groupTag.className = `room-group-badge${room.trigger_mode === "free_chat" ? " is-free" : ""}`;
    groupTag.textContent = room.trigger_mode === "free_chat" ? "吹水群" : "工作群";
    nameGroup.appendChild(groupTag);
  } else {
    const moodText = formatStatusBadgeText(peer);
    if (moodText) {
      const moodEl = document.createElement("span");
      moodEl.className = "mood-pill room-mood-pill";
      moodEl.textContent = moodText;
      moodEl.title = moodText;
      nameGroup.appendChild(moodEl);
    }
  }
  const timeEl = document.createElement("span");
  timeEl.className = "room-time";
  timeEl.textContent = room.last_message ? formatTimeShort(room.last_message.created_at) : "";
  top.append(nameGroup, timeEl);

  const bottom = document.createElement("div");
  bottom.className = "room-row-bottom";
  const preview = document.createElement("span");
  preview.className = `room-preview${isTyping ? " is-typing" : ""}`;
  if (isTyping) {
    preview.textContent = isGroup ? "成员正在思考…" : "正在思考…";
  } else if (room.last_message) {
    const baseText = room.last_message.retracted
      ? "[消息已撤回]"
      : summarizeParts(room.last_message.parts);
    if (isGroup && room.last_message.sender_kind !== "system" && room.last_message.sender_id) {
      const sender = members.find((m) => m && m.id === room.last_message.sender_id);
      const sname = sender?.display_name || room.last_message.sender_id;
      preview.textContent = `${sname}: ${baseText}`;
    } else {
      preview.textContent = baseText;
    }
  } else {
    preview.textContent = isGroup
      ? `${members.length || room.member_ids?.length || 1} 位成员`
      : peer.description || "打个招呼吧";
  }
  bottom.appendChild(preview);

  const unread = Number(room.unread_count) || 0;
  if (unread > 0) {
    const badge = document.createElement("span");
    badge.className = "unread-badge";
    badge.textContent = unread > 99 ? "99+" : String(unread);
    bottom.appendChild(badge);
  }

  body.append(top, bottom);
  btn.append(avatarWrap, body);
  btn.addEventListener("click", () => onOpen(room.id));
  li.appendChild(btn);
  return li;
}

function buildVoiceSttSection(part) {
  const wrap = document.createElement("div");
  wrap.className = "voice-stt-wrap";

  const status = part.stt_status || "disabled";
  const transcript = typeof part.transcript === "string" ? part.transcript.trim() : "";

  if (status === "disabled" && !transcript) {
    wrap.hidden = true;
    return wrap;
  }

  wrap.hidden = false;
  const toggleBtn = document.createElement("button");
  toggleBtn.type = "button";
  toggleBtn.className = "voice-stt-toggle";

  const textEl = document.createElement("div");
  textEl.className = "voice-stt-text";

  let expanded = status === "done" && transcript.length > 0;
  const syncLabel = () => {
    if (status === "pending") {
      toggleBtn.textContent = "转文字 · 转写中…";
      textEl.hidden = true;
      textEl.textContent = "";
    } else if (status === "failed") {
      toggleBtn.textContent = "转文字 · 转写失败";
      textEl.hidden = true;
      textEl.textContent = "";
    } else if (transcript) {
      toggleBtn.textContent = expanded ? "收起文字 ▴" : "转文字 ▾";
      textEl.textContent = transcript;
      textEl.hidden = !expanded;
    } else {
      wrap.hidden = true;
    }
  };
  toggleBtn.addEventListener("click", () => {
    if (!transcript) return;
    expanded = !expanded;
    syncLabel();
  });

  syncLabel();
  wrap.append(toggleBtn, textEl);
  return wrap;
}

export function updateVoiceSttInPlace(rowEl, msg) {
  if (!rowEl || !Array.isArray(msg.parts)) return false;
  const voiceParts = msg.parts.filter((p) => p && p.type === "voice");
  const sttSlots = rowEl.querySelectorAll(".part-voice");
  if (voiceParts.length === 0 || voiceParts.length !== sttSlots.length) return false;

  sttSlots.forEach((voiceEl, idx) => {
    const part = voiceParts[idx];
    const oldStt = voiceEl.querySelector(".voice-stt-wrap");
    const nextStt = buildVoiceSttSection(part);
    if (oldStt) {
      oldStt.replaceWith(nextStt);
    } else {
      voiceEl.appendChild(nextStt);
    }
  });
  return true;
}

function buildFileExtBadge(name, mimeType) {
  const s = String(name || "");
  const dotIdx = s.lastIndexOf(".");
  if (dotIdx > 0 && s.length - dotIdx - 1 <= 5) {
    return s.slice(dotIdx + 1).toUpperCase();
  }
  const m = String(mimeType || "").split("/")[1] || "FILE";
  return m.slice(0, 4).toUpperCase();
}

function buildCollapsibleJobNotice(noticeText, level) {
  if (typeof noticeText !== "string" || !noticeText.includes("\n")) return null;
  const lines = noticeText.split("\n");
  const first = (lines[0] || "").trim();
  const headerMatch = first.match(/^\[(长任务(?:已完成|执行失败|已取消|已超时|已失联|已结束))\]\s*(.*)$/);
  if (!headerMatch) return null;

  const title = headerMatch[1];
  const rest = (headerMatch[2] || "").replace(/\s*\(job_[0-9a-f]+\)\s*$/i, "").trim();
  const stateLine = (lines[1] || "").trim();
  const elapsedMatch = stateLine.match(/用时[：:]\s*([^\s|]+)/);
  const codeMatch = stateLine.match(/\(code=([^)]+)\)/);

  const summaryBits = [title];
  if (rest) summaryBits.push(rest);
  if (level === "error" && codeMatch) summaryBits.push(`code=${codeMatch[1]}`);
  if (elapsedMatch) summaryBits.push(elapsedMatch[1]);

  const details = document.createElement("details");
  details.className = `msg-notice msg-job-notice is-${level}`;

  const summary = document.createElement("summary");
  summary.className = "msg-job-summary";
  const labelSpan = document.createElement("span");
  labelSpan.className = "msg-job-summary-text";
  labelSpan.textContent = summaryBits.join(" · ");
  const chevron = document.createElement("span");
  chevron.className = "msg-job-chevron";
  chevron.setAttribute("aria-hidden", "true");
  chevron.textContent = "详情";
  summary.append(labelSpan, chevron);

  const body = document.createElement("div");
  body.className = "msg-job-body";
  body.textContent = noticeText;

  details.append(summary, body);
  return details;
}

export function buildMessageRow(msg, ctx) {
  const {
    myPrincipalId,
    peer,
    isGroup = false,
    membersById = null,
    api,
    voicePlayer,
    onReply,
    onJumpToReply,
    onOpenLightbox,
    onCopyToast,
    onRetry,
    onDiscard,
    onContextMenu,
    onToggleReaction,
    onPokePrincipal,
    onPreviewDoc,
    onActionClick,
  } = ctx;

  const senderPrincipal = isGroup
    ? membersById?.get(msg.sender_id) || { id: msg.sender_id, display_name: msg.sender_id || "成员" }
    : peer;

  // Retracted message renders as a compact neutral tombstone row (preserves data-msg-id / seq).
  if (msg.retracted) {
    const isSelfRetract = msg.sender_id === myPrincipalId;
    const row = document.createElement("div");
    row.className = "msg-notice-row msg-retracted-row";
    row.dataset.msgId = msg.id;
    row.dataset.seq = String(msg.seq ?? "");
    const pill = document.createElement("div");
    pill.className = "msg-notice msg-retracted";
    pill.textContent = isSelfRetract ? "你撤回了一条消息" : `${senderPrincipal?.display_name || "对方"}撤回了一条消息`;
    row.appendChild(pill);
    return row;
  }

  // Centered system / notice bar
  const parts = Array.isArray(msg.parts) ? msg.parts : [];
  const sendStatus = msg._status || "sent"; // "sending" | "failed" | "sent"
  const isNoticeOnly =
    msg.sender_kind === "system" || (parts.length > 0 && parts.every((p) => p && p.type === "notice"));
  if (isNoticeOnly) {
    const row = document.createElement("div");
    row.className = "msg-notice-row";
    row.dataset.msgId = msg.id;
    row.dataset.seq = String(msg.seq);
    const pills = parts.length ? parts : [{ type: "notice", level: "info", text: "" }];
    for (const part of pills) {
      const level = part.level || "info";
      const noticeText = part.text || summarizeParts([part]);
      const jobCard = buildCollapsibleJobNotice(noticeText, level);
      if (jobCard) {
        row.appendChild(jobCard);
      } else {
        const pill = document.createElement("div");
        const isMultiline = typeof noticeText === "string" && noticeText.includes("\n");
        pill.className = `msg-notice is-${level}${isMultiline ? " is-multiline" : ""}`;
        pill.textContent = noticeText;
        row.appendChild(pill);
      }
    }
    return row;
  }

  const isSelf = msg.sender_id === myPrincipalId;
  const row = document.createElement("div");
  const stateCls =
    sendStatus === "sending" ? " is-sending" : sendStatus === "failed" ? " is-failed" : "";
  row.className = `msg-row ${isSelf ? "is-self" : "is-peer"}${isGroup ? " is-group" : ""}${stateCls}`;
  row.dataset.msgId = msg.id;
  if (msg.client_msg_id) {
    row.dataset.clientMsgId = msg.client_msg_id;
  }
  row.dataset.seq = String(msg.seq ?? "");

  if (!isSelf) {
    const avatarEl = createAvatarEl(senderPrincipal, api, { small: true });
    if (typeof onPokePrincipal === "function" && senderPrincipal?.id) {
      avatarEl.title = `双击拍一拍「${senderPrincipal.display_name || senderPrincipal.id}」`;
      attachDoubleTapHandler(avatarEl, () => onPokePrincipal(senderPrincipal));
    }
    row.appendChild(avatarEl);
  }

  const col = document.createElement("div");
  col.className = "msg-col";

  // In group rooms, show speaker nickname above peer bubbles (hidden in 1v1 DM).
  if (isGroup && !isSelf) {
    const senderNameEl = document.createElement("div");
    senderNameEl.className = "msg-sender-name";
    senderNameEl.textContent = senderPrincipal?.display_name || msg.sender_id || "成员";
    if (senderPrincipal?.role === "bot") {
      const botTag = document.createElement("span");
      botTag.className = "bot-role-badge";
      botTag.textContent = "BOT";
      senderNameEl.appendChild(botTag);
    }
    col.appendChild(senderNameEl);
  }

  const isStickerOnly = parts.length === 1 && parts[0]?.type === "sticker";
  const isImageOnly = parts.length === 1 && parts[0]?.type === "image";

  const buildStatusSlot = () => {
    if (!isSelf || sendStatus === "sent") return null;
    const slot = document.createElement("div");
    slot.className = "msg-status-slot";
    if (sendStatus === "sending") {
      const spinner = document.createElement("span");
      spinner.className = "msg-status-spinner";
      spinner.setAttribute("aria-label", "发送中");
      slot.appendChild(spinner);
    } else if (sendStatus === "failed") {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "msg-status-fail";
      btn.textContent = "!";
      btn.setAttribute("aria-label", "发送失败，点击重发");
      btn.title = msg._error ? `发送失败：${msg._error}（点击重发）` : "发送失败，点击重发";
      btn.addEventListener("click", () => {
        if (typeof onRetry === "function") onRetry(msg);
      });
      slot.appendChild(btn);
    }
    return slot;
  };

  const buildQuoteButton = (outside = false) => {
    const rp = msg.reply_preview;
    if (!rp) return null;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = outside ? "msg-quote msg-quote-outside" : "msg-quote";
    const bar = document.createElement("span");
    bar.className = "msg-quote-bar";
    const textWrap = document.createElement("span");
    textWrap.className = "msg-quote-text";
    const rpAuthor =
      rp.sender_id === myPrincipalId
        ? "我"
        : isGroup
          ? membersById?.get(rp.sender_id)?.display_name || rp.sender_id || "对方"
          : peer?.display_name || rp.sender_id || "对方";
    textWrap.textContent = `${rpAuthor}: ${rp.retracted ? "[消息已撤回]" : rp.snippet || "[消息]"}`;
    btn.append(bar, textWrap);
    btn.addEventListener("click", () => onJumpToReply(rp.id, rp.seq));
    return btn;
  };

  if (isStickerOnly) {
    const quoteBtn = buildQuoteButton(true);
    if (quoteBtn) col.appendChild(quoteBtn);

    const stickerWrap = document.createElement("div");
    stickerWrap.className = "msg-sticker-wrap";
    const part = parts[0];
    const path = api.stickerPath(part.pack, part.file);
    const img = document.createElement("img");
    img.className = "part-sticker";
    img.alt = part.label || part.id || "贴纸";
    img.loading = "lazy";
    img.decoding = "async";
    api.resolveMediaUrl(path).then(
      (url) => {
        img.src = url;
        img.addEventListener("click", () => onOpenLightbox(url, part.label || part.file, path));
      },
      () => {
        const fb = document.createElement("span");
        fb.className = "part-sticker-fallback";
        fb.textContent = `[表情] ${part.label || part.id || ""}`;
        img.replaceWith(fb);
      }
    );
    stickerWrap.appendChild(img);
    const statusSlot = buildStatusSlot();
    if (statusSlot) {
      const line = document.createElement("div");
      line.className = "msg-bubble-line";
      line.append(statusSlot, stickerWrap);
      col.appendChild(line);
    } else {
      col.appendChild(stickerWrap);
    }
  } else {
    const bubble = document.createElement("div");
    bubble.className = `msg-bubble${isImageOnly ? " is-media-only" : ""}`;

    const quoteBtn = buildQuoteButton(isImageOnly);
    if (quoteBtn) {
      if (isImageOnly) {
        col.appendChild(quoteBtn);
      } else {
        bubble.appendChild(quoteBtn);
      }
    }

    const hasMentionPart = parts.some((p) => p && p.type === "mention");
    let inlineFlowEl = null;
    const flushInlineFlow = () => {
      if (inlineFlowEl) {
        bubble.appendChild(inlineFlowEl);
        inlineFlowEl = null;
      }
    };

    for (const part of parts) {
      if (!part || typeof part !== "object") continue;

      if (part.type === "mention") {
        if (!inlineFlowEl) {
          inlineFlowEl = document.createElement("div");
          inlineFlowEl.className = "msg-inline-flow";
        }
        const badge = document.createElement("span");
        badge.className = "part-mention";
        badge.textContent = `@${part.label || part.target_id || "all"}`;
        inlineFlowEl.appendChild(badge);
      } else if (part.type === "text") {
        if (hasMentionPart && !String(part.text || "").includes("\n")) {
          if (!inlineFlowEl) {
            inlineFlowEl = document.createElement("div");
            inlineFlowEl.className = "msg-inline-flow";
          }
          const span = document.createElement("span");
          span.className = "msg-inline-text";
          span.textContent = String(part.text || "");
          inlineFlowEl.appendChild(span);
        } else {
          flushInlineFlow();
          bubble.appendChild(
            renderMarkdownElement(part.text || "", {
              onCopy: (ok) => onCopyToast(ok ? "代码已复制" : "复制失败"),
            })
          );
        }
      } else if (part.type === "image") {
        flushInlineFlow();
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "part-image";
        const img = document.createElement("img");
        img.alt = part.name || "图片";
        img.loading = "lazy";
        img.decoding = "async";
        if (part.width && part.height) {
          img.width = part.width;
          img.height = part.height;
        }
        if (part._previewUrl) {
          img.src = part._previewUrl;
          btn.addEventListener("click", () => onOpenLightbox(part._previewUrl, part.name || "image", ""));
        } else if (part.asset_id) {
          const path = api.assetPath(part.asset_id);
          api.resolveMediaUrl(path).then(
            (url) => {
              img.src = url;
              btn.addEventListener("click", () => onOpenLightbox(url, part.name || "image", path));
            },
            () => {
              btn.classList.add("is-failed");
              btn.textContent = "[图片加载失败]";
            }
          );
        } else {
          btn.classList.add("is-failed");
          btn.textContent = `[待上传] ${part.name || "图片"}`;
        }
        btn.appendChild(img);
        bubble.appendChild(btn);
      } else if (part.type === "file") {
        flushInlineFlow();
        const hasAsset = Boolean(part.asset_id);
        const path = hasAsset ? api.assetPath(part.asset_id) : "";
        const bindDownloadClick = (anchor, { labelEl = null, baseLabel = "", compact = true } = {}) => {
          anchor.href = api.useCookie ? api.buildUrl(path) : "#";
          anchor.download = part.name || "file";
          anchor.addEventListener("click", (ev) => {
            ev.stopPropagation();
            ev.preventDefault();
            runDownloadWithFeedback(anchor, {
              path,
              filename: part.name || "file",
              api,
              onToast: onCopyToast,
              labelEl,
              baseLabel,
              compact,
            });
          });
        };

        if (hasAsset && isVideoFilePart(part)) {
          const vWrap = document.createElement("div");
          vWrap.className = "part-video";

          const sizeBytes = Number(part.size_bytes) || 0;
          const poster = document.createElement("button");
          poster.type = "button";
          poster.className = "video-poster";
          const circle = document.createElement("span");
          circle.className = "video-play-circle";
          circle.appendChild(createIconSpan("play"));
          const hint = document.createElement("span");
          hint.className = "video-poster-hint";
          hint.textContent =
            !api.useCookie && sizeBytes > VIDEO_LARGE_WARN_BYTES
              ? `点击加载播放（${formatBytes(sizeBytes)}，较大建议下载）`
              : `点击加载视频 · ${formatBytes(sizeBytes)}`;
          poster.append(circle, hint);

          poster.addEventListener("click", async (ev) => {
            ev.stopPropagation();
            if (poster.disabled) return;
            poster.disabled = true;
            hint.textContent = api.useCookie ? "正在加载播放器…" : "正在缓冲视频…";
            try {
              const video = document.createElement("video");
              video.className = "video-player";
              video.controls = true;
              video.playsInline = true;
              video.preload = "metadata";
              if (api.useCookie) {
                // Same-origin cookie mode uses native HTTP Range 206 streaming directly.
                video.src = api.buildUrl(path);
              } else {
                // APK Bearer mode avoids URL query tokens; fetch authenticated blob on demand.
                video.src = await api.resolveMediaUrl(path);
              }
              poster.replaceWith(video);
              try {
                await video.play();
              } catch {
                // Autoplay may be blocked on some WebViews; native controls remain ready.
              }
            } catch {
              poster.disabled = false;
              hint.textContent = "加载失败，点击重试或点右下角下载";
              onCopyToast("视频加载失败");
            }
          });

          const metaRow = document.createElement("div");
          metaRow.className = "video-meta-row";
          const info = document.createElement("div");
          info.className = "video-meta-info";
          const vname = document.createElement("span");
          vname.className = "video-meta-name";
          vname.textContent = part.name || "视频";
          const vsize = document.createElement("span");
          vsize.className = "video-meta-size";
          vsize.textContent = formatBytes(sizeBytes);
          info.append(vname, vsize);
          const dlLink = document.createElement("a");
          dlLink.className = "video-dl-btn";
          dlLink.title = "下载视频";
          dlLink.setAttribute("aria-label", "下载视频");
          dlLink.appendChild(createIconSpan("download"));
          bindDownloadClick(dlLink);
          metaRow.append(info, dlLink);

          vWrap.append(poster, metaRow);
          bubble.appendChild(vWrap);
        } else if (hasAsset && getTextPreviewKind(part) && typeof onPreviewDoc === "function") {
          const previewKind = getTextPreviewKind(part);
          const wrap = document.createElement("div");
          wrap.className = "part-file-wrap";

          const mainBtn = document.createElement("button");
          mainBtn.type = "button";
          mainBtn.className = "part-file-main";
          const badge = document.createElement("span");
          badge.className = "part-file-badge";
          badge.textContent = buildFileExtBadge(part.name, part.mime_type);
          const info = document.createElement("span");
          info.className = "part-file-info";
          const fname = document.createElement("span");
          fname.className = "part-file-name";
          fname.textContent = part.name || "未命名文档";
          const fsize = document.createElement("span");
          fsize.className = "part-file-size";
          fsize.textContent = `${formatBytes(part.size_bytes)} · 点击预览`;
          info.append(fname, fsize);
          mainBtn.append(badge, info);
          mainBtn.addEventListener("click", (ev) => {
            ev.stopPropagation();
            onPreviewDoc(part, previewKind);
          });

          const dlBtn = document.createElement("a");
          dlBtn.className = "part-file-dl-btn";
          dlBtn.title = "下载文件";
          dlBtn.setAttribute("aria-label", "下载文件");
          dlBtn.appendChild(createIconSpan("download"));
          bindDownloadClick(dlBtn);

          wrap.append(mainBtn, dlBtn);
          bubble.appendChild(wrap);
        } else {
          const card = document.createElement(hasAsset ? "a" : "div");
          card.className = "part-file";

          const badge = document.createElement("span");
          badge.className = "part-file-badge";
          badge.textContent = buildFileExtBadge(part.name, part.mime_type);

          const info = document.createElement("span");
          info.className = "part-file-info";
          const fname = document.createElement("span");
          fname.className = "part-file-name";
          fname.textContent = part.name || "未命名文件";
          const fsize = document.createElement("span");
          fsize.className = "part-file-size";
          fsize.textContent = hasAsset ? formatBytes(part.size_bytes) : `${formatBytes(part.size_bytes)} · 未上传`;
          info.append(fname, fsize);

          card.append(badge, info);
          if (hasAsset) {
            card.appendChild(createIconSpan("download"));
            bindDownloadClick(card, {
              labelEl: fsize,
              baseLabel: formatBytes(part.size_bytes),
              compact: false,
            });
          }
          bubble.appendChild(card);
        }
      } else if (part.type === "voice") {
        flushInlineFlow();
        const voiceWrap = document.createElement("div");
        voiceWrap.className = "part-voice";

        const bar = document.createElement("div");
        bar.className = "voice-bar";

        const playBtn = document.createElement("button");
        playBtn.type = "button";
        playBtn.className = "voice-play-btn";
        playBtn.setAttribute("aria-label", "播放语音");
        playBtn.appendChild(createIconSpan("play"));

        const track = document.createElement("div");
        track.className = "voice-track";
        const trackBg = document.createElement("div");
        trackBg.className = "voice-track-bg";
        const trackFill = document.createElement("div");
        trackFill.className = "voice-track-fill";
        trackBg.appendChild(trackFill);
        track.appendChild(trackBg);

        const durEl = document.createElement("span");
        durEl.className = "voice-dur";
        durEl.textContent = formatVoiceSeconds(part.duration_ms);

        const audio = document.createElement("audio");
        audio.preload = "none";
        const hasAsset = Boolean(part.asset_id);
        const path = hasAsset ? api.assetPath(part.asset_id) : "";
        let srcLoaded = false;

        const controller = voicePlayer.bind(
          audio,
          {
            setPlaying: (playing) => {
              playBtn.replaceChildren(createIconSpan(playing ? "pause" : "play"));
              playBtn.setAttribute("aria-label", playing ? "暂停语音" : "播放语音");
            },
            setProgress: (pct) => {
              trackFill.style.width = `${pct}%`;
            },
            setDurationLabel: (label) => {
              durEl.textContent = label;
            },
            ensureSrc: async () => {
              if (!hasAsset) throw new Error("voice_not_uploaded");
              if (srcLoaded) return;
              const url = await api.resolveMediaUrl(path);
              audio.src = url;
              srcLoaded = true;
            },
            onError: () => {
              onCopyToast("语音播放失败");
            },
          },
          part.duration_ms
        );

        playBtn.addEventListener("click", async () => {
          try {
            await controller.toggle();
          } catch {
            onCopyToast(hasAsset ? "无法播放语音" : "语音尚未上传");
          }
        });

        track.addEventListener("click", (ev) => {
          const rect = track.getBoundingClientRect();
          if (rect.width <= 0) return;
          controller.seekRatio((ev.clientX - rect.left) / rect.width);
        });

        bar.append(playBtn, track, durEl);
        voiceWrap.append(bar, audio, buildVoiceSttSection(part));
        bubble.appendChild(voiceWrap);
      } else if (part.type === "sticker") {
        const path = api.stickerPath(part.pack, part.file);
        const img = document.createElement("img");
        img.className = "part-sticker";
        img.alt = part.label || part.id || "贴纸";
        img.loading = "lazy";
        img.decoding = "async";
        api.resolveMediaUrl(path).then(
          (url) => {
            img.src = url;
            img.addEventListener("click", () => onOpenLightbox(url, part.label || part.file, path));
          },
          () => {
            img.replaceWith(document.createTextNode(`[表情] ${part.label || ""}`));
          }
        );
        bubble.appendChild(img);
      } else if (part.type === "notice") {
        flushInlineFlow();
        const pill = document.createElement("div");
        pill.className = `msg-notice is-${part.level || "info"}`;
        pill.textContent = part.text || "";
        bubble.appendChild(pill);
      } else if (part.type === "actions") {
        flushInlineFlow();
        const items = Array.isArray(part.items) ? part.items.slice(0, 4) : [];
        if (items.length) {
          const actRow = document.createElement("div");
          actRow.className = "msg-actions-row";
          for (const btnDef of items) {
            if (!btnDef || !btnDef.id || !btnDef.label) continue;
            const abtn = document.createElement("button");
            abtn.type = "button";
            const styleCls = btnDef.style === "primary" ? " is-primary" : btnDef.style === "danger" ? " is-danger" : "";
            abtn.className = `msg-action-btn${styleCls}`;
            abtn.textContent = String(btnDef.label);
            abtn.addEventListener("click", async (ev) => {
              ev.stopPropagation();
              if (abtn.disabled || typeof onActionClick !== "function") return;
              abtn.disabled = true;
              try {
                await onActionClick(msg, btnDef);
              } finally {
                setTimeout(() => {
                  abtn.disabled = false;
                }, 400);
              }
            });
            actRow.appendChild(abtn);
          }
          bubble.appendChild(actRow);
        }
      }
    }
    flushInlineFlow();

    const statusSlot = buildStatusSlot();
    if (statusSlot) {
      const line = document.createElement("div");
      line.className = "msg-bubble-line";
      line.append(statusSlot, bubble);
      col.appendChild(line);
    } else {
      col.appendChild(bubble);
    }
  }

  const reactionsEl = buildReactionsEl(msg, myPrincipalId, onToggleReaction);
  if (reactionsEl) {
    col.appendChild(reactionsEl);
  }

  // Meta row: time + quick quote/copy buttons (or sending/failed actions for optimistic rows)
  const meta = document.createElement("div");
  meta.className = "msg-meta";
  const timeSpan = document.createElement("span");
  timeSpan.textContent = formatTimeShort(msg.created_at);
  meta.appendChild(timeSpan);

  if (sendStatus === "sending") {
    const statusText = document.createElement("span");
    statusText.textContent = "发送中…";
    meta.appendChild(statusText);
  } else if (sendStatus === "failed") {
    const errText = document.createElement("span");
    errText.className = "msg-meta-error";
    errText.textContent = msg._errorLabel || "发送失败";
    meta.appendChild(errText);

    if (typeof onRetry === "function") {
      const retryBtn = document.createElement("button");
      retryBtn.type = "button";
      retryBtn.className = "msg-action-btn";
      retryBtn.textContent = "重发";
      retryBtn.addEventListener("click", () => onRetry(msg));
      meta.appendChild(retryBtn);
    }
    if (typeof onDiscard === "function") {
      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "msg-action-btn";
      delBtn.textContent = "删除";
      delBtn.addEventListener("click", () => onDiscard(msg));
      meta.appendChild(delBtn);
    }
  } else {
    const replyBtn = document.createElement("button");
    replyBtn.type = "button";
    replyBtn.className = "msg-action-btn";
    replyBtn.textContent = "引用";
    replyBtn.addEventListener("click", () => onReply(msg));
    meta.appendChild(replyBtn);
  }

  const firstText = parts.find((p) => p && p.type === "text" && p.text);
  if (firstText) {
    const copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "msg-action-btn";
    copyBtn.textContent = "复制";
    copyBtn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(firstText.text);
        onCopyToast("已复制消息");
      } catch {
        onCopyToast("复制失败");
      }
    });
    meta.appendChild(copyBtn);
  }

  col.appendChild(meta);

  // Attach mobile long-press (touch) + desktop right-click menu on confirmed messages.
  if (sendStatus === "sent" && typeof onContextMenu === "function") {
    const attachMenuGesture = (target) => {
      if (!target) return;
      target.addEventListener("contextmenu", (ev) => {
        ev.preventDefault();
        onContextMenu(msg, ev);
      });
      let pressTimer = 0;
      let startX = 0;
      let startY = 0;
      let suppressClick = false;
      const clearPress = () => {
        if (pressTimer) {
          clearTimeout(pressTimer);
          pressTimer = 0;
        }
      };
      target.addEventListener("pointerdown", (ev) => {
        if (ev.pointerType !== "touch") return;
        startX = ev.clientX;
        startY = ev.clientY;
        suppressClick = false;
        clearPress();
        pressTimer = setTimeout(() => {
          pressTimer = 0;
          suppressClick = true;
          triggerHaptic(18);
          onContextMenu(msg, ev);
        }, 480);
      });
      target.addEventListener("pointermove", (ev) => {
        if (!pressTimer) return;
        if (Math.hypot(ev.clientX - startX, ev.clientY - startY) > 10) {
          clearPress();
        }
      });
      target.addEventListener("pointerup", clearPress);
      target.addEventListener("pointercancel", clearPress);
      target.addEventListener(
        "click",
        (ev) => {
          if (suppressClick) {
            ev.preventDefault();
            ev.stopPropagation();
            suppressClick = false;
          }
        },
        true
      );
    };
    attachMenuGesture(col.querySelector(".msg-bubble, .msg-sticker-wrap"));
  }

  row.appendChild(col);
  return row;
}

export function buildDeviceCard(device, { isCurrent, onRevoke }) {
  const li = document.createElement("li");
  const cls = ["device-card"];
  if (isCurrent) cls.push("is-current");
  if (device.revoked_at) cls.push("is-revoked");
  li.className = cls.join(" ");

  const info = document.createElement("div");
  info.className = "device-info";

  const nameRow = document.createElement("div");
  nameRow.className = "device-name-row";
  const name = document.createElement("span");
  name.className = "device-name";
  name.textContent = device.device_name || device.id;
  nameRow.appendChild(name);

  if (isCurrent) {
    const cur = document.createElement("span");
    cur.className = "tag tag-success";
    cur.textContent = "当前设备";
    nameRow.appendChild(cur);
  }
  if (device.revoked_at) {
    const rev = document.createElement("span");
    rev.className = "tag tag-danger";
    rev.textContent = "已吊销";
    nameRow.appendChild(rev);
  }

  const meta = document.createElement("div");
  meta.className = "device-meta";
  const lastActiveTs = device.last_seen_at || device.created_at;
  const rel = formatRelativeTime(lastActiveTs);
  const parts = [
    `最近活跃：${formatDateTime(lastActiveTs)}${rel && !device.revoked_at ? `（${rel}）` : ""}`,
  ];
  if (device.revoked_at) {
    parts.push(`吊销于：${formatDateTime(device.revoked_at)}`);
  }
  meta.textContent = parts.join(" · ");

  info.append(nameRow, meta);
  li.appendChild(info);

  if (!device.revoked_at) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = isCurrent ? "btn btn-danger-outline btn-sm" : "btn btn-secondary btn-sm";
    btn.textContent = isCurrent ? "注销" : "吊销";
    btn.addEventListener("click", () => onRevoke(device, isCurrent));
    li.appendChild(btn);
  }

  return li;
}
