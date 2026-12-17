"""Interactive task, file, direct-link, access, and system controls."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Callable, TypeVar
from urllib.parse import quote

from .auth import GRANTABLE_COMMANDS
from .download_tasks import DownloadOutput, _resolve
from .fileserver import LinkEntry
from .handlers import (
    FILE_PAGE_SIZE,
    LINK_PAGE_SIZE,
    LINK_TTL_PRESETS,
    RETRYABLE_STATUSES,
    AppContext,
    _create_links_for_target,
    _format_links_reply,
    _parse_link_args,
    build_help_text,
    command_feedback,
    format_recent_logs,
    format_system_status,
    handle_ping,
    handle_restart,
    handle_retry,
    handle_speedtest,
    handle_upload,
    help_sections,
    parse_links_page,
    parse_listing_args,
    send_private_links,
)
from .inline_bot import send_inline_menu
from .inline_menu import (
    MenuAction,
    MenuButton,
    MenuClick,
    MenuPage,
    display_name,
    is_owner_chat,
    open_inline_menu,
    schedule_menu_expiry,
    schedule_menu_refresh,
)
from .media import is_video_file, probe_video
from .menu_media import resolve_menu_media
from .profile import telegram_user_names
from .progress import _render_bar
from .storage import (
    delete_download,
    format_bytes,
    format_duration,
    get_entry_size,
    get_storage_info,
    list_downloads,
    resolve_safe_download_path,
)

logger = logging.getLogger("userbot.command_menus")
ACCESS_PAGE_SIZE = 10
ACCESS_NAME_TIMEOUT = 5
TASK_PAGE_SIZE = 5
PageItem = TypeVar("PageItem")


def _page(items: list[PageItem], number: int, size: int) -> tuple[list[PageItem], int, int]:
    pages = max(1, (len(items) + size - 1) // size)
    number = min(number, pages)
    start = (number - 1) * size
    return items[start : start + size], number, pages


def _navigation(number: int, has_next: bool, select: Callable[[int], MenuAction]) -> list[MenuButton]:
    buttons = []
    if number > 1:
        buttons.append(("Previous", select(number - 1)))
    buttons.append(("Refresh", select(number)))
    if has_next:
        buttons.append(("Next", select(number + 1)))
    return buttons


def _confirmation(text: str, label: str, action: MenuAction, back: MenuAction) -> MenuPage:
    return MenuPage(text, [[("Back", back), (label, action)]])


def _queue_line(ctx: AppContext) -> str:
    if ctx.queue is None:
        return "• Queue: `unavailable`"
    active = ctx.queue.get_active_tasks()
    queued = sum(1 for task in active if task.status == "queued")
    state = "paused" if ctx.queue.paused else "running"
    return f"• Tasks: `{len(active) - queued}` active · `{queued}` queued | Queue: `{state}`"


def _storage_line(ctx: AppContext) -> str | None:
    info = get_storage_info(ctx.config.download_dir)
    if info is None or info.total <= 0:
        return None
    filled = max(0, min(10, int(round((info.used / info.total) * 10))))
    percent = (info.used / info.total) * 100.0
    bar = "█" * filled + "░" * (10 - filled)
    return f"• Storage: `[{bar}] {percent:.0f}%` used · `{format_bytes(info.free)}` free"


def _queue_toggle_label(ctx: AppContext) -> str:
    return "Resume queue" if ctx.queue is not None and ctx.queue.paused else "Pause queue"


def _dashboard_page(ctx: AppContext) -> MenuPage:
    lines = ["**Userbot menu**", _queue_line(ctx)]
    storage = _storage_line(ctx)
    if storage is not None:
        lines.append(storage)
    page = MenuPage("\n".join(lines), [
        [("Tasks", show_tasks), ("Files", _show_files)],
        [("Links", _show_links), ("System", _show_system)],
        [("Access", _show_access), ("Help", _show_help)],
        [(_queue_toggle_label(ctx), _toggle_queue)],
    ])
    media = resolve_menu_media(ctx.config)
    if media is not None:
        page.media = str(media)
    return page


async def _toggle_queue(click: MenuClick) -> None:
    queue = click.ctx.queue
    if queue is not None:
        if queue.paused:
            queue.resume()
        else:
            queue.pause()
    await click.show(_dashboard_page(click.ctx))


async def _refresh_dashboard(click: MenuClick) -> None:
    await click.show(_dashboard_page(click.ctx))


async def show_dashboard(click: MenuClick) -> None:
    await click.show(_dashboard_page(click.ctx))
    click.menu.expire_on_idle = True
    queue = click.ctx.queue
    if queue is not None and queue.get_active_tasks():
        schedule_menu_refresh(click.ctx, click.menu_id, click.menu, _refresh_dashboard)


async def _show_help(click: MenuClick) -> None:
    rows = [
        [(title, partial(_show_help_category, category=category))]
        for category, (title, _) in help_sections(click.ctx.config.cmd_prefix).items()
    ]
    rows.append([("Menu", show_dashboard)])
    await click.show(MenuPage("**Command Help**", rows))


async def _show_help_category(click: MenuClick, *, category: str) -> None:
    title, commands = help_sections(click.ctx.config.cmd_prefix)[category]
    await click.show(MenuPage(f"**{title}**\n\n{commands}", [[("Back", _show_help), ("Menu", show_dashboard)]]))


async def handle_dashboard(origin: Any, ctx: AppContext) -> None:
    menu = await open_inline_menu(origin, ctx, _dashboard_page(ctx), expire_on_idle=True)
    if menu is not None:
        if ctx.queue is not None and ctx.queue.get_active_tasks():
            schedule_menu_refresh(ctx, menu.menu_id, menu, _refresh_dashboard)
        return
    message = await command_feedback(origin, ctx, build_help_text(ctx.config.cmd_prefix))
    schedule_menu_expiry(ctx, message)


async def _lookup_access_name(ctx: AppContext, user_id: int) -> str | None:
    lookup = getattr(ctx.client, "get_entity", None)
    if lookup is None:
        return None
    try:
        user = await asyncio.wait_for(lookup(user_id), timeout=ACCESS_NAME_TIMEOUT)
    except Exception as exc:
        logger.debug("Could not resolve a granted Telegram user (%s).", type(exc).__name__)
        return None
    if getattr(user, "id", None) != user_id:
        return None
    if getattr(user, "deleted", False):
        return "Deleted account"

    name, username = telegram_user_names(user)
    name = display_name(name, 64)
    if name and username:
        return f"{name} (@{username})"
    return name or (f"@{username}" if username else None)


async def _access_page(ctx: AppContext, page: int, *, notice: str = "", strict: bool = False) -> MenuPage:
    users, current_page, pages = _page(list(ctx.command_grants.list_grants().items()), page, ACCESS_PAGE_SIZE)
    if strict and page != current_page:
        return MenuPage(f"Page out of range. Choose a page from 1 to {pages}.")

    prefix = ctx.config.cmd_prefix
    choices = ", ".join(f"`{prefix}{command}`" for command in sorted(GRANTABLE_COMMANDS))
    lines = ["**Command Access**", f"Grantable commands are {choices}."]
    if notice:
        lines.append(notice)
    if not users:
        lines.append("No users have been granted access.")
    if pages > 1:
        lines.append(f"Page {current_page}/{pages}")

    names = await asyncio.gather(*(_lookup_access_name(ctx, user_id) for user_id, _ in users))
    rows = []
    for (user_id, commands), resolved_name in zip(users, names):
        name = resolved_name or "Name unavailable"
        listed = ", ".join(f"`{prefix}{command}`" for command in commands)
        lines.append(f"`{user_id}` · `{name}`\n{listed}")
        rows.append([(f"{display_name(name, 40)} · {user_id}", partial(
            _show_access_user, user_id=user_id, name=name, page=current_page,
        ))])
    rows.append(_navigation(current_page, current_page < pages, lambda number: partial(_show_access, page=number)))
    rows.append([("Menu", show_dashboard)])
    return MenuPage("\n\n".join(lines), rows)


async def handle_access_menu(origin: Any, ctx: AppContext, args: str) -> None:
    prefix = ctx.config.cmd_prefix
    try:
        page = int(args) if args else 1
        if page < 1:
            raise ValueError
    except ValueError:
        await command_feedback(origin, ctx, f"Use `{prefix}access [page]`.")
        return

    view = await _access_page(ctx, page, strict=True)
    text = view.text
    if view.rows:
        if await open_inline_menu(origin, ctx, view):
            return
        text += f"\n\nUse `{prefix}revoke <user_id> [commands]` to remove access."
    await command_feedback(origin, ctx, text)


async def _show_access(click: MenuClick, *, page: int = 1, notice: str = "") -> None:
    await click.show(await _access_page(click.ctx, page, notice=notice))


async def _show_access_user(
    click: MenuClick, *, user_id: int, name: str, page: int, notice: str = "",
) -> None:
    commands = click.ctx.command_grants.commands_for(user_id)
    if not commands:
        await _show_access(click, page=page, notice=notice or "This user has no active grants.")
        return

    prefix = click.ctx.config.cmd_prefix
    listed = ", ".join(f"`{prefix}{command}`" for command in commands)
    lines = [f"**{user_id}** · `{name}`", listed]
    if notice:
        lines.append(notice)
    confirm = partial(_confirm_access_revoke, user_id=user_id, name=name, page=page)
    rows = []
    if len(commands) > 1:
        rows = [[(f"Revoke {prefix}{command}", partial(confirm, command=command))] for command in commands]
    rows.append([("Back", partial(_show_access, page=page)), ("Revoke all access", confirm)])
    await click.show(MenuPage("\n\n".join(lines), rows))


async def _confirm_access_revoke(
    click: MenuClick, *, user_id: int, name: str, page: int, command: str | None = None,
) -> None:
    prefix = click.ctx.config.cmd_prefix
    label = "Revoke all access" if command is None else f"Revoke {prefix}{command}"
    await click.show(_confirmation(
        f"{label} for `{name}` (ID `{user_id}`)?",
        label,
        partial(_revoke_access, user_id=user_id, name=name, page=page, command=command),
        partial(_show_access_user, user_id=user_id, name=name, page=page),
    ))


async def _revoke_access(click: MenuClick, *, user_id: int, name: str, page: int, command: str | None) -> None:
    click.ctx.command_grants.update(user_id, {command} if command else set(), grant=False)
    prefix = click.ctx.config.cmd_prefix
    notice = f"Revoked `{prefix}{command}` for `{user_id}`." if command else f"Removed access for `{user_id}`."
    await _show_access_user(click, user_id=user_id, name=name, page=page, notice=notice)


def _saved_output(ctx: AppContext, record: dict[str, Any] | None) -> DownloadOutput | None:
    data = record.get("download_output") if record is not None else None
    if not data:
        return None
    try:
        return _resolve(data, ctx.config.download_dir)
    except (OSError, ValueError):
        return None


def _task_history_buttons(
    ctx: AppContext, record: dict[str, Any], *, page: int, limit: int,
) -> list[list[MenuButton]]:
    task_id = record["id"]
    flat: list[MenuButton] = []
    if record["status"] in RETRYABLE_STATUSES and record["retry_cmd"]:
        flat.append((f"Retry {task_id}", partial(_retry_task, task_id=task_id, page=page, limit=limit)))
    if record["status"] == "failed" and record.get("error"):
        flat.append((f"Error {task_id}", partial(_show_task_error, task_id=task_id, page=page, limit=limit)))
    if _saved_output(ctx, record) is not None:
        flat.append((f"Upload {task_id}", partial(_task_upload_again, task_id=task_id, page=page, limit=limit)))
        if ctx.fileserver is not None:
            flat.append((f"Link {task_id}", partial(_task_new_link, task_id=task_id, page=page, limit=limit)))
    return [flat[start : start + 2] for start in range(0, len(flat), 2)]


def _task_page(
    ctx: AppContext, origin: Any, *, history: bool, page: int, limit: int, notice: str = "",
) -> MenuPage:
    if ctx.queue is None:
        return MenuPage("The task queue is unavailable.", [[("Menu", show_dashboard)]])
    heading = "Task History" if history else "Active Tasks"
    lines = [f"**{heading}**"]
    if notice:
        lines.append(notice)
    rows: list[list[MenuButton]] = []
    if history:
        records, page, pages = _page(ctx.queue.list_history(limit), page, TASK_PAGE_SIZE)
        if not records:
            lines.append("There are no recent tasks.")
        for record in records:
            task_id = record["id"]
            created = time.strftime("%d-%m %H:%M", time.localtime(float(record["created_at"])))
            lines.append(f"• `{task_id}` — {record['kind']} · {record['status']} · {created}")
            if is_owner_chat(origin, ctx) and record["source"]:
                lines.append(f"  `{display_name(record['source'], 60)}`")
                if record["status"] == "failed" and record["error"]:
                    lines.append(f"  `{display_name(record['error'], 80)}`")
            rows.extend(_task_history_buttons(ctx, record, page=page, limit=limit))
    else:
        tasks, page, pages = _page(ctx.queue.get_active_tasks(), page, TASK_PAGE_SIZE)
        if ctx.queue.paused:
            lines.append("Queue is paused. New tasks wait until you resume.")
        if not tasks:
            lines.append("There are no running or queued tasks.")
        for task in tasks:
            detail = task.status
            if task.snapshot is not None and task.snapshot.total > 0:
                detail = f"{task.snapshot.stage} · {task.snapshot.percent:.1f}%"
            lines.append(f"• `{task.id}` — {task.kind} · {detail}")
            rows.append([
                (f"Details {task.id}", partial(show_task, task_id=task.id)),
                (f"Cancel {task.id}", partial(_confirm_cancel, task_id=task.id, page=page)),
            ])
    if pages > 1:
        lines.append(f"Page {page}/{pages}")
    rows.append(_navigation(page, page < pages, lambda number: partial(
        show_tasks, history=history, page=number, limit=limit,
    )))
    rows.append([
        ("Active tasks" if history else "History", partial(show_tasks, history=not history, limit=limit)),
        (_queue_toggle_label(ctx), partial(_toggle_queue_tasks, page=page, limit=limit)),
    ])
    rows.append([("Menu", show_dashboard)])
    return MenuPage("\n".join(lines), rows)


async def _refresh_tasks_page(click: MenuClick, *, page: int, limit: int) -> None:
    await click.show(_task_page(click.ctx, click.origin, history=False, page=page, limit=limit))


async def _toggle_queue_tasks(click: MenuClick, *, page: int, limit: int) -> None:
    queue = click.ctx.queue
    if queue is None:
        notice = ""
    elif queue.paused:
        queue.resume()
        notice = "Queue resumed."
    else:
        queue.pause()
        notice = "Queue paused. New tasks wait until you resume."
    await show_tasks(click, history=False, page=page, limit=limit, notice=notice)


async def show_tasks(
    click: MenuClick, *, history: bool = False, page: int = 1, limit: int = 50, notice: str = "",
) -> None:
    await click.show(_task_page(click.ctx, click.origin, history=history, page=page, limit=limit, notice=notice))
    queue = click.ctx.queue
    if not history and queue is not None and queue.get_active_tasks():
        schedule_menu_refresh(click.ctx, click.menu_id, click.menu, partial(_refresh_tasks_page, page=page, limit=limit))


async def open_tasks_menu(
    origin: Any, ctx: AppContext, *, history: bool = False, limit: int = 50, replace_command: bool = True,
) -> bool:
    if ctx.queue is None:
        return False
    view = _task_page(ctx, origin, history=history, page=1, limit=limit)
    menu = await open_inline_menu(origin, ctx, view, replace_command=replace_command)
    if menu is None:
        return False
    if not history and ctx.queue.get_active_tasks():
        schedule_menu_refresh(ctx, menu.menu_id, menu, partial(_refresh_tasks_page, page=1, limit=limit))
    return True


def _task_details(ctx: AppContext, origin: Any, task_id: str, notice: str = "") -> MenuPage:
    footer = [[("All tasks", show_tasks), ("Menu", show_dashboard)]]
    queue = ctx.queue
    record = queue.get_task_row(task_id) if queue is not None else None
    if record is None or queue is None:
        return MenuPage(f"Task `{task_id}` was not found.", footer)

    lines = [f"**Task `{task_id}`**", f"{record['kind']} · {record['status']}"]
    if notice:
        lines.append(notice)
    buttons: list[MenuButton] = [("Refresh", partial(show_task, task_id=task_id))]
    active = next((task for task in queue.get_active_tasks() if task.id == task_id), None)
    if active is not None:
        snap = active.snapshot
        if snap is not None:
            if snap.total > 0:
                speed = f"{format_bytes(snap.speed, iec_units=True)}/s" if snap.speed > 0 else "-"
                eta = format_duration(snap.eta) if snap.eta is not None and snap.eta >= 0 else "-"
                lines.append(f"{snap.stage}")
                lines.append(f"`{_render_bar(snap.percent)} {snap.percent:.1f}%`")
                lines.append(
                    f"`{format_bytes(snap.downloaded, iec_units=True)} / {format_bytes(snap.total, iec_units=True)}`"
                    f" · `{speed}` · ETA `{eta}`"
                )
                if snap.filename:
                    lines.append(f"`{display_name(snap.filename)}`")
            else:
                lines.append(f"{snap.stage}")
        buttons.append(("Cancel", partial(_confirm_cancel, task_id=task_id, page=1)))
        buttons.append((_queue_toggle_label(ctx), partial(_toggle_queue_task, task_id=task_id)))
        if task_id in ctx.magnet_selections:
            buttons.append(("Choose magnet files", partial(_show_task_magnet, task_id=task_id)))
    output = _saved_output(ctx, record)
    if output is not None:
        if ctx.fileserver is not None:
            buttons.append(("Get link", partial(_task_get_link, task_id=task_id)))
        buttons.append(("Upload again", partial(_task_upload_again, task_id=task_id, page=1, limit=50, back_task=task_id)))
    if record["status"] == "failed" and record.get("error"):
        buttons.append(("Show error", partial(_show_task_error, task_id=task_id, page=1, limit=50, back_task=task_id)))
    if is_owner_chat(origin, ctx):
        lines.append(f"`{display_name(record['source'], 100)}`")
        if record["error"]:
            lines.append(display_name(record["error"], 160))
    button_rows = [buttons[start : start + 2] for start in range(0, len(buttons), 2)]
    return MenuPage("\n".join(lines), [*button_rows, *footer])


async def _show_task_magnet(click: MenuClick, *, task_id: str) -> None:
    ctx = click.ctx
    selection = ctx.magnet_selections.get(task_id)
    if selection is None or not selection.pending or not ctx.magnet_menu_username or ctx.client is None:
        await show_task(click, task_id=task_id)
        return
    await send_inline_menu(ctx.client, ctx.magnet_menu_username, click.origin, f"magnet:{task_id}")


async def _refresh_task_detail(click: MenuClick, *, task_id: str) -> None:
    await click.show(_task_details(click.ctx, click.origin, task_id))


async def _toggle_queue_task(click: MenuClick, *, task_id: str) -> None:
    queue = click.ctx.queue
    if queue is not None:
        if queue.paused:
            queue.resume()
        else:
            queue.pause()
    await show_task(click, task_id=task_id)


async def show_task(click: MenuClick, *, task_id: str, notice: str = "") -> None:
    await click.show(_task_details(click.ctx, click.origin, task_id, notice))
    queue = click.ctx.queue
    if queue is not None and queue.get_active_tasks():
        schedule_menu_refresh(click.ctx, click.menu_id, click.menu, partial(_refresh_task_detail, task_id=task_id))


async def open_task_menu(origin: Any, ctx: AppContext, task_id: str, *, notice: str = "") -> bool:
    page = _task_details(ctx, origin, task_id)
    if notice:
        page.text = f"{notice}\n\n{page.text}"
    menu = await open_inline_menu(origin, ctx, page)
    if menu is None:
        return False
    if ctx.queue is not None and ctx.queue.get_active_tasks():
        schedule_menu_refresh(ctx, menu.menu_id, menu, partial(_refresh_task_detail, task_id=task_id))
    return True


async def _confirm_cancel(click: MenuClick, *, task_id: str, page: int) -> None:
    await click.show(_confirmation(
        f"Cancel task `{task_id}` and remove its partial files?",
        "Cancel task", partial(_cancel_task, task_id=task_id, page=page), partial(show_tasks, page=page),
    ))


async def _cancel_task(click: MenuClick, *, task_id: str, page: int) -> None:
    await click.show(MenuPage(f"Cancelling task `{task_id}`..."))
    queue = click.ctx.queue
    if queue is not None:
        _, notice = await queue.cancel(task_id)
        await show_tasks(click, page=page, notice=notice)


async def _retry_task(click: MenuClick, *, task_id: str, page: int, limit: int) -> None:
    await click.show(MenuPage(f"Preparing a retry for `{task_id}`..."))
    progress = await click.origin.reply("Preparing retry...")
    task = await handle_retry(progress, task_id, click.ctx)
    notice = f"Queued retry `{task.id}`." if task is not None else "See the retry message for details."
    await show_tasks(click, history=True, page=page, limit=limit, notice=notice)


async def _show_task_error(
    click: MenuClick, *, task_id: str, page: int = 1, limit: int = 50, back_task: str | None = None,
) -> None:
    queue = click.ctx.queue
    record = queue.get_task_row(task_id) if queue is not None else None
    error = str(record.get("error") or "No error message was saved.") if record is not None else "Task was not found."
    if back_task is not None:
        back = partial(show_task, task_id=back_task)
        label = "Back to task"
    else:
        back = partial(show_tasks, history=True, page=page, limit=limit)
        label = "Back to history"
    await click.show(MenuPage(
        f"**Task `{task_id}` error**\n`{display_name(error, 800)}`", [[(label, back)]],
    ))


async def _task_upload_again(
    click: MenuClick, *, task_id: str, page: int = 1, limit: int = 50, back_task: str | None = None,
) -> None:
    queue = click.ctx.queue
    record = queue.get_task_row(task_id) if queue is not None else None
    output = _saved_output(click.ctx, record)
    back = partial(show_task, task_id=back_task) if back_task is not None else partial(
        show_tasks, history=True, page=page, limit=limit,
    )
    if output is None:
        await click.show(MenuPage("The local file is no longer available.", [[("Back", back)]]))
        return
    root = click.ctx.config.download_dir.resolve()
    try:
        name = str(output.path.relative_to(root))
    except ValueError:
        name = output.path.name
    await click.show(MenuPage("Creating the upload task..."))
    progress = await click.origin.reply("Preparing upload...")
    task = await handle_upload(progress, name, click.ctx)
    notice = f"Queued upload `{task.id}`." if task is not None else "See the upload message for details."
    if back_task is not None:
        await show_task(click, task_id=back_task, notice=notice)
    else:
        await show_tasks(click, history=True, page=page, limit=limit, notice=notice)


async def _task_new_link(click: MenuClick, *, task_id: str, page: int = 1, limit: int = 50) -> None:
    queue = click.ctx.queue
    record = queue.get_task_row(task_id) if queue is not None else None
    output = _saved_output(click.ctx, record)
    back = partial(show_tasks, history=True, page=page, limit=limit)
    if output is None or click.ctx.fileserver is None:
        await click.show(MenuPage("The local file is no longer available.", [[("Back", back)]]))
        return
    await click.show(_local_expiry_page(output.path, click.origin, click.ctx, back))


async def _task_get_link(click: MenuClick, *, task_id: str) -> None:
    fileserver = click.ctx.fileserver
    queue = click.ctx.queue
    record = queue.get_task_row(task_id) if queue is not None else None
    output = _saved_output(click.ctx, record)
    back = partial(show_task, task_id=task_id)
    if fileserver is None or output is None:
        await click.show(MenuPage("The local file is no longer available.", [[("Back", back)]]))
        return
    await click.show(MenuPage("Creating the direct link..."))
    try:
        entries = (
            [fileserver.store.create_link(path, fileserver.ttl_hours) for path in output.selected_files]
            if output.selected_files is not None
            else _create_links_for_target(output.path, fileserver, fileserver.ttl_hours)
        )
    except (OSError, ValueError):
        entries = []
    if not entries:
        text = "There are no shareable files for this task."
    else:
        name = entries[0].filename if len(entries) == 1 else output.path.name
        text = _format_links_reply(entries, fileserver, name, fileserver.ttl_hours)
        if not is_owner_chat(click.origin, click.ctx):
            text = await send_private_links(click.ctx, text)
    await click.show(MenuPage(text, [[("Back to task", back)]]))


@dataclass(frozen=True)
class FileDeleteTarget:
    name: str
    path: Path
    identity: tuple[int, int, int, int]


def _file_page(
    ctx: AppContext, *, query: str, sort_by: str, page: int, notice: str = "",
    selected: dict[str, FileDeleteTarget] | None = None,
) -> MenuPage:
    entries, info = list_downloads(ctx.config.download_dir, query=query, sort_by=sort_by)
    entries, page, pages = _page(entries, page, FILE_PAGE_SIZE)
    lines = [f"**Download Folder** · Page {page}/{pages}"]
    if query:
        lines.append(f"Search `{display_name(query)}`")
    if info is not None:
        lines.append(f"{format_bytes(info.free)} available")
    if not entries:
        lines.append("No matching files or folders." if query else "The folder is empty.")
    if notice:
        lines.append(notice)
    if selected is not None:
        lines.append(f"{len(selected)} selected. Tap an item to select or deselect it.")

    show = partial(_show_files, query=query, sort_by=sort_by, selected=selected)
    back = partial(_show_files, query=query, sort_by=sort_by, page=page)
    rows = []
    for name, size, folder in entries:
        label = f"{display_name(name, 42)}{'/' if folder else ''} · {format_bytes(size)}"
        if selected is None:
            action = partial(_show_file, name=name, back=back)
        else:
            mark = "✅" if name in selected else "☐"
            label = f"{mark} {label}"
            action = partial(
                _toggle_file_selection, name=name, selected=selected, query=query, sort_by=sort_by, page=page,
            )
        rows.append([(label, action)])

    rows.append([
        (f"{key.title()}{' ✓' if key == sort_by else ''}", partial(show, sort_by=key))
        for key in ("name", "size", "date")
    ])
    rows.append(_navigation(page, page < pages, lambda number: partial(show, page=number)))
    if selected is None:
        if entries:
            rows.append([("Select multiple", partial(back, selected={}))])
        if ctx.fileserver is not None:
            rows.append([("Active links", _show_links)])
        rows.append([("Menu", show_dashboard)])
    else:
        if selected:
            rows.append([(f"Delete selected ({len(selected)})", partial(
                _confirm_delete_selected, targets=tuple(selected.values()), back=partial(show, page=page), files=back,
            ))])
        rows.append([("Cancel selection", back)])
    return MenuPage("\n".join(lines), rows)


async def _show_files(
    click: MenuClick, *, query: str = "", sort_by: str = "name", page: int = 1, notice: str = "",
    selected: dict[str, FileDeleteTarget] | None = None,
) -> None:
    await click.show(_file_page(click.ctx, query=query, sort_by=sort_by, page=page, notice=notice, selected=selected))


async def open_files_menu(origin: Any, ctx: AppContext, args: str = "") -> bool:
    try:
        query, sort_by, page = parse_listing_args(args)
    except ValueError:
        return False
    return await open_inline_menu(origin, ctx, _file_page(ctx, query=query, sort_by=sort_by, page=page)) is not None


def _get_file(ctx: AppContext, name: str, *, exact: bool = True) -> Path | None:
    path = resolve_safe_download_path(ctx.config.download_dir, name, exact=exact)
    return path if path is not None and (path.is_file() or path.is_dir()) else None


async def _show_file(click: MenuClick, *, name: str, back: MenuAction) -> None:
    path = _get_file(click.ctx, name)
    if path is None:
        await click.show(MenuPage("This item is no longer available.", [[("Back", back)]]))
        return
    first_row: list[MenuButton] = []
    if path.is_file():
        first_row.append(("Preview", partial(_preview_local, name=name, back=back)))
    first_row.extend([
        ("Upload to Telegram", partial(_upload_local, name=name, back=back)),
        ("Info", partial(_show_file_info, name=name, back=back)),
    ])
    rows: list[list[MenuButton]] = [first_row]
    secondary: list[MenuButton] = [("Delete", partial(_confirm_delete, name=name, back=back))]
    if click.ctx.fileserver is not None:
        secondary.insert(0, ("Create direct link", partial(_choose_local_expiry, path=path, back=back)))
    rows.append(secondary)
    rows.append([("Back", back)])
    await click.show(MenuPage(f"**Download item**\n`{display_name(name)}`", rows))


async def _upload_local(click: MenuClick, *, name: str, back: MenuAction) -> None:
    await click.show(MenuPage("Starting the upload..."))
    progress = await click.origin.reply("Preparing upload...")
    task = await handle_upload(progress, name, click.ctx)
    if task is None:
        await click.show(MenuPage("See the upload message for details.", [[("Back", back)]]))
        return
    await click.show(MenuPage(
        f"Queued upload `{task.id}`. Follow its progress in this chat.",
        [[("View task", partial(show_task, task_id=task.id))], [("Back", back)]],
    ))


async def _preview_local(click: MenuClick, *, name: str, back: MenuAction) -> None:
    from .preview import preview_page

    path = _get_file(click.ctx, name)
    if path is None or not path.is_file():
        await click.show(MenuPage("This item is no longer available.", [[("Back", back)]]))
        return
    await click.show(await preview_page(click.ctx, path, back=back))


async def _show_file_info(click: MenuClick, *, name: str, back: MenuAction) -> None:
    path = _get_file(click.ctx, name)
    if path is None:
        await click.show(MenuPage("This item is no longer available.", [[("Back", back)]]))
        return
    try:
        modified = time.strftime("%d-%m-%Y %H:%M", time.localtime(path.stat().st_mtime))
    except OSError:
        modified = "unknown"
    lines = [
        f"**File info**\n`{display_name(path.name)}`",
        f"Size: `{format_bytes(get_entry_size(path))}`",
        f"Modified: `{modified}`",
    ]
    if path.is_file() and is_video_file(path):
        meta = await probe_video(path)
        if meta is not None:
            lines.append(f"Video: `{meta.width}x{meta.height}` · Duration `{format_duration(meta.duration)}`")
    await click.show(MenuPage("\n".join(lines), [[("Back", back)]]))


def _file_identity(path: Path) -> tuple[int, int, int, int]:
    stats = path.stat()
    return stats.st_dev, stats.st_ino, stats.st_mtime_ns, stats.st_size


def _get_delete_target(ctx: AppContext, name: str) -> FileDeleteTarget | None:
    path = _get_file(ctx, name)
    if path is None:
        return None
    try:
        return FileDeleteTarget(name, path, _file_identity(path))
    except OSError:
        return None


def _delete_checked_file(ctx: AppContext, target: FileDeleteTarget) -> tuple[bool, str]:
    try:
        if _get_file(ctx, target.name) != target.path or _file_identity(target.path) != target.identity:
            return False, "The item changed. Open it again to confirm deletion."
        return delete_download(ctx.config.download_dir, target.name, exact=True)
    except OSError:
        return False, "Could not delete the selected item."


async def _confirm_delete(click: MenuClick, *, name: str, back: MenuAction) -> None:
    target = _get_delete_target(click.ctx, name)
    if target is None:
        await click.show(MenuPage("This item is no longer available.", [[("Back", back)]]))
        return
    await click.show(_confirmation(
        f"Delete `{display_name(target.path.name)}` from the download folder?",
        "Delete permanently", partial(_delete_file, target=target, back=back), back,
    ))


async def _delete_file(click: MenuClick, *, target: FileDeleteTarget, back: MenuAction) -> None:
    await click.show(MenuPage("Deleting the selected item..."))
    _, notice = _delete_checked_file(click.ctx, target)
    await click.show(MenuPage(notice, [[("Back to files", back)]]))


async def _toggle_file_selection(
    click: MenuClick, *, name: str, selected: dict[str, FileDeleteTarget], query: str, sort_by: str, page: int,
) -> None:
    updated = dict(selected)
    notice = ""
    if name in updated:
        del updated[name]
    else:
        target = _get_delete_target(click.ctx, name)
        if target is None or target.path != click.ctx.config.download_dir.resolve() / name:
            notice = "This item is unavailable for selection."
        else:
            updated[name] = target
    await _show_files(click, query=query, sort_by=sort_by, page=page, notice=notice, selected=updated)


async def _confirm_delete_selected(
    click: MenuClick, *, targets: tuple[FileDeleteTarget, ...], back: MenuAction, files: MenuAction, page: int = 1,
) -> None:
    visible, page, pages = _page(list(targets), page, FILE_PAGE_SIZE)
    lines = [f"Permanently delete the selection ({len(targets)})?"]
    lines.extend(f"• `{display_name(target.name)}`" for target in visible)
    view = _confirmation(
        "\n".join(lines), "Delete permanently", partial(_delete_selected_files, targets=targets, back=files), back,
    )
    if pages > 1:
        view.text += f"\nPage {page}/{pages}"
        view.rows.insert(0, _navigation(page, page < pages, lambda number: partial(
            _confirm_delete_selected, targets=targets, back=back, files=files, page=number,
        )))
    await click.show(view)


async def _delete_selected_files(
    click: MenuClick, *, targets: tuple[FileDeleteTarget, ...], back: MenuAction,
) -> None:
    await click.show(MenuPage("Deleting the selected items..."))
    failures = []
    for target in targets:
        deleted, reason = _delete_checked_file(click.ctx, target)
        if not deleted:
            failures.append(f"• `{display_name(target.name)}` — {reason}")
    lines = [f"Deleted {len(targets) - len(failures)} of {len(targets)} selected items."]
    lines.extend(failures[:FILE_PAGE_SIZE])
    if len(failures) > FILE_PAGE_SIZE:
        lines.append(f"{len(failures) - FILE_PAGE_SIZE} more items could not be deleted.")
    await click.show(MenuPage("\n".join(lines), [[("Back to files", back)]]))


def link_expiry_page(
    text: str, select: Callable[[str | None], MenuAction], *, default_hours: float, back: MenuAction | None = None,
) -> MenuPage:
    rows = [
        [(f"Default ({default_hours:g}h)", select(None))],
        [(ttl, select(ttl)) for ttl in LINK_TTL_PRESETS],
    ]
    if back is not None:
        rows.append([("Back", back)])
    return MenuPage(f"{text}\n\nChoose when the link expires.", rows)


def _local_expiry_page(path: Path, origin: Any, ctx: AppContext, back: MenuAction) -> MenuPage:
    title = f"**Create direct link**\n`{display_name(path.name)}`"
    if not is_owner_chat(origin, ctx):
        title += "\nThe link will be sent to your private chat."
    assert ctx.fileserver is not None
    return link_expiry_page(
        title, lambda ttl: partial(_create_local_link, path=path, ttl=ttl, back=back),
        default_hours=ctx.fileserver.ttl_hours, back=back,
    )


async def _choose_local_expiry(click: MenuClick, *, path: Path, back: MenuAction) -> None:
    await click.show(_local_expiry_page(path, click.origin, click.ctx, back))


async def open_local_link_menu(origin: Any, ctx: AppContext, name: str) -> bool:
    path = _get_file(ctx, name, exact=False)
    if path is None or ctx.fileserver is None:
        return False
    return await open_inline_menu(origin, ctx, _local_expiry_page(path, origin, ctx, _show_files)) is not None


async def _create_local_link(click: MenuClick, *, path: Path, ttl: str | None, back: MenuAction) -> None:
    await click.show(MenuPage("Creating the direct link..."))
    fileserver = click.ctx.fileserver
    assert fileserver is not None
    _, ttl_hours, _, _, _, _ = _parse_link_args(f"--ttl {ttl}" if ttl else "", fileserver.ttl_hours)
    try:
        root = click.ctx.config.download_dir.resolve()
        if _get_file(click.ctx, str(path.relative_to(root))) != path:
            raise ValueError
        entries = _create_links_for_target(path, fileserver, ttl_hours)
        text = _format_links_reply(entries, fileserver, path.name, ttl_hours) if entries else "No shareable files found."
    except (OSError, ValueError):
        text = "This item is no longer available for sharing."
    else:
        if entries and not is_owner_chat(click.origin, click.ctx):
            text = await send_private_links(click.ctx, text)
    await click.show(MenuPage(text, [[("Back to files", back), ("Active links", _show_links)]]))


def _links_page(ctx: AppContext, page: int, notice: str = "") -> MenuPage:
    if ctx.fileserver is None:
        return MenuPage("The file server is unavailable.", [[("Menu", show_dashboard)]])
    entries = ctx.fileserver.store.list_active(limit=LINK_PAGE_SIZE + 1, offset=(page - 1) * LINK_PAGE_SIZE)
    lines = [f"**Active Direct Links** · Page {page}"]
    if not entries:
        lines.append("There are no active links on this page.")
    if notice:
        lines.append(notice)
    rows = [
        [(f"{display_name(entry.filename, 40)} · {_time_left(entry)}",
          partial(_show_link, entry=entry, page=page))]
        for entry in entries[:LINK_PAGE_SIZE]
    ]
    rows.append(_navigation(page, len(entries) > LINK_PAGE_SIZE, lambda number: partial(_show_links, page=number)))
    rows.append([("Browse files", _show_files), ("Menu", show_dashboard)])
    return MenuPage("\n".join(lines), rows)


async def _show_links(click: MenuClick, *, page: int = 1, notice: str = "") -> None:
    await click.show(_links_page(click.ctx, page, notice))


def _time_left(entry: LinkEntry) -> str:
    remaining = entry.expires_at - time.time()
    return format_duration(remaining) if math.isfinite(remaining) else "no expiration"


def _active_link_url(ctx: AppContext, entry: LinkEntry) -> str | None:
    server = ctx.fileserver
    if server is None or server.store.resolve_request(entry.token, quote(entry.filename, safe="")) is None:
        return None
    return server.build_url(entry)


async def _show_link(click: MenuClick, *, entry: LinkEntry, page: int) -> None:
    back = partial(_show_links, page=page)
    url = _active_link_url(click.ctx, entry)
    lines = [f"**Direct link**\n`{display_name(entry.filename)}`", f"Remaining {_time_left(entry)}"]
    if entry.max_downloads is not None:
        left = max(0, entry.max_downloads - entry.downloads)
        lines.append(f"Remaining downloads: `{left}`")
    rows = []
    if url is None:
        lines.append("The file or link is unavailable.")
    elif is_owner_chat(click.origin, click.ctx):
        lines.append(url)
    else:
        rows.append([
            ("Send link privately", partial(_send_active_link, entry=entry, page=page)),
            ("Share here", partial(_confirm_share, entry=entry, page=page)),
        ])
    rows.append([("Back", back), ("Revoke", partial(_confirm_revoke, entry=entry, page=page))])
    await click.show(MenuPage("\n".join(lines), rows))


async def _send_active_link(click: MenuClick, *, entry: LinkEntry, page: int) -> None:
    await click.show(MenuPage("Retrieving the direct link..."))
    url = _active_link_url(click.ctx, entry)
    notice = (
        await send_private_links(click.ctx, f"`{display_name(entry.filename)}`\n{url}")
        if url is not None else "The file or link is unavailable."
    )
    await click.show(MenuPage(notice, [[("Back to links", partial(_show_links, page=page))]]))


async def _confirm_share(click: MenuClick, *, entry: LinkEntry, page: int) -> None:
    await click.show(_confirmation(
        f"Share the link for `{display_name(entry.filename)}` in this chat?",
        "Share link", partial(_share_active_link, entry=entry, page=page), partial(_show_link, entry=entry, page=page),
    ))


async def _share_active_link(click: MenuClick, *, entry: LinkEntry, page: int) -> None:
    await click.show(MenuPage("Preparing the direct link..."))
    url = _active_link_url(click.ctx, entry)
    if url is None:
        notice = "The file or link is unavailable."
    else:
        await click.origin.reply(f"`{display_name(entry.filename)}`\n{url}", link_preview=False)
        notice = "Shared the link in this chat."
    await _show_links(click, page=page, notice=notice)


async def _confirm_revoke(click: MenuClick, *, entry: LinkEntry, page: int) -> None:
    await click.show(_confirmation(
        f"Revoke the direct link for `{display_name(entry.filename)}`?",
        "Revoke link", partial(_revoke_link, token=entry.token, page=page), partial(_show_link, entry=entry, page=page),
    ))


async def _revoke_link(click: MenuClick, *, token: str, page: int) -> None:
    await click.show(MenuPage("Revoking the selected link..."))
    server = click.ctx.fileserver
    revoked = server is not None and server.store.revoke(token)
    await _show_links(click, page=page, notice="Direct link revoked." if revoked else "The link is no longer active.")


async def _system_page(origin: Any, ctx: AppContext) -> MenuPage:
    rows = [[("Refresh", _show_system), ("Ping", _ping), ("Speed test", _speedtest)]]
    if is_owner_chat(origin, ctx):
        rows.append([("Logs", _show_logs), ("Restart", _confirm_restart)])
    rows.append([("Menu", show_dashboard)])
    return MenuPage(await format_system_status(ctx), rows)


async def _show_system(click: MenuClick) -> None:
    await click.show(await _system_page(click.origin, click.ctx))


async def _ping(click: MenuClick) -> None:
    await handle_ping(click)
    await click.show(MenuPage(click.menu.page.text, [[("Back to system", _show_system)]]))


async def _speedtest(click: MenuClick) -> None:
    await click.show(MenuPage("Starting the speed test..."))
    await handle_speedtest(click)
    await click.show(MenuPage(click.menu.page.text, [[("Back to system", _show_system)]]))


def _logs_page(ctx: AppContext, count: int) -> MenuPage:
    return MenuPage(format_recent_logs(ctx, count), [
        [(f"{preset} lines", partial(_show_logs, count=preset)) for preset in (10, 20, 50)],
        [("Back to system", _show_system)],
    ])


async def _show_logs(click: MenuClick, *, count: int = 20) -> None:
    if is_owner_chat(click.origin, click.ctx):
        await click.show(_logs_page(click.ctx, count))


def _restart_page() -> MenuPage:
    return _confirmation("Restart the userbot?", "Restart userbot", _restart, _show_system)


async def _confirm_restart(click: MenuClick) -> None:
    if is_owner_chat(click.origin, click.ctx):
        await click.show(_restart_page())


async def _restart(click: MenuClick) -> None:
    if is_owner_chat(click.origin, click.ctx):
        await handle_restart(click, click.ctx)


async def open_command_menu(origin: Any, ctx: AppContext, cmd: str, args: str) -> bool:
    if cmd == "status" or (cmd == "cancel" and not args):
        return await open_tasks_menu(origin, ctx)
    if cmd == "history" or (cmd == "retry" and not args):
        token = args.split()[0] if args else "50"
        if token.isdigit():
            return await open_tasks_menu(origin, ctx, history=True, limit=int(token))
    if cmd == "ls" or (cmd == "del" and not args):
        return await open_files_menu(origin, ctx, args)
    if (cmd == "links" or (cmd == "unlink" and not args)) and ctx.fileserver is not None:
        try:
            page = parse_links_page(args)
        except ValueError:
            return False
        return await open_inline_menu(origin, ctx, _links_page(ctx, page)) is not None
    if cmd == "sys":
        return await open_inline_menu(origin, ctx, await _system_page(origin, ctx)) is not None
    if is_owner_chat(origin, ctx):
        if cmd == "logs":
            token = args.split()[0] if args else "20"
            if token.isdigit():
                return await open_inline_menu(origin, ctx, _logs_page(ctx, int(token))) is not None
    return False
