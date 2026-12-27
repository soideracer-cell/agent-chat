# AgentChat 通俗架构与维护手册

> 目标：**不用背代码**，也能一眼看懂这个项目是怎么转起来的、每个文件夹是干嘛的、坏了去哪看、以后想加功能怎么跟 AI 开口。

---

## 1. 一句话看懂 AgentChat

把它想象成一个 **专门开在你家里电脑上的私有邮局**：

- **你的手机 App（`mobile/` + `web/`）**：就是你自己手里装的“私有聊天软件”，没有第三方风控。
- **主力电脑（`server/`）**：是 **24h 干活的邮局总站**，管收发信、存聊天记录、存图片文件语音、发定时提醒、把语音转成文字。
- **Tailscale（私网隧道）**：是只有你电脑（`100.x.y.z`）和你手机能走的**地下秘密通道**，公网上谁也敲不开你家的门。
- **各路 AI 好友（`adapters/`）**：它们**不是长在邮局里面的**，而是各自独立的小程序，像好友一样连进邮局接消息、回消息。**任何一只崩了或断线了，邮局和手机都不会跟着崩。**

---

## 2. 全景架构图

```mermaid
flowchart TB
  subgraph Phone["📱 你的手机（Android）"]
    WebUI["聊天界面 (web/)\nHTML + CSS + JS 网页"]
    Cache["本地保险箱\nIndexedDB + Cache Storage"]
    FGS["安卓后台保活服务\n常驻长连接 + 锁屏亮屏通知"]
    Native["原生小能力\n扫码 / 系统分享 / 权限 / 图标"]
  end

  subgraph Tunnel["🔒 Tailscale 私网隧道"]
    TS["100.x.y.z:8780"]
  end

  subgraph PC["🖥️ 主力电脑（scripts/supervisor.py 无弹窗托管）"]
    subgraph Server["邮局总站 (server/)"]
      API["REST 接口\n收发 / 搜索 / 配对 / 撤回 / 提醒"]
      WS["WebSocket 实时专线\n秒推消息 / 在线态 / 心情 / 正在输入"]
      STT["语音转文字工厂\n可选本地 Whisper 常驻 worker"]
      DB[("data/chat.db\nSQLite 账本 + 全文搜索")]
      Assets[("data/assets/\n图片文件语音仓库")]
      Stickers[("sticker_roots\n只读表情包图库（自动发现新包）")]
    end

    subgraph Bots["独立外挂好友进程 (adapters/)"]
      Cat["agy_bridge.py\n主力 Agent（agy.exe stream-json）"]
      MCP["agentchat_mcp.py\n14 个专用小工具"]
      Other["echo_bot / 其他 Agent\n按 docs/ADAPTER_GUIDE.md 接入"]
    end
  end

  WebUI <--> Cache
  WebUI <-->|HTTP / WS| TS
  FGS <-->|长连接 WS| TS
  Native --> WebUI
  TS <--> API
  TS <--> WS
  API --> DB
  API --> Assets
  API --> Stickers
  API --> STT
  STT --> DB
  STT --> WS
  Cat <-->|HTTP / WS| API
  Cat <-->|WS| WS
  Cat --- MCP
  Other <-.->|HTTP / WS| API
```

---

## 3. 技术栈大白话对照表

| 层 | 用了什么技术 | 大白话解释 & 为什么选它 |
| --- | --- | --- |
| **后端语言** | **Python 3.11+ + `aiohttp`** | 邮局总站的代码。`aiohttp` 可以同时接待很多连接（手机与多个 Agent）不卡顿。 |
| **数据库** | **SQLite（WAL 模式 + FTS5）** | 所有文字聊天记录、好友、群、定时提醒都存在一个文件 `data/chat.db` 里，好备份、好迁移；`FTS5` 是它自带的搜索目录，搜历史消息飞快。 |
| **附件仓库** | **本地文件夹 + SHA-256 指纹** | 图片、文件、语音不塞进数据库，而是算出内容的“身份证号”（哈希）存进 `data/assets/`——同一张图发十次硬盘也只占一份空间！ |
| **语音转文字** | **可选本地 Whisper（常驻 worker）** | 支持把模型留在显卡里“热着”加速转写；空闲 10 分钟自动卸载还回显存。 |
| **手机网页界面** | **原生 HTML / CSS / ES Modules** | 没用 React/Vue 那种复杂打包工具，**改完就能看、换皮肤超简单**（现在的「星光猫娘」紫粉皮肤就是纯 CSS 变量）。 |
| **手机离线缓存** | **IndexedDB + Cache Storage** | 断网/电脑关机时也能打开 App 翻最近聊天记录、看贴纸图片；发不出去的消息会先存进 `outbox`，显示微信同款红感叹号 `!`。 |
| **安卓 App 壳** | **Capacitor 7 + 少量 Java 原生代码** | 把 `web/` 网页装进一个真正的安卓 App 外壳，再补上网页做不到的能力：**锁屏亮屏弹通知、扫码配对、从相册/微信分享文件进来、开机自启**。 |
| **远程联网** | **Tailscale** | 不用买云服务器、不用折腾公网端口和备案，两台设备登录同一个账号就能私网点对点直连。 |
| **后台托管** | **Python `supervisor.py` + PowerShell + Windows 计划任务** | 电脑开机登录后自动无黑框把 `server` 和 `agy_bridge` 拉起来；哪个挂了 `0.5` 秒内自动复活。 |

---

## 4. 文件夹地图（找东西看这张表）

```text
agent-chat/
├── AGENTS.md            # 给所有 AI 开发助手看的“项目铁律”（定位、安全底线）
├── README.md            # 项目门面简介
├── config.example.json  # 配置模板（复制为 data/config.json 后修改）
├── docs/                # 所有说明书
│   ├── PROJECT_GUIDE.md # ← 你正在看的这份小白全景手册
│   ├── ARCHITECTURE.md  # 偏工程视角的详细架构与接口图纸
│   ├── TASKS.md         # M0–M6 全任务勾选清单
│   └── ADAPTER_GUIDE.md # 给其他 Agent 看的接入说明书
├── server/              # 📮 邮局总站（后端 Python）
│   ├── __main__.py      # 启动入口（python -m server / pair 配对码）
│   ├── config.py        # 读取 data/config.json 配置
│   ├── app.py           # 把所有路由、CORS 跨域、定时任务组装起来
│   ├── db.py            # 数据库操作（建表、迁移、发消息、群成员、搜索、提醒）
│   ├── auth.py          # 配对码、设备 Token、Cookie 登录与防冒充
│   ├── api.py           # 所有 REST 接口（好友、房间、消息、撤回、搜索、头像、心情）
│   ├── ws.py            # WebSocket 实时专线（消息推送、在线态、群聊 5 轮刹车）
│   ├── assets.py        # 上传/下载图片文件语音（防恶意文件、支持语音拖进度条）
│   ├── stickers.py      # 只读扫描表情包目录（自动发现新文件夹）
│   ├── stt.py / stt_worker.py # 异步语音转文字队列 + 显卡热模型管家
│   ├── reminders.py     # 外部定时提醒调度器
│   ├── status.py        # QQ 式自定义状态/心情预设与过期清理
│   └── themes.py        # 发现外置主题皮肤
├── web/                 # 🎨 手机界面（零构建网页，APK 里装的就是它）
│   ├── index.html       # 页面骨架
│   ├── styles.css       # 排版样式（亮/暗主题变量）
│   ├── themes/          # 主题皮肤包（含星光猫娘紫粉皮肤 starlight-neko.css）
│   ├── api.js           # 跟后端发请求的“跑腿小哥”（自动兼容网页和 APK）
│   ├── cache.js         # 离线数据库 IndexedDB + 200MB 媒体缓存 + Outbox 发件箱
│   ├── markdown.js      # 把文字渲染成代码块/表格/待办勾框（严格防恶意代码）
│   ├── voice.js         # 按住说话录音 & 语音条播放器
│   ├── ui.js            # 画消息气泡、贴纸、文件卡片、搜索结果
│   └── app.js           # 总指挥（切页面、收发消息、长按菜单、群聊 @ 补全、返回键）
├── adapters/            # 外挂 AI 好友（独立运行，谁挂都不影响主服务）
│   ├── agy_bridge.py    # 把 agy.exe 会话接到聊天室的桥接器
│   ├── agentchat_mcp.py # 14 个 MCP 小工具（发图/发语音/查表情/设提醒/搜记录/改头像/改名/设心情…）
│   ├── outbound_media.py# 通用文字标记转媒体解析（给没接 MCP 的简易 Bot 用）
│   └── echo_bot.py      # 复读机样例 Bot（用来学习接入或测群聊刹车）
├── mobile/              # 📱 安卓 APK 打包工程（Capacitor + 原生保活服务）
│   ├── native-bridge.js # 网页 ↔ 安卓原生之间的传话筒
│   ├── scripts/         # 把 web/ 同步进安卓工程的小脚本
│   └── android/         # 安卓原生源码（含 WsForegroundService 后台通知与扫码）
├── scripts/             # ⚙️ 日常运维脚本
│   ├── agentchat.ps1    # 一键 start / stop / restart / status / logs / rotate-logs
│   ├── supervisor.py    # 背后默默看门、挂了自动重启的“值班班长”
│   └── install-/uninstall-autostart.ps1 # 开机登录自启开关
├── tests/               # 自动化测试套件（改完代码跑一遍就知道有没有改坏）
└── data/                # 💾 全部私人数据（绝不会提交到 Git！）
    ├── config.json      # 核心配置文件（监听 IP、表情包路径、STT、Agent 配置）
    ├── chat.db          # 聊天记录总账本（最重要！定期备份它就行）
    ├── assets/          # 图片/文件/语音仓库
    ├── agy_sessions/    # 各 Agent 按房间记录的会话 ID 与状态
    └── logs/            # 运行日志（排错先看这里）
```

> **记住一个最重要的铁律**：`server/`、`web/`、`adapters/`、`mobile/` 里是**通用程序**；你所有的**私人聊天记录、密码 Token、路径配置**全在 **`data/`** 里。

---

## 5. 这个项目里最值得学的 6 个“好设计”

以后你听别人聊软件架构，这 6 个点你都已经亲眼见过真家伙了：

1. **统一 `parts[]` 消息格式（积木拼装）**：一条消息不是死板的“只能是文字”，而是一盒积木（文字 + 图片 + 文件 + 语音 + 贴纸 + `@` 点名 + 系统灰条），所以多图混排文字轻轻松松。
2. **前后端分离 + 适配器解耦**：聊天软件只管“传话”，不替任何 AI 管脑子和长期记忆；换模型、加新好友、甚至把猫猫重启，聊天室照常稳稳运行。
3. **散会小票（`session.closed`）**：点 `/new` 时立刻秒开新会话不干等，后台顺手递张小票（记录刚才那段聊天的起止编号），让猫猫用独立单轮安静补记记忆。
4. **幂等键（`client_msg_id`）**：手机信号不好连点两次重发，数据库靠每条消息的唯一编号认出“哦，这是同一句”，绝不会发出两条一样的。
5. **公共小黑板 + 各自小本本 + 5 轮硬刹车**：群聊里每个人依然守着自己那一本会话（按 `房间 × 好友` 分开），不串台；服务端自己数轮数，连怼 5 轮强制刹车，保护你的额度！
6. **真在线态与个性心情分开**：底层客观 `online`（WS 通不通）只读展示；个性状态（`coding` / `sleeping` / 自定义一句话）自由切换，像真 QQ 一样有活人感。

---

## 6. 日常运维速查（复制即用）

### 常用开关命令（在 `agent-chat` 根目录打开 PowerShell）
```powershell
.\scripts\agentchat.ps1 status     # 看服务和各适配器在不在
.\scripts\agentchat.ps1 restart    # 改完配置/更新后一键平滑重启
.\scripts\agentchat.ps1 start      # 启动（无黑框弹窗）
.\scripts\agentchat.ps1 stop       # 全部停止
.\scripts\agentchat.ps1 logs -LogName server -Tail 40       # 看邮局日志
.\scripts\agentchat.ps1 logs -LogName agy_bridge -Tail 40   # 看桥接日志
```

### 给新手机生成配对码（含终端二维码）
```powershell
python -m server pair --server-url http://100.x.y.z:8780 --ttl 900
```

### 改完代码后跑体检（测试全绿才算稳）
```powershell
python -m unittest discover -s tests -v
node --check web/*.js web/themes/*.js mobile/native-bridge.js mobile/scripts/*.mjs
```

### 重新打包并覆盖安装安卓 APK（保留聊天与登录数据）
```powershell
cd mobile
npm run build:debug
adb install -r android\app\build\outputs\apk\debug\app-debug.apk
```

### 备份你的全部心血
直接把 **`data/`** 整个文件夹（主要是 `data/chat.db`、`data/assets/`、`data/config.json`、`data/agy_sessions/`）复制一份存网盘/移动硬盘就行！
> 建议**先停服务**（`.\scripts\agentchat.ps1 stop`）再复制 `chat.db`，避免复制瞬间有数据正在写入。

---

## 7. 常见小状况去哪排查

| 现象 | 最可能原因 | 怎么办 |
| --- | --- | --- |
| 手机顶栏提示「当前离线」 | 家里电脑关机/休眠、Tailscale 没连、或服务停了 | 电脑跑 `.\scripts\agentchat.ps1 status`；确认两头 Tailscale 都在在线状态 |
| 消息发出变红感叹号 `!` | 发消息瞬间网络抖动 | 点 `!` 重发，或等网络恢复自动补发（不会重复） |
| 猫猫显示在线但不回话 | 额度见底 / 网络代理异常 / `agy.exe` 卡住 | 跑 `.\scripts\agentchat.ps1 logs -LogName agy_bridge -Tail 40` 一眼能看见原因；卡住可在手机发 `/stop` |
| 手机锁屏收不到通知 | 系统更新或重装后收回了后台权限 | 检查：允许完全后台行为 + 允许自启动 + 忽略电池优化 + 通知开启「锁屏/横幅/亮屏」；进 App「设备管理」点「发送测试通知」一秒自检 |
| 语音转文字慢或失败 | 显卡显存被别的游戏占满 | 不影响 Agent 直接听原声；关掉占显存程序后重发，或看 `server` 日志里的 STT 报错 |
| 想加新表情包 | — | 图片和索引直接放进 `data/config.json` 配置的 `sticker_roots` 目录下即可，实时生效；新开包文件夹也会自动发现 |
| 以后想再接新 AI 好友 | — | 让 AI 先读 `docs/ADAPTER_GUIDE.md`，手机设置页新建好友拿 Token 即可，不用改主服务代码 |

---

## 8. 以后不懂编程，怎么安全地让 AI 帮你改这个项目？

记住这 **4 句万能口诀**，基本永远不会把项目改炸：

1. **先读规矩再干活**：每次新开会话先让它读 `AGENTS.md` → `docs/TASKS.md` → `docs/ARCHITECTURE.md`。
2. **明确要保护的东西**：补一句 *“别删 `data/chat.db`、别把监听地址改成 `0.0.0.0`、改完先在临时库测。”*
3. **一次只改一个小需求**：先说清楚“想要什么效果 + 希望长什么样”，改完让它跑 `unittest`（和前端 `node --check`）给你看全绿结果。
4. **改完记得重启与同步**：后端改动跑 `.\scripts\agentchat.ps1 restart`；改了 `web/` 或 `mobile/` 才需要重打 APK 并 `adb install -r` 覆盖安装。

> 以后想学某一块怎么写的，随便拎一个文件（比如 *"用大白话带我读一遍 `server/ws.py` 是怎么实现 5 轮刹车的"*），本猫猫都能一行一行拆成故事讲给你听喵！
