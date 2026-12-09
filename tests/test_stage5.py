"""Stage 5 tests for 24/7 operation and interrupted-task recovery on startup."""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bot.queue import TaskQueue


class Stage5Tests(unittest.IsolatedAsyncioTestCase):
    def test_migrate_legacy_task_statuses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            queue = TaskQueue(root / "state.db", root / "tmp")
            queue.init_db()
            source = "https://example.com/video"
            legacy_statuses = {
                "queued": "antri",
                "selecting": "pilih",
                "processing": "proses",
                "completed": "selesai",
                "failed": "gagal",
                "cancelled": "dibatalkan",
            }
            conn = sqlite3.connect(queue.db_path)
            try:
                with conn:
                    conn.execute("PRAGMA user_version = 0")
                    conn.executemany(
                        "INSERT INTO tasks (id, kind, source, status, retry_cmd, error, created_at, updated_at) "
                        "VALUES (?, 'yt', ?, ?, ?, ?, 0, 0)",
                        [
                            (new, source, old, f"{source} 480", "Terputus karena restart bot" if new == "failed" else None)
                            for new, old in legacy_statuses.items()
                        ],
                    )
            finally:
                conn.close()

            history = queue.list_history()
            self.assertEqual({row["id"]: row["status"] for row in history}, {key: key for key in legacy_statuses})
            failed = queue.get_task_row("failed")
            self.assertEqual(failed["retry_cmd"], f"{source} 480")
            self.assertEqual(failed["error"], "Interrupted by a bot restart.")
            self.assertEqual(queue.prune_history(30), 3)
            self.assertEqual(queue.recover_interrupted(), 3)

    async def test_startup_recovers_interrupted_tasks_and_cleans_partials(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "state.db"
            temp_root = tmp_path / "tmp"
            dl_dir = tmp_path / "dl"
            dl_dir.mkdir(parents=True)

            # Simulate an interrupted task from a previous session.
            q1 = TaskQueue(db_path, temp_root, max_concurrent=1)
            await q1.start()
            task = q1.submit("mirror", "https://example.com/big.iso", lambda _t: None)
            q1.set_status(task, "download")

            assert task.temp_dir is not None
            temp_part = task.temp_dir / "fragment.part"
            temp_part.write_bytes(b"temp")

            dl_partial = dl_dir / "big.iso"
            dl_partial.write_bytes(b"incomplete")
            dl_aria2 = dl_dir / "big.iso.aria2"
            dl_aria2.write_bytes(b"ctrl")
            q1.track_partial_path(task, dl_partial)
            q1.track_partial_path(task, dl_aria2)

            # Keep completed files in DOWNLOAD_DIR.
            completed_file = dl_dir / "already_done.mp4"
            completed_file.write_bytes(b"good")

            # Create an untracked folder in temp_root.
            orphan_dir = temp_root / "orphan99"
            orphan_dir.mkdir(parents=True)
            (orphan_dir / "x.tmp").write_bytes(b"x")

            await q1.stop()

            # Restart the bot to mark the task failed and clean up partial files.
            q2 = TaskQueue(db_path, temp_root, max_concurrent=1)
            recovered = await q2.start()
            try:
                self.assertEqual(recovered, 1)
                self.assertFalse(temp_part.exists())
                self.assertFalse(dl_partial.exists())
                self.assertFalse(dl_aria2.exists())
                self.assertFalse(orphan_dir.exists())
                self.assertTrue(completed_file.exists())

                conn = sqlite3.connect(db_path)
                try:
                    row = conn.execute(
                        "SELECT status, error FROM tasks WHERE id = ?",
                        (task.id,),
                    ).fetchone()
                finally:
                    conn.close()
                self.assertEqual(row[0], "failed")
                self.assertIn("restart", row[1].lower())
            finally:
                await q2.stop()

    def test_scripts_exist_and_guard_non_root(self) -> None:
        scripts_dir = PROJECT_ROOT / "scripts"
        for name in ("install_termux.sh", "start.sh", "aria2.conf"):
            self.assertTrue((scripts_dir / name).is_file(), f"{name} was not found")

        install_txt = (scripts_dir / "install_termux.sh").read_text(encoding="utf-8")
        start_txt = (scripts_dir / "start.sh").read_text(encoding="utf-8")
        self.assertIn("id -u", install_txt)
        self.assertIn("id -u", start_txt)
        self.assertIn("termux-wake-lock", start_txt)
        self.assertIn("runsvdir", start_txt)


if __name__ == "__main__":
    unittest.main()
