"""Post and update interactive replies through the Telegram companion bot."""

from __future__ import annotations

import asyncio
import logging
import secrets
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from .auth import is_owner
from .inline_bot import send_inline_menu
from .menu_media import media_kind

if TYPE_CHECKING:
    from .handlers import AppContext

logger = logging.getLogger("userbot.inline_menu")
MAX_OPEN_MENUS = 64
MENU_IDLE_TIMEOUT_SECONDS = 30
AUTO_REFRESH_SECONDS = 4.0
MenuAction = Callable[["MenuClick"], Awaitable[None]]
MenuButton = tuple[str, MenuAction]


@dataclass
class MenuPage:
    text: str
    rows: list[list[MenuButton]] = field(default_factory=list)
    media: str | None = None


@dataclass
class InlineMenu:
    origin: Any
    page: MenuPage
    revision: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    message: Any = None
    expire_on_idle: bool = False
    expiration: asyncio.Task[None] | None = None
    menu_id: str = ""
    event: Any = None
    refresh_task: asyncio.Task[None] | None = None
    scope: Any = None
    owner_user_id: int | None = None
    media_message: bool = False


@dataclass
class MenuClick:
    ctx: AppContext
    event: Any
    menu_id: str
    menu: InlineMenu

    @property
    def origin(self) -> Any:
        origin = self.menu.origin
        scope = self.menu.scope
        if scope is not None:
            from .handlers import DelegatedCommand

            if not isinstance(origin, DelegatedCommand):
                return DelegatedCommand(origin, scope)
        return origin

    async def show(self, page: MenuPage) -> None:
        revision = self.menu.revision + 1
        if (page.media is not None) != self.menu.media_message:
            # Telegram cannot edit a text message into a photo/GIF message or back.
            await self._replace_message(page, revision)
            return
        buttons = _buttons(self.menu_id, page, revision)
        if self.event is not None:
            await self.event.edit(page.text, buttons=buttons, link_preview=False)
        else:
            bot = self.ctx.magnet_menu_bot
            message = self.menu.message
            if bot is None or message is None:
                raise RuntimeError("The menu can no longer be edited.")
            await bot.edit_message(message.chat_id, message.id, page.text, buttons=buttons, link_preview=False)
        self.menu.page = page
        self.menu.revision = revision

    async def _replace_message(self, page: MenuPage, revision: int) -> None:
        ctx = self.ctx
        username = ctx.magnet_menu_username
        old_message = self.menu.message
        if ctx.client is None or not username or old_message is None:
            raise RuntimeError("The menu can no longer be edited.")
        previous_page, previous_revision = self.menu.page, self.menu.revision
        self.menu.page = page
        self.menu.revision = revision
        try:
            new_message = await asyncio.wait_for(
                send_inline_menu(ctx.client, username, old_message, f"menu:{self.menu_id}", reply_to_command=False),
                timeout=10,
            )
        except BaseException:
            self.menu.page = previous_page
            self.menu.revision = previous_revision
            raise
        self.menu.message = new_message
        self.menu.origin = new_message
        self.menu.event = None
        delete = getattr(old_message, "delete", None)
        if callable(delete):
            try:
                await delete()
            except Exception as exc:
                logger.warning("Could not delete an old menu message (%s).", type(exc).__name__)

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


async def _media_result(builder: Any, media: str, caption: str, buttons: Any) -> Any:
    """Build a photo or GIF inline result with a caption and buttons."""
    if media_kind(media) == "gif":
        mime = "video/mp4" if media.lower().endswith(".mp4") else "image/gif"
        return await builder.document(
            media, "Userbot menu", description="Tap to open the controls",
            type="gif", mime_type=mime, text=caption, link_preview=False, buttons=buttons,
        )
    return await builder.photo(media, text=caption, link_preview=False, buttons=buttons)


def schedule_menu_expiry(
    ctx: AppContext, message: Any, *, menu_id: str | None = None,
) -> asyncio.Task[None] | None:
    delete = getattr(message, "delete", None)
    if menu_id is None and not callable(delete):
        return None

    async def expire() -> None:
        while True:
            await asyncio.sleep(MENU_IDLE_TIMEOUT_SECONDS)
            if ctx.queue is not None and ctx.queue.get_active_tasks():
                continue
            break
        target = message
        if menu_id is not None:
            menu = ctx.inline_menus.pop(menu_id, None)
            if menu is not None:
                _cancel_refresh(menu)
                if menu.message is not None:
                    target = menu.message
        target_delete = getattr(target, "delete", None)
        if callable(target_delete):
            try:
                await target_delete()
            except Exception as exc:
                logger.warning("Could not delete an idle dashboard message (%s).", type(exc).__name__)

    task = asyncio.create_task(expire())
    ctx.pending_menu_expirations.add(task)
    task.add_done_callback(ctx.pending_menu_expirations.discard)
    return task


def _cancel_expiry(menu: InlineMenu) -> None:
    if menu.expiration is not None:
        menu.expiration.cancel()
        menu.expiration = None


def _cancel_refresh(menu: InlineMenu) -> None:
    if menu.refresh_task is not None:
        menu.refresh_task.cancel()
        menu.refresh_task = None


def schedule_menu_refresh(ctx: AppContext, menu_id: str, menu: InlineMenu, refresh: MenuAction) -> None:
    """Redraw a menu every few seconds while tasks are active."""
    _cancel_refresh(menu)
    if menu.event is None and ctx.magnet_menu_bot is None:
        return

    async def loop() -> None:
        while ctx.inline_menus.get(menu_id) is menu:
            if ctx.queue is None or not ctx.queue.get_active_tasks():
                return
            await asyncio.sleep(AUTO_REFRESH_SECONDS)
            if ctx.inline_menus.get(menu_id) is not menu:
                return
            if menu.lock.locked():
                continue
            async with menu.lock:
                if ctx.inline_menus.get(menu_id) is not menu:
                    return
                click = MenuClick(ctx, menu.event, menu_id, menu)
                try:
                    await refresh(click)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Could not refresh an inline menu (%s).", type(exc).__name__)
                    return

    task = asyncio.create_task(loop())
    menu.refresh_task = task
    ctx.pending_menu_expirations.add(task)
    task.add_done_callback(ctx.pending_menu_expirations.discard)


def _schedule_idle_expiry(ctx: AppContext, menu_id: str, menu: InlineMenu) -> None:
    if menu.expire_on_idle:
        _cancel_expiry(menu)
        menu.expiration = schedule_menu_expiry(ctx, menu.message, menu_id=menu_id)


async def open_inline_menu(
    origin: Any, ctx: AppContext, page: MenuPage, *, expire_on_idle: bool = False, replace_command: bool = True,
) -> InlineMenu | None:
    """Post a menu and keep its chat context for later clicks."""
    username = ctx.magnet_menu_username
    if ctx.client is None or not username:
        return None
    menu_id = secrets.token_hex(8)
    scope = getattr(origin, "scope", None)
    menu = InlineMenu(
        origin, page, expire_on_idle=expire_on_idle, menu_id=menu_id,
        scope=scope, owner_user_id=scope.user_id if scope is not None else ctx.owner_id,
    )
    ctx.inline_menus[menu_id] = menu
    try:
        menu.message = await asyncio.wait_for(
            send_inline_menu(ctx.client, username, origin, f"menu:{menu_id}", reply_to_command=not replace_command),
            timeout=10,
        )
    except asyncio.CancelledError:
        ctx.inline_menus.pop(menu_id, None)
        _cancel_expiry(menu)
        raise
    except Exception as exc:
        ctx.inline_menus.pop(menu_id, None)
        _cancel_expiry(menu)
        logger.warning("Could not send an inline menu (%s).", type(exc).__name__)
        return None
    if replace_command and menu.message is not None:
        # Future actions can reply to the menu after the command has been deleted.
        menu.origin = menu.message
        delete = getattr(origin, "delete", None)
        if callable(delete):
            try:
                await delete()
            except Exception as exc:
                logger.warning("Could not delete the command after opening the inline menu (%s).", type(exc).__name__)
    if len(ctx.inline_menus) > MAX_OPEN_MENUS:
        ctx.inline_menus.pop(next(iter(ctx.inline_menus)))
    if not menu.lock.locked():
        _schedule_idle_expiry(ctx, menu_id, menu)
    return menu


async def handle_menu_query(event: Any, ctx: AppContext, menu_id: str) -> None:
    results = []
    menu = ctx.inline_menus.get(menu_id)
    if event.sender_id == (ctx.self_id or ctx.owner_id) and menu is not None:
        buttons = _buttons(menu_id, menu.page, menu.revision)
        result = None
        if menu.page.media:
            try:
                result = await _media_result(event.builder, menu.page.media, menu.page.text, buttons)
            except Exception as exc:
                logger.warning("Could not add the menu image (%s).", type(exc).__name__)
            else:
                menu.media_message = True
        if result is None:
            menu.media_message = False
            result = event.builder.article(
                "Userbot controls", text=menu.page.text, link_preview=False, buttons=buttons,
            )
        results.append(result)
    await event.answer(results, cache_time=0, private=True)


async def handle_menu_button(event: Any, ctx: AppContext) -> None:
    try:
        _, menu_id, revision, row, column = event.data.decode("ascii").split(":")
        revision, row, column = int(revision), int(row), int(column)
        if min(revision, row, column) < 0:
            raise ValueError
    except ValueError:
        if not is_owner(event.sender_id, ctx.owner_id):
            await event.answer("Only the userbot owner can use this menu.", alert=True)
            return
        await event.answer("This menu button is unavailable.", alert=True)
        return

    menu = ctx.inline_menus.get(menu_id)
    if menu is not None:
        allowed = menu.owner_user_id if menu.owner_user_id is not None else ctx.owner_id
        if event.sender_id != allowed:
            message = (
                "This menu belongs to another user." if menu.scope is not None
                else "Only the userbot owner can use this menu."
            )
            await event.answer(message, alert=True)
            return
    elif not is_owner(event.sender_id, ctx.owner_id):
        await event.answer("Only the userbot owner can use this menu.", alert=True)
        return
    if menu is None:
        await event.answer("This menu has expired. Send the command again.", alert=True)
        return
    if menu.lock.locked():
        await event.answer("This menu is processing an action. Try again shortly.")
        return

    async with menu.lock:
        if ctx.inline_menus.get(menu_id) is not menu:
            await event.answer("This menu has expired. Send the command again.", alert=True)
            return
        try:
            if menu.revision != revision:
                raise IndexError
            _, action = menu.page.rows[row][column]
        except IndexError:
            await event.answer("This button is out of date. Use the current menu.", alert=True)
            return
        ctx.inline_menus[menu_id] = ctx.inline_menus.pop(menu_id)
        _cancel_expiry(menu)
        _cancel_refresh(menu)
        menu.event = event
        click = MenuClick(ctx, event, menu_id, menu)
        try:
            await event.answer()
            await action(click)
        except Exception as exc:
            logger.warning("Could not complete an inline action (%s).", type(exc).__name__)
            await click.show(MenuPage("Could not complete this action. Send the command again."))
        finally:
            _schedule_idle_expiry(ctx, menu_id, menu)
