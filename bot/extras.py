"""Extra Ultroid-style features: AFK, greetings, anti-spam, notes, reminders, auto-delete."""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from .activity_log import code_value, event_chat_info, event_user_info, log_activity, person_label
from .moderation import MAX_WARNS, _edit_permissions, _label_for, add_warning, reset_warnings
from .scheduling import _reply_text, parse_duration
from .storage import format_duration

logger = logging.getLogger("userbot.extras")
AFK_COOLDOWN = 60.0
MAX_AFK_REASON = 200
DEFAULT_WELCOME = "Welcome {mention} to {chat}!"
DEFAULT_GOODBYE = "Goodbye {name}!"
NOTE_NAME_PATTERN = re.compile(r"^[a-z0-9_]{1,32}$")
NOTE_TRIGGER = re.compile(r"(?:^|\s)#([A-Za-z0-9_]{1,32})(?![A-Za-z0-9_])")
LINK_PATTERN = re.compile(r"(?i)(https?://|www\.|t\.me/)")
MAX_NOTE_CHARS = 3500
MAX_NOTES_LISTED = 40
MAX_FLOOD_LIMIT = 20
MAX_FLOOD_WINDOW = 120
DEFAULT_FLOOD_WINDOW = 10
MAX_REMINDER_SECONDS = 30 * 24 * 3600
MAX_REMINDERS = 50
MAX_AUTODELETE_SECONDS = 300
MIN_RECURRING_SECONDS = 60
MAX_RECURRING_SECONDS = 30 * 24 * 3600
MAX_RECURRING_MESSAGES = 20
MAX_TODOS = 100
MAX_TODO_CHARS = 500
MAX_TODOS_LISTED = 30
SETUP_SQL = (
    "CREATE TABLE IF NOT EXISTS afk_state ("
    "user_id INTEGER PRIMARY KEY, reason TEXT NOT NULL, started_at REAL NOT NULL)",
    "CREATE TABLE IF NOT EXISTS group_greetings ("
    "chat_id INTEGER PRIMARY KEY, welcome_enabled INTEGER NOT NULL, welcome_text TEXT NOT NULL, "
    "goodbye_enabled INTEGER NOT NULL, goodbye_text TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS group_antispam ("
    "chat_id INTEGER PRIMARY KEY, antilink INTEGER NOT NULL DEFAULT 0, "
    "antiforward INTEGER NOT NULL DEFAULT 0, antichannel INTEGER NOT NULL DEFAULT 0, "
    "flood_limit INTEGER NOT NULL DEFAULT 0, flood_window INTEGER NOT NULL DEFAULT 10)",
    "CREATE TABLE IF NOT EXISTS chat_notes ("
    "chat_id INTEGER NOT NULL, name TEXT NOT NULL, content TEXT NOT NULL, "
    "created_at REAL NOT NULL, PRIMARY KEY(chat_id, name))",
    "CREATE TABLE IF NOT EXISTS chat_autodelete ("
    "chat_id INTEGER PRIMARY KEY, seconds INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS reminders ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, "
    "message_id INTEGER, text TEXT NOT NULL, due_at REAL NOT NULL, created_at REAL NOT NULL)",
    "CREATE TABLE IF NOT EXISTS recurring_messages ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, "
    "text TEXT NOT NULL, interval_seconds INTEGER NOT NULL, next_at REAL NOT NULL, created_at REAL NOT NULL)",
    "CREATE TABLE IF NOT EXISTS todos ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, "
    "text TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL)",
)


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(db_path)


def _setup(conn: sqlite3.Connection) -> None:
    for statement in SETUP_SQL:
        conn.execute(statement)


def _group_chat_id(event: Any) -> int | None:
    chat_id = getattr(event, "chat_id", None)
    if isinstance(chat_id, int) and chat_id < 0:
        return chat_id
    return None


def _chat_id(event: Any) -> int | None:
    chat_id = getattr(event, "chat_id", None)
    return chat_id if isinstance(chat_id, int) else None


async def _log(ctx: Any, event: Any, action: str, detail: str, status: str = "berhasil") -> None:
    await log_activity(
        ctx, action=action, chat=await event_chat_info(ctx, event), detail=detail, status=status,
    )


# --- AFK ---------------------------------------------------------------------

def set_afk(db_path: Path, user_id: int, reason: str) -> None:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            conn.execute(
                "INSERT INTO afk_state (user_id, reason, started_at) VALUES (?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET reason = excluded.reason, started_at = excluded.started_at",
                (int(user_id), reason[:MAX_AFK_REASON], time.time()),
            )
    finally:
        conn.close()


def get_afk(db_path: Path, user_id: int) -> dict[str, Any] | None:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                row = conn.execute(
                    "SELECT reason, started_at FROM afk_state WHERE user_id = ?", (int(user_id),),
                ).fetchone()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return None
    if row is None:
        return None
    return {"reason": str(row[0]), "started_at": float(row[1])}


def clear_afk(db_path: Path, user_id: int) -> bool:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                cur = conn.execute("DELETE FROM afk_state WHERE user_id = ?", (int(user_id),))
                return cur.rowcount > 0
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return False


async def _handle_afk(event: Any, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    db_path = ctx.config.db_path
    raw = args.strip()
    action = raw.lower()
    if action == "status":
        current = get_afk(db_path, ctx.owner_id)
        if current is None:
            await safe_edit(event, "AFK is off.")
        else:
            since = time.strftime("%d-%m-%Y %H:%M", time.localtime(current["started_at"]))
            await safe_edit(event, f"AFK is on.\n• Reason: {current['reason']}\n• Since: `{since}`")
        return
    if action in {"off", "stop", "disable"}:
        removed = clear_afk(db_path, ctx.owner_id)
        await safe_edit(event, "AFK disabled." if removed else "AFK was already off.")
        if removed:
            await _log(ctx, event, "AFK dimatikan", "Owner kembali aktif.")
        return
    reason = raw or "Away from keyboard"
    try:
        set_afk(db_path, ctx.owner_id, reason)
    except (OSError, sqlite3.Error):
        await safe_edit(event, "Could not save AFK status. Check DATA_DIR permissions.")
        return
    await safe_edit(event, f"AFK enabled.\n• Reason: {reason[:MAX_AFK_REASON]}")
    await _log(ctx, event, "AFK diaktifkan", f"Alasan: {code_value(reason, 150)}")


async def _maybe_afk(event: Any, ctx: Any, sender_id: int) -> bool:
    afk = get_afk(ctx.config.db_path, ctx.owner_id)
    if afk is None:
        return False
    chat_id = _chat_id(event)
    if chat_id is None:
        return False
    text = str(getattr(event, "raw_text", None) or "")
    private = bool(getattr(event, "is_private", False)) or (chat_id > 0 and chat_id == sender_id)
    mentioned = bool(getattr(event, "mentioned", False))
    username = getattr(ctx, "self_username", None)
    if username and f"@{username}".lower() in text.lower():
        mentioned = True
    reply_to_owner = False
    getter = getattr(event, "get_reply_message", None)
    if callable(getter):
        try:
            reply = await getter()
        except Exception:
            reply = None
        reply_sender = getattr(reply, "sender_id", None) if reply is not None else None
        if reply_sender == ctx.owner_id:
            reply_to_owner = True
    if not (private or mentioned or reply_to_owner):
        return False
    now = time.monotonic()
    last = ctx.afk_replies.get(chat_id)
    if last is not None and now - last < AFK_COOLDOWN:
        return False
    ctx.afk_replies[chat_id] = now
    since = time.strftime("%d-%m-%Y %H:%M", time.localtime(afk["started_at"]))
    message = f"**AFK** — {afk['reason']}\nSince: `{since}`"
    reply = getattr(event, "reply", None)
    try:
        if callable(reply):
            await reply(message)
        else:
            client = getattr(ctx, "client", None)
            send = getattr(client, "send_message", None)
            if callable(send):
                await send(chat_id, message)
    except Exception as exc:
        logger.warning("Could not send an AFK reply (%s).", type(exc).__name__)
        return False
    await log_activity(
        ctx,
        action="AFK: balasan otomatis",
        user=await event_user_info(ctx, event, role="Pengguna"),
        chat=await event_chat_info(ctx, event),
        detail=f"Alasan: {code_value(afk['reason'], 150)}",
        status="berhasil",
    )
    return True


# --- Greetings ---------------------------------------------------------------

def get_greeting(db_path: Path, chat_id: int) -> dict[str, Any]:
    defaults = {
        "welcome_enabled": False, "welcome_text": DEFAULT_WELCOME,
        "goodbye_enabled": False, "goodbye_text": DEFAULT_GOODBYE,
    }
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                row = conn.execute(
                    "SELECT welcome_enabled, welcome_text, goodbye_enabled, goodbye_text "
                    "FROM group_greetings WHERE chat_id = ?", (int(chat_id),),
                ).fetchone()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return defaults
    if row is None:
        return defaults
    return {
        "welcome_enabled": bool(row[0]), "welcome_text": str(row[1]),
        "goodbye_enabled": bool(row[2]), "goodbye_text": str(row[3]),
    }


def save_greeting(db_path: Path, chat_id: int, **changes: Any) -> None:
    current = get_greeting(db_path, chat_id)
    current.update({key: value for key, value in changes.items() if key in current})
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            conn.execute(
                "INSERT INTO group_greetings (chat_id, welcome_enabled, welcome_text, goodbye_enabled, goodbye_text) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(chat_id) DO UPDATE SET "
                "welcome_enabled = excluded.welcome_enabled, welcome_text = excluded.welcome_text, "
                "goodbye_enabled = excluded.goodbye_enabled, goodbye_text = excluded.goodbye_text",
                (
                    int(chat_id), int(bool(current["welcome_enabled"])), current["welcome_text"],
                    int(bool(current["goodbye_enabled"])), current["goodbye_text"],
                ),
            )
    finally:
        conn.close()


async def _handle_greeting_command(event: Any, cmd: str, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    chat_id = _group_chat_id(event)
    if chat_id is None:
        await safe_edit(event, "Use this command in a group.")
        return
    raw = args.strip()
    action = raw.lower()
    if cmd in {"setwelcome", "setgoodbye"}:
        kind = "welcome" if cmd == "setwelcome" else "goodbye"
        label = "Welcome" if kind == "welcome" else "Goodbye"
        if not raw:
            await safe_edit(
                event,
                f"Use `{prefix}{cmd} <text>` or `{prefix}{cmd} off`. "
                "Placeholders: `{name}`, `{mention}`, `{chat}`, `{id}`, `{count}`.",
            )
            return
        try:
            if action == "off":
                save_greeting(ctx.config.db_path, chat_id, **{f"{kind}_enabled": False})
                await safe_edit(event, f"{label} message disabled.")
                return
            if len(raw) > 1000:
                await safe_edit(event, "Keep the message under 1000 characters.")
                return
            save_greeting(ctx.config.db_path, chat_id, **{f"{kind}_text": raw, f"{kind}_enabled": True})
        except (OSError, sqlite3.Error):
            await safe_edit(event, f"Could not save the {kind} message. Check DATA_DIR permissions.")
            return
        await safe_edit(event, f"{label} message saved and enabled.")
        await _log(ctx, event, f"Grup: pesan {kind} diatur", f"Teks: {code_value(raw, 120)}")
        return
    # welcome / goodbye on|off|status
    kind = "welcome" if cmd == "welcome" else "goodbye"
    label = "Welcome" if kind == "welcome" else "Goodbye"
    settings = get_greeting(ctx.config.db_path, chat_id)
    if action in {"on", "off"}:
        try:
            save_greeting(ctx.config.db_path, chat_id, **{f"{kind}_enabled": action == "on"})
        except (OSError, sqlite3.Error):
            await safe_edit(event, f"Could not update the {kind} setting. Check DATA_DIR permissions.")
            return
        await safe_edit(event, f"{label} messages {'enabled' if action == 'on' else 'disabled'}.")
        await _log(ctx, event, f"Grup: {kind} {'diaktifkan' if action == 'on' else 'dimatikan'}", f"Chat: `{chat_id}`")
        return
    if action and action != "status":
        await safe_edit(event, f"Use `{prefix}{cmd} on`, `{prefix}{cmd} off`, or `{prefix}{cmd} status`.")
        return
    enabled = settings[f"{kind}_enabled"]
    text = settings[f"{kind}_text"]
    await safe_edit(
        event,
        f"**{label} message**\n• Status: `{'on' if enabled else 'off'}`\n• Text:\n{code_value(text, 300)}",
    )


def _full_name(user: Any, fallback_id: int | None = None) -> str:
    parts = [
        str(getattr(user, "first_name", None) or "").strip(),
        str(getattr(user, "last_name", None) or "").strip(),
    ]
    name = " ".join(part for part in parts if part).strip()
    username = getattr(user, "username", None)
    return name or (f"@{username}" if username else None) or (f"User {fallback_id}" if fallback_id else "User")


def _format_greeting(template: str, user: Any, event: Any, count: int) -> str:
    user_id = getattr(user, "id", None)
    name = _full_name(user, user_id)
    mention = f"[{name}](tg://user?id={user_id})" if isinstance(user_id, int) else name
    chat = getattr(event, "chat", None)
    chat_name = str(getattr(chat, "title", None) or "").strip()
    if not chat_name:
        chat_name = str(getattr(event, "chat_id", "this chat"))
    values = {
        "{name}": name,
        "{mention}": mention,
        "{chat}": chat_name,
        "{id}": str(user_id) if isinstance(user_id, int) else "",
        "{count}": str(count),
    }
    text = template
    for key, value in values.items():
        text = text.replace(key, value)
    return text


async def handle_chat_action(event: Any, ctx: Any) -> bool:
    """Send welcome or goodbye messages for group joins and leaves."""
    chat_id = _group_chat_id(event)
    if chat_id is None:
        return False
    joined = bool(getattr(event, "user_added", False) or getattr(event, "user_joined", False))
    left = bool(
        getattr(event, "user_left", False) or getattr(event, "user_removed", False)
        or getattr(event, "user_kicked", False)
    )
    if not joined and not left:
        return False
    users = list(getattr(event, "users", None) or [])
    if not users:
        return False
    settings = get_greeting(ctx.config.db_path, chat_id)
    kind = "welcome" if joined else "goodbye"
    if not settings[f"{kind}_enabled"]:
        return False
    user = users[0]
    user_id = getattr(user, "id", None)
    text = _format_greeting(settings[f"{kind}_text"], user, event, len(users))
    client = getattr(ctx, "client", None)
    send = getattr(client, "send_message", None)
    if not callable(send):
        return False
    try:
        await asyncio.wait_for(send(chat_id, text), timeout=10)
    except Exception as exc:
        logger.warning("Could not send the %s message (%s).", kind, type(exc).__name__)
        return False
    await log_activity(
        ctx,
        action="Grup: sambutan anggota baru" if joined else "Grup: pesan perpisahan",
        user={"id": user_id, "label": person_label(user, user_id), "role": "Pengguna"},
        chat=await event_chat_info(ctx, event),
        detail=f"Jenis: `{kind}` · Teks: {code_value(text, 150)}",
        status="berhasil",
    )
    return True


# --- Anti-spam ---------------------------------------------------------------

def get_antispam(db_path: Path, chat_id: int) -> dict[str, Any]:
    defaults = {
        "antilink": False, "antiforward": False, "antichannel": False,
        "flood_limit": 0, "flood_window": DEFAULT_FLOOD_WINDOW,
    }
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                row = conn.execute(
                    "SELECT antilink, antiforward, antichannel, flood_limit, flood_window "
                    "FROM group_antispam WHERE chat_id = ?", (int(chat_id),),
                ).fetchone()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return defaults
    if row is None:
        return defaults
    return {
        "antilink": bool(row[0]), "antiforward": bool(row[1]), "antichannel": bool(row[2]),
        "flood_limit": int(row[3] or 0), "flood_window": int(row[4] or DEFAULT_FLOOD_WINDOW),
    }


def save_antispam(db_path: Path, chat_id: int, **changes: Any) -> None:
    current = get_antispam(db_path, chat_id)
    current.update({key: value for key, value in changes.items() if key in current})
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            conn.execute(
                "INSERT INTO group_antispam "
                "(chat_id, antilink, antiforward, antichannel, flood_limit, flood_window) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(chat_id) DO UPDATE SET "
                "antilink = excluded.antilink, antiforward = excluded.antiforward, "
                "antichannel = excluded.antichannel, flood_limit = excluded.flood_limit, "
                "flood_window = excluded.flood_window",
                (
                    int(chat_id), int(bool(current["antilink"])), int(bool(current["antiforward"])),
                    int(bool(current["antichannel"])), int(current["flood_limit"]),
                    int(current["flood_window"]),
                ),
            )
    finally:
        conn.close()


async def _handle_antispam_command(event: Any, cmd: str, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    chat_id = _group_chat_id(event)
    if chat_id is None:
        await safe_edit(event, "Use this command in a group.")
        return
    settings = get_antispam(ctx.config.db_path, chat_id)
    raw = args.strip().lower()
    if cmd == "antispam" or cmd == "antiflood" and not raw:
        flood = (
            f"on ({settings['flood_limit']} messages per {settings['flood_window']}s)"
            if settings["flood_limit"] else "off"
        )
        await safe_edit(
            event,
            "**Group anti-spam**\n"
            f"• Anti-link: `{'on' if settings['antilink'] else 'off'}`\n"
            f"• Anti-forward: `{'on' if settings['antiforward'] else 'off'}`\n"
            f"• Anti-channel: `{'on' if settings['antichannel'] else 'off'}`\n"
            f"• Anti-flood: `{flood}`",
        )
        return
    if cmd in {"antilink", "antiforward", "antichannel"}:
        if raw not in {"on", "off"}:
            await safe_edit(event, f"Use `{prefix}{cmd} on` or `{prefix}{cmd} off`.")
            return
        try:
            save_antispam(ctx.config.db_path, chat_id, **{cmd: raw == "on"})
        except (OSError, sqlite3.Error):
            await safe_edit(event, "Could not save anti-spam settings. Check DATA_DIR permissions.")
            return
        await safe_edit(event, f"`{cmd}` is now `{raw}`.")
        await _log(ctx, event, f"Grup: {cmd} diatur", f"Status: `{raw}` · Chat: `{chat_id}`")
        return
    # antiflood with arguments
    if raw in {"off", "0"}:
        try:
            save_antispam(ctx.config.db_path, chat_id, flood_limit=0)
        except (OSError, sqlite3.Error):
            await safe_edit(event, "Could not save anti-spam settings. Check DATA_DIR permissions.")
            return
        await safe_edit(event, "`antiflood` is now `off`.")
        return
    parts = raw.split()
    if len(parts) > 2 or not parts or not parts[0].isdigit():
        await safe_edit(event, f"Use `{prefix}antiflood <messages> [seconds]` or `{prefix}antiflood off`.")
        return
    limit = int(parts[0])
    window = int(parts[1]) if len(parts) == 2 and parts[1].isdigit() else DEFAULT_FLOOD_WINDOW
    if not 1 <= limit <= MAX_FLOOD_LIMIT or not 1 <= window <= MAX_FLOOD_WINDOW:
        await safe_edit(event, f"Use 1-{MAX_FLOOD_LIMIT} messages and 1-{MAX_FLOOD_WINDOW} seconds.")
        return
    try:
        save_antispam(ctx.config.db_path, chat_id, flood_limit=limit, flood_window=window)
    except (OSError, sqlite3.Error):
        await safe_edit(event, "Could not save anti-spam settings. Check DATA_DIR permissions.")
        return
    await safe_edit(event, f"`antiflood` is on: more than `{limit}` messages in `{window}` seconds is a violation.")
    await _log(ctx, event, "Grup: antiflood diatur", f"Batas: `{limit}` pesan / `{window}` detik")


async def _is_group_admin(ctx: Any, chat_id: int, user_id: int) -> bool:
    client = getattr(ctx, "client", None)
    getter = getattr(client, "get_permissions", None)
    if not callable(getter):
        return False
    try:
        permissions = await asyncio.wait_for(getter(chat_id, user_id), timeout=3)
    except Exception:
        return False
    return bool(getattr(permissions, "is_admin", False) or getattr(permissions, "is_creator", False))


def _antispam_reason(event: Any, ctx: Any, chat_id: int, sender_id: int, settings: dict[str, Any]) -> str | None:
    text = str(getattr(event, "raw_text", None) or "")
    if settings["antilink"] and LINK_PATTERN.search(text):
        return "link"
    forwarded = getattr(event, "fwd_from", None) is not None
    if settings["antiforward"] and forwarded:
        return "forward"
    sender = getattr(event, "sender", None)
    sender_broadcast = bool(getattr(sender, "broadcast", False))
    forward_channel = bool(getattr(getattr(event, "fwd_from", None), "channel_post", None)) if forwarded else False
    if settings["antichannel"] and (sender_broadcast or forward_channel):
        return "channel"
    if settings["flood_limit"] > 0 and isinstance(sender_id, int):
        key = (chat_id, sender_id)
        now = time.monotonic()
        window = settings["flood_window"]
        hits = [stamp for stamp in ctx.flood_hits.get(key, []) if now - stamp < window]
        hits.append(now)
        ctx.flood_hits[key] = hits
        if len(hits) > settings["flood_limit"]:
            return "flood"
    return None


async def _handle_antispam(event: Any, ctx: Any, sender_id: int) -> bool:
    chat_id = _group_chat_id(event)
    if chat_id is None or not isinstance(sender_id, int) or sender_id <= 0:
        return False
    settings = get_antispam(ctx.config.db_path, chat_id)
    if not (settings["antilink"] or settings["antiforward"] or settings["antichannel"] or settings["flood_limit"]):
        return False
    reason = _antispam_reason(event, ctx, chat_id, sender_id, settings)
    if reason is None:
        return False
    if await _is_group_admin(ctx, chat_id, sender_id):
        return False
    deleted = False
    delete = getattr(event, "delete", None)
    if callable(delete):
        try:
            await delete()
            deleted = True
        except Exception as exc:
            logger.debug("Could not delete an anti-spam message (%s).", type(exc).__name__)
    label = await _label_for(ctx, event, sender_id)
    count = 0
    banned = False
    try:
        count = add_warning(ctx.config.db_path, chat_id, sender_id)
        if count >= MAX_WARNS:
            ok, _error = await _edit_permissions(ctx, chat_id, sender_id, view_messages=False)
            if ok:
                banned = True
                reset_warnings(ctx.config.db_path, chat_id, sender_id)
                count = 0
    except (OSError, sqlite3.Error):
        logger.warning("Could not update anti-spam warnings.")
    detail = (
        f"Pelanggaran: `{reason}` · Pesan {'dihapus' if deleted else 'gagal dihapus'} · "
        f"Peringatan: `{count}/{MAX_WARNS}`" + (" · Pengguna di-ban." if banned else "")
    )
    await log_activity(
        ctx,
        action="Anti-spam: pesan dihapus",
        user={"id": sender_id, "label": label, "role": "Pengguna"},
        chat=await event_chat_info(ctx, event),
        detail=detail,
        status="dihapus" if deleted else "gagal",
    )
    return True


# --- Notes -------------------------------------------------------------------

def normalize_note_name(text: str) -> str:
    name = text.strip().lower().lstrip("#")
    if NOTE_NAME_PATTERN.fullmatch(name) is None:
        raise ValueError("Use 1 to 32 letters, numbers, or `_` for the note name.")
    return name


def save_note(db_path: Path, chat_id: int, name: str, content: str) -> None:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            conn.execute(
                "INSERT INTO chat_notes (chat_id, name, content, created_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(chat_id, name) DO UPDATE SET content = excluded.content, "
                "created_at = excluded.created_at",
                (int(chat_id), name, content[:MAX_NOTE_CHARS], time.time()),
            )
    finally:
        conn.close()


def get_note(db_path: Path, chat_id: int, name: str) -> str | None:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                row = conn.execute(
                    "SELECT content FROM chat_notes WHERE chat_id = ? AND name = ?", (int(chat_id), name),
                ).fetchone()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return None
    return str(row[0]) if row is not None else None


def list_notes(db_path: Path, chat_id: int) -> list[str]:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                rows = conn.execute(
                    "SELECT name FROM chat_notes WHERE chat_id = ? ORDER BY name ASC", (int(chat_id),),
                ).fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return []
    return [str(row[0]) for row in rows]


def remove_note(db_path: Path, chat_id: int, name: str) -> bool:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            cur = conn.execute(
                "DELETE FROM chat_notes WHERE chat_id = ? AND name = ?", (int(chat_id), name),
            )
            return cur.rowcount > 0
    finally:
        conn.close()


async def _handle_notes_command(event: Any, cmd: str, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    chat_id = _chat_id(event)
    if chat_id is None:
        await safe_edit(event, "Could not read this chat's ID.")
        return
    db_path = ctx.config.db_path
    raw = args.strip()
    if cmd == "notes":
        names = list_notes(db_path, chat_id)
        if not names:
            await safe_edit(event, "No notes saved in this chat.")
            return
        lines = [f"**Notes in this chat ({len(names)})**"]
        lines.extend(f"• `#{name}`" for name in names[:MAX_NOTES_LISTED])
        if len(names) > MAX_NOTES_LISTED:
            lines.append(f"…and {len(names) - MAX_NOTES_LISTED} more.")
        await safe_edit(event, "\n".join(lines))
        return
    first, _, rest = raw.partition(" ")
    try:
        name = normalize_note_name(first)
    except ValueError as exc:
        await safe_edit(event, str(exc))
        return
    if cmd == "save":
        content = rest.strip()
        if not content:
            getter = getattr(event, "get_reply_message", None)
            reply = None
            if callable(getter):
                try:
                    reply = await getter()
                except Exception:
                    reply = None
            content = _reply_text(reply) if reply is not None else ""
        if not content:
            await safe_edit(event, f"Use `{prefix}save <name> <text>` or reply to a message with `{prefix}save <name>`.")
            return
        if len(content) > MAX_NOTE_CHARS:
            await safe_edit(event, f"Keep a note under {MAX_NOTE_CHARS} characters.")
            return
        try:
            save_note(db_path, chat_id, name, content)
        except (OSError, sqlite3.Error):
            await safe_edit(event, "Could not save the note. Check DATA_DIR permissions.")
            return
        await safe_edit(event, f"Saved note `#{name}` in this chat.")
        await _log(ctx, event, "Catatan chat disimpan", f"Nama: `#{name}` · Chat: `{chat_id}`")
        return
    if cmd == "clear":
        try:
            removed = remove_note(db_path, chat_id, name)
        except (OSError, sqlite3.Error):
            await safe_edit(event, "Could not remove the note. Check DATA_DIR permissions.")
            return
        await safe_edit(event, f"Removed note `#{name}`." if removed else f"Note `#{name}` was not found in this chat.")
        return
    # get
    content = get_note(db_path, chat_id, name)
    if content is None:
        await safe_edit(event, f"Note `#{name}` was not found in this chat.")
        return
    await safe_edit(event, content)


async def _maybe_note(event: Any, ctx: Any, chat_id: int) -> bool:
    text = str(getattr(event, "raw_text", None) or "")
    if "#" not in text:
        return False
    names: list[str] = []
    for match in NOTE_TRIGGER.finditer(text):
        name = match.group(1).lower()
        if name not in names:
            names.append(name)
    if not names:
        return False
    for name in names:
        content = get_note(ctx.config.db_path, chat_id, name)
        if content is None:
            continue
        reply = getattr(event, "reply", None)
        try:
            if callable(reply):
                await reply(content)
            else:
                client = getattr(ctx, "client", None)
                send = getattr(client, "send_message", None)
                if callable(send):
                    await send(chat_id, content)
        except Exception as exc:
            logger.warning("Could not send a note reply (%s).", type(exc).__name__)
            return False
        return True
    return False


# --- Reminders ---------------------------------------------------------------

async def _send_reminder(
    ctx: Any, chat_id: int, message_id: int | None, text: str, owner_id: int,
) -> None:
    message = f"⏰ **Reminder:** {text}"
    if owner_id:
        message += f"\n— [Owner](tg://user?id={owner_id})"
    client = getattr(ctx, "client", None)
    send = getattr(client, "send_message", None)
    if not callable(send):
        return
    try:
        if isinstance(message_id, int):
            try:
                await send(chat_id, message, reply_to=message_id)
            except TypeError:
                await send(chat_id, message)
        else:
            await send(chat_id, message)
    except Exception as exc:
        logger.warning("Could not send a reminder (%s).", type(exc).__name__)
        return
    await log_activity(
        ctx,
        action="Pengingat dikirim",
        chat={"id": chat_id, "label": f"Chat {chat_id}"},
        detail=f"Teks: {code_value(text, 200)}",
        status="berhasil",
    )


def list_reminders(db_path: Path, user_id: int) -> list[dict[str, Any]]:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                rows = conn.execute(
                    "SELECT id, user_id, chat_id, message_id, text, due_at FROM reminders "
                    "WHERE user_id = ? ORDER BY due_at ASC, id ASC", (int(user_id),),
                ).fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return []
    return [
        {
            "id": int(row[0]), "user_id": int(row[1]), "chat_id": int(row[2]),
            "message_id": row[3], "text": str(row[4]), "due_at": float(row[5]),
        }
        for row in rows
    ]


def get_reminder(db_path: Path, reminder_id: int, user_id: int) -> dict[str, Any] | None:
    for row in list_reminders(db_path, user_id):
        if row["id"] == int(reminder_id):
            return row
    return None


def count_reminders(db_path: Path, user_id: int) -> int:
    return len(list_reminders(db_path, user_id))


def save_reminder(
    db_path: Path, user_id: int, chat_id: int, message_id: int | None, text: str, due_at: float,
) -> int:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            cur = conn.execute(
                "INSERT INTO reminders (user_id, chat_id, message_id, text, due_at, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (int(user_id), int(chat_id), message_id, text, float(due_at), time.time()),
            )
            return int(cur.lastrowid)
    finally:
        conn.close()


def delete_reminder(db_path: Path, reminder_id: int, user_id: int | None = None) -> bool:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                if user_id is None:
                    cur = conn.execute("DELETE FROM reminders WHERE id = ?", (int(reminder_id),))
                else:
                    cur = conn.execute(
                        "DELETE FROM reminders WHERE id = ? AND user_id = ?",
                        (int(reminder_id), int(user_id)),
                    )
                return cur.rowcount > 0
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return False


def update_reminder_due(db_path: Path, reminder_id: int, user_id: int, due_at: float) -> bool:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            cur = conn.execute(
                "UPDATE reminders SET due_at = ? WHERE id = ? AND user_id = ?",
                (float(due_at), int(reminder_id), int(user_id)),
            )
            return cur.rowcount > 0
    finally:
        conn.close()


def _schedule_reminder_task(ctx: Any, reminder: dict[str, Any]) -> None:
    reminder_id = int(reminder["id"])

    async def _deliver() -> None:
        delay = max(0.0, float(reminder["due_at"]) - time.time())
        if delay > 0:
            await asyncio.sleep(delay)
        delete_reminder(ctx.config.db_path, reminder_id, ctx.owner_id)
        message_id = reminder.get("message_id")
        await _send_reminder(
            ctx, int(reminder["chat_id"]), message_id if isinstance(message_id, int) else None,
            str(reminder["text"]), ctx.owner_id,
        )

    task = asyncio.create_task(_deliver())
    ctx.reminders[reminder_id] = task


async def resume_reminders(ctx: Any) -> int:
    """Schedule saved reminders again after a restart."""
    rows = list_reminders(ctx.config.db_path, ctx.owner_id)
    for row in rows:
        ctx.reminder_counter = max(ctx.reminder_counter, int(row["id"]))
        _schedule_reminder_task(ctx, row)
    return len(rows)


async def handle_remind(event: Any, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    usage = (
        f"Use `{prefix}remind <time> <text>`, `{prefix}remind list`, `{prefix}remind del <id>`, "
        f"or `{prefix}remind snooze <id> <time>`. Maximum 30 days."
    )
    raw = args.strip()
    if not raw:
        await safe_edit(event, usage)
        return
    for reminder_id in [rid for rid, task in ctx.reminders.items() if task.done()]:
        ctx.reminders.pop(reminder_id, None)
    first, _, rest = raw.partition(" ")
    action = first.lower()
    db_path = ctx.config.db_path
    if action in {"list", "status"}:
        rows = list_reminders(db_path, ctx.owner_id)
        if not rows:
            await safe_edit(event, "No active reminders.")
            return
        now = time.time()
        lines = [f"**Active reminders ({len(rows)})**"]
        for row in rows[:MAX_REMINDERS]:
            due = time.strftime("%d-%m-%Y %H:%M", time.localtime(row["due_at"]))
            remaining = format_duration(max(0.0, row["due_at"] - now))
            clipped = " ".join(row["text"].split())
            if len(clipped) > 100:
                clipped = clipped[:99] + "…"
            lines.append(f"• `{row['id']}` — in `{remaining}` ({due}) — {clipped}")
        await safe_edit(event, "\n".join(lines))
        return
    if action in {"del", "delete", "cancel"}:
        if not rest.strip().isdigit():
            await safe_edit(event, usage)
            return
        reminder_id = int(rest.strip())
        removed = delete_reminder(db_path, reminder_id, ctx.owner_id)
        task = ctx.reminders.pop(reminder_id, None)
        if task is not None and not task.done():
            task.cancel()
        await safe_edit(
            event,
            f"Reminder `{reminder_id}` deleted." if removed or task is not None
            else f"Reminder `{reminder_id}` was not found.",
        )
        return
    if action == "snooze":
        parts = rest.split()
        if len(parts) != 2 or not parts[0].isdigit():
            await safe_edit(event, usage)
            return
        reminder_id = int(parts[0])
        try:
            seconds = parse_duration(parts[1])
        except ValueError:
            await safe_edit(event, usage)
            return
        if seconds > MAX_REMINDER_SECONDS:
            await safe_edit(event, "Reminders are limited to 30 days.")
            return
        row = get_reminder(db_path, reminder_id, ctx.owner_id)
        if row is None:
            await safe_edit(event, f"Reminder `{reminder_id}` was not found.")
            return
        due_at = time.time() + seconds
        update_reminder_due(db_path, reminder_id, ctx.owner_id, due_at)
        task = ctx.reminders.pop(reminder_id, None)
        if task is not None and not task.done():
            task.cancel()
        row["due_at"] = due_at
        _schedule_reminder_task(ctx, row)
        await safe_edit(event, f"Reminder `{reminder_id}` snoozed for `{format_duration(seconds)}`.")
        return
    try:
        seconds = parse_duration(first)
    except ValueError:
        await safe_edit(event, usage)
        return
    if seconds > MAX_REMINDER_SECONDS:
        await safe_edit(event, "Reminders are limited to 30 days.")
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
            await safe_edit(event, "The replied message has no text or caption to remember.")
            return
    chat_id = _chat_id(event)
    client = getattr(ctx, "client", None)
    if chat_id is None or not callable(getattr(client, "send_message", None)):
        await safe_edit(event, "Telegram is unavailable.")
        return
    if count_reminders(db_path, ctx.owner_id) >= MAX_REMINDERS:
        await safe_edit(event, f"Only {MAX_REMINDERS} active reminders are allowed at once.")
        return
    message_id = getattr(event, "id", None)
    due_at = time.time() + seconds
    try:
        reminder_id = save_reminder(
            db_path, ctx.owner_id, chat_id, message_id if isinstance(message_id, int) else None,
            text, due_at,
        )
    except (OSError, sqlite3.Error):
        await safe_edit(event, "Could not save the reminder. Check DATA_DIR permissions.")
        return
    ctx.reminder_counter = max(ctx.reminder_counter, reminder_id)
    reminder = {
        "id": reminder_id, "chat_id": chat_id, "message_id": message_id, "text": text, "due_at": due_at,
    }
    _schedule_reminder_task(ctx, reminder)
    await safe_edit(event, f"Reminder set for `{format_duration(seconds)}` (ID `{reminder_id}`).")
    await _log(ctx, event, "Pengingat diatur", f"Dalam: `{format_duration(seconds)}` · Teks: {code_value(text, 150)}")


# --- Auto-delete -------------------------------------------------------------

def get_autodelete(db_path: Path, chat_id: int) -> int:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                row = conn.execute(
                    "SELECT seconds FROM chat_autodelete WHERE chat_id = ?", (int(chat_id),),
                ).fetchone()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return 0
    return int(row[0]) if row is not None else 0


def set_autodelete(db_path: Path, chat_id: int, seconds: int | None) -> None:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            if seconds is None:
                conn.execute("DELETE FROM chat_autodelete WHERE chat_id = ?", (int(chat_id),))
            else:
                conn.execute(
                    "INSERT INTO chat_autodelete (chat_id, seconds) VALUES (?, ?) "
                    "ON CONFLICT(chat_id) DO UPDATE SET seconds = excluded.seconds",
                    (int(chat_id), int(seconds)),
                )
    finally:
        conn.close()


async def _handle_autodelete(event: Any, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    chat_id = _chat_id(event)
    if chat_id is None:
        await safe_edit(event, "Could not read this chat's ID.")
        return
    raw = args.strip().lower()
    if not raw or raw == "status":
        seconds = get_autodelete(ctx.config.db_path, chat_id)
        status_text = f"`{seconds}` seconds" if seconds else "`off`"
        await safe_edit(event, f"Auto-delete in this chat is {status_text}.")
        return
    if raw in {"off", "0", "disable"}:
        try:
            set_autodelete(ctx.config.db_path, chat_id, None)
        except (OSError, sqlite3.Error):
            await safe_edit(event, "Could not update auto-delete. Check DATA_DIR permissions.")
            return
        await safe_edit(event, "Auto-delete is now off in this chat.")
        await _log(ctx, event, "Auto-delete dimatikan", f"Chat: `{chat_id}`")
        return
    if not raw.isdigit() or not 1 <= int(raw) <= MAX_AUTODELETE_SECONDS:
        await safe_edit(event, f"Use `{prefix}autodelete <seconds>` (1-{MAX_AUTODELETE_SECONDS}), `off`, or `status`.")
        return
    seconds = int(raw)
    try:
        set_autodelete(ctx.config.db_path, chat_id, seconds)
    except (OSError, sqlite3.Error):
        await safe_edit(event, "Could not update auto-delete. Check DATA_DIR permissions.")
        return
    await safe_edit(event, f"Auto-delete is on: command messages are deleted after `{seconds}` seconds.")
    await _log(ctx, event, "Auto-delete diatur", f"Waktu: `{seconds}` detik · Chat: `{chat_id}`")


def schedule_autodelete(event: Any, ctx: Any) -> None:
    """Delete the command message after the chat's auto-delete delay."""
    chat_id = _chat_id(event)
    delete = getattr(event, "delete", None)
    if chat_id is None or not callable(delete):
        return
    seconds = get_autodelete(ctx.config.db_path, chat_id)
    if seconds <= 0:
        return

    async def _delete_later() -> None:
        await asyncio.sleep(seconds)
        try:
            await delete()
        except Exception as exc:
            logger.debug("Could not auto-delete a command message (%s).", type(exc).__name__)

    task = asyncio.create_task(_delete_later())
    ctx.autodelete_tasks.add(task)
    task.add_done_callback(ctx.autodelete_tasks.discard)


# --- Recurring messages ------------------------------------------------------

def list_recurring(db_path: Path, user_id: int) -> list[dict[str, Any]]:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                rows = conn.execute(
                    "SELECT id, chat_id, text, interval_seconds, next_at FROM recurring_messages "
                    "WHERE user_id = ? ORDER BY id ASC", (int(user_id),),
                ).fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return []
    return [
        {
            "id": int(row[0]), "chat_id": int(row[1]), "text": str(row[2]),
            "interval_seconds": int(row[3]), "next_at": float(row[4]),
        }
        for row in rows
    ]


def add_recurring(db_path: Path, user_id: int, chat_id: int, text: str, interval: int, next_at: float) -> int:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            cur = conn.execute(
                "INSERT INTO recurring_messages (user_id, chat_id, text, interval_seconds, next_at, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (int(user_id), int(chat_id), text, int(interval), float(next_at), time.time()),
            )
            return int(cur.lastrowid)
    finally:
        conn.close()


def delete_recurring(db_path: Path, reminder_id: int, user_id: int) -> bool:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            cur = conn.execute(
                "DELETE FROM recurring_messages WHERE id = ? AND user_id = ?",
                (int(reminder_id), int(user_id)),
            )
            return cur.rowcount > 0
    finally:
        conn.close()


def take_due_recurring(db_path: Path, user_id: int, now: float) -> list[dict[str, Any]]:
    rows = [row for row in list_recurring(db_path, user_id) if row["next_at"] <= now]
    if not rows:
        return []
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            for row in rows:
                conn.execute(
                    "UPDATE recurring_messages SET next_at = ? WHERE id = ?",
                    (float(now) + row["interval_seconds"], row["id"]),
                )
    finally:
        conn.close()
    return rows


async def deliver_due_recurring(ctx: Any, *, now: float | None = None) -> int:
    """Send recurring messages whose next time has arrived."""
    current = time.time() if now is None else now
    rows = take_due_recurring(ctx.config.db_path, ctx.owner_id, current)
    client = getattr(ctx, "client", None)
    send = getattr(client, "send_message", None)
    if not callable(send):
        return 0
    sent = 0
    for row in rows:
        try:
            await asyncio.wait_for(send(row["chat_id"], row["text"]), timeout=15)
            sent += 1
        except Exception as exc:
            logger.warning("Could not send a recurring message (%s).", type(exc).__name__)
    return sent


async def handle_every(event: Any, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    usage = (
        f"Use `{prefix}every <time> <text>`, `{prefix}every list`, or `{prefix}every del <id>`. "
        "Interval: 1 minute to 30 days."
    )
    raw = args.strip()
    db_path = ctx.config.db_path
    if not raw:
        await safe_edit(event, usage)
        return
    first, _, rest = raw.partition(" ")
    action = first.lower()
    if action == "list":
        rows = list_recurring(db_path, ctx.owner_id)
        if not rows:
            await safe_edit(event, "No recurring messages.")
            return
        lines = [f"**Recurring messages ({len(rows)})**"]
        for row in rows[:MAX_RECURRING_MESSAGES]:
            next_time = time.strftime("%d-%m-%Y %H:%M", time.localtime(row["next_at"]))
            clipped = " ".join(row["text"].split())
            if len(clipped) > 80:
                clipped = clipped[:79] + "…"
            lines.append(
                f"• `{row['id']}` — every `{format_duration(row['interval_seconds'])}` "
                f"(next `{next_time}`) — {clipped}"
            )
        await safe_edit(event, "\n".join(lines))
        return
    if action in {"del", "delete", "off", "stop"}:
        if not rest.strip().isdigit():
            await safe_edit(event, usage)
            return
        reminder_id = int(rest.strip())
        removed = delete_recurring(db_path, reminder_id, ctx.owner_id)
        await safe_edit(
            event,
            f"Recurring message `{reminder_id}` deleted." if removed
            else f"Recurring message `{reminder_id}` was not found.",
        )
        return
    try:
        seconds = parse_duration(first)
    except ValueError:
        await safe_edit(event, usage)
        return
    if not MIN_RECURRING_SECONDS <= seconds <= MAX_RECURRING_SECONDS:
        await safe_edit(event, "Use an interval from 1 minute to 30 days.")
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
        if reply is not None:
            text = _reply_text(reply)
        if not text:
            await safe_edit(event, usage)
            return
    chat_id = _chat_id(event)
    if chat_id is None:
        await safe_edit(event, "Could not read this chat's ID.")
        return
    if len(list_recurring(db_path, ctx.owner_id)) >= MAX_RECURRING_MESSAGES:
        await safe_edit(event, f"Only {MAX_RECURRING_MESSAGES} recurring messages are allowed.")
        return
    try:
        reminder_id = add_recurring(
            db_path, ctx.owner_id, chat_id, text, seconds, time.time() + seconds,
        )
    except (OSError, sqlite3.Error):
        await safe_edit(event, "Could not save the recurring message. Check DATA_DIR permissions.")
        return
    await safe_edit(event, f"Recurring message set every `{format_duration(seconds)}` (ID `{reminder_id}`).")
    await _log(ctx, event, "Pesan berulang diatur", f"Interval: `{format_duration(seconds)}` · Teks: {code_value(text, 100)}")


# --- To-do list --------------------------------------------------------------

def list_todos(db_path: Path, user_id: int, *, include_done: bool = False) -> list[dict[str, Any]]:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                query = "SELECT id, chat_id, text, done, created_at FROM todos WHERE user_id = ?"
                params: list[Any] = [int(user_id)]
                if not include_done:
                    query += " AND done = 0"
                query += " ORDER BY done ASC, id ASC"
                rows = conn.execute(query, params).fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return []
    return [
        {"id": int(row[0]), "chat_id": int(row[1]), "text": str(row[2]), "done": bool(row[3])}
        for row in rows
    ]


def add_todo(db_path: Path, user_id: int, chat_id: int, text: str) -> int:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            cur = conn.execute(
                "INSERT INTO todos (user_id, chat_id, text, done, created_at) VALUES (?, ?, ?, 0, ?)",
                (int(user_id), int(chat_id), text[:MAX_TODO_CHARS], time.time()),
            )
            return int(cur.lastrowid)
    finally:
        conn.close()


def set_todo_done(db_path: Path, todo_id: int, user_id: int, done: bool) -> bool:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            cur = conn.execute(
                "UPDATE todos SET done = ? WHERE id = ? AND user_id = ?",
                (1 if done else 0, int(todo_id), int(user_id)),
            )
            return cur.rowcount > 0
    finally:
        conn.close()


def delete_todo(db_path: Path, todo_id: int, user_id: int) -> bool:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            cur = conn.execute(
                "DELETE FROM todos WHERE id = ? AND user_id = ?", (int(todo_id), int(user_id)),
            )
            return cur.rowcount > 0
    finally:
        conn.close()


async def handle_todo(event: Any, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    usage = f"Use `{prefix}todo add <text>`, `{prefix}todo list [all]`, `{prefix}todo done <id>`, or `{prefix}todo del <id>`."
    raw = args.strip()
    db_path = ctx.config.db_path
    first, _, rest = raw.partition(" ")
    action = first.lower()
    if not raw or action == "list":
        include_done = rest.strip().lower() == "all"
        rows = list_todos(db_path, ctx.owner_id, include_done=include_done)
        if not rows:
            await safe_edit(event, "The to-do list is empty." if include_done else "No pending to-dos.")
            return
        lines = [f"**To-do list ({len(rows)})**"]
        for row in rows[:MAX_TODOS_LISTED]:
            mark = "x" if row["done"] else " "
            text = row["text"]
            if len(text) > 160:
                text = text[:159] + "…"
            lines.append(f"• `{row['id']}` [{mark}] {text}")
        if len(rows) > MAX_TODOS_LISTED:
            lines.append(f"…and {len(rows) - MAX_TODOS_LISTED} more.")
        await safe_edit(event, "\n".join(lines))
        return
    if action == "add":
        text = rest.strip()
        if not text:
            getter = getattr(event, "get_reply_message", None)
            reply = None
            if callable(getter):
                try:
                    reply = await getter()
                except Exception:
                    reply = None
            if reply is not None:
                text = _reply_text(reply)
        if not text:
            await safe_edit(event, usage)
            return
        if len(text) > MAX_TODO_CHARS:
            await safe_edit(event, f"Keep a to-do under {MAX_TODO_CHARS} characters.")
            return
        chat_id = _chat_id(event)
        if chat_id is None:
            await safe_edit(event, "Could not read this chat's ID.")
            return
        if len(list_todos(db_path, ctx.owner_id)) >= MAX_TODOS:
            await safe_edit(event, f"Only {MAX_TODOS} pending to-dos are allowed. Finish or delete some first.")
            return
        try:
            todo_id = add_todo(db_path, ctx.owner_id, chat_id, text)
        except (OSError, sqlite3.Error):
            await safe_edit(event, "Could not save the to-do. Check DATA_DIR permissions.")
            return
        await safe_edit(event, f"To-do added (ID `{todo_id}`).")
        return
    if action in {"done", "undo", "del", "delete"}:
        if not rest.strip().isdigit():
            await safe_edit(event, usage)
            return
        todo_id = int(rest.strip())
        if action == "del" or action == "delete":
            removed = delete_todo(db_path, todo_id, ctx.owner_id)
            await safe_edit(event, f"To-do `{todo_id}` deleted." if removed else f"To-do `{todo_id}` was not found.")
            return
        done = action == "done"
        updated = set_todo_done(db_path, todo_id, ctx.owner_id, done)
        if not updated:
            await safe_edit(event, f"To-do `{todo_id}` was not found.")
            return
        await safe_edit(event, f"To-do `{todo_id}` marked as `{'done' if done else 'pending'}`.")
        return
    await safe_edit(event, usage)


# --- Message hook and command router -----------------------------------------

async def handle_extra_message(event: Any, ctx: Any) -> bool:
    """Handle non-command messages for AFK, anti-spam, and per-chat notes."""
    sender_id = getattr(event, "sender_id", None)
    sender = getattr(event, "sender", None)
    if getattr(sender, "bot", False):
        return False
    if sender_id in {ctx.owner_id, ctx.self_id}:
        if isinstance(sender_id, int):
            clear_afk(ctx.config.db_path, sender_id)
        return False
    chat_id = _chat_id(event)
    if chat_id is None:
        return False
    try:
        if await _handle_antispam(event, ctx, sender_id):
            return True
    except (OSError, sqlite3.Error):
        logger.warning("Could not check anti-spam rules.")
    try:
        if sender_id is not None and await _maybe_afk(event, ctx, sender_id):
            return True
    except (OSError, sqlite3.Error):
        logger.warning("Could not check AFK state.")
    try:
        if await _maybe_note(event, ctx, chat_id):
            return True
    except (OSError, sqlite3.Error):
        logger.warning("Could not check chat notes.")
    return False


async def handle_extra_command(event: Any, cmd: str, args: str, ctx: Any) -> None:
    """Handle owner commands for the extra features."""
    if cmd == "afk":
        await _handle_afk(event, args, ctx)
    elif cmd in {"setwelcome", "setgoodbye", "welcome", "goodbye"}:
        await _handle_greeting_command(event, cmd, args, ctx)
    elif cmd in {"antispam", "antilink", "antiforward", "antichannel", "antiflood"}:
        await _handle_antispam_command(event, cmd, args, ctx)
    elif cmd in {"save", "get", "notes", "clear"}:
        await _handle_notes_command(event, cmd, args, ctx)
    elif cmd == "remind":
        await handle_remind(event, args, ctx)
    elif cmd == "every":
        await handle_every(event, args, ctx)
    elif cmd == "todo":
        await handle_todo(event, args, ctx)
    elif cmd == "autodelete":
        await _handle_autodelete(event, args, ctx)
