"""Pengujian unit untuk Tahap 2: YouTube, progress, antrian, dan upload."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bot.config import Config
from bot.handlers import AppContext, dispatch_message
from bot.media import VideoMeta
from bot.progress import ProgressReporter, ProgressSnapshot, format_progress_message
from bot.queue import TaskQueue
from bot.uploader import upload_files
from bot.ytdl import (
    YtdlError,
    build_video_format_selector,
    is_explicit_playlist_url,
    parse_resolution,
)


class FakeEvent:
    def __init__(self, sender_id: int, raw_text: str, chat_id: int = 100, msg_id: int = 1) -> None:
        self.sender_id = sender_id
        self.raw_text = raw_text
        self.chat_id = chat_id
        self.id = msg_id
        self.edits: list[str] = []

    async def edit(self, text: str) -> None:
        self.edits.append(text)


class FakeClient:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_file(self, chat_id: int, **kwargs):
        self.sent.append({"chat_id": chat_id, **kwargs})
        return True


class Stage2Tests(unittest.IsolatedAsyncioTestCase):
    async def test_progress_throttled_to_5s(self) -> None:
        edits: list[str] = []

        async def _fake_edit(_target, text: str) -> bool:
            edits.append(text)
            return True

        reporter = ProgressReporter("abc123", object(), _fake_edit, interval=5.0)
        snap1 = ProgressSnapshot("download", "video.mp4", 1024, 2048, speed=512, eta=2)
        snap2 = ProgressSnapshot("download", "video.mp4", 1500, 2048, speed=512, eta=1)
        snap3 = ProgressSnapshot("download", "video.mp4", 2048, 2048, speed=512, eta=0)

        self.assertTrue(await reporter.update(snap1))
        # Update berikutnya dalam < 5 detik harus di-throttle
        self.assertFalse(await reporter.update(snap2))
        # force=True tetap boleh edit
        self.assertTrue(await reporter.update(snap3, force=True))
        self.assertEqual(len(edits), 2)
        formatted = format_progress_message("abc123", snap1)
        self.assertIn("50.0%", formatted)
        self.assertIn("video.mp4", formatted)

    def test_ytdl_helpers(self) -> None:
        self.assertTrue(is_explicit_playlist_url("https://www.youtube.com/playlist?list=PL123"))
        self.assertTrue(is_explicit_playlist_url("https://www.youtube.com/@SomeChannel"))
        self.assertFalse(is_explicit_playlist_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ"))
        self.assertEqual(parse_resolution(None), 720)
        self.assertEqual(parse_resolution("480p"), 480)
        with self.assertRaises(YtdlError):
            parse_resolution("999")
        selector = build_video_format_selector(720)
        self.assertIn("height<=720", selector)

    async def test_queue_concurrency_status_and_cancel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            queue = TaskQueue(tmp_path / "state.db", tmp_path / "tmp", max_concurrent=1)
            await queue.start()
            try:
                started = asyncio.Event()
                hook_called = False

                async def _runner_long(task):
                    nonlocal hook_called
                    assert task.temp_dir is not None
                    partial = task.temp_dir / "video.mp4.part"
                    partial.write_bytes(b"partial")

                    async def _hook():
                        nonlocal hook_called
                        hook_called = True

                    task.cancel_hooks.append(_hook)
                    started.set()
                    await asyncio.sleep(10)
                    return "ok"

                async def _runner_second(_task):
                    return "second ok"

                t1 = queue.submit("yt", "https://youtu.be/one", _runner_long)
                await started.wait()
                t2 = queue.submit("yt", "https://youtu.be/two", _runner_second)

                status_text = queue.format_status_text()
                self.assertIn(t1.id, status_text)
                self.assertIn(t2.id, status_text)
                self.assertEqual(t2.status, "antri")

                ok, msg = await queue.cancel(t1.id)
                self.assertTrue(ok)
                self.assertIn("dibatalkan", msg)
                self.assertTrue(hook_called)
                self.assertFalse((tmp_path / "tmp" / t1.id).exists())

                await asyncio.sleep(0.05)
                self.assertEqual(t2.status, "selesai")
            finally:
                await queue.stop()

    async def test_uploader_video_attributes_and_auto_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "clip.mp4"
            video.write_bytes(b"fake-mp4-data")
            client = FakeClient()

            with patch("bot.uploader.probe_video", return_value=VideoMeta(duration=600, width=1280, height=720)):
                count = await upload_files(client, 100, [video], auto_delete=True)

            self.assertEqual(count, 1)
            self.assertFalse(video.exists())
            sent = client.sent[0]
            self.assertFalse(sent["force_document"])
            self.assertTrue(sent["supports_streaming"])
            attr = sent["attributes"][0]
            self.assertEqual((attr.duration, attr.w, attr.h), (600, 1280, 720))

    async def test_yt_handler_and_cancel_command(self) -> None:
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
                    "AUTO_DELETE": "true",
                }
            )
            queue = TaskQueue(cfg.db_path, cfg.temp_dir, max_concurrent=1)
            await queue.start()
            client = FakeClient()
            ctx = AppContext(config=cfg, owner_id=42, started_at=time.monotonic(), client=client, queue=queue)

            async def _fake_download(url, *, download_dir, **_kwargs):
                out = download_dir / "sample.mp4"
                out.write_bytes(b"video-bytes")
                return out

            try:
                evt = FakeEvent(sender_id=42, raw_text=".yt https://youtu.be/abc 720")
                with (
                    patch("bot.handlers.download_media", side_effect=_fake_download),
                    patch("bot.uploader.probe_video", return_value=VideoMeta(duration=120, width=1280, height=720)),
                ):
                    handled = await dispatch_message(evt, ctx)
                    self.assertTrue(handled)
                    await asyncio.sleep(0.1)

                self.assertEqual(len(client.sent), 1)
                self.assertTrue(any("Selesai" in e for e in evt.edits))
                self.assertFalse((dl_dir / "sample.mp4").exists())
            finally:
                await queue.stop()


if __name__ == "__main__":
    unittest.main()
