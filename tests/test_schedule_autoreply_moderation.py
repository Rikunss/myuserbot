"""Tests for scheduled messages, snips/filters, and basic group moderation."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bot.autoreply import get_snip
from bot.config import Config
from bot.handlers import AppContext, build_help_text, dispatch_message
from bot.moderation import get_warnings
from bot.scheduling import parse_duration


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


def user_entity(user_id: int = 555, name: str = "Target", username: str = "target"):
    return SimpleNamespace(id=user_id, first_name=name, username=username)


class ScheduleAutoreplyModerationTests(unittest.IsolatedAsyncioTestCase):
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
            get_entity=AsyncMock(return_value=user_entity()),
            edit_permissions=AsyncMock(),
            delete_messages=AsyncMock(),
        )
        self.ctx = AppContext(
            config=self.config, owner_id=42, self_id=42, started_at=time.monotonic(),
            stop_event=asyncio.Event(), client=self.client,
        )

    def log_texts(self, chat_id: int = -100777) -> list[str]:
        return [
            call.args[1] for call in self.ctx.client.send_message.await_args_list
            if call.args and call.args[0] == chat_id
        ]

    def test_parse_duration(self) -> None:
        self.assertEqual(parse_duration("90"), 90)
        self.assertEqual(parse_duration("30s"), 30)
        self.assertEqual(parse_duration("5m"), 300)
        self.assertEqual(parse_duration("2h"), 7200)
        self.assertEqual(parse_duration("1h30m"), 5400)
        self.assertEqual(parse_duration("1d"), 86400)
        for bad in ("", "0", "abc", "5x", "5m extra", "400d"):
            with self.assertRaises(ValueError):
                parse_duration(bad)

    async def test_schedule_text_reply_and_errors(self) -> None:
        message = FakeMessage(".schedule 5m Hello world")
        self.assertTrue(await dispatch_message(message, self.ctx))
        call = self.client.send_message.await_args
        self.assertEqual(call.args, (42, "Hello world"))
        self.assertEqual(call.kwargs["schedule"], timedelta(minutes=5))
        self.assertIn("scheduled", message.edits[-1].lower())

        self.client.send_message.reset_mock()
        reply_target = FakeMessage("Later text", chat_id=-100555)
        scheduled_reply = FakeMessage(
            ".schedule 1h30m", chat_id=-100555, message_id=5, reply_target=reply_target,
        )
        self.assertTrue(await dispatch_message(scheduled_reply, self.ctx))
        call = self.client.send_message.await_args
        self.assertEqual(call.args, (-100555, "Later text"))
        self.assertEqual(call.kwargs["schedule"], timedelta(seconds=5400))

        bad = FakeMessage(".schedule nope hello")
        self.assertTrue(await dispatch_message(bad, self.ctx))
        self.assertIn("Use `.schedule", bad.edits[-1])

    async def test_snips_add_trigger_file_list_and_remove(self) -> None:
        reply_target = FakeMessage("Hello from snip")
        add = FakeMessage(".addsnip hi", reply_target=reply_target)
        self.assertTrue(await dispatch_message(add, self.ctx))
        self.assertIn("Saved snip `$hi`", add.edits[-1])

        trigger = FakeMessage("say $hi now", chat_id=-100555)
        self.assertFalse(await dispatch_message(trigger, self.ctx))
        self.assertEqual(trigger.replies, ["Hello from snip"])

        listing = FakeMessage(".listsnip")
        self.assertTrue(await dispatch_message(listing, self.ctx))
        self.assertIn("`$hi`", listing.edits[-1])
        self.assertIn("Hello from snip", listing.edits[-1])

        note = self.config.download_dir / "note.txt"
        note.write_text("note", encoding="utf-8")
        add_file = FakeMessage(
            ".addsnip clip note.txt", reply_target=FakeMessage("Caption text"),
        )
        self.assertTrue(await dispatch_message(add_file, self.ctx))
        trigger_file = FakeMessage("send $clip", chat_id=-100555)
        self.assertFalse(await dispatch_message(trigger_file, self.ctx))
        self.assertEqual(trigger_file.replies, ["Caption text"])
        self.assertEqual(trigger_file.reply_kwargs["file"], note)

        missing_file = FakeMessage(".addsnip x missing.bin", reply_target=reply_target)
        self.assertTrue(await dispatch_message(missing_file, self.ctx))
        self.assertIn("was not found", missing_file.edits[-1])

        remove = FakeMessage(".remsnip hi")
        self.assertTrue(await dispatch_message(remove, self.ctx))
        self.assertIn("Removed snip `$hi`", remove.edits[-1])
        self.assertIsNone(get_snip(self.config.db_path, "hi"))
        after = FakeMessage("say $hi again", chat_id=-100555)
        self.assertFalse(await dispatch_message(after, self.ctx))
        self.assertEqual(after.replies, [])

        no_reply = FakeMessage(".addsnip lonely")
        self.assertTrue(await dispatch_message(no_reply, self.ctx))
        self.assertIn("Reply to a message", no_reply.edits[-1])

    async def test_filters_reply_only_in_their_chat_to_other_users(self) -> None:
        add = FakeMessage(
            ".addfilter welcome", chat_id=-100555, reply_target=FakeMessage("Welcome to the group!"),
        )
        self.assertTrue(await dispatch_message(add, self.ctx))
        self.assertIn("Saved filter `welcome`", add.edits[-1])

        other = SimpleNamespace(id=777, first_name="Other", username="other")
        incoming = FakeMessage("hello Welcome everyone", chat_id=-100555, sender_id=777, sender=other)
        self.assertFalse(await dispatch_message(incoming, self.ctx))
        self.assertEqual(incoming.replies, ["Welcome to the group!"])

        from_owner = FakeMessage("welcome", chat_id=-100555, sender_id=42)
        self.assertFalse(await dispatch_message(from_owner, self.ctx))
        self.assertEqual(from_owner.replies, [])

        other_chat = FakeMessage("welcome", chat_id=-100999, sender_id=777, sender=other)
        self.assertFalse(await dispatch_message(other_chat, self.ctx))
        self.assertEqual(other_chat.replies, [])

        command = FakeMessage(".welcome welcome", chat_id=-100555, sender_id=777, sender=other)
        self.assertFalse(await dispatch_message(command, self.ctx))
        self.assertEqual(command.replies, [])

        listing = FakeMessage(".listfilter", chat_id=-100555)
        await dispatch_message(listing, self.ctx)
        self.assertIn("`$welcome`", listing.edits[-1])
        self.assertIn("Welcome to the group!", listing.edits[-1])

        remove = FakeMessage(".remfilter welcome", chat_id=-100555)
        self.assertTrue(await dispatch_message(remove, self.ctx))
        self.assertIn("Removed filter `welcome`", remove.edits[-1])
        later = FakeMessage("welcome", chat_id=-100555, sender_id=777, sender=other)
        await dispatch_message(later, self.ctx)
        self.assertEqual(later.replies, [])

    async def test_purge_reply_range(self) -> None:
        first = FakeMessage("first", chat_id=-100555, message_id=10, sender_id=777)
        command = FakeMessage(
            ".purge", chat_id=-100555, message_id=15, sender_id=42, reply_target=first,
        )
        self.assertTrue(await dispatch_message(command, self.ctx))
        self.client.delete_messages.assert_awaited_once_with(-100555, [10, 11, 12, 13, 14])
        self.assertIn("Purged `5` messages", command.edits[-1])

        private = FakeMessage(".purge", chat_id=42, sender_id=42, reply_target=first)
        await dispatch_message(private, self.ctx)
        self.assertIn("Use this command in a group", private.edits[-1])

    async def test_ban_unban_kick_mute_unmute(self) -> None:
        expected = {
            "ban": {"view_messages": False},
            "unban": {"view_messages": True},
            "mute": {"send_messages": False},
            "unmute": {"send_messages": True},
        }
        for cmd, permissions in expected.items():
            self.client.edit_permissions.reset_mock()
            message = FakeMessage(f".{cmd} 555", chat_id=-100555, sender_id=42)
            self.assertTrue(await dispatch_message(message, self.ctx))
            self.client.edit_permissions.assert_awaited_once_with(-100555, 555, **permissions)
            self.assertIn("Target (@target) · ID 555", message.edits[-1])

        self.client.edit_permissions.reset_mock()
        kick = FakeMessage(".kick 555 spam", chat_id=-100555, sender_id=42)
        self.assertTrue(await dispatch_message(kick, self.ctx))
        self.assertEqual(
            [call.kwargs for call in self.client.edit_permissions.await_args_list],
            [{"view_messages": False}, {"view_messages": True}],
        )
        self.assertIn("kicked", kick.edits[-1])
        self.assertIn("Reason: spam", kick.edits[-1])

        self.client.edit_permissions = AsyncMock(side_effect=RuntimeError("not admin"))
        failed = FakeMessage(".ban 555", chat_id=-100555, sender_id=42)
        await dispatch_message(failed, self.ctx)
        self.assertIn("Could not ban", failed.edits[-1])
        self.assertIn("admin", failed.edits[-1])

    async def test_warnings_reach_limit_and_reset(self) -> None:
        first = FakeMessage(".warn 555 spam", chat_id=-100555, sender_id=42)
        self.assertTrue(await dispatch_message(first, self.ctx))
        self.assertIn("(1/3)", first.edits[-1])
        self.assertIn("spam", first.edits[-1])
        self.assertEqual(get_warnings(self.config.db_path, -100555, 555), 1)

        warns = FakeMessage(".warns 555", chat_id=-100555, sender_id=42)
        await dispatch_message(warns, self.ctx)
        self.assertIn("1/3", warns.edits[-1])

        await dispatch_message(FakeMessage(".warn 555", chat_id=-100555, sender_id=42), self.ctx)
        third = FakeMessage(".warn 555", chat_id=-100555, sender_id=42)
        await dispatch_message(third, self.ctx)
        self.assertIn("3/3", third.edits[-1])
        self.assertIn("was banned", third.edits[-1])
        self.client.edit_permissions.assert_awaited_with(-100555, 555, view_messages=False)
        self.assertEqual(get_warnings(self.config.db_path, -100555, 555), 0)

        await dispatch_message(FakeMessage(".warn 555", chat_id=-100555, sender_id=42), self.ctx)
        reset = FakeMessage(".resetwarns 555", chat_id=-100555, sender_id=42)
        await dispatch_message(reset, self.ctx)
        self.assertIn("Warnings reset", reset.edits[-1])
        self.assertEqual(get_warnings(self.config.db_path, -100555, 555), 0)

        replied = FakeMessage("bad", chat_id=-100555, sender_id=777, sender=user_entity(777, "Bad", "bad"))
        reply_warn = FakeMessage(
            ".warn rude", chat_id=-100555, sender_id=42, reply_target=replied,
        )
        await dispatch_message(reply_warn, self.ctx)
        self.assertEqual(get_warnings(self.config.db_path, -100555, 777), 1)
        self.assertIn("rude", reply_warn.edits[-1])

    async def test_blacklist_deletes_matching_group_messages_and_logs(self) -> None:
        self.ctx.log_chat_id = -100777
        self.client.send_message.reset_mock()
        add = FakeMessage(".addblacklist badword", chat_id=-100555, sender_id=42)
        self.assertTrue(await dispatch_message(add, self.ctx))
        self.assertIn("Added `badword`", add.edits[-1])

        other = SimpleNamespace(id=777, first_name="Other", username="other")
        bad = FakeMessage("this has BADWORD inside", chat_id=-100555, sender_id=777, sender=other)
        self.assertFalse(await dispatch_message(bad, self.ctx))
        self.assertTrue(bad.deleted)
        logs = self.log_texts()
        self.assertTrue(any("blacklist" in text and "Other (@other) · ID 777" in text for text in logs))

        owner_msg = FakeMessage("badword from owner", chat_id=-100555, sender_id=42)
        await dispatch_message(owner_msg, self.ctx)
        self.assertFalse(owner_msg.deleted)

        listing = FakeMessage(".listblacklist", chat_id=-100555)
        await dispatch_message(listing, self.ctx)
        self.assertIn("`badword`", listing.edits[-1])

        remove = FakeMessage(".remblacklist badword", chat_id=-100555)
        self.assertTrue(await dispatch_message(remove, self.ctx))
        self.assertIn("Removed `badword`", remove.edits[-1])
        clean = FakeMessage("badword after removal", chat_id=-100555, sender_id=777, sender=other)
        await dispatch_message(clean, self.ctx)
        self.assertFalse(clean.deleted)

        private = FakeMessage(".addblacklist word", chat_id=42, sender_id=42)
        await dispatch_message(private, self.ctx)
        self.assertIn("Use this command in a group", private.edits[-1])

    def test_help_lists_new_commands_and_stays_under_limit(self) -> None:
        text = build_help_text(".")
        for needle in (".schedule <time>", ".addsnip", ".addfilter", ".purge", ".warn|warns", ".addblacklist"):
            self.assertIn(needle, text)
        self.assertLess(len(text), 4096)


if __name__ == "__main__":
    unittest.main()
