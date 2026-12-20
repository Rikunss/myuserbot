"""Offer download options after the command supplies a URL or a torrent reply."""

from __future__ import annotations

import asyncio
import mimetypes
from functools import partial
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

from .command_menus import _page, link_expiry_page, open_files_menu, open_local_link_menu, show_tasks
from .download_tasks import parse_download_mode
from .handlers import (
    AppContext,
    FILE_PAGE_SIZE,
    _is_http_url,
    _is_remote_source,
    _parse_link_args,
    _thumbnail_url,
    command_feedback,
    format_media_info,
    get_torrent_reply,
    handle_link,
    handle_mirror,
    handle_yt,
    inspect_metadata,
    owns_command_message,
)
from .inline_menu import InlineMenu, MenuAction, MenuClick, MenuPage, display_name, is_owner_chat, open_inline_menu
from .mega import MegaError, MegaFile, MegaFolder, MegaShare, parse_mega_share
from .queue import TaskRecord
from .storage import format_bytes
from .ytdl import ALLOWED_RESOLUTIONS, DEFAULT_MAX_RESOLUTION, YtdlError, is_explicit_playlist_url, is_youtube_url


async def download_progress_message(origin: Any, ctx: AppContext) -> Any:
    if owns_command_message(origin, ctx):
        return origin
    return await origin.reply("Preparing download...")


async def submit_from_menu(
    click: MenuClick, start: Callable[[Any, MenuClick], Awaitable[TaskRecord | None]],
) -> None:
    await click.show(MenuPage("Submitting the request..."))
    revision = click.menu.revision
    progress = await click.origin.reply("Preparing download...")
    task = await start(progress, click)
    if task is None:
        if click.menu.revision == revision:
            await click.show(MenuPage("See the message in this chat for details."))
        return
    await click.show(MenuPage(
        f"Queued task `{task.id}`. Follow its progress in this chat.",
        [[("View tasks", show_tasks)]],
    ))


async def _submit(
    click: MenuClick, *, command: str, source: str, option: str = "", torrent: tuple[Any, str] | None = None,
) -> None:
    args = " ".join(part for part in (source, option) if part)

    async def start(progress: Any, menu: MenuClick) -> TaskRecord | None:
        if command == "link":
            return await handle_link(progress, args, click.ctx, torrent=torrent, menu=menu)
        if command == "mirror":
            return await handle_mirror(progress, args, click.ctx, menu=menu)
        return await handle_yt(progress, args, click.ctx, audio_only=command == "ytaudio", menu=menu)

    await submit_from_menu(click, start)


def _video_page(url: str, heights: list[int] | None = None, back: MenuAction | None = None) -> MenuPage:
    resolutions = sorted(ALLOWED_RESOLUTIONS.intersection(heights or ()) or ALLOWED_RESOLUTIONS)
    buttons = [
        (
            f"{height}p (default)" if height == DEFAULT_MAX_RESOLUTION else f"{height}p",
            partial(_submit, command="yt", source=url, option=str(height)),
        )
        for height in resolutions
    ]
    rows = [buttons[start : start + 3] for start in range(0, len(buttons), 3)]
    if back is not None:
        rows.append([("Back", back)])
    return MenuPage("**Video download**\nChoose the maximum resolution.", rows)


def _audio_page(url: str, back: MenuAction | None = None) -> MenuPage:
    rows = [[
        ("Original audio", partial(_submit, command="ytaudio", source=url)),
        ("MP3", partial(_submit, command="ytaudio", source=url, option="mp3")),
    ]]
    if back is not None:
        rows.append([("Back", back)])
    return MenuPage("**Audio download**\nChoose an audio format.", rows)


def _remote_link_page(
    origin: Any, ctx: AppContext, source: str, *, back: MenuAction | None = None,
    torrent: tuple[Any, str] | None = None, filename: str = "",
) -> MenuPage:
    assert ctx.fileserver is not None
    title = "**Download and create a direct link**"
    if torrent is not None:
        filename = torrent[1]
    if filename:
        title += f"\n`{display_name(filename)}`"
    if not is_owner_chat(origin, ctx):
        title += "\nThe link will be sent to your private chat."
    return link_expiry_page(
        title,
        lambda ttl: partial(
            _submit, command="link", source=source, option=f"--ttl {ttl}" if ttl else "", torrent=torrent,
        ),
        default_hours=ctx.fileserver.ttl_hours,
        back=back,
    )


async def _choose_video(
    click: MenuClick, *, url: str, heights: list[int], back: MenuAction,
) -> None:
    await click.show(_video_page(url, heights, back))


async def _choose_audio(click: MenuClick, *, url: str, back: MenuAction) -> None:
    await click.show(_audio_page(url, back))


async def _choose_remote_expiry(click: MenuClick, *, source: str, back: MenuAction) -> None:
    await click.show(_remote_link_page(click.origin, click.ctx, source, back=back))


def _mega_folder_page(share: MegaShare, folder: MegaFolder, page: int, options: str) -> MenuPage:
    files, page, pages = _page(list(folder.files), page, FILE_PAGE_SIZE)
    lines = [f"**MEGA folder** · `{display_name(folder.name)}`", f"Page {page}/{pages} · {len(folder.files)} files"]
    rows = []
    show = partial(_show_mega_folder_page, share=share, folder=folder, options=options)
    back = partial(show, page=page)
    for file in files:
        lines.append(f"• `{file.handle}` · `{display_name(file.display_path, 100)}` · {format_bytes(file.size)}")
        rows.append([(display_name(file.display_path, 55), partial(
            _choose_mega_file, share=share, file=file, options=options, back=back,
        ))])
    navigation = []
    if page > 1:
        navigation.append(("Previous", partial(show, page=page - 1)))
    if page < pages:
        navigation.append(("Next", partial(show, page=page + 1)))
    if navigation:
        rows.append(navigation)
    if not files:
        lines.append("There are no downloadable files in this folder.")
    return MenuPage("\n".join(lines), rows)


async def _show_mega_folder_page(
    click: MenuClick, *, share: MegaShare, folder: MegaFolder, page: int, options: str,
) -> None:
    await click.show(_mega_folder_page(share, folder, page, options))


async def show_mega_folder(
    origin: Any, ctx: AppContext, share: MegaShare, folder: MegaFolder, *, page: int, options: str,
) -> None:
    view = _mega_folder_page(share, folder, page, options)
    if view.rows and await open_inline_menu(origin, ctx, view):
        return
    text = view.text
    if folder.files:
        prefix = ctx.config.cmd_prefix
        text += f"\n\nDownload with `{prefix}link <folder-url> --file <file-id>`."
        if len(folder.files) > FILE_PAGE_SIZE:
            text += f"\nBrowse with `{prefix}link <folder-url> --page <number>`."
    await command_feedback(origin, ctx, text)


async def _choose_mega_file(
    click: MenuClick, *, share: MegaShare, file: MegaFile, options: str, back: MenuAction,
) -> None:
    url = share.file_url(file.handle)
    if options:
        await _submit(click, command="link", source=url, option=options)
    else:
        await click.show(_remote_link_page(click.origin, click.ctx, url, back=back, filename=file.name))


def _media_page(
    ctx: AppContext, url: str, text: str, heights: list[int], parent: MenuAction | None = None,
) -> MenuPage:
    back = partial(_show_media, url=url, text=text, heights=heights, parent=parent)
    rows = [[
        ("Download video", partial(_choose_video, url=url, heights=heights, back=back)),
        ("Download audio", partial(_choose_audio, url=url, back=back)),
    ]]
    if ctx.fileserver is not None:
        rows.append([("Create direct link", partial(_choose_remote_expiry, source=url, back=back))])
    if parent is not None:
        rows.append([("Back", parent)])
    return MenuPage(text, rows)


async def _show_media(
    click: MenuClick, *, url: str, text: str, heights: list[int], parent: MenuAction | None = None,
) -> None:
    await click.show(_media_page(click.ctx, url, text, heights, parent))


async def open_media_menu(origin: Any, ctx: AppContext, url: str, text: str, heights: list[int]) -> InlineMenu | None:
    return await open_inline_menu(origin, ctx, _media_page(ctx, url, text, heights))


def _mirror_page(ctx: AppContext, url: str, parent: MenuAction | None = None) -> MenuPage:
    buttons = [("Upload to Telegram", partial(_submit, command="mirror", source=url))]
    if ctx.fileserver is not None:
        buttons.append(("Create direct link", partial(_choose_remote_expiry, source=url, back=partial(
            _show_mirror, url=url, parent=parent,
        ))))
    rows = [buttons]
    if parent is not None:
        rows.append([("Back", parent)])
    return MenuPage("**Mirror download**\nChoose where to receive the file.", rows)


async def _show_mirror(click: MenuClick, *, url: str, parent: MenuAction | None = None) -> None:
    await click.show(_mirror_page(click.ctx, url, parent))


async def show_source_download(click: MenuClick, *, url: str, back: MenuAction) -> None:
    if is_youtube_url(url):
        if is_explicit_playlist_url(url):
            await click.show(MenuPage("Choose the URL of a single video.", [[("Back", back)]]))
            return
        await _show_media(click, url=url, text="**YouTube download**", heights=[], parent=back)
    else:
        await _show_mirror(click, url=url, parent=back)


async def open_download_menu(origin: Any, ctx: AppContext, cmd: str, args: str) -> bool:
    _, mode = parse_download_mode(args)
    if mode != "ask":
        return False
    if cmd in {"yt", "ytaudio"} and ctx.queue is not None:
        if _is_http_url(args) and not is_explicit_playlist_url(args):
            page = _video_page(args) if cmd == "yt" else _audio_page(args)
            return await open_inline_menu(origin, ctx, page) is not None
    if cmd == "mirror" and ctx.queue is not None and ctx.mirror is not None and _is_http_url(args):
        return await open_inline_menu(origin, ctx, _mirror_page(ctx, args)) is not None
    if cmd != "link" or ctx.fileserver is None:
        return False
    try:
        source, _, ttl, share, max_downloads, extra_headers = _parse_link_args(args, ctx.fileserver.ttl_hours)
    except ValueError:
        return False
    if ttl is not None or share or max_downloads is not None or extra_headers:
        return False
    if _is_remote_source(source):
        if ctx.queue is None or any(character.isspace() for character in source):
            return False
        try:
            mega = parse_mega_share(source)
        except MegaError:
            return False
        if mega is not None and mega.is_folder:
            return False
        return await open_inline_menu(origin, ctx, _remote_link_page(origin, ctx, source)) is not None
    if source:
        return await open_local_link_menu(origin, ctx, source)
    if getattr(origin, "is_reply", False):
        torrent = await get_torrent_reply(origin)
        if torrent is not None and ctx.queue is not None and ctx.mirror is not None:
            page = _remote_link_page(origin, ctx, "", torrent=torrent)
            return await open_inline_menu(origin, ctx, page) is not None
        return False
    return await open_files_menu(origin, ctx)


async def _lookup_inline_media(ctx: AppContext, url: str) -> dict:
    await asyncio.sleep(0.35)
    return await inspect_metadata(
        url, timeout=10, cookies_file=ctx.config.active_ytdlp_cookies_file,
        **({"proxy": ctx.config.telegram_proxy} if ctx.config.telegram_proxy else {}),
    )


async def handle_info_query(event: Any, ctx: AppContext, url: str) -> None:
    if event.sender_id != ctx.owner_id or not _is_http_url(url) or is_explicit_playlist_url(url):
        await event.answer([], cache_time=0, private=True)
        return

    previous = ctx.inline_info_lookup
    lookup = asyncio.create_task(_lookup_inline_media(ctx, url))
    ctx.inline_info_lookup = lookup
    if previous is not None:
        previous.cancel()
    try:
        metadata = await lookup
    except asyncio.CancelledError:
        if ctx.inline_info_lookup is lookup:
            raise
        return
    except (OSError, YtdlError):
        await event.answer([], cache_time=0, private=True)
        return
    finally:
        if ctx.inline_info_lookup is lookup:
            ctx.inline_info_lookup = None

    kwargs: dict[str, Any] = {"text": format_media_info(metadata), "link_preview": False}
    thumbnail = _thumbnail_url(metadata)
    if thumbnail is not None:
        from telethon.tl.types import InputWebDocument

        mime_type = mimetypes.guess_type(urlparse(thumbnail).path)[0] or "image/jpeg"
        kwargs["thumb"] = InputWebDocument(url=thumbnail, size=0, mime_type=mime_type, attributes=[])
    title = display_name(str(metadata.get("title") or "Media info"), 90)
    await event.answer([event.builder.article(title, **kwargs)], cache_time=0, private=True)
