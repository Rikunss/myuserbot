"""Penjelajah folder magnet untuk perintah teks dan tombol Telegram."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .mirror import TorrentFile
from .storage import check_min_free_space, format_bytes

if TYPE_CHECKING:
    from .handlers import AppContext

logger = logging.getLogger("userbot.magnet_menu")
PAGE_SIZE = 10


@dataclass
class MagnetFolder:
    name: str
    parent: int | None
    children: dict[str, int] = field(default_factory=dict)
    files: list[TorrentFile] = field(default_factory=list)


@dataclass
class MagnetSelection:
    files: list[TorrentFile]
    download_dir: Path
    choice: asyncio.Future[set[int]]
    cancel_event: asyncio.Event
    folders: list[MagnetFolder] = field(init=False)
    marked: set[int] = field(default_factory=set)
    menu_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def __post_init__(self) -> None:
        paths = [item.path.relative_to(self.download_dir).parts for item in self.files]
        first = paths[0][0] if paths else ""
        shared_root = bool(first) and all(len(parts) > 1 and parts[0] == first for parts in paths)
        self.folders = [MagnetFolder(first if shared_root else "Folder utama", None)]
        root_depth = 1 if shared_root else 0
        for item, parts in zip(self.files, paths):
            folder_id = 0
            for name in parts[root_depth:-1]:
                parent = self.folders[folder_id]
                if name not in parent.children:
                    parent.children[name] = len(self.folders)
                    self.folders.append(MagnetFolder(name, folder_id))
                folder_id = parent.children[name]
            self.folders[folder_id].files.append(item)
        for folder in self.folders:
            folder.children = dict(sorted(folder.children.items(), key=lambda entry: entry[0].casefold()))

    @property
    def pending(self) -> bool:
        return not self.choice.done() and not self.cancel_event.is_set()

    def confirm(self, indices: set[int], min_free_gb: float) -> str | None:
        if not self.pending:
            return "Tugas magnet ini tidak sedang menunggu pilihan file."
        if not indices:
            return "Pilih setidaknya satu file."
        selected = [item for item in self.files if item.index in indices]
        if len(selected) != len(indices):
            return "Pilihan file magnet tidak valid."
        required = sum(item.size for item in selected)
        enough, free = check_min_free_space(self.download_dir, min_free_gb)
        if not enough or required > free:
            return f"Ruang tidak cukup. Pilihan berukuran {format_bytes(required)} dan sisa ruang {format_bytes(free)}."
        self.choice.set_result(set(indices))
        return None


@dataclass(frozen=True)
class MagnetPage:
    folder_id: int
    page: int
    page_count: int
    folder_ids: list[int]
    files: list[TorrentFile]


def get_magnet_page(selection: MagnetSelection, folder_id: int, page: int) -> MagnetPage:
    if not 0 <= folder_id < len(selection.folders):
        raise ValueError("Nomor folder tidak ditemukan.")
    folder = selection.folders[folder_id]
    child_count = len(folder.children)
    page_count = max(1, (child_count + len(folder.files) + PAGE_SIZE - 1) // PAGE_SIZE)
    if not 1 <= page <= page_count:
        raise ValueError(f"Halaman di luar rentang. Pilih halaman 1–{page_count}.")
    start = (page - 1) * PAGE_SIZE
    end = start + PAGE_SIZE
    return MagnetPage(
        folder_id, page, page_count,
        list(folder.children.values())[start:end],
        folder.files[max(0, start - child_count) : max(0, end - child_count)],
    )


def _display_name(name: str, limit: int) -> str:
    clean = " ".join(name.replace("`", "'").split())
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


def format_magnet_page(
    task_id: str, selection: MagnetSelection, view: MagnetPage, *, prefix: str | None = None
) -> str:
    folder = selection.folders[view.folder_id]
    lines = [
        f"**File magnet `{task_id}`** · Halaman {view.page}/{view.page_count}",
        f"📁 `{_display_name(folder.name, 120)}` · {len(folder.children)} folder · {len(folder.files)} file",
    ]
    for child_id in view.folder_ids:
        name = _display_name(selection.folders[child_id].name, 120)
        number = f" `{child_id}`." if prefix is not None else ""
        lines.append(f"• 📁{number} `{name}`")
    for item in view.files:
        mark = "✅ " if item.index in selection.marked else ""
        name = _display_name(item.path.name, 120)
        lines.append(f"• {mark}`{item.index}`. `{name}` — `{format_bytes(item.size, iec_units=True)}`")

    if prefix is None:
        lines.append(f"\nDipilih {len(selection.marked)} file")
        return "\n".join(lines)

    command = f"{prefix}files {task_id}"
    if view.folder_ids:
        lines.append(f"\nBuka folder dengan `{command} folder <nomor>`.")
    if folder.parent is not None:
        parent = f" folder {folder.parent}" if folder.parent else ""
        lines.append(f"Folder atas `{command}{parent}`.")
    if view.page < view.page_count:
        current = f" folder {view.folder_id}" if view.folder_id else ""
        lines.append(f"Halaman berikutnya `{command}{current} {view.page + 1}`.")
    lines.append(f"Pilih file dengan `{prefix}select {task_id} <nomor|all>` (contoh `1,3-5`).")
    return "\n".join(lines)


def magnet_buttons(task_id: str, selection: MagnetSelection, view: MagnetPage) -> list[list[Any]]:
    from telethon import Button

    marker = f"magnet:{task_id}"
    folder = selection.folders[view.folder_id]
    rows = [
        [Button.inline(f"📁 {_display_name(selection.folders[child].name, 42)}", f"{marker}:page:{child}:1")]
        for child in view.folder_ids
    ]
    for item in view.files:
        mark = "✅" if item.index in selection.marked else "☐"
        name = _display_name(item.path.name, 42)
        data = f"{marker}:toggle:{view.folder_id}:{view.page}:{item.index}"
        rows.append([Button.inline(f"{mark} {item.index}. {name}", data)])
    navigation = []
    if view.page > 1:
        navigation.append(Button.inline("⬅️", f"{marker}:page:{view.folder_id}:{view.page - 1}"))
    if folder.parent is not None:
        parent = selection.folders[folder.parent]
        parent_page = list(parent.children.values()).index(view.folder_id) // PAGE_SIZE + 1
        navigation.append(Button.inline("⬆️ Folder atas", f"{marker}:page:{folder.parent}:{parent_page}"))
    if view.page < view.page_count:
        navigation.append(Button.inline("➡️", f"{marker}:page:{view.folder_id}:{view.page + 1}"))
    if navigation:
        rows.append(navigation)
    if selection.marked:
        data = f"{marker}:download:{view.folder_id}:{view.page}"
        rows.append([Button.inline(f"Unduh pilihan ({len(selection.marked)})", data)])
    return rows


async def send_magnet_menu(client: Any, username: str, command: Any, task_id: str) -> None:
    chat = await command.get_input_chat()
    if chat is None:
        raise ValueError("Chat perintah tidak ditemukan.")
    results = await client.inline_query(username, f"magnet:{task_id}", entity=chat)
    if not results:
        raise ValueError("Bot menu tidak mengembalikan hasil inline.")
    await results[0].click(entity=chat, reply_to=command.id)


async def handle_magnet_query(event: Any, ctx: AppContext) -> None:
    task_id = event.pattern_match.group(1)
    selection = ctx.magnet_selections.get(task_id)
    results = []
    if event.sender_id == (ctx.self_id or ctx.owner_id) and selection is not None and selection.pending:
        view = get_magnet_page(selection, 0, 1)
        results.append(event.builder.article(
            "File magnet",
            text=format_magnet_page(task_id, selection, view),
            buttons=magnet_buttons(task_id, selection, view),
        ))
    await event.answer(results, cache_time=0, private=True)


async def handle_magnet_button(event: Any, ctx: AppContext) -> None:
    if event.sender_id != ctx.owner_id:
        await event.answer("Menu ini hanya untuk pemilik userbot.", alert=True)
        return
    try:
        _, task_id, action, folder_id, page, *arguments = event.data.decode("ascii").split(":")
        selection = ctx.magnet_selections.get(task_id)
        if selection is None or not selection.pending:
            await event.answer("Tugas magnet sudah tidak menunggu pilihan.", alert=True)
            return
        view = get_magnet_page(selection, int(folder_id), int(page))
        if action == "toggle" and len(arguments) == 1:
            index = int(arguments[0])
            if not any(item.index == index for item in view.files):
                raise ValueError
        elif action not in {"page", "download"} or arguments:
            raise ValueError
    except ValueError:
        await event.answer("Tombol magnet tidak valid.", alert=True)
        return

    async with selection.menu_lock:
        if not selection.pending:
            await event.answer("Tugas magnet sudah tidak menunggu pilihan.", alert=True)
            return
        if action == "download":
            error = selection.confirm(selection.marked, ctx.config.min_free_gb)
            if error is not None:
                await event.answer(error, alert=True)
                return
            await event.answer()
            await event.edit(f"Tugas `{task_id}` akan mengunduh {len(selection.marked)} file.", buttons=None)
            return
        if action == "toggle":
            selection.marked.symmetric_difference_update({index})
        await event.answer()
        await event.edit(
            format_magnet_page(task_id, selection, view),
            buttons=magnet_buttons(task_id, selection, view),
        )


async def start_magnet_menu(ctx: AppContext) -> None:
    token = ctx.config.magnet_menu_bot_token
    if not token:
        return
    bot_id, separator, secret = token.partition(":")
    if not separator or not bot_id.isascii() or not bot_id.isdigit() or not secret:
        logger.warning("MAGNET_MENU_BOT_TOKEN tidak valid.")
        return

    from telethon import TelegramClient, events
    from telethon.errors import MessageNotModifiedError

    bot = None
    try:
        bot = TelegramClient(
            str(ctx.config.data_dir / f"magnet-menu-{bot_id}"),
            ctx.config.api_id, ctx.config.api_hash, connection_retries=1,
        )
        await asyncio.wait_for(bot.start(bot_token=token), timeout=15)
        account = await asyncio.wait_for(bot.get_me(), timeout=5)
        if account is None or not account.bot or str(account.id) != bot_id or not account.username:
            raise ValueError("Identitas bot menu tidak cocok")
    except Exception as exc:
        logger.warning("Bot menu magnet belum aktif (%s).", type(exc).__name__)
        if bot is not None:
            with suppress(Exception):
                await asyncio.wait_for(bot.disconnect(), timeout=5)
        return

    @bot.on(events.InlineQuery(pattern=r"^magnet:([0-9a-f]+)$"))
    async def on_query(event: Any) -> None:
        try:
            await handle_magnet_query(event, ctx)
        except Exception as exc:
            logger.warning("Gagal menyiapkan menu magnet (%s).", type(exc).__name__)

    @bot.on(events.CallbackQuery(pattern=rb"^magnet:"))
    async def on_button(event: Any) -> None:
        try:
            await handle_magnet_button(event, ctx)
        except MessageNotModifiedError:
            pass
        except Exception as exc:
            logger.warning("Gagal memperbarui menu magnet (%s).", type(exc).__name__)

    @bot.on(events.NewMessage(pattern=r"^/start(?:@\w+)?(?:\s|$)"))
    async def on_start(event: Any) -> None:
        if event.sender_id != ctx.owner_id or event.chat_id != ctx.owner_id:
            return
        try:
            await event.respond(f"Kirim `{ctx.config.cmd_prefix}mirror <magnet>` di chat tempat kamu ingin memilih file.")
        except Exception as exc:
            logger.warning("Gagal membuka menu magnet (%s).", type(exc).__name__)

    ctx.magnet_menu_bot = bot
    ctx.magnet_menu_username = account.username
