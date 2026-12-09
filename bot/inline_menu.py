"""Post and update interactive replies through the Telegram companion bot."""

from __future__ import annotations

import asyncio
import logging
import secrets
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from .auth import is_owner
from .inline_bot import send_inline_menu

if TYPE_CHECKING:
    from .handlers import AppContext

logger = logging.getLogger("userbot.inline_menu")
MAX_OPEN_MENUS = 64
MenuAction = Callable[["MenuClick"], Awaitable[None]]
MenuButton = tuple[str, MenuAction]


@dataclass
class MenuPage:
    text: str
    rows: list[list[MenuButton]] = field(default_factory=list)


@dataclass
class InlineMenu:
    origin: Any
    page: MenuPage
    revision: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class MenuClick:
    ctx: AppContext
    event: Any
    menu_id: str
    menu: InlineMenu

    @property
    def origin(self) -> Any:
        return self.menu.origin

    async def show(self, page: MenuPage) -> None:
        revision = self.menu.revision + 1
        await self.event.edit(page.text, buttons=_buttons(self.menu_id, page, revision), link_preview=False)
        self.menu.page = page
        self.menu.revision = revision

    async def edit(self, text: str) -> None:
        # Command handlers can use a menu as a message when reporting progress.
        await self.show(MenuPage(text))


def is_owner_chat(event: Any, ctx: AppContext) -> bool:
    return getattr(event, "chat_id", None) == ctx.owner_id


def display_name(value: str, limit: int = 80) -> str:
    name = " ".join(value.replace("`", "'").split())
    return name if len(name) <= limit else name[: limit - 1] + "…"


def _buttons(menu_id: str, page: MenuPage, revision: int) -> list[list[Any]] | None:
    from telethon import Button

    return [
        [
            Button.inline(label, f"menu:{menu_id}:{revision}:{row_index}:{column_index}")
            for column_index, (label, _) in enumerate(row)
        ]
        for row_index, row in enumerate(page.rows)
    ] or None


async def open_inline_menu(origin: Any, ctx: AppContext, page: MenuPage) -> bool:
    """Post a reply to the original command and keep its chat context for later clicks."""
    username = ctx.magnet_menu_username
    if ctx.client is None or not username:
        return False
    menu_id = secrets.token_hex(8)
    ctx.inline_menus[menu_id] = InlineMenu(origin, page)
    try:
        await asyncio.wait_for(send_inline_menu(ctx.client, username, origin, f"menu:{menu_id}"), timeout=10)
    except asyncio.CancelledError:
        ctx.inline_menus.pop(menu_id, None)
        raise
    except Exception as exc:
        ctx.inline_menus.pop(menu_id, None)
        logger.warning("Could not send an inline menu (%s).", type(exc).__name__)
        return False
    if len(ctx.inline_menus) > MAX_OPEN_MENUS:
        ctx.inline_menus.pop(next(iter(ctx.inline_menus)))
    return True


async def handle_menu_query(event: Any, ctx: AppContext, menu_id: str) -> None:
    results = []
    menu = ctx.inline_menus.get(menu_id)
    if event.sender_id == (ctx.self_id or ctx.owner_id) and menu is not None:
        results.append(event.builder.article(
            "Userbot controls", text=menu.page.text, link_preview=False,
            buttons=_buttons(menu_id, menu.page, menu.revision),
        ))
    await event.answer(results, cache_time=0, private=True)


async def handle_menu_button(event: Any, ctx: AppContext) -> None:
    if not is_owner(event.sender_id, ctx.owner_id):
        await event.answer("Only the userbot owner can use this menu.", alert=True)
        return
    try:
        _, menu_id, revision, row, column = event.data.decode("ascii").split(":")
        revision, row, column = int(revision), int(row), int(column)
        if min(revision, row, column) < 0:
            raise ValueError
    except ValueError:
        await event.answer("This menu button is unavailable.", alert=True)
        return

    menu = ctx.inline_menus.get(menu_id)
    if menu is None:
        await event.answer("This menu has expired. Send the command again.", alert=True)
        return
    if menu.lock.locked():
        await event.answer("This menu is processing an action. Try again shortly.")
        return

    async with menu.lock:
        try:
            if menu.revision != revision:
                raise IndexError
            _, action = menu.page.rows[row][column]
        except IndexError:
            await event.answer("This button is out of date. Use the current menu.", alert=True)
            return
        ctx.inline_menus[menu_id] = ctx.inline_menus.pop(menu_id)
        await event.answer()
        click = MenuClick(ctx, event, menu_id, menu)
        try:
            await action(click)
        except Exception as exc:
            logger.warning("Could not complete an inline action (%s).", type(exc).__name__)
            await click.show(MenuPage("Could not complete this action. Send the command again."))
