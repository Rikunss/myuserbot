"""Pengujian unit untuk fitur tambahan: .sys (storage gabungan), .speedtest, .logs, dan .restart."""

from __future__ import annotations

import asyncio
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
            self.assertIn("belum tersedia", read_log_tail(data_dir))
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
            (data_dir / "userbot.log").write_text("2026-12-08 | INFO | bot siap\n", encoding="utf-8")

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
            self.assertIn("45.67 Mbps", st_evt.edits[-1])
            self.assertIn("12.34 Mbps", st_evt.edits[-1])

            # .logs
            log_evt = FakeEvent(sender_id=42, raw_text=".logs 10")
            self.assertTrue(await dispatch_message(log_evt, ctx))
            self.assertIn("bot siap", log_evt.edits[-1])

            # .restart
            rst_evt = FakeEvent(sender_id=42, raw_text=".restart")
            self.assertTrue(await dispatch_message(rst_evt, ctx))
            self.assertTrue(ctx.restart_requested)
            self.assertTrue(stop_event.is_set())
            self.assertIn("Merestart", rst_evt.edits[-1])


if __name__ == "__main__":
    unittest.main()
