"""Tests for PM Permit commands, warnings, companion-bot buttons, and logs."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bot.config import Config
from bot.handlers import AppContext, build_help_text, dispatch_message
from bot.pm_permit import (
    approve_user,
    handle_pm_button,
    is_approved,
    is_blocked,
    list_approved,
    load_pm_enabled,
)


class FakeMessage:
    def __init__(
        self, text: str, *, chat_id: int = 42, message_id: int = 1, sender_id: int = 42,
        sender=None, chat=None, reply_target=None,
    ) -> None:
        self.raw_text = text
        self.chat_id = chat_id
        self.id = message_id
        self.sender_id = sender_id
        self.sender = sender
        self.chat = chat
        self.edits: list[str] = []
        self.replies: list[str] = []
        self.reply_kwargs: dict = {}
        self.deleted = False
        self._reply_target = reply_target

    async def edit(self, text: str, **_kwargs) -> None:
        self.edits.append(text)

    async def reply(self, text: str, **kwargs):
        self.replies.append(text)
        self.reply_kwargs = kwargs
        return FakeMessage("", chat_id=self.chat_id, message_id=self.id + 1, sender_id=self.sender_id)

    async def delete(self) -> None:
        self.deleted = True

    async def get_input_chat(self) -> int:
        return self.chat_id

    async def get_reply_message(self):
        return self._reply_target


class CallbackFake:
    def __init__(self, data: bytes, sender_id: int = 42) -> None:
        self.data = data
        self.sender_id = sender_id
        self.answers: list[str] = []
        self.edits: list[str] = []

    async def answer(self, text: str | None = None, alert: bool = False) -> None:
        self.answers.append(text or "")

    async def edit(self, text: str, **_kwargs) -> None:
        self.edits.append(text)


def stranger(user_id: int = 555):
    return SimpleNamespace(id=user_id, first_name="Asing", username="asing")


class PmPermitTests(unittest.IsolatedAsyncioTestCase):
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
        self.client = SimpleNamespace(
            send_message=AsyncMock(),
            get_entity=AsyncMock(return_value=stranger()),
        )
        self.ctx = AppContext(
            config=self.config, owner_id=42, self_id=42, started_at=time.monotonic(),
            stop_event=asyncio.Event(), client=self.client,
        )

    def pm_event(self, user_id: int = 555, text: str = "hello") -> FakeMessage:
        person = stranger(user_id)
        return FakeMessage(
            text, chat_id=user_id, sender_id=user_id, sender=person, chat=person,
        )

    def log_texts(self, chat_id: int = -100777) -> list[str]:
        return [
            call.args[1] for call in self.ctx.client.send_message.await_args_list
            if call.args and call.args[0] == chat_id
        ]

    async def test_pmpermit_toggle_and_persistence(self) -> None:
        on = FakeMessage(".pmpermit on")
        self.assertTrue(await dispatch_message(on, self.ctx))
        self.assertTrue(self.ctx.pm_permit_enabled)
        self.assertTrue(load_pm_enabled(self.config.db_path))
        self.assertIn("enabled", on.edits[-1])
        status = FakeMessage(".pmpermit")
        await dispatch_message(status, self.ctx)
        self.assertIn("PM Permit is enabled", status.edits[-1])
        off = FakeMessage(".pmpermit off")
        await dispatch_message(off, self.ctx)
        self.assertFalse(self.ctx.pm_permit_enabled)
        self.assertFalse(load_pm_enabled(self.config.db_path))
        self.assertIn("disabled", off.edits[-1])

    async def test_unknown_pm_warns_user_and_prompts_owner_with_buttons(self) -> None:
        self.ctx.log_chat_id = -100777
        self.ctx.pm_permit_enabled = True
        self.ctx.magnet_menu_bot = SimpleNamespace(send_message=AsyncMock())
        self.client.send_message.reset_mock()
        pm = self.pm_event(555)
        with patch("bot.pm_permit._prompt_buttons", return_value=["BTN"]):
            self.assertFalse(await dispatch_message(pm, self.ctx))
        self.assertIn("PM Permit", pm.replies[0])
        call = self.ctx.magnet_menu_bot.send_message.await_args
        self.assertEqual(call.args[0], self.ctx.owner_id)
        self.assertIn("Asing (@asing) · ID 555", call.args[1])
        self.assertEqual(call.kwargs["buttons"], ["BTN"])
        logs = self.log_texts()
        self.assertTrue(any("belum disetujui" in text and "Asing (@asing) · ID 555" in text for text in logs))
        self.assertTrue(any("companion bot" in text for text in logs))

        self.ctx.magnet_menu_bot.send_message.reset_mock()
        again = self.pm_event(555)
        with patch("bot.pm_permit._prompt_buttons", return_value=["BTN"]):
            self.assertFalse(await dispatch_message(again, self.ctx))
        self.assertEqual(again.replies, [])
        self.ctx.magnet_menu_bot.send_message.assert_not_awaited()

    async def test_unknown_pm_falls_back_when_companion_bot_is_unavailable(self) -> None:
        self.ctx.pm_permit_enabled = True
        self.ctx.magnet_menu_bot = None
        self.client.send_message.reset_mock()
        pm = self.pm_event(556)
        self.assertFalse(await dispatch_message(pm, self.ctx))
        self.assertIn("PM Permit", pm.replies[0])
        calls = self.ctx.client.send_message.await_args_list
        self.assertTrue(any(
            call.args[0] == self.ctx.owner_id and "approve 556" in call.args[1] for call in calls
        ))

    async def test_approved_user_message_is_not_warned(self) -> None:
        approve_user(self.config.db_path, 555, "Asing (@asing) · ID 555")
        self.ctx.pm_permit_enabled = True
        self.ctx.log_chat_id = -100777
        self.client.send_message.reset_mock()
        pm = self.pm_event(555)
        self.assertFalse(await dispatch_message(pm, self.ctx))
        self.assertEqual(pm.replies, [])
        self.client.send_message.assert_not_awaited()

    async def test_companion_bot_buttons_approve_and_block(self) -> None:
        self.ctx.log_chat_id = -100777
        self.client.send_message.reset_mock()
        approve_call = CallbackFake(b"pmpermit:approve:555", sender_id=42)
        await handle_pm_button(approve_call, self.ctx)
        self.assertTrue(is_approved(self.config.db_path, 555))
        self.assertIn("Approved", approve_call.answers[-1])
        self.assertIn("Approved", approve_call.edits[-1])
        logs = self.log_texts()
        self.assertTrue(any("disetujui lewat tombol" in text and "Asing (@asing) · ID 555" in text for text in logs))

        denied = CallbackFake(b"pmpermit:approve:777", sender_id=999)
        await handle_pm_button(denied, self.ctx)
        self.assertFalse(is_approved(self.config.db_path, 777))
        self.assertIn("Only the userbot owner", denied.answers[-1])

        self.ctx.client = AsyncMock()
        self.ctx.client.send_message = AsyncMock()
        self.ctx.client.get_entity = AsyncMock(return_value=stranger())
        self.ctx.log_chat_id = -100777
        block_call = CallbackFake(b"pmpermit:block:555", sender_id=42)
        await handle_pm_button(block_call, self.ctx)
        self.assertTrue(is_blocked(self.config.db_path, 555))
        self.assertFalse(is_approved(self.config.db_path, 555))
        self.assertIn("Blocked", block_call.edits[-1])
        logs = self.log_texts()
        self.assertTrue(any("diblokir lewat tombol" in text for text in logs))

    async def test_block_command_deletes_blocked_pm_and_unblock_restores(self) -> None:
        self.ctx.log_chat_id = -100777
        self.client.send_message.reset_mock()
        block = FakeMessage(".block 555")
        self.assertTrue(await dispatch_message(block, self.ctx))
        self.assertTrue(is_blocked(self.config.db_path, 555))
        self.assertIn("Blocked", block.edits[-1])
        self.assertIn("Asing (@asing) · ID 555", block.edits[-1])

        self.ctx.pm_permit_enabled = True
        self.client.send_message.reset_mock()
        pm = self.pm_event(555)
        self.assertFalse(await dispatch_message(pm, self.ctx))
        self.assertTrue(pm.deleted)
        self.assertTrue(any("diblokir" in text for text in self.log_texts()))

        unblock = FakeMessage(".unblock 555")
        self.assertTrue(await dispatch_message(unblock, self.ctx))
        self.assertFalse(is_blocked(self.config.db_path, 555))
        self.assertIn("Unblocked", unblock.edits[-1])

    async def test_approve_in_private_chat_and_listapproved(self) -> None:
        self.client.send_message.reset_mock()
        command = FakeMessage(".approve", chat_id=555, sender_id=42)
        self.assertTrue(await dispatch_message(command, self.ctx))
        self.assertTrue(is_approved(self.config.db_path, 555))
        self.assertTrue(command.deleted)
        self.assertTrue(any(
            call.args[0] == self.ctx.owner_id and "Approved" in call.args[1]
            for call in self.client.send_message.await_args_list
        ))

        listing = FakeMessage(".listapproved")
        self.assertTrue(await dispatch_message(listing, self.ctx))
        self.assertIn("Approved PM Users (1)", listing.edits[-1])
        self.assertIn("Asing (@asing) · ID 555", listing.edits[-1])
        rows = list_approved(self.config.db_path)
        self.assertEqual(rows[0]["id"], 555)

        disapprove = FakeMessage(".disapprove 555")
        self.assertTrue(await dispatch_message(disapprove, self.ctx))
        self.assertFalse(is_approved(self.config.db_path, 555))
        self.assertIn("Disapproved", disapprove.edits[-1])

    async def test_approve_by_reply_and_help_lists_pmpermit(self) -> None:
        reply_target = SimpleNamespace(sender_id=555, sender=stranger())
        command = FakeMessage(".approve", reply_target=reply_target)
        self.assertTrue(await dispatch_message(command, self.ctx))
        self.assertTrue(is_approved(self.config.db_path, 555))
        text = build_help_text(".")
        self.assertIn(".pmpermit [on|off]", text)
        self.assertLess(len(text), 4096)


if __name__ == "__main__":
    unittest.main()
