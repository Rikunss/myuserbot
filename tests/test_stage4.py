"""Stage 4 tests for the file server, token expiration, HTTP Range, path validation, and .link."""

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
from bot.fileserver import FileServer, LinkStore, is_path_within_dir, parse_range_header
from bot.handlers import AppContext, dispatch_message
from bot.link_sources import LinkSource
from bot.queue import TaskQueue


class FakeEvent:
    def __init__(self, sender_id: int, raw_text: str, chat_id: int = 100, msg_id: int = 1) -> None:
        self.sender_id = sender_id
        self.raw_text = raw_text
        self.chat_id = chat_id
        self.id = msg_id
        self.edits: list[str] = []

    async def edit(self, text: str) -> None:
        self.edits.append(text)


class Stage4Tests(unittest.IsolatedAsyncioTestCase):
    def test_parse_range_header(self) -> None:
        self.assertEqual(parse_range_header("bytes=0-9", 100), (0, 9))
        self.assertEqual(parse_range_header("bytes=50-", 100), (50, 99))
        self.assertEqual(parse_range_header("bytes=-10", 100), (90, 99))
        self.assertEqual(parse_range_header("bytes=0-999", 100), (0, 99))
        self.assertIsNone(parse_range_header("bytes=100-110", 100))
        self.assertIsNone(parse_range_header("bytes=20-10", 100))
        self.assertIsNone(parse_range_header("bytes=0-1,2-3", 100))

    def test_link_store_token_ttl_and_security(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dl_dir = tmp_path / "dl"
            dl_dir.mkdir()
            outside = tmp_path / "outside.txt"
            outside.write_text("rahasia", encoding="utf-8")

            sample = dl_dir / "film.mkv"
            sample.write_bytes(b"0123456789")

            store = LinkStore(tmp_path / "state.db", dl_dir)
            entry = store.create_link(sample, ttl_hours=24.0)

            # A valid token and matching filename resolve to the file.
            self.assertEqual(store.resolve_request(entry.token, "film.mkv"), sample.resolve())

            # Reject an invalid token.
            self.assertIsNone(store.resolve_request("invalid-token", "film.mkv"))
            # Reject a mismatched filename.
            self.assertIsNone(store.resolve_request(entry.token, "other.mkv"))
            # Reject path traversal.
            self.assertIsNone(store.resolve_request(entry.token, "../outside.txt"))
            self.assertIsNone(store.resolve_request(entry.token, "%2e%2e/outside.txt"))

            # Reject files outside DOWNLOAD_DIR when creating links.
            self.assertFalse(is_path_within_dir(outside, dl_dir))
            with self.assertRaises(ValueError):
                store.create_link(outside, ttl_hours=24.0)

            # Reject expired links.
            expired_entry = store.create_link(sample, ttl_hours=0.000001)
            time.sleep(0.02)
            self.assertIsNone(store.resolve_request(expired_entry.token, "film.mkv"))

    def test_list_and_revoke_active_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            download_dir = root / "downloads"
            download_dir.mkdir()
            sample = download_dir / "video.mp4"
            sample.write_bytes(b"video")
            store = LinkStore(root / "state.db", download_dir)

            with patch("bot.fileserver.time.time", return_value=1000.0) as clock:
                older = store.create_link(sample, ttl_hours=24)
                expired = store.create_link(sample, ttl_hours=1)
                clock.return_value = 1001.0
                newer = store.create_link(sample, ttl_hours=24)
                clock.return_value = expired.expires_at

                self.assertEqual(store.list_active(limit=3), [newer, older])
                self.assertEqual(store.list_active(limit=1, offset=1), [older])
                self.assertFalse(store.revoke(expired.token))
                self.assertFalse(store.revoke(newer.token[:-1]))
                self.assertTrue(store.revoke(newer.token))
                self.assertFalse(store.revoke(newer.token))
                self.assertIsNone(store.resolve_request(newer.token, sample.name))
                self.assertEqual(store.resolve_request(older.token, sample.name), sample.resolve())

    async def test_link_handler_existing_and_remote(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dl_dir = tmp_path / "dl"
            dl_dir.mkdir()
            existing = dl_dir / "archive.zip"
            existing.write_bytes(b"zipdata")
            quoted = dl_dir / "old archive.zip"
            quoted.write_bytes(b"zipdata")
            downloaded = dl_dir / "remote.iso"
            downloaded.write_bytes(b"isodata")

            cfg = Config.load(
                environ={
                    "API_ID": "123",
                    "API_HASH": "hash",
                    "DATA_DIR": str(tmp_path / "data"),
                    "DOWNLOAD_DIR": str(dl_dir),
                    "PUBLIC_BASE_URL": "https://dl.example.com",
                    "MIN_FREE_GB": "0",
                    "LINK_TTL_HOURS": "12",
                }
            )
            queue = TaskQueue(cfg.db_path, cfg.temp_dir)
            await queue.start()
            store = LinkStore(cfg.db_path, cfg.download_dir)
            fs = FileServer(
                store=store,
                port=cfg.http_port,
                public_base_url=cfg.public_base_url,
                ttl_hours=cfg.link_ttl_hours,
            )
            ctx = AppContext(
                config=cfg,
                owner_id=42,
                started_at=time.monotonic(),
                queue=queue,
                mirror=object(),
                fileserver=fs,
            )

            try:
                # Create a link for an existing file.
                evt1 = FakeEvent(sender_id=42, raw_text=".link archive.zip", chat_id=42)
                await dispatch_message(evt1, ctx)
                self.assertTrue(evt1.edits)
                self.assertIn("https://dl.example.com/", evt1.edits[-1])
                self.assertIn("/archive.zip", evt1.edits[-1])
                self.assertIn("Valid for `12h`", evt1.edits[-1])

                # Test filenames with spaces, a custom TTL, and command-based revocation.
                custom = FakeEvent(sender_id=42, raw_text='.link "old archive.zip" --ttl 30m', chat_id=42)
                before = time.time()
                await dispatch_message(custom, ctx)
                after = time.time()
                self.assertIn("/old%20archive.zip", custom.edits[-1])
                active_links = store.list_active(limit=5)
                entry = next(link for link in active_links if link.filename == quoted.name)
                self.assertGreaterEqual(entry.expires_at, before + 1800)
                self.assertLessEqual(entry.expires_at, after + 1800)

                invalid = FakeEvent(sender_id=42, raw_text=".link archive.zip --ttl 0h")
                await dispatch_message(invalid, ctx)
                self.assertIn("ttl", invalid.edits[-1].lower())
                self.assertEqual(store.list_active(limit=5), active_links)

                links = FakeEvent(sender_id=42, raw_text=".links", chat_id=42)
                self.assertTrue(await dispatch_message(links, ctx))
                self.assertIn(entry.token, links.edits[-1])
                unlink = FakeEvent(sender_id=42, raw_text=f".unlink {entry.token}")
                self.assertTrue(await dispatch_message(unlink, ctx))
                self.assertIsNone(store.resolve_request(entry.token, quoted.name))

                # Download a remote file and create a link with a custom TTL.
                evt2 = FakeEvent(sender_id=42, raw_text=".link https://example.com/remote.iso --ttl 2h", chat_id=42)
                aria2_download = AsyncMock(return_value=downloaded)
                before = time.time()
                with (
                    patch("bot.handlers.resolve_http_source", side_effect=LinkSource),
                    patch("bot.handlers.download_via_aria2", aria2_download),
                ):
                    await dispatch_message(evt2, ctx)
                    await asyncio.sleep(0.1)
                after = time.time()

                self.assertTrue(any("https://dl.example.com/" in e and "/remote.iso" in e for e in evt2.edits))
                self.assertEqual(aria2_download.await_args.kwargs["uri"], "https://example.com/remote.iso")
                self.assertTrue(downloaded.exists())
                entry = next(link for link in store.list_active(limit=5) if link.filename == downloaded.name)
                self.assertGreaterEqual(entry.expires_at, before + 7200)
                self.assertLessEqual(entry.expires_at, after + 7200)
            finally:
                await queue.stop()


if __name__ == "__main__":
    unittest.main()
