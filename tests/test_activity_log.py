"""Tests for detailed activity logs and the .setlog command."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bot.activity_log import (
    DAY_NAMES,
    chat_label,
    format_activity,
    load_log_chat,
    log_activity,
    log_task_finished,
    log_task_queued,
    person_label,
    save_log_chat,
)
from bot.config import Config
from bot.handlers import AppContext, build_help_text, dispatch_message


class FakeMessage:
    def __init__(
        self, text: str, *, chat_id: int = 42, message_id: int = 1, sender_id: int = 42,
        sender=None, chat=None,
    ) -> None:
        self.raw_text = text
        self.chat_id = chat_id
        self.id = message_id
        self.sender_id = sender_id
        self.sender = sender
        self.chat = chat
        self.edits: list[str] = []
        self.replies: list[FakeMessage] = []

    async def edit(self, text: str, **_kwargs) -> None:
        self.edits.append(text)

    async def reply(self, text: str, **kwargs) -> FakeMessage:
        message = FakeMessage(
            text, chat_id=self.chat_id, message_id=self.id + len(self.replies) + 1,
            sender_id=self.sender_id, sender=self.sender, chat=self.chat,
        )
        self.replies.append(message)
        return message

    async def delete(self) -> None:
        self.deleted = True

    async def get_input_chat(self) -> int:
        return self.chat_id


class Chat:
    def __init__(self, title: str) -> None:
        self.title = title


class ActivityLogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.config = Config.load(environ={
            "API_ID": "123", "API_HASH": "test",
            "DOWNLOAD_DIR": str(root / "downloads"),
            "DATA_DIR": str(root / "data"),
            "MIN_FREE_GB": "0",
        })
        self.config.download_dir.mkdir(parents=True, exist_ok=True)
        self.config.data_dir.mkdir(parents=True, exist_ok=True)
        self.ctx = AppContext(
            config=self.config,
            owner_id=42,
            self_id=42,
            started_at=time.monotonic(),
            stop_event=asyncio.Event(),
            client=SimpleNamespace(send_message=AsyncMock()),
        )

    def test_log_chat_setting_persists(self) -> None:
        db_path = self.config.db_path
        self.assertIsNone(load_log_chat(db_path))
        save_log_chat(db_path, -100555)
        self.assertEqual(load_log_chat(db_path), -100555)
        save_log_chat(db_path, None)
        self.assertIsNone(load_log_chat(db_path))

    def test_format_activity_has_day_time_user_chat_and_status(self) -> None:
        ts = time.mktime((2026, 12, 17, 9, 30, 5, 0, 0, -1))
        day = DAY_NAMES[time.localtime(ts).tm_wday]
        user = {
            "label": person_label(
                SimpleNamespace(first_name="Budi", last_name="Santoso", username="budi"), 123,
            ),
            "role": "Owner",
        }
        chat = {"label": chat_label(Chat("Grup Log"), -100555)}
        text = format_activity(
            action="Perintah .yt",
            user=user,
            chat=chat,
            detail="Teks: `.yt https://example.com`",
            status="diterima",
            when=ts,
        )
        self.assertIn(f"Waktu: `{day}, 17-12-2026 09:30:05`", text)
        self.assertIn("Pengguna: `Budi Santoso (@budi) · ID 123`", text)
        self.assertIn("Peran: `Owner`", text)
        self.assertIn("Chat: `Grup Log · Grup · ID -100555`", text)
        self.assertIn("Aktivitas: `Perintah .yt`", text)
        self.assertIn("Detail: Teks: `.yt https://example.com`", text)
        self.assertIn("Status: `diterima`", text)

    async def test_setlog_enables_logging_in_current_chat(self) -> None:
        sender = SimpleNamespace(first_name="Budi", username="budi")
        msg = FakeMessage(
            ".setlog", chat_id=-100555, sender_id=42, sender=sender, chat=Chat("Grup Log"),
        )
        self.assertTrue(await dispatch_message(msg, self.ctx))
        self.assertEqual(self.ctx.log_chat_id, -100555)
        self.assertEqual(load_log_chat(self.config.db_path), -100555)
        self.assertIn("Activity log is now sent to this chat", msg.edits[-1])
        call = self.ctx.client.send_message.await_args
        self.assertEqual(call.args[0], -100555)
        log_text = call.args[1]
        self.assertIn("Log Aktivitas Userbot", log_text)
        self.assertIn("Budi (@budi) · ID 42", log_text)
        self.assertIn("Grup Log · Grup · ID -100555", log_text)
        self.assertIn("Log aktivitas diaktifkan", log_text)

    async def test_commands_tasks_and_denials_are_logged(self) -> None:
        self.ctx.log_chat_id = -100555
        owner = SimpleNamespace(first_name="Budi", username="budi")

        ping = FakeMessage(".ping", chat_id=777, sender_id=42, sender=owner)
        self.assertTrue(await dispatch_message(ping, self.ctx))
        call = self.ctx.client.send_message.await_args
        self.assertEqual(call.args[0], -100555)
        self.assertIn("Perintah .ping", call.args[1])
        self.assertIn("Status: `diterima`", call.args[1])
        self.assertIn("Chat: `Tanpa nama · ID 777`", call.args[1])

        self.ctx.client.send_message.reset_mock()
        status = FakeMessage(".setlog status", chat_id=-100555, sender_id=42, sender=owner)
        self.assertTrue(await dispatch_message(status, self.ctx))
        self.assertIn("-100555", status.edits[-1])

        self.ctx.client.send_message.reset_mock()
        denied = FakeMessage(
            ".yt https://example.com", chat_id=99, sender_id=7,
            sender=SimpleNamespace(first_name="Asing", username="asing"),
        )
        self.assertFalse(await dispatch_message(denied, self.ctx))
        text = self.ctx.client.send_message.await_args.args[1]
        self.assertIn("Perintah .yt", text)
        self.assertIn("Asing (@asing) · ID 7", text)
        self.assertIn("Status: `ditolak`", text)

        self.ctx.client.send_message.reset_mock()
        task = SimpleNamespace(
            id="ab12", kind="yt", source="https://example.com/v", status="completed", error=None,
        )
        event = FakeMessage("", chat_id=42, sender_id=42, sender=owner)
        await log_task_queued(self.ctx, event, task)
        queued = self.ctx.client.send_message.await_args.args[1]
        self.assertIn("Tugas ditambahkan ke antrean", queued)
        self.assertIn("ab12", queued)
        self.assertIn("https://example.com/v", queued)

        self.ctx.client.send_message.reset_mock()
        await log_task_finished(self.ctx, event, task, "Completed task `ab12`.")
        finished = self.ctx.client.send_message.await_args.args[1]
        self.assertIn("Tugas selesai", finished)
        self.assertIn("Completed task 'ab12'.", finished)

        self.ctx.client.send_message.reset_mock()
        task.status = "failed"
        task.error = "disk penuh"
        await log_task_finished(self.ctx, event, task, "Failed task `ab12`.")
        failed = self.ctx.client.send_message.await_args.args[1]
        self.assertIn("Tugas gagal", failed)
        self.assertIn("disk penuh", failed)

    async def test_activity_log_survives_cancelled_send(self) -> None:
        self.ctx.log_chat_id = -100555
        self.ctx.client = SimpleNamespace(
            send_message=AsyncMock(side_effect=asyncio.CancelledError()),
        )
        self.assertFalse(await log_activity(self.ctx, action="Bot berhenti", detail="Restart diminta."))

    async def test_setlog_off_stops_logging(self) -> None:
        owner = SimpleNamespace(first_name="Budi", username="budi")
        self.ctx.log_chat_id = -100555
        msg = FakeMessage(".setlog off", chat_id=-100555, sender_id=42, sender=owner)
        self.assertTrue(await dispatch_message(msg, self.ctx))
        self.assertIsNone(self.ctx.log_chat_id)
        self.assertIsNone(load_log_chat(self.config.db_path))
        self.assertIn("disabled", msg.edits[-1])
        self.ctx.client.send_message.reset_mock()
        ping = FakeMessage(".ping", chat_id=42, sender_id=42, sender=owner)
        await dispatch_message(ping, self.ctx)
        self.ctx.client.send_message.assert_not_awaited()

    async def test_setlog_keeps_setting_when_send_fails(self) -> None:
        self.ctx.client = SimpleNamespace(
            send_message=AsyncMock(side_effect=RuntimeError("no rights")),
        )
        msg = FakeMessage(
            ".setlog", chat_id=-100999, sender_id=42,
            sender=SimpleNamespace(first_name="Budi", username="budi"),
        )
        self.assertTrue(await dispatch_message(msg, self.ctx))
        self.assertIsNone(self.ctx.log_chat_id)
        self.assertIsNone(load_log_chat(self.config.db_path))
        self.assertIn("Could not send a message to this chat", msg.edits[-1])

    def test_help_lists_setlog(self) -> None:
        text = build_help_text(".")
        self.assertIn(".setlog [off|status]", text)
        self.assertLess(len(text), 4096)


if __name__ == "__main__":
    unittest.main()
