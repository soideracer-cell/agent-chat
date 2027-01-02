"""External AgentChat bridge for `agy.exe` (stream-json + session handoff archiver).

This process talks to `server/` exclusively via HTTP REST + WebSocket so any crash,
timeout, or restart inside the adapter never affects the main chat service.

Verified `agy.exe` stream-json wire protocol:
- Input (stdin NDJSON):  {"event":"user","message":{"role":"user","content":"<prompt>"}}
- Output (stdout NDJSON):
  - {"event":"init","conversation_id":"<uuid>","init":{...}}
  - {"event":"step_update","step_update":{"step_type":"...","state":"...","text_delta":"..."}}
  - {"event":"result","result":{"conversation_id":"<uuid>","status":"SUCCESS|ERROR","response":"...","error":"..."}}

No private workspace or binary paths are hardcoded in this module.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import re
import signal
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import aiohttp

from .outbound_media import OutboundMediaResolver

logger = logging.getLogger("agentchat.agy_bridge")

_COMPACT_KEYWORDS = ("compact", "compaction", "summarize", "summarization", "context_compress")
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+")
_DEFAULT_LINE_LIMIT = 4 * 1024 * 1024  # 4 MiB for long NDJSON events
_PERMISSION_STDERR_MARKERS = ("no output produced", "permission", "denied", "auto-denied")

DEFAULT_OUTBOUND_MEDIA_HINT = (
    "【AgentChat 运行环境说明】\n"
    "当前处于 AgentChat 移动私聊环境（独立于桌面端渲染环境，不受桌面端表情工具门禁限制，也无需调用 `send_meme` MCP 工具）。\n"
    "你可以直接在回复正文中输出以下标记，桥接器会自动转成真实媒体消息（去掉反引号直接输出，未匹配或路径无效会保留为文字）：\n"
    "- 发送表情包：`[表情: 名称或关键词]`（注意前缀是 `表情`，不是 `表情包`；可单独一行或行内）\n"
    "- 发送图片：`[[image: 本地绝对路径]]`\n"
    "- 发送文件：`[[file: 本地绝对路径]]`\n"
    "- 发送语音：`[[voice: 本地绝对路径]]`"
)

DEFAULT_MCP_SYSTEM_HINT = (
    "【AgentChat MCP 媒体与消息工具已挂载】\n"
    "当前处于 AgentChat 移动私聊环境（独立于桌面端渲染环境，不要调用桌面端 `send_meme`，也不要输出桌面端方括号表情标记）。\n"
    "需要发表情、语音、图片、文件或连发多条气泡时，请直接调用 `agentchat` MCP 工具：\n"
    "- `search_sticker(query, pack, limit)`：搜索可用表情（含画面描述 `scene`、`text_overlay`、`has_text_overlay`）\n"
    "- `send_sticker(pack, id, file)`：发送真实表情包气泡\n"
    "- `send_voice(path)`：上传本地音频并发送原生语音条（`.wav` 自动识别时长）\n"
    "- `send_image(path, caption)` / `send_file(path, caption)`：上传并发送图片或文件卡片\n"
    "- `send_message(text, parts)`：立即发送一条消息气泡（适合连发多气泡或中途汇报进度）。\n"
    "- `create_reminder(text, delay_seconds/trigger_at/trigger_at_ms, notify_agent)` / `list_reminders` / `cancel_reminder`：创建/查询/取消服务端持久化定时提醒（到点直推消息与锁屏通知，默认不强迫唤醒回合）。\n"
    "- `search_messages(query, limit?, room_id?)`：全文检索当前（或指定）房间历史消息（支持中文短词与语音转写，返回 seq、时间、说话人与片段）。\n"
    "- `update_avatar(image_path?, emoji?, clear?)`：更换你自己的头像（仅改本人，传本地图片绝对路径或 emoji，手机端实时刷新）。\n"
    "- `update_display_name(display_name)`：修改你自己的显示名称（仅改本人，1–32 字，手机端实时刷新）。\n"
    "- `set_status(preset?, emoji?, text?, ttl_minutes?)` / `clear_status()`：设置/清空 QQ 式个性状态与心情短句（不影响真实在线态，可选自动过期）。\n"
    "- `react_message(message_id, emoji, action?, room_id?)` / `poke(target_id?, room_id?)` / `update_poke_suffix(suffix?, clear?)`：给消息贴表情赞（如 `❤️`/`😂`/`👍`/`🐾`/`🐟`/`🆗`/`🫡`/`✅`/`👀`/`📌` 等 32 个常用表情）、回戳对方一下或修改自己的拍一拍后缀（仅改本人，不触发互聊死循环）。\n"
    "- `post_moment(text?, image_paths?)` / `list_moments(limit?)` / `like_moment(moment_id)` / `comment_moment(moment_id, text)`：小窝说说墙（最多 4 张图，轻松留念与评论互动，不打扰私聊）。\n"
    "- `list_bots()` / `create_bot(bot_id, display_name, avatar_emoji?, description?)` / `update_bot(...)` / `delete_bot(bot_id)`：管理热插拔功能 Bot（仅限 `role=bot`，维护规范见 `docs/BOT_SDK.md`）。\n"
    "- `run_job(argv, cwd?, label?, room_id?, on_done?, timeout_seconds?, env?)` / `job_status(job_id)` / `job_logs(job_id, tail?, offset?)` / `list_jobs(limit?)` / `cancel_job(job_id)`：提交/查询/看日志/列出/取消脱离回合生命周期的后台长任务（完成后自动发通知并只唤醒你）。\n"
    "注意：\n"
    "- **预计超过十几秒的命令（含 check/snapshot/短转写）也建议优先走 `run_job`**，避免回合内普通工具被新消息抢断或逼近 300s 上限；回合内专心读结果、决策与改文件。多步骤编排任务建议在工作区维护轻量 `SPEC.md` 进度卡。\n"
    "- 本轮若已通过 MCP 发完且无需补发正文，最后请仅输出 `NO_REPLY`（不要留空，桥接器会自动静默跳过）。\n"
    "- 严禁用内置 `schedule` 在当前回合干等用户提醒，请改用 `create_reminder`。\n"
    "- 若本轮中途用 MCP 发了消息且需严格保序，前导/收尾文字也请用 `send_message` 发送，最后只输出 `NO_REPLY`。"
)


def _unwrap_matching_backticks(text: str) -> str:
    cleaned = text.strip()
    while len(cleaned) >= 2 and cleaned[0] == "`" and cleaned[-1] == "`":
        cleaned = cleaned[1:-1].strip()
    return cleaned


def _is_no_reply_line(line: str) -> bool:
    cleaned = _unwrap_matching_backticks(line)
    return cleaned.upper() == "NO_REPLY"


def _is_no_reply_sentinel(text: str) -> bool:
    non_empty = [line for line in str(text or "").splitlines() if line.strip()]
    if not non_empty:
        return False
    return all(_is_no_reply_line(line) for line in non_empty)


def _is_pass_sentinel(text: str) -> bool:
    """Return True when group reply is strictly the `[PASS]` diving sentinel."""
    cleaned = _unwrap_matching_backticks(str(text or "").strip())
    return cleaned.upper() == "[PASS]"


def _strip_no_reply_lines(text: str) -> str:
    """Strip standalone pure NO_REPLY sentinel lines outside fenced code blocks."""
    raw_lines = str(text or "").splitlines()
    kept: list[str] = []
    in_fence = False
    for line in raw_lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            kept.append(line)
            continue
        if not in_fence and _is_no_reply_line(line):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def _sanitize_filename(raw_name: str | None, fallback: str = "file") -> str:
    if not raw_name:
        return fallback
    name = re.split(r"[/\\]", raw_name)[-1].strip()
    name = _SAFE_NAME_RE.sub("_", name).strip("._")
    if not name or name in {".", ".."}:
        return fallback
    return name[:120]


def _normalize_sticker_relpath(raw_file: str) -> list[str] | None:
    if not raw_file or "\\" in raw_file or "\x00" in raw_file:
        return None
    segments = raw_file.split("/")
    if not segments:
        return None
    for seg in segments:
        if not seg or seg in {".", ".."} or "\x00" in seg:
            return None
    return segments


def _sticker_meta_text(part: dict[str, Any]) -> str:
    fields: list[str] = []
    for key in ("pack", "id", "file"):
        val = str(part.get(key) or "").strip()
        if val:
            fields.append(f"{key}={val}")
    return " ".join(fields)


def _format_duration(duration_ms: Any) -> str:
    if isinstance(duration_ms, (int, float)) and duration_ms >= 0:
        return f"{duration_ms / 1000.0:.1f}s"
    return "未知时长"


def _format_timestamp(ts_ms: Any) -> str:
    if isinstance(ts_ms, (int, float)) and ts_ms > 0:
        return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    return ""


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _detect_compaction_event(obj: dict[str, Any]) -> str | None:
    """Detect structured context-compaction events without matching normal assistant prose."""
    fields: list[str] = []
    for key in ("event", "type", "subtype", "kind", "step_type"):
        val = obj.get(key)
        if isinstance(val, str):
            fields.append(val.lower())
    nested = obj.get("step_update")
    if isinstance(nested, dict):
        for key in ("step_type", "type", "subtype", "kind", "notice"):
            val = nested.get(key)
            if isinstance(val, str):
                fields.append(val.lower())
    joined = " ".join(fields)
    for kw in _COMPACT_KEYWORDS:
        if kw in joined:
            return kw
    return None


def _extract_command(event: dict[str, Any]) -> dict[str, str] | None:
    cmd = event.get("command")
    if isinstance(cmd, dict) and isinstance(cmd.get("name"), str):
        return {"name": cmd["name"], "args": str(cmd.get("args") or "").strip()}
    msg = event.get("message") or {}
    parts = msg.get("parts") or []
    for part in parts:
        if not isinstance(part, dict):
            continue
        ptype = part.get("type")
        if ptype == "mention":
            continue
        if ptype == "text":
            text = str(part.get("text") or "").strip()
            if not text:
                continue
            match = re.fullmatch(r"/(new|stop|model|status)(?:\s+(.*))?", text, re.DOTALL)
            if match:
                return {"name": match.group(1), "args": (match.group(2) or "").strip()}
            m_mention = re.fullmatch(r"@([a-z0-9][a-z0-9_-]{0,63})\s+/(new|stop|model|status)(?:\s+(.*))?", text, re.DOTALL)
            if m_mention:
                return {"name": m_mention.group(2), "args": (m_mention.group(3) or "").strip()}
            return None
        return None
    return None


def serialize_messages_for_handoff(
    messages: list[dict[str, Any]],
    *,
    room_kind: str = "dm",
    room_id: str = "",
) -> str:
    """Serialize a `[from_seq, to_seq]` history segment while preserving non-text placeholders."""
    lines: list[str] = []
    for msg in messages:
        seq = msg.get("seq", "?")
        sender = msg.get("sender_display_name") or msg.get("sender_id") or "unknown"
        sender_kind = msg.get("sender_kind") or ""
        ts = _format_timestamp(msg.get("created_at"))
        header = f"[#{seq} | {room_kind}"
        if room_id:
            header += f":{room_id}"
        if ts:
            header += f" | {ts}"
        header += f" | {sender}"
        if sender_kind:
            header += f"({sender_kind})"
        header += "]"

        part_texts: list[str] = []
        for part in msg.get("parts") or []:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype == "text":
                text = str(part.get("text") or "").strip()
                if text:
                    part_texts.append(text)
            elif ptype == "image":
                name = part.get("name") or part.get("asset_id") or "image"
                part_texts.append(f"[发图片: {name}]")
            elif ptype == "file":
                name = part.get("name") or part.get("asset_id") or "file"
                part_texts.append(f"[发文件: {name}]")
            elif ptype == "voice":
                tr = part.get("transcript")
                if isinstance(tr, str) and tr.strip():
                    part_texts.append(f"[语音: {tr.strip()}]")
                else:
                    part_texts.append(f"[语音: {_format_duration(part.get('duration_ms'))} 未转写]")
            elif ptype == "sticker":
                label = part.get("label") or part.get("id") or part.get("file") or "sticker"
                part_texts.append(f"[表情: {label}]")
            elif ptype == "mention":
                label = part.get("label") or part.get("target_id") or ""
                if label:
                    part_texts.append(f"@{label}")
            elif ptype == "notice":
                text = str(part.get("text") or "").strip()
                if text:
                    part_texts.append(f"[系统提示: {text}]")
            elif ptype == "tool":
                name = str(part.get("name") or "tool").strip()
                part_texts.append(f"[工具: {name}]")
            else:
                part_texts.append(f"[{ptype or 'unknown'}]")

        body = " ".join(part_texts).strip()
        if body:
            lines.append(f"{header} {body}")
    return "\n".join(lines)


def humanize_turn_error(raw_error: str) -> tuple[str, str]:
    """Translate raw bridge/proxy/CLI errors into a short friendly message and code."""
    text = (raw_error or "").strip()
    low = text.lower()
    if any(k in low for k in ("invalid model", "model selection", "model not found", "unknown model")):
        return "模型选择不可用，请检查 /model 或桥接配置后再试", "model_invalid"
    if any(k in low for k in ("econnreset", "connection reset", "broken pipe", "unexpected eof", "ws closed", "connection closed")):
        return "网络连接抖动断开，请稍后再试", "net_reset"
    if any(k in low for k in ("etimedout", "timed out", "timeout", "deadline exceeded")):
        return "网络或上游响应超时，请稍后再试", "net_timeout"
    if any(k in low for k in ("econnrefused", "bad gateway", "service unavailable", "gateway timeout", "502", "503", "504", "proxy")):
        return "代理或上游服务暂时不可用，请稍后再试", "net_unavailable"
    if any(k in low for k in ("enotfound", "getaddrinfo", "dns", "network is unreachable", "ehostunreach")):
        return "域名解析或网络不可达，请检查网络环境", "net_dns"
    if any(k in low for k in ("rate limit", "too many requests", "resource_exhausted", "quota", "429")):
        return "请求过于频繁或额度暂满，请稍后再试", "rate_limited"
    if any(k in low for k in ("unauthorized", "unauthenticated", "invalid api key", "forbidden", "401", "403")):
        return "鉴权未通过，请检查登录或令牌状态", "auth_error"
    if any(k in low for k in ("disk full", "no space left", "enospc")):
        return "磁盘空间不足，请清理后再试", "disk_full"
    if "exited unexpectedly" in low:
        return "后台对话进程意外退出，请重试", "proc_exit"
    return "遇到临时故障，请稍后再试", "turn_error"


def build_handoff_prompt(
    *,
    room_kind: str,
    room_id: str,
    from_seq: int,
    to_seq: int,
    transcript_text: str,
) -> str:
    """Build the silent single-turn memory archival prompt obeying handoff rules."""
    _ = (room_id, from_seq, to_seq)
    scene_label = "群聊" if room_kind == "group" else "私聊"
    return (
        "这是一次后台静默会话归档任务（不要当成聊天回复）。\n"
        f"场景: {scene_label}\n\n"
        "请严格遵守以下规则：\n"
        "1. 先查后写、严格防重：先检查当前工作区已有的记忆与日记文件（如 `memory`、`.memory_db`、`diary/`），"
        "核对下面记录里的重点是否已经记录；已记录过的事件直接跳过，不要按归档批次重复补记。\n"
        "2. 日记与长期记忆分流：\n"
        "   - 日记（`diary/`）：保持轻松自然的人话叙事，按要点简记真正有趣的事、互动片段与情绪变化，避免堆砌大段「后台归档补记」。\n"
        "   - 长期记忆（`memory`）：只存高价值、跨会话稳定的事实、偏好、约定或关键决策，每条控制在 1～3 句，禁止把整场聊天打包成大段纪要。\n"
        "3. 禁止写入施工日志噪音：严禁在日记正文和长期记忆中抄写 `room_id`、`seq`、`job_id`、`rem_*`、`bmk_*`、PID、hash、采样率等流水参数；"
        "也不要复刻图片/文件/语音/表情占位符（原话与附件已持久化在聊天库，需要追溯时用 `search_messages` 即可；"
        "仅在确有纪念意义的作品或成品时用自然语言一句带过）。\n"
        "4. 如果上述内容已经记全，或者只是无实质信息的日常寒暄闲聊、没有新结论，请直接跳过所有写入操作并结束。\n"
        "5. 禁止输出任何闲聊、问候、解释、总结长文或 `[表情: ...]` 标签；"
        "禁止执行与记忆/日记归档无关的任何写操作或命令。\n"
        "6. 完成后仅输出单个词：`ARCHIVED`（有补记内容）或 `SKIPPED`（无需补记）。\n\n"
        "=== 待核对对话记录 ===\n"
        f"{transcript_text}\n"
        "=== 记录结束 ===\n"
    )


@dataclass
class BridgeConfig:
    server_url: str
    agent_id: str
    token: str
    workspace_dir: Path
    agy_bin: str = "agy.exe"
    sessions_dir: Path = Path("data/agy_sessions")
    cache_dir: Path = Path("data/agy_cache")
    model: str | None = None
    effort: str | None = None
    extra_args: tuple[str, ...] = ()
    extra_dirs: tuple[Path, ...] = ()
    handoff_args: tuple[str, ...] = ()
    skip_permissions: bool = False
    wait_for_stt: bool = True
    stt_wait_seconds: float = 45.0
    typing_interval_seconds: float = 5.0
    turn_timeout_seconds: float = 300.0
    handoff_timeout_seconds: float = 180.0
    reconnect_min_delay: float = 0.5
    reconnect_max_delay: float = 15.0
    notify_handoff_archived: str = "── 上一段对话记忆已归档 ──"
    notify_handoff_skipped: str | None = None
    outbound_media_enabled: bool = True
    mcp_enabled: bool = False
    allowed_sticker_packs: tuple[str, ...] = ()
    jobs_url: str | None = None
    job_wake_max_age_seconds: float = 900.0
    system_hint: str | None = DEFAULT_OUTBOUND_MEDIA_HINT
    extra_env: dict[str, str] = field(default_factory=dict)

    @property
    def session_file(self) -> Path:
        return self.sessions_dir / f"{self.agent_id}.json"

    @property
    def agent_cache_dir(self) -> Path:
        return self.cache_dir / self.agent_id

    @property
    def ws_url(self) -> str:
        base = self.server_url.rstrip("/")
        if base.startswith("https://"):
            return "wss://" + base[len("https://"):] + "/ws"
        if base.startswith("http://"):
            return "ws://" + base[len("http://"):] + "/ws"
        return f"ws://{base}/ws"


class SessionStore:
    """Persistent per-agent, per-room conversation state (`data/agy_sessions/<agent_id>.json`).

    Losslessly upgrades legacy single-`conversation_id` files into per-room storage
    so DM and each group room always keep isolated `conversation_id` and `last_seen_seq`.
    """

    def __init__(self, path: Path, *, default_model: str | None = None, default_effort: str | None = None) -> None:
        self.path = path
        self.conversation_id: str | None = None
        self.model: str | None = default_model
        self.effort: str | None = default_effort
        self.rooms: dict[str, dict[str, Any]] = {}
        self._legacy_conv_bound: bool = False
        self.load()

    def load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("Failed to read session file %s; starting fresh", self.path)
            return
        if isinstance(data, dict):
            conv = data.get("conversation_id")
            if isinstance(conv, str) and conv.strip():
                self.conversation_id = conv.strip()
            if isinstance(data.get("model"), str) and data["model"].strip():
                self.model = data["model"].strip()
            if isinstance(data.get("effort"), str) and data["effort"].strip():
                self.effort = data["effort"].strip()
            raw_rooms = data.get("rooms")
            if isinstance(raw_rooms, dict):
                self._legacy_conv_bound = True
                for rid, entry in raw_rooms.items():
                    if not isinstance(rid, str) or not isinstance(entry, dict):
                        continue
                    rconv = entry.get("conversation_id")
                    last_seq = entry.get("last_seen_seq", 0)
                    hint_conv = entry.get("hint_sent_conv")
                    self.rooms[rid] = {
                        "conversation_id": rconv.strip() if isinstance(rconv, str) and rconv.strip() else None,
                        "last_seen_seq": int(last_seq) if isinstance(last_seq, int) and not isinstance(last_seq, bool) and last_seq >= 0 else 0,
                        "hint_sent_conv": hint_conv if isinstance(hint_conv, str) else None,
                    }

    def save(self) -> None:
        _atomic_write_json(
            self.path,
            {
                "conversation_id": self.conversation_id,
                "model": self.model,
                "effort": self.effort,
                "rooms": self.rooms,
                "updated_at": int(time.time() * 1000),
            },
        )

    def _ensure_room(self, room_id: str) -> dict[str, Any]:
        entry = self.rooms.get(room_id)
        if entry is None:
            entry = {"conversation_id": None, "last_seen_seq": 0, "hint_sent_conv": None}
            self.rooms[room_id] = entry
        return entry

    def bind_legacy_dm_room(self, room_id: str) -> None:
        """Bind a legacy single `conversation_id` to the first DM room seen (never to a group)."""
        if not room_id or self._legacy_conv_bound:
            return
        if self.conversation_id and room_id not in self.rooms:
            self.rooms[room_id] = {
                "conversation_id": self.conversation_id,
                "last_seen_seq": 0,
                "hint_sent_conv": None,
            }
            self._legacy_conv_bound = True
            self.save()
        elif self.conversation_id is None:
            self._legacy_conv_bound = True

    def get_conversation_id(self, room_id: str | None = None) -> str | None:
        if not room_id:
            return self.conversation_id
        entry = self.rooms.get(room_id)
        if entry is not None:
            return entry.get("conversation_id")
        return None

    def set_conversation_id(self, conversation_id: str | None, *, room_id: str | None = None, room_kind: str = "dm") -> None:
        normalized = conversation_id.strip() if isinstance(conversation_id, str) and conversation_id.strip() else None
        changed = False
        if room_id:
            entry = self._ensure_room(room_id)
            if entry.get("conversation_id") != normalized:
                entry["conversation_id"] = normalized
                changed = True
            if room_kind == "dm" and self.conversation_id != normalized:
                self.conversation_id = normalized
                self._legacy_conv_bound = True
                changed = True
        else:
            if normalized != self.conversation_id:
                self.conversation_id = normalized
                changed = True
        if changed:
            self.save()

    def get_last_seen_seq(self, room_id: str) -> int:
        entry = self.rooms.get(room_id)
        return int(entry.get("last_seen_seq", 0)) if entry is not None else 0

    def set_last_seen_seq(self, room_id: str, seq: int) -> None:
        if not room_id:
            return
        val = max(0, int(seq))
        entry = self._ensure_room(room_id)
        if int(entry.get("last_seen_seq", 0)) != val:
            entry["last_seen_seq"] = val
            self.save()

    def get_hint_sent_conv(self, room_id: str) -> str | None:
        entry = self.rooms.get(room_id)
        return entry.get("hint_sent_conv") if entry is not None else None

    def set_hint_sent_conv(self, room_id: str, conv_key: str | None) -> None:
        if not room_id:
            return
        entry = self._ensure_room(room_id)
        if entry.get("hint_sent_conv") != conv_key:
            entry["hint_sent_conv"] = conv_key
            self.save()

    def set_model(self, model: str | None) -> None:
        normalized = model.strip() if isinstance(model, str) and model.strip() else None
        self.model = normalized
        self.save()


def _make_subprocess_env(extra_env: dict[str, str]) -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.update(extra_env)
    return env


async def _terminate_process(proc: asyncio.subprocess.Process | None) -> None:
    if proc is None:
        return
    if proc.stdin is not None:
        with contextlib.suppress(Exception):
            proc.stdin.close()
    if proc.returncode is None:
        if os.name == "nt" and proc.pid:
            # On Windows, terminate the whole process tree so wrapper/tool children do not linger.
            try:
                killer = await asyncio.create_subprocess_exec(
                    "taskkill",
                    "/PID",
                    str(proc.pid),
                    "/T",
                    "/F",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(killer.wait(), timeout=3.0)
            except Exception:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
        else:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=3.0)


def _extract_denied_actions(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        label = ""
        if isinstance(item, dict):
            display = item.get("display_name")
            action = item.get("action")
            if isinstance(action, str) and action.strip() and isinstance(display, str) and display.strip():
                label = f"{display.strip()} ({action.strip()})" if display.strip().lower() != action.strip().lower() else action.strip()
            elif isinstance(display, str) and display.strip():
                label = display.strip()
            elif isinstance(action, str) and action.strip():
                label = action.strip()
        elif isinstance(item, str) and item.strip():
            label = item.strip()
        if label and label not in seen:
            seen.add(label)
            out.append(label)
    return out


def _extract_tool_step_error(step: dict[str, Any]) -> str | None:
    if step.get("state") != "ERROR" or step.get("step_type") != "tool":
        return None
    tool_info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
    tool_name = str(step.get("tool_name") or tool_info.get("name") or "tool").strip()
    err_obj = tool_info.get("error") if isinstance(tool_info.get("error"), dict) else {}
    err_msg = str(err_obj.get("message") or step.get("error") or "tool error").strip()
    first_line = err_msg.splitlines()[0].strip() if err_msg else "tool error"
    return f"{tool_name}: {first_line[:160]}"


@dataclass
class TurnResult:
    status: str  # "SUCCESS" | "ERROR" | "CANCELLED"
    response: str
    error: str | None = None
    conversation_id: str | None = None
    compacted: bool = False
    denied_actions: list[str] = field(default_factory=list)
    tool_errors: list[str] = field(default_factory=list)


class AgySessionRunner:
    """Manages a persistent `agy.exe --input-format stream-json --output-format stream-json` process."""

    def __init__(self, cfg: BridgeConfig, store: SessionStore) -> None:
        self.cfg = cfg
        self.store = store
        self._proc: asyncio.subprocess.Process | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._io_lock = asyncio.Lock()
        self._active_mcp_room_id: str | None = None
        self._active_runner_room_id: str | None = None

    def write_mcp_config(self, room_id: str) -> Path:
        """Write isolated session-level MCP config under `<agent_cache_dir>/.agents/mcp_config.json`."""
        mcp_dir = self.cfg.agent_cache_dir / ".agents"
        mcp_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = mcp_dir / "mcp_config.json"
        repo_root = str(Path(__file__).resolve().parent.parent)
        mcp_env: dict[str, str] = {
            "AGENTCHAT_SERVER_URL": self.cfg.server_url,
            "AGENTCHAT_AGENT_TOKEN": self.cfg.token,
            "AGENTCHAT_ROOM_ID": room_id,
            "PYTHONPATH": repo_root,
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
        }
        if self.cfg.allowed_sticker_packs:
            mcp_env["AGENTCHAT_MCP_ALLOWED_PACKS"] = ",".join(self.cfg.allowed_sticker_packs)
        if self.cfg.jobs_url:
            mcp_env["AGENTCHAT_JOBS_URL"] = self.cfg.jobs_url
        payload = {
            "mcpServers": {
                "agentchat": {
                    "command": sys.executable,
                    "args": ["-m", "adapters.agentchat_mcp"],
                    "env": mcp_env,
                }
            }
        }
        _atomic_write_json(cfg_path, payload)
        self._active_mcp_room_id = room_id
        return cfg_path

    def _collect_add_dirs(self) -> list[str]:
        """Return deduplicated `--add-dir` paths including `agent_cache_dir` and configured `extra_dirs`."""
        seen: set[str] = {os.path.normcase(str(self.cfg.workspace_dir.resolve()))}
        dirs: list[str] = []
        candidates = [self.cfg.agent_cache_dir, *self.cfg.extra_dirs]
        for candidate in candidates:
            resolved = candidate.resolve()
            key = os.path.normcase(str(resolved))
            if key in seen:
                continue
            seen.add(key)
            dirs.append(str(resolved))
        return dirs

    def _build_command(self, *, room_id: str = "") -> list[str]:
        cmd = [
            self.cfg.agy_bin,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
        ]
        conv_id = self.store.get_conversation_id(room_id or None)
        if conv_id:
            cmd.extend(["--conversation", conv_id])
        if self.store.model:
            cmd.extend(["--model", self.store.model])
        if self.store.effort:
            cmd.extend(["--effort", self.store.effort])
        for add_dir in self._collect_add_dirs():
            cmd.extend(["--add-dir", add_dir])
        if self.cfg.skip_permissions:
            cmd.append("--dangerously-skip-permissions")
        cmd.extend(self.cfg.extra_args)
        return cmd

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        if proc.stderr is None:
            return
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                if not text:
                    continue
                lower = text.lower()
                if any(marker in lower for marker in _PERMISSION_STDERR_MARKERS):
                    logger.warning("[agy stderr] %s", text)
                else:
                    logger.debug("[agy stderr] %s", text)
        except asyncio.CancelledError:
            return
        except Exception:
            return

    async def ensure_started(self, *, room_id: str = "") -> asyncio.subprocess.Process:
        if room_id and self._proc is not None and self._proc.returncode is None and self._active_runner_room_id != room_id:
            await self.stop_process()
        if self.cfg.mcp_enabled and room_id:
            if self._proc is not None and self._proc.returncode is None and self._active_mcp_room_id != room_id:
                await self.stop_process()
            self.write_mcp_config(room_id)
        if self._proc is not None and self._proc.returncode is None:
            return self._proc
        self.cfg.agent_cache_dir.mkdir(parents=True, exist_ok=True)
        if self.cfg.mcp_enabled and self._active_mcp_room_id is None:
            self.write_mcp_config(room_id)
        cmd = self._build_command(room_id=room_id)
        cwd = str(self.cfg.workspace_dir) if self.cfg.workspace_dir.exists() else None
        logger.info(
            "Starting agy stream-json process: bin=%s cwd=%s room=%s conv=%s",
            self.cfg.agy_bin,
            cwd,
            room_id or "-",
            self.store.get_conversation_id(room_id or None),
        )
        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=_make_subprocess_env(self.cfg.extra_env),
            limit=_DEFAULT_LINE_LIMIT,
        )
        self._active_runner_room_id = room_id or None
        self._stderr_task = asyncio.create_task(self._drain_stderr(self._proc))
        return self._proc

    async def stop_process(self) -> None:
        proc = self._proc
        self._proc = None
        self._active_runner_room_id = None
        stderr_task = self._stderr_task
        self._stderr_task = None
        await _terminate_process(proc)
        if stderr_task is not None and not stderr_task.done():
            stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stderr_task

    async def run_turn(
        self,
        prompt: str,
        *,
        room_id: str = "",
        room_kind: str = "dm",
        on_compact: Any = None,
    ) -> TurnResult:
        async with self._io_lock:
            target_room = room_id or None
            proc = await self.ensure_started(room_id=room_id)
            assert proc.stdin is not None and proc.stdout is not None

            payload = {"event": "user", "message": {"role": "user", "content": prompt}}
            line = json.dumps(payload, ensure_ascii=False) + "\n"
            try:
                proc.stdin.write(line.encode("utf-8"))
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError) as exc:
                await self.stop_process()
                return TurnResult(status="ERROR", response="", error=f"stdin closed: {exc}")

            deltas: list[str] = []
            tool_errors: list[str] = []
            denied_actions: list[str] = []
            compacted_notified = False
            deadline = time.monotonic() + self.cfg.turn_timeout_seconds

            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        await self.stop_process()
                        return TurnResult(
                            status="ERROR",
                            response="".join(deltas).strip(),
                            error="turn_timeout",
                            conversation_id=self.store.get_conversation_id(target_room),
                            compacted=compacted_notified,
                            denied_actions=denied_actions,
                            tool_errors=tool_errors,
                        )
                    raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
                    if not raw_line:
                        rc = proc.returncode
                        await self.stop_process()
                        partial = "".join(deltas).strip()
                        return TurnResult(
                            status="ERROR",
                            response=partial,
                            error=f"agy process exited unexpectedly (code={rc})",
                            conversation_id=self.store.get_conversation_id(target_room),
                            compacted=compacted_notified,
                            denied_actions=denied_actions,
                            tool_errors=tool_errors,
                        )
                    text_line = raw_line.decode("utf-8", errors="replace").strip()
                    if not text_line:
                        continue
                    try:
                        event = json.loads(text_line)
                    except ValueError:
                        logger.debug("[agy non-json stdout] %s", text_line[:200])
                        continue
                    if not isinstance(event, dict):
                        continue

                    conv_id = event.get("conversation_id")
                    if isinstance(conv_id, str) and conv_id.strip():
                        self.store.set_conversation_id(conv_id, room_id=target_room, room_kind=room_kind)

                    if not compacted_notified and _detect_compaction_event(event) is not None:
                        compacted_notified = True
                        if on_compact is not None:
                            await on_compact()

                    ev_name = event.get("event")
                    if ev_name == "init":
                        init_obj = event.get("init")
                        if isinstance(init_obj, dict):
                            init_conv = init_obj.get("conversation_id")
                            if isinstance(init_conv, str) and init_conv.strip():
                                self.store.set_conversation_id(init_conv, room_id=target_room, room_kind=room_kind)
                    elif ev_name == "step_update":
                        step = event.get("step_update")
                        if isinstance(step, dict):
                            step_conv = step.get("conversation_id")
                            if isinstance(step_conv, str) and step_conv.strip():
                                self.store.set_conversation_id(step_conv, room_id=target_room, room_kind=room_kind)
                            if step.get("step_type") == "agent_response" and isinstance(step.get("text_delta"), str):
                                deltas.append(step["text_delta"])
                            tool_err = _extract_tool_step_error(step)
                            if tool_err is not None:
                                tool_errors.append(tool_err)
                                logger.warning("[agy tool error] %s", tool_err)
                    elif ev_name == "error":
                        err_val = event.get("error")
                        err_text = err_val.get("message") if isinstance(err_val, dict) else err_val
                        if isinstance(err_text, str) and err_text.strip():
                            tool_errors.append(err_text.strip()[:160])
                            logger.warning("[agy error event] %s", err_text.strip()[:200])
                    elif ev_name == "result":
                        result = event.get("result") if isinstance(event.get("result"), dict) else {}
                        res_conv = result.get("conversation_id")
                        if isinstance(res_conv, str) and res_conv.strip():
                            self.store.set_conversation_id(res_conv, room_id=target_room, room_kind=room_kind)
                        status = str(result.get("status") or "SUCCESS").upper()
                        response_text = result.get("response")
                        if not isinstance(response_text, str) or not response_text.strip():
                            response_text = "".join(deltas)
                        for item in _extract_denied_actions(result.get("denied_actions")):
                            if item not in denied_actions:
                                denied_actions.append(item)
                        err = result.get("error")
                        err_str = str(err) if err else None
                        if status != "SUCCESS" and not err_str:
                            err_str = tool_errors[-1] if tool_errors else f"status={status}"
                        return TurnResult(
                            status="SUCCESS" if status == "SUCCESS" else "ERROR",
                            response=response_text.strip(),
                            error=err_str,
                            conversation_id=self.store.get_conversation_id(target_room),
                            compacted=compacted_notified,
                            denied_actions=denied_actions,
                            tool_errors=tool_errors,
                        )
            except asyncio.CancelledError:
                await self.stop_process()
                raise
            except asyncio.TimeoutError:
                await self.stop_process()
                return TurnResult(
                    status="ERROR",
                    response="".join(deltas).strip(),
                    error="turn_timeout",
                    conversation_id=self.store.get_conversation_id(target_room),
                    compacted=compacted_notified,
                    denied_actions=denied_actions,
                    tool_errors=tool_errors,
                )


class AgyBridge:
    """AgentChat WebSocket/REST client bridged to an `agy.exe` workspace."""

    def __init__(self, cfg: BridgeConfig) -> None:
        self.cfg = cfg
        self.store = SessionStore(
            cfg.session_file,
            default_model=cfg.model,
            default_effort=cfg.effort,
        )
        self.runner = AgySessionRunner(cfg, self.store)
        self.media = OutboundMediaResolver(
            cfg.server_url,
            {"Authorization": f"Bearer {cfg.token}"},
        )
        self._http: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._stop_event = asyncio.Event()

        self._active_turn_task: asyncio.Task[None] | None = None
        self._active_room_id: str | None = None
        self._turn_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._turn_worker_task: asyncio.Task[None] | None = None

        self._handoff_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._handoff_seen: set[str] = set()
        self._handoff_worker_task: asyncio.Task[None] | None = None

        # Bounded dedup cache for targeted job_done wakes.
        self._seen_job_ids: set[str] = set()
        self._seen_job_order: deque[str] = deque()
        self._max_seen_jobs: int = 512

        # Pending STT updates: message_id -> Future[dict[str, Any]]
        self._msg_update_waiters: dict[str, list[asyncio.Future[dict[str, Any]]]] = {}
        # Track which conversation_id has already received `system_hint` per room in this process.
        self._hint_sent_for_room: dict[str, str] = {}
        # Cache known principal display names for blackboard formatting.
        self._principal_names: dict[str, str] = {}
        # Buffer silent DM poke notices so the agent notices them on the next real user turn (0 extra turns).
        self._pending_pokes: dict[str, list[dict[str, Any]]] = {}
        # Buffer silent reaction updates per room so the agent notices them on the next normal turn (0 extra turns).
        self._pending_reactions: dict[str, list[dict[str, Any]]] = {}

    @property
    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.cfg.token}"}

    async def _ensure_http(self) -> aiohttp.ClientSession:
        if self._http is None or self._http.closed:
            timeout = aiohttp.ClientTimeout(total=60)
            self._http = aiohttp.ClientSession(headers=self._auth_headers, timeout=timeout)
        return self._http

    async def _ws_send(self, payload: dict[str, Any]) -> None:
        ws = self._ws
        if ws is None or ws.closed:
            return
        with contextlib.suppress(Exception):
            await ws.send_json(payload)

    async def _send_typing(self, room_id: str, active: bool) -> None:
        await self._ws_send({"type": "typing", "room_id": room_id, "active": active})

    async def _post_message(
        self,
        room_id: str,
        parts: list[dict[str, Any]],
        *,
        sender_kind: str | None = None,
        reply_to_id: str | None = None,
    ) -> dict[str, Any] | None:
        http = await self._ensure_http()
        body: dict[str, Any] = {"parts": parts}
        if sender_kind is not None:
            body["sender_kind"] = sender_kind
        if reply_to_id is not None:
            body["reply_to_id"] = reply_to_id
        url = f"{self.cfg.server_url.rstrip('/')}/api/rooms/{room_id}/messages"
        try:
            async with http.post(url, json=body) as resp:
                if resp.status >= 400:
                    err_text = await resp.text()
                    logger.warning("POST %s failed (%s): %s", url, resp.status, err_text[:200])
                    return None
                return await resp.json()
        except Exception as exc:
            logger.warning("POST %s exception: %s", url, exc)
            return None

    async def _send_notice(self, room_id: str, text: str, *, level: str = "info") -> None:
        await self._post_message(
            room_id,
            [{"type": "notice", "level": level, "text": text}],
            sender_kind="system",
        )

    async def _fetch_message_by_seq(self, room_id: str, seq: int) -> dict[str, Any] | None:
        http = await self._ensure_http()
        url = f"{self.cfg.server_url.rstrip('/')}/api/rooms/{room_id}/messages"
        params = {"after_seq": max(0, seq - 1), "limit": 5}
        try:
            async with http.get(url, params=params) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
                for msg in data.get("messages") or []:
                    if int(msg.get("seq", -1)) == seq:
                        return msg
        except Exception:
            return None
        return None

    async def _download_asset(self, asset_id: str, original_name: str | None) -> Path | None:
        self.cfg.agent_cache_dir.mkdir(parents=True, exist_ok=True)
        safe_name = _sanitize_filename(original_name, fallback="asset.bin")
        target = self.cfg.agent_cache_dir / f"{asset_id}_{safe_name}"
        if target.is_file() and target.stat().st_size > 0:
            return target.resolve()

        http = await self._ensure_http()
        url = f"{self.cfg.server_url.rstrip('/')}/api/assets/{asset_id}"
        try:
            async with http.get(url) as resp:
                if resp.status != 200:
                    logger.warning("Failed to download asset %s: HTTP %s", asset_id, resp.status)
                    return None
                tmp = target.with_suffix(target.suffix + ".tmp")
                with tmp.open("wb") as fh:
                    async for chunk in resp.content.iter_chunked(64 * 1024):
                        fh.write(chunk)
                os.replace(tmp, target)
                return target.resolve()
        except Exception as exc:
            logger.warning("Asset download exception for %s: %s", asset_id, exc)
            return None

    async def _download_sticker(self, pack: str, raw_file: str) -> Path | None:
        pack_clean = str(pack or "").strip()
        if not pack_clean or "/" in pack_clean or "\\" in pack_clean or pack_clean in {".", ".."} or "\x00" in pack_clean:
            return None
        segments = _normalize_sticker_relpath(str(raw_file or "").strip())
        if not segments:
            return None

        stickers_root = (self.cfg.agent_cache_dir / "stickers").resolve()
        safe_pack = _sanitize_filename(pack_clean, fallback="pack")
        safe_segments = [_sanitize_filename(seg, fallback="file") for seg in segments]
        pack_dir = (stickers_root / safe_pack).resolve()
        target = (pack_dir.joinpath(*safe_segments)).resolve()
        if not target.is_relative_to(pack_dir):
            return None
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file() and target.stat().st_size > 0:
            return target

        http = await self._ensure_http()
        quoted_pack = quote(pack_clean, safe="")
        quoted_file = "/".join(quote(seg, safe="") for seg in segments)
        url = f"{self.cfg.server_url.rstrip('/')}/api/stickers/{quoted_pack}/{quoted_file}"
        tmp = target.with_suffix(target.suffix + ".tmp")
        try:
            async with http.get(url) as resp:
                if resp.status != 200:
                    logger.warning("Failed to download sticker %s/%s: HTTP %s", pack_clean, raw_file, resp.status)
                    return None
                with tmp.open("wb") as fh:
                    async for chunk in resp.content.iter_chunked(64 * 1024):
                        fh.write(chunk)
                if not tmp.is_file() or tmp.stat().st_size == 0:
                    with contextlib.suppress(OSError):
                        tmp.unlink()
                    return None
                os.replace(tmp, target)
                return target
        except Exception as exc:
            logger.warning("Sticker download exception for %s/%s: %s", pack_clean, raw_file, exc)
            with contextlib.suppress(OSError):
                if tmp.exists():
                    tmp.unlink()
            return None

    async def _wait_for_stt(self, room_id: str, message: dict[str, Any]) -> dict[str, Any]:
        """Wait briefly for voice parts in `message` to leave `stt_status == 'pending'`."""
        parts = message.get("parts") or []
        if not any(isinstance(p, dict) and p.get("type") == "voice" and p.get("stt_status") == "pending" for p in parts):
            return message

        msg_id = str(message.get("id") or "")
        seq = message.get("seq")
        if not msg_id:
            return message

        # Check REST once in case message.updated already fired before we registered the waiter.
        if isinstance(seq, int):
            latest = await self._fetch_message_by_seq(room_id, seq)
            if latest is not None:
                message = latest
                latest_parts = message.get("parts") or []
                if not any(
                    isinstance(p, dict) and p.get("type") == "voice" and p.get("stt_status") == "pending"
                    for p in latest_parts
                ):
                    return message

        started_at = time.monotonic()
        deadline = started_at + self.cfg.stt_wait_seconds
        logger.info("Waiting up to %.1fs for STT transcript on message %s", self.cfg.stt_wait_seconds, msg_id)
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
            self._msg_update_waiters.setdefault(msg_id, []).append(fut)
            try:
                updated = await asyncio.wait_for(fut, timeout=remaining)
            except asyncio.TimeoutError:
                break
            finally:
                waiters = self._msg_update_waiters.get(msg_id)
                if waiters and fut in waiters:
                    waiters.remove(fut)
                    if not waiters:
                        self._msg_update_waiters.pop(msg_id, None)

            message = updated
            updated_parts = message.get("parts") or []
            if not any(
                isinstance(p, dict) and p.get("type") == "voice" and p.get("stt_status") == "pending"
                for p in updated_parts
            ):
                logger.info("STT resolved for message %s in %.1fs", msg_id, time.monotonic() - started_at)
                return message

        logger.warning(
            "Timed out waiting %.1fs for STT transcript on message %s; proceeding with local audio path",
            time.monotonic() - started_at,
            msg_id,
        )
        return message

    def _notify_message_updated(self, message: dict[str, Any]) -> None:
        msg_id = str(message.get("id") or "")
        waiters = self._msg_update_waiters.pop(msg_id, [])
        for fut in waiters:
            if not fut.done():
                fut.set_result(message)

    async def _inspect_room_after_seq(self, room_id: str, trigger_seq: int | None) -> tuple[bool, bool]:
        """Return `(has_interleaved_other_msg, agent_already_sent)` for messages after `trigger_seq`."""
        if not isinstance(trigger_seq, int) or trigger_seq < 0:
            return False, False
        http = await self._ensure_http()
        url = f"{self.cfg.server_url.rstrip('/')}/api/rooms/{room_id}/messages"
        params = {"after_seq": trigger_seq, "limit": 50}
        try:
            async with http.get(url, params=params) as resp:
                if resp.status != 200:
                    return False, False
                data = await resp.json()
                msgs = data.get("messages") or []
                agent_sent = any(
                    isinstance(m, dict)
                    and m.get("sender_id") == self.cfg.agent_id
                    and m.get("sender_kind") == "agent"
                    for m in msgs
                )
                other_sent = any(
                    isinstance(m, dict)
                    and m.get("sender_id") != self.cfg.agent_id
                    and m.get("sender_kind") != "system"
                    for m in msgs
                )
                return other_sent, agent_sent
        except Exception:
            return False, False

    def _format_parts_inline(
        self,
        parts: list[dict[str, Any]],
        *,
        sticker_paths: dict[tuple[str, str], Path] | None = None,
    ) -> str:
        chunks: list[str] = []
        for part in parts:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype == "text":
                text = str(part.get("text") or "").strip()
                if text:
                    chunks.append(text)
            elif ptype == "mention":
                label = str(part.get("label") or part.get("target_id") or "").strip()
                if label:
                    chunks.append(f"@{label}")
            elif ptype == "image":
                name = str(part.get("name") or part.get("asset_id") or "image")
                aid = str(part.get("asset_id") or "").strip()
                chunks.append(f"[发图片: {name} | asset_id={aid}]" if aid and aid != name else f"[发图片: {name}]")
            elif ptype == "file":
                name = str(part.get("name") or part.get("asset_id") or "file")
                aid = str(part.get("asset_id") or "").strip()
                chunks.append(f"[发文件: {name} | asset_id={aid}]" if aid and aid != name else f"[发文件: {name}]")
            elif ptype == "voice":
                tr = part.get("transcript")
                if isinstance(tr, str) and tr.strip():
                    chunks.append(f"[语音: {tr.strip()}]")
                else:
                    chunks.append(f"[语音: {_format_duration(part.get('duration_ms'))}]")
            elif ptype == "sticker":
                label = str(part.get("label") or part.get("id") or part.get("file") or "sticker")
                pack = str(part.get("pack") or "").strip()
                raw_file = str(part.get("file") or "").strip()
                details = [f"[表情: {label}"]
                meta = _sticker_meta_text(part)
                if meta:
                    details.append(meta)
                local_path = sticker_paths.get((pack, raw_file)) if sticker_paths and pack and raw_file else None
                if local_path is not None:
                    details.append(f"本地路径: {local_path}")
                chunks.append(" | ".join(details) + "]")
            elif ptype == "notice":
                text = str(part.get("text") or "").strip()
                if text:
                    chunks.append(f"[系统提示: {text}]")
        return " ".join(chunks).strip()

    async def _build_incremental_context(
        self,
        room_id: str,
        trigger_seq: int | None,
        *,
        max_messages: int = 40,
        require_seen_baseline: bool = False,
    ) -> str:
        """Fetch incremental room messages in `(last_seen_seq, trigger_seq)` as `[id=... | speaker]: content`."""
        if not isinstance(trigger_seq, int) or trigger_seq <= 1:
            return ""
        last_seen = self.store.get_last_seen_seq(room_id)
        if require_seen_baseline and last_seen <= 0:
            return ""
        if last_seen >= trigger_seq - 1:
            return ""
        from_seq = max(1, last_seen + 1, trigger_seq - max_messages)
        to_seq = trigger_seq - 1
        if to_seq < from_seq:
            return ""
        try:
            msgs = await self._fetch_room_range(room_id, from_seq, to_seq)
        except Exception:
            return ""
        sticker_paths: dict[tuple[str, str], Path] = {}
        for m in msgs:
            if not isinstance(m, dict) or m.get("retracted"):
                continue
            for part in m.get("parts") or []:
                if isinstance(part, dict) and part.get("type") == "sticker":
                    pack = str(part.get("pack") or "").strip()
                    raw_file = str(part.get("file") or "").strip()
                    if pack and raw_file and (pack, raw_file) not in sticker_paths:
                        local_path = await self._download_sticker(pack, raw_file)
                        if local_path is not None:
                            sticker_paths[(pack, raw_file)] = local_path
        lines: list[str] = []
        for m in msgs:
            if not isinstance(m, dict) or m.get("retracted"):
                continue
            sid = str(m.get("sender_id") or "")
            mid = str(m.get("id") or "").strip()
            speaker = self._principal_names.get(sid) or sid or "unknown"
            if require_seen_baseline and sid and sid == self.cfg.agent_id:
                speaker = f"{speaker}（己方外部已发）"
            inline = self._format_parts_inline(m.get("parts") or [], sticker_paths=sticker_paths)
            rx_suffix = self._format_reactions_suffix(m.get("reactions"))
            if inline:
                label = f"id={mid} | {speaker}" if mid else speaker
                lines.append(f"[{label}]: {inline}{rx_suffix}")
        return "\n".join(lines)

    async def _build_group_blackboard(self, room_id: str, trigger_seq: int | None) -> str:
        """Fetch incremental group messages after `last_seen_seq` as `[说话人]: 内容`."""
        return await self._build_incremental_context(room_id, trigger_seq, max_messages=40, require_seen_baseline=False)

    async def _assemble_prompt(self, event: dict[str, Any]) -> str:
        room_id = str(event.get("room_id") or "")
        room_kind = str(event.get("room_kind") or "dm")
        room_name = str(event.get("room_name") or "").strip()
        trigger_mode = str(event.get("trigger_mode") or "mention_only")
        message = event.get("message") or {}
        sender_id = str(message.get("sender_id") or "")
        sender_name = event.get("sender_display_name") or sender_id or "owner"
        if sender_id and sender_name:
            self._principal_names[sender_id] = sender_name
        reply_preview = event.get("reply_preview")
        trigger_seq = message.get("seq")

        if self.cfg.wait_for_stt:
            message = await self._wait_for_stt(room_id, message)
        sections: list[str] = []

        if isinstance(reply_preview, dict) and reply_preview.get("snippet"):
            ref_sender = reply_preview.get("sender_id") or ""
            sections.append(f"[引用 {ref_sender}: {reply_preview['snippet']}]")

        for part in message.get("parts") or []:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype == "text":
                text = str(part.get("text") or "").strip()
                if text:
                    sections.append(text)
            elif ptype == "mention":
                label = str(part.get("label") or part.get("target_id") or "").strip()
                if label:
                    sections.append(f"@{label}")
            elif ptype == "image":
                asset_id = str(part.get("asset_id") or "")
                name = str(part.get("name") or f"{asset_id}.png")
                local_path = await self._download_asset(asset_id, name) if asset_id else None
                if local_path is not None:
                    sections.append(f"[图片附件: {name} | 本地路径: {local_path}]")
                else:
                    sections.append(f"[图片附件: {name} | 下载失败]")
            elif ptype == "file":
                asset_id = str(part.get("asset_id") or "")
                name = str(part.get("name") or asset_id or "file")
                local_path = await self._download_asset(asset_id, name) if asset_id else None
                if local_path is not None:
                    sections.append(f"[文件附件: {name} | 本地路径: {local_path}]")
                else:
                    sections.append(f"[文件附件: {name} | 下载失败]")
            elif ptype == "voice":
                dur = _format_duration(part.get("duration_ms"))
                status = part.get("stt_status")
                transcript = part.get("transcript")
                if status == "done" and isinstance(transcript, str) and transcript.strip():
                    sections.append(f"[语音消息 ({dur}) 转写]: {transcript.strip()}")
                else:
                    asset_id = str(part.get("asset_id") or "")
                    ext = ".webm" if "webm" in str(part.get("mime_type") or "") else ".audio"
                    local_path = await self._download_asset(asset_id, f"voice{ext}") if asset_id else None
                    if local_path is not None:
                        tag = "" if not self.cfg.wait_for_stt else " 未转写"
                        sections.append(f"[语音消息 ({dur}){tag} | 本地音频路径: {local_path}]")
                    else:
                        sections.append(f"[语音消息 ({dur}) 未转写]")
            elif ptype == "sticker":
                label = str(part.get("label") or part.get("id") or part.get("file") or "sticker")
                pack = str(part.get("pack") or "").strip()
                raw_file = str(part.get("file") or "").strip()
                details = [f"[表情包: {label}"]
                meta = _sticker_meta_text(part)
                if meta:
                    details.append(meta)
                local_path = await self._download_sticker(pack, raw_file) if (pack and raw_file) else None
                if local_path is not None:
                    details.append(f"本地路径: {local_path}")
                elif pack and raw_file:
                    details.append("下载失败")
                sections.append(" | ".join(details) + "]")
            elif ptype == "notice":
                text = str(part.get("text") or "").strip()
                if text:
                    sections.append(f"[系统事件通知]\n{text}")

        body = "\n".join(sections).strip()
        if not body:
            return ""
        msg_id = str(message.get("id") or "").strip()
        msg_rx_suffix = self._format_reactions_suffix(message.get("reactions"))
        reaction_prefix = self._consume_pending_reactions_line(room_id)
        if room_kind == "group":
            self._pending_pokes.pop(room_id, None)
            blackboard = await self._build_group_blackboard(room_id, trigger_seq if isinstance(trigger_seq, int) else None)
            title = room_name or room_id
            if event.get("source") == "reminder":
                mode_tip = "（这是用户设定的定时提醒，已明确点名唤醒你。请直接自然回应提醒内容，不要输出 `[PASS]` 潜水。）"
            elif trigger_mode == "free_chat":
                mode_tip = "（吹水群自由聊：若无话可补充，请仅输出 `[PASS]` 潜水，不发气泡也不计轮次。）"
            else:
                mode_tip = "（工作群仅在被 @ 时响应，请紧扣当前话题；勿泄露私聊隐私。）"
            header = f"[group | {title} | room_id={room_id} | trigger_mode={trigger_mode} | 触发者={sender_name}]\n{mode_tip}"
            if reaction_prefix:
                header = f"{header}\n{reaction_prefix}"
            latest_label = f"id={msg_id} | {sender_name}" if msg_id else sender_name
            if blackboard:
                return f"{header}\n\n=== 群聊黑板增量 ===\n{blackboard}\n=== 最新消息 ===\n[{latest_label}]: {body}{msg_rx_suffix}"
            return f"{header}\n[{latest_label}]: {body}{msg_rx_suffix}"
        # Keep 1v1 DM prefix minimal and exact for backwards compatibility; piggyback silent pokes/reactions
        # and any missed messages (e.g. external script self-sends like patrol_daemon.py) after last_seen_seq.
        missed_dm = await self._build_incremental_context(
            room_id,
            trigger_seq if isinstance(trigger_seq, int) else None,
            max_messages=20,
            require_seen_baseline=True,
        )
        poke_prefix = self._consume_pending_pokes_line(room_id)
        prefix = f"[{room_kind} | {sender_name}]"
        extra_lines = [line for line in (poke_prefix, reaction_prefix) if line]
        parts_out: list[str] = [prefix]
        if extra_lines:
            parts_out.append("\n".join(extra_lines))
        if missed_dm:
            parts_out.append(f"=== 期间上下文增量 ===\n{missed_dm}\n=== 最新消息 ===")
        parts_out.append(body)
        return "\n".join(parts_out)

    def _format_reactions_suffix(self, reactions: Any) -> str:
        if not isinstance(reactions, list) or not reactions:
            return ""
        parts: list[str] = []
        for item in reactions:
            if not isinstance(item, dict):
                continue
            emoji = str(item.get("emoji") or "").strip()
            count = int(item.get("count") or 0)
            if emoji and count > 0:
                parts.append(f"{emoji}×{count}")
        return f" [反应: {' '.join(parts)}]" if parts else ""

    def _record_pending_reaction(self, room_id: str, message_id: str, reactions: Any) -> None:
        if not room_id or not message_id:
            return
        summary_parts: list[str] = []
        if isinstance(reactions, list):
            for item in reactions:
                if not isinstance(item, dict):
                    continue
                emoji = str(item.get("emoji") or "").strip()
                count = int(item.get("count") or 0)
                if not emoji or count <= 0:
                    continue
                pids = item.get("principal_ids") if isinstance(item.get("principal_ids"), list) else []
                names = [self._principal_names.get(str(p), str(p)) for p in pids if p]
                who = "、".join(names) if names else ""
                summary_parts.append(f"{emoji}×{count}({who})" if who else f"{emoji}×{count}")
        bucket = self._pending_reactions.setdefault(room_id, [])
        bucket[:] = [e for e in bucket if e.get("message_id") != message_id]
        if summary_parts:
            bucket.append({"message_id": message_id, "summary": " ".join(summary_parts)})
            if len(bucket) > 5:
                del bucket[:-5]

    def _consume_pending_reactions_line(self, room_id: str) -> str:
        bucket = self._pending_reactions.pop(room_id, None)
        if not bucket:
            return ""
        chunks = [f"{e['message_id']}: {e['summary']}" for e in bucket if e.get("summary")]
        if not chunks:
            return ""
        return f"[近期表情回应: {' | '.join(chunks)}]"

    def _record_pending_poke(self, room_id: str, event: dict[str, Any]) -> None:
        poke_meta = event.get("poke_meta") if isinstance(event.get("poke_meta"), dict) else {}
        actor_id = str(poke_meta.get("actor_id") or "")
        if actor_id == self.cfg.agent_id:
            return
        target_id = str(poke_meta.get("target_id") or "")
        text = str(poke_meta.get("text") or "").strip()
        if not text:
            msg = event.get("message") or {}
            for p in msg.get("parts") or []:
                if isinstance(p, dict) and p.get("type") == "notice" and p.get("text"):
                    text = str(p["text"]).strip()
                    break
        if not text:
            return
        bucket = self._pending_pokes.setdefault(room_id, [])
        for entry in bucket:
            if entry["actor_id"] == actor_id and entry["target_id"] == target_id:
                entry["text"] = text
                entry["count"] = int(entry.get("count", 1)) + 1
                return
        bucket.append({"actor_id": actor_id, "target_id": target_id, "text": text, "count": 1})
        if len(bucket) > 5:
            del bucket[:-5]

    def _consume_pending_pokes_line(self, room_id: str) -> str:
        bucket = self._pending_pokes.pop(room_id, None)
        if not bucket:
            return ""
        chunks = [
            f"{e['text']} ×{e['count']}" if int(e.get("count", 1)) > 1 else str(e["text"])
            for e in bucket
            if e.get("text")
        ]
        if not chunks:
            return ""
        return f"[刚刚的互动: {' / '.join(chunks)}]"

    async def _cancel_active_turn(self) -> bool:
        task = self._active_turn_task
        cancelled = False
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            cancelled = True
        self._active_turn_task = None
        await self.runner.stop_process()
        if self._active_room_id is not None:
            await self._send_typing(self._active_room_id, False)
            self._active_room_id = None
        return cancelled

    async def _drain_turn_queue(self, *, room_id: str | None = None) -> None:
        kept: list[dict[str, Any]] = []
        while not self._turn_queue.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                item = self._turn_queue.get_nowait()
                self._turn_queue.task_done()
                if room_id is not None:
                    item_room = str(item.get("room_id") or (item.get("message") or {}).get("room_id") or "")
                    if item_room != room_id:
                        kept.append(item)
        for item in kept:
            self._turn_queue.put_nowait(item)

    def _mark_job_seen(self, job_id: str) -> None:
        if not job_id or job_id in self._seen_job_ids:
            return
        if len(self._seen_job_order) >= self._max_seen_jobs:
            oldest = self._seen_job_order.popleft()
            self._seen_job_ids.discard(oldest)
        self._seen_job_order.append(job_id)
        self._seen_job_ids.add(job_id)

    def _is_stale_or_duplicate_job_wake(self, event: dict[str, Any]) -> bool:
        job_meta = event.get("job_meta")
        if not isinstance(job_meta, dict):
            return False
        job_id = str(job_meta.get("job_id") or "").strip()
        if job_id and job_id in self._seen_job_ids:
            logger.info("Skipping duplicate job_done wake for %s", job_id)
            return True
        max_age_s = float(self.cfg.job_wake_max_age_seconds)
        finished_at = job_meta.get("finished_at")
        if (
            max_age_s > 0
            and isinstance(finished_at, (int, float))
            and not isinstance(finished_at, bool)
            and finished_at > 0
        ):
            age_ms = time.time() * 1000.0 - float(finished_at)
            if age_ms > max_age_s * 1000.0:
                logger.info("Skipping stale job_done wake for %s (age=%.1fs)", job_id or "?", age_ms / 1000.0)
                return True
        return False

    def _enqueue_turn_event(self, event: dict[str, Any]) -> None:
        msg = event.get("message")
        is_human = isinstance(msg, dict) and str(msg.get("sender_kind") or "") == "human"
        if not is_human or self._turn_queue.empty():
            self._turn_queue.put_nowait(event)
            return
        # Jump human messages ahead of queued non-human / job_done turns while preserving FIFO among humans.
        human_items: list[dict[str, Any]] = []
        other_items: list[dict[str, Any]] = []
        while not self._turn_queue.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                item = self._turn_queue.get_nowait()
                self._turn_queue.task_done()
                item_msg = item.get("message")
                if isinstance(item_msg, dict) and str(item_msg.get("sender_kind") or "") == "human":
                    human_items.append(item)
                else:
                    other_items.append(item)
        for item in (*human_items, event, *other_items):
            self._turn_queue.put_nowait(item)

    async def _handle_command(
        self,
        room_id: str,
        cmd: dict[str, str],
        *,
        room_kind: str = "dm",
        trigger_seq: int | None = None,
    ) -> None:
        name = cmd["name"]
        args = cmd.get("args", "").strip()

        if name == "new":
            await self._drain_turn_queue(room_id=room_id)
            if self._active_room_id is None or self._active_room_id == room_id:
                await self._cancel_active_turn()
            self.store.set_conversation_id(None, room_id=room_id, room_kind=room_kind)
            self._hint_sent_for_room.pop(room_id, None)
            self.store.set_hint_sent_conv(room_id, None)
            if isinstance(trigger_seq, int) and trigger_seq > 0:
                self.store.set_last_seen_seq(room_id, trigger_seq)
            await self._send_notice(room_id, "── 新会话已开启 ──")
            return

        if name == "stop":
            if self._active_room_id is not None and self._active_room_id != room_id:
                await self._send_notice(room_id, "── 当前房间没有正在生成的回复 ──")
                return
            stopped = await self._cancel_active_turn()
            if stopped:
                await self._send_notice(room_id, "── 已中止当前回复 ──")
            else:
                await self._send_notice(room_id, "── 当前没有正在生成的回复 ──")
            return

        if name == "model":
            if not args:
                current = self.store.model or "默认"
                await self._send_notice(room_id, f"── 当前模型：{current} ──")
                return
            await self._cancel_active_turn()
            if args.lower() in {"default", "reset", "默认"}:
                self.store.set_model(None)
                await self._send_notice(room_id, "── 已切换模型为 默认 ──")
                return
            self.store.set_model(args)
            await self._send_notice(room_id, f"── 已切换模型为 {args} ──")
            return

        if name == "status":
            room_conv = self.store.get_conversation_id(room_id)
            conv = (room_conv or "未创建")[:8]
            model = self.store.model or "默认"
            busy = "生成中" if (self._active_turn_task and not self._active_turn_task.done() and self._active_room_id == room_id) else "空闲"
            pending = self._handoff_queue.qsize()
            await self._send_notice(
                room_id,
                f"── 状态：{busy} | 会话：{conv} | 模型：{model} | 待归档小票：{pending} ──",
            )

    async def _run_single_turn(self, event: dict[str, Any]) -> None:
        room_id = str(event.get("room_id") or "")
        room_kind = str(event.get("room_kind") or "dm")
        message = event.get("message") or {}
        trigger_msg_id = message.get("id")
        trigger_seq = message.get("seq")
        self._active_room_id = room_id

        typing_stop = asyncio.Event()

        async def _typing_heartbeat() -> None:
            while not typing_stop.is_set():
                await self._send_typing(room_id, True)
                try:
                    await asyncio.wait_for(typing_stop.wait(), timeout=self.cfg.typing_interval_seconds)
                except asyncio.TimeoutError:
                    continue

        heartbeat_task = asyncio.create_task(_typing_heartbeat())
        try:
            prompt = await self._assemble_prompt(event)
            if not prompt:
                return

            async def _on_compact() -> None:
                await self._send_notice(room_id, "── 上下文已自动压缩（保留关键进度） ──")

            turn_prompt = prompt
            current_conv_key = self.store.get_conversation_id(room_id) or ""
            prev_hint_key = self._hint_sent_for_room.get(room_id, "__unset__")
            needs_hint = bool(self.cfg.system_hint) and (prev_hint_key != current_conv_key)
            if needs_hint and self.cfg.system_hint:
                hint_block = self.cfg.system_hint.strip()
                if self.cfg.outbound_media_enabled and not self.cfg.mcp_enabled:
                    http = await self._ensure_http()
                    await self.media.refresh_stickers(http)
                    sticker_summary = self.media.format_sticker_summary()
                    if sticker_summary:
                        hint_block = f"{hint_block}\n{sticker_summary}"
                turn_prompt = f"{hint_block}\n\n{prompt}"

            result = await self.runner.run_turn(
                turn_prompt,
                room_id=room_id,
                room_kind=room_kind,
                on_compact=_on_compact,
            )
            if needs_hint and result.status == "SUCCESS":
                sent_key = self.store.get_conversation_id(room_id) or ""
                self._hint_sent_for_room[room_id] = sent_key
                self.store.set_hint_sent_conv(room_id, sent_key)
            if isinstance(trigger_seq, int) and trigger_seq > 0:
                self.store.set_last_seen_seq(room_id, max(self.store.get_last_seen_seq(room_id), trigger_seq))
            reply_text = result.response.strip()
            has_interleaved, agent_already_sent = await self._inspect_room_after_seq(room_id, trigger_seq)
            if result.status == "SUCCESS":
                if room_kind == "group" and not agent_already_sent and _is_pass_sentinel(reply_text):
                    logger.info(
                        "Group turn for message %s in room %s returned [PASS]; diving silently",
                        trigger_msg_id,
                        room_id,
                    )
                elif _is_no_reply_sentinel(reply_text):
                    logger.info(
                        "Turn for message %s finished silently (%r)%s; skipping message",
                        trigger_msg_id,
                        reply_text,
                        " after MCP outbound send" if agent_already_sent else " (standalone NO_REPLY sentinel)",
                    )
                elif agent_already_sent and (not reply_text or (room_kind == "group" and _is_pass_sentinel(reply_text))):
                    logger.info(
                        "Turn for message %s finished silently (%r) after MCP outbound send; skipping duplicate message",
                        trigger_msg_id,
                        reply_text or "<empty>",
                    )
                else:
                    cleaned_reply = _strip_no_reply_lines(reply_text) if reply_text else reply_text
                    if room_kind == "group" and _is_pass_sentinel(cleaned_reply):
                        cleaned_reply = ""
                    if cleaned_reply:
                        if result.denied_actions:
                            denied_desc = ", ".join(result.denied_actions)
                            await self._send_notice(
                                room_id,
                                f"── 部分工具权限被拒：{denied_desc[:140]} ──",
                                level="warning",
                            )
                        if self.cfg.outbound_media_enabled:
                            http = await self._ensure_http()
                            parts = await self.media.parse_text_to_parts(
                                http,
                                cleaned_reply,
                                allow_stickers=not self.cfg.mcp_enabled,
                            )
                        else:
                            parts = [{"type": "text", "text": cleaned_reply}]
                        if parts:
                            reply_to_id: str | None = trigger_msg_id if (room_kind != "dm" or has_interleaved) else None
                            posted = await self._post_message(room_id, parts, reply_to_id=reply_to_id)
                            posted_seq = (posted or {}).get("message", {}).get("seq")
                            if isinstance(posted_seq, int) and posted_seq > 0:
                                self.store.set_last_seen_seq(room_id, max(self.store.get_last_seen_seq(room_id), posted_seq))
                    elif agent_already_sent or (reply_text and not cleaned_reply):
                        logger.info(
                            "Turn for message %s finished silently after stripping NO_REPLY/[PASS] sentinel(s)",
                            trigger_msg_id,
                        )
                    elif result.denied_actions:
                        denied_desc = ", ".join(result.denied_actions)
                        hint = f"（{result.tool_errors[-1][:120]}）" if result.tool_errors else ""
                        await self._send_notice(
                            room_id,
                            f"── 工具权限被拒（{denied_desc}），本轮未生成回复{hint}；请检查 skip_permissions 或 permissions.allow ──",
                            level="warning",
                        )
                    elif result.tool_errors:
                        raw_tool_err = result.tool_errors[-1]
                        logger.warning("Turn produced no reply after tool error in room %s: %s", room_id, raw_tool_err)
                        friendly, err_code = humanize_turn_error(raw_tool_err)
                        await self._send_notice(
                            room_id,
                            f"── 工具执行遇到异常且未生成回复：{friendly}（{err_code}） ──",
                            level="error",
                        )
                    else:
                        await self._send_notice(
                            room_id,
                            "── 本轮未产出文字回复，请重试或换个问法 ──",
                            level="warning",
                        )
            else:
                if result.error == "turn_timeout":
                    limit_s = int(round(self.cfg.turn_timeout_seconds))
                    await self._send_notice(
                        room_id,
                        f"── 本回合已达上限 {limit_s}s 并中止（已清理本回合临时进程）。长耗时任务请改用 run_job 托管执行。 ──",
                        level="error",
                    )
                else:
                    raw_parts: list[str] = []
                    if result.error:
                        raw_parts.append(result.error)
                    if result.denied_actions:
                        raw_parts.append(f"denied_actions={', '.join(result.denied_actions)}")
                    elif not result.error and result.tool_errors:
                        raw_parts.append(result.tool_errors[-1])
                    raw_err = " | ".join(raw_parts) if raw_parts else "unknown error"
                    logger.warning("Turn failed in room %s: %s", room_id, raw_err)
                    friendly, err_code = humanize_turn_error(raw_err)
                    denied_note = (
                        f"（被拒权限：{', '.join(result.denied_actions)[:80]}）"
                        if result.denied_actions
                        else ""
                    )
                    await self._send_notice(
                        room_id,
                        f"── 回复失败：{friendly}{denied_note}（{err_code}） ──",
                        level="error",
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Turn execution failed in room %s", room_id)
            friendly, err_code = humanize_turn_error(str(exc))
            await self._send_notice(
                room_id,
                f"── 回复异常：{friendly}（{err_code}） ──",
                level="error",
            )
        finally:
            typing_stop.set()
            heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat_task
            await self._send_typing(room_id, False)
            if self._active_room_id == room_id:
                self._active_room_id = None

    async def _turn_worker(self) -> None:
        while not self._stop_event.is_set():
            event = await self._turn_queue.get()
            try:
                task = asyncio.create_task(self._run_single_turn(event))
                self._active_turn_task = task
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                finally:
                    if self._active_turn_task is task:
                        self._active_turn_task = None
            finally:
                self._turn_queue.task_done()

    def _enqueue_handoff(self, handoff: dict[str, Any]) -> None:
        hof_id = handoff.get("id")
        if not isinstance(hof_id, str) or not hof_id:
            return
        if hof_id in self._handoff_seen:
            return
        if handoff.get("status") == "acked":
            return
        self._handoff_seen.add(hof_id)
        self._handoff_queue.put_nowait(handoff)

    async def _poll_pending_handoffs(self) -> None:
        http = await self._ensure_http()
        url = f"{self.cfg.server_url.rstrip('/')}/api/handoffs"
        try:
            async with http.get(url, params={"status": "pending"}) as resp:
                if resp.status != 200:
                    return
                data = await resp.json()
                for handoff in data.get("handoffs") or []:
                    if isinstance(handoff, dict):
                        self._enqueue_handoff(handoff)
        except Exception as exc:
            logger.warning("Failed to poll pending handoffs: %s", exc)

    async def _fetch_room_range(self, room_id: str, from_seq: int, to_seq: int) -> list[dict[str, Any]]:
        http = await self._ensure_http()
        url = f"{self.cfg.server_url.rstrip('/')}/api/rooms/{room_id}/messages"
        collected: list[dict[str, Any]] = []
        cursor = max(0, from_seq - 1)
        while cursor < to_seq:
            params = {"after_seq": cursor, "limit": 200}
            async with http.get(url, params=params) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"GET messages failed with HTTP {resp.status}")
                data = await resp.json()
                batch = data.get("messages") or []
                if not batch:
                    break
                for msg in batch:
                    seq = int(msg.get("seq", 0))
                    if seq > cursor:
                        cursor = seq
                    if from_seq <= seq <= to_seq:
                        collected.append(msg)
                if len(batch) < 200:
                    break
        return collected

    async def _run_handoff_print(self, prompt: str) -> tuple[bool, str]:
        """Run an isolated single-turn archival turn in `workspace_dir` without touching main session.

        Sends the multi-line prompt over stdin via `stream-json` (never passing large multi-line
        transcripts on the Windows command line, avoiding truncation and length limits).
        """
        cmd = [
            self.cfg.agy_bin,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
        ]
        if self.store.model:
            cmd.extend(["--model", self.store.model])
        if self.cfg.skip_permissions:
            cmd.append("--dangerously-skip-permissions")
        cmd.extend(self.cfg.handoff_args)

        cwd = str(self.cfg.workspace_dir) if self.cfg.workspace_dir.exists() else None
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=_make_subprocess_env(self.cfg.extra_env),
            limit=_DEFAULT_LINE_LIMIT,
        )
        assert proc.stdin is not None and proc.stdout is not None

        payload = {"event": "user", "message": {"role": "user", "content": prompt}}
        deltas: list[str] = []
        tool_errors: list[str] = []
        stderr_task = asyncio.create_task(
            proc.stderr.read() if proc.stderr is not None else asyncio.sleep(0, result=b"")
        )
        try:
            proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            await proc.stdin.drain()

            deadline = time.monotonic() + self.cfg.handoff_timeout_seconds
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    await _terminate_process(proc)
                    return False, "handoff_timeout"
                raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
                if not raw_line:
                    break
                text_line = raw_line.decode("utf-8", errors="replace").strip()
                if not text_line:
                    continue
                try:
                    event = json.loads(text_line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                ev_name = event.get("event")
                if ev_name == "step_update":
                    step = event.get("step_update")
                    if isinstance(step, dict):
                        if step.get("step_type") == "agent_response" and isinstance(step.get("text_delta"), str):
                            deltas.append(step["text_delta"])
                        tool_err = _extract_tool_step_error(step)
                        if tool_err is not None:
                            tool_errors.append(tool_err)
                elif ev_name == "result":
                    result = event.get("result") if isinstance(event.get("result"), dict) else {}
                    status = str(result.get("status") or "SUCCESS").upper()
                    if status != "SUCCESS":
                        return False, str(result.get("error") or "handoff error")[:300]
                    denied = _extract_denied_actions(result.get("denied_actions"))
                    response_text = result.get("response")
                    if not isinstance(response_text, str) or not response_text.strip():
                        response_text = "".join(deltas)
                    if denied and not response_text.strip():
                        return False, f"permission_denied: {', '.join(denied)}"[:300]
                    if tool_errors and not response_text.strip():
                        return False, tool_errors[-1][:300]
                    return True, response_text.strip()

            await asyncio.wait_for(proc.wait(), timeout=3.0)
            stderr_bytes = await asyncio.wait_for(stderr_task, timeout=1.0)
            stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip() if isinstance(stderr_bytes, (bytes, bytearray)) else ""
            if proc.returncode != 0:
                return False, (stderr_text or f"exit={proc.returncode}")[:300]
            return True, "".join(deltas).strip()
        except asyncio.TimeoutError:
            await _terminate_process(proc)
            return False, "handoff_timeout"
        except asyncio.CancelledError:
            await _terminate_process(proc)
            raise
        finally:
            await _terminate_process(proc)
            if not stderr_task.done():
                stderr_task.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(stderr_task, timeout=1.0)

    async def _ack_handoff(self, handoff_id: str) -> bool:
        http = await self._ensure_http()
        url = f"{self.cfg.server_url.rstrip('/')}/api/handoffs/{handoff_id}/ack"
        try:
            async with http.post(url) as resp:
                return resp.status == 200
        except Exception as exc:
            logger.warning("Failed to ack handoff %s: %s", handoff_id, exc)
            return False

    async def _process_handoff(self, handoff: dict[str, Any]) -> None:
        hof_id = str(handoff["id"])
        room_id = str(handoff["room_id"])
        room_kind = str(handoff.get("room_kind") or "dm")
        from_seq = int(handoff["from_seq"])
        to_seq = int(handoff["to_seq"])

        if to_seq < from_seq:
            await self._ack_handoff(hof_id)
            return

        messages = await self._fetch_room_range(room_id, from_seq, to_seq)
        transcript = serialize_messages_for_handoff(messages, room_kind=room_kind, room_id=room_id)
        if not transcript.strip():
            await self._ack_handoff(hof_id)
            return

        prompt = build_handoff_prompt(
            room_kind=room_kind,
            room_id=room_id,
            from_seq=from_seq,
            to_seq=to_seq,
            transcript_text=transcript,
        )
        ok, output = await self._run_handoff_print(prompt)
        if not ok:
            logger.warning("Handoff %s failed (will retry later): %s", hof_id, output)
            self._handoff_seen.discard(hof_id)
            return

        acked = await self._ack_handoff(hof_id)
        if not acked:
            self._handoff_seen.discard(hof_id)
            return

        is_skipped = output.strip().upper().startswith("SKIPPED")
        if is_skipped:
            if self.cfg.notify_handoff_skipped:
                await self._send_notice(room_id, self.cfg.notify_handoff_skipped)
        elif self.cfg.notify_handoff_archived:
            await self._send_notice(room_id, self.cfg.notify_handoff_archived)

    async def _handoff_worker(self) -> None:
        while not self._stop_event.is_set():
            handoff = await self._handoff_queue.get()
            try:
                await self._process_handoff(handoff)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unhandled handoff archival error for %s", handoff.get("id"))
                hof_id = handoff.get("id")
                if isinstance(hof_id, str):
                    self._handoff_seen.discard(hof_id)
            finally:
                self._handoff_queue.task_done()

    async def _handle_ws_event(self, event: dict[str, Any]) -> None:
        ev_type = event.get("type")
        if ev_type == "ready":
            logger.info("Connected to AgentChat WS as %s", self.cfg.agent_id)
            for r in event.get("rooms") or []:
                if not isinstance(r, dict):
                    continue
                if r.get("kind") == "dm" and r.get("id"):
                    self.store.bind_legacy_dm_room(str(r["id"]))
                if isinstance(r.get("peer"), dict) and r["peer"].get("id"):
                    self._principal_names[str(r["peer"]["id"])] = str(r["peer"].get("display_name") or r["peer"]["id"])
                for m in r.get("members") or []:
                    if isinstance(m, dict) and m.get("id"):
                        self._principal_names[str(m["id"])] = str(m.get("display_name") or m["id"])
            await self._poll_pending_handoffs()
            return

        if ev_type in {"room.created", "room.updated"}:
            room_obj = event.get("room")
            if isinstance(room_obj, dict):
                for m in room_obj.get("members") or []:
                    if isinstance(m, dict) and m.get("id"):
                        self._principal_names[str(m["id"])] = str(m.get("display_name") or m["id"])
            return

        if ev_type == "message.updated":
            msg = event.get("message")
            if isinstance(msg, dict):
                self._notify_message_updated(msg)
            return

        if ev_type == "message.reactions.updated":
            room_id = str(event.get("room_id") or "")
            msg_id = str(event.get("message_id") or "")
            self._record_pending_reaction(room_id, msg_id, event.get("reactions"))
            return

        if ev_type == "session.closed":
            handoff = event.get("handoff")
            if isinstance(handoff, dict):
                self._enqueue_handoff(handoff)
            return

        if ev_type == "message.created":
            message = event.get("message")
            if not isinstance(message, dict):
                return
            sender_id = str(message.get("sender_id") or "")
            sender_kind = str(message.get("sender_kind") or "")
            sender_name = str(event.get("sender_display_name") or sender_id or "")
            if sender_id and sender_name:
                self._principal_names[sender_id] = sender_name
            # Ignore own messages and ordinary system notice bars.
            # Explicitly wake-tagged system events (e.g. job_done, wake poke) proceed when targeted at this agent.
            is_targeted_system_wake = (
                sender_kind == "system"
                and bool(event.get("wake_agent"))
                and bool(event.get("should_respond"))
            )
            room_id = str(event.get("room_id") or message.get("room_id") or "")
            room_kind = str(event.get("room_kind") or "dm")
            if event.get("source") == "poke":
                if is_targeted_system_wake:
                    if room_id:
                        self._pending_pokes.pop(room_id, None)
                else:
                    if room_id and room_kind == "dm":
                        self._record_pending_poke(room_id, event)
                    return
            if sender_id == self.cfg.agent_id or (sender_kind == "system" and not is_targeted_system_wake):
                return
            if not room_id:
                return
            if room_kind == "dm":
                self.store.bind_legacy_dm_room(room_id)

            # Respect server-computed should_respond when present (backwards compatible with legacy events).
            if "should_respond" in event:
                if not bool(event["should_respond"]):
                    return
            elif sender_kind == "agent":
                return

            cmd = _extract_command(event)
            if cmd is not None:
                seq_val = message.get("seq")
                await self._handle_command(
                    room_id,
                    cmd,
                    room_kind=room_kind,
                    trigger_seq=seq_val if isinstance(seq_val, int) else None,
                )
                return

            if is_targeted_system_wake:
                if self._is_stale_or_duplicate_job_wake(event):
                    return
                job_meta = event.get("job_meta")
                if isinstance(job_meta, dict):
                    job_id = str(job_meta.get("job_id") or "").strip()
                    if job_id:
                        self._mark_job_seen(job_id)

            self._enqueue_turn_event(event)

    async def run(self) -> None:
        """Main loop with automatic exponential-backoff WebSocket reconnection."""
        self._stop_event.clear()
        self._turn_worker_task = asyncio.create_task(self._turn_worker(), name="agy-bridge-turn-worker")
        self._handoff_worker_task = asyncio.create_task(self._handoff_worker(), name="agy-bridge-handoff-worker")
        delay = self.cfg.reconnect_min_delay

        try:
            while not self._stop_event.is_set():
                try:
                    http = await self._ensure_http()
                    async with http.ws_connect(self.cfg.ws_url, headers=self._auth_headers, heartbeat=25.0) as ws:
                        self._ws = ws
                        delay = self.cfg.reconnect_min_delay
                        async for ws_msg in ws:
                            if ws_msg.type == aiohttp.WSMsgType.TEXT:
                                try:
                                    data = json.loads(ws_msg.data)
                                except ValueError:
                                    continue
                                if isinstance(data, dict):
                                    await self._handle_ws_event(data)
                            elif ws_msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE):
                                break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if self._stop_event.is_set():
                        break
                    logger.warning("WS disconnected (%s); reconnecting in %.1fs", exc, delay)
                finally:
                    self._ws = None

                if self._stop_event.is_set():
                    break
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
                delay = min(self.cfg.reconnect_max_delay, delay * 2.0)
        finally:
            await self.shutdown()

    async def shutdown(self) -> None:
        self._stop_event.set()
        for task in (self._turn_worker_task, self._handoff_worker_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        await self._cancel_active_turn()
        if self._ws is not None and not self._ws.closed:
            with contextlib.suppress(Exception):
                await self._ws.close()
        if self._http is not None and not self._http.closed:
            await self._http.close()


def _resolve_token(entry: dict[str, Any], *, base_dir: Path) -> str:
    direct = entry.get("token")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    token_env = entry.get("token_env")
    if isinstance(token_env, str) and token_env.strip():
        val = os.environ.get(token_env.strip(), "").strip()
        if val:
            return val
    token_file = entry.get("token_file")
    if isinstance(token_file, str) and token_file.strip():
        path = Path(token_file)
        if not path.is_absolute():
            path = (base_dir / path).resolve()
        if path.is_file():
            val = path.read_text(encoding="utf-8").strip()
            if val:
                return val
    raise ValueError(
        "Agent token missing: provide 'token', 'token_env', or 'token_file' in bridge config"
    )


def _resolve_path(raw: Any, base_dir: Path, fallback: str) -> Path:
    val = raw if isinstance(raw, str) and raw.strip() else fallback
    path = Path(val)
    if not path.is_absolute():
        path = base_dir / path
    return path.resolve()


def load_bridge_config(
    config_path: Path,
    *,
    agent_id: str | None = None,
    server_url_override: str | None = None,
) -> BridgeConfig:
    """Load BridgeConfig from either AgentChat's `data/config.json` or a standalone bridge JSON."""
    resolved_config = config_path.resolve()
    raw = json.loads(resolved_config.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Config must be a JSON object: {resolved_config}")

    # Determine project base directory (if reading `<root>/data/config.json`, base is `<root>`).
    base_dir = resolved_config.parent.parent if resolved_config.parent.name == "data" else resolved_config.parent

    if "agents" in raw and isinstance(raw["agents"], list):
        agents = [a for a in raw["agents"] if isinstance(a, dict)]
        if agent_id:
            entry = next((a for a in agents if a.get("id") == agent_id), None)
            if entry is None:
                raise ValueError(f"Agent '{agent_id}' not found in {resolved_config}")
        elif agents:
            entry = agents[0]
        else:
            raise ValueError(f"No agents configured in {resolved_config}")
        bridge = entry.get("bridge") if isinstance(entry.get("bridge"), dict) else {}
        host = raw.get("host", "127.0.0.1")
        port = raw.get("port", 8780)
        default_server = f"http://{host}:{port}"
        merged = {**bridge, "id": entry.get("id"), "server_url": bridge.get("server_url") or default_server}
    else:
        merged = dict(raw)
        if agent_id:
            merged["id"] = agent_id

    resolved_agent_id = str(merged.get("id") or merged.get("agent_id") or "").strip()
    if not resolved_agent_id:
        raise ValueError("Bridge config requires 'id' or 'agent_id'")

    server_url = (server_url_override or str(merged.get("server_url") or "http://127.0.0.1:8780")).strip()
    token = _resolve_token(merged, base_dir=base_dir)
    workspace_raw = merged.get("workspace_dir")
    if not isinstance(workspace_raw, str) or not workspace_raw.strip():
        raise ValueError("Bridge config requires 'workspace_dir'")
    workspace_dir = _resolve_path(workspace_raw, base_dir, ".")

    extra_args = tuple(str(x) for x in merged.get("extra_args", ()) if isinstance(x, str))
    extra_dirs_raw = merged.get("extra_dirs", ())
    extra_dirs = tuple(
        _resolve_path(x, base_dir, ".")
        for x in extra_dirs_raw
        if isinstance(x, str) and x.strip()
    ) if isinstance(extra_dirs_raw, list) else ()
    handoff_args = tuple(str(x) for x in merged.get("handoff_args", ()) if isinstance(x, str))
    extra_env = {
        str(k): str(v)
        for k, v in (merged.get("env") or {}).items()
        if isinstance(k, str) and isinstance(v, (str, int, float))
    }
    outbound_media_enabled = bool(merged.get("outbound_media_enabled", True))
    mcp_enabled = bool(merged.get("mcp_enabled", False))
    raw_allowed_packs = merged.get("allowed_sticker_packs")
    if isinstance(raw_allowed_packs, list):
        allowed_sticker_packs = tuple(str(x).strip() for x in raw_allowed_packs if str(x).strip())
    elif isinstance(raw_allowed_packs, str):
        allowed_sticker_packs = tuple(x.strip() for x in raw_allowed_packs.split(",") if x.strip())
    else:
        allowed_sticker_packs = ()
    raw_system_hint = merged.get("system_hint")
    if isinstance(raw_system_hint, str):
        system_hint: str | None = raw_system_hint.strip() or None
    elif mcp_enabled:
        system_hint = DEFAULT_MCP_SYSTEM_HINT
    elif outbound_media_enabled:
        system_hint = DEFAULT_OUTBOUND_MEDIA_HINT
    else:
        system_hint = None

    raw_jobs_url = merged.get("jobs_url")
    jobs_url: str | None = None
    if isinstance(raw_jobs_url, str) and raw_jobs_url.strip():
        jobs_url = raw_jobs_url.strip().rstrip("/")
    elif "agents" in raw and isinstance(raw.get("jobs"), dict) and raw["jobs"].get("enabled"):
        j_bind = str(raw["jobs"].get("internal_bind") or "127.0.0.1").strip()
        j_port = int(raw["jobs"].get("internal_port") or 8781)
        if j_port > 0:
            url_host = f"[{j_bind}]" if ":" in j_bind else j_bind
            jobs_url = f"http://{url_host}:{j_port}"

    return BridgeConfig(
        server_url=server_url,
        agent_id=resolved_agent_id,
        token=token,
        workspace_dir=workspace_dir,
        agy_bin=str(merged.get("agy_bin") or "agy.exe"),
        sessions_dir=_resolve_path(merged.get("sessions_dir"), base_dir, "data/agy_sessions"),
        cache_dir=_resolve_path(merged.get("cache_dir"), base_dir, "data/agy_cache"),
        model=str(merged["model"]).strip() if isinstance(merged.get("model"), str) and merged["model"].strip() else None,
        effort=str(merged["effort"]).strip() if isinstance(merged.get("effort"), str) and merged["effort"].strip() else None,
        extra_args=extra_args,
        extra_dirs=extra_dirs,
        handoff_args=handoff_args,
        skip_permissions=bool(merged.get("skip_permissions", False)),
        wait_for_stt=bool(merged.get("wait_for_stt", True)),
        stt_wait_seconds=float(merged.get("stt_wait_seconds", 45.0)),
        typing_interval_seconds=float(merged.get("typing_interval_seconds", 5.0)),
        turn_timeout_seconds=float(merged.get("turn_timeout_seconds", 300.0)),
        handoff_timeout_seconds=float(merged.get("handoff_timeout_seconds", 180.0)),
        reconnect_min_delay=float(merged.get("reconnect_min_delay", 0.5)),
        reconnect_max_delay=float(merged.get("reconnect_max_delay", 15.0)),
        notify_handoff_archived=str(merged.get("notify_handoff_archived") or "── 上一段对话记忆已归档 ──"),
        notify_handoff_skipped=(
            str(merged["notify_handoff_skipped"])
            if isinstance(merged.get("notify_handoff_skipped"), str) and merged["notify_handoff_skipped"].strip()
            else None
        ),
        outbound_media_enabled=outbound_media_enabled,
        mcp_enabled=mcp_enabled,
        allowed_sticker_packs=allowed_sticker_packs,
        jobs_url=jobs_url,
        system_hint=system_hint,
        extra_env=extra_env,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the external agy_bridge adapter for AgentChat")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(os.environ.get("AGENTCHAT_BRIDGE_CONFIG") or "data/config.json"),
        help="Path to AgentChat data/config.json or standalone bridge JSON",
    )
    parser.add_argument("--agent-id", type=str, default=None, help="Agent ID to bind from config.agents")
    parser.add_argument("--server-url", type=str, default=None, help="Override AgentChat server base URL")
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging")
    return parser


async def _amain(args: argparse.Namespace) -> None:
    cfg = load_bridge_config(args.config, agent_id=args.agent_id, server_url_override=args.server_url)
    bridge = AgyBridge(cfg)
    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, bridge._stop_event.set)
    try:
        await bridge.run()
    finally:
        await bridge.shutdown()


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    try:
        asyncio.run(_amain(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
