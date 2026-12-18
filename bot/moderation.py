"""Basic group moderation: purge, ban, kick, mute, warnings, and word blacklist."""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from .activity_log import code_value, event_chat_info, log_activity, person_label
from .autoreply import normalize_word

logger = logging.getLogger("userbot.moderation")
MAX_WARNS = 3
MAX_PURGE = 100
MAX_LISTED = 40
SETUP_SQL = (
    "CREATE TABLE IF NOT EXISTS group_warns ("
    "chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, count INTEGER NOT NULL, "
    "updated_at REAL NOT NULL, PRIMARY KEY(chat_id, user_id))",
    "CREATE TABLE IF NOT EXISTS chat_blacklist ("
    "chat_id INTEGER NOT NULL, word TEXT NOT NULL, created_at REAL NOT NULL, "
    "PRIMARY KEY(chat_id, word))",
)


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(db_path)


def _setup(conn: sqlite3.Connection) -> None:
    for statement in SETUP_SQL:
        conn.execute(statement)


def get_warnings(db_path: Path, chat_id: int, user_id: int) -> int:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                row = conn.execute(
                    "SELECT count FROM group_warns WHERE chat_id = ? AND user_id = ?",
                    (chat_id, user_id),
                ).fetchone()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return 0
    return int(row[0]) if row is not None else 0


def add_warning(db_path: Path, chat_id: int, user_id: int) -> int:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            row = conn.execute(
                "SELECT count FROM group_warns WHERE chat_id = ? AND user_id = ?",
                (chat_id, user_id),
            ).fetchone()
            count = (int(row[0]) if row is not None else 0) + 1
            conn.execute(
                "INSERT INTO group_warns (chat_id, user_id, count, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(chat_id, user_id) DO UPDATE SET count = excluded.count, "
                "updated_at = excluded.updated_at",
                (chat_id, user_id, count, time.time()),
            )
    finally:
        conn.close()
    return count


def reset_warnings(db_path: Path, chat_id: int, user_id: int) -> bool:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            cur = conn.execute(
                "DELETE FROM group_warns WHERE chat_id = ? AND user_id = ?", (chat_id, user_id),
            )
            return cur.rowcount > 0
    finally:
        conn.close()


def add_blacklist_word(db_path: Path, chat_id: int, word: str) -> bool:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            cur = conn.execute(
                "INSERT OR IGNORE INTO chat_blacklist (chat_id, word, created_at) VALUES (?, ?, ?)",
                (chat_id, word, time.time()),
            )
            return cur.rowcount > 0
    finally:
        conn.close()


def remove_blacklist_word(db_path: Path, chat_id: int, word: str) -> bool:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            cur = conn.execute(
                "DELETE FROM chat_blacklist WHERE chat_id = ? AND word = ?", (chat_id, word),
            )
            return cur.rowcount > 0
    finally:
        conn.close()


def list_blacklist(db_path: Path, chat_id: int) -> list[str]:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                rows = conn.execute(
                    "SELECT word FROM chat_blacklist WHERE chat_id = ? ORDER BY word ASC",
                    (chat_id,),
                ).fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return []
    return [str(row[0]) for row in rows]


async def _label_for(ctx: Any, event: Any, user_id: int) -> str:
    sender = getattr(event, "sender", None)
    if sender is not None and getattr(sender, "id", None) == user_id:
        return person_label(sender, user_id)
    getter = getattr(event, "get_reply_message", None)
    if callable(getter):
        try:
            reply = await getter()
        except Exception:
            reply = None
        reply_sender = getattr(reply, "sender", None)
        if reply_sender is not None and getattr(reply_sender, "id", None) == user_id:
            return person_label(reply_sender, user_id)
    client = getattr(ctx, "client", None)
    lookup = getattr(client, "get_entity", None)
    if callable(lookup):
        try:
            entity = await asyncio.wait_for(lookup(user_id), timeout=3)
            if entity is not None:
                return person_label(entity, user_id)
        except Exception:
            pass
    return f"ID {user_id}"


def _group_chat_id(event: Any) -> int | None:
    chat_id = getattr(event, "chat_id", None)
    if isinstance(chat_id, int) and chat_id < 0:
        return chat_id
    return None


async def _target_and_reason(event: Any, ctx: Any, args: str) -> tuple[int | None, str]:
    text = args.strip()
    first, _, rest = text.partition(" ")
    first, rest = first.strip(), rest.strip()
    reply = None
    getter = getattr(event, "get_reply_message", None)
    if callable(getter):
        try:
            reply = await getter()
        except Exception:
            reply = None
    user_id: Any = None
    reason = rest
    if first.isdigit():
        user_id = int(first)
    elif reply is not None:
        user_id = getattr(reply, "sender_id", None)
        if not isinstance(user_id, int):
            user_id = getattr(getattr(reply, "sender", None), "id", None)
        reason = text
    if not isinstance(user_id, int) or not 0 < user_id < 2**63:
        return None, reason
    if user_id in {ctx.owner_id, ctx.self_id}:
        return None, reason
    return user_id, reason


async def _edit_permissions(
    ctx: Any, chat_id: int, user_id: int, **permissions: Any,
) -> tuple[bool, str]:
    client = getattr(ctx, "client", None)
    edit = getattr(client, "edit_permissions", None)
    if not callable(edit):
        return False, "Telegram client unavailable"
    try:
        await asyncio.wait_for(edit(chat_id, user_id, **permissions), timeout=15)
        return True, ""
    except Exception as exc:
        logger.warning(
            "Could not change permissions for %s in %s (%s).", user_id, chat_id, type(exc).__name__,
        )
        return False, type(exc).__name__


async def _log_action(
    ctx: Any, event: Any, action: str, user_id: int, label: str, detail: str, status: str = "berhasil",
) -> None:
    chat = await event_chat_info(ctx, event)
    await log_activity(
        ctx,
        action=action,
        user={"id": user_id, "label": label, "role": "Pengguna"},
        chat=chat,
        detail=detail,
        status=status,
    )


async def _handle_purge(event: Any, ctx: Any) -> None:
    from .handlers import safe_edit

    chat_id = _group_chat_id(event)
    if chat_id is None:
        await safe_edit(event, "Use this command in a group.")
        return
    getter = getattr(event, "get_reply_message", None)
    reply = None
    if callable(getter):
        try:
            reply = await getter()
        except Exception:
            reply = None
    reply_id = getattr(reply, "id", None) if reply is not None else None
    command_id = getattr(event, "id", None)
    if not isinstance(reply_id, int) or not isinstance(command_id, int):
        await safe_edit(event, "Reply to the first message you want to purge.")
        return
    if reply_id >= command_id:
        await safe_edit(event, "Reply to a message older than the command.")
        return
    ids = list(range(reply_id, command_id))
    if len(ids) > MAX_PURGE:
        await safe_edit(event, f"Purge is limited to {MAX_PURGE} messages at once.")
        return
    client = getattr(ctx, "client", None)
    delete = getattr(client, "delete_messages", None)
    if not callable(delete):
        await safe_edit(event, "Telegram client is unavailable.")
        return
    try:
        await asyncio.wait_for(delete(chat_id, ids), timeout=20)
    except Exception as exc:
        logger.warning("Could not purge messages in %s (%s).", chat_id, type(exc).__name__)
        await safe_edit(event, f"Could not purge messages ({type(exc).__name__}). Make sure the userbot is an admin.")
        return
    await safe_edit(event, f"Purged `{len(ids)}` messages.")
    await log_activity(
        ctx,
        action="Moderasi: pesan dihapus (purge)",
        chat=await event_chat_info(ctx, event),
        detail=f"Jumlah: `{len(ids)}` · ID pesan: `{reply_id}` sampai `{command_id - 1}`",
        status="berhasil",
    )


async def _handle_ban_like(event: Any, cmd: str, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    chat_id = _group_chat_id(event)
    if chat_id is None:
        await safe_edit(event, "Use this command in a group.")
        return
    user_id, reason = await _target_and_reason(event, ctx, args)
    if user_id is None:
        await safe_edit(event, f"Reply to the user's message or use `{prefix}{cmd} <user_id> [reason]`.")
        return
    label = await _label_for(ctx, event, user_id)
    if cmd == "ban":
        ok, error = await _edit_permissions(ctx, chat_id, user_id, view_messages=False)
        done = "banned"
        action = "Moderasi: pengguna di-ban"
    elif cmd == "unban":
        ok, error = await _edit_permissions(ctx, chat_id, user_id, view_messages=True)
        done = "unbanned"
        action = "Moderasi: pengguna di-unban"
    elif cmd == "kick":
        ok, error = await _edit_permissions(ctx, chat_id, user_id, view_messages=False)
        if ok:
            ok, error = await _edit_permissions(ctx, chat_id, user_id, view_messages=True)
        done = "kicked"
        action = "Moderasi: pengguna di-kick"
    elif cmd == "mute":
        ok, error = await _edit_permissions(ctx, chat_id, user_id, send_messages=False)
        done = "muted"
        action = "Moderasi: pengguna di-mute"
    else:
        ok, error = await _edit_permissions(ctx, chat_id, user_id, send_messages=True)
        done = "unmuted"
        action = "Moderasi: pengguna di-unmute"
    if ok:
        text = f"`{label}` {done}." + (f" Reason: {reason}" if reason else "")
        status = "berhasil"
    else:
        text = f"Could not {cmd} `{label}` ({error}). Make sure the userbot is an admin."
        status = "gagal"
    await safe_edit(event, text)
    await _log_action(
        ctx, event, action, user_id, label,
        (f"Alasan: {code_value(reason, 150)}" if reason else "Tanpa alasan."),
        status=status,
    )


async def _handle_warn(event: Any, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    chat_id = _group_chat_id(event)
    if chat_id is None:
        await safe_edit(event, "Use this command in a group.")
        return
    user_id, reason = await _target_and_reason(event, ctx, args)
    if user_id is None:
        await safe_edit(event, f"Reply to the user's message or use `{prefix}warn <user_id> [reason]`.")
        return
    label = await _label_for(ctx, event, user_id)
    try:
        count = add_warning(ctx.config.db_path, chat_id, user_id)
    except (OSError, sqlite3.Error):
        await safe_edit(event, "Could not save the warning. Check DATA_DIR permissions.")
        return
    reason_text = f" Reason: {reason}" if reason else ""
    if count >= MAX_WARNS:
        ok, error = await _edit_permissions(ctx, chat_id, user_id, view_messages=False)
        if ok:
            try:
                reset_warnings(ctx.config.db_path, chat_id, user_id)
            except (OSError, sqlite3.Error):
                pass
            text = f"`{label}` reached {count}/{MAX_WARNS} warnings and was banned.{reason_text}"
            status = "berhasil"
        else:
            text = (
                f"`{label}` reached {count}/{MAX_WARNS} warnings, "
                f"but the ban failed ({error}).{reason_text}"
            )
            status = "sebagian"
    else:
        text = f"Warned `{label}` ({count}/{MAX_WARNS}).{reason_text}"
        status = "berhasil"
    await safe_edit(event, text)
    await _log_action(
        ctx, event, "Moderasi: pengguna diberi peringatan", user_id, label,
        f"Peringatan: `{count}/{MAX_WARNS}`" + (f" · Alasan: {code_value(reason, 150)}" if reason else ""),
        status=status,
    )


async def _handle_warns(event: Any, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    chat_id = _group_chat_id(event)
    if chat_id is None:
        await safe_edit(event, "Use this command in a group.")
        return
    user_id, _ = await _target_and_reason(event, ctx, args)
    if user_id is None:
        await safe_edit(event, f"Reply to the user's message or use `{ctx.config.cmd_prefix}warns <user_id>`.")
        return
    label = await _label_for(ctx, event, user_id)
    count = get_warnings(ctx.config.db_path, chat_id, user_id)
    await safe_edit(event, f"`{label}` has `{count}/{MAX_WARNS}` warnings in this chat.")


async def _handle_resetwarns(event: Any, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    chat_id = _group_chat_id(event)
    if chat_id is None:
        await safe_edit(event, "Use this command in a group.")
        return
    user_id, _ = await _target_and_reason(event, ctx, args)
    if user_id is None:
        await safe_edit(
            event, f"Reply to the user's message or use `{ctx.config.cmd_prefix}resetwarns <user_id>`.",
        )
        return
    label = await _label_for(ctx, event, user_id)
    try:
        reset = reset_warnings(ctx.config.db_path, chat_id, user_id)
    except (OSError, sqlite3.Error):
        await safe_edit(event, "Could not update warnings. Check DATA_DIR permissions.")
        return
    text = (
        f"Warnings reset for `{label}`." if reset else f"`{label}` has no warnings in this chat."
    )
    await safe_edit(event, text)


async def _handle_blacklist(event: Any, cmd: str, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    chat_id = _group_chat_id(event)
    if chat_id is None:
        await safe_edit(event, "Use this command in a group.")
        return
    db_path = ctx.config.db_path
    if cmd == "listblacklist":
        words = list_blacklist(db_path, chat_id)
        if not words:
            await safe_edit(event, "No blacklisted words in this chat.")
            return
        shown = words[:MAX_LISTED]
        lines = [f"**Blacklisted words ({len(words)})**"]
        lines.extend(f"• `{word}`" for word in shown)
        if len(words) > MAX_LISTED:
            lines.append(f"…and {len(words) - MAX_LISTED} more.")
        await safe_edit(event, "\n".join(lines))
        return
    raw = args.strip().split()[0] if args.strip() else ""
    try:
        word = normalize_word(raw)
    except ValueError as exc:
        await safe_edit(event, str(exc))
        return
    try:
        if cmd == "addblacklist":
            added = add_blacklist_word(db_path, chat_id, word)
            text = f"Added `{word}` to the blacklist." if added else f"`{word}` is already blacklisted."
        else:
            removed = remove_blacklist_word(db_path, chat_id, word)
            text = f"Removed `{word}` from the blacklist." if removed else f"`{word}` was not blacklisted."
    except (OSError, sqlite3.Error):
        await safe_edit(event, "Could not update the blacklist. Check DATA_DIR permissions.")
        return
    await safe_edit(event, text)


async def handle_moderation_command(event: Any, cmd: str, args: str, ctx: Any) -> None:
    """Dispatch owner moderation commands."""
    if cmd == "purge":
        await _handle_purge(event, ctx)
    elif cmd in {"ban", "unban", "kick", "mute", "unmute"}:
        await _handle_ban_like(event, cmd, args, ctx)
    elif cmd == "warn":
        await _handle_warn(event, args, ctx)
    elif cmd == "warns":
        await _handle_warns(event, args, ctx)
    elif cmd == "resetwarns":
        await _handle_resetwarns(event, args, ctx)
    elif cmd in {"addblacklist", "remblacklist", "listblacklist"}:
        await _handle_blacklist(event, cmd, args, ctx)


async def handle_moderation(event: Any, ctx: Any) -> bool:
    """Delete group messages that contain a blacklisted word."""
    chat_id = getattr(event, "chat_id", None)
    text = getattr(event, "raw_text", None)
    if not isinstance(chat_id, int) or chat_id >= 0 or not isinstance(text, str):
        return False
    sender_id = getattr(event, "sender_id", None)
    if sender_id in {ctx.owner_id, ctx.self_id}:
        return False
    sender = getattr(event, "sender", None)
    if getattr(sender, "bot", False):
        return False
    words = list_blacklist(ctx.config.db_path, chat_id)
    if not words:
        return False
    lowered = text.strip().lower()
    if not lowered:
        return False
    for word in words:
        if not re.search(r"(?<!\w)" + re.escape(word) + r"(?!\w)", lowered, re.UNICODE):
            continue
        deleted = False
        delete = getattr(event, "delete", None)
        if callable(delete):
            try:
                await delete()
                deleted = True
            except Exception as exc:
                logger.debug("Could not delete a blacklisted message (%s).", type(exc).__name__)
        label = (
            await _label_for(ctx, event, sender_id) if isinstance(sender_id, int)
            else "Pengguna tidak dikenal"
        )
        chat = await event_chat_info(ctx, event)
        await log_activity(
            ctx,
            action="Moderasi: pesan blacklist dihapus",
            user={"id": sender_id, "label": label, "role": "Pengguna"},
            chat=chat,
            detail=(
                f"Kata terlarang: `{word}` · Pesan "
                f"{'dihapus' if deleted else 'gagal dihapus'}."
            ),
            status="dihapus" if deleted else "gagal",
        )
        return True
    return False
