"""Tests for the extra Ultroid-style features."""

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
from bot.extras import (
    get_afk,
    get_antispam,
    get_autodelete,
    get_greeting,
    get_note,
    handle_chat_action,
    schedule_autodelete,
)
from bot.handlers import AppContext, build_help_text, dispatch_message
from bot.media_tools import build_ffmpeg_args
from bot.moderation import get_warnings
from bot.queue import TaskQueue


class FakeMessage:
    def __init__(
        self, text: str, *, chat_id: int = 42, message_id: int = 1, sender_id: int = 42,
        sender=None, chat=None, reply_target=None, fwd_from=None,
    ) -> None:
        self.raw_text = text
        self.chat_id = chat_id
        self.id = message_id
        self.sender_id = sender_id
        self.sender = sender
        self.chat = chat
        self.fwd_from = fwd_from
        self.edits: list[str] = []
        self.replies: list[str] = []
        self.reply_kwargs: dict = {}
        self.deleted = False
        self._reply_target = reply_target
        self.mentioned = False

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


def user_entity(user_id: int = 555, name: str = "Target", username: str = "target", **extra):
    values = {"id": user_id, "first_name": name, "username": username, "bot": False}
    values.update(extra)
    return SimpleNamespace(**values)


class ExtraFeatureTests(unittest.IsolatedAsyncioTestCase):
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
            get_permissions=AsyncMock(return_value=SimpleNamespace(is_admin=False, is_creator=False)),
            edit_admin=AsyncMock(),
            pin_message=AsyncMock(),
            unpin_message=AsyncMock(),
            get_participants=AsyncMock(return_value=[]),
        )
        self.ctx = AppContext(
            config=self.config, owner_id=42, self_id=42, started_at=time.monotonic(),
            stop_event=asyncio.Event(), client=self.client,
        )

    async def test_afk_replies_in_private_and_clears_when_owner_posts(self) -> None:
        command = FakeMessage(".afk lunch")
        self.assertTrue(await dispatch_message(command, self.ctx))
        self.assertIsNotNone(get_afk(self.config.db_path, 42))
        self.assertIn("AFK enabled", command.edits[-1])

        stranger = user_entity(777, "Other", "other")
        incoming = FakeMessage("hello", chat_id=777, sender_id=777, sender=stranger)
        await dispatch_message(incoming, self.ctx)
        self.assertEqual(len(incoming.replies), 1)
        self.assertIn("AFK", incoming.replies[0])
        self.assertIn("lunch", incoming.replies[0])

        again = FakeMessage("still there?", chat_id=777, sender_id=777, sender=stranger)
        await dispatch_message(again, self.ctx)
        self.assertEqual(again.replies, [])

        status = FakeMessage(".afk status")
        await dispatch_message(status, self.ctx)
        self.assertIn("AFK is on", status.edits[-1])

        back = FakeMessage("I am back", chat_id=42, sender_id=42)
        await dispatch_message(back, self.ctx)
        self.assertIsNone(get_afk(self.config.db_path, 42))
        self.assertIsNone(get_afk(self.config.db_path, 42))

    async def test_welcome_and_goodbye_messages(self) -> None:
        set_welcome = FakeMessage(".setwelcome Hi {mention}, welcome to {chat}! ({count})", chat_id=-100555)
        self.assertTrue(await dispatch_message(set_welcome, self.ctx))
        self.assertIn("Welcome message saved", set_welcome.edits[-1])
        settings = get_greeting(self.config.db_path, -100555)
        self.assertTrue(settings["welcome_enabled"])

        alex = user_entity(777, "Alex", "alex")
        action = SimpleNamespace(
            chat_id=-100555, chat=SimpleNamespace(title="My Group"),
            user_added=True, users=[alex],
        )
        self.assertTrue(await handle_chat_action(action, self.ctx))
        call = self.client.send_message.await_args
        self.assertEqual(call.args[0], -100555)
        self.assertIn("[Alex](tg://user?id=777)", call.args[1])
        self.assertIn("welcome to My Group! (1)", call.args[1])

        set_goodbye = FakeMessage(".setgoodbye Bye {name}", chat_id=-100555)
        await dispatch_message(set_goodbye, self.ctx)
        leave = SimpleNamespace(
            chat_id=-100555, chat=SimpleNamespace(title="My Group"),
            user_left=True, users=[alex],
        )
        self.client.send_message.reset_mock()
        self.assertTrue(await handle_chat_action(leave, self.ctx))
        self.assertEqual(self.client.send_message.await_args.args[1], "Bye Alex")

        off = FakeMessage(".welcome off", chat_id=-100555)
        await dispatch_message(off, self.ctx)
        again = SimpleNamespace(
            chat_id=-100555, chat=SimpleNamespace(title="My Group"),
            user_added=True, users=[alex],
        )
        self.client.send_message.reset_mock()
        self.assertFalse(await handle_chat_action(again, self.ctx))
        self.client.send_message.assert_not_awaited()

        private = FakeMessage(".welcome on", chat_id=42)
        await dispatch_message(private, self.ctx)
        self.assertIn("Use this command in a group", private.edits[-1])

    async def test_antispam_deletes_links_and_flood_then_bans(self) -> None:
        enable = FakeMessage(".antilink on", chat_id=-100555)
        self.assertTrue(await dispatch_message(enable, self.ctx))
        self.assertIn("antilink", enable.edits[-1].lower())
        self.assertTrue(get_antispam(self.config.db_path, -100555)["antilink"])

        other = user_entity(777, "Other", "other")
        link = FakeMessage("see https://example.test/x", chat_id=-100555, sender_id=777, sender=other)
        await dispatch_message(link, self.ctx)
        self.assertTrue(link.deleted)
        self.assertEqual(get_warnings(self.config.db_path, -100555, 777), 1)

        admin = user_entity(888, "Admin", "admin")
        self.client.get_permissions = AsyncMock(return_value=SimpleNamespace(is_admin=True, is_creator=False))
        allowed = FakeMessage("https://example.test/y", chat_id=-100555, sender_id=888, sender=admin)
        await dispatch_message(allowed, self.ctx)
        self.assertFalse(allowed.deleted)
        self.assertEqual(get_warnings(self.config.db_path, -100555, 888), 0)
        self.client.get_permissions = AsyncMock(return_value=SimpleNamespace(is_admin=False, is_creator=False))

        flood_cmd = FakeMessage(".antiflood 2 60", chat_id=-100555)
        await dispatch_message(flood_cmd, self.ctx)
        self.assertIn("antiflood", flood_cmd.edits[-1].lower())
        self.assertEqual(get_antispam(self.config.db_path, -100555)["flood_limit"], 2)

        for number in range(5):
            message = FakeMessage(f"spam {number}", chat_id=-100555, sender_id=777, sender=other)
            await dispatch_message(message, self.ctx)
            if number < 2:
                self.assertFalse(message.deleted)
        self.client.edit_permissions.assert_awaited_with(-100555, 777, view_messages=False)

        status = FakeMessage(".antispam", chat_id=-100555)
        await dispatch_message(status, self.ctx)
        self.assertIn("Anti-link: `on`", status.edits[-1])

        proxy = FakeMessage(".antilink on", chat_id=42)
        await dispatch_message(proxy, self.ctx)
        self.assertIn("Use this command in a group", proxy.edits[-1])

    async def test_notes_save_get_list_trigger_and_clear(self) -> None:
        save = FakeMessage(".save rules Be nice and read the rules")
        self.assertTrue(await dispatch_message(save, self.ctx))
        self.assertIn("Saved note `#rules`", save.edits[-1])
        self.assertEqual(get_note(self.config.db_path, 42, "rules"), "Be nice and read the rules")

        get = FakeMessage(".get rules")
        await dispatch_message(get, self.ctx)
        self.assertEqual(get.edits[-1], "Be nice and read the rules")

        reply_save = FakeMessage(".save quote", reply_target=FakeMessage("Quoted text"))
        await dispatch_message(reply_save, self.ctx)
        self.assertIn("Saved note `#quote`", reply_save.edits[-1])

        listing = FakeMessage(".notes")
        await dispatch_message(listing, self.ctx)
        self.assertIn("`#rules`", listing.edits[-1])
        self.assertIn("`#quote`", listing.edits[-1])

        other = user_entity(777, "Other", "other")
        trigger = FakeMessage("please check #rules now", chat_id=42, sender_id=777, sender=other)
        await dispatch_message(trigger, self.ctx)
        self.assertEqual(trigger.replies, ["Be nice and read the rules"])

        clear = FakeMessage(".clear rules")
        await dispatch_message(clear, self.ctx)
        self.assertIn("Removed note `#rules`", clear.edits[-1])
        after = FakeMessage("check #rules again", chat_id=42, sender_id=777, sender=other)
        await dispatch_message(after, self.ctx)
        self.assertEqual(after.replies, [])

    async def test_group_info_and_admin_actions(self) -> None:
        target = FakeMessage("hello", chat_id=-100555, message_id=33, sender_id=555, sender=user_entity())
        id_cmd = FakeMessage(".id", chat_id=-100555, reply_target=target)
        await dispatch_message(id_cmd, self.ctx)
        self.assertIn("Chat ID: `-100555`", id_cmd.edits[-1])
        self.assertIn("Replied user ID: `555`", id_cmd.edits[-1])

        whois = FakeMessage(".whois 555", chat_id=-100555)
        await dispatch_message(whois, self.ctx)
        self.assertIn("@target", whois.edits[-1])
        self.assertIn("`555`", whois.edits[-1])
        self.assertIn("member", whois.edits[-1])

        admin_user = user_entity(999, "Boss", "boss", admin_rights=object())
        self.client.get_participants = AsyncMock(return_value=[admin_user])
        admins = FakeMessage(".adminlist", chat_id=-100555)
        await dispatch_message(admins, self.ctx)
        self.assertIn("Boss (@boss)", admins.edits[-1])

        promote = FakeMessage(".promote 555", chat_id=-100555)
        await dispatch_message(promote, self.ctx)
        self.client.edit_admin.assert_awaited_with(-100555, 555, is_admin=True)
        self.assertIn("promoted", promote.edits[-1])

        demote = FakeMessage(".demote 555", chat_id=-100555)
        await dispatch_message(demote, self.ctx)
        self.client.edit_admin.assert_awaited_with(-100555, 555, is_admin=False)
        self.assertIn("demoted", demote.edits[-1])

        pin = FakeMessage(".pin", chat_id=-100555, reply_target=target)
        await dispatch_message(pin, self.ctx)
        self.client.pin_message.assert_awaited_with(-100555, 33)
        unpin = FakeMessage(".unpin", chat_id=-100555, reply_target=target)
        await dispatch_message(unpin, self.ctx)
        self.client.unpin_message.assert_awaited_with(-100555, 33)

        lock = FakeMessage(".lock", chat_id=-100555)
        await dispatch_message(lock, self.ctx)
        self.client.edit_permissions.assert_awaited_with(-100555, None, send_messages=False)
        unlock = FakeMessage(".unlock", chat_id=-100555)
        await dispatch_message(unlock, self.ctx)
        self.client.edit_permissions.assert_awaited_with(-100555, None, send_messages=True)

        private = FakeMessage(".lock", chat_id=42)
        await dispatch_message(private, self.ctx)
        self.assertIn("Use this command in a group", private.edits[-1])

    async def test_reminders_send_and_validate_limits(self) -> None:
        with patch("bot.extras.asyncio.sleep", AsyncMock()):
            remind = FakeMessage(".remind 1m Check the server")
            self.assertTrue(await dispatch_message(remind, self.ctx))
            self.assertIn("Reminder set", remind.edits[-1])
            tasks = list(self.ctx.reminders.values())
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        call = self.client.send_message.await_args
        self.assertEqual(call.args[0], 42)
        self.assertIn("Check the server", call.args[1])
        self.assertIn("[Owner](tg://user?id=42)", call.args[1])
        self.assertEqual(call.kwargs.get("reply_to"), 1)

        too_long = FakeMessage(".remind 31d Too far")
        await dispatch_message(too_long, self.ctx)
        self.assertIn("30 days", too_long.edits[-1])

        bad = FakeMessage(".remind soon nope")
        await dispatch_message(bad, self.ctx)
        self.assertIn("remind <time>", bad.edits[-1])

        replied = FakeMessage(".remind 2h", reply_target=FakeMessage("Check logs"))
        with patch("bot.extras.asyncio.sleep", AsyncMock()):
            await dispatch_message(replied, self.ctx)
            tasks = list(self.ctx.reminders.values())
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        self.assertTrue(any("Check logs" in call.args[1] for call in self.client.send_message.await_args_list))

    async def test_extra_ffmpeg_tools_queue_and_validate(self) -> None:
        source = self.config.download_dir / "clip.mp4"
        source.write_bytes(b"video")
        queue = TaskQueue(self.config.db_path, self.config.temp_dir, max_concurrent=1)
        await queue.start()
        self.addAsyncCleanup(queue.stop)
        ctx = AppContext(
            config=self.config, owner_id=42, self_id=42, started_at=time.monotonic(),
            stop_event=asyncio.Event(), client=self.client, queue=queue,
        )

        trim_args = build_ffmpeg_args("ffmpeg", source, source.with_suffix(".trim.mp4"), "trim", options={"start": 1, "end": 5})
        self.assertIn("1.000", trim_args)
        self.assertIn("5.000", trim_args)
        self.assertIn("libx264", trim_args)
        shot_args = build_ffmpeg_args("ffmpeg", source, source.with_suffix(".jpg"), "screenshot", options={"seek": 2})
        self.assertIn("-frames:v", shot_args)
        self.assertNotIn("-progress", shot_args)
        resize_args = build_ffmpeg_args("ffmpeg", source, source.with_suffix(".mp4"), "resize", options={"width": 640, "height": 360})
        self.assertIn("scale=640:360:force_original_aspect_ratio=decrease", resize_args)
        audio_args = build_ffmpeg_args("ffmpeg", source, source.with_suffix(".mp3"), "toaudio")
        self.assertIn("libmp3lame", audio_args)
        video_args = build_ffmpeg_args("ffmpeg", source, source.with_suffix(".mp4"), "tovideo")
        self.assertIn("yuv420p", video_args)

        async def fake_run(src, target, **_kwargs):
            target.write_bytes(b"output")
            return target

        with (
            patch("bot.media_tools.shutil.which", return_value="/usr/bin/ffmpeg"),
            patch("bot.media_tools.probe_video", AsyncMock(return_value=SimpleNamespace(duration=10))),
            patch("bot.media_tools.run_ffmpeg", AsyncMock(side_effect=fake_run)),
        ):
            for command, args, expected in (
                ("trim", "clip.mp4 1 5", "clip.trim.mp4"),
                ("screenshot", "clip.mp4 2", "clip.screenshot.jpg"),
                ("resize", "clip.mp4 640x360", "clip.resized.mp4"),
                ("toaudio", "clip.mp4", "clip.mp3"),
                ("tovideo", "clip.mp4", "clip.converted.mp4"),
            ):
                event = FakeMessage(f".{command} {args}", chat_id=42)
                self.assertTrue(await dispatch_message(event, ctx))
                await asyncio.wait_for(queue._queue.join(), timeout=5)
                self.assertTrue(
                    any(f"Queued {command}" in text for text in event.edits),
                    f"{command} did not queue: {event.edits}",
                )
                self.assertTrue((self.config.download_dir / expected).is_file(), expected)

            bad = FakeMessage(".resize clip.mp4 0x0", chat_id=42)
            await dispatch_message(bad, ctx)
            self.assertIn("width and height", bad.edits[-1])
            bad_trim = FakeMessage(".trim clip.mp4 5 1", chat_id=42)
            await dispatch_message(bad_trim, ctx)
            self.assertIn("end time must be greater", bad_trim.edits[-1])

    async def test_autodelete_setting_and_scheduled_delete(self) -> None:
        set_cmd = FakeMessage(".autodelete 5")
        self.assertTrue(await dispatch_message(set_cmd, self.ctx))
        self.assertIn("after `5` seconds", set_cmd.edits[-1])
        self.assertEqual(get_autodelete(self.config.db_path, 42), 5)

        with patch("bot.extras.asyncio.sleep", AsyncMock()):
            ping = FakeMessage(".ping", chat_id=42)
            await dispatch_message(ping, self.ctx)
            tasks = list(self.ctx.autodelete_tasks)
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        self.assertTrue(ping.deleted)

        off = FakeMessage(".autodelete off")
        await dispatch_message(off, self.ctx)
        self.assertEqual(get_autodelete(self.config.db_path, 42), 0)
        status = FakeMessage(".autodelete status")
        await dispatch_message(status, self.ctx)
        self.assertIn("`off`", status.edits[-1])

        bad = FakeMessage(".autodelete 999")
        await dispatch_message(bad, self.ctx)
        self.assertIn("1-300", bad.edits[-1])

        message = FakeMessage("edit", chat_id=42)
        schedule_autodelete(message, self.ctx)
        self.assertFalse(message.deleted)

    def test_help_lists_extra_commands_under_limit(self) -> None:
        text = build_help_text(".")
        for needle in (".afk", ".setwelcome", ".antilink", ".antiflood", ".remind", ".autodelete", ".trim", ".adminlist", ".save"):
            self.assertIn(needle, text)
        self.assertLess(len(text), 4096)


if __name__ == "__main__":
    unittest.main()
