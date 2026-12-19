"""Automation features: auto-forward, auto-download watchers, and anti-delete."""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import time
from collections import deque
from pathlib import Path
from typing import Any

from .activity_log import log_activity, person_label
from .ytdl import DEFAULT_MAX_RESOLUTION, YtdlError, is_explicit_playlist_url, is_youtube_url, is_ytdlp_url, parse_resolution

logger = logging.getLogger("userbot.automation")
MAX_FORWARD_RULES = 20
MAX_AUTODL_URLS = 3
AUTODL_DEDUPE_SECONDS = 600
MAX_ANTIDELETE_CHATS = 30
MAX_ANTIDELETE_MESSAGES = 100
URL_PATTERN = re.compile(r"(https?://[^\s<>\"']+|magnet:\?[^\s<>\"']+)")
MEDIA_ATTRIBUTES = ("media", "document", "photo", "video", "audio", "voice", "sticker", "gif", "video_note")
SETUP_SQL = (
    "CREATE TABLE IF NOT EXISTS auto_forwards ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, source_chat_id INTEGER NOT NULL, "
    "target_chat_id INTEGER NOT NULL, mode TEXT NOT NULL DEFAULT 'copy', "
    "filter_type TEXT NOT NULL DEFAULT 'all', keyword TEXT, created_at REAL NOT NULL, "
    "UNIQUE(source_chat_id, target_chat_id))",
    "CREATE TABLE IF NOT EXISTS antidelete_chats ("
    "chat_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL)",
    "CREATE TABLE IF NOT EXISTS autodl_watchers ("
    "chat_id INTEGER PRIMARY KEY, resolution INTEGER NOT NULL DEFAULT 720, created_at REAL NOT NULL)",
)


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _setup(conn: sqlite3.Connection) -> None:
    for statement in SETUP_SQL:
        conn.execute(statement)


async def resolve_chat_ref(ctx: Any, raw: str, current_chat_id: int | None = None) -> int | None:
    """Resolve 'here', 'me', a numeric ID, or @username into a Telegram chat ID."""
    value = raw.strip()
    if not value:
        return None
    lowered = value.lower()
    if lowered == "here":
        return current_chat_id if isinstance(current_chat_id, int) else None
    if lowered in {"me", "self", "saved"}:
        return ctx.self_id or ctx.owner_id
    if re.fullmatch(r"-?[0-9]{1,19}", value):
        return int(value)
    client = getattr(ctx, "client", None)
    lookup = getattr(client, "get_peer_id", None)
    if callable(lookup):
        try:
            result = await asyncio.wait_for(lookup(value), timeout=10)
            if isinstance(result, int):
                return result
        except Exception:
            pass
    entity_lookup = getattr(client, "get_entity", None)
    if callable(entity_lookup):
        try:
            entity = await asyncio.wait_for(entity_lookup(value), timeout=10)
            entity_id = getattr(entity, "id", None)
            if isinstance(entity_id, int):
                return entity_id
        except Exception:
            pass
    return None


def _has_media(event: Any) -> bool:
    if any(getattr(event, name, None) is not None for name in MEDIA_ATTRIBUTES):
        return True
    message = getattr(event, "message", None)
    return message is not None and any(getattr(message, name, None) is not None for name in MEDIA_ATTRIBUTES)


def _message_text(event: Any) -> str:
    for attribute in ("raw_text", "message", "text", "caption"):
        value = getattr(event, attribute, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    message = getattr(event, "message", None)
    if message is not None and message is not event:
        for attribute in ("message", "text", "caption"):
            value = getattr(message, attribute, None)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


# --- Auto-forward ------------------------------------------------------------

def add_auto_forward(
    db_path: Path, source_chat_id: int, target_chat_id: int,
    mode: str = "copy", filter_type: str = "all", keyword: str | None = None,
) -> int:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            conn.execute(
                "INSERT INTO auto_forwards (source_chat_id, target_chat_id, mode, filter_type, keyword, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(source_chat_id, target_chat_id) DO UPDATE SET "
                "mode = excluded.mode, filter_type = excluded.filter_type, keyword = excluded.keyword",
                (int(source_chat_id), int(target_chat_id), mode, filter_type, keyword, time.time()),
            )
            row = conn.execute(
                "SELECT id FROM auto_forwards WHERE source_chat_id = ? AND target_chat_id = ?",
                (int(source_chat_id), int(target_chat_id)),
            ).fetchone()
    finally:
        conn.close()
    return int(row[0])


def list_auto_forwards(db_path: Path, source_chat_id: int | None = None) -> list[dict[str, Any]]:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                if source_chat_id is None:
                    rows = conn.execute("SELECT * FROM auto_forwards ORDER BY id ASC").fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM auto_forwards WHERE source_chat_id = ? ORDER BY id ASC",
                        (int(source_chat_id),),
                    ).fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return []
    return [dict(row) for row in rows]


def remove_auto_forward(db_path: Path, source_chat_id: int, target_chat_id: int | None = None) -> int:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            if target_chat_id is None:
                cur = conn.execute(
                    "DELETE FROM auto_forwards WHERE source_chat_id = ?", (int(source_chat_id),),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM auto_forwards WHERE source_chat_id = ? AND target_chat_id = ?",
                    (int(source_chat_id), int(target_chat_id)),
                )
            return cur.rowcount
    finally:
        conn.close()


def count_auto_forwards(db_path: Path) -> int:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                row = conn.execute("SELECT COUNT(*) FROM auto_forwards").fetchone()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return 0
    return int(row[0]) if row else 0


def _rule_matches(rule: dict[str, Any], event: Any) -> bool:
    text = _message_text(event)
    has_media = _has_media(event)
    filter_type = rule.get("filter_type") or "all"
    if filter_type == "media" and not has_media:
        return False
    if filter_type == "text" and not text:
        return False
    if not text and not has_media:
        return False
    keyword = rule.get("keyword")
    if keyword and keyword.lower() not in text.lower():
        return False
    return True


async def _run_auto_forward(ctx: Any, rule: dict[str, Any], event: Any, source_chat_id: int) -> bool:
    target = int(rule["target_chat_id"])
    mode = str(rule.get("mode") or "copy")
    text = _message_text(event)
    has_media = _has_media(event)
    client = getattr(ctx, "client", None)
    if client is None:
        return False
    message = getattr(event, "message", None) or event
    try:
        if mode == "forward":
            forward = getattr(client, "forward_messages", None)
            if not callable(forward):
                return False
            await asyncio.wait_for(forward(target, event.id, from_peer=source_chat_id), timeout=30)
        elif mode == "copy":
            send = getattr(client, "send_message", None)
            if not callable(send):
                return False
            if has_media:
                await asyncio.wait_for(send(target, message), timeout=60)
            elif text:
                await asyncio.wait_for(send(target, text), timeout=30)
            else:
                return False
        else:  # upload: download the media and upload it again
            if has_media:
                download = getattr(client, "download_media", None)
                send_file = getattr(client, "send_file", None)
                if not callable(download) or not callable(send_file):
                    return False
                temp_dir = ctx.config.temp_dir / "autoforward"
                temp_dir.mkdir(parents=True, exist_ok=True)
                path = await asyncio.wait_for(download(message, file=str(temp_dir)), timeout=300)
                if not path or not Path(path).is_file():
                    return False
                try:
                    await asyncio.wait_for(
                        send_file(target, str(path), caption=(text[:1024] or None)), timeout=300,
                    )
                finally:
                    Path(path).unlink(missing_ok=True)
            elif text:
                send = getattr(client, "send_message", None)
                if not callable(send):
                    return False
                await asyncio.wait_for(send(target, text), timeout=30)
            else:
                return False
    except Exception as exc:
        logger.warning("Auto-forward to %s failed (%s).", target, type(exc).__name__)
        await log_activity(
            ctx, action="Auto-forward: gagal meneruskan",
            detail=f"Sumber: `{source_chat_id}` · Tujuan: `{target}` · Mode: `{mode}`",
            status="gagal",
        )
        return False
    await log_activity(
        ctx, action="Auto-forward: post diteruskan",
        detail=f"Sumber: `{source_chat_id}` · Tujuan: `{target}` · Mode: `{mode}`",
    )
    return True


def _schedule_task(ctx: Any, coro: Any) -> None:
    task = asyncio.create_task(coro)
    tasks = getattr(ctx, "automation_tasks", None)
    if tasks is None:
        return
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def run_pending_automation(ctx: Any) -> None:
    """Wait for scheduled automation tasks. Used by tests and shutdown helpers."""
    while True:
        tasks = tuple(getattr(ctx, "automation_tasks", ()) or ())
        if not tasks:
            return
        await asyncio.gather(*tasks, return_exceptions=True)


async def _handle_autoforward_message(event: Any, ctx: Any, chat_id: int) -> bool:
    rules = list_auto_forwards(ctx.config.db_path, chat_id)
    if not rules:
        return False
    triggered = False
    for rule in rules:
        if not _rule_matches(rule, event):
            continue
        triggered = True
        _schedule_task(ctx, _run_auto_forward(ctx, rule, event, chat_id))
    return triggered


# --- Auto-download watcher ---------------------------------------------------

def get_autodl_watchers(db_path: Path) -> list[dict[str, Any]]:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                rows = conn.execute("SELECT * FROM autodl_watchers ORDER BY created_at ASC").fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return []
    return [dict(row) for row in rows]


def get_autodl_watcher(db_path: Path, chat_id: int) -> dict[str, Any] | None:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                row = conn.execute(
                    "SELECT * FROM autodl_watchers WHERE chat_id = ?", (int(chat_id),),
                ).fetchone()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return None
    return dict(row) if row is not None else None


def set_autodl_watcher(db_path: Path, chat_id: int, resolution: int) -> None:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            conn.execute(
                "INSERT INTO autodl_watchers (chat_id, resolution, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT(chat_id) DO UPDATE SET resolution = excluded.resolution",
                (int(chat_id), int(resolution), time.time()),
            )
    finally:
        conn.close()


def remove_autodl_watcher(db_path: Path, chat_id: int) -> bool:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            cur = conn.execute("DELETE FROM autodl_watchers WHERE chat_id = ?", (int(chat_id),))
            return cur.rowcount > 0
    finally:
        conn.close()


def extract_urls(text: str) -> list[str]:
    urls: list[str] = []
    for match in URL_PATTERN.finditer(text):
        url = match.group(1).rstrip(".,;:!?)]}>'\"")
        if url and url not in urls:
            urls.append(url)
    return urls


async def queue_auto_download(ctx: Any, url: str, resolution: int = DEFAULT_MAX_RESOLUTION) -> bool:
    """Queue one URL with a progress message in the owner's chat."""
    client = getattr(ctx, "client", None)
    send = getattr(client, "send_message", None)
    if not callable(send):
        return False
    try:
        progress = await asyncio.wait_for(
            send(ctx.owner_id, f"Auto-download: `{url}`", link_preview=False), timeout=15,
        )
    except Exception as exc:
        logger.warning("Could not create an auto-download message (%s).", type(exc).__name__)
        return False
    from .handlers import handle_mirror, handle_yt, safe_edit

    try:
        if is_youtube_url(url) or is_ytdlp_url(url):
            if is_explicit_playlist_url(url):
                return False
            task = await handle_yt(progress, f"{url} {resolution}", ctx, audio_only=False)
        else:
            if ctx.mirror is None:
                return False
            task = await handle_mirror(progress, url, ctx)
    except Exception:
        logger.exception("Auto-download could not start for %s.", url)
        if callable(getattr(progress, "edit", None)):
            await safe_edit(progress, "Auto-download could not start.")
        return False
    if task is None:
        if callable(getattr(progress, "edit", None)):
            await safe_edit(progress, "Auto-download could not start.")
        return False
    await log_activity(
        ctx, action="Auto-download: link masuk antrean",
        detail=f"URL: `{url[:180]}` · Resolusi: `{resolution}p`",
    )
    return True


def _prune_autodl_seen(ctx: Any, now: float) -> None:
    seen = ctx.autodl_seen
    expired = [key for key, stamp in seen.items() if now - stamp > AUTODL_DEDUPE_SECONDS]
    for key in expired:
        seen.pop(key, None)


async def _handle_autodl_message(event: Any, ctx: Any, chat_id: int) -> bool:
    watcher = get_autodl_watcher(ctx.config.db_path, chat_id)
    if watcher is None:
        return False
    text = _message_text(event)
    if not text:
        return False
    now = time.monotonic()
    _prune_autodl_seen(ctx, now)
    queued = False
    for url in extract_urls(text)[:MAX_AUTODL_URLS]:
        if is_youtube_url(url) and is_explicit_playlist_url(url):
            continue
        if not (is_youtube_url(url) or is_ytdlp_url(url) or url.lower().startswith("magnet:") or url.lower().startswith(("http://", "https://"))):
            continue
        key = f"{chat_id}:{url}"
        if key in ctx.autodl_seen:
            continue
        if not (is_youtube_url(url) or is_ytdlp_url(url)) and ctx.mirror is None:
            continue
        ctx.autodl_seen[key] = now
        queued = True
        _schedule_task(ctx, queue_auto_download(ctx, url, int(watcher.get("resolution") or DEFAULT_MAX_RESOLUTION)))
    return queued


# --- Anti-delete -------------------------------------------------------------

def set_antidelete(db_path: Path, chat_id: int, enabled: bool) -> None:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            if enabled:
                conn.execute(
                    "INSERT INTO antidelete_chats (chat_id, enabled, created_at) VALUES (?, 1, ?) "
                    "ON CONFLICT(chat_id) DO UPDATE SET enabled = 1",
                    (int(chat_id), time.time()),
                )
            else:
                conn.execute("DELETE FROM antidelete_chats WHERE chat_id = ?", (int(chat_id),))
    finally:
        conn.close()


def is_antidelete_enabled(db_path: Path, chat_id: int) -> bool:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                row = conn.execute(
                    "SELECT enabled FROM antidelete_chats WHERE chat_id = ?", (int(chat_id),),
                ).fetchone()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return False
    return bool(row[0]) if row is not None else False


def _sender_label(event: Any, sender_id: Any) -> str:
    sender = getattr(event, "sender", None)
    if sender is not None:
        return person_label(sender, sender_id if isinstance(sender_id, int) else None)
    if isinstance(sender_id, int):
        return f"ID {sender_id}"
    return "Pengguna tidak dikenal"


def _chat_label(event: Any, chat_id: int) -> str:
    chat = getattr(event, "chat", None)
    if chat is not None:
        title = str(getattr(chat, "title", None) or "").strip()
        if title:
            return title
        name = " ".join(
            part for part in (
                str(getattr(chat, "first_name", None) or "").strip(),
                str(getattr(chat, "last_name", None) or "").strip(),
            ) if part
        )
        if name:
            return name
    return f"Chat {chat_id}"


async def handle_antidelete_cache(event: Any, ctx: Any) -> None:
    """Keep a small in-memory cache of recent messages in anti-delete chats."""
    chat_id = getattr(event, "chat_id", None)
    message_id = getattr(event, "id", None)
    if not isinstance(chat_id, int) or not isinstance(message_id, int):
        return
    try:
        if not is_antidelete_enabled(ctx.config.db_path, chat_id):
            return
    except (OSError, sqlite3.Error):
        return
    cache = ctx.antidelete_cache
    if chat_id not in cache:
        if len(cache) >= MAX_ANTIDELETE_CHATS:
            cache.pop(next(iter(cache)), None)
        cache[chat_id] = deque(maxlen=MAX_ANTIDELETE_MESSAGES)
    sender_id = getattr(event, "sender_id", None)
    sender = getattr(event, "sender", None)
    label_parts = []
    if sender is not None:
        first = str(getattr(sender, "first_name", None) or "").strip()
        last = str(getattr(sender, "last_name", None) or "").strip()
        label_parts.append(" ".join(part for part in (first, last) if part))
    username = getattr(sender, "username", None) if sender is not None else None
    if username:
        label_parts.append(f"@{username}")
    label = " ".join(part for part in label_parts if part) or _sender_label(event, sender_id)
    cache[chat_id].append({
        "id": message_id,
        "sender_id": sender_id,
        "label": label,
        "text": _message_text(event),
        "has_media": _has_media(event),
        "chat_label": _chat_label(event, chat_id),
        "message": getattr(event, "message", None) or event,
    })


def _pop_deleted_entries(ctx: Any, deleted_ids: list[int], chat_id: int | None) -> list[tuple[int, dict[str, Any]]]:
    found: list[tuple[int, dict[str, Any]]] = []
    wanted = set(deleted_ids)
    cache = ctx.antidelete_cache
    chat_ids = [chat_id] if isinstance(chat_id, int) else list(cache.keys())
    for cid in chat_ids:
        entries = cache.get(cid)
        if not entries:
            continue
        remaining = deque(maxlen=entries.maxlen)
        for entry in entries:
            if entry.get("id") in wanted:
                found.append((cid, entry))
            else:
                remaining.append(entry)
        cache[cid] = remaining
    return found


async def _report_deleted(ctx: Any, chat_id: int, entry: dict[str, Any]) -> bool:
    client = getattr(ctx, "client", None)
    if client is None:
        return False
    target = ctx.log_chat_id or ctx.self_id or ctx.owner_id
    if target is None:
        return False
    text = entry.get("text") or "(media)"
    if len(text) > 3000:
        text = text[:2997] + "..."
    sender_id = entry.get("sender_id")
    report = (
        "**Anti-delete** — pesan dihapus\n"
        f"• Chat: `{entry.get('chat_label') or chat_id}` (`{chat_id}`)\n"
        f"• Pengirim: {entry.get('label') or 'Pengguna'} (`{sender_id}`)\n"
        f"• Teks:\n{text}"
    )
    if entry.get("has_media"):
        download = getattr(client, "download_media", None)
        send_file = getattr(client, "send_file", None)
        if callable(download) and callable(send_file):
            try:
                data = await asyncio.wait_for(download(entry["message"], file=bytes), timeout=15)
                if isinstance(data, (bytes, bytearray)) and data:
                    media_dir = ctx.config.temp_dir / "antidelete"
                    media_dir.mkdir(parents=True, exist_ok=True)
                    path = media_dir / f"deleted-{entry.get('id')}.bin"
                    path.write_bytes(bytes(data))
                    try:
                        await asyncio.wait_for(
                            send_file(target, str(path), caption=report[:1024]), timeout=60,
                        )
                        return True
                    finally:
                        path.unlink(missing_ok=True)
            except Exception as exc:
                logger.debug("Could not rescue deleted media (%s).", type(exc).__name__)
        report += "\n(Media tidak dapat disimpan.)"
    send = getattr(client, "send_message", None)
    if not callable(send):
        return False
    try:
        await asyncio.wait_for(send(target, report, link_preview=False), timeout=15)
    except Exception as exc:
        logger.warning("Could not send an anti-delete report (%s).", type(exc).__name__)
        return False
    return True


async def handle_message_deleted(event: Any, ctx: Any) -> int:
    """Send cached copies of deleted messages to the log chat or Saved Messages."""
    raw_ids = getattr(event, "deleted_ids", None) or []
    deleted_ids = [int(value) for value in raw_ids if isinstance(value, int)]
    if not deleted_ids:
        return 0
    chat_id = getattr(event, "chat_id", None)
    entries = _pop_deleted_entries(ctx, deleted_ids, chat_id if isinstance(chat_id, int) else None)
    sent = 0
    for cid, entry in entries:
        if await _report_deleted(ctx, cid, entry):
            sent += 1
    return sent


# --- Message hook and commands ----------------------------------------------

async def handle_automation_message(event: Any, ctx: Any) -> bool:
    """Forward matching posts and queue links from watched chats."""
    chat_id = getattr(event, "chat_id", None)
    if not isinstance(chat_id, int):
        return False
    triggered = False
    try:
        if await _handle_autoforward_message(event, ctx, chat_id):
            triggered = True
    except (OSError, sqlite3.Error):
        logger.warning("Could not check auto-forward rules.")
    try:
        if await _handle_autodl_message(event, ctx, chat_id):
            triggered = True
    except (OSError, sqlite3.Error):
        logger.warning("Could not check auto-download watchers.")
    return triggered


async def _log(ctx: Any, action: str, detail: str) -> None:
    await log_activity(ctx, action=action, detail=detail)


async def _handle_autoforward_command(event: Any, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    db_path = ctx.config.db_path
    usage = (
        f"Use `{prefix}autoforward <source> <target> [copy|forward|upload] [all|media|text] "
        f"[--keyword word]`, `{prefix}autoforward list`, or `{prefix}autoforward off <source>`."
    )
    raw = args.strip()
    tokens = raw.split()
    if not raw or (tokens and tokens[0].lower() == "list"):
        rules = list_auto_forwards(db_path)
        if not rules:
            await safe_edit(event, "No auto-forward rules are set.")
            return
        lines = [f"**Auto-forward rules ({len(rules)})**"]
        for rule in rules[:MAX_FORWARD_RULES]:
            keyword = f" · keyword `{rule['keyword']}`" if rule.get("keyword") else ""
            lines.append(
                f"• `{rule['source_chat_id']}` → `{rule['target_chat_id']}` · "
                f"`{rule['mode']}` · `{rule['filter_type']}`{keyword}"
            )
        await safe_edit(event, "\n".join(lines))
        return
    if tokens[0].lower() == "off":
        source = await resolve_chat_ref(ctx, tokens[1], getattr(event, "chat_id", None)) if len(tokens) > 1 else getattr(event, "chat_id", None)
        if not isinstance(source, int):
            await safe_edit(event, usage)
            return
        removed = remove_auto_forward(db_path, source)
        await safe_edit(event, f"Removed `{removed}` auto-forward rule(s) for `{source}`." if removed else f"No auto-forward rule for `{source}`.")
        if removed:
            await _log(ctx, "Auto-forward dihapus", f"Sumber: `{source}` · Jumlah: `{removed}`")
        return
    if len(tokens) < 2:
        await safe_edit(event, usage)
        return
    source = await resolve_chat_ref(ctx, tokens[0], getattr(event, "chat_id", None))
    target = await resolve_chat_ref(ctx, tokens[1], getattr(event, "chat_id", None))
    if not isinstance(source, int) or not isinstance(target, int):
        await safe_edit(event, "Use numeric chat IDs, `here`, `me`, or @username for source and target.")
        return
    if source == target:
        await safe_edit(event, "The source and target chats must be different.")
        return
    mode = "copy"
    filter_type = "all"
    keyword: str | None = None
    index = 2
    while index < len(tokens):
        token = tokens[index]
        lowered = token.lower()
        if lowered == "--keyword" and index + 1 < len(tokens):
            keyword = tokens[index + 1][:100]
            index += 2
            continue
        if lowered in {"copy", "forward", "upload"}:
            mode = lowered
        elif lowered in {"all", "media", "text"}:
            filter_type = lowered
        else:
            await safe_edit(event, usage)
            return
        index += 1
    existing = list_auto_forwards(db_path, source)
    if count_auto_forwards(db_path) >= MAX_FORWARD_RULES and not any(int(r["target_chat_id"]) == target for r in existing):
        await safe_edit(event, f"Only {MAX_FORWARD_RULES} auto-forward rules are allowed.")
        return
    add_auto_forward(db_path, source, target, mode, filter_type, keyword)
    await safe_edit(
        event,
        f"Auto-forward saved: `{source}` → `{target}` (`{mode}`, `{filter_type}`)"
        + (f", keyword `{keyword}`" if keyword else "") + ".",
    )
    await _log(ctx, "Auto-forward diatur", f"Sumber: `{source}` · Tujuan: `{target}` · Mode: `{mode}` · Filter: `{filter_type}`")


async def _handle_antidelete_command(event: Any, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    chat_id = getattr(event, "chat_id", None)
    if not isinstance(chat_id, int):
        await safe_edit(event, "Could not read this chat's ID.")
        return
    raw = args.strip().lower()
    if raw == "on":
        set_antidelete(ctx.config.db_path, chat_id, True)
        await safe_edit(event, "Anti-delete is on in this chat. Deleted messages go to the log chat or Saved Messages.")
        await _log(ctx, "Anti-delete diaktifkan", f"Chat: `{chat_id}`")
    elif raw == "off":
        set_antidelete(ctx.config.db_path, chat_id, False)
        ctx.antidelete_cache.pop(chat_id, None)
        await safe_edit(event, "Anti-delete is off in this chat.")
        await _log(ctx, "Anti-delete dimatikan", f"Chat: `{chat_id}`")
    elif not raw or raw == "status":
        enabled = is_antidelete_enabled(ctx.config.db_path, chat_id)
        cached = len(ctx.antidelete_cache.get(chat_id, ()))
        await safe_edit(event, f"Anti-delete is `{'on' if enabled else 'off'}` in this chat. Cached messages: `{cached}`.")
    else:
        await safe_edit(event, f"Use `{prefix}antidelete on`, `off`, or `status`.")


async def _handle_autodl_command(event: Any, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    db_path = ctx.config.db_path
    current_chat = getattr(event, "chat_id", None)
    usage = f"Use `{prefix}autodl <chat> [resolution]`, `{prefix}autodl list`, or `{prefix}autodl off [chat]`."
    raw = args.strip()
    tokens = raw.split()
    if not raw or (tokens and tokens[0].lower() == "list"):
        watchers = get_autodl_watchers(db_path)
        if not watchers:
            await safe_edit(event, "No auto-download watchers are set.")
            return
        lines = [f"**Auto-download watchers ({len(watchers)})**"]
        for watcher in watchers:
            lines.append(f"• `{watcher['chat_id']}` — resolution `{watcher['resolution']}p`")
        await safe_edit(event, "\n".join(lines))
        return
    if tokens[0].lower() == "off":
        chat_ref = tokens[1] if len(tokens) > 1 else "here"
        chat_id = await resolve_chat_ref(ctx, chat_ref, current_chat)
        if not isinstance(chat_id, int):
            await safe_edit(event, usage)
            return
        removed = remove_autodl_watcher(db_path, chat_id)
        await safe_edit(event, f"Auto-download watcher removed for `{chat_id}`." if removed else f"No auto-download watcher for `{chat_id}`.")
        return
    if len(tokens) > 2:
        await safe_edit(event, usage)
        return
    chat_id = await resolve_chat_ref(ctx, tokens[0], current_chat)
    if not isinstance(chat_id, int):
        await safe_edit(event, "Use a numeric chat ID, `here`, `me`, or @username.")
        return
    resolution = DEFAULT_MAX_RESOLUTION
    if len(tokens) == 2:
        try:
            resolution = parse_resolution(tokens[1])
        except YtdlError as exc:
            await safe_edit(event, str(exc))
            return
    set_autodl_watcher(db_path, chat_id, resolution)
    await safe_edit(event, f"Auto-download is on for `{chat_id}`: links are queued at `{resolution}p`.")
    await _log(ctx, "Auto-download diatur", f"Chat: `{chat_id}` · Resolusi: `{resolution}p`")


async def handle_automation_command(event: Any, cmd: str, args: str, ctx: Any) -> None:
    """Route owner commands for automation features."""
    if cmd == "autoforward":
        await _handle_autoforward_command(event, args, ctx)
    elif cmd == "antidelete":
        await _handle_antidelete_command(event, args, ctx)
    elif cmd == "autodl":
        await _handle_autodl_command(event, args, ctx)
