"""New member verification with inline buttons through the companion bot."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from pathlib import Path
from typing import Any

from .activity_log import log_activity
from .moderation import _edit_permissions

logger = logging.getLogger("userbot.captcha")
DEFAULT_TIMEOUT = 60
MIN_TIMEOUT = 30
MAX_TIMEOUT = 600
SETUP_SQL = (
    "CREATE TABLE IF NOT EXISTS group_captcha ("
    "chat_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0, "
    "timeout_seconds INTEGER NOT NULL DEFAULT 60)",
    "CREATE TABLE IF NOT EXISTS captcha_pending ("
    "chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, expires_at REAL NOT NULL, "
    "message_id INTEGER, PRIMARY KEY(chat_id, user_id))",
)


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _setup(conn: sqlite3.Connection) -> None:
    for statement in SETUP_SQL:
        conn.execute(statement)


def get_captcha(db_path: Path, chat_id: int) -> dict[str, Any]:
    defaults = {"enabled": False, "timeout_seconds": DEFAULT_TIMEOUT}
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                row = conn.execute(
                    "SELECT enabled, timeout_seconds FROM group_captcha WHERE chat_id = ?",
                    (int(chat_id),),
                ).fetchone()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return defaults
    if row is None:
        return defaults
    return {"enabled": bool(row[0]), "timeout_seconds": int(row[1] or DEFAULT_TIMEOUT)}


def set_captcha(db_path: Path, chat_id: int, enabled: bool, timeout_seconds: int = DEFAULT_TIMEOUT) -> None:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            conn.execute(
                "INSERT INTO group_captcha (chat_id, enabled, timeout_seconds) VALUES (?, ?, ?) "
                "ON CONFLICT(chat_id) DO UPDATE SET enabled = excluded.enabled, "
                "timeout_seconds = excluded.timeout_seconds",
                (int(chat_id), int(enabled), int(timeout_seconds)),
            )
    finally:
        conn.close()


def add_pending(db_path: Path, chat_id: int, user_id: int, expires_at: float, message_id: int | None) -> None:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            conn.execute(
                "INSERT INTO captcha_pending (chat_id, user_id, expires_at, message_id) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(chat_id, user_id) DO UPDATE SET expires_at = excluded.expires_at, "
                "message_id = excluded.message_id",
                (int(chat_id), int(user_id), float(expires_at), message_id),
            )
    finally:
        conn.close()


def set_pending_message(db_path: Path, chat_id: int, user_id: int, message_id: int | None) -> None:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                conn.execute(
                    "UPDATE captcha_pending SET message_id = ? WHERE chat_id = ? AND user_id = ?",
                    (message_id, int(chat_id), int(user_id)),
                )
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        pass


def get_pending(db_path: Path, chat_id: int, user_id: int) -> dict[str, Any] | None:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                row = conn.execute(
                    "SELECT * FROM captcha_pending WHERE chat_id = ? AND user_id = ?",
                    (int(chat_id), int(user_id)),
                ).fetchone()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return None
    return dict(row) if row is not None else None


def pending_for_chat(db_path: Path, chat_id: int) -> list[dict[str, Any]]:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                rows = conn.execute(
                    "SELECT * FROM captcha_pending WHERE chat_id = ?", (int(chat_id),),
                ).fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return []
    return [dict(row) for row in rows]


def expired_pending(db_path: Path, now: float) -> list[dict[str, Any]]:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                rows = conn.execute(
                    "SELECT * FROM captcha_pending WHERE expires_at <= ? ORDER BY expires_at ASC",
                    (float(now),),
                ).fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return []
    return [dict(row) for row in rows]


def delete_pending(db_path: Path, chat_id: int, user_id: int) -> bool:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                cur = conn.execute(
                    "DELETE FROM captcha_pending WHERE chat_id = ? AND user_id = ?",
                    (int(chat_id), int(user_id)),
                )
                return cur.rowcount > 0
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return False


def _user_name(user: Any, user_id: int) -> str:
    name = " ".join(
        part for part in (
            str(getattr(user, "first_name", None) or "").strip(),
            str(getattr(user, "last_name", None) or "").strip(),
        ) if part
    ).strip()
    return name or (f"@{user.username}" if getattr(user, "username", None) else f"User {user_id}")


def _mention(name: str, user_id: int) -> str:
    return f"[{name}](tg://user?id={user_id})"


async def handle_captcha_join(event: Any, ctx: Any) -> int:
    """Restrict new group members and send a Verify button."""
    chat_id = getattr(event, "chat_id", None)
    if not isinstance(chat_id, int) or chat_id >= 0:
        return 0
    joined = bool(getattr(event, "user_added", False) or getattr(event, "user_joined", False))
    if not joined:
        return 0
    settings = get_captcha(ctx.config.db_path, chat_id)
    if not settings["enabled"]:
        return 0
    users = list(getattr(event, "users", None) or [])
    if not users:
        return 0
    timeout = settings["timeout_seconds"]
    restricted = 0
    for user in users:
        user_id = getattr(user, "id", None)
        if not isinstance(user_id, int) or user_id in {ctx.owner_id, ctx.self_id} or getattr(user, "bot", False):
            continue
        ok, _error = await _edit_permissions(ctx, chat_id, user_id, send_messages=False)
        if not ok:
            continue
        add_pending(ctx.config.db_path, chat_id, user_id, time.time() + timeout, None)
        name = _user_name(user, user_id)
        text = (
            f"{_mention(name, user_id)}, tap **Verify** within `{timeout}` seconds "
            "or you will be removed from the group."
        )
        buttons = None
        try:
            from telethon import Button

            buttons = [[Button.inline("✅ Verify", f"captcha:verify:{chat_id}:{user_id}".encode("ascii"))]]
        except Exception:
            buttons = None
        bot = getattr(ctx, "magnet_menu_bot", None)
        send = getattr(bot, "send_message", None)
        sent = None
        if callable(send):
            try:
                sent = await asyncio.wait_for(send(chat_id, text, buttons=buttons), timeout=10)
            except Exception as exc:
                logger.warning("Could not send a captcha message (%s).", type(exc).__name__)
        if sent is None:
            # Without a button the member cannot verify, so do not leave them muted.
            await _edit_permissions(ctx, chat_id, user_id, send_messages=True)
            delete_pending(ctx.config.db_path, chat_id, user_id)
            logger.warning("Captcha skipped in %s because the companion bot is unavailable.", chat_id)
            continue
        set_pending_message(ctx.config.db_path, chat_id, user_id, getattr(sent, "id", None))
        restricted += 1
        await log_activity(
            ctx, action="Captcha: anggota baru dibatasi",
            user={"id": user_id, "label": name, "role": "Pengguna"},
            detail=f"Chat: `{chat_id}` · Batas waktu: `{timeout}` detik",
        )
    return restricted


async def _is_admin(ctx: Any, chat_id: int, user_id: int) -> bool:
    client = getattr(ctx, "client", None)
    getter = getattr(client, "get_permissions", None)
    if not callable(getter):
        return False
    try:
        permissions = await asyncio.wait_for(getter(chat_id, user_id), timeout=3)
    except Exception:
        return False
    return bool(getattr(permissions, "is_admin", False) or getattr(permissions, "is_creator", False))


async def handle_captcha_button(event: Any, ctx: Any) -> None:
    """Verify a pending member when the inline button is pressed."""
    try:
        raw = event.data.decode("ascii") if isinstance(event.data, (bytes, bytearray)) else str(event.data)
        prefix, action, chat_text, user_text = raw.split(":")
        chat_id, user_id = int(chat_text), int(user_text)
    except (AttributeError, UnicodeDecodeError, ValueError):
        await event.answer("Invalid captcha button.", alert=True)
        return
    if prefix != "captcha" or action != "verify":
        await event.answer("Invalid captcha button.", alert=True)
        return
    pending = get_pending(ctx.config.db_path, chat_id, user_id)
    if pending is None:
        await event.answer("This verification is no longer active.", alert=True)
        return
    if float(pending["expires_at"]) < time.time():
        await event.answer("This verification has expired.", alert=True)
        return
    clicker = getattr(event, "sender_id", None)
    allowed = clicker == user_id or clicker == ctx.owner_id
    if not allowed and isinstance(clicker, int):
        allowed = await _is_admin(ctx, chat_id, clicker)
    if not allowed:
        await event.answer("Only the new member or a group admin can verify this.", alert=True)
        return
    ok, error = await _edit_permissions(ctx, chat_id, user_id, send_messages=True)
    if not ok:
        await event.answer(f"Could not verify the member ({error}).", alert=True)
        return
    delete_pending(ctx.config.db_path, chat_id, user_id)
    await event.answer("Verified")
    name = f"[User {user_id}](tg://user?id={user_id})"
    try:
        await event.edit(f"✅ Verified: {name}. Welcome!", buttons=None)
    except Exception as exc:
        logger.debug("Could not edit the captcha message (%s).", type(exc).__name__)
    await log_activity(
        ctx, action="Captcha: pengguna terverifikasi",
        user={"id": user_id, "label": f"ID {user_id}", "role": "Pengguna"},
        detail=f"Chat: `{chat_id}` · Oleh: `{clicker}`",
    )


async def run_captcha_expiry(ctx: Any, *, now: float | None = None) -> int:
    """Remove members who did not finish verification in time."""
    current = time.time() if now is None else now
    removed = 0
    for pending in expired_pending(ctx.config.db_path, current):
        chat_id, user_id = int(pending["chat_id"]), int(pending["user_id"])
        delete_pending(ctx.config.db_path, chat_id, user_id)
        ok, error = await _edit_permissions(ctx, chat_id, user_id, view_messages=False)
        if ok:
            await _edit_permissions(ctx, chat_id, user_id, view_messages=True)
            removed += 1
            await log_activity(
                ctx, action="Captcha: pengguna dikeluarkan",
                user={"id": user_id, "label": f"ID {user_id}", "role": "Pengguna"},
                detail=f"Chat: `{chat_id}` · Verifikasi tidak selesai.",
                status="berhasil",
            )
        else:
            logger.warning("Could not remove unverified user %s from %s (%s).", user_id, chat_id, error)
            restored, _unmute_error = await _edit_permissions(ctx, chat_id, user_id, send_messages=True)
            if restored:
                await log_activity(
                    ctx, action="Captcha: gagal mengeluarkan pengguna",
                    user={"id": user_id, "label": f"ID {user_id}", "role": "Pengguna"},
                    detail=f"Chat: `{chat_id}` · Hak kirim dipulihkan agar anggota tidak terkunci.",
                    status="gagal",
                )
    return removed


async def handle_captcha_command(event: Any, args: str, ctx: Any) -> None:
    """Route .captcha on|off|status."""
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    chat_id = getattr(event, "chat_id", None)
    if not isinstance(chat_id, int) or chat_id >= 0:
        await safe_edit(event, "Use this command in a group.")
        return
    raw = args.strip()
    tokens = raw.split()
    action = tokens[0].lower() if tokens else "status"
    settings = get_captcha(ctx.config.db_path, chat_id)
    if action == "on":
        timeout = settings["timeout_seconds"]
        if len(tokens) > 1:
            if not tokens[1].isdigit() or not MIN_TIMEOUT <= int(tokens[1]) <= MAX_TIMEOUT:
                await safe_edit(event, f"Use `{prefix}captcha on [seconds]` with {MIN_TIMEOUT}-{MAX_TIMEOUT} seconds.")
                return
            timeout = int(tokens[1])
        try:
            set_captcha(ctx.config.db_path, chat_id, True, timeout)
        except (OSError, sqlite3.Error):
            await safe_edit(event, "Could not save the captcha setting. Check DATA_DIR permissions.")
            return
        await safe_edit(
            event,
            f"Captcha is on with a `{timeout}` second limit. New members get a Verify button "
            "through the companion bot and are removed if they fail.",
        )
        await log_activity(ctx, action="Captcha diaktifkan", detail=f"Chat: `{chat_id}` · Batas: `{timeout}` detik")
        return
    if action == "off":
        try:
            set_captcha(ctx.config.db_path, chat_id, False, settings["timeout_seconds"])
        except (OSError, sqlite3.Error):
            await safe_edit(event, "Could not save the captcha setting. Check DATA_DIR permissions.")
            return
        for pending in pending_for_chat(ctx.config.db_path, chat_id):
            await _edit_permissions(ctx, chat_id, int(pending["user_id"]), send_messages=True)
            delete_pending(ctx.config.db_path, chat_id, int(pending["user_id"]))
        await safe_edit(event, "Captcha is off in this group. Pending members can send messages again.")
        await log_activity(ctx, action="Captcha dimatikan", detail=f"Chat: `{chat_id}`")
        return
    if not tokens or action == "status":
        state = "on" if settings["enabled"] else "off"
        pending_count = len(pending_for_chat(ctx.config.db_path, chat_id))
        await safe_edit(
            event,
            f"Captcha is `{state}` in this group. Timeout: `{settings['timeout_seconds']}` seconds. "
            f"Pending: `{pending_count}`.",
        )
        return
    await safe_edit(event, f"Use `{prefix}captcha on [seconds]`, `{prefix}captcha off`, or `{prefix}captcha status`.")
