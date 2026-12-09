"""Offer download options after the command supplies a URL or a torrent reply."""

from __future__ import annotations

import asyncio
import mimetypes
from functools import partial
from typing import Any
from urllib.parse import urlparse

from .command_menus import link_expiry_page, open_files_menu, open_local_link_menu, show_tasks
from .handlers import (
    AppContext,
    _is_http_url,
    _is_remote_source,
    _parse_link_args,
    _thumbnail_url,
    format_media_info,
    get_torrent_reply,
    handle_link,
    handle_mirror,
    handle_yt,
    inspect_metadata,
)
from .inline_menu import MenuAction, MenuClick, MenuPage, display_name, is_owner_chat, open_inline_menu
from .ytdl import ALLOWED_RESOLUTIONS, DEFAULT_MAX_RESOLUTION, YtdlError, is_explicit_playlist_url


async def _submit(click: MenuClick, *, command: str, source: str, option: str = "") -> None:
    await click.show(MenuPage("Submitting the request..."))
    args = " ".join(part for part in (source, option) if part)
    progress = click.origin
    if click.ctx.self_id is not None and getattr(progress, "sender_id", None) != click.ctx.self_id:
        progress = await progress.reply("Preparing download...")
    if command == "link":
        task = await handle_link(progress, args, click.ctx, reply_event=click.origin)
    elif command == "mirror":
        task = await handle_mirror(progress, args, click.ctx)
    else:
        task = await handle_yt(progress, args, click.ctx, audio_only=command == "ytaudio")

    if task is None:
        await click.show(MenuPage("See the message in this chat for details."))
        return
    await click.show(MenuPage(
        f"Queued task `{task.id}`. Follow its progress in this chat.",
        [[("View tasks", show_tasks)]],
    ))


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
    origin: Any, ctx: AppContext, source: str, *, back: MenuAction | None = None, filename: str = "",
) -> MenuPage:
    assert ctx.fileserver is not None
    title = "**Download and create a direct link**"
    if filename:
        title += f"\n`{display_name(filename)}`"
    if not is_owner_chat(origin, ctx):
        title += "\nThe link will be sent to your private chat."
    return link_expiry_page(
        title,
        lambda ttl: partial(_submit, command="link", source=source, option=f"--ttl {ttl}" if ttl else ""),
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


def _media_page(ctx: AppContext, url: str, text: str, heights: list[int]) -> MenuPage:
    back = partial(_show_media, url=url, text=text, heights=heights)
    rows = [[
        ("Download video", partial(_choose_video, url=url, heights=heights, back=back)),
        ("Download audio", partial(_choose_audio, url=url, back=back)),
    ]]
    if ctx.fileserver is not None:
        rows.append([("Create direct link", partial(_choose_remote_expiry, source=url, back=back))])
    return MenuPage(text, rows)


async def _show_media(click: MenuClick, *, url: str, text: str, heights: list[int]) -> None:
    await click.show(_media_page(click.ctx, url, text, heights))


async def open_media_menu(origin: Any, ctx: AppContext, url: str, text: str, heights: list[int]) -> bool:
    return await open_inline_menu(origin, ctx, _media_page(ctx, url, text, heights))


def _mirror_page(ctx: AppContext, url: str) -> MenuPage:
    buttons = [("Upload to Telegram", partial(_submit, command="mirror", source=url))]
    if ctx.fileserver is not None:
        buttons.append(("Create direct link", partial(_choose_remote_expiry, source=url, back=partial(
            _show_mirror, url=url,
        ))))
    return MenuPage("**Mirror download**\nChoose where to receive the file.", [buttons])


async def _show_mirror(click: MenuClick, *, url: str) -> None:
    await click.show(_mirror_page(click.ctx, url))


async def open_download_menu(origin: Any, ctx: AppContext, cmd: str, args: str) -> bool:
    if cmd in {"yt", "ytaudio"} and ctx.queue is not None:
        if _is_http_url(args) and not is_explicit_playlist_url(args):
            page = _video_page(args) if cmd == "yt" else _audio_page(args)
            return await open_inline_menu(origin, ctx, page)
    if cmd == "mirror" and ctx.queue is not None and ctx.mirror is not None and _is_http_url(args):
        return await open_inline_menu(origin, ctx, _mirror_page(ctx, args))
    if cmd != "link" or ctx.fileserver is None:
        return False
    try:
        source, _, ttl, share = _parse_link_args(args, ctx.fileserver.ttl_hours)
    except ValueError:
        return False
    if ttl is not None or share:
        return False
    if _is_remote_source(source):
        if ctx.queue is None or any(character.isspace() for character in source):
            return False
        return await open_inline_menu(origin, ctx, _remote_link_page(origin, ctx, source))
    if source:
        return await open_local_link_menu(origin, ctx, source)
    if getattr(origin, "is_reply", False):
        torrent = await get_torrent_reply(origin)
        if torrent is not None and ctx.queue is not None and ctx.mirror is not None:
            return await open_inline_menu(origin, ctx, _remote_link_page(origin, ctx, "", filename=torrent[1]))
        return False
    return await open_files_menu(origin, ctx)


async def _lookup_inline_media(ctx: AppContext, url: str) -> dict:
    await asyncio.sleep(0.35)
    return await inspect_metadata(url, timeout=10, cookies_file=ctx.config.active_ytdlp_cookies_file)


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
