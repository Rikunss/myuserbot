"""Download URLs or stream a Telegram attachment from the message an owner replies to."""

from __future__ import annotations

import asyncio
import re
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .command_menus import link_expiry_page
from .download_menus import download_progress_message, show_source_download, submit_from_menu
from .download_tasks import (
    DownloadOutput,
    DownloadRequest,
    create_task_download_dir,
    parse_download_mode,
    submit_download,
)
from .handlers import (
    MAX_BATCH_URLS,
    AppContext,
    _is_http_url,
    _parse_link_args,
    command_feedback,
    deliver_links,
    deliver_upload,
    handle_link,
    handle_mirror,
    handle_yt,
    safe_edit,
)
from .inline_menu import MenuAction, MenuClick, MenuPage, display_name, is_owner_chat, open_inline_menu
from .progress import ProgressReporter, ProgressSnapshot
from .queue import TaskRecord
from .storage import get_storage_info
from .ytdl import is_explicit_playlist_url, is_youtube_url

PAGE_SIZE = 8
URL_PATTERN = re.compile(r"""(?i)(?:https?://|magnet:\?)[^\s<>"'`]+""")


def _trim_url(value: str) -> str:
    value = value.rstrip(".,;!?")
    for opening, closing in (("(", ")"), ("[", "]"), ("{", "}")):
        while value.endswith(closing) and value.count(closing) > value.count(opening):
            value = value[:-1]
    return value.rstrip(".,;!?")


def _url_label(url: str) -> str:
    if url.lower().startswith("magnet:"):
        return f"Magnet {url.partition('btih:')[2].split('&', 1)[0][:12]}".strip()
    parts = urlparse(url)
    leaf = parts.path.rstrip("/").rsplit("/", 1)[-1]
    return display_name(f"{parts.hostname}/{leaf}" if leaf else str(parts.hostname), 64)


def _message_urls(message: Any) -> list[tuple[str, str]]:
    found: list[tuple[int, str, str]] = []
    covered: list[tuple[int, int]] = []

    def add(url: str, offset: int, label: str = "") -> bool:
        magnet = url.lower().startswith("magnet:?") and not any(char.isspace() for char in url)
        if _is_http_url(url) or magnet:
            found.append((offset, url, label or _url_label(url)))
            return True
        return False

    entities = getattr(message, "get_entities_text", None)
    if entities is not None:
        for entity, text in entities():
            offset = getattr(entity, "offset", 0)
            length = getattr(entity, "length", 0)
            url = getattr(entity, "url", None)
            if isinstance(url, str):
                label = "" if _is_http_url(text) else display_name(text, 64)
                added = add(url, offset, label)
            elif type(entity).__name__ == "MessageEntityUrl":
                added = add(text, offset)
            else:
                continue
            if added and length:
                covered.append((offset, offset + length))
    text = getattr(message, "raw_text", None) or getattr(message, "message", None) or ""
    for match in URL_PATTERN.finditer(text):
        # Telegram entity offsets count UTF-16 code units.
        offset = len(text[:match.start()].encode("utf-16-le", errors="surrogatepass")) // 2
        if not any(start <= offset < end for start, end in covered):
            add(_trim_url(match.group()), offset)
    sources: dict[str, str] = {}
    for _, url, label in sorted(found, key=lambda match: match[0]):
        sources.setdefault(url, label)
    return list(sources.items())


def _attachment(message: Any) -> Any | None:
    if getattr(message, "web_preview", None) is not None:
        return None
    if getattr(message, "document", None) is not None or getattr(message, "photo", None) is not None:
        return getattr(message, "file", None)
    return None


def _attachment_name(reply: Any, file: Any) -> str:
    fallback = f"telegram-{reply.id}{getattr(file, 'ext', None) or ''}"
    name = re.split(r"[/\\]", getattr(file, "name", None) or fallback)[-1]
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name).strip(" .")
    name = re.sub(r"\.{2,}", ".", name)
    return name or fallback


def _source_page(
    reply: Any, urls: list[tuple[str, str]], file: Any | None, number: int,
) -> MenuPage:
    pages = max(1, (len(urls) + PAGE_SIZE - 1) // PAGE_SIZE)
    start = (number - 1) * PAGE_SIZE
    back = partial(_show_sources, reply=reply, urls=urls, file=file, number=number)
    rows = [
        [(f"{index}. {label}", partial(show_source_download, url=url, back=back))]
        for index, (url, label) in enumerate(urls[start : start + PAGE_SIZE], start=start + 1)
    ]
    if file is not None:
        name = display_name(_attachment_name(reply, file), 48)
        rows.append([(f"Attachment · {name}", partial(_show_attachment, reply=reply, file=file, back=back))])
    navigation = []
    if number > 1:
        navigation.append(("Previous", partial(_show_sources, reply=reply, urls=urls, file=file, number=number - 1)))
    if number < pages:
        navigation.append(("Next", partial(_show_sources, reply=reply, urls=urls, file=file, number=number + 1)))
    if navigation:
        rows.append(navigation)
    return MenuPage(f"**Download from reply** · Page {number}/{pages}", rows)


async def _show_sources(
    click: MenuClick, *, reply: Any, urls: list[tuple[str, str]], file: Any | None, number: int,
) -> None:
    await click.show(_source_page(reply, urls, file, number))


async def _show_attachment(click: MenuClick, *, reply: Any, file: Any, back: MenuAction) -> None:
    name = display_name(_attachment_name(reply, file))
    buttons = [("Upload to Telegram", partial(_submit_attachment, reply=reply, file=file))]
    if click.ctx.fileserver is not None:
        buttons.append(("Create direct link", partial(_attachment_expiry, reply=reply, file=file, back=back)))
    await click.show(MenuPage(f"**Telegram attachment**\n`{name}`", [buttons, [("Back", back)]]))


async def _attachment_expiry(click: MenuClick, *, reply: Any, file: Any, back: MenuAction) -> None:
    server = click.ctx.fileserver
    assert server is not None
    text = f"**Link to Telegram attachment**\n`{display_name(_attachment_name(reply, file))}`"
    if not is_owner_chat(click.origin, click.ctx):
        text += "\nThe link will be sent to your private chat."
    await click.show(link_expiry_page(
        text, lambda ttl: partial(_submit_attachment, reply=reply, file=file, link=True, ttl=ttl),
        default_hours=server.ttl_hours, back=partial(_show_attachment, reply=reply, file=file, back=back),
    ))


async def _submit_attachment(
    click: MenuClick, *, reply: Any, file: Any, link: bool = False, ttl: str | None = None,
) -> None:
    options = f"--ttl {ttl}" if ttl else ""

    async def start(progress: Any, menu: MenuClick) -> TaskRecord | None:
        return await _queue_attachment(progress, click.ctx, reply, file, link=link, options=options, menu=menu)

    await submit_from_menu(click, start)


async def _queue_attachment(
    event: Any, ctx: AppContext, reply: Any, file: Any, *, link: bool, options: str = "",
    menu: MenuClick | None = None,
) -> TaskRecord | None:
    if ctx.queue is None:
        await safe_edit(event, "The task queue is unavailable.")
        return None

    ttl_hours = 0.0
    share = False
    if link:
        if ctx.fileserver is None:
            await safe_edit(event, "The file server is unavailable.")
            return None
        try:
            source, ttl_hours, _, share, max_downloads, extra_headers = _parse_link_args(
                options, ctx.fileserver.ttl_hours,
            )
            if source or max_downloads is not None or extra_headers:
                raise ValueError("Use `--ttl` and `--share` for attachment links.")
        except ValueError as exc:
            await safe_edit(event, str(exc))
            return None

    name = _attachment_name(reply, file)
    expected = getattr(file, "size", None) or 0

    async def fetch(task: TaskRecord, reporter: ProgressReporter, _fresh: bool) -> DownloadOutput:
        root = ctx.config.download_dir.resolve()
        info = get_storage_info(root)
        if info is not None and expected > info.free:
            raise OSError("There is not enough space to save the Telegram attachment.")
        folder = create_task_download_dir(ctx, task, "telegram")
        target = folder / name

        async def progress(received: int, total: int) -> None:
            if task.cancel_event.is_set():
                raise asyncio.CancelledError
            await reporter.update(ProgressSnapshot(
                stage="download", filename=name, downloaded=received, total=total or expected,
            ))

        await reporter.update(ProgressSnapshot(stage="download", filename=name, total=expected), force=True)
        result = await reply.download_media(file=str(target), progress_callback=progress)
        if not isinstance(result, (str, Path)):
            raise OSError("Telegram did not return a downloaded file.")
        saved = Path(result).resolve(strict=True)
        if saved.parent != folder or not saved.is_file():
            raise OSError("The Telegram attachment could not be saved in the download folder.")
        return DownloadOutput(folder, [saved])

    async def deliver(
        task: TaskRecord, reporter: ProgressReporter, output: DownloadOutput, reused: bool,
    ) -> str:
        if link:
            return await deliver_links(reporter.target, ctx, output, ttl_hours, share=share)
        return await deliver_upload(ctx, task, reporter, output, reused)

    return await submit_download(event, ctx, DownloadRequest("grab", name), fetch, deliver, menu=menu)


def _text_sources(
    prefix: str, reply: Any, urls: list[tuple[str, str]], file: Any | None, page: int,
) -> str:
    pages = max(1, (len(urls) + PAGE_SIZE - 1) // PAGE_SIZE)
    start = (page - 1) * PAGE_SIZE
    lines = [f"**Download from reply** · Page {page}/{pages}"]
    lines.extend(f"{i}. {label}" for i, (_, label) in enumerate(urls[start : start + PAGE_SIZE], start=start + 1))
    if file is not None:
        lines.append(f"`file` · {display_name(_attachment_name(reply, file))}")
    if urls:
        lines.append(f"Reply with `{prefix}grab <number> upload` or `{prefix}grab <number> link`.")
    if file is not None:
        lines.append(f"Reply with `{prefix}grab file upload` or `{prefix}grab file link`.")
    if pages > 1:
        lines.append(f"Browse pages with `{prefix}grab page <1-{pages}>`.")
    return "\n".join(lines)


async def handle_grab(event: Any, args: str, ctx: AppContext) -> None:
    prefix = ctx.config.cmd_prefix
    reply = await event.get_reply_message() if hasattr(event, "get_reply_message") else None
    if reply is None:
        await command_feedback(
            event, ctx, f"Reply to a message containing a URL or Telegram attachment with `{prefix}grab`.",
        )
        return
    urls = _message_urls(reply)
    file = _attachment(reply)
    if not urls and file is None:
        await command_feedback(event, ctx, "This message has no supported URLs or Telegram attachments.")
        return

    args, mode = parse_download_mode(args)
    if args.strip().lower() == "all":
        unique = list(dict.fromkeys(url for url, _ in urls))
        if not unique:
            await command_feedback(event, ctx, "This message has no supported URLs.")
            return
        selected = unique[:MAX_BATCH_URLS]
        queued = 0
        skipped: list[str] = []
        for url in selected:
            if is_youtube_url(url) and is_explicit_playlist_url(url):
                skipped.append("playlist URL")
                continue
            if not is_youtube_url(url) and ctx.mirror is None:
                skipped.append("aria2 unavailable")
                continue
            progress = await event.reply("Preparing download...")
            command_args = f"{url} --{mode}".strip() if mode != "ask" else url
            if is_youtube_url(url):
                task = await handle_yt(progress, command_args, ctx, audio_only=False)
            else:
                task = await handle_mirror(progress, command_args, ctx)
            if task is not None:
                queued += 1
        notice = f"Queued {queued} of {len(unique)} links."
        if len(unique) > len(selected):
            notice += f" Only the first {MAX_BATCH_URLS} links were queued."
        if skipped:
            notice += f" Skipped: {', '.join(skipped)}."
        await safe_edit(event, notice)
        return
    if not args:
        if await open_inline_menu(event, ctx, _source_page(reply, urls, file, 1)):
            return
        await command_feedback(event, ctx, _text_sources(prefix, reply, urls, file, 1))
        return

    parts = args.split(maxsplit=2)
    if len(parts) == 2 and parts[0] == "page" and parts[1].isdecimal():
        page = int(parts[1])
        if 1 <= page <= max(1, (len(urls) + PAGE_SIZE - 1) // PAGE_SIZE):
            await command_feedback(event, ctx, _text_sources(prefix, reply, urls, file, page))
            return

    if len(parts) >= 2 and parts[1] in {"upload", "link"}:
        source, action = parts[:2]
        options = parts[2] if len(parts) > 2 else ""
        if action == "link" or not options:
            if source == "file" and file is not None and mode == "ask":
                progress = await download_progress_message(event, ctx)
                await _queue_attachment(progress, ctx, reply, file, link=action == "link", options=options)
                return
            if source.isdecimal() and 1 <= (number := int(source)) <= len(urls):
                url = urls[number - 1][0]
                if is_youtube_url(url) and is_explicit_playlist_url(url):
                    await command_feedback(event, ctx, "Choose the URL of a single video.")
                    return
                if mode != "ask":
                    options = f"{options} --{mode}".strip()
                command_args = f"{url} {options}".strip()
                progress = await download_progress_message(event, ctx)
                if action == "link":
                    await handle_link(progress, command_args, ctx)
                elif is_youtube_url(url):
                    await handle_yt(progress, command_args, ctx, audio_only=False)
                else:
                    await handle_mirror(progress, command_args, ctx)
                return
    await command_feedback(event, ctx, f"Use `{prefix}grab` on the reply to see the available sources and actions.")
