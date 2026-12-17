"""Asynchronous task queue with concurrency limits, cancellation, and SQLite state."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import logging
import shutil
import socket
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
RESUMED_ERROR = "Resumed after a bot restart."
NETWORK_RETRY_DELAYS = (5.0, 15.0)
_TRANSIENT_ERRNOS = {
    value
    for name in (
        "ENETUNREACH", "EHOSTUNREACH", "ECONNRESET", "ECONNREFUSED",
        "ETIMEDOUT", "EPIPE", "ENETDOWN", "ECONNABORTED",
    )
    if isinstance(value := getattr(errno, name, None), int)
}
if isinstance(getattr(socket, "EAI_AGAIN", None), int):
    _TRANSIENT_ERRNOS.add(socket.EAI_AGAIN)


def is_transient_network_error(exc: BaseException) -> bool:
    """Check whether an error is a temporary network problem worth retrying."""
    if isinstance(exc, (ConnectionError, TimeoutError, asyncio.TimeoutError)):
        return True
    if isinstance(exc, OSError):
        return getattr(exc, "errno", None) in _TRANSIENT_ERRNOS
    module = type(exc).__module__ or ""
    return module.startswith("aiohttp") and "Client" in type(exc).__name__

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


class _FairQueue:
    """Pending task list that wakes workers when a runnable task exists."""

    def __init__(self) -> None:
        self._pending: list[tuple[TaskRecord, TaskRunner]] = []
        self._unfinished = 0
        self._done = asyncio.Event()
        self._done.set()
        self._changed = asyncio.Event()
        self._owner: TaskQueue | None = None

    def bind(self, owner: TaskQueue) -> None:
        self._owner = owner

    def put_nowait(self, item: tuple[TaskRecord, TaskRunner]) -> None:
        self._pending.append(item)
        self._unfinished += 1
        self._done.clear()
        self._changed.set()

    def task_done(self) -> None:
        if self._unfinished > 0:
            self._unfinished -= 1
        if self._unfinished == 0:
            self._done.set()

    async def join(self) -> None:
        await self._done.wait()

    def notify(self) -> None:
        self._changed.set()

    async def get(self) -> tuple[TaskRecord, TaskRunner]:
        assert self._owner is not None
        while True:
            item = self._owner._pick_pending(self._pending)
            if item is not None:
                return item
            self._changed.clear()
            if self._owner._pick_pending(self._pending, reserve=False) is not None:
                continue
            await self._changed.wait()


class TaskQueue:
    """Manage asynchronous tasks and persist their state in SQLite for restart recovery."""

    def __init__(
        self,
        db_path: Path,
        temp_root: Path,
        *,
        max_concurrent: int = 2,
        history_keep_days: int = 30,
        max_user_concurrent: int = 1,
        network_retry_delays: tuple[float, ...] = NETWORK_RETRY_DELAYS,
    ) -> None:
        self.db_path = db_path
        self.temp_root = temp_root
        self.max_concurrent = max(1, max_concurrent)
        self.max_user_concurrent = max(1, max_user_concurrent)
        self.history_keep_days = max(0, history_keep_days)
        self.network_retry_delays = tuple(max(0.0, float(delay)) for delay in network_retry_delays)
        self._last_prune_at = 0.0
        self._queue = _FairQueue()
        self._queue.bind(self)
        self._rr_users: list[int] = []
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
        self._queue.notify()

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
        """Mark interrupted tasks as failed; keep partials when the task can resume."""
        self.init_db()
        cleaned = 0
        now = time.time()
        keep_dirs: set[Path] = set()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, temp_dir, partial_paths, retry_cmd FROM tasks "
                "WHERE status IN ('queued', 'download', 'selecting', 'processing', 'upload')"
            ).fetchall()
            for row in rows:
                retry_cmd = str(row["retry_cmd"] or "").strip()
                conn.execute(
                    "UPDATE tasks SET status = 'failed', error = ?, updated_at = ? WHERE id = ?",
                    (RESTART_ERROR, now, row["id"]),
                )
                cleaned += 1
                if retry_cmd:
                    if row["temp_dir"]:
                        keep_dirs.add(Path(row["temp_dir"]).resolve())
                    continue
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
            conn.commit()

        # Remove leftover files and folders in temp_root that may have gone untracked.
        if self.temp_root.is_dir():
            for child in self.temp_root.iterdir():
                try:
                    resolved = child.resolve()
                except OSError:
                    resolved = child
                if resolved in keep_dirs:
                    continue
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                elif child.is_file():
                    try:
                        child.unlink(missing_ok=True)
                    except OSError:
                        pass
        return cleaned

    def take_resumable_interrupted(self) -> list[dict[str, Any]]:
        """Return interrupted tasks that can be queued again, once per restart."""
        self.init_db()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, kind, source, retry_cmd FROM tasks
                WHERE status = 'failed' AND error = ?
                AND retry_cmd IS NOT NULL AND TRIM(retry_cmd) != ''
                ORDER BY created_at ASC, updated_at ASC
                """,
                (RESTART_ERROR,),
            ).fetchall()
            if rows:
                conn.executemany(
                    "UPDATE tasks SET error = ?, updated_at = ? WHERE id = ?",
                    [(RESUMED_ERROR, time.time(), row["id"]) for row in rows],
                )
                conn.commit()
        return [dict(row) for row in rows]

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
        if task.scope is not None and task.scope.user_id not in self._rr_users:
            self._rr_users.append(task.scope.user_id)
        self._queue.put_nowait((task, runner))
        return task

    def _running_per_user(self) -> dict[int, int]:
        counts: dict[int, int] = {}
        for task in self._tasks.values():
            if task.status in ACTIVE_STATUSES and task.status != "queued" and task.scope is not None:
                counts[task.scope.user_id] = counts.get(task.scope.user_id, 0) + 1
        return counts

    def _pick_pending(
        self, pending: list[tuple[TaskRecord, TaskRunner]], *, reserve: bool = True,
    ) -> tuple[TaskRecord, TaskRunner] | None:
        def cancelled(task: TaskRecord) -> bool:
            return task.cancel_event.is_set() or task.status == "cancelled"

        for item in pending:
            if cancelled(item[0]):
                if reserve:
                    pending.remove(item)
                return item
        for item in pending:
            task = item[0]
            if task.scope is None:
                if reserve:
                    pending.remove(item)
                    task.status = "download"
                return item
        counts = self._running_per_user()
        if reserve:
            for item in pending:
                task = item[0]
                if task.scope is not None and task.scope.user_id not in self._rr_users:
                    self._rr_users.append(task.scope.user_id)
        for user_id in list(self._rr_users):
            if counts.get(user_id, 0) >= self.max_user_concurrent:
                continue
            for item in pending:
                task = item[0]
                if task.scope is not None and task.scope.user_id == user_id:
                    if reserve:
                        pending.remove(item)
                        task.status = "download"
                        self._rr_users.remove(user_id)
                        self._rr_users.append(user_id)
                    return item
        return None

    async def _run_task_with_retries(self, task: TaskRecord, runner: TaskRunner) -> str:
        delays = self.network_retry_delays
        attempt = 0
        while True:
            self.set_status(task, "download")
            running = asyncio.create_task(runner(task))
            task.asyncio_task = running
            try:
                return await running
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if (
                    task.cancel_event.is_set()
                    or attempt >= len(delays)
                    or not is_transient_network_error(exc)
                ):
                    raise
                delay = delays[attempt]
                attempt += 1
                logger.warning(
                    "Task %s lost its network connection. Retrying in %.1f s (%d/%d).",
                    task.id, delay, attempt, len(delays),
                )
                self.set_status(task, "queued")
                sleeper = asyncio.create_task(asyncio.sleep(delay))
                task.asyncio_task = sleeper
                await sleeper

    async def _worker_loop(self, worker_idx: int) -> None:
        while True:
            await self._pause_event.wait()
            task, runner = await self._queue.get()
            try:
                if task.cancel_event.is_set() or task.status == "cancelled":
                    await self._finish_cancelled(task)
                    continue
                try:
                    summary = await self._run_task_with_retries(task, runner)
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
                self._queue.notify()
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
        self._queue.notify()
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
