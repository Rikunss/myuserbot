"""Pengujian unit untuk Tahap 1: Fondasi (config, auth, storage, handlers)."""

from __future__ import annotations

import logging
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bot.auth import is_owner, resolve_owner_id
from bot.config import Config, ConfigError, setup_logging
from bot.handlers import AppContext, dispatch_message, parse_command
from bot.storage import format_bytes, get_storage_info


class FakeEvent:
    """Mock event Telethon untuk pengujian perintah userbot."""

    def __init__(self, sender_id: int, raw_text: str) -> None:
        self.sender_id = sender_id
        self.raw_text = raw_text
        self.edits: list[str] = []

    async def edit(self, text: str) -> None:
        self.edits.append(text)


class Stage1Tests(unittest.IsolatedAsyncioTestCase):
    def test_config_requires_api_credentials(self) -> None:
        with self.assertRaises(ConfigError):
            Config.load(environ={"API_ID": "", "API_HASH": "abc"})
        with self.assertRaises(ConfigError):
            Config.load(environ={"API_ID": "12345", "API_HASH": ""})

    def test_config_defaults_and_overrides(self) -> None:
        cfg = Config.load(
            environ={
                "API_ID": "999",
                "API_HASH": "secret_hash_value",
                "CMD_PREFIX": "!",
                "MAX_CONCURRENT": "3",
                "AUTO_DELETE": "false",
            }
        )
        self.assertEqual(cfg.api_id, 999)
        self.assertEqual(cfg.cmd_prefix, "!")
        self.assertEqual(cfg.max_concurrent, 3)
        self.assertFalse(cfg.auto_delete)
        self.assertEqual(cfg.upload_limit_mb, 2000)
        self.assertEqual(cfg.http_port, 8080)
        self.assertIsNone(cfg.owner_id)
        self.assertIsNone(cfg.ytdlp_cookies_file)

        with_cookies = Config.load(
            environ={
                "API_ID": "999",
                "API_HASH": "secret_hash_value",
                "YTDLP_COOKIES_FILE": " ~/.userbot/youtube-cookies.txt ",
            }
        )
        self.assertEqual(with_cookies.ytdlp_cookies_file, Path.home() / ".userbot" / "youtube-cookies.txt")

    def test_active_ytdlp_cookies_file_prefers_saved_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            fallback_file = data_dir / "fallback.txt"
            cfg = Config.load(
                environ={
                    "API_ID": "999",
                    "API_HASH": "secret_hash_value",
                    "DATA_DIR": str(data_dir),
                    "YTDLP_COOKIES_FILE": str(fallback_file),
                }
            )
            managed_file = data_dir / "youtube-cookies.txt"
            self.assertEqual(cfg.managed_youtube_cookies_file, managed_file)
            self.assertEqual(cfg.active_ytdlp_cookies_file, fallback_file)

            managed_file.touch()
            self.assertEqual(cfg.active_ytdlp_cookies_file, managed_file)

    def test_owner_filter(self) -> None:
        owner = resolve_owner_id(None, 111222)
        self.assertEqual(owner, 111222)
        self.assertTrue(is_owner(111222, owner))
        self.assertFalse(is_owner(999888, owner))
        self.assertFalse(is_owner(None, owner))
        self.assertEqual(resolve_owner_id(555, 111222), 555)

    def test_parse_command(self) -> None:
        self.assertEqual(parse_command(".ping", "."), ("ping", ""))
        self.assertEqual(parse_command("  .yt https://youtu.be/abc 720 ", "."), ("yt", "https://youtu.be/abc 720"))
        self.assertIsNone(parse_command("halo dunia", "."))
        self.assertIsNone(parse_command(".", "."))

    def test_storage_info_and_log_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            info = get_storage_info(tmp_path / "nonexistent_subdir")
            self.assertIsNotNone(info)
            assert info is not None
            self.assertGreater(info.total, 0)
            self.assertEqual(format_bytes(1024), "1.00 KB")

            logger = setup_logging(tmp_path, level="INFO", secrets_to_redact=["supersecret_hash"])
            logger.info("Mencoba koneksi dengan hash supersecret_hash ke Telegram")
            for handler in list(logger.handlers):
                handler.flush()
                handler.close()
                logger.removeHandler(handler)
            log_text = (tmp_path / "userbot.log").read_text(encoding="utf-8")
            self.assertNotIn("supersecret_hash", log_text)
            self.assertIn("[REDACTED]", log_text)

    async def test_stage1_commands_owner_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = Config.load(
                environ={
                    "API_ID": "123",
                    "API_HASH": "hash_xyz",
                    "DATA_DIR": str(tmp_path / "data"),
                    "DOWNLOAD_DIR": str(tmp_path / "dl"),
                }
            )
            ctx = AppContext(config=cfg, owner_id=42, started_at=time.monotonic() - 10)

            # Pesan dari non-owner harus diabaikan tanpa edit
            non_owner_evt = FakeEvent(sender_id=99, raw_text=".ping")
            handled = await dispatch_message(non_owner_evt, ctx)
            self.assertFalse(handled)
            self.assertEqual(non_owner_evt.edits, [])

            # .help
            help_evt = FakeEvent(sender_id=42, raw_text=".help")
            self.assertTrue(await dispatch_message(help_evt, ctx))
            self.assertEqual(len(help_evt.edits), 1)
            self.assertIn(".ping", help_evt.edits[0])
            self.assertIn(".sys", help_evt.edits[0])

            # .ping
            ping_evt = FakeEvent(sender_id=42, raw_text=".ping")
            self.assertTrue(await dispatch_message(ping_evt, ctx))
            self.assertEqual(len(ping_evt.edits), 2)
            self.assertIn("Pong!", ping_evt.edits[-1])

            # .sys
            sys_evt = FakeEvent(sender_id=42, raw_text=".sys")
            self.assertTrue(await dispatch_message(sys_evt, ctx))
            self.assertEqual(len(sys_evt.edits), 1)
            self.assertIn("Status Sistem", sys_evt.edits[0])
            self.assertIn("Storage:", sys_evt.edits[0])
            self.assertIn("CPU:", sys_evt.edits[0])
            self.assertIn("Layanan:", sys_evt.edits[0])


if __name__ == "__main__":
    unittest.main()
