"""Antrian tugas async dengan batas konkurensi, status, pembatalan, dan SQLite state."""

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

ACTIVE_STATUSES = {"antri", "download", "pilih", "proses", "upload"}
TERMINAL_STATUSES = {"selesai", "gagal", "dibatalkan"}

CancelHook = Callable[[], Awaitable[None]]


@dataclass
class TaskRecord:
    """Representasi satu tugas download/mirror/link di memori & SQLite."""

    id: str
    kind: str
    source: str
    retry_cmd: str | None = None
    status: str = "antri"
    temp_dir: Path | None = None
    snapshot: ProgressSnapshot | None = None
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    cancel_hooks: list[CancelHook] = field(default_factory=list)
    tracked_paths: list[Path] = field(default_factory=list)
    asyncio_task: asyncio.Task[Any] | None = None


TaskRunner = Callable[[TaskRecord], Awaitable[str]]


class TaskQueue:
    """Manajer antrian tugas async dengan SQLite persistence untuk pemulihan restart."""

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
        self._queue: asyncio.Queue[tuple[TaskRecord, TaskRunner, Callable[[str], Awaitable[None]] | None]] = (
            asyncio.Queue()
        )
        self._tasks: dict[str, TaskRecord] = {}
        self._workers: list[asyncio.Task[None]] = []
        self._started = False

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
        """Inisialisasi tabel tugas di SQLite."""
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
            conn.commit()

    def recover_interrupted(self) -> int:
        """Tandai tugas terputus akibat restart menjadi gagal & bersihkan file parsialnya."""
        self.init_db()
        cleaned = 0
        now = time.time()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, temp_dir, partial_paths FROM tasks "
                "WHERE status IN ('antri', 'download', 'pilih', 'proses', 'upload')"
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
                    "UPDATE tasks SET status = 'gagal', error = ?, updated_at = ? WHERE id = ?",
                    ("Terputus karena restart bot", now, row["id"]),
                )
                cleaned += 1
            conn.commit()

        # Bersihkan sisa folder yatim di temp_root yang mungkin tidak tercatat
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
        """Pulihkan sisa restart, bersihkan riwayat lama, lalu nyalakan worker antrian."""
        recovered = self.recover_interrupted()
        self._last_prune_at = time.time()
        pruned = self.prune_history(self.history_keep_days)
        if pruned:
            logger.info("Menghapus %d baris riwayat tugas yang lebih tua dari %d hari.", pruned, self.history_keep_days)
        if not self._started:
            self._started = True
            for idx in range(self.max_concurrent):
                worker = asyncio.create_task(self._worker_loop(idx), name=f"queue-worker-{idx}")
                self._workers.append(worker)
        return recovered

    async def stop(self) -> None:
        """Hentikan seluruh worker antrian secara bersih."""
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
                    id, kind, source, status, temp_dir, partial_paths, retry_cmd, error,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status = excluded.status,
                    temp_dir = excluded.temp_dir,
                    partial_paths = excluded.partial_paths,
                    retry_cmd = excluded.retry_cmd,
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
                    task.error,
                    task.created_at,
                    time.time(),
                ),
            )
            conn.commit()

    def list_history(self, limit: int = 10) -> list[dict[str, Any]]:
        """Ambil N baris riwayat tugas terbaru dari tabel tasks."""
        self.init_db()
        count = max(1, min(50, limit))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, kind, source, status, error, retry_cmd, created_at, updated_at
                FROM tasks
                ORDER BY created_at DESC, updated_at DESC
                LIMIT ?
                """,
                (count,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_task_row(self, task_id: str) -> dict[str, Any] | None:
        """Cari satu baris tugas berdasarkan ID (termasuk tugas dari sesi lama)."""
        self.init_db()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, kind, source, status, error, retry_cmd, created_at, updated_at
                FROM tasks WHERE id = ?
                """,
                (task_id.strip().lower(),),
            ).fetchone()
        return dict(row) if row is not None else None

    def prune_history(self, keep_days: int | None = None) -> int:
        """Hapus baris tugas yang sudah selesai dan lebih tua dari keep_days.

        Nilai <= 0 berarti pertahankan semua riwayat. Tugas yang masih berjalan
        tidak pernah dihapus.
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
                WHERE status IN ('selesai', 'gagal', 'dibatalkan') AND updated_at < ?
                """,
                (cutoff,),
            )
            conn.commit()
            return max(0, cur.rowcount)

    def _maybe_prune_history(self) -> None:
        """Jalankan pembersihan riwayat paling sering sekali per jam."""
        if self.history_keep_days <= 0:
            return
        now = time.time()
        if now - self._last_prune_at < 3600.0:
            return
        self._last_prune_at = now
        try:
            pruned = self.prune_history(self.history_keep_days)
        except sqlite3.Error:
            logger.exception("Gagal membersihkan riwayat tugas.")
            return
        if pruned:
            logger.info("Menghapus %d baris riwayat tugas lama.", pruned)

    def track_partial_path(self, task: TaskRecord, path: Path) -> None:
        """Catat path parsial di memori dan SQLite untuk dibersihkan bila cancel/restart."""
        if path not in task.tracked_paths:
            task.tracked_paths.append(path)
            self._save_task_state(task)

    def track_partial_paths(self, task: TaskRecord, paths: list[Path]) -> None:
        """Catat sekumpulan path dalam satu penulisan SQLite."""
        tracked = list(dict.fromkeys([*task.tracked_paths, *paths]))
        if len(tracked) != len(task.tracked_paths):
            task.tracked_paths = tracked
            self._save_task_state(task)

    def set_status(self, task: TaskRecord, status: str, error: str | None = None) -> None:
        """Perbarui status tugas di memori dan SQLite."""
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

    def submit(
        self,
        kind: str,
        source: str,
        runner: TaskRunner,
        *,
        on_finish: Callable[[str], Awaitable[None]] | None = None,
        retry_cmd: str | None = None,
    ) -> TaskRecord:
        """Tambahkan tugas baru ke antrian dan kembalikan TaskRecord."""
        task_id = uuid.uuid4().hex[:6]
        while task_id in self._tasks:
            task_id = uuid.uuid4().hex[:6]

        task_temp = self.temp_root / task_id
        task_temp.mkdir(parents=True, exist_ok=True)
        task = TaskRecord(
            id=task_id,
            kind=kind,
            source=source,
            retry_cmd=retry_cmd,
            status="antri",
            temp_dir=task_temp,
            snapshot=ProgressSnapshot(stage="antri", filename=source[:60]),
        )
        try:
            self._save_task_state(task)
        except (OSError, sqlite3.Error):
            self._cleanup_task_files(task)
            raise
        self._tasks[task_id] = task
        self._queue.put_nowait((task, runner, on_finish))
        return task

    async def _worker_loop(self, worker_idx: int) -> None:
        while True:
            task, runner, on_finish = await self._queue.get()
            try:
                if task.cancel_event.is_set() or task.status == "dibatalkan":
                    self._cleanup_task_files(task)
                    continue

                self.set_status(task, "download")
                coro = runner(task)
                running = asyncio.create_task(coro)
                task.asyncio_task = running
                try:
                    summary = await running
                    if task.cancel_event.is_set():
                        self.set_status(task, "dibatalkan")
                        self._cleanup_task_files(task)
                        if on_finish is not None:
                            await on_finish(f"Tugas `{task.id}` dibatalkan.")
                    else:
                        self.set_status(task, "selesai")
                        if task.temp_dir is not None and task.temp_dir.exists():
                            shutil.rmtree(task.temp_dir, ignore_errors=True)
                        if on_finish is not None:
                            await on_finish(summary)
                except asyncio.CancelledError:
                    self.set_status(task, "dibatalkan")
                    self._cleanup_task_files(task)
                    if not self._started:
                        raise
                    if on_finish is not None:
                        await on_finish(f"Tugas `{task.id}` dibatalkan dan file parsial dihapus.")
                except Exception as exc:
                    logger.exception("Tugas %s gagal (worker %d)", task.id, worker_idx)
                    self.set_status(task, "gagal", error=str(exc))
                    self._cleanup_task_files(task)
                    if on_finish is not None:
                        await on_finish(f"Tugas `{task.id}` gagal: `{exc}`")
                finally:
                    task.asyncio_task = None
            finally:
                self._queue.task_done()
                self._maybe_prune_history()

    async def cancel(self, task_id: str) -> tuple[bool, str]:
        """Batalkan tugas berdasarkan ID, hentikan subprocess, dan hapus file parsial."""
        task = self._tasks.get(task_id.strip().lower())
        if task is None:
            return False, f"Tugas `{task_id}` tidak ditemukan."
        if task.status in TERMINAL_STATUSES:
            return False, f"Tugas `{task_id}` sudah berstatus `{task.status}`."

        task.cancel_event.set()
        for hook in list(task.cancel_hooks):
            try:
                await hook()
            except Exception:
                logger.exception("Error saat menjalankan cancel hook untuk %s", task.id)

        if task.asyncio_task is not None and not task.asyncio_task.done():
            task.asyncio_task.cancel()

        self.set_status(task, "dibatalkan")
        self._cleanup_task_files(task)
        return True, f"Tugas `{task.id}` dibatalkan dan file parsial dibersihkan."

    def get_active_tasks(self) -> list[TaskRecord]:
        """Daftar tugas yang sedang berjalan atau mengantri."""
        return [t for t in self._tasks.values() if t.status in ACTIVE_STATUSES]

    def format_status_text(self) -> str:
        """Bangun ringkasan daftar tugas aktif & antrian untuk perintah .status."""
        active = self.get_active_tasks()
        if not active:
            return "Tidak ada tugas aktif atau mengantri saat ini."
        blocks: list[str] = [f"**Daftar Tugas ({len(active)})**"]
        for task in active:
            if task.snapshot is not None:
                blocks.append(format_progress_message(task.id, task.snapshot))
            else:
                blocks.append(f"**Tugas `{task.id}`** — `{task.status}` (`{task.source[:50]}`)")
        return "\n\n".join(blocks)
