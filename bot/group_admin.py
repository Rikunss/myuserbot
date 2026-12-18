"""Group and user info commands plus basic admin actions."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from .activity_log import code_value, event_chat_info, log_activity, person_label

logger = logging.getLogger("userbot.group_admin")
MAX_ADMIN_LISTED = 50


def _group_chat_id(event: Any) -> int | None:
    chat_id = getattr(event, "chat_id", None)
    if isinstance(chat_id, int) and chat_id < 0:
        return chat_id
    return None


def _display_name(entity: Any, fallback: str) -> str:
    if entity is None:
        return fallback
    parts = [
        str(getattr(entity, "first_name", None) or "").strip(),
        str(getattr(entity, "last_name", None) or "").strip(),
    ]
    name = " ".join(part for part in parts if part).strip()
    return name or str(getattr(entity, "title", None) or "").strip() or fallback


async def _reply_target(event: Any) -> Any:
    getter = getattr(event, "get_reply_message", None)
    if not callable(getter):
        return None
    try:
        return await getter()
    except Exception:
        return None


async def _resolve_user(event: Any, args: str, ctx: Any) -> tuple[int | None, Any]:
    """Resolve a user from an ID, @username, or the replied-to message."""
    raw = args.strip().split()[0] if args.strip() else ""
    client = getattr(ctx, "client", None)
    lookup = getattr(client, "get_entity", None)
    if raw:
        cleaned = raw.lstrip("@")
        if cleaned.isdigit():
            user_id = int(cleaned)
            entity = None
            if callable(lookup):
                try:
                    entity = await asyncio.wait_for(lookup(user_id), timeout=5)
                except Exception:
                    entity = None
            return user_id, entity
        if raw.startswith("@") or " " not in raw:
            if callable(lookup):
                try:
                    entity = await asyncio.wait_for(lookup(raw), timeout=8)
                except Exception as exc:
                    logger.debug("Could not resolve user %s (%s).", raw, type(exc).__name__)
                    return None, None
                user_id = getattr(entity, "id", None)
                if isinstance(user_id, int):
                    return user_id, entity
        return None, None
    reply = await _reply_target(event)
    if reply is not None:
        sender_id = getattr(reply, "sender_id", None)
        sender = getattr(reply, "sender", None)
        if not isinstance(sender_id, int):
            sender_id = getattr(sender, "id", None)
        if isinstance(sender_id, int):
            return sender_id, sender
    return None, None


async def _admin_status(ctx: Any, chat_id: int, user_id: int) -> str:
    client = getattr(ctx, "client", None)
    getter = getattr(client, "get_permissions", None)
    if not callable(getter):
        return "unknown"
    try:
        permissions = await asyncio.wait_for(getter(chat_id, user_id), timeout=5)
    except Exception:
        return "unknown"
    if getattr(permissions, "is_creator", False):
        return "creator"
    if getattr(permissions, "is_admin", False):
        return "admin"
    return "member"


async def _log(ctx: Any, event: Any, action: str, detail: str, status: str = "berhasil") -> None:
    await log_activity(
        ctx, action=action, chat=await event_chat_info(ctx, event), detail=detail, status=status,
    )


async def _handle_id(event: Any, ctx: Any) -> None:
    from .handlers import safe_edit

    chat_id = getattr(event, "chat_id", None)
    sender_id = getattr(event, "sender_id", None)
    lines = ["**Chat and user IDs**"]
    if isinstance(chat_id, int):
        lines.append(f"• Chat ID: `{chat_id}`")
    if isinstance(sender_id, int):
        lines.append(f"• Your ID: `{sender_id}`")
    message_id = getattr(event, "id", None)
    if isinstance(message_id, int):
        lines.append(f"• Message ID: `{message_id}`")
    reply = await _reply_target(event)
    if reply is not None:
        reply_sender = getattr(reply, "sender_id", None)
        if not isinstance(reply_sender, int):
            reply_sender = getattr(getattr(reply, "sender", None), "id", None)
        if isinstance(reply_sender, int):
            lines.append(f"• Replied user ID: `{reply_sender}`")
        reply_id = getattr(reply, "id", None)
        if isinstance(reply_id, int):
            lines.append(f"• Replied message ID: `{reply_id}`")
    await safe_edit(event, "\n".join(lines))


async def _handle_whois(event: Any, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    user_id, entity = await _resolve_user(event, args, ctx)
    if not isinstance(user_id, int):
        await safe_edit(event, f"Reply to a user's message or use `{ctx.config.cmd_prefix}whois <user_id|@username>`.")
        return
    label = person_label(entity, user_id)
    name = _display_name(entity, "Unknown")
    username = getattr(entity, "username", None) if entity is not None else None
    lines = [
        "**User info**",
        f"• Name: {name}",
        f"• Username: " + (f"@{username}" if username else "-"),
        f"• ID: `{user_id}`",
        f"• Label: {label}",
    ]
    chat_id = _group_chat_id(event)
    if chat_id is not None:
        lines.append(f"• Group status: {await _admin_status(ctx, chat_id, user_id)}")
    await safe_edit(event, "\n".join(lines))


async def _handle_adminlist(event: Any, ctx: Any) -> None:
    from .handlers import safe_edit

    chat_id = _group_chat_id(event)
    if chat_id is None:
        await safe_edit(event, "Use this command in a group.")
        return
    client = getattr(ctx, "client", None)
    getter = getattr(client, "get_participants", None)
    if not callable(getter):
        await safe_edit(event, "Telegram client is unavailable.")
        return
    admin_filter = None
    try:
        from telethon.tl.types import ChannelParticipantsAdmins

        admin_filter = ChannelParticipantsAdmins
    except ImportError:
        admin_filter = None
    participants = None
    if admin_filter is not None:
        try:
            participants = await asyncio.wait_for(getter(chat_id, filter=admin_filter), timeout=20)
        except TypeError:
            participants = None
        except Exception as exc:
            logger.warning("Could not list admins in %s (%s).", chat_id, type(exc).__name__)
            await safe_edit(event, f"Could not list admins ({type(exc).__name__}). Make sure the userbot is an admin.")
            return
    if participants is None:
        try:
            participants = await asyncio.wait_for(getter(chat_id), timeout=20)
        except Exception as exc:
            logger.warning("Could not list admins in %s (%s).", chat_id, type(exc).__name__)
            await safe_edit(event, f"Could not list admins ({type(exc).__name__}). Make sure the userbot is an admin.")
            return
    rows = list(participants or [])
    if admin_filter is None:
        rows = [
            user for user in rows
            if getattr(user, "admin_rights", None)
            or getattr(getattr(user, "participant", None), "admin_rights", None)
        ]
    if not rows:
        await safe_edit(event, "No admins found in this group.")
        return
    lines = [f"**Group admins ({len(rows)})**"]
    for user in rows[:MAX_ADMIN_LISTED]:
        user_id = getattr(user, "id", None)
        if not isinstance(user_id, int):
            continue
        lines.append(f"• {person_label(user, user_id)}")
    if len(rows) > MAX_ADMIN_LISTED:
        lines.append(f"…and {len(rows) - MAX_ADMIN_LISTED} more.")
    await safe_edit(event, "\n".join(lines))


async def _handle_promote_like(event: Any, cmd: str, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    chat_id = _group_chat_id(event)
    if chat_id is None:
        await safe_edit(event, "Use this command in a group.")
        return
    user_id, entity = await _resolve_user(event, args, ctx)
    if not isinstance(user_id, int):
        await safe_edit(event, f"Reply to a user's message or use `{ctx.config.cmd_prefix}{cmd} <user_id|@username>`.")
        return
    if user_id in {ctx.owner_id, ctx.self_id}:
        await safe_edit(event, "That user cannot be changed.")
        return
    label = person_label(entity, user_id)
    promote = cmd == "promote"
    client = getattr(ctx, "client", None)
    edit_admin = getattr(client, "edit_admin", None)
    edit_permissions = getattr(client, "edit_permissions", None)
    ok = False
    error = "Telegram client unavailable"
    try:
        if callable(edit_admin):
            await asyncio.wait_for(edit_admin(chat_id, user_id, is_admin=promote), timeout=15)
            ok = True
        elif callable(edit_permissions):
            await asyncio.wait_for(edit_permissions(chat_id, user_id, is_admin=promote), timeout=15)
            ok = True
    except Exception as exc:
        error = type(exc).__name__
        logger.warning("Could not change admin status for %s in %s (%s).", user_id, chat_id, error)
    if ok:
        done = "promoted to admin" if promote else "demoted from admin"
        text = f"`{label}` {done}."
        status = "berhasil"
    else:
        text = f"Could not {cmd} `{label}` ({error}). Make sure the userbot is an admin."
        status = "gagal"
    await safe_edit(event, text)
    await _log(
        ctx, event,
        "Grup: admin dipromosikan" if promote else "Grup: admin diturunkan",
        f"Pengguna: `{user_id}` · Status: `{status}`", status=status,
    )


async def _handle_pin_like(event: Any, cmd: str, ctx: Any) -> None:
    from .handlers import safe_edit

    chat_id = _group_chat_id(event)
    if chat_id is None:
        await safe_edit(event, "Use this command in a group.")
        return
    reply = await _reply_target(event)
    message_id = getattr(reply, "id", None) if reply is not None else None
    if not isinstance(message_id, int):
        await safe_edit(event, f"Reply to the message you want to {cmd}.")
        return
    client = getattr(ctx, "client", None)
    method = getattr(client, "pin_message" if cmd == "pin" else "unpin_message", None)
    if not callable(method):
        await safe_edit(event, "Telegram client is unavailable.")
        return
    try:
        await asyncio.wait_for(method(chat_id, message_id), timeout=15)
    except Exception as exc:
        logger.warning("Could not %s message %s (%s).", cmd, message_id, type(exc).__name__)
        await safe_edit(event, f"Could not {cmd} the message ({type(exc).__name__}). Make sure the userbot is an admin.")
        return
    done = "pinned" if cmd == "pin" else "unpinned"
    await safe_edit(event, f"Message `{message_id}` {done}.")
    await _log(ctx, event, f"Grup: pesan di-{cmd}", f"ID pesan: `{message_id}`")


async def _handle_lock_like(event: Any, cmd: str, ctx: Any) -> None:
    from .handlers import safe_edit

    chat_id = _group_chat_id(event)
    if chat_id is None:
        await safe_edit(event, "Use this command in a group.")
        return
    client = getattr(ctx, "client", None)
    edit = getattr(client, "edit_permissions", None)
    if not callable(edit):
        await safe_edit(event, "Telegram client is unavailable.")
        return
    lock = cmd == "lock"
    try:
        await asyncio.wait_for(edit(chat_id, None, send_messages=not lock), timeout=15)
    except Exception as exc:
        logger.warning("Could not change group permissions in %s (%s).", chat_id, type(exc).__name__)
        await safe_edit(
            event,
            f"Could not {cmd} the group ({type(exc).__name__}). Make sure the userbot is an admin.",
        )
        return
    await safe_edit(event, "Group locked: members can no longer send messages." if lock else "Group unlocked: members can send messages again.")
    await _log(
        ctx, event,
        "Grup: dikunci" if lock else "Grup: dibuka",
        f"Chat: {code_value(chat_id, 30)}",
    )


async def handle_group_admin_command(event: Any, cmd: str, args: str, ctx: Any) -> None:
    """Handle owner group info and admin commands."""
    if cmd == "id":
        await _handle_id(event, ctx)
    elif cmd == "whois":
        await _handle_whois(event, args, ctx)
    elif cmd == "adminlist":
        await _handle_adminlist(event, ctx)
    elif cmd in {"promote", "demote"}:
        await _handle_promote_like(event, cmd, args, ctx)
    elif cmd in {"pin", "unpin"}:
        await _handle_pin_like(event, cmd, ctx)
    elif cmd in {"lock", "unlock"}:
        await _handle_lock_like(event, cmd, ctx)
