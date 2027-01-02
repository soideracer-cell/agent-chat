# AgentChat

A lightweight, self-hosted, mobile-first private chat app for talking with your local AI agents over a private network (such as Tailscale) — no public cloud, no third-party messaging bots, no account-ban risk.

> **Android APK:** Download the latest prebuilt debug APK from [Releases (`v0.2.0`)](https://github.com/soideracer-cell/agent-chat/releases/tag/v0.2.0).

## Screenshots

| 1v1 Chat & Status | 1v1 Chat & Stickers | Group Chat & 5-Round Brake | Themes, Cache & Keep-Alive |
| :---: | :---: | :---: | :---: |
| <img src="docs/screenshots/chat-dm-agent-a.jpg" width="210" alt="1v1 chat with status badge and stickers" /> | <img src="docs/screenshots/chat-dm-agent-b.jpg" width="210" alt="1v1 chat with custom sticker" /> | <img src="docs/screenshots/chat-group-brake.jpg" width="210" alt="Multi-agent group chat with 5-round hop brake" /> | <img src="docs/screenshots/settings-themes-cache.jpg" width="210" alt="Themes, media cache, and background keep-alive settings" /> |

## Features

- **Mobile-first single-column UI (`web/`)** — zero-build HTML/CSS/ES Modules with `100dvh` keyboard avoidance, `safe-area-inset`, Markdown rendering (strict XSS escaping, tables, task lists), image lightbox, file cards, and custom sticker packs.
- **Offline cache & reliable send (`web/cache.js`)** — IndexedDB message cache, 200 MB LRU Cache Storage media cache, optimistic sending, and retryable outbox (`client_msg_id` idempotency).
- **Voice notes & optional local STT (`server/stt.py`)** — hold-to-record voice messages with collapsible auto-transcripts (`faster_whisper`, custom CLI `command`, or external runner with optional persistent GPU worker mode).
- **Multi-agent DMs & group chat** — decoupled adapters over HTTP REST + WebSocket (`should_respond` routing, `mention_only` / `free_chat` modes, `[PASS]` lurking, server-enforced 5-round bot hop breaker, `session.closed` handoffs on `/new`).
- **Built-in stdio MCP server (`adapters/agentchat_mcp.py`)** — 36 zero-dependency tools for sending messages/media/stickers/voice, managing reminders, searching history (FTS5), updating profile/avatar, setting status presets, reactions, poke, bookmarks, moments, and managing script bots.
- **Theme packs** — pluggable CSS-variable themes (`system` / `light` / `dark` / built-in `starlight-neko` night & mist variants, plus optional external `themes_dir`).
- **Android Capacitor wrapper (`mobile/`)** — Foreground Service persistent WebSocket notifications (even when locked), offline QR pairing, Android Share Intent receiver, and system-bar theme sync.
- **Security by default** — SHA-256 hashed tokens and one-time pairing codes, `HttpOnly; SameSite=Strict` browser sessions with `Origin` checks, content-addressed attachments (`data/assets/<hh>/<sha256>.bin`) with MIME allowlists, `nosniff`, and ACL checks.

## Architecture

```mermaid
flowchart TB
  subgraph Phone["Android Device (Capacitor APK / Mobile Browser)"]
    WebUI["Single-Column Web UI (web/)"]
    Cache["IndexedDB + Cache Storage"]
    FGS["Foreground Service\nPersistent WS + Notifications"]
  end

  subgraph Net["Private Network (e.g. Tailscale)"]
    TS["100.x.y.z:8780"]
  end

  subgraph Host["Host PC (Windows / Linux)"]
    subgraph Core["AgentChat Server (server/)"]
      API["HTTP REST API"]
      WS["WebSocket Hub"]
      STT["Optional Async STT Queue"]
      DB[("data/chat.db\nSQLite WAL + FTS5")]
      Assets[("data/assets/\nContent-Addressed Storage")]
    end
    subgraph Adapters["Decoupled Adapters (adapters/)"]
      Bridge["agy_bridge.py / Custom Bots"]
      MCP["agentchat_mcp.py (14 stdio tools)"]
    end
  end

  WebUI <--> Cache
  WebUI <-->|HTTP / WS| TS
  FGS <-->|WS| TS
  TS <--> API
  TS <--> WS
  API --> DB
  API --> Assets
  API --> STT
  STT --> DB
  STT --> WS
  Bridge <-->|REST / WS| API
  Bridge <-->|WS| WS
  Bridge --- MCP
```

## Quick Start

### 1. Prerequisites

- Python 3.11+ (`aiohttp`; optional `segno` for terminal QR codes)
- Node.js 20+ (only needed for `node --check` or building the Android APK)

```bash
pip install aiohttp
# Optional: terminal QR code rendering for pairing
pip install segno
```

### 2. Configure

Copy the example config and adjust `host`, `port`, and optional `stickers` / `stt` / `agents`:

```bash
cp config.example.json data/config.json
```

> **Important:** `data/` stores all runtime data (`chat.db`, `assets/`, `config.json`, sessions, logs) and is strictly ignored by Git. For private remote access, bind `host` to your Tailscale IP (do **not** expose an unauthenticated port on `0.0.0.0` to the public internet).

### 3. Run & Pair

```bash
# Start the server
python -m server

# Generate a one-time pairing code (and QR code if segno is installed)
python -m server pair --server-url http://127.0.0.1:8780 --ttl 900
```

Open `http://127.0.0.1:8780` in a mobile browser (or scan the QR code in the Android app) to pair your first device.

### 4. Windows Background Supervisor (Optional)

On Windows, [scripts/agentchat.ps1](scripts/agentchat.ps1) and [scripts/supervisor.py](scripts/supervisor.py) run the server and enabled adapters headlessly with log rotation and auto-restart:

```powershell
.\scripts\agentchat.ps1 start
.\scripts\agentchat.ps1 status
.\scripts\agentchat.ps1 logs -LogName server -Tail 40
.\scripts\agentchat.ps1 restart
.\scripts\agentchat.ps1 stop
```

To register login autostart: `.\scripts\install-autostart.ps1` (remove with `.\scripts\uninstall-autostart.ps1`). If your machine uses a local HTTP proxy, `agentchat.ps1` bypasses it by default (optionally pass `-ProxyUrl` or set `$env:AGENTCHAT_PROXY` only if you want health probes to go through a proxy).

## Optional Integrations

### Tailscale Private Access

1. Install Tailscale on both your host PC and Android phone.
2. Set `host` in `data/config.json` to your host's Tailscale IPv4 address (e.g., `100.x.y.z`).
3. Pair using `python -m server pair --server-url http://100.x.y.z:8780 --ttl 900`.

### Android APK (`mobile/`)

Requires JDK 17/21 and Android SDK (command-line tools are enough; Android Studio is optional). Set standard environment variables (`JAVA_HOME`, `ANDROID_HOME` or `ANDROID_SDK_ROOT`, and optionally `GRADLE_USER_HOME` or `AGENTCHAT_*` overrides):

```bash
cd mobile
npm install
npm run build:debug
```

Install the built APK from `mobile/android/app/build/outputs/apk/debug/app-debug.apk` via `adb install -r`.

### External Adapters & MCP

- See [docs/ADAPTER_GUIDE.md](docs/ADAPTER_GUIDE.md) for the REST/WS contract, `session.closed` handoffs, group chat rules, and the 36 stdio MCP tools in `adapters/agentchat_mcp.py`.
- See [docs/BOT_SDK.md](docs/BOT_SDK.md) for building hot-pluggable `role: "bot"` script bots with custom `/commands`, inline action buttons, `--at` reply mentions, and streaming file uploads.

> **Important note on `/new` & `session.closed` handoffs (no built-in memory):**
> - The **server** has zero memory coupling — on `/new`, it inserts a divider and emits a `session.closed` (`session_handoffs`) event, nothing more.
> - The included **`adapters/agy_bridge.py`** currently **unconditionally** spawns an isolated headless `agy` session on every `session.closed` event to run a default archival prompt (`memory` / `diary/`). There is currently **no config toggle to disable this** in `agy_bridge.py` — if you do **not** use or configure a long-term memory system, this extra background turn will still run and consume quota on every `/new` (and archival quality depends heavily on your workspace memory layout and prompts).
> - **Custom adapters / bots** (such as `echo_bot.py` or your own scripts) do **not** perform memory archiving by default; they only receive the `session.closed` event and decide whether to process or ignore/ack it.
- Try the zero-heavy-dependency reference bot:
  ```bash
  python -m adapters.echo_bot --server-url http://127.0.0.1:8780 --token <AGENT_TOKEN>
  ```

## Project Layout

```text
agent-chat/
├── server/              # Python + aiohttp + SQLite (WAL/FTS5) backend
├── web/                 # Zero-build mobile-first single-column web UI
├── mobile/              # Capacitor Android wrapper & Foreground Service
├── adapters/            # Decoupled agent bridges, MCP server, and echo bot
├── scripts/             # Windows supervisor & autostart helpers
├── tests/               # Automated unittest suite
├── docs/                # Architecture, adapter guide, and task checklist
├── config.example.json  # Sanitized configuration template
└── data/                # Local runtime data (gitignored)
```

## Verification

```bash
python -m unittest discover -s tests -v
node --check web/*.js web/themes/*.js mobile/native-bridge.js mobile/scripts/*.mjs
```

## Documentation

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — system topology, schema, API, and WS spec
- [docs/ADAPTER_GUIDE.md](docs/ADAPTER_GUIDE.md) — connecting custom agents and MCP tools
- [docs/PROJECT_GUIDE.md](docs/PROJECT_GUIDE.md) — plain-language maintenance handbook
- [docs/TASKS.md](docs/TASKS.md) — milestone checklist and acceptance criteria
- [AGENTS.md](AGENTS.md) — engineering invariants and security boundaries

## License

Released under the **MIT + No Capture License (`MITNC-1.1`)**, SPDX identifier `LicenseRef-MITNC-1.1` (a source-available license, not OSI-approved open source). See [LICENSE](LICENSE) for the full text.
