"""Read-only demo script bot built on `adapters.bot_sdk`.

Commands:
- `/ping` — check bot online status and timestamp
- `/sys`  — show host disk/memory/platform status with an inline "刷新" button
"""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import time
from datetime import datetime
from pathlib import Path

from .bot_sdk import ActionContext, AgentChatBot, CommandContext


def _collect_sys_text() -> str:
    now_str = datetime.now().strftime("%H:%M:%S")
    lines = [
        f"🖥️ 主机状态（{now_str}）",
        f"系统：{platform.system()} {platform.release()}",
    ]
    try:
        import ctypes

        class _MemStatus(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        if platform.system() == "Windows":
            ms = _MemStatus()
            ms.dwLength = ctypes.sizeof(_MemStatus)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                total_gb = ms.ullTotalPhys / (1024 ** 3)
                used_gb = (ms.ullTotalPhys - ms.ullAvailPhys) / (1024 ** 3)
                lines.append(f"内存：{used_gb:.1f} / {total_gb:.1f} GB（{ms.dwMemoryLoad}%）")
    except Exception:
        pass

    try:
        usage = shutil.disk_usage(Path.cwd())
        free_gb = usage.free / (1024 ** 3)
        total_gb = usage.total / (1024 ** 3)
        lines.append(f"磁盘剩余：{free_gb:.1f} / {total_gb:.1f} GB")
    except OSError:
        pass
    return "\n".join(lines)


def build_demo_bot(server_url: str, token: str) -> AgentChatBot:
    bot = AgentChatBot(server_url=server_url, token=token)
    sys_buttons = [{"id": "sys_refresh", "label": "刷新状态", "style": "primary"}]

    @bot.command("help", description="说明怎么维护、增删、编写 Bot")
    async def cmd_help(ctx: CommandContext) -> None:
        await ctx.reply(
            "📘 小窝 Bot 维护说明\n"
            "• 手机端：设备与连接 → Agent 好友位管理 → 新建选「功能 Bot」，或点「管理」改名/停用/重置 Token/删除。\n"
            "• AI 队友（MCP）：可直接调用 list_bots / create_bot / update_bot / delete_bot 管理 role=bot 机器人。\n"
            "• 安全删除：无消息直接移除；有历史消息会停用清 Token 并保留记录。\n"
            "• 群聊省额度：Bot 默认不插嘴也不吵醒 AI；若要做跑团/游戏 Bot，发消息时附带 @成员 或 @全体成员 即可唤醒大家一起玩。\n"
            "• 开发者指南：仓库 docs/BOT_SDK.md 与 adapters/bot_sdk.py。\n"
            "可用命令：/ping、/sys、/help",
            buttons=[
                {"id": "sys_refresh", "label": "看电脑状态", "style": "primary"},
            ],
        )

    @bot.command("ping", description="测测小机器人是否在线")
    async def cmd_ping(ctx: CommandContext) -> None:
        t = datetime.now().strftime("%H:%M:%S")
        await ctx.reply(f"🏓 pong! 在线中（{t}）")

    @bot.command("sys", description="查看电脑内存与磁盘状态（带刷新按钮）")
    async def cmd_sys(ctx: CommandContext) -> None:
        await ctx.reply(_collect_sys_text(), buttons=sys_buttons)

    @bot.on_action("sys_refresh")
    async def act_refresh(ctx: ActionContext) -> None:
        await ctx.edit(_collect_sys_text(), buttons=sys_buttons)

    @bot.on_mention
    async def on_mention(ctx: CommandContext) -> None:
        await ctx.reply(
            "我是只读小窝管家 Bot～试试发 /sys、/ping 或 /help",
            buttons=[{"id": "sys_refresh", "label": "看状态", "style": "primary"}],
        )

    return bot


def main() -> None:
    parser = argparse.ArgumentParser(description="AgentChat read-only system status demo bot")
    parser.add_argument("--server-url", default=os.environ.get("AGENTCHAT_SERVER_URL", "http://127.0.0.1:8780"))
    parser.add_argument("--token", default=os.environ.get("AGENTCHAT_BOT_TOKEN", ""))
    parser.add_argument("--token-file", default=os.environ.get("AGENTCHAT_BOT_TOKEN_FILE", ""))
    args = parser.parse_args()
    token = args.token.strip()
    if not token and args.token_file:
        token = Path(args.token_file).read_text(encoding="utf-8").strip()
    if not token:
        raise SystemExit("--token, --token-file, or AGENTCHAT_BOT_TOKEN is required")
    bot = build_demo_bot(args.server_url, token)
    bot.run()


if __name__ == "__main__":
    main()
