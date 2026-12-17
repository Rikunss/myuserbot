"""Store and find the custom photo or GIF shown on the .menu dashboard."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger("userbot.menu_media")

IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp")
ANIMATION_SUFFIXES = (".gif", ".mp4")
ALLOWED_SUFFIXES = IMAGE_SUFFIXES + ANIMATION_SUFFIXES
SAVED_STEM = "menu-media"
MAX_MENU_MEDIA_BYTES = 10 * 1024 * 1024
PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MEDIA_DIR = PROJECT_ROOT / "assets"
_MIME_SUFFIXES = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
}


class MenuMediaError(ValueError):
    """Raised when a replied-to attachment cannot be used as the menu image."""


def media_kind(media: str | Path) -> str:
    """Return gif for animations and photo for still images."""
    return "gif" if Path(media).suffix.lower() in ANIMATION_SUFFIXES else "photo"


def managed_menu_media(data_dir: Path) -> Path | None:
    """Return the file saved by .menuimage, if it exists."""
    for suffix in ALLOWED_SUFFIXES:
        candidate = data_dir / f"{SAVED_STEM}{suffix}"
        if candidate.is_file():
            return candidate
    return None


def clear_menu_media(data_dir: Path) -> bool:
    """Delete the file saved by .menuimage and report if one was removed."""
    removed = False
    for suffix in ALLOWED_SUFFIXES:
        candidate = data_dir / f"{SAVED_STEM}{suffix}"
        if candidate.is_file():
            candidate.unlink()
            removed = True
    return removed


def save_menu_media(data_dir: Path, suffix: str, data: bytes) -> Path:
    """Replace the saved menu image with the given bytes."""
    if suffix not in ALLOWED_SUFFIXES:
        raise ValueError("Unsupported menu image type.")
    if not data or len(data) > MAX_MENU_MEDIA_BYTES:
        raise ValueError("Use a photo or GIF up to 10 MB.")
    data_dir.mkdir(parents=True, exist_ok=True)
    temp = data_dir / f"{SAVED_STEM}.tmp"
    temp.write_bytes(data)
    for old_suffix in ALLOWED_SUFFIXES:
        old = data_dir / f"{SAVED_STEM}{old_suffix}"
        if old.is_file():
            old.unlink()
    target = data_dir / f"{SAVED_STEM}{suffix}"
    temp.replace(target)
    return target


def resolve_menu_media(config: Any) -> Path | None:
    """Find the menu image: .menuimage file, then MENU_MEDIA, then assets/menu.*."""
    saved = managed_menu_media(config.data_dir)
    if saved is not None:
        return saved
    configured = str(getattr(config, "menu_media", "") or "").strip()
    if configured:
        path = Path(configured).expanduser()
        if not path.is_absolute() and not path.is_file():
            candidate = PROJECT_ROOT / path
            if candidate.is_file():
                path = candidate
        if path.is_file() and path.suffix.lower() in ALLOWED_SUFFIXES:
            return path
        logger.debug("MENU_MEDIA was not found or uses an unsupported file type.")
    for suffix in ALLOWED_SUFFIXES:
        default = DEFAULT_MEDIA_DIR / f"menu{suffix}"
        if default.is_file():
            return default
    return None


def detect_media_suffix(reply: Any) -> str | None:
    """Return the file suffix for a photo, GIF, or animation message."""
    if getattr(reply, "photo", None) is not None:
        return ".jpg"
    document = getattr(reply, "document", None)
    mime = str(getattr(document, "mime_type", "") or "").lower()
    if mime in _MIME_SUFFIXES:
        return _MIME_SUFFIXES[mime]
    name = str(getattr(getattr(reply, "file", None), "name", "") or "")
    suffix = Path(name).suffix.lower()
    return suffix if suffix in ALLOWED_SUFFIXES else None


async def _read_menu_image_reply(event: Any, prefix: str) -> tuple[str, bytes]:
    usage = (
        f"Reply to a photo or GIF with `{prefix}menuimage`, "
        f"or send `{prefix}menuimage clear`."
    )
    get_reply = getattr(event, "get_reply_message", None)
    if get_reply is None:
        raise MenuMediaError(usage)
    try:
        reply = await get_reply()
    except Exception:
        raise MenuMediaError("Could not read the replied message.") from None
    if reply is None:
        raise MenuMediaError(usage)
    suffix = detect_media_suffix(reply)
    if suffix is None:
        raise MenuMediaError(usage)
    size = getattr(getattr(reply, "file", None), "size", None)
    if isinstance(size, int) and size > MAX_MENU_MEDIA_BYTES:
        raise MenuMediaError("Use a photo or GIF up to 10 MB.")
    try:
        data = await reply.download_media(file=bytes)
    except Exception:
        raise MenuMediaError("Could not download the menu image from Telegram.") from None
    if not isinstance(data, bytes) or not data:
        raise MenuMediaError("Could not read the menu image attachment.")
    if len(data) > MAX_MENU_MEDIA_BYTES:
        raise MenuMediaError("Use a photo or GIF up to 10 MB.")
    return suffix, data


async def handle_menu_image(event: Any, args: str, ctx: Any) -> None:
    """Set or clear the .menu photo/GIF from Saved Messages."""
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    if (
        ctx.self_id is None
        or getattr(event, "chat_id", None) != ctx.self_id
        or getattr(event, "sender_id", None) != ctx.self_id
    ):
        await safe_edit(event, f"Run `{prefix}menuimage` in Saved Messages on the userbot account.")
        return
    action = args.strip().lower()
    if action in {"clear", "off", "remove", "reset"}:
        try:
            removed = clear_menu_media(ctx.config.data_dir)
        except OSError:
            await safe_edit(event, "Could not clear the menu image. Check DATA_DIR permissions.")
            return
        if removed:
            await safe_edit(event, f"Menu image cleared. Send `{prefix}menu` to use the text menu.")
        else:
            await safe_edit(event, "No custom menu image is saved.")
        return
    if action:
        await safe_edit(event, f"Reply to a photo or GIF with `{prefix}menuimage`, or send `{prefix}menuimage clear`.")
        return
    try:
        suffix, data = await _read_menu_image_reply(event, prefix)
    except MenuMediaError as exc:
        await safe_edit(event, str(exc))
        return
    try:
        save_menu_media(ctx.config.data_dir, suffix, data)
    except (OSError, ValueError):
        await safe_edit(event, "Could not save the menu image. Check DATA_DIR permissions.")
        return
    await safe_edit(event, f"Menu image saved. Send `{prefix}menu` to open it.")
