# AgentChat 项目规则与协作规范（AGENTS.md）

## 1. 产品定位（所有设计和改动以此为准）
- **这是手机版私有聊天软件**（独立安卓 Capacitor APK），用于通过私有网络直连本机 AI Agent。
- **用途边界**：陪聊吹水 + 轻量随手任务；**不要**把它做成重型项目管理平台，也**不要**做成 PC 三栏网页聊天室。
- **服务端位置**：常驻在主力电脑（Windows / Linux）上，手机通过 **Tailscale** 私网远程连接。
- **当前明确不做（YAGNI）**：OneBot 协议兼容、流式 token 输出（先用 `typing` / 思考状态气泡）、多租户公网注册。

## 2. 技术栈与目录边界
- **后端（`server/`）**：Python 3.11+、`aiohttp`、内置 `sqlite3`（WAL 模式）。优先零新增重依赖；仅在确有必要时（如二维码生成、可选 STT）再引入轻量依赖并写入说明。
- **前端（`web/`）**：无构建原生 HTML / CSS / ES Modules，**移动竖屏单栏优先**（`100dvh`、软键盘避让、`safe-area-inset`、CSS 变量跟随系统亮/暗模式）。
- **安卓壳（`mobile/`）**：Capacitor Android 工程（本地轻量 `cmdline-tools` + Gradle 构建 APK，不依赖 Android Studio）。原生层只做必须的薄能力：前台服务保持 WS 长连接弹本地通知、麦克风权限/录音兜底、系统分享接收、扫码配对。
- **适配器（`adapters/`）**：独立外置进程，仅通过 HTTP REST + WebSocket 连 `server/`。任何适配器崩溃或卡住不得影响主服务。
- **数据（`data/`）**：全部运行时数据（`chat.db`、`assets/`、`config.json`）均在 `.gitignore` 中，绝不提交到仓库。

## 3. 核心架构不变量与安全底线
1. **统一 `parts[]` 消息契约**：文字、图片、文件、语音条（含 `duration_ms` 与 STT `transcript`）、表情包、引用、系统提示（如上下文压缩灰条）均通过结构化 `parts[]` 表达。
2. **禁止明文存 Token**：设备 Token、Agent Token、配对码在数据库中只存 `sha256` 哈希（仅签发瞬间一次性返回明文或二维码）。
3. **浏览器 Cookie 防护**：调试/浏览器会话必须设置 `HttpOnly; SameSite=Strict`，并在状态变更与 `/ws` 握手时校验 `Origin`。
4. **附件安全与访问控制**：
   - 内容寻址存 `data/assets/<hh>/<sha256>.bin`，下载文件名与 `Content-Type` 一律取数据库记录。
   - 必须校验路径穿越、返回 `X-Content-Type-Options: nosniff`、非安全 inline MIME（含 `html`/`svg`/`js`）强制 `Content-Disposition: attachment`。
   - 校验调用者是否为 `owner` 设备或所属房间成员/上传者。
5. **SQLite 事务与幂等**：
   - 写消息递增 `rooms.last_seq` 必须使用 `BEGIN IMMEDIATE` 事务。
   - `messages` 必须建正式唯一部分索引 `UNIQUE(sender_id, room_id, client_msg_id) WHERE client_msg_id IS NOT NULL`。
   - `rooms` 使用唯一 `dm_key` 防止并发创建重复私聊房。
   - 发送消息时自动推进发送者自己的 `read_cursors.last_read_seq`。
6. **不硬编码私有路径**：Agent 工作区路径、表情包目录等一律通过 `data/config.json` 配置挂载，核心代码保持通用。
7. **防 XSS**：聊天正文 Markdown 渲染严格转义 HTML，禁止把未清洗的用户或模型输出写入 `innerHTML`。
8. **长任务脱离回合**：预计耗时接近/超过 **3 分钟**的命令统一走 `run_job`（内部 `127.0.0.1` 回环口 `jobs.internal_port`，默认关闭且绝不暴露在 Tailscale 主端口），不靠硬拉 `turn_timeout` 扛长活，且 `env` 值与未脱敏密钥参数绝不落盘。

## 4. 验证与进度同步
- 后端改动后运行：`python -m unittest discover -s tests -v`。
- 前端改动后运行：`node --check` 检查修改的 JS 模块，并实际在移动端视口走查交互。
- 每完成一个任务里程碑，实际验证通过后才在 `docs/TASKS.md` 勾选 `[x]`。
- 新会话接手顺序：`AGENTS.md` → `docs/TASKS.md` → `docs/ARCHITECTURE.md`。
