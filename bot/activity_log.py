"""Detailed activity logging sent to the chat chosen with .setlog."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger("userbot.activity")
DAY_NAMES = ("Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu")
LOG_CHAT_KEY = "log_chat_id"
ACTIVITY_TIMEOUT = 10
SETTINGS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS bot_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
"""


def _clip(text: Any, limit: int = 200) -> str:
    clean = " ".join(str(text).split())
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


def code_value(text: Any, limit: int = 200) -> str:
    """Return text safe to place inside a Markdown code span."""
    return f"`{_clip(text, limit).replace('`', chr(39))}`"


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(db_path)


def load_log_chat(db_path: Path) -> int | None:
    """Load the saved activity log chat ID, if any."""
    try:
        conn = _connect(db_path)
        try:
            with conn:
                conn.execute(SETTINGS_TABLE_SQL)
                row = conn.execute(
                    "SELECT value FROM bot_settings WHERE key = ?", (LOG_CHAT_KEY,),
                ).fetchone()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return None
    if row is None:
        return None
    try:
        value = int(row[0])
    except (TypeError, ValueError):
        return None
    return value or None


def save_log_chat(db_path: Path, chat_id: int | None) -> None:
    """Store or clear the activity log chat ID in the state database."""
    conn = _connect(db_path)
    try:
        with conn:
            conn.execute(SETTINGS_TABLE_SQL)
            if chat_id is None:
                conn.execute("DELETE FROM bot_settings WHERE key = ?", (LOG_CHAT_KEY,))
            else:
                conn.execute(
                    "INSERT INTO bot_settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (LOG_CHAT_KEY, str(int(chat_id))),
                )
    finally:
        conn.close()


def person_label(entity: Any, user_id: int | None) -> str:
    """Show a user's name, username, and Telegram ID."""
    name = ""
    username = None
    if entity is not None:
        parts = [
            str(getattr(entity, "first_name", None) or "").strip(),
            str(getattr(entity, "last_name", None) or "").strip(),
        ]
        name = " ".join(part for part in parts if part).strip()
        name = name or str(getattr(entity, "title", None) or "").strip()
        username = getattr(entity, "username", None)
    if name and username:
        label = f"{name} (@{username})"
    elif name:
        label = name
    elif username:
        label = f"@{username}"
    else:
        label = "Nama tidak tersedia"
    if user_id is not None:
        label += f" · ID {user_id}"
    return label


def chat_type_name(entity: Any) -> str:
    if entity is None:
        return "Tidak diketahui"
    kind = type(entity).__name__
    if kind == "Chat":
        return "Grup"
    if kind == "Channel":
        return "Supergrup" if getattr(entity, "megagroup", False) else "Channel"
    if kind == "User":
        return "Bot" if getattr(entity, "bot", False) else "Pribadi"
    return "Tidak diketahui"


def chat_label(entity: Any, chat_id: int | None) -> str:
    """Show a chat's name, type, and Telegram ID."""
    title = ""
    username = None
    if entity is not None:
        title = str(getattr(entity, "title", None) or "").strip()
        if not title:
            parts = [
                str(getattr(entity, "first_name", None) or "").strip(),
                str(getattr(entity, "last_name", None) or "").strip(),
            ]
            title = " ".join(part for part in parts if part).strip()
        username = getattr(entity, "username", None)
    if title and username:
        label = f"{title} (@{username})"
    elif title:
        label = title
    elif username:
        label = f"@{username}"
    else:
        label = "Tanpa nama"
    kind = chat_type_name(entity)
    if kind != "Tidak diketahui":
        label += f" · {kind}"
    if chat_id is not None:
        label += f" · ID {chat_id}"
    return label


async def _safe_call(func: Any, timeout: float = 3.0) -> Any:
    try:
        return await asyncio.wait_for(func(), timeout=timeout)
    except Exception:
        return None


async def event_user_info(ctx: Any, event: Any, *, role: str | None = None) -> dict[str, Any]:
    """Describe the user behind a command or task event."""
    scope = None
    try:
        from .handlers import delegated_task_scope

        scope = delegated_task_scope(event)
    except Exception:
        scope = None
    sender_id = getattr(event, "sender_id", None)
    if scope is not None:
        user_id = scope.user_id
        role = role or "Pengguna delegasi"
    else:
        user_id = sender_id if isinstance(sender_id, int) else None
        if user_id in {ctx.owner_id, ctx.self_id}:
            role = role or "Owner"
    cache = getattr(ctx, "activity_cache", None)
    label = cache.get(user_id) if cache is not None and user_id is not None else None
    if label is None:
        entity = None
        try:
            entity = getattr(event, "sender", None)
        except Exception:
            entity = None
        if entity is None:
            getter = getattr(event, "get_sender", None)
            if callable(getter):
                entity = await _safe_call(getter)
        if entity is None and user_id is not None:
            client = getattr(ctx, "client", None)
            lookup = getattr(client, "get_entity", None)
            if callable(lookup):
                entity = await _safe_call(lambda: lookup(user_id))
        label = person_label(entity, user_id)
        if cache is not None and user_id is not None and entity is not None:
            cache[user_id] = label
    return {"id": user_id, "label": label, "role": role or "Pengguna"}


async def event_chat_info(ctx: Any, event: Any) -> dict[str, Any]:
    """Describe the chat where a command or task event happened."""
    chat_id = getattr(event, "chat_id", None)
    entity = None
    try:
        entity = getattr(event, "chat", None)
    except Exception:
        entity = None
    if entity is None:
        getter = getattr(event, "get_chat", None)
        if callable(getter):
            entity = await _safe_call(getter)
    if entity is None and isinstance(chat_id, int):
        client = getattr(ctx, "client", None)
        lookup = getattr(client, "get_entity", None)
        if callable(lookup):
            entity = await _safe_call(lambda: lookup(chat_id))
    return {
        "id": chat_id,
        "label": chat_label(entity, chat_id if isinstance(chat_id, int) else None),
    }


def format_activity(
    *,
    action: str,
    user: dict[str, Any] | None = None,
    chat: dict[str, Any] | None = None,
    detail: str = "",
    status: str = "berhasil",
    when: float | None = None,
) -> str:
    """Format one detailed activity log message."""
    local = time.localtime(time.time() if when is None else when)
    stamp = f"{DAY_NAMES[local.tm_wday]}, {time.strftime('%d-%m-%Y %H:%M:%S', local)}"
    lines = ["📋 **Log Aktivitas Userbot**", f"🕒 Waktu: `{stamp}`"]
    if user and user.get("label"):
        lines.append(f"👤 Pengguna: {code_value(user['label'], 120)}")
        if user.get("role"):
            lines.append(f"🎭 Peran: {code_value(user['role'], 40)}")
    if chat and chat.get("label"):
        lines.append(f"💬 Chat: {code_value(chat['label'], 120)}")
    lines.append(f"⚡ Aktivitas: {code_value(action, 150)}")
    if detail:
        lines.append(f"📝 Detail: {detail}")
    lines.append(f"🔖 Status: {code_value(status, 40)}")
    return "\n".join(lines)


async def send_activity(ctx: Any, text: str) -> bool:
    """Send one activity message to the configured log chat."""
    target = getattr(ctx, "log_chat_id", None)
    client = getattr(ctx, "client", None)
    send = getattr(client, "send_message", None)
    if target is None or not callable(send):
        return False
    try:
        await asyncio.wait_for(
            send(target, text, link_preview=False), timeout=ACTIVITY_TIMEOUT,
        )
    except (Exception, asyncio.CancelledError) as exc:
        logger.warning(
            "Could not send an activity log to chat %s (%s).", target, type(exc).__name__,
        )
        return False
    return True


async def log_activity(
    ctx: Any,
    *,
    action: str,
    user: dict[str, Any] | None = None,
    chat: dict[str, Any] | None = None,
    detail: str = "",
    status: str = "berhasil",
    when: float | None = None,
) -> bool:
    """Write one activity to the log file and, when set, the log chat."""
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() if when is None else when))
    user_label = (user or {}).get("label") or "-"
    plain_detail = " ".join(str(detail).split())
    logger.info(
        "Activity | %s | user=%s | action=%s | detail=%s | status=%s",
        stamp, user_label, _clip(action, 150), _clip(plain_detail, 300), status,
    )
    if getattr(ctx, "log_chat_id", None) is None:
        return False
    text = format_activity(
        action=action, user=user, chat=chat, detail=detail, status=status, when=when,
    )
    return await send_activity(ctx, text)


async def log_command(
    event: Any, ctx: Any, cmd: str, args: str, *, allowed: bool, role: str,
) -> None:
    """Log one incoming bot command with its sender and chat details."""
    prefix = ctx.config.cmd_prefix
    raw = str(getattr(event, "raw_text", None) or "").strip()
    logger.info(
        "Command | %s | user_id=%s | chat_id=%s | command=%s%s | args=%s | status=%s",
        time.strftime("%Y-%m-%d %H:%M:%S"),
        getattr(event, "sender_id", None),
        getattr(event, "chat_id", None),
        prefix,
        cmd,
        _clip(args, 200),
        "allowed" if allowed else "denied",
    )
    if getattr(ctx, "log_chat_id", None) is None:
        return
    user = await event_user_info(ctx, event, role=role)
    chat = await event_chat_info(ctx, event)
    detail = f"Teks: {code_value(raw, 300)}"
    if args:
        detail += f" · Argumen: {code_value(args, 200)}"
    message_id = getattr(event, "id", None)
    if isinstance(message_id, int):
        detail += f" · ID pesan: `{message_id}`"
    if not allowed:
        detail += " · Pengguna tidak punya akses untuk perintah ini."
    await log_activity(
        ctx,
        action=f"Perintah {prefix}{cmd}",
        user=user,
        chat=chat,
        detail=detail,
        status="diterima" if allowed else "ditolak",
    )


async def log_task_queued(ctx: Any, event: Any, task: Any) -> None:
    """Log a new task added to the queue."""
    if getattr(ctx, "log_chat_id", None) is None:
        return
    user = await event_user_info(ctx, event) if event is not None else None
    chat = await event_chat_info(ctx, event) if event is not None else None
    source = _clip(getattr(task, "source", "") or "", 200)
    detail = f"ID tugas: `{task.id}` · Jenis: `{task.kind}`"
    if source:
        detail += f" · Sumber: {code_value(source, 200)}"
    await log_activity(
        ctx, action="Tugas ditambahkan ke antrean", user=user, chat=chat,
        detail=detail, status="dalam antrean",
    )


async def log_task_finished(ctx: Any, event: Any, task: Any, summary: str) -> None:
    """Log a task that completed, failed, or was cancelled."""
    if getattr(ctx, "log_chat_id", None) is None:
        return
    status = str(getattr(task, "status", "") or "")
    action = {
        "completed": "Tugas selesai",
        "failed": "Tugas gagal",
        "cancelled": "Tugas dibatalkan",
    }.get(status, "Tugas berakhir")
    user = await event_user_info(ctx, event) if event is not None else None
    chat = await event_chat_info(ctx, event) if event is not None else None
    detail = (
        f"ID tugas: `{task.id}` · Jenis: `{task.kind}` · "
        f"Ringkasan: {code_value(summary or '-', 300)}"
    )
    error = str(getattr(task, "error", "") or "")
    if status == "failed" and error:
        detail += f" · Error: {code_value(error, 300)}"
    await log_activity(
        ctx, action=action, user=user, chat=chat, detail=detail, status=status or "selesai",
    )


async def handle_setlog(event: Any, args: str, ctx: Any) -> None:
    """Handle .setlog to send activity logs to the current chat."""
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    action = args.strip().lower()
    if action in {"off", "stop", "disable", "clear", "reset"}:
        try:
            save_log_chat(ctx.config.db_path, None)
        except (OSError, sqlite3.Error):
            await safe_edit(event, "Could not update the log setting. Check DATA_DIR permissions.")
            return
        ctx.log_chat_id = None
        await safe_edit(
            event,
            f"Activity log disabled. Send `{prefix}setlog` in a chat to enable it again.",
        )
        return
    if action in {"status", "info"}:
        if getattr(ctx, "log_chat_id", None) is None:
            await safe_edit(event, f"Activity log is off. Send `{prefix}setlog` in the target chat.")
        else:
            await safe_edit(event, f"Activity log is sent to chat ID `{ctx.log_chat_id}`.")
        return
    if action:
        await safe_edit(event, f"Use `{prefix}setlog`, `{prefix}setlog off`, or `{prefix}setlog status`.")
        return

    chat_id = getattr(event, "chat_id", None)
    if not isinstance(chat_id, int) or chat_id == 0:
        await safe_edit(event, "Could not read this chat's ID.")
        return
    client = getattr(ctx, "client", None)
    if not callable(getattr(client, "send_message", None)):
        await safe_edit(event, "Telegram is unavailable.")
        return

    previous = getattr(ctx, "log_chat_id", None)
    ctx.log_chat_id = chat_id
    user = await event_user_info(ctx, event, role="Owner")
    chat = await event_chat_info(ctx, event)
    text = format_activity(
        action=f"Log aktivitas diaktifkan ({prefix}setlog)",
        user=user,
        chat=chat,
        detail="Semua aktivitas bot akan dikirim ke chat ini.",
        status="berhasil",
    )
    if not await send_activity(ctx, text):
        ctx.log_chat_id = previous
        await safe_edit(
            event, "Could not send a message to this chat. Make sure the userbot can post here.",
        )
        return
    try:
        save_log_chat(ctx.config.db_path, chat_id)
    except (OSError, sqlite3.Error):
        ctx.log_chat_id = previous
        await safe_edit(event, "Could not save the log setting. Check DATA_DIR permissions.")
        return
    await safe_edit(
        event,
        f"Activity log is now sent to this chat (`{chat_id}`). "
        f"Turn it off with `{prefix}setlog off`.",
    )
