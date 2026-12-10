"""Show the signed-in account or the sender of a replied-to message."""

from __future__ import annotations

import logging
from html import escape
from typing import TYPE_CHECKING, Any

from .handlers import command_feedback

if TYPE_CHECKING:
    from .handlers import AppContext

logger = logging.getLogger("userbot.profile")


def telegram_user_names(user: Any) -> tuple[str, str | None]:
    """Return a Telegram user's display name and username."""
    name = " ".join(part for part in (getattr(user, "first_name", None), getattr(user, "last_name", None)) if part)
    aliases = getattr(user, "usernames", None) or []
    username = getattr(user, "username", None) or next((alias.username for alias in aliases if alias.active), None)
    return name.strip(), username


async def handle_profile(event: Any, ctx: AppContext) -> None:
    client = ctx.client
    if client is None:
        await command_feedback(event, ctx, "The Telegram client is unavailable.")
        return

    from telethon.errors import RPCError
    from telethon.tl.functions.users import GetFullUserRequest
    from telethon.tl.types import Photo, User

    replying = getattr(event, "is_reply", False)
    reply = None
    try:
        if replying:
            reply = await event.get_reply_message()
            user = await reply.get_sender() if reply is not None else None
        else:
            user = await client.get_me()
    except (RPCError, OSError, ValueError) as exc:
        logger.debug("Could not resolve the profile sender (%s).", type(exc).__name__)
        user = None
    if not isinstance(user, User) or user.deleted:
        message = "This message has no visible Telegram user profile." if replying else "Could not load your profile."
        await command_feedback(event, ctx, message)
        return

    full = None
    try:
        result = await client(GetFullUserRequest(user))
    except (RPCError, OSError, TypeError, ValueError) as exc:
        logger.debug("Could not load optional profile details (%s).", type(exc).__name__)
    else:
        full = result.full_user
        user = next((entry for entry in result.users if isinstance(entry, User) and entry.id == user.id), user)

    name, username = telegram_user_names(user)
    lines = ["<b>Telegram profile</b>", f"<b>Name</b> {escape(name or 'Telegram user')}"]
    if username:
        lines.append(f"<b>Username</b> @{escape(username)}")
    lines.append(f"<b>User ID</b> <code>{user.id}</code>")
    if user.bot:
        lines.append("<b>Account</b> Bot")
    if user.verified:
        lines.append("<b>Verified</b> Yes")
    if full is not None and full.about:
        lines.append(f"\n<b>Bio</b>\n{escape(full.about)}")
    text = "\n".join(lines)

    chat_id = getattr(event, "chat_id", None)
    target = reply if reply is not None and chat_id is not None and reply.chat_id == chat_id else event
    photo = None
    if full is not None:
        photo = full.profile_photo if isinstance(full.profile_photo, Photo) else full.fallback_photo
    if isinstance(photo, Photo):
        try:
            await target.reply(text, file=photo, parse_mode="html")
            return
        except (RPCError, OSError, ValueError) as exc:
            logger.debug("Could not attach the profile photo (%s).", type(exc).__name__)
    await target.reply(text, parse_mode="html", link_preview=False)
