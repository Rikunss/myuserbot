"""PM Permit: approve, warn, or block private messages from unknown users."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from pathlib import Path
from typing import Any

from .activity_log import log_activity, person_label

logger = logging.getLogger("userbot.pmpermit")
SETTINGS_KEY = "pm_permit_enabled"
WARN_COOLDOWN = 600.0
MAX_LISTED = 40
SETUP_SQL = (
    "CREATE TABLE IF NOT EXISTS bot_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS pm_approved ("
    "user_id INTEGER PRIMARY KEY, label TEXT NOT NULL, approved_at REAL NOT NULL)",
    "CREATE TABLE IF NOT EXISTS pm_blocked ("
    "user_id INTEGER PRIMARY KEY, label TEXT NOT NULL, blocked_at REAL NOT NULL)",
)


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(db_path)


def _setup(conn: sqlite3.Connection) -> None:
    for statement in SETUP_SQL:
        conn.execute(statement)


def load_pm_enabled(db_path: Path) -> bool:
    """Return True when PM Permit is enabled."""
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                row = conn.execute(
                    "SELECT value FROM bot_settings WHERE key = ?", (SETTINGS_KEY,),
                ).fetchone()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return False
    return bool(row and row[0] == "1")


def save_pm_enabled(db_path: Path, enabled: bool) -> None:
    """Save the PM Permit on/off setting."""
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            conn.execute(
                "INSERT INTO bot_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (SETTINGS_KEY, "1" if enabled else "0"),
            )
    finally:
        conn.close()


def _contains(table: str, column: str, db_path: Path, user_id: int) -> bool:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                row = conn.execute(
                    f"SELECT 1 FROM {table} WHERE {column} = ? LIMIT 1", (user_id,),
                ).fetchone()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return False
    return row is not None


def is_approved(db_path: Path, user_id: int) -> bool:
    return _contains("pm_approved", "user_id", db_path, user_id)


def is_blocked(db_path: Path, user_id: int) -> bool:
    return _contains("pm_blocked", "user_id", db_path, user_id)


def _save_user(table: str, column: str, db_path: Path, user_id: int, label: str) -> None:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            conn.execute(
                f"INSERT INTO {table} (user_id, label, {column}) VALUES (?, ?, ?) "
                f"ON CONFLICT(user_id) DO UPDATE SET label = excluded.label, "
                f"{column} = excluded.{column}",
                (user_id, str(label), time.time()),
            )
    finally:
        conn.close()


def approve_user(db_path: Path, user_id: int, label: str) -> None:
    _save_user("pm_approved", "approved_at", db_path, user_id, label)


def block_user(db_path: Path, user_id: int, label: str) -> None:
    _save_user("pm_blocked", "blocked_at", db_path, user_id, label)


def _remove_user(table: str, db_path: Path, user_id: int) -> bool:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            cur = conn.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
            return cur.rowcount > 0
    finally:
        conn.close()


def remove_approved(db_path: Path, user_id: int) -> bool:
    return _remove_user("pm_approved", db_path, user_id)


def remove_blocked(db_path: Path, user_id: int) -> bool:
    return _remove_user("pm_blocked", db_path, user_id)


def list_approved(db_path: Path) -> list[dict[str, Any]]:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                rows = conn.execute(
                    "SELECT user_id, label, approved_at FROM pm_approved "
                    "ORDER BY approved_at DESC, user_id ASC",
                ).fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return []
    return [
        {"id": int(row[0]), "label": str(row[1]), "time": float(row[2])}
        for row in rows
    ]


def _clear_state(ctx: Any, user_id: int) -> None:
    warned = getattr(ctx, "pm_warned", None)
    if isinstance(warned, dict):
        warned.pop(user_id, None)
    pending = getattr(ctx, "pm_pending", None)
    if isinstance(pending, dict):
        pending.pop(user_id, None)


async def _label_for(ctx: Any, event: Any, user_id: int) -> str:
    sender = getattr(event, "sender", None)
    if sender is not None and getattr(sender, "id", None) == user_id:
        return person_label(sender, user_id)
    pending = getattr(ctx, "pm_pending", None)
    if isinstance(pending, dict):
        info = pending.get(user_id)
        if isinstance(info, dict) and info.get("label"):
            return str(info["label"])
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


def _prompt_buttons(user_id: int) -> Any:
    try:
        from telethon import Button
    except ImportError:
        return None
    return [[
        Button.inline("✅ Approve", f"pmpermit:approve:{user_id}"),
        Button.inline("⛔ Block", f"pmpermit:block:{user_id}"),
    ]]


async def _prompt_owner(ctx: Any, user_id: int, label: str) -> bool:
    """Send the approve/block prompt with companion-bot buttons. Return True if buttons were sent."""
    prefix = ctx.config.cmd_prefix
    text = (
        "**PM Permit**\n"
        f"👤 `{label}`\n"
        f"💬 Chat ID: `{user_id}`\n\n"
        "Approve or block this private message."
    )
    bot = getattr(ctx, "magnet_menu_bot", None)
    send_bot = getattr(bot, "send_message", None)
    if callable(send_bot):
        buttons = _prompt_buttons(user_id)
        kwargs: dict[str, Any] = {}
        if buttons is not None:
            kwargs["buttons"] = buttons
        try:
            await asyncio.wait_for(send_bot(ctx.owner_id, text, **kwargs), timeout=10)
            return buttons is not None
        except Exception as exc:
            logger.warning("Could not send the PM Permit prompt (%s).", type(exc).__name__)
    fallback = (
        "**PM Permit**\n"
        f"👤 `{label}`\n"
        f"💬 Chat ID: `{user_id}`\n\n"
        f"Use `{prefix}approve {user_id}` or `{prefix}block {user_id}`."
    )
    client = getattr(ctx, "client", None)
    send = getattr(client, "send_message", None)
    if callable(send):
        try:
            await asyncio.wait_for(send(ctx.owner_id, fallback, link_preview=False), timeout=10)
        except Exception as exc:
            logger.warning("Could not send the PM Permit fallback prompt (%s).", type(exc).__name__)
    return False


async def _log_target(
    ctx: Any, action: str, user_id: int, label: str, detail: str, status: str = "berhasil",
) -> None:
    await log_activity(
        ctx,
        action=action,
        user={"id": user_id, "label": label, "role": "Pengguna"},
        chat={"id": user_id, "label": f"{label} · Pribadi"},
        detail=detail,
        status=status,
    )


async def handle_pm_message(event: Any, ctx: Any) -> bool:
    """Handle one incoming private message when PM Permit is enabled."""
    if not getattr(ctx, "pm_permit_enabled", False):
        return False
    chat_id = getattr(event, "chat_id", None)
    sender_id = getattr(event, "sender_id", None)
    if not isinstance(chat_id, int) or not isinstance(sender_id, int):
        return False
    if chat_id <= 0 or sender_id <= 0 or sender_id != chat_id:
        return False
    if sender_id in {ctx.owner_id, ctx.self_id}:
        return False
    sender = getattr(event, "sender", None)
    if getattr(sender, "bot", False):
        return False
    db_path = ctx.config.db_path
    try:
        approved = is_approved(db_path, sender_id)
        blocked = False if approved else is_blocked(db_path, sender_id)
    except (OSError, sqlite3.Error):
        approved = blocked = False
    if approved:
        return False
    label = await _label_for(ctx, event, sender_id)
    if blocked:
        deleted = False
        delete = getattr(event, "delete", None)
        if callable(delete):
            try:
                await delete()
                deleted = True
            except Exception as exc:
                logger.debug("Could not delete a blocked PM (%s).", type(exc).__name__)
        await _log_target(
            ctx,
            "PM Permit: pesan dari pengguna yang diblokir",
            sender_id,
            label,
            "Pesan dihapus." if deleted else "Pesan tidak dapat dihapus otomatis.",
            status="diblokir",
        )
        return True

    warned = getattr(ctx, "pm_warned", None)
    if not isinstance(warned, dict):
        warned = {}
        ctx.pm_warned = warned
    now = time.monotonic()
    last_warned = warned.get(sender_id)
    if last_warned is not None and now - last_warned < WARN_COOLDOWN:
        return True
    warned[sender_id] = now

    warning = (
        "**PM Permit**\n"
        "This account only accepts messages from approved contacts. "
        "Your message was forwarded to the owner for approval."
    )
    reply = getattr(event, "reply", None)
    if callable(reply):
        try:
            await reply(warning, link_preview=False)
        except TypeError:
            try:
                await reply(warning)
            except Exception as exc:
                logger.debug("Could not send the PM Permit warning (%s).", type(exc).__name__)
        except Exception as exc:
            logger.debug("Could not send the PM Permit warning (%s).", type(exc).__name__)

    pending = getattr(ctx, "pm_pending", None)
    if not isinstance(pending, dict):
        pending = {}
        ctx.pm_pending = pending
    pending[sender_id] = {"label": label, "time": now}

    with_buttons = await _prompt_owner(ctx, sender_id, label)
    detail = (
        "Peringatan dikirim ke pengguna; tombol approve/block dikirim lewat companion bot."
        if with_buttons else
        "Peringatan dikirim ke pengguna; prompt approve/block dikirim lewat akun userbot."
    )
    await _log_target(
        ctx,
        "PM Permit: pesan dari pengguna belum disetujui",
        sender_id,
        label,
        detail,
        status="peringatan",
    )
    return True


async def _block_on_telegram(ctx: Any, user_id: int, block: bool) -> tuple[bool, str]:
    client = getattr(ctx, "client", None)
    if client is None or not callable(client):
        return False, "client unavailable"
    try:
        from telethon.tl.functions.contacts import BlockRequest, UnblockRequest

        request = BlockRequest(id=user_id) if block else UnblockRequest(id=user_id)
        await asyncio.wait_for(client(request), timeout=10)
        return True, ""
    except Exception as exc:
        logger.warning(
            "Could not update the Telegram block state for %s (%s).", user_id, type(exc).__name__,
        )
        return False, type(exc).__name__


async def _owner_reply(event: Any, ctx: Any, text: str) -> None:
    """Keep PM Permit command text out of an unknown user's chat."""
    from .handlers import safe_edit

    chat_id = getattr(event, "chat_id", None)
    if isinstance(chat_id, int) and chat_id > 0 and chat_id not in {ctx.owner_id, ctx.self_id}:
        delete = getattr(event, "delete", None)
        if callable(delete):
            try:
                await delete()
            except Exception:
                pass
        client = getattr(ctx, "client", None)
        send = getattr(client, "send_message", None)
        if callable(send):
            try:
                await asyncio.wait_for(send(ctx.owner_id, text, link_preview=False), timeout=10)
                return
            except Exception as exc:
                logger.debug("Could not send a PM Permit notice privately (%s).", type(exc).__name__)
    await safe_edit(event, text)


async def _target_user_id(event: Any, ctx: Any, args: str) -> int | None:
    token = args.strip().split()[0] if args.strip() else ""
    user_id: Any = None
    if token:
        if not token.isdigit():
            return None
        user_id = int(token)
    else:
        getter = getattr(event, "get_reply_message", None)
        reply = None
        if callable(getter):
            try:
                reply = await getter()
            except Exception:
                reply = None
        if reply is not None:
            user_id = getattr(reply, "sender_id", None)
            if not isinstance(user_id, int):
                sender = getattr(reply, "sender", None)
                user_id = getattr(sender, "id", None)
        else:
            chat_id = getattr(event, "chat_id", None)
            if (
                isinstance(chat_id, int) and chat_id > 0
                and chat_id not in {ctx.owner_id, ctx.self_id}
            ):
                user_id = chat_id
    if not isinstance(user_id, int) or not 0 < user_id < 2**63:
        return None
    if user_id in {ctx.owner_id, ctx.self_id}:
        return None
    return user_id


async def handle_pmpermit(event: Any, args: str, ctx: Any) -> None:
    """Handle .pmpermit on/off/status."""
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    action = args.strip().lower()
    if action in {"on", "enable", "1"}:
        enabled = True
    elif action in {"off", "disable", "0"}:
        enabled = False
    elif not action or action in {"status", "info"}:
        status = "enabled" if getattr(ctx, "pm_permit_enabled", False) else "disabled"
        await safe_edit(
            event,
            f"PM Permit is {status}.\nUse `{prefix}pmpermit on` or `{prefix}pmpermit off`.",
        )
        return
    else:
        await safe_edit(
            event,
            f"Use `{prefix}pmpermit on`, `{prefix}pmpermit off`, or `{prefix}pmpermit` for status.",
        )
        return
    try:
        save_pm_enabled(ctx.config.db_path, enabled)
    except (OSError, sqlite3.Error):
        await safe_edit(event, "Could not save the PM Permit setting. Check DATA_DIR permissions.")
        return
    ctx.pm_permit_enabled = enabled
    await safe_edit(event, f"PM Permit is now {'enabled' if enabled else 'disabled'}.")
    await log_activity(
        ctx,
        action="PM Permit diaktifkan" if enabled else "PM Permit dimatikan",
        detail=f"Perintah `{prefix}pmpermit {'on' if enabled else 'off'}`.",
        status="berhasil",
    )


async def _handle_approve(event: Any, args: str, ctx: Any) -> None:
    from .handlers import command_feedback

    prefix = ctx.config.cmd_prefix
    user_id = await _target_user_id(event, ctx, args)
    if user_id is None:
        await command_feedback(
            event, ctx,
            f"Reply to a user's message or use `{prefix}approve <user_id>`.",
        )
        return
    label = await _label_for(ctx, event, user_id)
    try:
        approve_user(ctx.config.db_path, user_id, label)
        remove_blocked(ctx.config.db_path, user_id)
    except (OSError, sqlite3.Error):
        await _owner_reply(event, ctx, "Could not save the approval. Check DATA_DIR permissions.")
        return
    _clear_state(ctx, user_id)
    await _owner_reply(event, ctx, f"Approved `{label}`.")
    await _log_target(
        ctx, "PM Permit: pengguna disetujui", user_id, label,
        f"Lewat perintah `{prefix}approve`.",
    )


async def _handle_disapprove(event: Any, args: str, ctx: Any) -> None:
    from .handlers import command_feedback

    prefix = ctx.config.cmd_prefix
    user_id = await _target_user_id(event, ctx, args)
    if user_id is None:
        await command_feedback(
            event, ctx,
            f"Reply to a user's message or use `{prefix}disapprove <user_id>`.",
        )
        return
    label = await _label_for(ctx, event, user_id)
    try:
        removed = remove_approved(ctx.config.db_path, user_id)
    except (OSError, sqlite3.Error):
        await _owner_reply(event, ctx, "Could not update the approval list. Check DATA_DIR permissions.")
        return
    _clear_state(ctx, user_id)
    text = f"Disapproved `{label}`." if removed else f"`{label}` was not approved."
    await _owner_reply(event, ctx, text)
    if removed:
        await _log_target(
            ctx, "PM Permit: persetujuan dicabut", user_id, label,
            f"Lewat perintah `{prefix}disapprove`.",
        )


async def _handle_block(event: Any, args: str, ctx: Any) -> None:
    from .handlers import command_feedback

    prefix = ctx.config.cmd_prefix
    user_id = await _target_user_id(event, ctx, args)
    if user_id is None:
        await command_feedback(
            event, ctx,
            f"Reply to a user's message or use `{prefix}block <user_id>`.",
        )
        return
    label = await _label_for(ctx, event, user_id)
    try:
        block_user(ctx.config.db_path, user_id, label)
        remove_approved(ctx.config.db_path, user_id)
    except (OSError, sqlite3.Error):
        await _owner_reply(event, ctx, "Could not save the block. Check DATA_DIR permissions.")
        return
    _clear_state(ctx, user_id)
    ok, error = await _block_on_telegram(ctx, user_id, True)
    text = (
        f"Blocked `{label}`." if ok else
        f"Blocked `{label}` in the bot list. Telegram block failed ({error})."
    )
    await _owner_reply(event, ctx, text)
    await _log_target(
        ctx, "PM Permit: pengguna diblokir", user_id, label,
        f"Lewat perintah `{prefix}block`.", status="berhasil" if ok else "sebagian",
    )


async def _handle_unblock(event: Any, args: str, ctx: Any) -> None:
    from .handlers import command_feedback

    prefix = ctx.config.cmd_prefix
    user_id = await _target_user_id(event, ctx, args)
    if user_id is None:
        await command_feedback(
            event, ctx,
            f"Reply to a user's message or use `{prefix}unblock <user_id>`.",
        )
        return
    label = await _label_for(ctx, event, user_id)
    try:
        removed = remove_blocked(ctx.config.db_path, user_id)
    except (OSError, sqlite3.Error):
        await _owner_reply(event, ctx, "Could not update the block list. Check DATA_DIR permissions.")
        return
    _clear_state(ctx, user_id)
    ok, error = await _block_on_telegram(ctx, user_id, False)
    if ok:
        text = f"Unblocked `{label}`." if removed else f"`{label}` is not blocked. Telegram unblock sent."
    else:
        prefix_text = f"Unblocked `{label}` in the bot list." if removed else f"`{label}` was not blocked."
        text = f"{prefix_text} Telegram unblock failed ({error})."
    await _owner_reply(event, ctx, text)
    await _log_target(
        ctx, "PM Permit: blokir dibuka", user_id, label,
        f"Lewat perintah `{prefix}unblock`.", status="berhasil" if ok else "sebagian",
    )


async def _handle_listapproved(event: Any, ctx: Any) -> None:
    rows = list_approved(ctx.config.db_path)
    if not rows:
        await _owner_reply(event, ctx, "No approved PM users.")
        return
    lines = [f"**Approved PM Users ({len(rows)})**"]
    for row in rows[:MAX_LISTED]:
        lines.append(f"• `{row['label']}`")
    if len(rows) > MAX_LISTED:
        lines.append(f"…and {len(rows) - MAX_LISTED} more.")
    await _owner_reply(event, ctx, "\n".join(lines))


async def handle_pm_command(event: Any, cmd: str, args: str, ctx: Any) -> None:
    """Dispatch the owner PM Permit commands."""
    if cmd == "approve":
        await _handle_approve(event, args, ctx)
    elif cmd == "disapprove":
        await _handle_disapprove(event, args, ctx)
    elif cmd == "block":
        await _handle_block(event, args, ctx)
    elif cmd == "unblock":
        await _handle_unblock(event, args, ctx)
    elif cmd == "listapproved":
        await _handle_listapproved(event, ctx)


async def handle_pm_button(event: Any, ctx: Any) -> None:
    """Handle Approve and Block buttons sent through the companion bot."""
    try:
        prefix, action, user_text = event.data.decode("ascii").split(":")
    except (AttributeError, UnicodeDecodeError, ValueError):
        await event.answer("Invalid PM Permit button.", alert=True)
        return
    if prefix != "pmpermit" or action not in {"approve", "block"} or not user_text.isdigit():
        await event.answer("Invalid PM Permit button.", alert=True)
        return
    if getattr(event, "sender_id", None) not in {ctx.owner_id, ctx.self_id}:
        await event.answer("Only the userbot owner can use this button.", alert=True)
        return
    user_id = int(user_text)
    if user_id <= 0 or user_id in {ctx.owner_id, ctx.self_id}:
        await event.answer("Invalid PM Permit button.", alert=True)
        return
    label = await _label_for(ctx, event, user_id)
    if action == "approve":
        try:
            approve_user(ctx.config.db_path, user_id, label)
            remove_blocked(ctx.config.db_path, user_id)
        except (OSError, sqlite3.Error):
            await event.answer("Could not save the approval. Check DATA_DIR permissions.", alert=True)
            return
        _clear_state(ctx, user_id)
        result = f"Approved `{label}`."
        action_name = "PM Permit: pengguna disetujui lewat tombol"
        status = "berhasil"
    else:
        try:
            block_user(ctx.config.db_path, user_id, label)
            remove_approved(ctx.config.db_path, user_id)
        except (OSError, sqlite3.Error):
            await event.answer("Could not save the block. Check DATA_DIR permissions.", alert=True)
            return
        _clear_state(ctx, user_id)
        ok, error = await _block_on_telegram(ctx, user_id, True)
        result = (
            f"Blocked `{label}`." if ok else
            f"Blocked `{label}` in the bot list. Telegram block failed ({error})."
        )
        action_name = "PM Permit: pengguna diblokir lewat tombol"
        status = "berhasil" if ok else "sebagian"
    await event.answer("Approved" if action == "approve" else "Blocked")
    try:
        await event.edit(f"**PM Permit**\n{result}", buttons=None)
    except Exception as exc:
        logger.debug("Could not edit the PM Permit prompt (%s).", type(exc).__name__)
    await _log_target(
        ctx, action_name, user_id, label, "Lewat tombol companion bot.", status=status,
    )
