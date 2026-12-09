"""Tests for combined storage in .sys, speed tests, logs, restarts, and task history."""

from __future__ import annotations

import asyncio
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bot.config import Config
from bot.handlers import AppContext, dispatch_message
from bot.queue import TaskQueue
from bot.speedtest import SpeedtestResult, bytes_per_sec_to_mbps
from bot.storage import StorageInfo, read_log_tail, same_filesystem


class FakeEvent:
    def __init__(self, sender_id: int, raw_text: str) -> None:
        self.sender_id = sender_id
        self.raw_text = raw_text
        self.edits: list[str] = []

    async def edit(self, text: str) -> None:
        self.edits.append(text)


class ExtrasTests(unittest.IsolatedAsyncioTestCase):
    def test_same_filesystem_and_speedtest_math(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            a = p / "a"
            b = p / "b"
            a.mkdir()
            b.mkdir()
            info_a = StorageInfo(a, total=1000, used=400, free=600)
            info_b = StorageInfo(b, total=1000, used=400, free=600)
            self.assertTrue(same_filesystem(info_a, info_b))
            self.assertFalse(same_filesystem(info_a, None))
            self.assertAlmostEqual(bytes_per_sec_to_mbps(1_000_000, 1.0), 8.0)

    def test_read_log_tail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            self.assertIn("unavailable", read_log_tail(data_dir))
            log_file = data_dir / "userbot.log"
            log_file.write_text("\n".join(f"line-{i}" for i in range(1, 31)), encoding="utf-8")
            tail = read_log_tail(data_dir, lines=5)
            self.assertNotIn("line-20", tail)
            self.assertIn("line-26", tail)
            self.assertIn("line-30", tail)

    async def test_speedtest_logs_and_restart_handlers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            data_dir = tmp_path / "data"
            data_dir.mkdir()
            (data_dir / "userbot.log").write_text("2026-12-08 | INFO | bot ready\n", encoding="utf-8")

            cfg = Config.load(
                environ={
                    "API_ID": "123",
                    "API_HASH": "hash",
                    "DATA_DIR": str(data_dir),
                    "DOWNLOAD_DIR": str(tmp_path / "dl"),
                }
            )
            stop_event = asyncio.Event()
            ctx = AppContext(
                config=cfg,
                owner_id=42,
                started_at=time.monotonic(),
                stop_event=stop_event,
            )

            # .speedtest
            st_evt = FakeEvent(sender_id=42, raw_text=".speedtest")
            mock_res = SpeedtestResult(
                ping_ms=23.4,
                download_mbps=45.67,
                upload_mbps=12.34,
                download_bytes=10_000_000,
                upload_bytes=2_000_000,
            )
            with patch("bot.handlers.run_speedtest", AsyncMock(return_value=mock_res)):
                self.assertTrue(await dispatch_message(st_evt, ctx))
            self.assertIn("23.4 ms", st_evt.edits[-1])
            self.assertIn("`45.67 Mbps` (`5.44 MiB/s`)", st_evt.edits[-1])
            self.assertIn("`12.34 Mbps` (`1.47 MiB/s`)", st_evt.edits[-1])
            self.assertIn("Data used (download / upload): `9.54 MiB` / `1.91 MiB`", st_evt.edits[-1])

            # .logs
            log_evt = FakeEvent(sender_id=42, raw_text=".logs 10")
            self.assertTrue(await dispatch_message(log_evt, ctx))
            self.assertIn("bot ready", log_evt.edits[-1])

            # .restart
            rst_evt = FakeEvent(sender_id=42, raw_text=".restart")
            self.assertTrue(await dispatch_message(rst_evt, ctx))
            self.assertTrue(ctx.restart_requested)
            self.assertTrue(stop_event.is_set())
            self.assertIn("Restarting", rst_evt.edits[-1])

    async def test_history_retry_and_prune(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dl_dir = tmp_path / "dl"
            dl_dir.mkdir()
            cfg = Config.load(
                environ={
                    "API_ID": "123",
                    "API_HASH": "hash",
                    "DATA_DIR": str(tmp_path / "data"),
                    "DOWNLOAD_DIR": str(dl_dir),
                    "HISTORY_KEEP_DAYS": "30",
                }
            )
            self.assertEqual(cfg.history_keep_days, 30)

            queue = TaskQueue(cfg.db_path, cfg.temp_dir, max_concurrent=1)
            await queue.start()
            ctx = AppContext(
                config=cfg,
                owner_id=42,
                started_at=time.monotonic(),
                queue=queue,
            )

            async def _bad_download(_url, **_kwargs):
                raise RuntimeError("network connection lost")

            try:
                with patch("bot.handlers.download_media", side_effect=_bad_download):
                    yt_evt = FakeEvent(sender_id=42, raw_text=".yt https://youtu.be/abc 480")
                    self.assertTrue(await dispatch_message(yt_evt, ctx))

                    task_id = ""
                    for _ in range(100):
                        rows = queue.list_history(5)
                        if rows and rows[0]["status"] == "failed":
                            task_id = rows[0]["id"]
                            break
                        await asyncio.sleep(0.02)
                    self.assertTrue(task_id, "failed task missing from history")
                    self.assertEqual(
                        queue.get_task_row(task_id)["retry_cmd"],
                        "https://youtu.be/abc 480",
                    )

                    # .history shows task IDs, statuses, and error messages.
                    hist_evt = FakeEvent(sender_id=42, raw_text=".history")
                    self.assertTrue(await dispatch_message(hist_evt, ctx))
                    self.assertIn(task_id, hist_evt.edits[-1])
                    self.assertIn("failed", hist_evt.edits[-1])
                    self.assertIn("network connection lost", hist_evt.edits[-1])
                    self.assertIn("retry", hist_evt.edits[-1])

                    # .retry creates a new task from the same source.
                    retry_evt = FakeEvent(sender_id=42, raw_text=f".retry {task_id}")
                    self.assertTrue(await dispatch_message(retry_evt, ctx))
                    self.assertIn("Queued task", retry_evt.edits[-1])

                    rows: list[dict] = []
                    for _ in range(100):
                        rows = queue.list_history(5)
                        if len(rows) >= 2:
                            break
                        await asyncio.sleep(0.02)
                    self.assertEqual(len(rows), 2)
                    self.assertNotEqual(rows[0]["id"], task_id)

                # .retry rejects unknown IDs and tasks that are still active.
                unknown_evt = FakeEvent(sender_id=42, raw_text=".retry zzzzzz")
                await dispatch_message(unknown_evt, ctx)
                self.assertIn("was not found in history", unknown_evt.edits[-1])

                active_task = queue.submit("mirror", "https://example.com/big.iso", _noop_runner)
                active_evt = FakeEvent(sender_id=42, raw_text=f".retry {active_task.id}")
                await dispatch_message(active_evt, ctx)
                self.assertIn("You can only retry", active_evt.edits[-1])

                # Wait for all tasks to finish before adjusting their timestamps.
                for _ in range(100):
                    rows = queue.list_history(10)
                    if all(
                        row["status"] in {"completed", "failed", "cancelled"} for row in rows
                    ):
                        break
                    await asyncio.sleep(0.02)

                # Pruning removes terminal tasks older than the cutoff.
                conn = sqlite3.connect(cfg.db_path)
                try:
                    conn.execute(
                        "UPDATE tasks SET updated_at = ?", (time.time() - 40 * 86400,)
                    )
                    conn.commit()
                finally:
                    conn.close()
                self.assertEqual(queue.prune_history(30), len(rows))
                self.assertEqual(queue.list_history(5), [])
                self.assertEqual(queue.prune_history(0), 0)
            finally:
                await queue.stop()


async def _noop_runner(_task) -> str:
    return "ok"


if __name__ == "__main__":
    unittest.main()
