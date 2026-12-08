"""Pengujian unit untuk Tahap 5: Ketahanan 24/7 dan pemulihan tugas terputus saat startup."""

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
    async def test_startup_recovers_interrupted_tasks_and_cleans_partials(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "state.db"
            temp_root = tmp_path / "tmp"
            dl_dir = tmp_path / "dl"
            dl_dir.mkdir(parents=True)

            # Simulasikan tugas terputus dari sesi sebelumnya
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

            # File selesai yang valid di DOWNLOAD_DIR tidak boleh ikut terhapus
            completed_file = dl_dir / "already_done.mp4"
            completed_file.write_bytes(b"good")

            # Folder yatim di temp_root
            orphan_dir = temp_root / "orphan99"
            orphan_dir.mkdir(parents=True)
            (orphan_dir / "x.tmp").write_bytes(b"x")

            await q1.stop()

            # Startup ulang bot -> harus menandai gagal & membersihkan file parsial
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
                self.assertEqual(row[0], "gagal")
                self.assertIn("restart", row[1].lower())
            finally:
                await q2.stop()

    def test_scripts_exist_and_guard_non_root(self) -> None:
        scripts_dir = PROJECT_ROOT / "scripts"
        for name in ("install_termux.sh", "start.sh", "aria2.conf"):
            self.assertTrue((scripts_dir / name).is_file(), f"{name} tidak ditemukan")

        install_txt = (scripts_dir / "install_termux.sh").read_text(encoding="utf-8")
        start_txt = (scripts_dir / "start.sh").read_text(encoding="utf-8")
        self.assertIn("id -u", install_txt)
        self.assertIn("id -u", start_txt)
        self.assertIn("termux-wake-lock", start_txt)
        self.assertIn("runsvdir", start_txt)


if __name__ == "__main__":
    unittest.main()
