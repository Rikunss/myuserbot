"""RSS and Atom feed watcher that posts new entries to Telegram."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import sqlite3
import time
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from .activity_log import log_activity
from .automation import queue_auto_download, resolve_chat_ref
from .ytdl import is_explicit_playlist_url, is_youtube_url

logger = logging.getLogger("userbot.rss")
MAX_FEEDS = 10
MAX_FEED_BYTES = 512 * 1024
MAX_SEEN_PER_FEED = 200
MAX_ITEMS_PER_POLL = 20
FEED_USER_AGENT = "Mozilla/5.0 (compatible; TelegramUserbotRSS/1.0)"
SETUP_SQL = (
    "CREATE TABLE IF NOT EXISTS rss_feeds ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT NOT NULL UNIQUE, chat_id INTEGER NOT NULL, "
    "auto_download INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL)",
    "CREATE TABLE IF NOT EXISTS rss_seen ("
    "feed_id INTEGER NOT NULL, item_id TEXT NOT NULL, seen_at REAL NOT NULL, "
    "PRIMARY KEY(feed_id, item_id))",
)


class RssError(ValueError):
    """Raised when a feed cannot be read or parsed."""


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _setup(conn: sqlite3.Connection) -> None:
    for statement in SETUP_SQL:
        conn.execute(statement)


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _parse_feed_bytes(data: bytes) -> list[dict[str, str]]:
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise RssError("The feed is not valid XML.") from exc
    items: list[dict[str, str]] = []
    for element in root.iter():
        if _local_name(element.tag) != "item" and _local_name(element.tag) != "entry":
            continue
        fields: dict[str, str] = {}
        link = ""
        for child in element:
            name = _local_name(child.tag)
            if name == "link":
                href = child.attrib.get("href")
                if href and (not link or child.attrib.get("rel", "alternate") == "alternate"):
                    link = href.strip()
                elif child.text and child.text.strip() and not link:
                    link = child.text.strip()
            elif name in {"title", "id", "guid", "updated", "published"}:
                text = "".join(child.itertext()).strip()
                if text and name not in fields:
                    fields[name] = text
        title = fields.get("title") or "(no title)"
        identifier = fields.get("id") or fields.get("guid") or link or hashlib.sha1(title.encode("utf-8")).hexdigest()
        items.append({"id": identifier[:300], "title": title[:300], "link": link[:1000]})
        if len(items) >= 50:
            break
    if not items:
        raise RssError("The feed has no entries.")
    return items


def _fetch_feed_sync(url: str) -> list[dict[str, str]]:
    request = urllib.request.Request(url, headers={"User-Agent": FEED_USER_AGENT})
    with urllib.request.urlopen(request, timeout=15) as response:
        data = response.read(MAX_FEED_BYTES + 1)
    if len(data) > MAX_FEED_BYTES:
        raise RssError("The feed is larger than 512 KiB.")
    return _parse_feed_bytes(data)


async def fetch_feed(url: str) -> list[dict[str, str]]:
    """Fetch and parse one RSS or Atom feed in a worker thread."""
    try:
        return await asyncio.to_thread(_fetch_feed_sync, url)
    except RssError:
        raise
    except Exception as exc:
        raise RssError(f"Could not fetch the feed ({type(exc).__name__}).") from exc


def list_feeds(db_path: Path) -> list[dict[str, Any]]:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                rows = conn.execute("SELECT * FROM rss_feeds ORDER BY id ASC").fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return []
    return [dict(row) for row in rows]


def add_feed(db_path: Path, url: str, chat_id: int, auto_download: bool) -> int:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            cur = conn.execute(
                "INSERT INTO rss_feeds (url, chat_id, auto_download, created_at) VALUES (?, ?, ?, ?)",
                (url, int(chat_id), int(auto_download), time.time()),
            )
            return int(cur.lastrowid)
    finally:
        conn.close()


def remove_feed(db_path: Path, feed_id: int) -> bool:
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            conn.execute("DELETE FROM rss_seen WHERE feed_id = ?", (int(feed_id),))
            cur = conn.execute("DELETE FROM rss_feeds WHERE id = ?", (int(feed_id),))
            return cur.rowcount > 0
    finally:
        conn.close()


def _seen_ids(db_path: Path, feed_id: int) -> set[str]:
    try:
        conn = _connect(db_path)
        try:
            with conn:
                _setup(conn)
                rows = conn.execute(
                    "SELECT item_id FROM rss_seen WHERE feed_id = ?", (int(feed_id),),
                ).fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return set()
    return {str(row[0]) for row in rows}


def mark_seen(db_path: Path, feed_id: int, item_ids: list[str]) -> None:
    if not item_ids:
        return
    conn = _connect(db_path)
    try:
        with conn:
            _setup(conn)
            now = time.time()
            conn.executemany(
                "INSERT OR IGNORE INTO rss_seen (feed_id, item_id, seen_at) VALUES (?, ?, ?)",
                [(int(feed_id), str(item_id), now) for item_id in item_ids],
            )
            conn.execute(
                "DELETE FROM rss_seen WHERE feed_id = ? AND item_id NOT IN ("
                "SELECT item_id FROM rss_seen WHERE feed_id = ? ORDER BY seen_at DESC LIMIT ?)",
                (int(feed_id), int(feed_id), MAX_SEEN_PER_FEED),
            )
    finally:
        conn.close()


async def poll_rss_feeds(ctx: Any) -> int:
    """Check all feeds and post new entries. Returns the number handled."""
    db_path = ctx.config.db_path
    client = getattr(ctx, "client", None)
    send = getattr(client, "send_message", None)
    handled = 0
    for feed in list_feeds(db_path):
        try:
            items = await fetch_feed(str(feed["url"]))
        except Exception as exc:
            logger.warning("Could not read RSS feed %s (%s).", feed.get("url"), type(exc).__name__)
            continue
        seen = _seen_ids(db_path, int(feed["id"]))
        new_items = [item for item in reversed(items)] if len(items) <= MAX_ITEMS_PER_POLL else list(reversed(items))[-MAX_ITEMS_PER_POLL:]
        for item in new_items:
            if item["id"] in seen:
                continue
            seen.add(item["id"])
            mark_seen(db_path, int(feed["id"]), [item["id"]])
            link = item.get("link") or ""
            queued = False
            if bool(feed.get("auto_download")) and link and is_youtube_url(link) and not is_explicit_playlist_url(link):
                try:
                    queued = await queue_auto_download(ctx, link)
                except Exception:
                    logger.exception("RSS auto-download failed for %s.", link)
            if queued:
                handled += 1
                continue
            if not link and not callable(send):
                continue
            text = f"**{item['title'][:250]}**"
            if link:
                text += f"\n{link}"
            try:
                if link and callable(send):
                    await asyncio.wait_for(send(int(feed["chat_id"]), text, link_preview=False), timeout=15)
                else:
                    logger.info("RSS entry without link or Telegram: %s", item["title"])
                    continue
            except Exception as exc:
                logger.warning("Could not post an RSS entry (%s).", type(exc).__name__)
                continue
            handled += 1
    if handled:
        await log_activity(ctx, action="RSS: entri baru dikirim", detail=f"Jumlah: `{handled}`")
    return handled


async def _handle_add(event: Any, tokens: list[str], ctx: Any) -> None:
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    if len(tokens) < 2 or not tokens[1].lower().startswith(("http://", "https://")):
        await safe_edit(event, f"Use `{prefix}rss add <url> [chat] [--download]`.")
        return
    url = tokens[1]
    auto_download = False
    chat_ref: str | None = None
    for token in tokens[2:]:
        if token == "--download":
            auto_download = True
        elif token.startswith("--"):
            await safe_edit(event, f"Unknown option `{token}`.")
            return
        elif chat_ref is None:
            chat_ref = token
        else:
            await safe_edit(event, f"Use `{prefix}rss add <url> [chat] [--download]`.")
            return
    db_path = ctx.config.db_path
    if any(feed.get("url") == url for feed in list_feeds(db_path)):
        await safe_edit(event, "This RSS feed is already added.")
        return
    if len(list_feeds(db_path)) >= MAX_FEEDS:
        await safe_edit(event, f"Only {MAX_FEEDS} RSS feeds are allowed.")
        return
    chat_id = await resolve_chat_ref(ctx, chat_ref, getattr(event, "chat_id", None)) if chat_ref else getattr(event, "chat_id", ctx.owner_id)
    if not isinstance(chat_id, int):
        await safe_edit(event, "Use a numeric chat ID, `here`, `me`, or @username for the target chat.")
        return
    try:
        items = await fetch_feed(url)
    except Exception as exc:
        await safe_edit(event, f"Could not read the feed: {str(exc)[:200]}")
        return
    try:
        feed_id = add_feed(db_path, url, chat_id, auto_download)
        mark_seen(db_path, feed_id, [item["id"] for item in items[:50]])
    except (OSError, sqlite3.Error):
        await safe_edit(event, "Could not save the feed. Check DATA_DIR permissions.")
        return
    await safe_edit(
        event,
        f"RSS feed added (ID `{feed_id}`) for chat `{chat_id}`. "
        f"Watching {len(items)} existing entries; new ones will be posted. "
        f"Auto-download: `{'on' if auto_download else 'off'}`.",
    )
    await log_activity(ctx, action="RSS: feed ditambahkan", detail=f"URL: `{url[:180]}` · Chat: `{chat_id}`")


async def _handle_list(event: Any, ctx: Any) -> None:
    from .handlers import safe_edit

    feeds = list_feeds(ctx.config.db_path)
    if not feeds:
        await safe_edit(event, "No RSS feeds are set.")
        return
    lines = [f"**RSS feeds ({len(feeds)})**"]
    for feed in feeds:
        download = " · auto-download" if feed.get("auto_download") else ""
        lines.append(f"• `{feed['id']}` — `{feed['url'][:120]}` → chat `{feed['chat_id']}`{download}")
    await safe_edit(event, "\n".join(lines))


async def _handle_del(event: Any, tokens: list[str], ctx: Any) -> None:
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    if len(tokens) != 2 or not tokens[1].isdigit():
        await safe_edit(event, f"Use `{prefix}rss del <id>`.")
        return
    removed = remove_feed(ctx.config.db_path, int(tokens[1]))
    await safe_edit(event, f"RSS feed `{tokens[1]}` removed." if removed else f"RSS feed `{tokens[1]}` was not found.")


async def handle_rss_command(event: Any, args: str, ctx: Any) -> None:
    """Route .rss add|list|del."""
    from .handlers import safe_edit

    tokens = args.split()
    if not tokens:
        await safe_edit(event, f"Use `{ctx.config.cmd_prefix}rss add|list|del`.")
        return
    action = tokens[0].lower()
    if action == "add":
        await _handle_add(event, tokens, ctx)
    elif action == "list":
        await _handle_list(event, ctx)
    elif action in {"del", "delete", "remove", "off"}:
        await _handle_del(event, tokens, ctx)
    else:
        await safe_edit(event, f"Use `{ctx.config.cmd_prefix}rss add|list|del`.")
