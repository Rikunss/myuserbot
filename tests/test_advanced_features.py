"""Tests for the advanced feature pack."""

from __future__ import annotations

import asyncio
import os
import re
import sys
import tempfile
import time
import unittest
import zipfile
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bot.automation import (
    get_autodl_watcher,
    handle_antidelete_cache,
    handle_message_deleted,
    is_antidelete_enabled,
    list_auto_forwards,
    run_pending_automation,
)
from bot.captcha import get_captcha, get_pending, handle_captcha_button, handle_captcha_join, run_captcha_expiry
from bot.config import Config
from bot.extras import (
    deliver_due_recurring,
    get_reminder,
    list_recurring,
    list_reminders,
    list_todos,
    resume_reminders,
)
from bot.handlers import AppContext, _upload_with_split, build_help_text, dispatch_message
from bot.inline_bot import INLINE_QUERY_PATTERN
from bot.maintenance import (
    apply_night_mode,
    autobackup_tick,
    get_autobackup,
    get_night_settings,
    get_speed_limit,
    health_tick,
    is_autocompress_enabled,
    storage_guard_tick,
)
from bot.media_tools import build_ffmpeg_args, compress_to_fit
from bot.rss import list_feeds, poll_rss_feeds
from bot.search import handle_find_query
from bot.settings import get_setting, set_setting


class FakeMessage:
    def __init__(
        self, text: str = "", *, chat_id: int = 42, message_id: int = 1, sender_id: int = 42,
        sender=None, chat=None, reply_target=None,
    ) -> None:
        self.raw_text = text
        self.chat_id = chat_id
        self.id = message_id
        self.sender_id = sender_id
        self.sender = sender
        self.chat = chat
        self._reply_target = reply_target
        self.message = self
        self.edits: list[str] = []
        self.replies: list[str] = []
        self.deleted = False
        self.mentioned = False
        self.date = None

    async def edit(self, text: str, **_kwargs) -> None:
        self.edits.append(text)

    async def reply(self, text: str, **_kwargs):
        self.replies.append(text)
        return FakeMessage("", chat_id=self.chat_id, message_id=self.id + 1, sender_id=self.sender_id)

    async def delete(self) -> None:
        self.deleted = True

    async def get_input_chat(self) -> int:
        return self.chat_id

    async def get_reply_message(self):
        return self._reply_target


class FakeAsyncIter:
    def __init__(self, items) -> None:
        self._items = iter(list(items))

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._items)
        except StopIteration:
            raise StopAsyncIteration


class FakeQueue:
    def __init__(self) -> None:
        self.paused = False
        self.pause_count = 0
        self.resume_count = 0
        self.statuses: list[str] = []
        self.tracked: list = []

    def pause(self) -> None:
        self.paused = True
        self.pause_count += 1

    def resume(self) -> None:
        self.paused = False
        self.resume_count += 1

    def get_active_tasks(self):
        return []

    def set_status(self, task, status) -> None:
        self.statuses.append(status)

    def track_partial_paths(self, task, paths) -> None:
        self.tracked.extend(paths)


def user_entity(user_id: int = 555, name: str = "Target", username: str = "target", **extra):
    values = {"id": user_id, "first_name": name, "username": username, "bot": False}
    values.update(extra)
    return SimpleNamespace(**values)


class AdvancedFeatureTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = Config.load(environ={
            "API_ID": "123", "API_HASH": "test",
            "DOWNLOAD_DIR": str(self.root / "downloads"),
            "DATA_DIR": str(self.root / "data"),
            "MIN_FREE_GB": "0",
            "BACKUP_PASSPHRASE": "secret",
        })
        self.config.download_dir.mkdir(parents=True, exist_ok=True)
        self.config.data_dir.mkdir(parents=True, exist_ok=True)

        def send_message_side_effect(*args, **kwargs):
            chat = args[0] if args and isinstance(args[0], int) else 42
            return FakeMessage("", chat_id=chat, message_id=900)

        self.client = SimpleNamespace(
            send_message=AsyncMock(side_effect=send_message_side_effect),
            forward_messages=AsyncMock(return_value=None),
            send_file=AsyncMock(return_value=SimpleNamespace(id=101)),
            download_media=AsyncMock(return_value=None),
            delete_messages=AsyncMock(),
            edit_permissions=AsyncMock(),
            get_permissions=AsyncMock(return_value=SimpleNamespace(is_admin=False, is_creator=False)),
            get_entity=AsyncMock(return_value=SimpleNamespace(id=42, title="Group", first_name="Owner", username="owner")),
            get_peer_id=AsyncMock(return_value=-100555),
            get_dialogs=AsyncMock(return_value=[]),
        )
        self.ctx = AppContext(
            config=self.config, owner_id=42, self_id=42, started_at=time.monotonic(),
            stop_event=asyncio.Event(), client=self.client,
        )

    async def _cancel_tasks(self, *contexts) -> None:
        tasks = []
        for ctx in contexts:
            tasks.extend(ctx.reminders.values())
            tasks.extend(ctx.automation_tasks)
            tasks.extend(ctx.background_tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def test_autoforward_copy_filter_media_and_remove(self) -> None:
        add = FakeMessage(".autoforward -100111 -100222 copy all", chat_id=-100222)
        self.assertTrue(await dispatch_message(add, self.ctx))
        self.assertIn("Auto-forward saved", add.edits[-1])
        rules = list_auto_forwards(self.config.db_path, -100111)
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["target_chat_id"], -100222)

        incoming = FakeMessage("hello from channel", chat_id=-100111, message_id=7, sender_id=999)
        await dispatch_message(incoming, self.ctx)
        await run_pending_automation(self.ctx)
        self.client.send_message.assert_awaited_with(-100222, "hello from channel")

        # Updating the same pair to a media filter skips text-only posts.
        update = FakeMessage(".autoforward -100111 -100222 copy media", chat_id=-100222)
        await dispatch_message(update, self.ctx)
        self.client.send_message.reset_mock()
        skipped = FakeMessage("only text", chat_id=-100111, message_id=8, sender_id=999)
        await dispatch_message(skipped, self.ctx)
        await run_pending_automation(self.ctx)
        self.client.send_message.assert_not_awaited()

        media = FakeMessage("", chat_id=-100111, message_id=9, sender_id=999)
        media.photo = object()
        await dispatch_message(media, self.ctx)
        await run_pending_automation(self.ctx)
        self.client.send_message.assert_awaited_once()
        self.assertEqual(self.client.send_message.await_args.args[0], -100222)
        self.assertIs(self.client.send_message.await_args.args[1], media.message)

        off = FakeMessage(".autoforward off -100111", chat_id=-100222)
        await dispatch_message(off, self.ctx)
        self.assertEqual(list_auto_forwards(self.config.db_path, -100111), [])
        listing = FakeMessage(".autoforward list", chat_id=-100222)
        await dispatch_message(listing, self.ctx)
        self.assertIn("No auto-forward rules", listing.edits[-1])

    async def test_antidelete_reports_text_and_rescues_media(self) -> None:
        enable = FakeMessage(".antidelete on", chat_id=-100555)
        await dispatch_message(enable, self.ctx)
        self.assertTrue(is_antidelete_enabled(self.config.db_path, -100555))

        alice = user_entity(777, "Alice", "alice")
        event = FakeMessage(
            "secret plan", chat_id=-100555, message_id=9, sender_id=777, sender=alice,
            chat=SimpleNamespace(title="Secret Group"),
        )
        await handle_antidelete_cache(event, self.ctx)
        sent = await handle_message_deleted(SimpleNamespace(deleted_ids=[9], chat_id=-100555), self.ctx)
        self.assertEqual(sent, 1)
        call = self.client.send_message.await_args
        self.assertEqual(call.args[0], 42)
        self.assertIn("secret plan", call.args[1])
        self.assertIn("Alice", call.args[1])
        self.assertIn("Secret Group", call.args[1])
        again = await handle_message_deleted(SimpleNamespace(deleted_ids=[9], chat_id=-100555), self.ctx)
        self.assertEqual(again, 0)

        self.client.download_media = AsyncMock(return_value=b"jpegdata")
        self.client.send_file = AsyncMock(return_value=SimpleNamespace(id=1))
        media_event = FakeMessage("photo caption", chat_id=-100555, message_id=10, sender_id=777, sender=alice)
        media_event.photo = object()
        await handle_antidelete_cache(media_event, self.ctx)
        rescued = await handle_message_deleted(SimpleNamespace(deleted_ids=[10], chat_id=-100555), self.ctx)
        self.assertEqual(rescued, 1)
        self.client.send_file.assert_awaited_once()
        file_call = self.client.send_file.await_args
        self.assertEqual(file_call.args[0], 42)
        self.assertIn("photo caption", file_call.kwargs["caption"])
        self.assertFalse(Path(file_call.args[1]).exists())

        off = FakeMessage(".antidelete off", chat_id=-100555)
        await dispatch_message(off, self.ctx)
        self.assertFalse(is_antidelete_enabled(self.config.db_path, -100555))

    async def test_find_and_export_messages(self) -> None:
        entity = SimpleNamespace(id=-100555, title="Archive Group", username=None)
        self.client.get_entity = AsyncMock(return_value=entity)
        messages = [
            FakeMessage("hello world budget", chat_id=-100555, message_id=7, sender_id=777, sender=user_entity(777, "Alice", "alice")),
            FakeMessage("second hello note", chat_id=-100555, message_id=8, sender_id=778, sender=user_entity(778, "Bob", "bob")),
            FakeMessage("third message", chat_id=-100555, message_id=9, sender_id=775, sender=user_entity(775, "Cara", "cara")),
        ]
        self.client.iter_messages = Mock(side_effect=lambda *_args, **_kwargs: FakeAsyncIter(messages))

        find = FakeMessage(".find hello --chat -100555 --limit 5")
        self.assertTrue(await dispatch_message(find, self.ctx))
        self.assertIn("hello world budget", find.edits[-1])
        self.assertIn("Archive Group", find.edits[-1])
        self.assertIn("t.me/c/555/7", find.edits[-1])

        export = FakeMessage(".export -100555 5")
        self.assertTrue(await dispatch_message(export, self.ctx))
        self.assertIn("Exported `3` messages", export.edits[-1])
        self.client.send_file.assert_awaited_once()
        file_call = self.client.send_file.await_args
        self.assertEqual(file_call.args[0], 42)
        zip_path = Path(file_call.args[1])
        self.assertTrue(zip_path.is_file())
        self.assertTrue(zip_path.name.startswith("export_"))
        with zipfile.ZipFile(zip_path) as archive:
            names = archive.namelist()
            self.assertIn("messages.json", names)
            self.assertIn("messages.html", names)
            self.assertIn("hello world budget", archive.read("messages.html").decode("utf-8"))

        query = SimpleNamespace(
            sender_id=42,
            builder=SimpleNamespace(article=Mock(return_value=object())),
            answer=AsyncMock(),
        )
        self.client.get_dialogs = AsyncMock(return_value=[SimpleNamespace(name="Archive Group", entity=entity)])
        await handle_find_query(query, self.ctx, "hello")
        query.answer.assert_awaited_once()
        self.assertEqual(len(query.answer.await_args.args[0]), 2)
        texts = [call.kwargs["text"] for call in query.builder.article.call_args_list]
        self.assertTrue(any("hello world budget" in text for text in texts))

    async def test_persistent_reminders_recurring_and_todo(self) -> None:
        never = asyncio.Event()

        async def wait_forever(_delay: float) -> None:
            await never.wait()

        try:
            with patch("bot.extras.asyncio.sleep", wait_forever):
                remind = FakeMessage(".remind 2h Keep this", chat_id=42, message_id=11)
                self.assertTrue(await dispatch_message(remind, self.ctx))
                self.assertIn("Reminder set", remind.edits[-1])
                rows = list_reminders(self.config.db_path, 42)
                self.assertEqual(len(rows), 1)
                reminder_id = rows[0]["id"]

                listing = FakeMessage(".remind list")
                await dispatch_message(listing, self.ctx)
                self.assertIn("Keep this", listing.edits[-1])
                self.assertIn(f"`{reminder_id}`", listing.edits[-1])

                before = get_reminder(self.config.db_path, reminder_id, 42)["due_at"]
                snooze = FakeMessage(f".remind snooze {reminder_id} 3h")
                await dispatch_message(snooze, self.ctx)
                self.assertIn("snoozed", snooze.edits[-1])
                after = get_reminder(self.config.db_path, reminder_id, 42)["due_at"]
                self.assertGreater(after, before)

                ctx2 = AppContext(
                    config=self.config, owner_id=42, self_id=42, started_at=time.monotonic(),
                    stop_event=asyncio.Event(), client=self.client,
                )
                resumed = await resume_reminders(ctx2)
                self.assertEqual(resumed, 1)
                self.assertIn(reminder_id, ctx2.reminders)
                self.assertFalse(ctx2.reminders[reminder_id].done())

                deleted = FakeMessage(f".remind del {reminder_id}")
                await dispatch_message(deleted, self.ctx)
                self.assertIn("deleted", deleted.edits[-1])
                self.assertEqual(list_reminders(self.config.db_path, 42), [])
                await self._cancel_tasks(ctx2)
        finally:
            never.set()
            await self._cancel_tasks(self.ctx)

        every = FakeMessage(".every 1m Ping group")
        self.assertTrue(await dispatch_message(every, self.ctx))
        self.assertIn("Recurring message set", every.edits[-1])
        recurring = list_recurring(self.config.db_path, 42)
        self.assertEqual(len(recurring), 1)
        recurring_id = recurring[0]["id"]
        every_list = FakeMessage(".every list")
        await dispatch_message(every_list, self.ctx)
        self.assertIn("Ping group", every_list.edits[-1])

        self.client.send_message.reset_mock()
        sent = await deliver_due_recurring(self.ctx, now=time.time() + 120)
        self.assertEqual(sent, 1)
        self.client.send_message.assert_awaited_with(42, "Ping group")
        self.client.send_message.reset_mock()
        self.assertEqual(await deliver_due_recurring(self.ctx, now=time.time()), 0)
        self.client.send_message.assert_not_awaited()
        remove = FakeMessage(f".every del {recurring_id}")
        await dispatch_message(remove, self.ctx)
        self.assertIn("deleted", remove.edits[-1])
        self.assertEqual(list_recurring(self.config.db_path, 42), [])

        add = FakeMessage(".todo add Buy milk")
        await dispatch_message(add, self.ctx)
        self.assertIn("To-do added", add.edits[-1])
        todo_id = list_todos(self.config.db_path, 42)[0]["id"]
        todo_list = FakeMessage(".todo list")
        await dispatch_message(todo_list, self.ctx)
        self.assertIn("Buy milk", todo_list.edits[-1])
        done = FakeMessage(f".todo done {todo_id}")
        await dispatch_message(done, self.ctx)
        self.assertEqual(list_todos(self.config.db_path, 42), [])
        all_list = FakeMessage(".todo list all")
        await dispatch_message(all_list, self.ctx)
        self.assertIn("[x] Buy milk", all_list.edits[-1])
        delete = FakeMessage(f".todo del {todo_id}")
        await dispatch_message(delete, self.ctx)
        self.assertEqual(list_todos(self.config.db_path, 42, include_done=True), [])

    async def test_autodownload_watcher_queues_and_dedupes(self) -> None:
        self.ctx.mirror = SimpleNamespace(rpc_call=AsyncMock())
        add = FakeMessage(".autodl here 480", chat_id=-100555)
        self.assertTrue(await dispatch_message(add, self.ctx))
        self.assertIn("Auto-download is on", add.edits[-1])
        watcher = get_autodl_watcher(self.config.db_path, -100555)
        self.assertEqual(watcher["resolution"], 480)

        yt = AsyncMock(return_value=SimpleNamespace(id="t1"))
        mirror = AsyncMock(return_value=SimpleNamespace(id="t2"))
        text = "watch https://youtu.be/abc123 and magnet:?xt=urn:btih:1234567890"
        with patch("bot.handlers.handle_yt", yt), patch("bot.handlers.handle_mirror", mirror):
            incoming = FakeMessage(text, chat_id=-100555, message_id=5, sender_id=999)
            await dispatch_message(incoming, self.ctx)
            await run_pending_automation(self.ctx)
            yt.assert_awaited_once()
            args = yt.await_args.args
            self.assertIn("https://youtu.be/abc123 480", args[1])
            self.assertEqual(args[0].chat_id, 42)
            mirror.assert_awaited_once()
            self.assertEqual(mirror.await_args.args[1], "magnet:?xt=urn:btih:1234567890")

            yt.reset_mock()
            mirror.reset_mock()
            duplicate = FakeMessage(text, chat_id=-100555, message_id=6, sender_id=999)
            await dispatch_message(duplicate, self.ctx)
            await run_pending_automation(self.ctx)
            yt.assert_not_awaited()
            mirror.assert_not_awaited()

        listing = FakeMessage(".autodl list")
        await dispatch_message(listing, self.ctx)
        self.assertIn("-100555", listing.edits[-1])
        off = FakeMessage(".autodl off here", chat_id=-100555)
        await dispatch_message(off, self.ctx)
        self.assertIn("removed", off.edits[-1])
        self.assertIsNone(get_autodl_watcher(self.config.db_path, -100555))

    async def test_autobackup_schedule_send_and_prune(self) -> None:
        cmd = FakeMessage(".autobackup 1h keep 1")
        self.assertTrue(await dispatch_message(cmd, self.ctx))
        self.assertIn("Auto-backup is on", cmd.edits[-1])
        settings = get_autobackup(self.config.db_path)
        self.assertEqual(settings["interval"], 3600)
        self.assertEqual(settings["keep"], 1)

        self.client.send_file = AsyncMock(side_effect=[SimpleNamespace(id=501), SimpleNamespace(id=502)])
        self.client.delete_messages = AsyncMock()
        with (
            patch("bot.maintenance.build_backup_zip", return_value=b"zipdata"),
            patch("bot.maintenance.encrypt_bytes", AsyncMock(return_value=b"encrypted")),
        ):
            first = await autobackup_tick(self.ctx, now=time.time() + 7200)
            self.assertTrue(first)
            self.client.send_file.assert_awaited_once()
            call = self.client.send_file.await_args
            self.assertEqual(call.args[0], 42)
            self.assertTrue(str(call.args[1]).endswith(".bin"))
            self.assertFalse(Path(call.args[1]).exists())
            second = await autobackup_tick(self.ctx, now=time.time() + 14400)
            self.assertTrue(second)
        self.client.delete_messages.assert_awaited_with(42, [501])

        status = FakeMessage(".autobackup status")
        await dispatch_message(status, self.ctx)
        self.assertIn("Status: `on`", status.edits[-1])
        off = FakeMessage(".autobackup off")
        await dispatch_message(off, self.ctx)
        self.assertIsNone(get_autobackup(self.config.db_path))

    async def test_clean_temp_storage_and_guard(self) -> None:
        temp_root = self.config.temp_dir
        temp_root.mkdir(parents=True, exist_ok=True)
        old_dir = temp_root / "old-task"
        old_dir.mkdir()
        (old_dir / "part.bin").write_bytes(b"old")
        old_stamp = time.time() - 3 * 86400
        os.utime(old_dir, (old_stamp, old_stamp))
        os.utime(old_dir / "part.bin", (old_stamp, old_stamp))
        new_dir = temp_root / "new-task"
        new_dir.mkdir()
        (new_dir / "part.bin").write_bytes(b"new")

        dry = FakeMessage(".clean --days 1 --dry-run")
        await dispatch_message(dry, self.ctx)
        self.assertIn("would remove `1`", dry.edits[-1])
        self.assertTrue(old_dir.exists())
        real = FakeMessage(".clean --days 1")
        await dispatch_message(real, self.ctx)
        self.assertIn("Removed `1`", real.edits[-1])
        self.assertFalse(old_dir.exists())
        self.assertTrue(new_dir.exists())

        storage = FakeMessage(".storage")
        await dispatch_message(storage, self.ctx)
        self.assertIn("**Storage**", storage.edits[-1])
        self.assertIn("Download folder", storage.edits[-1])

        queue = FakeQueue()
        config = replace(self.config, min_free_gb=1.0)
        guarded = AppContext(
            config=config, owner_id=42, self_id=42, started_at=time.monotonic(),
            stop_event=asyncio.Event(), client=self.client, queue=queue,
        )
        low = SimpleNamespace(free=100, total=4 * 1024 ** 4, used=0)
        high = SimpleNamespace(free=5 * 1024 ** 3, total=4 * 1024 ** 4, used=0)
        with patch("bot.maintenance.get_storage_info", return_value=low):
            self.assertEqual(await storage_guard_tick(guarded), "paused")
        self.assertTrue(guarded.storage_paused)
        self.assertTrue(queue.paused)
        with patch("bot.maintenance.get_storage_info", return_value=high):
            self.assertEqual(await storage_guard_tick(guarded), "resumed")
        self.assertFalse(guarded.storage_paused)
        self.assertFalse(queue.paused)

    async def test_captcha_join_verify_deny_and_expire(self) -> None:
        group = -100555
        cmd = FakeMessage(".captcha on 60", chat_id=group)
        await dispatch_message(cmd, self.ctx)
        self.assertIn("Captcha is on", cmd.edits[-1])
        self.assertTrue(get_captcha(self.config.db_path, group)["enabled"])

        self.ctx.magnet_menu_bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(id=77)),
        )
        alex = user_entity(777, "Alex", "alex")
        join = SimpleNamespace(chat_id=group, chat=SimpleNamespace(title="G"), user_added=True, users=[alex])
        self.assertEqual(await handle_captcha_join(join, self.ctx), 1)
        self.client.edit_permissions.assert_awaited_with(group, 777, send_messages=False)
        pending = get_pending(self.config.db_path, group, 777)
        self.assertIsNotNone(pending)
        self.assertEqual(pending["message_id"], 77)
        bot_call = self.ctx.magnet_menu_bot.send_message.await_args
        self.assertEqual(bot_call.args[0], group)
        self.assertIn("Alex", bot_call.args[1])

        denied = SimpleNamespace(
            data=b"captcha:verify:-100555:777", sender_id=999, answer=AsyncMock(), edit=AsyncMock(),
        )
        await handle_captcha_button(denied, self.ctx)
        denied.answer.assert_awaited_with("Only the new member or a group admin can verify this.", alert=True)
        self.assertIsNotNone(get_pending(self.config.db_path, group, 777))

        self.client.edit_permissions.reset_mock()
        verified = SimpleNamespace(
            data=b"captcha:verify:-100555:777", sender_id=777, answer=AsyncMock(), edit=AsyncMock(),
        )
        await handle_captcha_button(verified, self.ctx)
        self.client.edit_permissions.assert_awaited_with(group, 777, send_messages=True)
        self.assertIsNone(get_pending(self.config.db_path, group, 777))
        verified.edit.assert_awaited()

        bob = user_entity(778, "Bob", "bob")
        await handle_captcha_join(
            SimpleNamespace(chat_id=group, chat=SimpleNamespace(title="G"), user_joined=True, users=[bob]), self.ctx,
        )
        self.assertIsNotNone(get_pending(self.config.db_path, group, 778))
        self.client.edit_permissions.reset_mock()
        self.assertEqual(await run_captcha_expiry(self.ctx, now=time.time() + 120), 1)
        self.assertIsNone(get_pending(self.config.db_path, group, 778))
        calls = [call for call in self.client.edit_permissions.await_args_list if call.args[:2] == (group, 778)]
        self.assertTrue(calls)
        self.assertTrue(any(call.kwargs.get("view_messages") is False for call in calls))
        self.assertTrue(any(call.kwargs.get("view_messages") is True for call in calls))
        status = FakeMessage(".captcha status", chat_id=group)
        await dispatch_message(status, self.ctx)
        self.assertIn("`on`", status.edits[-1])

    async def test_playlist_download_queues_items(self) -> None:
        self.ctx.queue = FakeQueue()
        items = [
            {"title": "First Video", "url": "https://www.youtube.com/watch?v=aaa"},
            {"title": "Second Video", "url": "https://www.youtube.com/watch?v=bbb"},
        ]
        queue_yt = AsyncMock(side_effect=[SimpleNamespace(id="p1"), SimpleNamespace(id="p2")])
        lister = AsyncMock(return_value=items)
        with patch("bot.handlers.list_playlist_items", lister), patch("bot.handlers.handle_yt", queue_yt):
            event = FakeMessage(".ytplay https://www.youtube.com/playlist?list=PLtest 1-2 480")
            self.assertTrue(await dispatch_message(event, self.ctx))
        lister.assert_awaited_once()
        self.assertEqual(lister.await_args.kwargs["start"], 1)
        self.assertEqual(lister.await_args.kwargs["end"], 2)
        self.assertEqual(queue_yt.await_count, 2)
        self.assertIn("https://www.youtube.com/watch?v=aaa 480", queue_yt.await_args_list[0].args[1])
        self.assertIn("2/2 queued", event.edits[-1])

        too_many = FakeMessage(".ytplay https://www.youtube.com/playlist?list=PLtest 1-20")
        with patch("bot.handlers.list_playlist_items", AsyncMock()) as blocked:
            await dispatch_message(too_many, self.ctx)
            blocked.assert_not_awaited()
        self.assertIn("limited to 10", too_many.edits[-1])

    async def test_autocompress_setting_fit_math_and_upload_path(self) -> None:
        on = FakeMessage(".autocompress on")
        await dispatch_message(on, self.ctx)
        self.assertTrue(is_autocompress_enabled(self.config.db_path))
        self.assertIn("Auto-compress is on", on.edits[-1])
        args = build_ffmpeg_args("ffmpeg", Path("in.mp4"), Path("out.mp4"), "fit", options={"video_kbps": 400})
        self.assertIn("-b:v", args)
        self.assertIn("400k", args)
        self.assertIn("libx264", args)

        src = self.root / "movie.mp4"
        src.write_bytes(b"x" * 5000)
        dst = self.root / "movie.fit.mp4"

        async def fake_run(source, target, **kwargs):
            self.assertEqual(kwargs["mode"], "fit")
            target.write_bytes(b"y" * 100)
            return target

        with patch("bot.media_tools.run_ffmpeg", AsyncMock(side_effect=fake_run)) as runner:
            self.assertEqual(await compress_to_fit(src, dst, 1000, duration=10), dst)
        self.assertLessEqual(dst.stat().st_size, 1000)
        self.assertGreater(runner.await_args.kwargs["options"]["video_kbps"], 0)

        async def big_run(source, target, **kwargs):
            target.write_bytes(b"z" * 2000)
            return target

        with patch("bot.media_tools.run_ffmpeg", AsyncMock(side_effect=big_run)):
            with self.assertRaises(RuntimeError):
                await compress_to_fit(src, dst, 1000, duration=10)
        self.assertFalse(dst.exists())

        # Integration: a large "video" is compressed before prepare_upload_paths.
        big = self.config.download_dir / "big.mp4"
        big.write_bytes(b"v" * (1024 * 1024 + 200))
        queue = FakeQueue()
        config = replace(self.config, upload_limit_mb=1, auto_delete=False)
        upload_ctx = AppContext(
            config=config, owner_id=42, self_id=42, started_at=time.monotonic(),
            stop_event=asyncio.Event(), client=self.client, queue=queue,
        )
        task = SimpleNamespace(id="t1", temp_dir=self.config.temp_dir / "task1", cancel_event=asyncio.Event())
        task.temp_dir.mkdir(parents=True, exist_ok=True)
        event = FakeMessage("", chat_id=42, message_id=3)
        reporter = SimpleNamespace(update=AsyncMock(), target=event)
        prepared: list[Path] = []

        async def fake_compress(source, target, limit_bytes, *, cancel_event=None):
            target.write_bytes(b"c" * 120)
            return target

        async def fake_prepare(target, **kwargs):
            prepared.append(target)
            return [target], []

        upload_mock = AsyncMock(return_value=1)
        with (
            patch("bot.handlers.shutil.which", return_value="/usr/bin/ffmpeg"),
            patch("bot.media_tools.compress_to_fit", AsyncMock(side_effect=fake_compress)) as compress_mock,
            patch("bot.handlers.prepare_upload_paths", AsyncMock(side_effect=fake_prepare)),
            patch("bot.handlers.upload_files", upload_mock),
        ):
            uploaded, size = await _upload_with_split(
                ctx=upload_ctx, task=task, event=event, reporter=reporter, target_path=big,
            )
        self.assertEqual(uploaded, 1)
        self.assertEqual(size, 120)
        compress_mock.assert_awaited_once()
        self.assertEqual(prepared[0].name, "big.fit.mp4")
        self.assertEqual(upload_mock.await_args.args[2][0].name, "big.fit.mp4")
        self.assertFalse(prepared[0].exists())
        self.assertTrue(big.exists())

        off = FakeMessage(".autocompress off")
        await dispatch_message(off, self.ctx)
        self.assertFalse(is_autocompress_enabled(self.config.db_path))

    async def test_rss_add_seed_poll_autodownload_and_remove(self) -> None:
        seed = [
            {"id": "a", "title": "Old One", "link": "https://example.com/old"},
            {"id": "b", "title": "Old Two", "link": "https://example.com/two"},
        ]
        with patch("bot.rss.fetch_feed", AsyncMock(return_value=seed)):
            add = FakeMessage(".rss add https://example.com/feed here", chat_id=42)
            self.assertTrue(await dispatch_message(add, self.ctx))
        self.assertIn("RSS feed added", add.edits[-1])
        feeds = list_feeds(self.config.db_path)
        self.assertEqual(len(feeds), 1)
        self.assertEqual(feeds[0]["chat_id"], 42)

        self.client.send_message.reset_mock()
        with patch("bot.rss.fetch_feed", AsyncMock(return_value=seed)):
            self.assertEqual(await poll_rss_feeds(self.ctx), 0)
        self.client.send_message.assert_not_awaited()

        queue_mock = AsyncMock(return_value=True)
        with (
            patch("bot.rss.fetch_feed", AsyncMock(return_value=[{"id": "c", "title": "Video", "link": "https://youtu.be/newvideo"}])),
            patch("bot.rss.queue_auto_download", queue_mock),
        ):
            add_dl = FakeMessage(".rss add https://example.com/youtube --download", chat_id=42)
            await dispatch_message(add_dl, self.ctx)
        self.assertIn("Auto-download: `on`", add_dl.edits[-1])
        queue_mock.assert_not_awaited()
        self.assertEqual(len(list_feeds(self.config.db_path)), 2)

        new_items = [{"id": "d", "title": "Fresh Post", "link": "https://example.com/new"}]
        self.client.send_message.reset_mock()
        with patch("bot.rss.fetch_feed", AsyncMock(return_value=new_items)):
            self.assertEqual(await poll_rss_feeds(self.ctx), 2)
        texts = [call.args[1] for call in self.client.send_message.await_args_list]
        self.assertTrue(any("Fresh Post" in text and "https://example.com/new" in text for text in texts))

        queue_mock.reset_mock()
        queue_mock.return_value = True
        self.client.send_message.reset_mock()
        with (
            patch("bot.rss.fetch_feed", AsyncMock(return_value=[{"id": "e", "title": "New Video", "link": "https://youtu.be/newvideo"}])),
            patch("bot.rss.queue_auto_download", queue_mock),
        ):
            self.assertEqual(await poll_rss_feeds(self.ctx), 2)
        queue_mock.assert_awaited_once_with(self.ctx, "https://youtu.be/newvideo")

        listing = FakeMessage(".rss list")
        await dispatch_message(listing, self.ctx)
        self.assertIn("https://example.com/feed", listing.edits[-1])
        remove = FakeMessage(".rss del 1")
        await dispatch_message(remove, self.ctx)
        self.assertIn("removed", remove.edits[-1])
        self.assertEqual(len(list_feeds(self.config.db_path)), 1)

    async def test_speedlimit_night_only_and_health(self) -> None:
        self.ctx.mirror = SimpleNamespace(rpc_call=AsyncMock())
        speed = FakeMessage(".speedlimit 500K")
        await dispatch_message(speed, self.ctx)
        self.assertEqual(get_speed_limit(self.config.db_path), "500K")
        self.ctx.mirror.rpc_call.assert_awaited_with(
            "aria2.changeGlobalOption", [{"max-overall-download-limit": "500K"}],
        )
        off = FakeMessage(".speedlimit off")
        await dispatch_message(off, self.ctx)
        self.assertIsNone(get_speed_limit(self.config.db_path))
        self.ctx.mirror.rpc_call.assert_awaited_with(
            "aria2.changeGlobalOption", [{"max-overall-download-limit": "0"}],
        )
        bad = FakeMessage(".speedlimit fast")
        await dispatch_message(bad, self.ctx)
        self.assertIn("500K", bad.edits[-1])

        queue = FakeQueue()
        self.ctx.queue = queue
        night = FakeMessage(".nightonly 22:00-06:00")
        await dispatch_message(night, self.ctx)
        self.assertIn("Night-only downloads are on", night.edits[-1])
        state = await apply_night_mode(self.ctx, now=datetime(2026, 12, 19, 12, 0))
        self.assertEqual(state, "paused")
        self.assertTrue(queue.paused)
        self.assertTrue(self.ctx.night_paused)
        state = await apply_night_mode(self.ctx, now=datetime(2026, 12, 19, 23, 0))
        self.assertEqual(state, "resumed")
        self.assertFalse(queue.paused)
        night_off = FakeMessage(".nightonly off")
        await dispatch_message(night_off, self.ctx)
        self.assertFalse(get_night_settings(self.config.db_path)["enabled"])

        ram = SimpleNamespace(total_bytes=1000, available_bytes=50, process_rss_bytes=10)
        disk = SimpleNamespace(total=4 * 1024 ** 4, used=3 * 1024 ** 4, free=1024 ** 3, path=self.root)
        battery = AsyncMock(return_value="10% (discharging)")
        with (
            patch("bot.maintenance.get_ram_info", return_value=ram),
            patch("bot.maintenance.get_storage_info", return_value=disk),
            patch("bot.maintenance.get_battery_info", battery),
        ):
            report = FakeMessage(".health")
            await dispatch_message(report, self.ctx)
        self.assertIn("RAM", report.edits[-1])
        self.assertIn("Disk free", report.edits[-1])
        self.assertIn("Battery", report.edits[-1])

        hctx = AppContext(
            config=replace(self.config, min_free_gb=1.0), owner_id=42, self_id=42,
            started_at=time.monotonic(), stop_event=asyncio.Event(), client=self.client,
        )
        high_ram = SimpleNamespace(total_bytes=8 * 1024 ** 3, available_bytes=100, process_rss_bytes=10)
        low_disk = SimpleNamespace(total=4 * 1024 ** 4, used=4 * 1024 ** 4, free=0, path=self.root)
        self.client.send_message.reset_mock()
        with (
            patch("bot.maintenance.get_ram_info", return_value=high_ram),
            patch("bot.maintenance.get_storage_info", return_value=low_disk),
            patch("bot.maintenance.get_battery_info", battery),
        ):
            keys = await health_tick(hctx, now=1000.0)
            self.assertEqual(set(keys), {"ram", "disk", "battery"})
            self.client.send_message.assert_awaited_once()
            self.assertEqual(await health_tick(hctx, now=1100.0), [])
            self.client.send_message.assert_awaited_once()
        alert_text = self.client.send_message.await_args.args[1]
        self.assertIn("Health alert", alert_text)
        self.assertIn("Battery", alert_text)

    async def test_night_and_storage_pause_do_not_fight(self) -> None:
        queue = FakeQueue()
        ctx = AppContext(
            config=replace(self.config, min_free_gb=1.0), owner_id=42, self_id=42,
            started_at=time.monotonic(), stop_event=asyncio.Event(), client=self.client, queue=queue,
        )
        night = FakeMessage(".nightonly 22:00-06:00")
        await dispatch_message(night, ctx)
        day = datetime(2026, 12, 19, 12, 0)
        low = SimpleNamespace(free=100, total=4 * 1024 ** 4, used=0)
        high = SimpleNamespace(free=5 * 1024 ** 3, total=4 * 1024 ** 4, used=0)
        self.assertEqual(await apply_night_mode(ctx, now=day), "paused")
        self.assertTrue(queue.paused)
        self.assertTrue(ctx.queue_pause_owned)
        with patch("bot.maintenance.get_storage_info", return_value=low):
            self.assertEqual(await storage_guard_tick(ctx), "paused")
        self.assertTrue(ctx.storage_paused)
        with patch("bot.maintenance.get_storage_info", return_value=high):
            self.assertEqual(await storage_guard_tick(ctx), "resumed")
        self.assertFalse(ctx.storage_paused)
        self.assertTrue(queue.paused)
        queue.resume()
        self.assertEqual(await apply_night_mode(ctx, now=day), "paused")
        self.assertTrue(queue.paused)
        self.assertEqual(await apply_night_mode(ctx, now=datetime(2026, 12, 19, 23, 0)), "resumed")
        self.assertFalse(queue.paused)

        manual_queue = FakeQueue()
        manual_ctx = AppContext(
            config=replace(self.config, min_free_gb=0), owner_id=42, self_id=42,
            started_at=time.monotonic(), stop_event=asyncio.Event(), client=self.client, queue=manual_queue,
        )
        manual_queue.pause()
        self.assertEqual(await apply_night_mode(manual_ctx, now=day), "paused")
        self.assertEqual(await apply_night_mode(manual_ctx, now=datetime(2026, 12, 19, 23, 0)), "active")
        self.assertTrue(manual_queue.paused)
        self.assertEqual(manual_queue.resume_count, 0)

    async def test_help_lists_advanced_commands_and_inline_query(self) -> None:
        text = build_help_text(".")
        for needle in (
            ".autoforward", ".antidelete", ".find", ".export", ".autodl", ".every", ".todo",
            ".autobackup", ".storage", ".clean", ".captcha", ".ytplay", ".autocompress", ".rss",
            ".speedlimit", ".nightonly", ".health",
        ):
            self.assertIn(needle, text)
        self.assertLess(len(text), 4096)
        self.assertIsNotNone(re.fullmatch(INLINE_QUERY_PATTERN, "cari hello"))
        self.assertIsNotNone(re.fullmatch(INLINE_QUERY_PATTERN, "file report"))
        self.assertEqual(self.config.backup_passphrase, "secret")
        self.assertEqual(get_setting(self.config.db_path, "missing", "default"), "default")
        set_setting(self.config.db_path, "sample", "value")
        self.assertEqual(get_setting(self.config.db_path, "sample"), "value")


if __name__ == "__main__":
    unittest.main()
