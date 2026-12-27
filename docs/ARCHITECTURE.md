# AgentChat 架构设计（v0.2 · 手机版私有 1v1 方案）

> 手机版私有 Agent 聊天软件架构设计：聚焦 **安卓手机上的陪聊吹水 + 轻量随手任务**。

---

## 1. 总体拓扑

```mermaid
flowchart TB
  subgraph Phone["root 安卓手机（Capacitor APK）"]
    UI["移动单栏 WebView (web/)\n会话列表 ⇄ 聊天页 / 亮暗主题"]
    FGS["Android Foreground Service\n常驻 WS 长连接 + 断线重连"]
    Notify["本地高优先级系统通知\n(点开直达对应 room_id)"]
    Native["原生薄能力\n录音权限 / 拍照 / 系统分享 / 扫码配对"]
  end

  subgraph Net["Tailscale 私网（零公网暴露）"]
    TS["私网隧道 / 可选 Tailscale HTTPS"]
  end

  subgraph PC["家里主力 Windows 电脑（常驻）"]
    subgraph Core["AgentChat 核心服务 (server/, aiohttp + SQLite WAL)"]
      API["HTTP REST API\n(配对 / 设备 / 会话 / 消息 / 附件 / 贴纸)"]
      WS["WebSocket Hub\n(实时推送 / typing / sync / 多连接计数)"]
      STT["异步本地 STT 队列\n(可选：语音转文字 → message.updated)"]
      DB[("data/chat.db\nSQLite WAL")]
      Assets[("data/assets/<hh>/<sha256>.bin\n内容寻址附件仓")]
      Stickers[("只读挂载贴纸目录\n(config.json 配置)")]
    end

    subgraph Adapters["独立外置适配器 (adapters/)"]
      AgyAgent["agy_bridge: 主力 Agent\n(cwd/add-dir → workspace_dir)"]
      Other["按需增配: 其他 Agent 好友位\n(Codex / Claude / HTTP LLM)"]
    end
  end

  UI <-->|REST / WS| TS
  FGS <-->|WS| TS
  TS <--> API
  TS <--> WS
  FGS --> Notify
  Native --> UI
  API --> DB
  API --> Assets
  API --> Stickers
  API --> STT
  STT --> DB
  STT --> WS
  AgyAgent <-->|REST / WS| API
  AgyAgent <-->|WS| WS
  Other <-.->|REST / WS| API
```

核心边界：
1. **适配器崩了、卡了、超时了，绝不拖垮 `server/` 主服务**。
2. **UI 与 `FGS`（后台服务）职责清晰**：App 在前台时 UI 渲染最新消息并抑制重复通知；切后台/锁屏时 `FGS` 保持轻量 WS 连接，收到新消息立刻弹本地通知。
3. **不兼容第三方 IM 协议**：协议极简、零历史包袱、服务端内置群聊互答硬刹车。

---

## 2. 技术选型与理由

| 层 | 选型 | 理由 |
| --- | --- | --- |
| 核心服务端 | Python 3.11+ + `aiohttp` | 本机已装 `aiohttp 3.14.5`，原生 async HTTP / 文件流 / WS |
| 持久化 | 内置 `sqlite3`（WAL + 外键） | 单文件易备份，后续可扩展 `FTS5` 搜索 |
| 附件仓库 | `data/assets/<hh>/<sha256>.bin` | SHA-256 自动去重；物理名不含原始扩展名，彻底隔离风险 |
| 前端界面 | 原生 HTML / CSS / ES Modules（`web/`） | 零构建、手机竖屏单栏、`100dvh` 软键盘避让、CSS 变量自动亮/暗 |
| 安卓外壳 | Capacitor + 少量原生插件（`mobile/`） | 轻量化 `cmdline-tools` + Gradle 本地打 APK；复写 `web/` 改 UI 零痛点 |
| 后台通知 | Android Foreground Service + WS | 国内无 FCM、root 安卓易配置忽略电池优化，零第三方依赖 |
| 远程网络 | Tailscale 私网直连 | 不买公网 VPS、不暴露端口；APK 可直接连 Tailscale IP（或 Serve HTTPS） |
| `agy` 桥接 | `agy.exe` `--input-format stream-json --output-format stream-json` + `--conversation` | 持久会话、可精确处理 `/new`、`/stop`、上下文压缩事件 |
| 语音转写 | 电脑端异步可插拔 STT（默认预留接口） | 支持 `faster-whisper` / `sherpa-onnx` 等本地模型，不阻塞发送 |

---

## 3. 核心数据模型（SQLite Schema）

启动时幂等执行 `CREATE TABLE IF NOT EXISTS`，并开启 `PRAGMA journal_mode=WAL;` 与 `PRAGMA foreign_keys=ON;`。所有写操作（尤其递增 `rooms.last_seq`）必须在 `BEGIN IMMEDIATE` 事务中完成。

### 3.1 `principals`（身份：人类 owner + 各 Agent 好友）
| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | `TEXT PRIMARY KEY` | 如 `owner`、`my_agent` |
| `kind` | `TEXT NOT NULL` | `human` / `agent` / `system` |
| `display_name` | `TEXT NOT NULL` | 展示名称（如 `My Agent`） |
| `avatar_asset_id` | `TEXT` | 可选头像附件 ID |
| `avatar_emoji` | `TEXT` | 占位 emoji |
| `token_hash` | `TEXT` | Agent 专用 Bearer Token 的 `sha256`（绝不存明文） |
| `description` | `TEXT` | 好友简介（如“绑定本地工作区”） |
| `enabled` | `INTEGER NOT NULL DEFAULT 1` | `0`=停用/归档（随用随弃友好） |
| `meta_json` | `TEXT` | 能力标签、模型信息等 |
| `created_at` | `INTEGER NOT NULL` | Unix 毫秒时间戳 |

### 3.2 `devices`（人类已配对手机/浏览器设备）
| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | `TEXT PRIMARY KEY` | 设备 ID（如 `dev_...`） |
| `principal_id` | `TEXT NOT NULL` | FK → `principals.id`（通常为 `owner`） |
| `device_name` | `TEXT NOT NULL` | 如 `Android-Pixel`、`PC-Browser` |
| `token_hash` | `TEXT NOT NULL UNIQUE` | 长效设备 Token 的 `sha256` |
| `last_seen_at` | `INTEGER` | 最近活跃时间 |
| `revoked_at` | `INTEGER` | 非空表示已吊销，立即失效 |
| `created_at` | `INTEGER NOT NULL` | Unix 毫秒时间戳 |

### 3.3 `pairing_codes`（一次性扫码配对码）
| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `code_hash` | `TEXT PRIMARY KEY` | 配对码 `sha256` |
| `expires_at` | `INTEGER NOT NULL` | 默认 5 分钟过期 |
| `used_at` | `INTEGER` | 使用后立即作废 |
| `created_at` | `INTEGER NOT NULL` | Unix 毫秒时间戳 |

### 3.4 `rooms`（房间表：当前启用 1v1 私聊，约束预留 `group`）
| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | `TEXT PRIMARY KEY` | 房间 ID（如 `rm_...`） |
| `kind` | `TEXT NOT NULL DEFAULT 'dm'` | `CHECK (kind IN ('dm', 'group'))`（当前 MVP 仅启用 `dm`，预留 `group` 免未来改表） |
| `dm_key` | `TEXT UNIQUE` | 私聊排序后的 `min_id:max_id`，原子防止并发创建重复私聊房（群聊可为 `NULL`） |
| `peer_id` | `TEXT NOT NULL` | 私聊对方 `principal_id`（群聊可为空或预留） |
| `pinned` | `INTEGER NOT NULL DEFAULT 0` | 是否置顶 |
| `last_seq` | `INTEGER NOT NULL DEFAULT 0` | 房间内严格递增消息序号 |
| `created_at` | `INTEGER NOT NULL` | Unix 毫秒时间戳 |

### 3.5 `assets`（内容寻址附件表）
| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | `TEXT PRIMARY KEY` | 随机短 ID（`ast_...`） |
| `sha256` | `TEXT NOT NULL` | 文件内容哈希（物理存储去重：`data/assets/<hh>/<sha256>.bin`） |
| `storage_relpath` | `TEXT NOT NULL` | 相对 `data/assets/` 的安全路径 |
| `original_name` | `TEXT NOT NULL` | 原始文件名（仅作展示和清洗后 `Content-Disposition`） |
| `mime_type` | `TEXT NOT NULL` | 校验后的 MIME |
| `size_bytes` | `INTEGER NOT NULL` | 文件大小 |
| `width` / `height` | `INTEGER` | 图片尺寸（可选） |
| `duration_ms` | `INTEGER` | 语音/音频时长（必尽量由上传端传入，规避 WebM 无 duration 问题） |
| `uploaded_by` | `TEXT NOT NULL` | FK → `principals.id` |
| `created_at` | `INTEGER NOT NULL` | Unix 毫秒时间戳 |

### 3.6 `messages`（统一多模态消息表）
| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | `TEXT PRIMARY KEY` | 消息 ID（`msg_...`） |
| `room_id` | `TEXT NOT NULL` | FK → `rooms.id` |
| `seq` | `INTEGER NOT NULL` | `UNIQUE(room_id, seq)` |
| `sender_id` | `TEXT NOT NULL` | FK → `principals.id` |
| `sender_kind` | `TEXT NOT NULL` | `human` / `agent` / `system` |
| `parts_json` | `TEXT NOT NULL` | JSON 数组，见第 4 节 |
| `reply_to_id` | `TEXT` | 被引用消息 ID（同房间校验） |
| `client_msg_id` | `TEXT` | 客户端幂等键，正式部分唯一索引：`UNIQUE(sender_id, room_id, client_msg_id) WHERE client_msg_id IS NOT NULL` |
| `version` | `INTEGER NOT NULL DEFAULT 1` | 每次更新（如 STT 转写回填）递增 |
| `retracted` | `INTEGER NOT NULL DEFAULT 0` | 预留撤回标记 |
| `created_at` | `INTEGER NOT NULL` | Unix 毫秒时间戳 |
| `updated_at` | `INTEGER NOT NULL` | Unix 毫秒时间戳 |

### 3.7 `read_cursors`（已读游标）
| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `room_id` | `TEXT NOT NULL` | FK → `rooms.id` |
| `principal_id` | `TEXT NOT NULL` | FK → `principals.id` |
| `last_read_seq` | `INTEGER NOT NULL DEFAULT 0` | 已读序号 |
| `updated_at` | `INTEGER NOT NULL` | Unix 毫秒时间戳 |
| 主键 | `(room_id, principal_id)` | 发消息时自动推进发送者自己的 `last_read_seq` |

### 3.8 `session_handoffs`（`/new` 散会小票队列，零记忆耦合）
| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | `TEXT PRIMARY KEY` | 小票 ID（如 `hof_...`） |
| `room_id` | `TEXT NOT NULL` | FK → `rooms.id` |
| `room_kind` | `TEXT NOT NULL` | `dm` / `group`（记录当下房间类型标签） |
| `target_principal_id` | `TEXT NOT NULL` | FK → `principals.id`（通知哪个 Agent 整理自己的记忆） |
| `from_seq` | `INTEGER NOT NULL` | 本段会话起始序号（闭区间） |
| `to_seq` | `INTEGER NOT NULL` | 本段会话结束序号（触发 `/new` 之前的最新 `seq`） |
| `reason` | `TEXT NOT NULL DEFAULT 'new_command'` | 如 `new_command` / `manual` |
| `status` | `TEXT NOT NULL DEFAULT 'pending'` | `pending` / `acked` |
| `created_at` | `INTEGER NOT NULL` | Unix 毫秒时间戳 |
| `acked_at` | `INTEGER` | Agent 整理完毕确认时间 |

> 核心原则：**AgentChat 只当“微信/会议室 + 散会敲钟提醒”，不替任何 Agent 管长期记忆**。用户发 `/new` 时聊天窗口立刻秒开新会话（并插入 `── 新会话开始 ──` 灰条），后台顺手落一张 `session_handoffs` 小票并推送 `session.closed`；Agent 离线也不丢，上线拉取未读小票、自行按 `GET /api/rooms/{id}/messages?after_seq=...` 取回干净记录、收进自家记忆本后 `ack` 即可。

---

## 4. 统一多模态消息契约（`parts[]`）

```json
[
  { "type": "text", "text": "帮我看看这张截图和语音喵" },
  { "type": "image", "asset_id": "ast_img01", "name": "shot.png", "width": 1080, "height": 2400 },
  { "type": "file", "asset_id": "ast_doc01", "name": "notes.pdf", "size_bytes": 48210, "mime_type": "application/pdf" },
  {
    "type": "voice",
    "asset_id": "ast_aud01",
    "duration_ms": 4200,
    "mime_type": "audio/webm",
    "stt_status": "pending",
    "transcript": null
  },
  { "type": "sticker", "pack": "pack-a", "id": "ok", "file": "ok.png", "label": "好耶" },
  { "type": "notice", "level": "info", "text": "上下文已自动压缩（保留关键进度）" }
]
```

说明：
- 聊天内斜杠指令（`/new`、`/stop`、`/model <name>`、`/status`）直接作为普通 `text` 发送，由后端在 `message.created` 派发时标记 `command` 字段给对应适配器（或由适配器识别处理），执行完毕后发一条 `sender_kind: "system"` 的 `notice` 灰条消息回执。
- `voice` 上传后，若本地 STT 已启用，异步任务转写完成会更新 `parts_json`（`stt_status: "done"` + `transcript`），递增 `version` 并广播 `message.updated`；手机端以可折叠小字展示在语音条下方。

---

## 5. REST API 规范（v1）

鉴权策略：
- **APK / Agent**：`Authorization: Bearer <token>`（设备 Token 或 Agent Token）。
- **浏览器调试**：`POST /api/auth/pair` 种下 `HttpOnly; SameSite=Strict` 会话 Cookie；所有变更接口与 `/ws` 握手强制校验 `Origin`（防 CSRF / CSWSH）。

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| `GET` | `/api/health` | 公开 | 服务状态、版本、运行时间、STT 是否启用 |
| `POST` | `/api/auth/pair` | 公开（持配对码） | 用一次性配对码换取长效设备 Token + 设置可选 Cookie |
| `POST` | `/api/auth/logout` | 已登录 | 吊销当前设备 Token 并清 Cookie |
| `GET` | `/api/me` | 已登录 | 当前身份、设备信息 |
| `GET` | `/api/devices` | owner | 列出已配对设备（不含 `token_hash`） |
| `DELETE` | `/api/devices/{id}` | owner | 吊销指定设备 |
| `POST` | `/api/pairing-codes` | owner / 本地 CLI | 生成一次性配对码（供终端打印二维码） |
| `GET` | `/api/principals` | 已登录 | 列出好友列表与实时在线状态 |
| `POST` | `/api/principals` | owner | 新增 Agent 好友位（一次性返回 Agent Token + 自动建 DM 房） |
| `PATCH` | `/api/principals/{id}` | owner | 改名、改头像、简介、启用/停用 |
| `POST` | `/api/principals/{id}/rotate-token` | owner | 轮换 Agent Token |
| `GET` | `/api/rooms` | 已登录 | 列出私聊房间（含最后一条预览、`unread_count`、对方在线态） |
| `GET` | `/api/rooms/{id}/messages` | 房间成员 | `?before_seq=&after_seq=&limit=50`（默认 `limit=50`，上限 `200`，按 `seq` 升序返回） |
| `POST` | `/api/rooms/{id}/messages` | 房间成员 | 发送消息（支持 `client_msg_id` 幂等、`reply_to_id` 同房校验）；`system` notice 仅限 owner/对应 Agent |
| `POST` | `/api/rooms/{id}/read` | 房间成员 | 上报 `{ "last_read_seq": 42 }` |
| `POST` | `/api/assets` | 已登录 | `multipart/form-data` 流式上传（支持 `duration_ms`、`width`、`height`）；返回 `{ asset_id, mime_type, size_bytes, original_name, ... }` |
| `GET` | `/api/assets/{id}` | owner / 所属房间成员 / 上传者 | 安全下载/预览（`nosniff` + 非白名单强制 `attachment`） |
| `GET` | `/api/stickers` | 已登录 | 读取 `config.json` 配置的只读贴纸目录清单（按 pack 分组） |
| `GET` | `/api/stickers/{pack}/{file}` | 已登录 | 安全读取贴纸图片（严格防路径穿越 + `nosniff` + 图片白名单） |

---

## 6. WebSocket 实时协议（`/ws`）

连接鉴权：优先 `Authorization: Bearer <token>` 或 Cookie；也允许连接后首帧发送 `{"type":"auth","token":"..."}`（超时 5 秒未通过即关闭 `4001`）。**禁止**把 token 放进 URL query。

服务端维护 `dict[principal_id, set[conn]]` 连接集合：同一身份多连接（如手机 UI + 后台 Foreground Service）**只有全部断开才判定离线**。

### 6.1 服务端推送事件
- `ready`：`{ "type": "ready", "principal": {...}, "rooms": [...] }`
- `message.created`：`{ "type": "message.created", "message": {...}, "room_kind": "dm|group", "room_id": "...", "sender_display_name": "...", "reply_preview": {...}|null, "command": {"name":"new|stop|model|status","args":"..."}|null }`
  - 三标签契约（`room_kind`、`room_id`、`sender_id` / `sender_display_name`）保证任何 Agent 接到事件就分得清私聊还是群聊、哪个房间、谁在说话。
- `message.updated`：`{ "type": "message.updated", "message": {...} }`（STT 转写回填等）
- `session.closed`：`{ "type": "session.closed", "handoff": { "id", "room_id", "room_kind", "from_seq", "to_seq", "reason", "status", "created_at" } }`（`/new` 触发的异步散会小票提醒）
- `typing`：`{ "type": "typing", "room_id": "...", "principal_id": "...", "active": true, "ttl_ms": 15000 }`（服务端超时自动熄灭）
- `presence`：`{ "type": "presence", "principal_id": "...", "online": true }`
- `read.updated`：`{ "type": "read.updated", "room_id": "...", "principal_id": "...", "last_read_seq": 42 }`
- `sync.response`：`{ "type": "sync.response", "room_id": "...", "messages": [...] }`
- `pong`：`{ "type": "pong", "ts": ... }`
- `error`：`{ "type": "error", "code": "...", "message": "..." }`

### 6.2 客户端上行事件
- `ping`：`{ "type": "ping", "ts": ... }`
- `typing`：`{ "type": "typing", "room_id": "...", "active": true }`
- `sync`：`{ "type": "sync", "room_id": "...", "after_seq": 30 }`

---

## 7. `agy_bridge.py` 适配器设计

`adapters/agy_bridge.py` 以配置驱动运行；默认只启用 **1 个反重力好友位**（未来如需多开，在配置里增项即可）：

- **默认 Agent 示例**：在 `data/config.json` 中配置 `workspace_dir = C:/path/to/your/workspace`

工作机制：
1. 在 `data/agy_sessions/<agent_id>.json`（适配器私有状态）持久化当前 `conversation_id`、`model`、`effort`。
2. 收到老大的消息后：
   - 若是 `/new`：关闭当前 `agy` 子进程并清空 `conversation_id`，回发一条 `notice`：“已开启新会话喵~”。
   - 若是 `/stop`：向正在运行的 `agy` 任务发送中断/终止，回发 `notice`：“已中止当前回复”。
   - 若是 `/model <name>`：切换后续会话模型并回发 `notice`。
   - 若包含 `voice` part 且 `stt_status == "pending"`：等待最多几秒 `message.updated` 拿到转写文本后再送入 `agy`（超时或失败则附带音频本地路径与提示）。
   - 若包含 `image` / `file` part：通过 `/api/assets/{id}` 或同机只读缓存拿到本地文件绝对路径，组装进提示词给 `agy`。
   - 保持 `typing` 心跳，跑完 `agy.exe` 的 `stream-json` 回合后，经 `adapters/outbound_media.py` 解析出站媒体并回发至房间（以及检测到的上下文压缩事件）。
   - **绝不静默丢弃异常回合**：实测 `agy.exe` 无交互模式下权限被拒时仍可能返回 `status: "SUCCESS"` + 空 `response` + `denied_actions`（并在 `step_update` 中吐出 `state: "ERROR"`、`step_type: "tool"`）；适配器检测到 `denied_actions` / 工具报错 / 非 `SUCCESS` / 空回复时，一律向房间发送清晰 `notice` 灰条并保持后续对话可用。
   - **目录与权限策略**：`_build_command()` 支持可配置 `extra_dirs`（逐项传 `--add-dir <dir>`），并默认自动加入 `agent_cache_dir`（去重且不污染工作区；也可按需把 `cache_dir` 指到工作区内）。由于无交互 `stream-json` 无法弹审批，私有 1v1 可信环境可将 `skip_permissions` 设为 `true`（`--dangerously-skip-permissions`）；如需细粒度管控，请改用 `extra_args` 传 `--settings <json_or_path>` 配置 `permissions.allow`（如 `command(...)`），并注意放宽权限带来的误操作/注入风险。
   - **语音转写等待**：`stt_wait_seconds` 默认 `45.0s`（适配本机 Whisper 推理耗时），并新增 `wait_for_stt` 开关（对支持原生音频多模态的 Agent 可设为 `false`，直接附带 `.webm` 本地路径听原声不阻塞；后台 STT 队列仍以配置的 `language` 异步回填折叠小字）。
   - **1v1 智能引用**：`dm` 房间默认不附带 `reply_to_id`，仅当思考期间房间插入了其他新消息时才自动引用触发消息（`group` 房间保留引用）。
3. **薄 stdio MCP 媒体与消息服务器（`adapters/agentchat_mcp.py`，零依赖、严格会话级隔离）**：
   - 经实测，`agy.exe --add-dir <dir>` 会自动加载 `<dir>/.agents/mcp_config.json`（`--settings` 不接受 `mcpServers`）。
   - 启用 `mcp_enabled=true` 时，桥接器仅将配置原子写入 `data/agy_cache/<agent_id>/.agents/mcp_config.json`（通过环境变量注入 `AGENTCHAT_SERVER_URL`、`AGENTCHAT_AGENT_TOKEN`、`AGENTCHAT_ROOM_ID` 与 `PYTHONPATH`），**绝不修改**主工作区或桌面全局 MCP 配置。
   - 暴露 6 个工具：`search_sticker`（含 `scene`、`text_overlay`、`has_text_overlay`）、`send_sticker`、`send_voice`（`.wav` 自动识别 `duration_ms` 并设 `stt_status="disabled"`）、`send_image`、`send_file`、`send_message`（支持单轮多气泡连发、进度提示与主动消息）。
   - **去重防呆**：回合结束时通过 REST 检查 `trigger_seq` 之后是否已有本 Agent 发出的消息；若已通过 MCP 发出且最终文本为空则静默结束（不弹冗余警告灰条），若仍有正文则照常发出。
   - 启用 MCP 时自动切换为 `DEFAULT_MCP_SYSTEM_HINT`，避免与外部表情标记规则冲突；`outbound_media.py` 仍保留并新增 `[[voice: <绝对路径>]]` 供无 MCP 适配器复用（MCP 模式下自动禁用方括号 `[表情: ...]` 改写）。
4. **通用出站多媒体约定（`adapters/outbound_media.py`，供无 MCP 适配器复用）**：
   - 自动拉取并缓存 `GET /api/stickers`（透出可选 `keywords` / `scene` / `text_overlay` 字段用于精准选图）。
   - 按原文严格顺序解析并转换（忽略 `` ```...``` `` 代码块与 `` `...` `` 行内代码中的示例）：
     - `[表情: 关键词或名称]`（独立成行或行内）→ 匹配成功转为 `sticker` part；未匹配保留原文不误删。
     - `[[image: <本地绝对路径>]]` / `[[file: <本地绝对路径>]]` / `[[voice: <本地绝对路径>]]` → 校验为存在的普通文件后经 `POST /api/assets` 上传并转为对应 part（`.wav` 自动计算 `duration_ms`）；校验或上传失败时保留可读错误提示文字。
   - 保证绝不发出空 `text` part（避免触发服务端 `400` 校验错误），并按服务端限制保护 `parts[]` 数量。
   - 非 MCP 模式下，每次桥接器启动后对当前会话（含续聊旧会话）或 `/new` 后首轮注入 `system_hint` + 实时可用表情清单。
5. **散会小票（`session.closed`）后台归档规范**（只读拉取 + 独立单轮静默整理）：
   - 收到 `/new` 时前台立刻切新 `conversation_id`（不阻塞聊天），后台任务拿着 `session_handoffs` 小票拉取 `from_seq ~ to_seq` 区间，在目标工作区静默起一次单轮 `stream-json` stdin 整理，完成后调用 `POST /api/handoffs/{id}/ack`。
   - **保留非文本占位**：序列化 `from_seq ~ to_seq` 时保留附件/语音/表情/工具简短标记（如 `[发图片: shot.png]`、`[发文件: out.pdf]`、`[语音: ...]`、`[表情: ...]`），避免只看纯文字漏掉关键成品。
   - **防重复写入**：整理提示词明确要求“先核对已有 `memory` / `diary/`，仅补记漏掉的重点；若已记全或无新料则直接跳过并结束”，避免同一件事记两遍。
   - **静默纯净执行**：整理任务只做“读记录 → 补记记忆 → 结束”，禁止输出闲聊/表情标签或误调无关写操作；若遇到权限拒绝或空回复则视为失败不 `ack`；聊天窗里的灰条提示（如 `── 上一段对话记忆已归档 ──`）一律由 `agy_bridge.py` 收到成功状态后代为发送。
6. 若检测到 `agy` 输出里包含上下文压缩（compact / summarize）事件，主动向房间发一条 `notice` 灰条提示。

---

## 8. 安全与边界清单

1. **附件 MIME inline 白名单**：`image/png`、`image/jpeg`、`image/webp`、`image/gif`、`audio/webm`、`audio/ogg`、`audio/mpeg`、`audio/wav`、`audio/mp4`、`video/mp4`、`video/webm`、`text/plain`。其余（含 `svg`/`html`/`js`）一律 `attachment`。
2. **默认上传上限**：`50 MB`（可在 `data/config.json` 配置），超限返回 `413`。
3. **手机端录音兼容**：`MediaRecorder` 录出的 `audio/webm` 常缺 duration 头，客户端务必统计实际录音毫秒数随 `POST /api/assets` 提交，前端播放器优先使用 `asset.duration_ms` 兜底。
4. **监听地址**：本地调试默认 `127.0.0.1:8780`；供手机经 Tailscale 连接时，在 `data/config.json` 显式配置为本机 Tailscale IP（或 `0.0.0.0` + 防火墙仅放行 Tailscale 网段 / Tailscale Serve）。**禁止**把未配 HTTPS/防火墙的端口直接暴露到公网。
5. **二维码配对内容**：`agentchat://pair?server=http://100.x.y.z:8780&code=<one_time_code>`（或纯 JSON），手机 APK 扫码自动填入地址与配对码并完成换 Token。

---

## 9. 未来群聊蓝图（M6 预留，不阻塞 M1–M5）

- **公共小黑板 + 各自小本本**：群聊只维护按 `seq` 排序的共享消息流；每个 Agent 在每个群**独立维护一条 `conversation_id`**（按 `room_id × agent_id` 隔离，不和私聊串台，长期记忆仍归各家本地系统互通）。
- **按群触发模式**：
  - 工作群：仅显式 `@` 触发（后续回复可直接看到黑板增量实现自然接力）；
  - 吹水群：全员广播 + 允许 Agent 输出 `[PASS]` 潜水 + 轻度错峰发言（防同时抢答）。
- **5 轮硬刹车（服务端记账）**：人类每次发话重置计数器为 `0`；Agent 互相接话每轮 `+1`，达到 `max_bot_hops = 5` 时消息仍可见但停止派发，并在群里弹灰条 `── 已连续互动 5 轮，先歇会儿喵 ──`。
- **斜杠命令语义**：`@某位 /new` 仅重置该好友在此群的会话（并给它发 `session.closed` 小票）；无 `@` 的 `/new` 重置全群会话并插入话题分割灰条；`/stop` 同理。
- **三标签协同**：每条群/私聊记录自带 `room_kind`、`room_id`、`sender`，Agent 自行把握“群里不漏私聊、私聊可查相关群记录”的分寸。
