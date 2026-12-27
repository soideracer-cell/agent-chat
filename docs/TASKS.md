# AgentChat 任务书与验收标准（M0–M6）

> **原则**：每项只有实际运行测试或真机/浏览器验证通过后，才勾选 `[x]`。

---

## M0：核心后端骨架、SQLite 与安全附件仓
目标：搭好可启动、可测试、数据安全可靠的 `server/` 地基。

- [x] **T0.1** 建立 `server/` 包结构（`__main__.py`、`config.py`、`app.py`、`db.py`、`assets.py`）与默认 `data/config.json` 初始化（含默认监听地址、上传上限、贴纸目录挂载、STT 开关）
- [x] **T0.2** 实现 `GET /api/health` 与静态资源 `web/` 挂载
- [x] **T0.3** 实现 SQLite 幂等建表（WAL + 外键）：`principals`、`devices`、`pairing_codes`、`rooms`（`dm_key UNIQUE`）、`assets`、`messages`（含 `client_msg_id` 正式部分唯一索引与 `version`）、`read_cursors`；写操作封装 `BEGIN IMMEDIATE`
- [x] **T0.4** 实现 SHA-256 内容寻址附件仓（`data/assets/<hh>/<sha256>.bin`）：流式上传、`50 MB` 上限、MIME 白名单、`X-Content-Type-Options: nosniff`、非安全类型强制 `attachment`、`POST /api/assets` 与 `GET /api/assets/{id}`（含防路径穿越）
- [x] **T0.5** 编写 `tests/test_m0_storage.py`

**验收标准**
- `python -m server` 正常启动，`GET /api/health` 返回 `200` 合法 JSON
- 相同内容重复上传磁盘仅留 1 份 `.bin`，不同扩展名（如 `.html` / `.txt`）按各自数据库元数据安全返回
- `.html` / `.svg` 下载必含 `Content-Disposition: attachment` 与 `X-Content-Type-Options: nosniff`
- 超限上传返回 `413`；路径穿越请求被拒绝
- `python -m unittest discover -s tests -v` 全绿

---

## M1：扫码配对鉴权、1v1 私聊 API 与 WS 实时总线
目标：完成手机与电脑的安全配对、1v1 好友收发消息、未读计数与实时同步。

- [x] **T1.1** 实现 `server/auth.py`：一次性 `pairing_codes`（5 分钟过期、用后即焚）+ CLI 命令打印配对码与终端二维码；`devices` 长效 Token（库内存 `sha256`）签发/列出/吊销；浏览器 `HttpOnly; SameSite=Strict` Cookie + `Origin` 校验
- [x] **T1.2** 实现好友与房间 API：`GET /api/me`、`GET/POST/PATCH /api/principals`、Token 轮换、`GET /api/rooms`（自动初始化默认好友占位或按配置种子创建）
- [x] **T1.3** 实现消息与游标 API：`GET /api/rooms/{id}/messages`（`before_seq`/`after_seq`/`limit`）、`POST /api/rooms/{id}/messages`（`parts[]` 校验、`client_msg_id` 幂等、`reply_to_id` 同房校验、自动推进发送者已读、斜杠指令解析标注）、`POST /api/rooms/{id}/read`
- [x] **T1.4** 实现附件 ACL 校验（仅 `owner`、房间成员或上传者可下载）与只读贴纸 API（`GET /api/stickers`、`GET /api/stickers/{pack}/{file}`）
- [x] **T1.5** 实现 WebSocket `/ws`：Bearer/Cookie/首帧鉴权、`dict[principal_id, set[conn]]` 多连接在线态、`ready`、`message.created`、`message.updated`、`typing`（带 TTL 自动过期）、`presence`、`read.updated`、`sync`、`ping/pong`
- [x] **T1.6** 编写 `tests/test_m1_api_ws.py`（配对码过期/重放拒绝、Token 吊销即时失效、Cookie CSRF 拦截、幂等发消息、`after_seq` 补齐、附件越权拒绝、多连接在线态）
- [x] **T1.7（增量小补丁）** 对齐「散会小票 + 群聊预留」：`rooms.kind` 放宽为 `CHECK (kind IN ('dm', 'group'))`（含旧库无损迁移）、`message.created` 补齐 `room_kind` 与 `sender_display_name` 三标签、新增 `session_handoffs` 表 + `GET /api/handoffs` / `POST /api/handoffs/{id}/ack` + WS `session.closed`（`/new` 时异步落票并广播，不阻塞聊天）

**验收标准**
- 未认证访问 `/api/*` 与 `/ws` 全部返回 `401` / 断开
- 配对码只能使用一次，过期后失效；吊销设备后旧 Token 立刻 `401`
- 重复 `client_msg_id` 绝不产生重复消息或跳号
- 发消息后发送者自己 `unread_count` 为 `0`，接收方为 `+1`
- 同一用户双 WS 连接关闭其一，在线态仍为 `online`；全关才变为 `offline`

---

## M2：移动优先单栏 Web 前端（`web/`）
目标：零构建原生 HTML/CSS/ES Modules，打造清爽顺手的手机 QQ 级毛坯房界面。

- [x] **T2.1** 移动单栏布局骨架（好友会话列表 ⇄ 1v1 聊天详情页、`100dvh` 软键盘避让、`safe-area-inset`、CSS 变量跟随系统亮/暗主题）
- [x] **T2.2** 首次配对页（填写服务器地址 + 配对码，预留原生扫码按钮钩子）与设备管理页
- [x] **T2.3** 核心聊天流：安全 Markdown/代码块（防 XSS）、引用回复卡片与点击跳转、未读红点、在线态、`正在思考...` 提示、居中 `notice` 灰条（上下文压缩/斜杠命令回执）、斜杠快捷按钮（`/new`、`/stop`）
- [x] **T2.4** 图片与文件：拍照/相册选图、缩略图预览与大图灯箱、任意文件卡片与下载
- [x] **T2.5** 语音条：**按住说话 / 上滑取消** 录音发送（传 `duration_ms`）、语音条播放与进度条兜底、下方**折叠 STT 转文字小字**（随 `message.updated` 自动刷新）
- [x] **T2.6** 自定义表情包抽屉（读取 `/api/stickers`）
- [x] **T2.7** `node --check web/*.js` + 手机视口端到端手工走查

**验收标准**
- 手机浏览器（竖屏 390×844 模拟或真机）无横向溢出、软键盘弹出不遮挡输入框
- 发文字/Markdown、图片预览放大、文件下载、语音录制回放、引用回复、贴纸发送全部正常
- 浏览器控制台零未捕获错误

---

## M3：`agy_bridge.py` 适配器与本地 STT 管线
目标：让手机真正连上本地 Agent，语音条自动转文字。

- [x] **T3.1** 调研并接入轻量本地 STT（支持可插拔 `faster_whisper` / `command` / 外部 runner 后端），实现 `server/stt.py` 异步队列与 `message.updated` 广播
- [x] **T3.2** 编写 `adapters/agy_bridge.py`：封装 `agy.exe --input-format stream-json --output-format stream-json` + `--conversation` 持久化（按好友位绑定工作区）
- [x] **T3.3** 支持 `/new` 秒切新会话 + 后台消费 `session.closed` 小票（独立单轮静默整理：改走 `stream-json` stdin 避免 Windows 命令行多行截断与长度限制、带非文本占位标记、防重复写入提示、禁闲聊/表情，完成后由桥接器发 `notice` 灰条并 `ack`）、`/stop` 中止生成、`/model` 可选切模型、以及上下文压缩事件 → 自动发送 `notice` 灰条
- [x] **T3.4** 图片/文件/已转写语音组装进 `agy` 提示词；支持持续 `typing` 心跳与断线自动重连
- [x] **T3.5** 配置 `data/config.json` 挂载默认 Agent 工作区与只读贴纸目录
- [x] **T3.6** 编写 `tests/test_m3_adapter_mock.py`（用 mock 进程测试 `/new`、`/stop`、散会小票 3 条归档规则、STT 等待、压缩提示、断线重连）
- [x] **T3.7（真实联调修复）** 修复 `agy CLI` 权限被拒与静默丢回复（`--add-dir` 自动挂载缓存与 `extra_dirs`、`skip_permissions` 配置、`denied_actions`/工具错误/空回复兜底发 `notice`）、`stt_wait_seconds` 调为 `45.0s`、抽离通用 `adapters/outbound_media.py`（`[表情: ...]`、`[[image: ...]]`、`[[file: ...]]` + 贴纸 `keywords` 模糊匹配 + 首轮 `system_hint`），新增 `tests/test_outbound_and_bridge_fixes.py`
- [x] **T3.8（Batch A/B/C 体验与架构升级）**
  - Batch A：挂载外部只读贴纸库、`stt.language` 可配、`wait_for_stt=false`、1v1 智能 `reply_to_id`（仅插话时引用）、`server/stickers.py` 向后兼容透出 `scene`/`text_overlay`；
  - Batch B：确认 `agy.exe --add-dir` 隔离加载 `.agents/mcp_config.json`，实现零依赖薄 stdio MCP `adapters/agentchat_mcp.py`（`search_sticker`、`send_sticker`、`send_voice`、`send_image`、`send_file`、`send_message`）+ MCP 去重防呆 + `outbound_media.py` 补 `[[voice: ...]]`；新增 `tests/test_agentchat_mcp_and_batch_a.py`；
  - Batch C：前端 `web/` 增加图片/文件「待发送附件草稿预览栏」（支持多图/文件 + 文字混排一次发出，语音维持即录即发），长列表改增量 append + 历史 `prepend` + `content-visibility: auto` + 图片 `decoding="async"`；`node --check web/*.js` 全过，390×844 手机视口端到端走查通过。

**验收标准**
- Agent 好友位持久维持 `conversation_id`，重启适配器后可续聊不丢记忆
- 发 `/new` 后下条消息确实开启新会话；发 `/stop` 能中止耗时回复
- 发语音条后能在聊天气泡下方看到折叠转写文字，且 `agy` 基于该文字正常作答
- 强杀 `agy_bridge.py` 不影响主服务稳定性，手机端好友状态正确切为离线

---

## M4：Capacitor Android APK 工程（`mobile/`）
目标：打包独立 APK 装进 root 安卓手机，获得真后台通知、真录音与系统分享体验。

- [x] **T4.1** 准备轻量 `Android SDK cmdline-tools` + 便携 `JDK 17/21`（支持 `JAVA_HOME` / `ANDROID_HOME` / `GRADLE_USER_HOME` 与 `AGENTCHAT_*` 环境变量）
- [x] **T4.2** 初始化 `mobile/` Capacitor 7.6.11 Android 工程，复用 `web/` 前端资源（`scripts/sync-web.mjs` + 注入 `native-bridge.js`），配置 `androidScheme: "http"` + cleartext（`usesCleartextTraffic` + `network_security_config.xml`）、`adjustResize`、麦克风/相机/通知权限，并补齐 `server/app.py` 严格受 `allowed_origins` 控制的 CORS preflight 与响应头
- [x] **T4.3** 实现极简原生 **Foreground Service**（`WsForegroundService.java`，`specialUse` 类型避免 Android 15 `dataSync` 6h 限制、OkHttp WS Bearer + 首帧双保险、指数退避重连 + 网络恢复即刻重连、前台抑制重复通知、后台/锁屏高优先级通知直达 `room_id`、`BootReceiver` 开机自启、设备管理页「后台通知与保活」与忽略电池优化引导）
- [x] **T4.4** 接入原生离线扫码配对（ZXing 竖屏扫码，解析 `agentchat://pair?server=...&code=...` 自动填入并提交 `POST /api/auth/pair`，含 `agentchat://pair` Deep Link）与 Android Share Intent（`ACTION_SEND` / `ACTION_SEND_MULTIPLE`，分块 Base64 读取规避大文件 OOM，自动导入聊天草稿预览栏）
- [x] **T4.5** 编译 debug APK 并 `adb` 安装到真机验证（Android 15 真机验收通过：双向图片/分享图片/语音播放/附件下载 CORS 200 & 206、STT 转写、桥接器 `NO_REPLY` 多行拦截、定制拼音输入法兼容、聚焦滚到底、安全 Markdown 嵌套列表/待办/横向表格，以及后台保活 + `AlarmManager` 55s 看门狗 + 锁屏亮屏通知卡片）

**验收标准**
- 真机安装成功，扫电脑二维码一次配对成功，重启 App 免登
- App 划到后台 + 锁屏 5 分钟后，向 `agy` 发消息或模拟回复能稳定弹出系统通知，点击直达对应会话
- 真机按住说话录音、拍照/选图、下载文件、收发猫娘表情包全部正常

---

## M5：Tailscale 远程联调与日常常驻
目标：出门在外随时连回主力电脑。

- [x] **T5.1** 安装配置 Tailscale，`data/config.json` 严格绑定本机 Tailscale IP（零 `0.0.0.0`/LAN 暴露），并验证手机断 Wi-Fi 走蜂窝流量直连收发与通知正常
- [x] **T5.2** 编写一键启动/后台常驻脚本（`scripts/supervisor.py`、`scripts/agentchat.ps1`、`scripts/install-autostart.ps1`、`scripts/uninstall-autostart.ps1`）：无黑框弹窗托管 `server` + `agy_bridge`、健康检测与崩溃自动重启、在线日志轮转（5 MB × 5）、脱离终端存活，支持可选登录自启计划任务
- [x] **T5.3** 端到端稳定性走查（Tailscale 远程图文语音往返、旧设备吊销、`agentchat.ps1 restart` 平滑重启恢复、`supervisor` 强杀自动拉起）

---

## M6（分批增强，不阻塞日常服役）

### M6-A · 日常幸福感质变（第一批 · P0）
- [x] **T6.7** 离线启动容错 + IndexedDB 历史缓存 + 媒体硬盘缓存（新增 `web/cache.js`：`agentchat_cache_v1` 持久化 `me`/`rooms`/`messages`（每房最近 100 条）/`stickers`/`health`/`outbox`/`media_meta`；`boot()` 仅明确 `401` 跳回配对页，断网/超时/`5xx` 一律进入离线只读模式并显示「当前离线 · 显示本地缓存」，进房秒开再按 `after_seq` 补齐；Cache Storage `agentchat-media-v1` 使用去 Token 规范化键缓存贴纸/图片/语音 Blob，设 `200 MB` LRU 上限，设备管理页提供「清理缓存」与占用展示；主动退出或 `401` 全清 IndexedDB 与 Cache Storage）
- [x] **T6.8** 乐观发送状态气泡 + 微信同款红感叹号 `!` 重发 / 离线 Outbox（`sending` 转圈 → `sent` 按 `client_msg_id` 就地替换零重复 → `failed` 红感叹号 `!`；复用 `client_msg_id` 正式唯一部分索引零重复落库；文字/贴纸/已上传附件进 IndexedDB `outbox`，WS 重连/`online` 自动按序补发；未上传失败图片/文件/语音以 `pending_upload` 保留失败气泡并支持点击 `!` 重试或删除）
- [x] **T6.9** 体验顺手修：设备管理页当前设备置顶高亮（`.is-current` + `当前设备` 徽章）并展示「最近活跃时间（含相对时间）」便于一键吊销旧设备；已按需安装轻量零依赖 `segno 1.6.6` 让 `python -m server pair` 输出终端可扫二维码；`server/config.py` 与 `server/stickers.py` 支持可选 `sticker_roots` 父目录自动发现新增贴纸包（显式 `stickers` 优先级更高，100% 向后兼容且零硬编码私有路径）

### M6-B · 高频顺手与性能（第二批 · P1）
- [x] **T6.6** 外部定时提醒小工具（新增 `reminders` 表、`server/reminders.py` 轻量异步调度器与 `GET/POST/DELETE /api/reminders`，到点落提醒消息并带 `force_notify: true` 推送 WS 弹手机锁屏通知；支持 `notify_agent` 开关默认不强迫开回合；`adapters/agentchat_mcp.py` 新增 `create_reminder` / `list_reminders` / `cancel_reminder` 替代 `agy` 回合内 `schedule` 干等）
- [x] **T6.10** 常驻本地 STT worker（新增 `server/stt_worker.py` + `PersistentSttWorker`，零修改外部 STT 仓库；支持 `worker_mode` 与 `idle_unload_seconds` 默认 600s 空闲 `os._exit(0)` 自动释放显存；保留原有子进程回退）
- [x] **T6.1** `/model` 快捷切换面板与常用快捷指令抽屉（聊天快捷栏与附件抽屉提供 `/new`、`/stop`、`/status`、`/model`；底部弹窗展示当前模型状态回显、支持从 `meta.models` 点选或手动输入模型名，后端自动合并 `config.json -> agents[].meta`）
- [x] **T6.2** SQLite `FTS5` 全文消息搜索 + 消息撤回 + 长按复制/转发（`messages_fts` trigram + 中文短词 LIKE 兜底，兼容旧库启动幂等建表与历史回填；撤回仅发送者/owner、递增 `version`、广播 `message.updated` 并同步移出缓存与搜索索引；移动端触摸长按/右键底部菜单支持复制、引用、撤回本人消息、转发到现有房间）

### M6-C1 · 活人感与星光皮肤（第三批上）
- [x] **T6.11** Agent `search_messages` MCP 工具（直接复用 `GET /api/rooms/{id}/search`，让 Agent 自主检索历史聊天记录）
- [x] **T6.3** 主题皮肤插件化 + 专属「星光猫娘紫粉主题皮肤」（外置/独立 CSS 变量主题包切换器，支持跟随系统/浅色/深色/星光猫娘·星夜/星雾双变体，预留 `GET /api/themes` 外置主题扩展点，本地持久化 + Android 状态栏联动且高对比度可读）
- [x] **T6.12** Agent 自换头像与改名（`update_avatar` / `update_display_name`）：补充受限仅改本人资料接口（`PATCH /api/me/profile`，支持 `display_name` 1–32 字、上传图片或切 emoji）+ MCP 工具 + WS `principal.updated` 实时刷新手机好友列表、顶栏与聊天气泡头像并清理旧媒体缓存
- [x] **T6.13** QQ 式自定义状态 / 心情栏（`set_status` / `clear_status`）：将客观 `online`（WS 真连接态）与个性状态（`status_emoji` / `status_text` / `status_preset` / 可选 `status_expires_at`）分离，提供 `PATCH /api/me/status` + TTL 自动清理定时器 + MCP 工具 + WS `principal.updated` 实时推送，手机端在好友列表与聊天顶栏展示

### M6-C2 · 多 Agent 生态与群聊系统（第三批下）
- [x] **T6.4** 接入其他 Agent 好友位（Codex / Claude / HTTP LLM）及接入文档 `docs/ADAPTER_GUIDE.md`（含零重依赖参考适配器 `adapters/echo_bot.py`、手机端一键创建 Agent 好友位并一次性复制 Token 与接入摘要）
- [x] **T6.5** 群聊系统（按 `ARCHITECTURE.md` 第 9 节）：`room_members`（含旧库 DM 幂等自动回填）、按群触发开关（工作群仅 `@` / 吹水群自由聊 + `[PASS]` 潜水）、`room_id × agent_id` 独立会话、服务端记账 5 轮硬刹车、`@某位 /new` 与全群 `/new` 分割灰条、`@` 补全菜单、群气泡说话人头像昵称与群设置抽屉
