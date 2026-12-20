"""Run the Telegram companion bot and post its inline menus."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from .inline_search import handle_file_query, handle_yt_query
from .magnet_menu import handle_magnet_button, handle_magnet_query

if TYPE_CHECKING:
    from .handlers import AppContext

logger = logging.getLogger("userbot.inline_bot")
INLINE_QUERY_PATTERN = r"^(?:magnet:([0-9a-f]+)|menu:[0-9a-f]{16}|info[ \t]+\S+[ \t]*|file[ \t]+.+|yt[ \t]+.+|cari[ \t]+.+)$"


async def send_inline_menu(
    client: Any, username: str, command: Any, query: str, *, reply_to_command: bool = True,
) -> Any:
    chat = await command.get_input_chat()
    if chat is None:
        raise ValueError("The chat where the command was sent could not be found.")
    results = await client.inline_query(username, query, entity=chat)
    if not results:
        raise ValueError("The companion bot returned no inline results.")

    reply_to = command.id
    if not reply_to_command:
        # Keep the menu in the command's topic or reply thread.
        reply = getattr(command, "reply_to", None)
        reply_to = getattr(reply, "reply_to_top_id", None)
        reply_peer = getattr(reply, "reply_to_peer_id", None)
        if reply_to is None and reply_peer in (None, getattr(command, "peer_id", None)):
            reply_to = getattr(reply, "reply_to_msg_id", None)
    return await results[0].click(entity=chat, reply_to=reply_to)


async def start_inline_bot(ctx: AppContext) -> None:
    token = ctx.config.magnet_menu_bot_token
    if not token:
        return
    bot_id, separator, secret = token.partition(":")
    if not separator or not bot_id.isascii() or not bot_id.isdigit() or not secret:
        logger.warning("Invalid MAGNET_MENU_BOT_TOKEN.")
        return

    from telethon import TelegramClient, events
    from telethon.errors import MessageNotModifiedError

    from .inline_menu import handle_menu_button, handle_menu_query
    from .download_menus import handle_info_query

    bot = None
    try:
        bot = TelegramClient(
            str(ctx.config.data_dir / f"magnet-menu-{bot_id}"),
            ctx.config.api_id, ctx.config.api_hash, connection_retries=1,
            proxy=ctx.config.telegram_proxy_config,
        )
        await asyncio.wait_for(bot.start(bot_token=token), timeout=15)
        account = await asyncio.wait_for(bot.get_me(), timeout=5)
        if account is None or not account.bot or str(account.id) != bot_id or not account.username:
            raise ValueError("The companion bot's identity does not match the token.")
    except Exception as exc:
        logger.warning("Could not start the companion bot (%s).", type(exc).__name__)
        if bot is not None:
            with suppress(Exception):
                await asyncio.wait_for(bot.disconnect(), timeout=5)
        return

    @bot.on(events.InlineQuery(pattern=INLINE_QUERY_PATTERN))
    async def on_query(event: Any) -> None:
        try:
            query = event.pattern_match.group(0)
            if query.startswith("menu:"):
                await handle_menu_query(event, ctx, query.removeprefix("menu:"))
            elif query.startswith("info"):
                await handle_info_query(event, ctx, query.split(maxsplit=1)[1].strip())
            elif query.startswith("file"):
                await handle_file_query(event, ctx, query.split(maxsplit=1)[1].strip())
            elif query.startswith("yt"):
                await handle_yt_query(event, ctx, query.split(maxsplit=1)[1].strip())
            elif query.startswith("cari"):
                from .search import handle_find_query

                await handle_find_query(event, ctx, query.split(maxsplit=1)[1].strip())
            else:
                await handle_magnet_query(event, ctx)
        except Exception as exc:
            logger.warning("Could not prepare an inline menu (%s).", type(exc).__name__)

    @bot.on(events.CallbackQuery(pattern=rb"^(?:captcha|help|magnet|menu|pmpermit):"))
    async def on_button(event: Any) -> None:
        try:
            if event.data.startswith(b"captcha:"):
                from .captcha import handle_captcha_button

                await handle_captcha_button(event, ctx)
            elif event.data.startswith(b"pmpermit:"):
                from .pm_permit import handle_pm_button

                await handle_pm_button(event, ctx)
            elif event.data.startswith(b"menu:"):
                await handle_menu_button(event, ctx)
            elif event.data.startswith(b"help:"):
                await event.answer("This menu has expired. Send the command again.", alert=True)
            else:
                await handle_magnet_button(event, ctx)
        except MessageNotModifiedError:
            pass
        except Exception as exc:
            logger.warning("Could not update an inline menu (%s).", type(exc).__name__)

    @bot.on(events.NewMessage(pattern=r"^/start(?:@\w+)?(?:\s|$)"))
    async def on_start(event: Any) -> None:
        if event.sender_id != ctx.owner_id or event.chat_id != ctx.owner_id:
            return
        try:
            prefix = ctx.config.cmd_prefix
            await event.respond(
                f"Send `{prefix}menu` to open the dashboard or `{prefix}mirror <magnet>` to select files."
            )
        except Exception as exc:
            logger.warning("Could not send the companion bot instructions (%s).", type(exc).__name__)

    ctx.magnet_menu_bot = bot
    ctx.magnet_menu_username = account.username
