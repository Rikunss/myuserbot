"""Cross-chat message search and chat export."""

from __future__ import annotations

import asyncio
import html
import inspect
import json
import logging
import shlex
import time
import zipfile
from pathlib import Path
from typing import Any

from .activity_log import log_activity, person_label
from .automation import resolve_chat_ref
from .storage import format_bytes

logger = logging.getLogger("userbot.search")
DIALOG_SCAN_LIMIT = 15
MAX_FIND_LIMIT = 20
INLINE_DIALOG_LIMIT = 8
INLINE_RESULT_LIMIT = 6
MAX_EXPORT_MESSAGES = 1000
MAX_EXPORT_MEDIA_FILES = 100
MAX_EXPORT_MEDIA_BYTES = 100 * 1024 * 1024
SEARCH_TIMEOUT = 10.0


def _clip(text: Any, limit: int = 100) -> str:
    clean = " ".join(str(text or "").split())
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


def _message_text(message: Any) -> str:
    for attribute in ("raw_text", "message", "text", "caption"):
        value = getattr(message, attribute, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _sender_label(message: Any) -> str:
    sender = getattr(message, "sender", None)
    sender_id = getattr(message, "sender_id", None)
    if sender is not None:
        return person_label(sender, sender_id if isinstance(sender_id, int) else None)
    return f"ID {sender_id}" if isinstance(sender_id, int) else "Pengguna tidak dikenal"


def _chat_title(entity: Any, fallback: str = "Chat") -> str:
    title = str(getattr(entity, "title", None) or "").strip()
    if title:
        return title
    name = " ".join(
        part for part in (
            str(getattr(entity, "first_name", None) or "").strip(),
            str(getattr(entity, "last_name", None) or "").strip(),
        ) if part
    ).strip()
    if name:
        return name
    return fallback


def message_link(chat: Any, message_id: Any) -> str | None:
    if not isinstance(message_id, int):
        return None
    username = getattr(chat, "username", None)
    if isinstance(username, str) and username:
        return f"https://t.me/{username}/{message_id}"
    chat_id = getattr(chat, "id", chat if isinstance(chat, int) else None)
    if isinstance(chat_id, int) and str(chat_id).startswith("-100"):
        return f"https://t.me/c/{str(chat_id)[4:]}/{message_id}"
    return None


async def _iter_messages(client: Any, entity: Any, *, limit: int, search: str | None = None, timeout: float = SEARCH_TIMEOUT) -> list[Any]:
    async def collect() -> list[Any]:
        kwargs: dict[str, Any] = {"limit": limit}
        if search:
            kwargs["search"] = search
        iterator = client.iter_messages(entity, **kwargs)
        if inspect.isawaitable(iterator):
            iterator = await iterator
        items: list[Any] = []
        async for message in iterator:
            items.append(message)
            if len(items) >= limit:
                break
        return items

    return await asyncio.wait_for(collect(), timeout=timeout)


def parse_find_args(args: str) -> tuple[str, str | None, int]:
    try:
        tokens = shlex.split(args)
    except ValueError as exc:
        raise ValueError("Invalid arguments") from exc
    keyword_parts: list[str] = []
    chat_ref: str | None = None
    limit = 10
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--chat" and index + 1 < len(tokens):
            chat_ref = tokens[index + 1]
            index += 2
        elif token == "--limit" and index + 1 < len(tokens):
            if not tokens[index + 1].isdigit():
                raise ValueError("Invalid limit")
            limit = int(tokens[index + 1])
            index += 2
        elif token.startswith("--"):
            raise ValueError("Unknown option")
        else:
            keyword_parts.append(token)
            index += 1
    keyword = " ".join(keyword_parts).strip()
    if not keyword:
        raise ValueError("Missing keyword")
    limit = max(1, min(MAX_FIND_LIMIT, limit))
    return keyword, chat_ref, limit


def _format_result(chat_name: str, message: Any, link: str | None) -> str:
    text = _clip(_message_text(message), 160) or "(media)"
    label = _clip(_sender_label(message), 60)
    line = f"• **{_clip(chat_name, 60)}** — {label}\n  {text}"
    if link:
        line += f"\n  [Open message]({link})"
    return line


async def handle_find(event: Any, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    try:
        keyword, chat_ref, limit = parse_find_args(args)
    except ValueError:
        await safe_edit(event, f"Use `{prefix}find <keyword> [--chat <id|@name|here>] [--limit N]`.")
        return
    client = ctx.client
    if client is None or not hasattr(client, "iter_messages"):
        await safe_edit(event, "Telegram client is unavailable.")
        return

    results: list[tuple[str, Any, str | None]] = []
    current_chat = getattr(event, "chat_id", None)
    if chat_ref is not None:
        target = await resolve_chat_ref(ctx, chat_ref, current_chat)
        if target is None:
            await safe_edit(event, f"Could not resolve chat `{chat_ref}`.")
            return
        try:
            messages = await _iter_messages(client, target, limit=limit, search=keyword)
        except Exception as exc:
            logger.warning("Message search failed in %s (%s).", target, type(exc).__name__)
            await safe_edit(event, f"Could not search that chat ({type(exc).__name__}).")
            return
        chat_name = f"Chat {target}"
        entity_lookup = getattr(client, "get_entity", None)
        if callable(entity_lookup):
            try:
                entity = await asyncio.wait_for(entity_lookup(target), timeout=5)
                if entity is not None:
                    chat_name = _chat_title(entity, chat_name)
            except Exception:
                pass
        for message in messages:
            results.append((chat_name, message, message_link(target, getattr(message, "id", None))))
    else:
        getter = getattr(client, "get_dialogs", None)
        if not callable(getter):
            await safe_edit(event, "This Telegram client cannot list dialogs.")
            return
        try:
            dialogs = await asyncio.wait_for(getter(limit=DIALOG_SCAN_LIMIT), timeout=15)
        except Exception as exc:
            await safe_edit(event, f"Could not list chats ({type(exc).__name__}).")
            return
        remaining = limit
        for dialog in dialogs or []:
            if remaining <= 0:
                break
            entity = getattr(dialog, "entity", dialog)
            name = str(getattr(dialog, "name", None) or _chat_title(entity, "Chat"))
            try:
                messages = await _iter_messages(client, entity, limit=min(3, remaining), search=keyword)
            except Exception:
                continue
            for message in messages[:remaining]:
                results.append((name, message, message_link(entity, getattr(message, "id", None))))
            remaining = limit - len(results)

    if not results:
        await safe_edit(event, f"No messages found for `{_clip(keyword, 80)}`.")
        return
    lines = [f"**Search results for `{_clip(keyword, 80)}`** ({len(results)})"]
    for chat_name, message, link in results[:limit]:
        lines.append(_format_result(chat_name, message, link))
    text = "\n".join(lines)
    if len(text) > 4000:
        text = text[:3997] + "…"
    await safe_edit(event, text)


async def handle_find_query(event: Any, ctx: Any, keyword: str) -> None:
    """Answer an inline `cari <keyword>` query with message snippets and links."""
    if event.sender_id != (ctx.self_id or ctx.owner_id):
        await event.answer([], cache_time=0, private=True)
        return
    keyword = keyword.strip()
    client = ctx.client
    if not keyword or client is None:
        await event.answer([], cache_time=0, private=True)
        return
    results = []
    try:
        dialogs = await asyncio.wait_for(client.get_dialogs(limit=INLINE_DIALOG_LIMIT), timeout=10)
        for dialog in dialogs or []:
            if len(results) >= INLINE_RESULT_LIMIT:
                break
            entity = getattr(dialog, "entity", dialog)
            name = str(getattr(dialog, "name", None) or _chat_title(entity, "Chat"))
            try:
                messages = await _iter_messages(client, entity, limit=2, search=keyword, timeout=6)
            except Exception:
                continue
            for message in messages:
                text = _clip(_message_text(message), 160) or "(media)"
                link = message_link(entity, getattr(message, "id", None))
                body = f"{text}\n{link}" if link else text
                results.append(event.builder.article(
                    _clip(name, 60),
                    description=f"{_clip(_sender_label(message), 30)} · {text}"[:150],
                    text=body,
                ))
                if len(results) >= INLINE_RESULT_LIMIT:
                    break
    except Exception as exc:
        logger.warning("Inline search failed (%s).", type(exc).__name__)
        results = []
    await event.answer(results, cache_time=0, private=True)


def _record_message(message: Any, media_file: str | None = None, media_type: str | None = None) -> dict[str, Any]:
    date = getattr(message, "date", None)
    return {
        "id": getattr(message, "id", None),
        "date": date.isoformat() if hasattr(date, "isoformat") else (str(date) if date is not None else ""),
        "sender_id": getattr(message, "sender_id", None),
        "sender": _sender_label(message),
        "text": _message_text(message),
        "media": media_type if media_type is not None else _media_type(message),
        "file": media_file,
    }


def _media_type(message: Any) -> str | None:
    for attribute in ("photo", "video", "audio", "voice", "sticker", "document", "gif"):
        if getattr(message, attribute, None) is not None:
            return attribute
    return None


def _build_export_zip(records: list[dict[str, Any]], title: str, zip_path: Path, media_dir: Path | None) -> None:
    rows = []
    for record in records:
        text_html = html.escape(record["text"]).replace("\n", "<br>")
        media_html = ""
        if record.get("file"):
            rel = html.escape(record["file"])
            media_html = f'<p><a href="{rel}">{rel}</a></p>'
        rows.append(
            f"<div class='msg'><b>{html.escape(record['sender'])}</b> "
            f"<small>{html.escape(record['date'])}</small>"
            f"<p>{text_html}</p>{media_html}</div>"
        )
    document = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        f"<title>{html.escape(title)}</title>"
        "<style>body{font-family:sans-serif;max-width:800px;margin:20px auto}"
        ".msg{border-bottom:1px solid #ddd;padding:8px 0}</style></head><body>"
        f"<h1>{html.escape(title)}</h1>{''.join(rows)}</body></html>"
    )
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("messages.json", json.dumps(records, ensure_ascii=False, indent=2))
        archive.writestr("messages.html", document)
        if media_dir is not None and media_dir.is_dir():
            for path in sorted(media_dir.rglob("*")):
                if path.is_file():
                    archive.write(path, str(path.relative_to(media_dir)))


async def handle_export(event: Any, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    usage = f"Use `{prefix}export <chat|here> [limit] [--media]` (limit 1-{MAX_EXPORT_MESSAGES})."
    tokens = args.split()
    if not tokens:
        await safe_edit(event, usage)
        return
    chat_ref = tokens[0]
    limit = 100
    include_media = False
    for token in tokens[1:]:
        if token == "--media":
            include_media = True
        elif token.isdigit():
            limit = int(token)
        else:
            await safe_edit(event, usage)
            return
    if not 1 <= limit <= MAX_EXPORT_MESSAGES:
        await safe_edit(event, usage)
        return
    client = ctx.client
    if client is None or not hasattr(client, "iter_messages"):
        await safe_edit(event, "Telegram client is unavailable.")
        return
    target = await resolve_chat_ref(ctx, chat_ref, getattr(event, "chat_id", None))
    if target is None:
        await safe_edit(event, f"Could not resolve chat `{chat_ref}`.")
        return
    title = f"Chat {target}"
    try:
        entity = await asyncio.wait_for(client.get_entity(target), timeout=10)
        if entity is not None:
            title = _chat_title(entity, title)
    except Exception:
        pass
    try:
        messages = await _iter_messages(client, target, limit=limit, timeout=120)
    except Exception as exc:
        logger.warning("Export failed for %s (%s).", target, type(exc).__name__)
        await safe_edit(event, f"Could not read the chat ({type(exc).__name__}).")
        return

    media_dir: Path | None = None
    media_files = 0
    media_bytes = 0
    if include_media and messages:
        media_dir = ctx.config.temp_dir / f"export-media-{int(time.time())}"
        media_dir.mkdir(parents=True, exist_ok=True)
    records: list[dict[str, Any]] = []
    try:
        await safe_edit(event, f"Exporting `{title}`: 0/{len(messages)}...")
        for index, message in enumerate(messages, start=1):
            media_file: str | None = None
            if media_dir is not None and _media_type(message) is not None and media_files < MAX_EXPORT_MEDIA_FILES:
                estimated = getattr(getattr(message, "file", None), "size", 0) or 0
                if not isinstance(estimated, int) or media_bytes + estimated <= MAX_EXPORT_MEDIA_BYTES:
                    try:
                        downloaded = await asyncio.wait_for(
                            client.download_media(message, file=str(media_dir)), timeout=120,
                        )
                    except Exception:
                        downloaded = None
                    if downloaded and Path(downloaded).is_file():
                        path = Path(downloaded)
                        size = path.stat().st_size
                        if size > MAX_EXPORT_MEDIA_BYTES or media_bytes + size > MAX_EXPORT_MEDIA_BYTES:
                            path.unlink(missing_ok=True)
                        else:
                            media_file = path.name
                            media_files += 1
                            media_bytes += size
            records.append(_record_message(message, media_file=media_file))
            if index % 25 == 0:
                await safe_edit(event, f"Exporting `{title}`: {index}/{len(messages)}...")
        safe_name = "".join(char if char.isalnum() or char in "-_" else "_" for char in title)[:40] or "chat"
        zip_path = ctx.config.download_dir / f"export_{safe_name}_{int(time.time())}.zip"
        ctx.config.download_dir.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(_build_export_zip, records, title, zip_path, media_dir)
    except Exception as exc:
        logger.exception("Could not build the export.")
        await safe_edit(event, f"Could not build the export ({type(exc).__name__}).")
        return
    finally:
        if media_dir is not None and media_dir.is_dir():
            import shutil

            shutil.rmtree(media_dir, ignore_errors=True)

    send_file = getattr(client, "send_file", None)
    if not callable(send_file):
        await safe_edit(event, f"Export saved to `{zip_path.name}`, but the Telegram client cannot send files.")
        return
    try:
        await asyncio.wait_for(
            send_file(
                ctx.owner_id, str(zip_path),
                caption=f"Export of {title}: {len(records)} messages.",
            ),
            timeout=300,
        )
    except Exception as exc:
        logger.warning("Could not send the export zip (%s).", type(exc).__name__)
        await safe_edit(event, f"Export saved to `{zip_path.name}`, but sending it to Saved Messages failed.")
        return
    size = zip_path.stat().st_size
    await safe_edit(
        event,
        f"Exported `{len(records)}` messages from **{_clip(title, 80)}** to Saved Messages.\n"
        f"File: `{zip_path.name}` ({format_bytes(size)})",
    )
    await log_activity(
        ctx, action="Export chat selesai",
        detail=f"Chat: `{title}` (`{target}`) · Pesan: `{len(records)}` · Ukuran: `{format_bytes(size)}`",
    )


async def handle_search_command(event: Any, cmd: str, args: str, ctx: Any) -> None:
    """Route .find and .export."""
    if cmd == "find":
        await handle_find(event, args, ctx)
    elif cmd == "export":
        await handle_export(event, args, ctx)
