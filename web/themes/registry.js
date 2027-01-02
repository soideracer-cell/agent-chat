// Pluggable CSS-variable theme registry for AgentChat.
// Built-in themes render synchronously on first paint (zero flicker, zero external deps).
// Optional external CSS themes served by GET /api/themes are discovered lazily.

export const THEME_STORAGE_KEY = "agentchat.theme";
export const DEFAULT_THEME_ID = "system";

export const BUILTIN_THEMES = [
  {
    id: "system",
    name: "跟随系统",
    description: "自动适配亮 / 暗模式",
    mode: "system",
    barLight: "#ffffff",
    barDark: "#161b23",
    swatches: ["#f4f6fa", "#3b6ef6", "#0e1116"],
    external: false,
  },
  {
    id: "light",
    name: "纯净浅色",
    description: "清爽明亮的默认白底",
    mode: "light",
    barColor: "#ffffff",
    swatches: ["#f4f6fa", "#3b6ef6", "#ffffff"],
    external: false,
  },
  {
    id: "dark",
    name: "深夜暗色",
    description: "低调护眼的纯深色",
    mode: "dark",
    barColor: "#161b23",
    swatches: ["#0e1116", "#5b8cff", "#1b212b"],
    external: false,
  },
  {
    id: "starlight-neko",
    name: "星光猫娘 · 星夜",
    description: "深邃星空紫粉与四角星点缀",
    mode: "dark",
    barColor: "#1b1433",
    swatches: ["#141026", "#9b6bff", "#d96bc3"],
    external: false,
    accentIcon: "✦",
  },
  {
    id: "starlight-neko-light",
    name: "星光猫娘 · 星雾",
    description: "柔雾淡紫粉与星光微渐变",
    mode: "light",
    barColor: "#fdf9ff",
    swatches: ["#f8f3fc", "#7b5ce6", "#d05aa8"],
    external: false,
    accentIcon: "✦",
  },
  {
    id: "starlight-auto",
    name: "星光自动 · 昼夜",
    description: "07:00–19:00 星雾 / 夜间星夜",
    mode: "auto-starlight",
    barLight: "#fdf9ff",
    barDark: "#1b1433",
    swatches: ["#f8f3fc", "#9b6bff", "#141026"],
    external: false,
    accentIcon: "✦",
  },
  {
    id: "deep-sea-fish",
    name: "深海大肥鱼蓝",
    description: "深邃海洋蓝与冰青微光",
    mode: "dark",
    barColor: "#0c1e2e",
    swatches: ["#081623", "#22b8cf", "#38d9a9"],
    external: false,
  },
  {
    id: "warm-paper",
    name: "护眼暖米纸",
    description: "温润宣纸米色与琥珀焦糖",
    mode: "light",
    barColor: "#faf4ea",
    swatches: ["#f5ecdc", "#b86b2d", "#fffaf2"],
    external: false,
  },
];

const EXTERNAL_LINK_ID = "agentchat-external-theme";
let externalThemes = [];
let systemMediaQuery = null;
let systemChangeListener = null;
let autoStarlightTimer = null;

function isStarlightDaytimeNow() {
  const hour = new Date().getHours();
  return hour >= 7 && hour < 19;
}

function readStoredThemeId() {
  try {
    return window.localStorage.getItem(THEME_STORAGE_KEY) || DEFAULT_THEME_ID;
  } catch {
    return DEFAULT_THEME_ID;
  }
}

function writeStoredThemeId(themeId) {
  try {
    window.localStorage.setItem(THEME_STORAGE_KEY, themeId);
  } catch {
    // Ignore storage quota/privacy failures
  }
}

function prefersDarkNow() {
  try {
    return Boolean(window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
  } catch {
    return false;
  }
}

export function getAllThemes() {
  const seen = new Set(BUILTIN_THEMES.map((t) => t.id));
  const extras = externalThemes.filter((t) => t && t.id && !seen.has(t.id));
  return [...BUILTIN_THEMES, ...extras];
}

export function findTheme(themeId) {
  const all = getAllThemes();
  return all.find((t) => t.id === themeId) || BUILTIN_THEMES[0];
}

export function getActiveThemeId() {
  return readStoredThemeId();
}

function resolveThemeBar(theme) {
  if (!theme || theme.mode === "system") {
    const isDark = prefersDarkNow();
    return {
      isDark,
      color: isDark ? "#161b23" : "#ffffff",
    };
  }
  if (theme.mode === "auto-starlight") {
    const isDay = isStarlightDaytimeNow();
    return {
      isDark: !isDay,
      color: isDay ? "#fdf9ff" : "#1b1433",
    };
  }
  const isDark = theme.mode === "dark";
  return {
    isDark,
    color: theme.theme_color || theme.barColor || (isDark ? "#161b23" : "#ffffff"),
  };
}

function syncMetaThemeColor(color) {
  const metas = document.querySelectorAll('meta[name="theme-color"]');
  if (!metas.length) {
    const meta = document.createElement("meta");
    meta.name = "theme-color";
    meta.content = color;
    document.head.appendChild(meta);
    return;
  }
  metas.forEach((m) => {
    m.setAttribute("content", color);
  });
}

function syncNativeSystemBars(color, isDark) {
  const native = typeof window !== "undefined" ? window.AgentChatNative : null;
  if (native && typeof native.setSystemBarAppearance === "function") {
    try {
      native.setSystemBarAppearance({ color, isDark });
    } catch {
      // Ignore native bridge failures on older APKs
    }
  }
}

function syncExternalStylesheet(theme, apiClient) {
  let link = document.getElementById(EXTERNAL_LINK_ID);
  if (!theme || !theme.external || !theme.css_url) {
    if (link) link.remove();
    return;
  }
  const resolvedHref = apiClient && typeof apiClient.buildUrl === "function"
    ? apiClient.buildUrl(theme.css_url)
    : theme.css_url;
  if (!link) {
    link = document.createElement("link");
    link.id = EXTERNAL_LINK_ID;
    link.rel = "stylesheet";
    document.head.appendChild(link);
  }
  if (link.getAttribute("href") !== resolvedHref) {
    link.setAttribute("href", resolvedHref);
  }
}

function ensureSystemWatcher() {
  if (systemChangeListener || typeof window === "undefined" || !window.matchMedia) return;
  systemMediaQuery = window.matchMedia("(prefers-color-scheme: dark)");
  systemChangeListener = () => {
    if (readStoredThemeId() === "system") {
      const { color, isDark } = resolveThemeBar(BUILTIN_THEMES[0]);
      syncMetaThemeColor(color);
      syncNativeSystemBars(color, isDark);
    }
  };
  if (typeof systemMediaQuery.addEventListener === "function") {
    systemMediaQuery.addEventListener("change", systemChangeListener);
  }
}

function ensureAutoStarlightWatcher() {
  if (autoStarlightTimer !== null || typeof window === "undefined") return;
  autoStarlightTimer = setInterval(() => {
    if (readStoredThemeId() !== "starlight-auto") return;
    const root = document.documentElement;
    const nextResolved = isStarlightDaytimeNow() ? "starlight-neko-light" : "starlight-neko";
    if (root.getAttribute("data-theme") !== nextResolved) {
      root.setAttribute("data-theme", nextResolved);
      const { color, isDark } = resolveThemeBar(findTheme("starlight-auto"));
      root.setAttribute("data-theme-mode", isDark ? "dark" : "light");
      syncMetaThemeColor(color);
      syncNativeSystemBars(color, isDark);
    }
  }, 60_000);
}

export function applyTheme(themeId, { apiClient = null, persist = true } = {}) {
  const theme = findTheme(themeId);
  const root = document.documentElement;
  const effectiveAttr =
    theme.mode === "auto-starlight"
      ? (isStarlightDaytimeNow() ? "starlight-neko-light" : "starlight-neko")
      : theme.id;
  root.setAttribute("data-theme", effectiveAttr);
  const { color, isDark } = resolveThemeBar(theme);
  root.setAttribute("data-theme-mode", isDark ? "dark" : "light");
  if (persist) {
    writeStoredThemeId(theme.id);
  }
  syncExternalStylesheet(theme, apiClient);
  syncMetaThemeColor(color);
  syncNativeSystemBars(color, isDark);
  ensureSystemWatcher();
  ensureAutoStarlightWatcher();
  return theme;
}

export function initTheme(apiClient = null) {
  const stored = readStoredThemeId();
  // Apply immediately even before external theme manifest resolves.
  const root = document.documentElement;
  if (stored && stored !== "system") {
    root.setAttribute("data-theme", stored);
  } else {
    root.setAttribute("data-theme", "system");
  }
  const applied = applyTheme(stored, { apiClient, persist: false });
  return applied;
}

export async function loadExternalThemes(apiClient) {
  if (!apiClient || typeof apiClient.listThemes !== "function") return getAllThemes();
  try {
    const res = await apiClient.listThemes({ timeoutMs: 5000 });
    const list = Array.isArray(res?.themes) ? res.themes : [];
    externalThemes = list
      .filter((t) => t && typeof t.id === "string" && t.css_url)
      .map((t) => ({
        id: t.id,
        name: t.name || t.id,
        description: t.description || "外置主题包",
        mode: t.mode === "light" ? "light" : "dark",
        theme_color: t.theme_color || null,
        swatches: Array.isArray(t.swatches) && t.swatches.length
          ? t.swatches
          : t.mode === "light"
            ? ["#f7f5fc", "#7b5ce6", "#ffffff"]
            : ["#151324", "#8b6bff", "#231e3b"],
        external: true,
        css_url: t.css_url,
      }));
    const currentId = readStoredThemeId();
    const matched = externalThemes.find((t) => t.id === currentId);
    if (matched) {
      applyTheme(matched.id, { apiClient, persist: false });
    }
  } catch {
    // Offline or unavailable: keep built-in themes cleanly
  }
  return getAllThemes();
}
