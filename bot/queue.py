"""Asynchronous task queue with concurrency limits, cancellation, and SQLite state."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import shutil
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from .progress import ProgressSnapshot, format_progress_message

logger = logging.getLogger("userbot.queue")

ACTIVE_STATUSES = {"queued", "download", "selecting", "processing", "upload"}
TERMINAL_STATUSES = {"completed", "failed", "cancelled"}
RESTART_ERROR = "Interrupted by a bot restart."

CancelHook = Callable[[], Awaitable[None]]
FinishCallback = Callable[[str], Awaitable[None]]


@dataclass(frozen=True)
class TaskScope:
    """The Telegram user and chat that can access a delegated task."""

    user_id: int
    chat_id: int


@dataclass
class TaskRecord:
    """A download, mirror, or link task shared between memory and SQLite."""

    id: str
    kind: str
    source: str
    retry_cmd: str | None = None
    status: str = "queued"
    temp_dir: Path | None = None
    snapshot: ProgressSnapshot | None = None
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    cancel_hooks: list[CancelHook] = field(default_factory=list)
    tracked_paths: list[Path] = field(default_factory=list)
    asyncio_task: asyncio.Task[Any] | None = None
    download_format: str | None = None
    download_output: str | None = None
    batch_label: str | None = None
    on_finish: FinishCallback | None = None
    scope: TaskScope | None = None


TaskRunner = Callable[[TaskRecord], Awaitable[str]]


class TaskQueue:
    """Manage asynchronous tasks and persist their state in SQLite for restart recovery."""

    def __init__(
        self,
        db_path: Path,
        temp_root: Path,
        *,
        max_concurrent: int = 2,
        history_keep_days: int = 30,
    ) -> None:
        self.db_path = db_path
        self.temp_root = temp_root
        self.max_concurrent = max(1, max_concurrent)
        self.history_keep_days = max(0, history_keep_days)
        self._last_prune_at = 0.0
        self._queue: asyncio.Queue[tuple[TaskRecord, TaskRunner]] = asyncio.Queue()
        self._tasks: dict[str, TaskRecord] = {}
        self._workers: list[asyncio.Task[None]] = []
        self._started = False
        self._pause_event = asyncio.Event()
        self._pause_event.set()

    @property
    def paused(self) -> bool:
        """Check whether workers are paused and no new task starts."""
        return not self._pause_event.is_set()

    def pause(self) -> None:
        """Stop workers from taking new tasks. Running tasks continue."""
        self._pause_event.clear()

    def resume(self) -> None:
        """Let workers take queued tasks again."""
        self._pause_event.set()

    @contextlib.contextmanager
    def _connect(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def init_db(self) -> None:
        """Initialize the SQLite task table and migrate legacy statuses."""
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    source TEXT NOT NULL,
                    status TEXT NOT NULL,
                    temp_dir TEXT,
                    partial_paths TEXT,
                    retry_cmd TEXT,
                    download_format TEXT,
                    download_output TEXT,
                    requester_id INTEGER,
                    request_chat_id INTEGER,
                    error TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
            if "partial_paths" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN partial_paths TEXT")
            if "retry_cmd" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN retry_cmd TEXT")
            if "download_format" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN download_format TEXT")
            if "download_output" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN download_output TEXT")
            if "requester_id" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN requester_id INTEGER")
            if "request_chat_id" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN request_chat_id INTEGER")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS tasks_completed_downloads ON tasks(source, download_format, updated_at) "
                "WHERE status = 'completed' AND download_output IS NOT NULL"
            )
            if conn.execute("PRAGMA user_version").fetchone()[0] == 0:
                conn.executemany(
                    "UPDATE tasks SET status = ? WHERE status = ?",
                    (
                        ("queued", "antri"),
                        ("selecting", "pilih"),
                        ("processing", "proses"),
                        ("completed", "selesai"),
                        ("failed", "gagal"),
                        ("cancelled", "dibatalkan"),
                    ),
                )
                conn.execute(
                    "UPDATE tasks SET error = ? WHERE status = 'failed' AND error = ?",
                    (RESTART_ERROR, "Terputus karena restart bot"),
                )
                conn.execute("PRAGMA user_version = 1")
            conn.commit()

    def recover_interrupted(self) -> int:
        """Mark interrupted tasks as failed and delete their partial files."""
        self.init_db()
        cleaned = 0
        now = time.time()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, temp_dir, partial_paths FROM tasks "
                "WHERE status IN ('queued', 'download', 'selecting', 'processing', 'upload')"
            ).fetchall()
            for row in rows:
                temp_dir_str = row["temp_dir"]
                if temp_dir_str:
                    shutil.rmtree(Path(temp_dir_str), ignore_errors=True)
                raw_partials = row["partial_paths"]
                if raw_partials:
                    try:
                        for p_str in json.loads(raw_partials):
                            p = Path(p_str)
                            if p.is_dir():
                                shutil.rmtree(p, ignore_errors=True)
                            elif p.is_file():
                                p.unlink(missing_ok=True)
                    except (json.JSONDecodeError, OSError):
                        pass
                conn.execute(
                    "UPDATE tasks SET status = 'failed', error = ?, updated_at = ? WHERE id = ?",
                    (RESTART_ERROR, now, row["id"]),
                )
                cleaned += 1
            conn.commit()

        # Remove leftover files and folders in temp_root that may have gone untracked.
        if self.temp_root.is_dir():
            for child in self.temp_root.iterdir():
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                elif child.is_file():
                    try:
                        child.unlink(missing_ok=True)
                    except OSError:
                        pass
        return cleaned

    async def start(self) -> int:
        """Recover interrupted tasks, prune old history, and start the queue workers."""
        recovered = self.recover_interrupted()
        self._last_prune_at = time.time()
        pruned = self.prune_history(self.history_keep_days)
        if pruned:
            logger.info("Removed %d task history entries older than %d days.", pruned, self.history_keep_days)
        if not self._started:
            self._started = True
            for idx in range(self.max_concurrent):
                worker = asyncio.create_task(self._worker_loop(idx), name=f"queue-worker-{idx}")
                self._workers.append(worker)
        return recovered

    async def stop(self) -> None:
        """Stop all queue workers cleanly."""
        self._started = False
        for worker in self._workers:
            worker.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()

    def _save_task_state(self, task: TaskRecord) -> None:
        partials_json = json.dumps([str(p) for p in task.tracked_paths])
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tasks (
                    id, kind, source, status, temp_dir, partial_paths, retry_cmd, download_format,
                    download_output, requester_id, request_chat_id, error, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status = excluded.status,
                    temp_dir = excluded.temp_dir,
                    partial_paths = excluded.partial_paths,
                    retry_cmd = excluded.retry_cmd,
                    download_output = excluded.download_output,
                    error = excluded.error,
                    updated_at = excluded.updated_at
                """,
                (
                    task.id,
                    task.kind,
                    task.source,
                    task.status,
                    str(task.temp_dir) if task.temp_dir else None,
                    partials_json,
                    task.retry_cmd,
                    task.download_format,
                    task.download_output,
                    task.scope.user_id if task.scope is not None else None,
                    task.scope.chat_id if task.scope is not None else None,
                    task.error,
                    task.created_at,
                    time.time(),
                ),
            )
            conn.commit()

    def list_history(self, limit: int = 10) -> list[dict[str, Any]]:
        """Get the most recent task history entries from the tasks table."""
        self.init_db()
        count = max(1, min(50, limit))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, kind, source, status, error, retry_cmd, download_output, created_at, updated_at
                FROM tasks
                ORDER BY created_at DESC, updated_at DESC
                LIMIT ?
                """,
                (count,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_task_row(self, task_id: str) -> dict[str, Any] | None:
        """Look up a task by ID, including tasks from previous sessions."""
        self.init_db()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, kind, source, status, error, retry_cmd, download_output, created_at, updated_at
                FROM tasks WHERE id = ?
                """,
                (task_id.strip().lower(),),
            ).fetchone()
        return dict(row) if row is not None else None

    def find_active_download(
        self, source: str, download_format: str, *, scope: TaskScope | None = None,
    ) -> TaskRecord | None:
        return next(
            (
                task for task in self.get_active_tasks()
                if task.scope == scope and task.source == source and task.download_format == download_format
            ),
            None,
        )

    def completed_downloads(
        self, source: str, download_format: str, *, scope: TaskScope | None = None,
    ) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT download_output FROM tasks
                WHERE source = ? AND download_format = ? AND status = 'completed' AND download_output IS NOT NULL
                AND requester_id IS ? AND request_chat_id IS ?
                ORDER BY updated_at DESC
                """,
                (source, download_format, scope.user_id if scope else None, scope.chat_id if scope else None),
            ).fetchall()
        return [row["download_output"] for row in rows]

    def prune_history(self, keep_days: int | None = None) -> int:
        """Delete terminal task rows older than keep_days.

        A value of zero or less keeps all history.

        """
        days = self.history_keep_days if keep_days is None else keep_days
        if days <= 0:
            return 0
        self.init_db()
        cutoff = time.time() - (days * 86400.0)
        with self._connect() as conn:
            cur = conn.execute(
                """
                DELETE FROM tasks
                WHERE status IN ('completed', 'failed', 'cancelled') AND updated_at < ?
                """,
                (cutoff,),
            )
            conn.commit()
            return max(0, cur.rowcount)

    def _maybe_prune_history(self) -> None:
        """Prune history at most once an hour."""
        if self.history_keep_days <= 0:
            return
        now = time.time()
        if now - self._last_prune_at < 3600.0:
            return
        self._last_prune_at = now
        try:
            pruned = self.prune_history(self.history_keep_days)
        except sqlite3.Error:
            logger.exception("Could not prune task history.")
            return
        if pruned:
            logger.info("Removed %d old task history entries.", pruned)

    def track_partial_path(self, task: TaskRecord, path: Path) -> None:
        """Record a partial path in memory and SQLite for cleanup after cancellation or restart."""
        if path not in task.tracked_paths:
            task.tracked_paths.append(path)
            self._save_task_state(task)

    def track_partial_paths(self, task: TaskRecord, paths: list[Path]) -> None:
        """Record multiple partial paths in one SQLite write."""
        tracked = list(dict.fromkeys([*task.tracked_paths, *paths]))
        if len(tracked) != len(task.tracked_paths):
            task.tracked_paths = tracked
            self._save_task_state(task)

    def set_status(self, task: TaskRecord, status: str, error: str | None = None) -> None:
        """Update the task status in memory and SQLite."""
        task.status = status
        if error is not None:
            task.error = error
        self._save_task_state(task)

    def _cleanup_task_files(self, task: TaskRecord) -> None:
        if task.temp_dir is not None and task.temp_dir.exists():
            shutil.rmtree(task.temp_dir, ignore_errors=True)
        for p in task.tracked_paths:
            try:
                if p.is_dir():
                    shutil.rmtree(p, ignore_errors=True)
                elif p.is_file():
                    p.unlink(missing_ok=True)
            except OSError:
                pass

    async def _notify_finished(self, task: TaskRecord, summary: str) -> None:
        callback = task.on_finish
        task.on_finish = None
        if callback is not None:
            try:
                await callback(summary)
            except Exception:
                logger.exception("Could not report the result for task %s.", task.id)

    async def _finish_cancelled(self, task: TaskRecord, *, notify: bool = True) -> str:
        if task.status != "cancelled":
            self.set_status(task, "cancelled")
        self._cleanup_task_files(task)
        summary = f"Task `{task.id}` cancelled and partial files deleted."
        if notify:
            await self._notify_finished(task, summary)
        else:
            task.on_finish = None
        return summary

    def submit(
        self,
        kind: str,
        source: str,
        runner: TaskRunner,
        *,
        on_finish: FinishCallback | None = None,
        retry_cmd: str | None = None,
        download_format: str | None = None,
        batch_label: str | None = None,
        scope: TaskScope | None = None,
    ) -> TaskRecord:
        """Queue a new task and return its TaskRecord."""
        with self._connect() as conn:
            task_id = uuid.uuid4().hex[:6]
            while task_id in self._tasks or conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone():
                task_id = uuid.uuid4().hex[:6]

        task_temp = self.temp_root / task_id
        task_temp.mkdir(parents=True, exist_ok=True)
        task = TaskRecord(
            id=task_id,
            kind=kind,
            source=source,
            retry_cmd=retry_cmd,
            download_format=download_format,
            batch_label=batch_label,
            on_finish=on_finish,
            scope=scope,
            status="queued",
            temp_dir=task_temp,
            snapshot=ProgressSnapshot(stage="queued", filename=source[:60]),
        )
        try:
            self._save_task_state(task)
        except (OSError, sqlite3.Error):
            self._cleanup_task_files(task)
            raise
        self._tasks[task_id] = task
        self._queue.put_nowait((task, runner))
        return task

    async def _worker_loop(self, worker_idx: int) -> None:
        while True:
            await self._pause_event.wait()
            task, runner = await self._queue.get()
            try:
                if task.cancel_event.is_set() or task.status == "cancelled":
                    await self._finish_cancelled(task)
                    continue

                self.set_status(task, "download")
                coro = runner(task)
                running = asyncio.create_task(coro)
                task.asyncio_task = running
                try:
                    summary = await running
                except asyncio.CancelledError:
                    await self._finish_cancelled(task, notify=self._started)
                    if not self._started:
                        raise
                except Exception as exc:
                    if task.cancel_event.is_set():
                        await self._finish_cancelled(task)
                    else:
                        logger.exception("Task %s failed (worker %d).", task.id, worker_idx)
                        self.set_status(task, "failed", error=str(exc))
                        self._cleanup_task_files(task)
                        await self._notify_finished(task, f"Task `{task.id}` failed (`{exc}`).")
                else:
                    if task.cancel_event.is_set():
                        await self._finish_cancelled(task)
                    else:
                        self.set_status(task, "completed")
                        if task.temp_dir is not None and task.temp_dir.exists():
                            shutil.rmtree(task.temp_dir, ignore_errors=True)
                        await self._notify_finished(task, summary)
                finally:
                    task.asyncio_task = None
            finally:
                self._queue.task_done()
                self._maybe_prune_history()

    async def cancel(self, task_id: str, *, scope: TaskScope | None = None) -> tuple[bool, str]:
        """Cancel a task by ID, stop its subprocesses, and delete partial files."""
        task = self._tasks.get(task_id.strip().lower())
        if task is None or (scope is not None and task.scope != scope):
            return False, f"Task `{task_id}` was not found."
        if task.status in TERMINAL_STATUSES:
            return False, f"Task `{task_id}` is already `{task.status}`."
        if task.cancel_event.is_set():
            return False, f"Task `{task.id}` is already being cancelled."

        task.cancel_event.set()
        for hook in list(task.cancel_hooks):
            try:
                await hook()
            except Exception:
                logger.exception("Cancellation hook failed for task %s.", task.id)

        if task.asyncio_task is not None and not task.asyncio_task.done():
            task.asyncio_task.cancel()

        return True, await self._finish_cancelled(task)

    def get_active_tasks(self) -> list[TaskRecord]:
        """List running and queued tasks."""
        return [t for t in self._tasks.values() if t.status in ACTIVE_STATUSES]

    def format_status_text(self, *, scope: TaskScope | None = None) -> str:
        """Summarize running and queued tasks for .status."""
        active = [task for task in self.get_active_tasks() if scope is None or task.scope == scope]
        if not active:
            return "There are no running or queued tasks."
        blocks: list[str] = [f"**Tasks ({len(active)})**"]
        for task in active:
            if task.snapshot is not None:
                blocks.append(format_progress_message(task.id, task.snapshot, batch=task.batch_label))
            else:
                blocks.append(f"**Task `{task.id}`** — `{task.status}` (`{task.source[:50]}`)")
        return "\n\n".join(blocks)
