"""Zero-heavy-dependency reference AgentChat adapter (aiohttp + stdlib only).

Supports:
- DM and group rooms (`room_kind`, `room_id`, `sender_display_name` three-tag contract)
- Server-computed `should_respond` gating (backwards compatible with legacy DM events)
- `[PASS]` silent diving in group chat (no bubble posted, no hop incremented)
- Optional `--mention-peer <id>` to test dual-bot ping-pong & server-side 5-round hard brake
- `session.closed` handoff ticket fetching & acknowledgement (`/new`)
- Direct HTTP/WS connection bypassing system proxies (`trust_env=False`)

Example usage:
    python -m adapters.echo_bot ^
        --server-url http://127.0.0.1:8780 ^
        --agent-id echo_a ^
        --token aca_xxx ^
        --prefix "[EchoA]" ^
        --mention-peer echo_b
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
from dataclasses import dataclass
from typing import Any

import aiohttp

logger = logging.getLogger("agentchat.echo_bot")


def _parts_to_text(parts: list[dict[str, Any]]) -> str:
    chunks: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        ptype = part.get("type")
        if ptype == "text":
            t = str(part.get("text") or "").strip()
            if t:
                chunks.append(t)
        elif ptype == "mention":
            label = str(part.get("label") or part.get("target_id") or "").strip()
            if label:
                chunks.append(f"@{label}")
        elif ptype == "image":
            chunks.append(f"[图片: {part.get('name') or part.get('asset_id')}]")
        elif ptype == "file":
            chunks.append(f"[文件: {part.get('name') or part.get('asset_id')}]")
        elif ptype == "voice":
            tr = part.get("transcript")
            chunks.append(f"[语音: {tr}]" if tr else "[语音]")
        elif ptype == "sticker":
            chunks.append(f"[表情: {part.get('label') or part.get('id')}]")
        elif ptype == "notice":
            t = str(part.get("text") or "").strip()
            if t:
                chunks.append(t)
    return " ".join(chunks).strip()


def _extract_command(event: dict[str, Any]) -> dict[str, str] | None:
    cmd = event.get("command")
    if isinstance(cmd, dict) and isinstance(cmd.get("name"), str):
        return {"name": cmd["name"], "args": str(cmd.get("args") or "").strip()}
    msg = event.get("message") or {}
    for part in msg.get("parts") or []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "mention":
            continue
        if part.get("type") == "text":
            text = str(part.get("text") or "").strip()
            m = re.fullmatch(r"/(new|stop|model|status)(?:\s+(.*))?", text, re.DOTALL)
            if m:
                return {"name": m.group(1), "args": (m.group(2) or "").strip()}
            return None
        return None
    return None


@dataclass
class EchoBotConfig:
    server_url: str
    token: str
    agent_id: str = ""
    prefix: str = "[Echo]"
    pass_pattern: str = r"\[PASS\]|潜水|skip"
    reply_delay: float = 0.05
    mention_peer: str | None = None
    mention_peer_label: str | None = None
    reconnect_min_delay: float = 0.5
    reconnect_max_delay: float = 10.0

    @property
    def ws_url(self) -> str:
        base = self.server_url.rstrip("/")
        if base.startswith("https://"):
            return "wss://" + base[len("https://"):] + "/ws"
        if base.startswith("http://"):
            return "ws://" + base[len("http://"):] + "/ws"
        return f"ws://{base}/ws"


class EchoBot:
    """Minimal reference AgentChat bot implementing DM, group, [PASS], and handoff ack."""

    def __init__(self, cfg: EchoBotConfig) -> None:
        self.cfg = cfg
        self._pass_re = re.compile(cfg.pass_pattern, re.IGNORECASE) if cfg.pass_pattern else None
        self._http: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._stop_event = asyncio.Event()
        self.self_id: str = cfg.agent_id
        self.acked_handoffs: list[str] = []
        self.sent_count: int = 0
        self.pass_count: int = 0
        self.room_rounds: dict[str, int] = {}

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.cfg.token}"}

    async def _ensure_http(self) -> aiohttp.ClientSession:
        if self._http is None or self._http.closed:
            # trust_env=False guarantees local/Tailscale traffic bypasses HTTP_PROXY/HTTPS_PROXY.
            timeout = aiohttp.ClientTimeout(total=30)
            self._http = aiohttp.ClientSession(headers=self._headers, timeout=timeout, trust_env=False)
        return self._http

    async def _post_message(self, room_id: str, parts: list[dict[str, Any]], *, sender_kind: str | None = None) -> dict[str, Any] | None:
        http = await self._ensure_http()
        body: dict[str, Any] = {"parts": parts}
        if sender_kind is not None:
            body["sender_kind"] = sender_kind
        url = f"{self.cfg.server_url.rstrip('/')}/api/rooms/{room_id}/messages"
        async with http.post(url, json=body) as resp:
            if resp.status >= 400:
                logger.warning("POST %s failed (%s): %s", url, resp.status, (await resp.text())[:200])
                return None
            return await resp.json()

    async def _send_notice(self, room_id: str, text: str) -> None:
        await self._post_message(
            room_id,
            [{"type": "notice", "level": "info", "text": text}],
            sender_kind="system",
        )

    async def _ack_handoff(self, handoff: dict[str, Any]) -> None:
        hof_id = str(handoff.get("id") or "")
        room_id = str(handoff.get("room_id") or "")
        from_seq = int(handoff.get("from_seq") or 0)
        to_seq = int(handoff.get("to_seq") or 0)
        if not hof_id:
            return
        http = await self._ensure_http()
        if room_id and to_seq >= from_seq > 0:
            url = f"{self.cfg.server_url.rstrip('/')}/api/rooms/{room_id}/messages"
            with contextlib.suppress(Exception):
                async with http.get(url, params={"after_seq": max(0, from_seq - 1), "limit": 200}) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        count = sum(1 for m in (data.get("messages") or []) if from_seq <= int(m.get("seq", 0)) <= to_seq)
                        logger.info("Handoff %s fetched %d message(s) [%d..%d] in %s", hof_id, count, from_seq, to_seq, room_id)

        ack_url = f"{self.cfg.server_url.rstrip('/')}/api/handoffs/{hof_id}/ack"
        async with http.post(ack_url) as resp:
            if resp.status == 200:
                self.acked_handoffs.append(hof_id)
                logger.info("Acked handoff %s", hof_id)

    async def _poll_pending_handoffs(self) -> None:
        http = await self._ensure_http()
        url = f"{self.cfg.server_url.rstrip('/')}/api/handoffs"
        with contextlib.suppress(Exception):
            async with http.get(url, params={"status": "pending"}) as resp:
                if resp.status != 200:
                    return
                data = await resp.json()
                for handoff in data.get("handoffs") or []:
                    if isinstance(handoff, dict):
                        await self._ack_handoff(handoff)

    async def _handle_message(self, event: dict[str, Any]) -> None:
        message = event.get("message")
        if not isinstance(message, dict):
            return
        sender_id = str(message.get("sender_id") or "")
        sender_kind = str(message.get("sender_kind") or "")
        room_id = str(event.get("room_id") or message.get("room_id") or "")
        room_kind = str(event.get("room_kind") or "dm")
        is_targeted_system_wake = (
            sender_kind == "system"
            and bool(event.get("wake_agent"))
            and bool(event.get("should_respond"))
        )
        if not room_id or sender_id == self.self_id or (sender_kind == "system" and not is_targeted_system_wake):
            return

        # Respect server-computed should_respond (fallback to legacy DM rule if absent).
        if "should_respond" in event:
            if not bool(event["should_respond"]):
                return
        elif sender_kind == "agent":
            return

        cmd = _extract_command(event)
        if cmd is not None:
            if cmd["name"] == "new":
                self.room_rounds[room_id] = 0
                await self._send_notice(room_id, f"── {self.cfg.prefix} 会话已重置 ──")
            elif cmd["name"] == "stop":
                await self._send_notice(room_id, f"── {self.cfg.prefix} 已中止当前回复 ──")
            elif cmd["name"] == "status":
                await self._send_notice(
                    room_id,
                    f"── {self.cfg.prefix} 在线 | 已回复={self.sent_count} | 潜水={self.pass_count} | 房间轮数={self.room_rounds.get(room_id, 0)} ──",
                )
            return

        text = _parts_to_text(message.get("parts") or [])
        if not text:
            return

        # [PASS] silent dive rule for group chats: do NOT post bubble, do NOT increment hop_count.
        if room_kind == "group" and self._pass_re is not None and self._pass_re.search(text):
            self.pass_count += 1
            logger.info("[%s | %s] Decided [PASS] on %r", room_kind, room_id, text[:60])
            return

        if self.cfg.reply_delay > 0:
            await asyncio.sleep(self.cfg.reply_delay)

        round_no = self.room_rounds.get(room_id, 0) + 1
        self.room_rounds[room_id] = round_no

        parts: list[dict[str, Any]] = []
        if room_kind == "group" and self.cfg.mention_peer:
            parts.append(
                {
                    "type": "mention",
                    "target_id": self.cfg.mention_peer,
                    "label": self.cfg.mention_peer_label or self.cfg.mention_peer,
                }
            )
            parts.append({"type": "text", "text": f" {self.cfg.prefix} #{round_no}: {text[:120]}"})
        else:
            parts.append({"type": "text", "text": f"{self.cfg.prefix} ({room_kind}) #{round_no}: {text[:120]}"})

        res = await self._post_message(room_id, parts)
        if res is not None:
            self.sent_count += 1

    async def handle_ws_event(self, event: dict[str, Any]) -> None:
        ev_type = event.get("type")
        if ev_type == "ready":
            principal = event.get("principal") or {}
            if isinstance(principal, dict) and principal.get("id"):
                self.self_id = str(principal["id"])
            logger.info("EchoBot ready as %s (%s)", self.self_id, self.cfg.prefix)
            await self._poll_pending_handoffs()
        elif ev_type == "session.closed":
            handoff = event.get("handoff")
            if isinstance(handoff, dict):
                await self._ack_handoff(handoff)
        elif ev_type == "message.created":
            await self._handle_message(event)

    async def run(self) -> None:
        self._stop_event.clear()
        delay = self.cfg.reconnect_min_delay
        try:
            while not self._stop_event.is_set():
                try:
                    http = await self._ensure_http()
                    async with http.ws_connect(self.cfg.ws_url, headers=self._headers, heartbeat=25.0) as ws:
                        self._ws = ws
                        delay = self.cfg.reconnect_min_delay
                        async for ws_msg in ws:
                            if ws_msg.type == aiohttp.WSMsgType.TEXT:
                                try:
                                    data = json.loads(ws_msg.data)
                                except ValueError:
                                    continue
                                if isinstance(data, dict):
                                    await self.handle_ws_event(data)
                            elif ws_msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE):
                                break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if self._stop_event.is_set():
                        break
                    logger.warning("WS disconnected (%s); retrying in %.1fs", exc, delay)
                finally:
                    self._ws = None

                if self._stop_event.is_set():
                    break
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                delay = min(self.cfg.reconnect_max_delay, delay * 2.0)
        finally:
            await self.shutdown()

    async def shutdown(self) -> None:
        self._stop_event.set()
        if self._ws is not None and not self._ws.closed:
            with contextlib.suppress(Exception):
                await self._ws.close()
        if self._http is not None and not self._http.closed:
            await self._http.close()


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="AgentChat minimal reference echo adapter")
    p.add_argument("--server-url", default=os.environ.get("AGENTCHAT_SERVER_URL", "http://127.0.0.1:8780"))
    p.add_argument("--agent-id", default=os.environ.get("AGENTCHAT_AGENT_ID", ""))
    p.add_argument("--token", default=os.environ.get("AGENTCHAT_AGENT_TOKEN", ""))
    p.add_argument("--token-env", default="")
    p.add_argument("--prefix", default="[Echo]")
    p.add_argument("--pass-pattern", default=r"\[PASS\]|潜水|skip")
    p.add_argument("--reply-delay", type=float, default=0.05)
    p.add_argument("--mention-peer", default=None)
    p.add_argument("--mention-peer-label", default=None)
    p.add_argument("--log-level", default="INFO")
    return p.parse_args()


async def _async_main() -> None:
    args = _parse_args()
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    token = args.token.strip()
    if not token and args.token_env:
        token = os.environ.get(args.token_env, "").strip()
    if not token:
        raise SystemExit("Missing token: pass --token or --token-env or AGENTCHAT_AGENT_TOKEN")

    bot = EchoBot(
        EchoBotConfig(
            server_url=args.server_url,
            token=token,
            agent_id=args.agent_id,
            prefix=args.prefix,
            pass_pattern=args.pass_pattern,
            reply_delay=args.reply_delay,
            mention_peer=args.mention_peer,
            mention_peer_label=args.mention_peer_label,
        )
    )
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, lambda: asyncio.create_task(bot.shutdown()))
    await bot.run()


def main() -> None:
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_async_main())


if __name__ == "__main__":
    main()
