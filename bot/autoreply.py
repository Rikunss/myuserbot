"""Snips ($word replies) and per-chat keyword filters."""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from .storage import resolve_safe_download_path

logger = logging.getLogger("userbot.autoreply")
WORD_PATTERN = re.compile(r"^[\w\-]{1,40}$", re.UNICODE)
SNIP_TRIGGER = re.compile(r"(?<![\w$])\$([\w\-]{1,40})", re.UNICODE)
MAX_LISTED = 40
SETUP_SQL = (
    "CREATE TABLE IF NOT EXISTS snips ("
    "word TEXT PRIMARY KEY, body TEXT NOT NULL, filename TEXT, created_at REAL NOT NULL)",
    "CREATE TABLE IF NOT EXISTS chat_filters ("
    "chat_id INTEGER NOT NULL, word TEXT NOT NULL, body TEXT NOT NULL, filename TEXT, "
    "created_at REAL NOT NULL, PRIMARY KEY(chat_id, word))",
)


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(db_path)


def _setup(conn: sqlite3.Connection) -> None:
    for statement in SETUP_SQL:
        conn.execute(statement)


def normalize_word(text: str) -> str:
    """Normalize a snip or filter keyword, or raise ValueError."""
    word = text.strip().lower()
    if word.startswith("$"):
        word = word[1:]
    if WORD_PATTERN.fullmatch(word) is None:
        raise ValueError("Use 1 to 40 letters, numbers, `_`, or `-` for the word.")
    return word


def _add(table: str, columns: str, values: tuple[Any, ...], conflict: str, db_path: Path) -> None:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            conn.execute(
                f"INSERT INTO {table} ({columns}) VALUES ({', '.join('?' for _ in values)}) "
                f"ON CONFLICT({conflict}) DO UPDATE SET body = excluded.body, "
                "filename = excluded.filename, created_at = excluded.created_at",
                values,
            )
    finally:
        conn.close()


def add_snip(db_path: Path, word: str, body: str, filename: str | None) -> None:
    _add("snips", "word, body, filename, created_at", (word, body, filename, time.time()), "word", db_path)


def add_filter(db_path: Path, chat_id: int, word: str, body: str, filename: str | None) -> None:
    _add(
        "chat_filters", "chat_id, word, body, filename, created_at",
        (chat_id, word, body, filename, time.time()), "chat_id, word", db_path,
    )


def get_snip(db_path: Path, word: str) -> dict[str, Any] | None:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                row = conn.execute(
                    "SELECT word, body, filename FROM snips WHERE word = ?", (word,),
                ).fetchone()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return None
    if row is None:
        return None
    return {"word": str(row[0]), "body": str(row[1]), "filename": row[2]}


def list_snips(db_path: Path) -> list[dict[str, Any]]:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                rows = conn.execute(
                    "SELECT word, body, filename FROM snips ORDER BY word ASC",
                ).fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return []
    return [{"word": str(row[0]), "body": str(row[1]), "filename": row[2]} for row in rows]


def remove_snip(db_path: Path, word: str) -> bool:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            cur = conn.execute("DELETE FROM snips WHERE word = ?", (word,))
            return cur.rowcount > 0
    finally:
        conn.close()


def list_filters(db_path: Path, chat_id: int) -> list[dict[str, Any]]:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                rows = conn.execute(
                    "SELECT word, body, filename FROM chat_filters WHERE chat_id = ? "
                    "ORDER BY created_at ASC, word ASC",
                    (chat_id,),
                ).fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return []
    return [{"word": str(row[0]), "body": str(row[1]), "filename": row[2]} for row in rows]


def remove_filter(db_path: Path, chat_id: int, word: str) -> bool:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            cur = conn.execute(
                "DELETE FROM chat_filters WHERE chat_id = ? AND word = ?", (chat_id, word),
            )
            return cur.rowcount > 0
    finally:
        conn.close()


def _reply_text(reply: Any) -> str:
    for attribute in ("raw_text", "message", "text", "caption"):
        value = getattr(reply, attribute, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _clean_filename(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return value.strip()


def _parse_add_args(args: str) -> tuple[str, str | None]:
    parts = args.strip().split(maxsplit=1)
    if not parts:
        raise ValueError("Enter a word for the snip or filter.")
    word = normalize_word(parts[0])
    filename = _clean_filename(parts[1]) if len(parts) > 1 else None
    if filename == "":
        filename = None
    return word, filename


async def _validate_file(ctx: Any, filename: str | None) -> str | None:
    if filename is None:
        return None
    path = resolve_safe_download_path(ctx.config.download_dir, filename)
    if path is None or not path.is_file():
        raise ValueError(f"File `{filename}` was not found in `{ctx.config.download_dir}`.")
    return filename


async def _send_reply(event: Any, ctx: Any, body: str, filename: str | None) -> None:
    file_path = None
    if filename:
        candidate = resolve_safe_download_path(ctx.config.download_dir, filename)
        if candidate is not None and candidate.is_file():
            file_path = candidate
    text = body if body else (file_path.name if file_path is not None else "")
    reply = getattr(event, "reply", None)
    try:
        if callable(reply):
            if file_path is not None:
                await reply(text, file=file_path)
            else:
                await reply(text)
        else:
            client = getattr(ctx, "client", None)
            send = getattr(client, "send_message", None)
            if callable(send):
                if file_path is not None:
                    await send(event.chat_id, text, file=file_path)
                else:
                    await send(event.chat_id, text)
    except Exception as exc:
        logger.warning("Could not send a snip or filter reply (%s).", type(exc).__name__)


async def handle_autoreply_command(event: Any, cmd: str, args: str, ctx: Any) -> None:
    """Handle snip and filter management commands."""
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    db_path = ctx.config.db_path
    is_snip = cmd in {"addsnip", "remsnip", "listsnip"}
    noun = "snip" if is_snip else "filter"
    sigil = "$" if is_snip else ""

    if cmd in {"listsnip", "listfilter"}:
        if is_snip:
            rows = list_snips(db_path)
        else:
            chat_id = getattr(event, "chat_id", None)
            rows = list_filters(db_path, chat_id) if isinstance(chat_id, int) else []
        if not rows:
            await safe_edit(event, f"No {noun}s saved" + ("" if is_snip else " in this chat") + ".")
            return
        lines = [f"**{noun.title()}s ({len(rows)})**"]
        for row in rows[:MAX_LISTED]:
            preview = " ".join(row["body"].split())
            if len(preview) > 60:
                preview = preview[:59] + "…"
            attach = f" · file `{row['filename']}`" if row["filename"] else ""
            lines.append(f"• `${row['word']}` — {preview or '(no text)'}{attach}")
        if len(rows) > MAX_LISTED:
            lines.append(f"…and {len(rows) - MAX_LISTED} more.")
        await safe_edit(event, "\n".join(lines))
        return

    if cmd in {"remsnip", "remfilter"}:
        try:
            word = normalize_word(args.split()[0] if args.strip() else "")
        except ValueError as exc:
            await safe_edit(event, str(exc))
            return
        try:
            if is_snip:
                removed = remove_snip(db_path, word)
            else:
                chat_id = getattr(event, "chat_id", None)
                if not isinstance(chat_id, int):
                    await safe_edit(event, "Could not read this chat's ID.")
                    return
                removed = remove_filter(db_path, chat_id, word)
        except (OSError, sqlite3.Error):
            await safe_edit(event, f"Could not update {noun}s. Check DATA_DIR permissions.")
            return
        text = (
            f"Removed {noun} `{sigil}{word}`." if removed
            else f"{noun.title()} `{sigil}{word}` was not found" + ("" if is_snip else " in this chat") + "."
        )
        await safe_edit(event, text)
        return

    # addsnip / addfilter
    try:
        word, filename = _parse_add_args(args)
        filename = await _validate_file(ctx, filename)
    except ValueError as exc:
        await safe_edit(event, str(exc))
        return
    getter = getattr(event, "get_reply_message", None)
    reply = None
    if callable(getter):
        try:
            reply = await getter()
        except Exception:
            reply = None
    if reply is None:
        usage = (
            f"Reply to a message with `{prefix}{cmd} <word>`."
            if is_snip else
            f"Reply to a message with `{prefix}{cmd} <word> [file]`."
        )
        await safe_edit(event, usage)
        return
    body = _reply_text(reply)
    if not body and filename is None:
        await safe_edit(
            event,
            f"The replied message has no text. Add a local file name from DOWNLOAD_DIR: "
            f"`{prefix}{cmd} {word} <filename>`.",
        )
        return
    try:
        if is_snip:
            add_snip(db_path, word, body, filename)
        else:
            chat_id = getattr(event, "chat_id", None)
            if not isinstance(chat_id, int):
                await safe_edit(event, "Could not read this chat's ID.")
                return
            add_filter(db_path, chat_id, word, body, filename)
    except (OSError, sqlite3.Error):
        await safe_edit(event, f"Could not save the {noun}. Check DATA_DIR permissions.")
        return
    attach = f" with file `{filename}`" if filename else ""
    await safe_edit(event, f"Saved {noun} `{sigil}{word}`{attach}.")


async def handle_autoreply(event: Any, ctx: Any) -> bool:
    """Trigger $snips for the owner's messages and per-chat filters for others."""
    raw = getattr(event, "raw_text", None)
    if not isinstance(raw, str):
        return False
    text = raw.strip()
    if not text or text.startswith(ctx.config.cmd_prefix):
        return False
    chat_id = getattr(event, "chat_id", None)
    sender_id = getattr(event, "sender_id", None)
    if not isinstance(chat_id, int):
        return False
    sender = getattr(event, "sender", None)
    if getattr(sender, "bot", False):
        return False
    db_path = ctx.config.db_path
    handled = False
    if sender_id in {ctx.owner_id, ctx.self_id}:
        words: list[str] = []
        for match in SNIP_TRIGGER.finditer(text):
            word = match.group(1).lower()
            if word not in words:
                words.append(word)
        for word in words:
            snip = get_snip(db_path, word)
            if snip is None:
                continue
            await _send_reply(event, ctx, snip["body"], snip["filename"])
            handled = True
        return handled
    for row in list_filters(db_path, chat_id):
        pattern = r"(?<!\w)" + re.escape(row["word"]) + r"(?!\w)"
        if re.search(pattern, text, re.I | re.UNICODE):
            await _send_reply(event, ctx, row["body"], row["filename"])
            handled = True
            break
    return handled
