"""Preview local media, Telegram media, chat media, and video thumbnails."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import shutil
import time
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .inline_menu import MenuPage, display_name, open_inline_menu
from .media import is_video_file, probe_video
from .storage import format_bytes, format_duration, resolve_safe_download_path

logger = logging.getLogger("userbot.preview")

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
ALBUM_LIMIT = 10
FOLDER_CLIP_SECONDS = 3
MAX_CLIP_SECONDS = 15
PREVIEW_IMAGE_LIMIT_BYTES = 10 * 1024 * 1024
THUMB_WIDTH = 480
PEEK_MESSAGE_SCAN = 100
PEEK_DEFAULT_COUNT = 5
PEEK_MAX_COUNT = 10


def is_image_file(path: Path) -> bool:
    """Check whether the file has an image extension."""
    return path.suffix.lower() in IMAGE_SUFFIXES


def is_media_file(path: Path) -> bool:
    """Check whether the file is a photo or video that can be previewed."""
    return is_image_file(path) or is_video_file(path)


def preview_cache_dir(ctx: Any) -> Path:
    """Folder for cached thumbnails and preview images."""
    return ctx.config.data_dir / "previews"


def build_thumbnail_args(ffmpeg: str, source: Path, target: Path, second: float = 0.0) -> list[str]:
    """Build the ffmpeg command that writes one JPEG thumbnail frame."""
    return [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{max(0.0, float(second)):.2f}",
        "-i", str(source),
        "-frames:v", "1",
        "-vf", f"scale={THUMB_WIDTH}:-2",
        "-q:v", "5",
        str(target),
    ]


def build_clip_args(
    ffmpeg: str, source: Path, target: Path, seconds: float, start: float = 0.0,
) -> list[str]:
    """Build the ffmpeg command for a short MP4 preview clip."""
    return [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{max(0.0, float(start)):.2f}",
        "-i", str(source),
        "-t", f"{float(seconds):.2f}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "30",
        "-c:a", "aac", "-b:a", "96k",
        "-movflags", "+faststart",
        str(target),
    ]


def _ffmpeg_binary() -> str:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("Could not find ffmpeg on PATH.")
    return ffmpeg


async def _run_ffmpeg(args: list[str], target: Path, timeout: float = 60.0) -> Path:
    process = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        target.unlink(missing_ok=True)
        raise RuntimeError("FFmpeg timed out while preparing the preview.") from None
    if process.returncode != 0 or not target.is_file():
        target.unlink(missing_ok=True)
        error = (stderr or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"FFmpeg failed ({error[-200:] or 'unknown error'}).")
    return target


async def make_thumbnail(source: Path, target: Path, *, second: float = 0.0) -> Path:
    """Create a JPEG thumbnail of a video or image at the given second."""
    target.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = _ffmpeg_binary()
    return await _run_ffmpeg(build_thumbnail_args(ffmpeg, source, target, second), target)


async def make_clip(source: Path, target: Path, seconds: float, *, start: float = 0.0) -> Path:
    """Create a short MP4 preview clip from a video."""
    target.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = _ffmpeg_binary()
    return await _run_ffmpeg(build_clip_args(ffmpeg, source, target, seconds, start), target)


def _cache_key(path: Path) -> str:
    try:
        stats = path.stat()
        stamp = f"{path.resolve()}|{stats.st_size}|{stats.st_mtime_ns}"
    except OSError:
        stamp = str(path)
    return hashlib.sha1(stamp.encode("utf-8", errors="replace")).hexdigest()


async def ensure_thumbnail(path: Path, cache_dir: Path, *, second: float = 0.0) -> Path | None:
    """Return an image path for a photo, or a cached JPEG thumbnail for a video."""
    if is_image_file(path) and path.is_file():
        return path
    if not is_video_file(path) or not path.is_file():
        return None
    target = cache_dir / f"{_cache_key(path)}.jpg"
    if target.is_file():
        return target
    try:
        await make_thumbnail(path, target, second=second)
    except (OSError, RuntimeError) as exc:
        logger.debug("Could not create a video thumbnail (%s).", type(exc).__name__)
        target.unlink(missing_ok=True)
        return None
    return target if target.is_file() else None


async def inline_preview_media(ctx: Any, path: Path) -> Path | None:
    """Pick the image file shown as the inline result photo for one file."""
    try:
        size = path.stat().st_size
    except OSError:
        return None
    if is_image_file(path):
        return path if size <= PREVIEW_IMAGE_LIMIT_BYTES else None
    if is_video_file(path):
        return await ensure_thumbnail(path, preview_cache_dir(ctx))
    return None


def _relative_name(ctx: Any, path: Path) -> str:
    try:
        return str(path.relative_to(ctx.config.download_dir.resolve()))
    except (OSError, ValueError):
        return path.name


def _file_modified(path: Path) -> str:
    try:
        return time.strftime("%d-%m-%Y %H:%M", time.localtime(path.stat().st_mtime))
    except OSError:
        return "unknown"


async def preview_page(ctx: Any, path: Path, *, back: Any, notice: str = "") -> MenuPage:
    """Build a menu page with a photo or video thumbnail and file actions."""
    from .command_menus import _choose_local_expiry, _confirm_delete, _show_file_info, _upload_local

    try:
        size = path.stat().st_size
    except OSError:
        return MenuPage("This item is no longer available.", [[("Back", back)]])
    lines = [
        "**File preview**",
        f"`{display_name(path.name, 100)}`",
        f"Size: `{format_bytes(size)}`",
        f"Modified: `{_file_modified(path)}`",
    ]
    media: str | None = None
    if is_image_file(path):
        lines.append("Type: `Photo`")
        if size <= PREVIEW_IMAGE_LIMIT_BYTES:
            media = str(path)
    elif is_video_file(path):
        meta = await probe_video(path)
        if meta is not None:
            lines.append(
                f"Video: `{meta.width}x{meta.height}` · Duration `{format_duration(meta.duration)}`"
            )
        else:
            lines.append("Type: `Video`")
        second = min(1.0, meta.duration / 2) if meta is not None and meta.duration > 2 else 0.0
        thumb = await ensure_thumbnail(path, preview_cache_dir(ctx), second=second)
        if thumb is not None:
            media = str(thumb)
    else:
        lines.append("Type: `File`")
    if notice:
        lines.append(notice)

    name = _relative_name(ctx, path)
    rows: list[list[tuple[str, Any]]] = [[
        ("Upload to Telegram", partial(_upload_local, name=name, back=back)),
        ("Info", partial(_show_file_info, name=name, back=back)),
    ]]
    secondary: list[tuple[str, Any]] = [("Delete", partial(_confirm_delete, name=name, back=back))]
    if ctx.fileserver is not None:
        secondary.insert(0, ("Create direct link", partial(_choose_local_expiry, path=path, back=back)))
    rows.append(secondary)
    rows.append([("Back", back)])
    return MenuPage("\n".join(lines), rows, media=media)


async def _send_page(event: Any, ctx: Any, page: MenuPage) -> None:
    from .handlers import safe_edit

    if await open_inline_menu(event, ctx, page) is not None:
        return
    reply = getattr(event, "reply", None)
    if page.media and callable(reply):
        try:
            await reply(page.text, file=page.media)
        except Exception as exc:
            logger.debug("Could not send the preview directly (%s).", type(exc).__name__)
        else:
            await safe_edit(event, "Preview sent above.")
            return
    await safe_edit(event, page.text)


def _clean_path_arg(args: str) -> str:
    raw = args.strip()
    if len(raw) >= 2 and raw[0] in "\"'" and raw[-1] == raw[0]:
        raw = raw[1:-1].strip()
    return raw


def list_folder_media(folder: Path, limit: int = ALBUM_LIMIT) -> tuple[list[Path], int]:
    """Return the first media files in a folder and the total media count."""
    found = sorted(
        (
            path for path in folder.rglob("*")
            if path.is_file() and is_media_file(path) and not path.name.endswith((".aria2", ".part"))
        ),
        key=lambda path: str(path).lower(),
    )
    return found[:limit], len(found)


async def prepare_folder_items(ctx: Any, media: list[Path]) -> tuple[list[Path], list[Path]]:
    """Return files to send for a folder album and temporary clips to delete after."""
    items: list[Path] = []
    temp_files: list[Path] = []
    temp_dir = ctx.config.temp_dir / "previews"
    for path in media:
        if is_image_file(path):
            items.append(path)
            continue
        if not is_video_file(path):
            continue
        clip = temp_dir / f"{_cache_key(path)[:16]}.mp4"
        try:
            await make_clip(path, clip, FOLDER_CLIP_SECONDS)
        except (OSError, RuntimeError):
            thumb = await ensure_thumbnail(path, preview_cache_dir(ctx))
            if thumb is not None:
                items.append(thumb)
            continue
        items.append(clip)
        temp_files.append(clip)
    return items, temp_files


async def _preview_folder(event: Any, folder: Path, ctx: Any) -> None:
    from .handlers import safe_edit

    media, total = list_folder_media(folder)
    if not media:
        await safe_edit(event, f"No photos or videos were found in `{display_name(folder.name)}`.")
        return
    items, temp_files = await prepare_folder_items(ctx, media)
    try:
        if not items:
            await safe_edit(
                event,
                f"Could not prepare previews for `{display_name(folder.name)}`. "
                "Install ffmpeg to preview videos.",
            )
            return
        lines = [
            f"**Folder preview** · `{display_name(folder.name)}`",
            f"{total} media found · showing {len(items)}",
        ]
        lines.extend(f"• `{display_name(path.name, 48)}`" for path in media)
        caption = "\n".join(lines)
        if len(caption) > 1000:
            caption = caption[:999] + "…"
        try:
            if len(items) == 1:
                await event.reply(caption, file=str(items[0]))
            else:
                await event.reply(caption, file=[str(path) for path in items])
        except Exception:
            logger.exception("Could not send a folder preview album.")
            await safe_edit(event, "Could not send the folder preview. Telegram may have rejected the album.")
            return
        notice = f"Sent {len(items)} previews from `{display_name(folder.name)}`."
        if total > len(media):
            notice += f" Showing the first {len(media)} of {total} media."
        await safe_edit(event, notice)
    finally:
        for path in temp_files:
            path.unlink(missing_ok=True)


async def handle_preview(event: Any, args: str, ctx: Any) -> None:
    """Handle .preview <file|folder> with a photo/video page or a folder album."""
    from .command_menus import _show_files
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    raw = _clean_path_arg(args)
    if not raw:
        await safe_edit(event, f"Use `{prefix}preview <file|folder>`.")
        return
    path = resolve_safe_download_path(ctx.config.download_dir, raw)
    if path is None or not path.exists():
        await safe_edit(event, f"`{raw}` was not found in `{ctx.config.download_dir}`.")
        return
    if path.is_dir():
        await _preview_folder(event, path, ctx)
        return
    page = await preview_page(ctx, path, back=_show_files)
    await _send_page(event, ctx, page)


def _attribute_name(attribute: Any) -> str:
    return type(attribute).__name__


def reply_file_info(reply: Any) -> dict[str, Any]:
    """Read media details from a Telegram message without downloading the file."""
    file = getattr(reply, "file", None)
    name = getattr(file, "name", None) or None
    size = getattr(file, "size", None)
    if not isinstance(size, int) or size < 0:
        size = None
    mime = str(getattr(file, "mime_type", None) or "").lower()
    photo = getattr(reply, "photo", None)
    document = getattr(reply, "document", None)
    kind = "File"
    width = height = 0
    duration = 0
    if photo is not None and document is None:
        kind = "Photo"
    if document is not None:
        for attribute in getattr(document, "attributes", None) or []:
            attribute_name = _attribute_name(attribute)
            if attribute_name == "DocumentAttributeVideo":
                kind = "Video"
                width = int(getattr(attribute, "w", 0) or 0)
                height = int(getattr(attribute, "h", 0) or 0)
                duration = int(getattr(attribute, "duration", 0) or 0)
            elif attribute_name == "DocumentAttributeAudio" and kind == "File":
                kind = "Voice" if getattr(attribute, "voice", False) else "Audio"
                duration = duration or int(getattr(attribute, "duration", 0) or 0)
            elif attribute_name == "DocumentAttributeImageSize":
                width = width or int(getattr(attribute, "w", 0) or 0)
                height = height or int(getattr(attribute, "h", 0) or 0)
            elif attribute_name == "DocumentAttributeAnimated" and kind == "File":
                kind = "GIF"
        if kind == "File":
            if mime == "image/gif":
                kind = "GIF"
            elif mime.startswith("image/"):
                kind = "Image"
            elif mime.startswith("video/"):
                kind = "Video"
            elif mime.startswith("audio/"):
                kind = "Audio"
    return {
        "has_media": photo is not None or document is not None,
        "name": name,
        "size": size,
        "mime": mime,
        "kind": kind,
        "width": width,
        "height": height,
        "duration": duration,
    }


def find_local_matches(
    download_dir: Path, name: str | None, size: int | None, *, kind: str = "",
) -> list[Path]:
    """Find local files with the same name and size, or same-size photos when unnamed."""
    if not download_dir.is_dir() or (not name and size is None):
        return []
    matches: list[Path] = []
    for candidate in sorted(download_dir.rglob("*"), key=lambda path: str(path).lower()):
        if not candidate.is_file() or candidate.name.endswith((".aria2", ".part")):
            continue
        try:
            if size is not None and candidate.stat().st_size != size:
                continue
        except OSError:
            continue
        if name is not None:
            if candidate.name == name:
                matches.append(candidate)
        elif kind == "Photo" and is_image_file(candidate):
            matches.append(candidate)
        if len(matches) >= 3:
            break
    return matches


def format_peek_info(
    info: dict[str, Any], download_dir: Path, *, caption: str = "",
) -> str:
    """Build the text card for .peek on a replied media message."""
    lines = ["**Telegram media**"]
    if info.get("name"):
        lines.append(f"Name: `{display_name(str(info['name']), 100)}`")
    lines.append(f"Type: `{info.get('kind') or 'File'}`")
    if info.get("size") is not None:
        lines.append(f"Size: `{format_bytes(info['size'])}`")
    if info.get("width") and info.get("height"):
        lines.append(f"Resolution: `{info['width']}x{info['height']}`")
    if info.get("duration"):
        lines.append(f"Duration: `{format_duration(info['duration'])}`")
    if info.get("mime"):
        lines.append(f"MIME: `{info['mime']}`")
    if caption:
        lines.append(f"Caption: `{display_name(caption, 200)}`")
    matches = find_local_matches(
        download_dir, info.get("name"), info.get("size"), kind=str(info.get("kind") or ""),
    )
    if matches:
        try:
            root = download_dir.resolve()
        except OSError:
            root = download_dir
        listed = []
        for path in matches:
            try:
                listed.append(str(path.relative_to(root)))
            except ValueError:
                listed.append(path.name)
        same = "same name and size" if info.get("name") else "same size"
        lines.append(f"Saved copy: `{display_name(', '.join(listed), 150)}` ({same})")
    else:
        lines.append("Saved copy: none with the same name and size.")
    return "\n".join(lines)


def _parse_chat_target(raw: str) -> int | str | None:
    text = raw.strip()
    if not text:
        return None
    if re.fullmatch(r"[-+]?[0-9]{1,20}", text):
        return int(text)
    if text.lower().startswith(("http://", "https://")):
        parts = urlparse(text).path.strip("/").split("/")
        if not parts or parts[0].lower() == "c":
            return None
        text = parts[0]
    if text.startswith("@"):
        text = text[1:]
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", text):
        return text
    return None


def _message_caption(message: Any) -> str:
    return str(getattr(message, "raw_text", None) or getattr(message, "message", None) or "").strip()


def _chat_media_page(
    label: str, media: list[Any], *, count: int, peer: Any, notice: str = "",
) -> MenuPage:
    from .command_menus import show_dashboard

    lines = [f"**Media in {label}** · latest {len(media)}"]
    lines.append(f"Scanned the last {PEEK_MESSAGE_SCAN} messages. Only chats this account can access.")
    if notice:
        lines.append(notice)
    rows: list[list[tuple[str, Any]]] = []
    buttons: list[tuple[str, Any]] = []
    for index, message in enumerate(media, start=1):
        info = reply_file_info(message)
        when = ""
        created = getattr(message, "date", None)
        if created is not None and hasattr(created, "strftime"):
            when = created.strftime(" · %d-%m %H:%M")
        size = f" · {format_bytes(info['size'])}" if info.get("size") is not None else ""
        caption = _message_caption(message) or str(info.get("name") or "")
        suffix = f" · `{display_name(caption, 40)}`" if caption else ""
        lines.append(f"{index}. {info['kind']}{size}{when}{suffix}")
        buttons.append((f"Show {index}", partial(
            _forward_media, peer=peer, message_id=getattr(message, "id", index),
            label=label, count=count,
        )))
    rows.extend(buttons[start : start + 2] for start in range(0, len(buttons), 2))
    rows.append([("Menu", show_dashboard)])
    return MenuPage("\n".join(lines), rows)


async def _forward_media(
    click: Any, *, peer: Any, message_id: int, label: str, count: int,
) -> None:
    await click.show(MenuPage("Showing the media in this chat..."))
    client = click.ctx.client
    forward = getattr(client, "forward_messages", None)
    notice = "Could not show that media. It may be restricted or deleted."
    if callable(forward):
        try:
            await forward(click.origin.chat_id, message_id, from_peer=peer)
        except Exception as exc:
            logger.warning("Could not forward a chat media preview (%s).", type(exc).__name__)
        else:
            notice = "Showed the media in this chat."
    await _show_chat_media(click, target=label, count=count, notice=notice, peer=peer)


async def _show_chat_media(
    click: Any, *, target: str, count: int, notice: str = "", peer: Any = None,
) -> None:
    label = target if isinstance(target, str) else f"ID {target}"
    if peer is None:
        parsed = _parse_chat_target(target)
        client = click.ctx.client
        get_entity = getattr(client, "get_entity", None)
        if parsed is None or client is None or not callable(get_entity):
            await click.show(MenuPage("Could not find that chat. Use an ID, @username, or t.me link.", [
                [("Menu", _menu_action())],
            ]))
            return
        try:
            peer = await asyncio.wait_for(get_entity(parsed), timeout=10)
        except Exception as exc:
            logger.debug("Could not resolve a chat for preview (%s).", type(exc).__name__)
            await click.show(MenuPage(
                "Could not find that chat. Use an ID, @username, or t.me link that this account can access.",
                [[("Menu", _menu_action())]],
            ))
            return
        username = getattr(peer, "username", None)
        label = f"@{username}" if username else label
    get_messages = getattr(click.ctx.client, "get_messages", None)
    if not callable(get_messages):
        await click.show(MenuPage("Telegram messages are unavailable.", [[("Menu", _menu_action())]]))
        return
    if not notice:
        await click.show(MenuPage("Loading recent media..."))
    try:
        messages = await asyncio.wait_for(
            get_messages(peer, limit=PEEK_MESSAGE_SCAN), timeout=20,
        )
    except Exception as exc:
        logger.debug("Could not load chat media (%s).", type(exc).__name__)
        await click.show(MenuPage("Could not load messages from that chat.", [[("Menu", _menu_action())]]))
        return
    media = []
    for message in messages or []:
        if reply_file_info(message).get("has_media"):
            media.append(message)
        if len(media) >= count:
            break
    if not media:
        await click.show(MenuPage(
            f"No recent photos or videos were found in {label}." + (f"\n{notice}" if notice else ""),
            [[("Menu", _menu_action())]],
        ))
        return
    await click.show(_chat_media_page(label, media, count=count, peer=peer, notice=notice))


def _menu_action() -> Any:
    from .command_menus import show_dashboard

    return show_dashboard


async def handle_peek(event: Any, args: str, ctx: Any) -> None:
    """Handle .peek on a replied media message or .peek <chat> [count]."""
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    raw = args.strip()
    if not raw:
        getter = getattr(event, "get_reply_message", None)
        reply = await getter() if callable(getter) else None
        if reply is None:
            await safe_edit(
                event,
                f"Reply to a photo, video, or file with `{prefix}peek`, "
                f"or use `{prefix}peek <@chat> [count]`.",
            )
            return
        info = reply_file_info(reply)
        if not info["has_media"]:
            await safe_edit(event, "This message has no photo, video, or file.")
            return
        await safe_edit(
            event,
            format_peek_info(info, ctx.config.download_dir, caption=_message_caption(reply)),
        )
        return

    count = PEEK_DEFAULT_COUNT
    target = raw
    tokens = raw.split()
    if len(tokens) == 2 and tokens[1].isdigit():
        target, raw_count = tokens[0], int(tokens[1])
        if not 1 <= raw_count <= PEEK_MAX_COUNT:
            await safe_edit(event, f"Choose a count from 1 to {PEEK_MAX_COUNT}.")
            return
        count = raw_count
    if len(tokens) > 2:
        await safe_edit(event, f"Use `{prefix}peek <@chat> [count]`.")
        return
    if ctx.client is None:
        await safe_edit(event, "Telegram is unavailable.")
        return
    parsed = _parse_chat_target(target)
    if parsed is None:
        await safe_edit(event, f"Use `{prefix}peek` on a reply, or `{prefix}peek <@chat> [count]`.")
        return
    get_entity = getattr(ctx.client, "get_entity", None)
    get_messages = getattr(ctx.client, "get_messages", None)
    if not callable(get_entity) or not callable(get_messages):
        await safe_edit(event, "Telegram is unavailable.")
        return
    await safe_edit(event, "Loading recent media...")
    try:
        peer = await asyncio.wait_for(get_entity(parsed), timeout=10)
    except Exception as exc:
        logger.debug("Could not resolve a chat for peek (%s).", type(exc).__name__)
        await safe_edit(
            event,
            "Could not find that chat. Use an ID, @username, or t.me link that this account can access.",
        )
        return
    username = getattr(peer, "username", None)
    if username:
        label = f"@{username}"
    elif isinstance(target, str):
        label = target if target.startswith("@") else f"@{target}"
    else:
        label = f"ID {target}"
    try:
        messages = await asyncio.wait_for(get_messages(peer, limit=PEEK_MESSAGE_SCAN), timeout=20)
    except Exception as exc:
        logger.debug("Could not load chat media (%s).", type(exc).__name__)
        await safe_edit(event, "Could not load messages from that chat.")
        return
    media = []
    for message in messages or []:
        if reply_file_info(message).get("has_media"):
            media.append(message)
        if len(media) >= count:
            break
    if not media:
        await safe_edit(
            event,
            f"No recent photos or videos were found in `{display_name(label, 80)}` (last {PEEK_MESSAGE_SCAN} messages).",
        )
        return
    page = _chat_media_page(label, media, count=count, peer=peer)
    if await open_inline_menu(event, ctx, page) is not None:
        return
    lines = [page.text, "", "Forward a media message to this chat in Telegram to view it."]
    await safe_edit(event, "\n".join(lines))


async def handle_thumb(event: Any, args: str, ctx: Any) -> None:
    """Handle .thumb <file> [seconds]: save a JPEG thumbnail or a short MP4 clip."""
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    raw = args.strip()
    seconds: int | None = None
    if raw:
        parts = raw.rsplit(maxsplit=1)
        if len(parts) == 2 and parts[1].isdigit():
            raw, second_text = parts[0].strip(), parts[1]
            seconds = int(second_text)
            if not 1 <= seconds <= MAX_CLIP_SECONDS:
                await safe_edit(event, f"Choose a clip length from 1 to {MAX_CLIP_SECONDS} seconds.")
                return
    raw = _clean_path_arg(raw)
    if not raw:
        await safe_edit(event, f"Use `{prefix}thumb <file> [seconds]`.")
        return
    source = resolve_safe_download_path(ctx.config.download_dir, raw)
    if source is None or not source.is_file():
        await safe_edit(event, f"`{raw}` was not found in `{ctx.config.download_dir}`.")
        return
    if not is_video_file(source):
        await safe_edit(event, f"Choose a video file for `{prefix}thumb`.")
        return
    if shutil.which("ffmpeg") is None:
        await safe_edit(event, "ffmpeg was not found on PATH. Install ffmpeg first.")
        return
    if seconds is None:
        target = source.with_name(f"{source.stem}.thumb.jpg")
        await safe_edit(event, f"Creating a thumbnail for `{display_name(source.name)}`...")
        try:
            await make_thumbnail(source, target)
        except (OSError, RuntimeError) as exc:
            await safe_edit(event, f"Could not create the thumbnail ({exc}).")
            return
        caption = f"**Thumbnail** · `{display_name(source.name)}` ({format_bytes(target.stat().st_size)})"
    else:
        target = source.with_name(f"{source.stem}.preview.mp4")
        await safe_edit(event, f"Creating a {seconds}s preview clip for `{display_name(source.name)}`...")
        try:
            await make_clip(source, target, seconds)
        except (OSError, RuntimeError) as exc:
            await safe_edit(event, f"Could not create the preview clip ({exc}).")
            return
        caption = (
            f"**Preview clip** · `{display_name(source.name)}` · {seconds}s "
            f"({format_bytes(target.stat().st_size)})"
        )
    try:
        await event.reply(caption, file=str(target))
    except Exception as exc:
        logger.warning("Could not send the thumb preview (%s).", type(exc).__name__)
        await safe_edit(event, f"Saved `{display_name(target.name)}` in `{ctx.config.download_dir}`.")
        return
    await safe_edit(event, f"Saved `{display_name(target.name)}` and sent its preview.")
