"""Schedule Telegram messages with the .schedule command."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import timedelta
from typing import Any

from .activity_log import code_value, event_chat_info, event_user_info, log_activity
from .storage import format_duration

logger = logging.getLogger("userbot.scheduling")
MAX_SCHEDULE_SECONDS = 365 * 24 * 3600
UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
DURATION_PART = re.compile(r"\s*(\d+)\s*([smhd])", re.I)


def parse_duration(text: str) -> int:
    """Convert '90', '30s', '5m', '1h30m', or '1d' to seconds."""
    raw = text.strip().lower()
    if not raw:
        raise ValueError("empty duration")
    if raw.isdigit():
        seconds = int(raw)
    else:
        position = 0
        total = 0
        for match in DURATION_PART.finditer(raw):
            if match.start() != position:
                raise ValueError("invalid duration")
            total += int(match.group(1)) * UNIT_SECONDS[match.group(2).lower()]
            position = match.end()
        if position != len(raw) or total == 0:
            raise ValueError("invalid duration")
        seconds = total
    if not 1 <= seconds <= MAX_SCHEDULE_SECONDS:
        raise ValueError("duration out of range")
    return seconds


def _reply_text(reply: Any) -> str:
    for attribute in ("raw_text", "message", "text", "caption"):
        value = getattr(reply, attribute, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


async def handle_schedule(event: Any, args: str, ctx: Any) -> None:
    """Handle .schedule <time> <text> or a reply with .schedule <time>."""
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    usage = (
        f"Use `{prefix}schedule <time> <text>` or reply to a message with "
        f"`{prefix}schedule <time>`. Time examples: `30s`, `5m`, `2h`, `1d`."
    )
    raw = args.strip()
    if not raw:
        await safe_edit(event, usage)
        return
    first, _, rest = raw.partition(" ")
    try:
        seconds = parse_duration(first)
    except ValueError:
        await safe_edit(event, usage)
        return
    text = rest.strip()
    if not text:
        getter = getattr(event, "get_reply_message", None)
        reply = None
        if callable(getter):
            try:
                reply = await getter()
            except Exception:
                reply = None
        if reply is None:
            await safe_edit(event, usage)
            return
        text = _reply_text(reply)
        if not text:
            await safe_edit(event, "The replied message has no text or caption to schedule.")
            return

    chat_id = getattr(event, "chat_id", None)
    client = getattr(ctx, "client", None)
    send = getattr(client, "send_message", None)
    if not isinstance(chat_id, int) or not callable(send):
        await safe_edit(event, "Telegram is unavailable.")
        return
    try:
        await asyncio.wait_for(
            send(chat_id, text, schedule=timedelta(seconds=seconds)), timeout=15,
        )
    except Exception as exc:
        logger.warning("Could not schedule a message (%s).", type(exc).__name__)
        await safe_edit(event, f"Could not schedule the message ({type(exc).__name__}).")
        return
    await safe_edit(event, f"Message scheduled in `{format_duration(seconds)}`.")
    user = await event_user_info(ctx, event)
    chat = await event_chat_info(ctx, event)
    await log_activity(
        ctx,
        action="Pesan dijadwalkan",
        user=user,
        chat=chat,
        detail=f"Dalam: `{format_duration(seconds)}` · Teks: {code_value(text, 200)}",
        status="dijadwalkan",
    )
