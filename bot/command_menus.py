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
)
from .profile import telegram_user_names
from .storage import delete_download, format_bytes, format_duration, list_downloads, resolve_safe_download_path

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


def _dashboard_page() -> MenuPage:
    return MenuPage("**Userbot menu**", [
        [("Tasks", show_tasks), ("Files", _show_files)],
        [("Links", _show_links), ("System", _show_system)],
        [("Access", _show_access), ("Help", _show_help)],
    ])


async def show_dashboard(click: MenuClick) -> None:
    await click.show(_dashboard_page())
    click.menu.expire_on_idle = True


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
    if await open_inline_menu(origin, ctx, _dashboard_page(), expire_on_idle=True):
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


def _task_page(
    ctx: AppContext, origin: Any, *, history: bool, page: int, limit: int, notice: str = "",
) -> MenuPage:
    if ctx.queue is None:
        return MenuPage("The task queue is unavailable.", [[("Menu", show_dashboard)]])
    heading = "Task History" if history else "Active Tasks"
    lines = [f"**{heading}**"]
    if notice:
        lines.append(notice)
    rows = []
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
            if record["status"] in RETRYABLE_STATUSES and record["retry_cmd"]:
                rows.append([(f"Retry {task_id}", partial(_retry_task, task_id=task_id, page=page, limit=limit))])
    else:
        tasks, page, pages = _page(ctx.queue.get_active_tasks(), page, TASK_PAGE_SIZE)
        if not tasks:
            lines.append("There are no running or queued tasks.")
        for task in tasks:
            detail = task.status
            if task.snapshot is not None and task.snapshot.total > 0:
                detail = f"{task.snapshot.stage} · {task.snapshot.percent:.1f}%"
            lines.append(f"• `{task.id}` — {task.kind} · {detail}")
            rows.append([(f"Cancel {task.id}", partial(_confirm_cancel, task_id=task.id, page=page))])
    if pages > 1:
        lines.append(f"Page {page}/{pages}")
    rows.append(_navigation(page, page < pages, lambda number: partial(
        show_tasks, history=history, page=number, limit=limit,
    )))
    rows.append([
        ("Active tasks" if history else "History", partial(show_tasks, history=not history, limit=limit)),
        ("Menu", show_dashboard),
    ])
    return MenuPage("\n".join(lines), rows)


async def show_tasks(
    click: MenuClick, *, history: bool = False, page: int = 1, limit: int = 50, notice: str = "",
) -> None:
    await click.show(_task_page(click.ctx, click.origin, history=history, page=page, limit=limit, notice=notice))


async def open_tasks_menu(
    origin: Any, ctx: AppContext, *, history: bool = False, limit: int = 50, replace_command: bool = True,
) -> bool:
    if ctx.queue is None:
        return False
    page = _task_page(ctx, origin, history=history, page=1, limit=limit)
    return await open_inline_menu(origin, ctx, page, replace_command=replace_command) is not None


def _task_details(ctx: AppContext, origin: Any, task_id: str) -> MenuPage:
    rows = [[("All tasks", show_tasks), ("Menu", show_dashboard)]]
    queue = ctx.queue
    record = queue.get_task_row(task_id) if queue is not None else None
    if record is None or queue is None:
        return MenuPage(f"Task `{task_id}` was not found.", rows)

    lines = [f"**Task `{task_id}`**", f"{record['kind']} · {record['status']}"]
    buttons = [("Refresh", partial(show_task, task_id=task_id))]
    active = next((task for task in queue.get_active_tasks() if task.id == task_id), None)
    if active is not None:
        if active.snapshot is not None and active.snapshot.total > 0:
            lines.append(f"{active.snapshot.stage} · {active.snapshot.percent:.1f}%")
        buttons.append(("Cancel", partial(_confirm_cancel, task_id=task_id, page=1)))
        if task_id in ctx.magnet_selections:
            buttons.append(("Choose magnet files", partial(_show_task_magnet, task_id=task_id)))
    if is_owner_chat(origin, ctx):
        lines.append(f"`{display_name(record['source'], 100)}`")
        if record["error"]:
            lines.append(display_name(record["error"], 160))
    return MenuPage("\n".join(lines), [buttons, *rows])


async def _show_task_magnet(click: MenuClick, *, task_id: str) -> None:
    ctx = click.ctx
    selection = ctx.magnet_selections.get(task_id)
    if selection is None or not selection.pending or not ctx.magnet_menu_username or ctx.client is None:
        await show_task(click, task_id=task_id)
        return
    await send_inline_menu(ctx.client, ctx.magnet_menu_username, click.origin, f"magnet:{task_id}")


async def show_task(click: MenuClick, *, task_id: str) -> None:
    await click.show(_task_details(click.ctx, click.origin, task_id))


async def open_task_menu(origin: Any, ctx: AppContext, task_id: str, *, notice: str = "") -> bool:
    page = _task_details(ctx, origin, task_id)
    if notice:
        page.text = f"{notice}\n\n{page.text}"
    return await open_inline_menu(origin, ctx, page) is not None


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
    buttons = [("Delete", partial(_confirm_delete, name=name, back=back))]
    if click.ctx.fileserver is not None:
        buttons.insert(0, ("Create direct link", partial(_choose_local_expiry, path=path, back=back)))
    await click.show(MenuPage(f"**Download item**\n`{display_name(name)}`", [buttons, [("Back", back)]]))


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
    _, ttl_hours, _, _ = _parse_link_args(f"--ttl {ttl}" if ttl else "", fileserver.ttl_hours)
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
