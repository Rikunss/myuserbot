"""Submit downloads and verify retained copies before offering to reuse them."""

from __future__ import annotations

import asyncio
import json
from asyncio import to_thread
import logging
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISREG
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from .inline_menu import MenuClick, MenuPage, display_name, open_inline_menu
from .progress import ProgressReporter
from .queue import TaskRecord

if TYPE_CHECKING:
    from .handlers import AppContext

logger = logging.getLogger("userbot.download_tasks")
CANCELLED_MESSAGE_DELETE_DELAY = 3


@dataclass(frozen=True)
class DownloadRequest:
    kind: str
    source: str
    download_format: str | None = None
    retry_cmd: str | None = None
    can_reuse: Callable[[DownloadOutput], Awaitable[bool]] | None = None
    batch_label: str | None = None


@dataclass
class DownloadOutput:
    path: Path
    selected_files: list[Path] | None = None


Fetch = Callable[[TaskRecord, ProgressReporter, bool], Awaitable[DownloadOutput]]
Deliver = Callable[[TaskRecord, ProgressReporter, DownloadOutput, bool], Awaitable[str]]


def parse_download_mode(args: str) -> tuple[str, str]:
    parts = args.rsplit(maxsplit=1)
    if parts and parts[-1] in {"--fresh", "--reuse"}:
        return (parts[0] if len(parts) == 2 else ""), parts[-1][2:]
    return args, "ask"


def create_task_download_dir(ctx: AppContext, task: TaskRecord, prefix: str) -> Path:
    folder = ctx.config.download_dir.resolve() / f"{prefix}-{task.id}"
    folder.mkdir(exist_ok=False)
    assert ctx.queue is not None
    ctx.queue.track_partial_path(task, folder)
    return folder


def resolve_task_output(path: Path, task_dir: Path) -> DownloadOutput:
    """Keep delivery and cleanup inside the task's own download directory."""
    path = path.resolve(strict=True)
    if not path.is_relative_to(task_dir):
        raise ValueError("The new download is outside its task folder.")
    if path.is_file():
        return DownloadOutput(task_dir, [path])
    return DownloadOutput(task_dir)


def _file_stamp(path: Path) -> tuple[int, int, int] | None:
    info = path.stat()
    if not S_ISREG(info.st_mode):
        return None
    return info.st_size, info.st_mtime_ns, info.st_ino


def _remember(output: DownloadOutput, download_dir: Path) -> str | None:
    try:
        root = download_dir.resolve(strict=True)
        target = output.path.resolve(strict=True)
        if target == root or not target.is_relative_to(root):
            return None
        files = output.selected_files
        if files is None:
            files = (
                sorted(p for p in target.rglob("*") if p.is_file() and not p.name.endswith(".aria2"))
                if target.is_dir() else [target]
            )
        stamps = []
        for file in files:
            path = file.resolve(strict=True)
            stamp = _file_stamp(path)
            if not path.is_relative_to(target) or stamp is None:
                return None
            stamps.append((str(path), stamp))
    except (OSError, RuntimeError):
        return None
    return json.dumps((str(target), stamps)) if stamps else None


def _resolve(data: str, download_dir: Path) -> DownloadOutput | None:
    try:
        recorded_target, stamps = json.loads(data)
        target = Path(recorded_target)
        root = download_dir.resolve(strict=True)
        if target == root or not target.is_relative_to(root) or target.resolve(strict=True) != target:
            return None
        files = []
        for recorded_path, recorded_stamp in stamps:
            path = Path(recorded_path)
            if (
                not path.is_relative_to(target)
                or path.resolve(strict=True) != path
                or _file_stamp(path) != tuple(recorded_stamp)
            ):
                return None
            files.append(path)
        if not files:
            return None
        if files == [target]:
            return DownloadOutput(target)
        if target.is_dir():
            return DownloadOutput(target, files)
    except (OSError, RuntimeError, ValueError, TypeError):
        pass
    return None


async def submit_download(
    event: Any,
    ctx: AppContext,
    request: DownloadRequest,
    fetch: Fetch,
    deliver: Deliver,
    *,
    mode: str = "ask",
    menu: MenuClick | None = None,
    retained: str | None = None,
) -> TaskRecord | None:
    """Resolve duplicates and submit the requested delivery to the existing queue."""
    from .command_menus import open_task_menu, show_task
    from .handlers import (
        _ensure_space_or_reply,
        _make_reporter,
        delegated_task_scope,
        owns_command_message,
        safe_edit,
        set_message_reaction,
    )

    queue = ctx.queue
    assert queue is not None
    download_format = request.download_format
    scope = delegated_task_scope(event)

    async def show_duplicate(active: TaskRecord) -> None:
        notice = f"Task `{active.id}` already has this source and format."
        if menu is not None:
            await show_task(menu, task_id=active.id)
        elif (
            scope is None and ctx.magnet_menu_username
            and await open_task_menu(event, ctx, active.id, notice=notice)
        ):
            return
        await safe_edit(event, notice)

    if download_format is not None and (
        active := queue.find_active_download(request.source, download_format, scope=scope)
    ):
        await show_duplicate(active)
        return None

    output = None
    if download_format is not None and mode != "fresh":
        candidates = (
            [retained] if retained is not None
            else queue.completed_downloads(request.source, download_format, scope=scope)
        )
        for candidate in candidates:
            saved_output = _resolve(candidate, ctx.config.download_dir)
            if saved_output is not None and (request.can_reuse is None or await request.can_reuse(saved_output)):
                output = saved_output
                retained = candidate
                break
    if output is not None and mode == "ask":
        files = output.selected_files or [output.path]
        lines = ["**Completed copy available**"]
        lines.extend(f"• `{display_name(file.name)}`" for file in files[:5])
        if len(files) > 5:
            lines.append(f"…and {len(files) - 5} more files.")
        title = "\n".join(lines)

        async def choose(click: MenuClick, choice: str) -> None:
            await click.show(MenuPage("Preparing the request..."))
            revision = click.menu.revision
            progress = event if menu is not None else await click.origin.reply("Preparing download...")
            task = await submit_download(
                progress, ctx, request, fetch, deliver, mode=choice, menu=click, retained=retained,
            )
            if task is not None:
                await show_task(click, task_id=task.id)
            elif click.menu.revision == revision:
                await click.show(MenuPage("See the command message for details."))

        async def reuse(click: MenuClick) -> None:
            await choose(click, "reuse")

        async def download_again(click: MenuClick) -> None:
            await choose(click, "fresh")

        reuse_label = "Reuse saved file" if len(files) == 1 else "Reuse saved files"
        page = MenuPage(title, [[(reuse_label, reuse), ("Download again", download_again)]])
        if menu is not None:
            await menu.show(page)
        elif scope is not None or not await open_inline_menu(event, ctx, page):
            await safe_edit(event, f"{title}\nRepeat the command with `--reuse` or `--fresh`.")
        return None

    if mode == "reuse" and output is None:
        notice = "The saved copy is no longer available. Repeat the command with `--fresh` to download it."
        await safe_edit(event, notice)
        if menu is not None:
            await menu.show(MenuPage(notice))
        return None
    if output is None and not await _ensure_space_or_reply(event, ctx):
        return None
    if download_format is not None and (
        active := queue.find_active_download(request.source, download_format, scope=scope)
    ):
        await show_duplicate(active)
        return None

    async def runner(task: TaskRecord) -> str:
        reporter = _make_reporter(task, event)
        duplicate_reused = False
        if output is None:
            result = await fetch(task, reporter, mode == "fresh")
            if (
                mode != "fresh" and download_format is not None
                and request.kind in {"yt", "ytaudio", "mirror"}
                and result.selected_files is None and result.path.is_file()
            ):
                from .duplicates import find_duplicate_file

                existing = await to_thread(
                    find_duplicate_file, result.path, ctx.config.download_dir, ctx.config.db_path,
                )
                if existing is not None:
                    try:
                        if result.path.resolve() != existing.resolve():
                            result.path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    result = DownloadOutput(existing)
                    duplicate_reused = True
        else:
            result = _resolve(retained, ctx.config.download_dir) if retained is not None else None
            if result is None:
                raise ValueError("The saved copy changed or was removed before the task started.")
        saved = _remember(result, ctx.config.download_dir) if download_format is not None else None
        summary = await deliver(task, reporter, result, output is not None or duplicate_reused)
        if saved is not None and _resolve(saved, ctx.config.download_dir) is not None:
            task.download_output = saved
        return summary

    async def clear_cancelled_message(summary: str) -> None:
        await safe_edit(event, summary)
        await asyncio.sleep(CANCELLED_MESSAGE_DELETE_DELAY)
        try:
            await event.delete()
        except Exception as exc:
            logger.warning("Could not delete the progress message for task %s (%s).", task.id, type(exc).__name__)

    async def on_finish(summary: str) -> None:
        if task.status == "completed":
            await set_message_reaction(ctx, event, "✅")
        elif task.status == "failed":
            await set_message_reaction(ctx, event, "❌")
        if (
            task.status == "cancelled"
            and owns_command_message(event, ctx)
            and callable(getattr(event, "delete", None))
        ):
            cleanup = asyncio.create_task(clear_cancelled_message(summary))
            ctx.pending_progress_deletions.add(cleanup)
            cleanup.add_done_callback(ctx.pending_progress_deletions.discard)
        else:
            await safe_edit(event, summary)
        from .activity_log import log_task_finished

        await log_task_finished(ctx, event, task, summary)

    task = queue.submit(
        request.kind, request.source, runner, on_finish=on_finish,
        retry_cmd=request.retry_cmd, download_format=download_format,
        batch_label=request.batch_label, scope=scope,
    )
    from .activity_log import log_task_queued

    await log_task_queued(ctx, event, task)
    await set_message_reaction(ctx, event, "👀")
    verb = "Queued reuse task" if output is not None else "Queued task"
    await safe_edit(event, f"{verb} `{task.id}` (`{request.kind}`).")
    return task
