"""Drive the companion bot's menus with mocked Telegram events."""

from __future__ import annotations

import asyncio
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bot.config import Config
from bot.download_menus import handle_info_query
from bot.fileserver import FileServer, LinkStore
from bot.handlers import AppContext, dispatch_message, set_message_reaction
from bot.inline_bot import INLINE_QUERY_PATTERN
from bot.inline_menu import handle_menu_button, handle_menu_query
from bot.inline_search import handle_file_query, handle_yt_query
from bot.link_sources import LinkSource
from bot.menu_media import MAX_MENU_MEDIA_BYTES, resolve_menu_media
from bot.progress import ProgressSnapshot
from bot.mega import MegaFile, MegaFolder
from bot.queue import TaskQueue
from bot.speedtest import SpeedtestResult
from bot.storage import delete_download


class Message:
    def __init__(self, text: str, chat_id: int = -100, message_id: int = 1) -> None:
        self.raw_text = text
        self.chat_id = chat_id
        self.id = message_id
        self.sender_id = 42
        self.is_reply = False
        self.edits: list[str] = []
        self.replies: list[Message] = []

    async def get_input_chat(self) -> int:
        return self.chat_id

    async def edit(self, text: str, **_kwargs) -> None:
        self.edits.append(text)

    async def reply(self, text: str, **kwargs) -> Message:
        message_id = self.id + len(self.replies) + 1
        message = Message(text, self.chat_id, message_id)
        self.replies.append(message)
        return message


class MenuImageReply:
    def __init__(
        self, data: bytes, *, mime_type: str = "image/gif", photo: object | None = None,
        name: str = "anim.gif", size: int | None = None,
    ) -> None:
        self.data = data
        self.photo = photo
        self.document = SimpleNamespace(mime_type=mime_type)
        self.file = SimpleNamespace(size=len(data) if size is None else size, name=name)

    async def download_media(self, file=None, **kwargs) -> bytes:
        return self.data


class InlineMenuTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        config = Config.load(environ={
            "API_ID": "123", "API_HASH": "test", "DOWNLOAD_DIR": str(root / "downloads"),
            "DATA_DIR": str(root / "data"), "MIN_FREE_GB": "0", "LINK_TTL_HOURS": "12",
        })
        config.download_dir.mkdir()
        self.queue = TaskQueue(config.db_path, config.temp_dir)
        self.queue.init_db()
        self.addAsyncCleanup(self.queue.stop)
        self.links = LinkStore(config.db_path, config.download_dir)
        self.client = SimpleNamespace(inline_query=AsyncMock(side_effect=self.inline_query), send_message=AsyncMock())
        self.ctx = AppContext(
            config=config, owner_id=42, self_id=42, started_at=time.monotonic(),
            client=self.client, queue=self.queue, magnet_menu_username="menu_bot",
            fileserver=FileServer(
                store=self.links, port=8080, public_base_url="https://dl.example.com", ttl_hours=12,
            ),
            stop_event=asyncio.Event(),
        )
        self.page = {}
        self.inline_posts: list[Message] = []
        self.result = SimpleNamespace(click=AsyncMock(wraps=self.post_inline_result))
        self.thumbnail = Mock(return_value=object())
        telegram = patch.dict(sys.modules, {
            "telethon": SimpleNamespace(Button=SimpleNamespace(inline=lambda label, data: (label, data.encode()))),
            "telethon.tl.types": SimpleNamespace(InputWebDocument=self.thumbnail),
        })
        telegram.start()
        self.addCleanup(telegram.stop)

    async def inline_query(self, username: str, query: str, *, entity: int) -> list:
        self.assertEqual(username, "menu_bot")
        self.assertRegex(query, r"^menu:[0-9a-f]{16}$")
        article = Mock(return_value=self.result)
        photo = AsyncMock(return_value=self.result)
        document = AsyncMock(return_value=self.result)
        event = SimpleNamespace(
            sender_id=self.ctx.self_id,
            builder=SimpleNamespace(article=article, photo=photo, document=document),
            answer=AsyncMock(),
        )
        await handle_menu_query(event, self.ctx, query.removeprefix("menu:"))
        event.answer.assert_awaited_once_with([self.result], cache_time=0, private=True)
        for kind, builder in (("article", article), ("photo", photo), ("document", document)):
            if builder.called:
                self.page = {"kind": kind, "args": builder.call_args.args, **builder.call_args.kwargs}
                break
        else:
            self.fail("The menu handler did not build an inline result.")
        return [self.result]

    async def post_inline_result(self, *, entity: int, reply_to: int | None) -> Message:
        message = Message(self.page["text"], chat_id=entity, message_id=100 + len(self.inline_posts))
        self.inline_posts.append(message)
        return message

    async def send(self, message: Message) -> None:
        self.assertTrue(await dispatch_message(message, self.ctx))

    def buttons(self) -> dict[str, bytes]:
        return dict(button for row in (self.page.get("buttons") or []) for button in row)

    def button_for(self, prefix: str) -> str:
        return next(label for label in self.buttons() if label.startswith(prefix))

    async def press(self, button: str | bytes, *, sender_id: int = 42) -> AsyncMock:
        data = self.buttons()[button] if isinstance(button, str) else button
        self.assertLessEqual(len(data), 64)

        async def edit(text: str, **kwargs) -> None:
            self.page = {"text": text, **kwargs}

        event = SimpleNamespace(sender_id=sender_id, data=data, answer=AsyncMock(), edit=AsyncMock(side_effect=edit))
        await handle_menu_button(event, self.ctx)
        return event.answer

    async def test_tasks_cancel_and_retry_with_the_original_chat(self) -> None:
        async def run(_task) -> str:
            return "Complete"

        url = "https://youtu.be/private-source"
        active = self.queue.submit("yt", url, run, retry_cmd=f"{url} 480")
        failed = self.queue.submit("yt", url, run, retry_cmd=f"{url} 720")
        self.queue.set_status(failed, "failed", error="Example failure")
        old_torrent = self.queue.submit("mirror", "old.torrent", run)
        self.queue.set_status(old_torrent, "cancelled")
        message = Message(".status")
        message.delete = AsyncMock()
        await self.send(message)
        self.result.click.assert_awaited_once_with(entity=message.chat_id, reply_to=None)
        message.delete.assert_awaited_once_with()
        posted = self.inline_posts[-1]

        cancel = self.buttons()[f"Cancel {active.id}"]
        denied = await self.press(cancel, sender_id=7)
        denied.assert_awaited_once_with("Only the userbot owner can use this menu.", alert=True)
        await self.press(cancel)
        self.assertEqual(active.status, "queued")
        await self.press("Cancel task")
        self.assertEqual(active.status, "cancelled")
        stale = await self.press(cancel)
        stale.assert_awaited_once_with("This button is out of date. Use the current menu.", alert=True)

        await self.press("History")
        self.assertNotIn(url, self.page["text"])
        self.assertNotIn(f"Retry {old_torrent.id}", self.buttons())
        retry = self.buttons()[f"Retry {failed.id}"]
        await self.press(retry)
        self.assertEqual(self.queue.list_history(1)[0]["retry_cmd"], f"{url} 720")
        self.assertEqual(posted.replies[0].chat_id, message.chat_id)
        self.assertIn("Queued task", posted.replies[0].edits[-1])
        await self.press(retry)
        self.assertEqual(len(self.queue.list_history()), 4)

    async def test_cancelling_a_queued_download_deletes_its_progress_message(self) -> None:
        command = Message(".yt https://youtu.be/queued 720")
        command.delete = AsyncMock()
        await self.send(command)
        task, = self.queue.get_active_tasks()
        cancel_command = Message(f".cancel {task.id}")
        cancel_command.delete = AsyncMock()
        delay_started = asyncio.Event()
        release_delay = asyncio.Event()

        async def wait_for_delete(_delay: float) -> None:
            delay_started.set()
            await release_delay.wait()

        delay = AsyncMock(side_effect=wait_for_delete)
        with patch("bot.download_tasks.asyncio", SimpleNamespace(create_task=asyncio.create_task, sleep=delay)):
            await self.send(cancel_command)
            await asyncio.wait_for(delay_started.wait(), timeout=5)
            pending = tuple(self.ctx.pending_progress_deletions)
            self.assertEqual(task.status, "cancelled")
            self.assertIn("cancelled", command.edits[-1])
            delay.assert_awaited_once_with(3)
            command.delete.assert_not_awaited()

            await self.queue.start()
            await asyncio.wait_for(self.queue._queue.join(), timeout=5)
            release_delay.set()
            await asyncio.wait_for(asyncio.gather(*pending), timeout=5)

        command.delete.assert_awaited_once_with()
        cancel_command.delete.assert_not_awaited()
        self.assertEqual(self.ctx.pending_progress_deletions, set())

    async def test_cancelling_an_upload_from_the_tasks_menu_keeps_the_inline_menu(self) -> None:
        await self.queue.start()
        source = self.ctx.config.download_dir / "upload.mp4"
        source.write_bytes(b"video")
        command = Message(".yt https://youtu.be/upload 720")
        command.delete = AsyncMock()
        dashboard = Message(".status")
        dashboard.delete = AsyncMock()
        posted = Message("Active Tasks", chat_id=dashboard.chat_id, message_id=10)
        posted.delete = AsyncMock()
        self.result.click.return_value = posted
        uploading = asyncio.Event()
        delay_started = asyncio.Event()
        release_delay = asyncio.Event()

        async def hold_upload(*args, **kwargs):
            uploading.set()
            await asyncio.Future()

        async def wait_for_delete(_delay: float) -> None:
            delay_started.set()
            await release_delay.wait()

        delay = AsyncMock(side_effect=wait_for_delete)
        with (
            patch("bot.handlers.download_media", return_value=source),
            patch("bot.handlers.upload_files", side_effect=hold_upload),
            patch("bot.download_tasks.asyncio", SimpleNamespace(create_task=asyncio.create_task, sleep=delay)),
        ):
            await self.send(command)
            await asyncio.wait_for(uploading.wait(), timeout=5)
            task, = self.queue.get_active_tasks()
            self.assertEqual(task.status, "upload")
            await self.send(dashboard)
            dashboard.delete.assert_awaited_once_with()
            await self.press(f"Cancel {task.id}")
            await self.press("Cancel task")

            await asyncio.wait_for(delay_started.wait(), timeout=5)
            pending = tuple(self.ctx.pending_progress_deletions)
            await asyncio.wait_for(self.queue._queue.join(), timeout=5)
            self.assertEqual(task.status, "cancelled")
            self.assertFalse(source.exists())
            self.assertIn("Active Tasks", self.page["text"])
            delay.assert_awaited_once_with(3)
            command.delete.assert_not_awaited()

            release_delay.set()
            await asyncio.wait_for(asyncio.gather(*pending), timeout=5)

        command.delete.assert_awaited_once_with()
        posted.delete.assert_not_awaited()

    async def test_dashboard_opens_each_section_and_falls_back_to_text(self) -> None:
        await self.send(Message(".menu"))
        home_text = self.page["text"]
        home_buttons = list(self.buttons())
        for button, title in (
            ("Tasks", "Active Tasks"), ("Files", "Download Folder"),
            ("Links", "Active Direct Links"), ("System", "System Status"),
            ("Access", "Command Access"),
        ):
            await self.press(button)
            self.assertIn(title, self.page["text"])
            await self.press("Menu")
            self.assertEqual(self.page["text"], home_text)
            self.assertEqual(list(self.buttons()), home_buttons)
        self.ctx.magnet_menu_username = None
        message = Message(".menu")
        await self.send(message)
        for command in (".status", ".ls", ".links", ".sys", ".access"):
            self.assertIn(command, message.edits[-1])

    async def test_commands_that_open_menus_remove_the_typed_message(self) -> None:
        self.ctx.mirror = object()
        (self.ctx.config.download_dir / "report.txt").write_text("example")
        for text in (
            ".access", ".status", ".history 5", ".cancel", ".retry", ".ls report", ".del",
            ".links", ".unlink", ".logs 20", ".yt https://youtu.be/video", ".ytaudio https://youtu.be/video",
            ".mirror https://example.com/archive.zip", ".link", ".link report.txt",
            ".link https://example.com/archive.zip",
        ):
            with self.subTest(command=text):
                command = Message(text, chat_id=42)
                command.delete = AsyncMock()
                await self.send(command)
                command.delete.assert_awaited_once_with()
                self.assertEqual(command.edits, [])
                self.assertEqual(self.result.click.await_args.kwargs, {"entity": 42, "reply_to": None})

    async def test_access_menu_shows_users_and_confirms_each_revocation(self) -> None:
        await self.send(Message(".grant 71 mirror yt", chat_id=42))
        await self.send(Message(".grant 72 mirror", chat_id=42))

        async def get_entity(user_id: int) -> SimpleNamespace:
            if user_id == 72:
                raise ValueError("Telegram user is unavailable")
            return SimpleNamespace(id=user_id, first_name="Alice", last_name="Nguyen", username="alice")

        self.client.get_entity = AsyncMock(side_effect=get_entity)
        await self.send(Message(".access", chat_id=42))
        self.assertIn("`71` · `Alice Nguyen (@alice)`\n`.mirror`, `.yt`", self.page["text"])
        self.assertIn("`72` · `Name unavailable`\n`.mirror`", self.page["text"])

        await self.press(self.button_for("Alice Nguyen"))
        await self.press("Revoke .yt")
        self.assertIn("ID `71`", self.page["text"])
        self.assertEqual(self.ctx.command_grants.commands_for(71), ["mirror", "yt"])
        denied = await self.press("Revoke .yt", sender_id=72)
        denied.assert_awaited_once_with("Only the userbot owner can use this menu.", alert=True)
        self.assertTrue(self.ctx.command_grants.allowed(71, "yt"))
        await self.press("Revoke .yt")
        self.assertFalse(self.ctx.command_grants.allowed(71, "yt"))
        self.assertTrue(self.ctx.command_grants.allowed(71, "mirror"))

        await self.press("Revoke all access")
        await self.press("Revoke all access")
        self.assertEqual(self.ctx.command_grants.list_grants(), {72: ["mirror"]})
        self.assertNotIn("Alice Nguyen", self.page["text"])
        await self.press(self.button_for("Name unavailable"))
        await self.press("Revoke all access")
        await self.press("Revoke all access")
        self.assertEqual(self.ctx.command_grants.list_grants(), {})
        self.assertIn("No users have been granted access.", self.page["text"])

    async def test_access_menu_paginates_and_returns_to_the_roster_after_revocation(self) -> None:
        for user_id in range(71, 82):
            self.ctx.command_grants.update(user_id, {"mirror"}, grant=True)
        self.client.get_entity = AsyncMock(side_effect=lambda user_id: SimpleNamespace(id=user_id, first_name="Alex"))

        await self.send(Message(".access", chat_id=42))
        self.assertIn("Page 1/2", self.page["text"])
        self.assertIn("Alex · 80", self.buttons())
        self.assertNotIn("Alex · 81", self.buttons())
        await self.press("Next")
        self.assertIn("Page 2/2", self.page["text"])
        self.assertIn("Previous", self.buttons())
        self.assertIn("Alex · 81", self.buttons())
        await self.press("Alex · 81")
        await self.press("Revoke all access")
        await self.press("Revoke all access")

        self.assertNotIn(81, self.ctx.command_grants.list_grants())
        self.assertIn("Alex · 80", self.buttons())
        self.assertNotIn("Previous", self.buttons())
        self.assertNotIn("Next", self.buttons())

    async def test_dashboard_expires_after_idle_and_restarts_timer_after_action(self) -> None:
        command = Message(".menu")
        command.delete = AsyncMock()
        posted = Message("Userbot menu", chat_id=command.chat_id, message_id=2)
        posted.delete = AsyncMock()
        self.result.click.return_value = posted
        waits: asyncio.Queue[tuple[float, asyncio.Event]] = asyncio.Queue()
        action_started = asyncio.Event()
        release_action = asyncio.Event()

        async def sleep(delay: float) -> None:
            release = asyncio.Event()
            waits.put_nowait((delay, release))
            await release.wait()

        async def show_system(_ctx) -> str:
            action_started.set()
            await release_action.wait()
            return "System Status"

        timer = SimpleNamespace(
            sleep=sleep, create_task=asyncio.create_task, wait_for=asyncio.wait_for, CancelledError=asyncio.CancelledError,
        )
        with (
            patch("bot.inline_menu.asyncio", timer),
            patch("bot.command_menus.format_system_status", side_effect=show_system),
        ):
            await self.send(command)
            command.delete.assert_awaited_once_with()
            posted.delete.assert_not_awaited()
            delay, first_deadline = await asyncio.wait_for(waits.get(), timeout=5)
            self.assertEqual(delay, 30)
            menu, = self.ctx.inline_menus.values()
            first_timer = menu.expiration
            system = self.buttons()["System"]
            denied = await self.press(system, sender_id=7)
            denied.assert_awaited_once_with("Only the userbot owner can use this menu.", alert=True)
            self.assertIs(menu.expiration, first_timer)

            processing = asyncio.create_task(self.press(system))
            await asyncio.wait_for(action_started.wait(), timeout=5)
            first_deadline.set()
            await asyncio.gather(first_timer, return_exceptions=True)
            self.assertTrue(first_timer.cancelled())
            self.assertTrue(waits.empty())
            posted.delete.assert_not_awaited()

            release_action.set()
            await asyncio.wait_for(processing, timeout=5)
            delay, new_deadline = await asyncio.wait_for(waits.get(), timeout=5)
            self.assertEqual(delay, 30)
            self.assertIn("System Status", self.page["text"])
            posted.delete.assert_not_awaited()

            new_deadline.set()
            await asyncio.wait_for(menu.expiration, timeout=5)
            self.assertEqual(self.ctx.inline_menus, {})
            expired = await self.press(self.buttons()["Menu"])
            expired.assert_awaited_once_with("This menu has expired. Send the command again.", alert=True)

        self.assertEqual(self.ctx.pending_menu_expirations, set())
        posted.delete.assert_awaited_once_with()
        command.delete.assert_awaited_once_with()

    async def test_dashboard_text_fallback_expires_the_bot_reply(self) -> None:
        self.ctx.magnet_menu_username = None
        self.ctx.self_id = 43
        reply = SimpleNamespace(delete=AsyncMock())
        command = Message(".menu")
        command.delete = AsyncMock()
        command.reply = AsyncMock(return_value=reply)
        delay = AsyncMock()
        with patch("bot.inline_menu.asyncio", SimpleNamespace(sleep=delay, create_task=asyncio.create_task)):
            await self.send(command)
            task, = self.ctx.pending_menu_expirations
            await asyncio.wait_for(task, timeout=5)

        delay.assert_awaited_once_with(30)
        self.assertIn("Telegram Mirror Userbot Commands", command.reply.await_args.args[0])
        reply.delete.assert_awaited_once_with()
        command.delete.assert_not_awaited()

    async def test_grab_lists_distinct_urls_and_uses_selected_format(self) -> None:
        source = Message("Read https://example.com/archive.zip, or https://example.com/archive.zip.")
        source.web_preview = object()
        source.document = object()
        source.file = SimpleNamespace(name="preview.jpg")
        source.get_entities_text = Mock(return_value=[
            (SimpleNamespace(url="https://youtu.be/sample"), "Watch the video"),
        ])
        command = Message(".grab")
        command.get_reply_message = AsyncMock(return_value=source)
        await self.send(command)
        labels = list(self.buttons())
        self.assertEqual(len(labels), 2)
        self.assertEqual(self.queue.list_history(), [])
        await self.press(next(label for label in labels if "Watch the video" in label))
        await self.press("Download audio")
        await self.press("MP3")
        self.assertEqual(self.queue.list_history(1)[0]["retry_cmd"], "https://youtu.be/sample mp3")

    async def test_grab_streams_attachment_to_disk_and_links_it_privately(self) -> None:
        await self.queue.start()
        output_paths = []

        async def download(*, file, progress_callback):
            path = Path(file)
            output_paths.append(path)
            path.write_bytes(b"report")
            await progress_callback(6, 6)
            return str(path)

        attachment = SimpleNamespace(
            id=12, document=object(), file=SimpleNamespace(name=r"..\report..pdf", size=6),
            download_media=AsyncMock(side_effect=download),
        )
        command = Message(".grab", chat_id=-123, message_id=8)
        command.get_reply_message = AsyncMock(return_value=attachment)
        command.delete = AsyncMock()
        await self.send(command)
        command.delete.assert_awaited_once_with()
        menu_message = self.inline_posts[-1]
        await self.press(self.button_for("Attachment"))
        attachment.download_media.assert_not_awaited()
        await self.press("Create direct link")
        await self.press("2h")
        await asyncio.wait_for(self.queue._queue.join(), timeout=5)
        entry, = self.links.list_active(limit=5)
        self.assertEqual(entry.file_path, output_paths[0])
        self.assertEqual(entry.filename, "report.pdf")
        self.assertEqual(entry.file_path.read_bytes(), b"report")
        self.assertIn(entry.token, self.client.send_message.await_args.args[1])
        self.assertNotIn(entry.token, menu_message.replies[0].edits[-1])

        self.ctx.magnet_menu_username = None
        command = Message(".grab", chat_id=-123)
        command.get_reply_message = AsyncMock(return_value=attachment)
        await self.send(command)
        self.assertIn(".grab file upload", command.edits[-1])

        command.raw_text = ".grab file upload"
        with patch("bot.handlers.upload_files", return_value=1) as upload:
            await self.send(command)
            await asyncio.wait_for(self.queue._queue.join(), timeout=5)
        self.assertEqual(upload.await_args.args[:2], (self.ctx.client, command.chat_id))
        self.assertEqual(upload.await_args.args[2], [output_paths[1]])
        self.assertFalse(output_paths[1].exists())
        self.assertTrue(entry.file_path.is_file())

    async def test_file_search_sort_and_confirmed_exact_deletion(self) -> None:
        folder = self.ctx.config.download_dir
        (folder / "all").write_bytes(b"a")
        (folder / "another.zip").write_bytes(b"abcdef")
        for index in range(10):
            (folder / f"extra-{index}.zip").write_bytes(b"b")
        await self.send(Message(".ls --sort size"))
        self.assertTrue(next(iter(self.buttons())).startswith("another.zip"))
        await self.press("Name")
        self.assertTrue(next(iter(self.buttons())).startswith("all ·"))
        await self.press("Next")
        self.assertIn("Page 2/2", self.page["text"])
        await self.press("Previous")
        self.assertIn("Page 1/2", self.page["text"])

        await self.send(Message(".ls all"))
        self.assertIn("Search `all`", self.page["text"])
        await self.press(self.button_for("all ·"))
        await self.press("Delete")
        (folder / "all").rename(folder / "old-copy")
        (folder / "all").write_bytes(b"new file")
        await self.press("Delete permanently")
        self.assertIn("item changed", self.page["text"])
        self.assertTrue((folder / "all").is_file())

        await self.press("Back to files")
        await self.press(self.button_for("all ·"))
        await self.press("Delete")
        await self.press("Delete permanently")
        self.assertFalse((folder / "all").exists())
        self.assertTrue((folder / "another.zip").is_file())

    async def test_files_menu_deletes_only_the_confirmed_selection_across_pages(self) -> None:
        folder = self.ctx.config.download_dir
        (folder / "all").write_bytes(b"literal filename")
        for index in range(11):
            (folder / f"file-{index:02}.zip").write_bytes(b"archive")
        bundle = folder / "selected-folder"
        bundle.mkdir()
        (bundle / "part.bin").write_bytes(b"folder contents")

        await self.send(Message(".menu"))
        await self.press("Files")
        await self.press("Select multiple")
        await self.press(self.button_for("☐ all ·"))
        await self.press(self.button_for("☐ file-00.zip"))
        await self.press(self.button_for("✅ file-00.zip"))
        await self.press("Next")
        await self.press(self.button_for("☐ file-10.zip"))
        await self.press(self.button_for("☐ selected-folder/"))
        await self.press("Size")
        self.assertIn("3 selected", self.page["text"])

        await self.press("Delete selected (3)")
        for name in ("all", "file-10.zip", "selected-folder"):
            self.assertIn(f"`{name}`", self.page["text"])
            self.assertTrue((folder / name).exists())
        self.assertNotIn("`file-00.zip`", self.page["text"])
        await self.press("Back")
        self.assertIn("Delete selected (3)", self.buttons())
        await self.press("Delete selected (3)")

        denied = await self.press("Delete permanently", sender_id=7)
        denied.assert_awaited_once_with("Only the userbot owner can use this menu.", alert=True)
        self.assertTrue((folder / "all").exists())
        await self.press("Delete permanently")
        self.assertIn("Deleted 3 of 3 selected items", self.page["text"])
        self.assertEqual(sorted(path.name for path in folder.iterdir()), [
            f"file-{index:02}.zip" for index in range(10)
        ])

    async def test_multiple_deletion_reports_failures_and_skips_replaced_items(self) -> None:
        folder = self.ctx.config.download_dir
        for name in ("busy.zip", "changed.zip", "ready.zip"):
            (folder / name).write_bytes(b"archive")

        await self.send(Message(".ls"))
        await self.press("Select multiple")
        for name in ("busy.zip", "changed.zip", "ready.zip"):
            await self.press(self.button_for(f"☐ {name}"))
        await self.press("Delete selected (3)")
        (folder / "changed.zip").rename(folder / "old.zip")
        (folder / "changed.zip").write_bytes(b"replacement")

        def delete_if_available(download_dir: Path, name: str, *, exact: bool) -> tuple[bool, str]:
            if name == "busy.zip":
                raise PermissionError("File is busy")
            return delete_download(download_dir, name, exact=exact)

        with patch("bot.command_menus.delete_download", side_effect=delete_if_available):
            await self.press("Delete permanently")

        self.assertIn("Deleted 1 of 3 selected items", self.page["text"])
        self.assertIn("`busy.zip` — Could not delete", self.page["text"])
        self.assertIn("`changed.zip` — The item changed", self.page["text"])
        self.assertTrue((folder / "busy.zip").is_file())
        self.assertEqual((folder / "changed.zip").read_bytes(), b"replacement")
        self.assertFalse((folder / "ready.zip").exists())
        await self.press("Back to files")
        self.assertIn("Select multiple", self.buttons())

    async def test_link_creation_and_listing_keep_access_urls_private(self) -> None:
        file_path = self.ctx.config.download_dir / "report.txt"
        file_path.write_bytes(b"report")
        await self.send(Message(".link report.txt"))
        self.assertIn("Default (12h)", self.buttons())
        before = time.time()
        await self.press("30m")
        entries = self.links.list_active(limit=10)
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertGreaterEqual(entry.expires_at, before + 1800)
        url = self.ctx.fileserver.build_url(entry)
        self.assertNotIn(entry.token, self.page["text"])
        owner, message = self.client.send_message.await_args.args
        self.assertEqual(owner, self.ctx.owner_id)
        self.assertIn(url, message)

        command = Message(".links")
        await self.send(command)
        await self.press(self.button_for("report.txt"))
        self.assertNotIn(url, self.page["text"])
        await self.press("Send link privately")
        self.assertIn(url, self.client.send_message.await_args.args[1])

        dashboard = Message(".menu", message_id=10)
        dashboard.delete = AsyncMock()
        posted = Message("Userbot menu", chat_id=dashboard.chat_id, message_id=11)
        self.result.click.return_value = posted
        await self.send(dashboard)
        dashboard.delete.assert_awaited_once_with()
        await self.press("Links")
        await self.press(self.button_for("report.txt"))
        await self.press("Share here")
        self.assertEqual(posted.replies, [])
        await self.press("Share link")
        self.assertEqual(dashboard.replies, [])
        self.assertIn(url, posted.replies[0].raw_text)
        await self.press(self.button_for("report.txt"))
        await self.press("Revoke")
        self.assertTrue(self.links.list_active(limit=10))
        await self.press("Revoke link")
        self.assertEqual(self.links.list_active(limit=10), [])

    async def test_text_link_fallback_is_private(self) -> None:
        file_path = self.ctx.config.download_dir / "report.txt"
        file_path.write_bytes(b"report")
        entry = self.links.create_link(file_path, 2)
        self.client.inline_query.side_effect = RuntimeError("Inline mode is restricted")
        command = Message(".links")
        with self.assertLogs("userbot.inline_menu", level="WARNING"):
            await self.send(command)
        self.assertNotIn(entry.token, command.edits[-1])
        self.assertIn(entry.token, self.client.send_message.await_args.args[1])
        self.assertEqual(self.ctx.inline_menus, {})

        command = Message(".link report.txt")
        with self.assertLogs("userbot.inline_menu", level="WARNING"):
            await self.send(command)
        new_link, = self.links.list_active(limit=1)
        self.assertNotIn(new_link.token, command.edits[-1])
        self.assertIn(new_link.token, self.client.send_message.await_args.args[1])

        self.client.send_message.reset_mock()
        share_command = Message(".link report.txt --ttl 2h --share")
        await self.send(share_command)
        shared_link, = self.links.list_active(limit=1)
        self.assertIn(shared_link.token, share_command.edits[-1])
        self.client.send_message.assert_not_awaited()

    async def test_system_renders_speedtest_progress_and_private_controls(self) -> None:
        async def speedtest(on_stage):
            await on_stage("Testing the download...")
            self.assertIn("Testing the download", self.page["text"])
            return SpeedtestResult(12.0, 20.0, 4.0, 10_000_000, 2_000_000)

        command = Message(".sys")
        command.reply_to = SimpleNamespace(reply_to_top_id=20, reply_to_msg_id=21)
        command.delete = AsyncMock()
        self.result.click.return_value = Message("System Status", chat_id=command.chat_id, message_id=22)
        await self.send(command)
        self.result.click.assert_awaited_once_with(entity=command.chat_id, reply_to=20)
        command.delete.assert_awaited_once_with()
        self.assertIn("Refresh", self.buttons())
        self.assertNotIn("Logs", self.buttons())
        self.assertNotIn("Restart", self.buttons())
        with patch("bot.handlers.run_speedtest", side_effect=speedtest) as measure:
            await self.press("Speed test")
        measure.assert_awaited_once()
        self.assertIn("20.00 Mbps", self.page["text"])

        self.result.click.return_value = Message("System Status", chat_id=42, message_id=2)
        await self.send(Message(".sys", chat_id=42))
        await self.press("Logs")
        await self.press("50 lines")
        self.assertIn("up to 50 lines", self.page["text"])
        await self.press("Back to system")
        await self.press("Restart")
        self.assertFalse(self.ctx.stop_event.is_set())
        await self.press("Restart userbot")
        self.assertTrue(self.ctx.restart_requested)
        self.assertTrue(self.ctx.stop_event.is_set())

    async def test_system_menu_stays_open_if_command_deletion_fails(self) -> None:
        command = Message(".sys")
        command.delete = AsyncMock(side_effect=RuntimeError("Message can't be deleted"))
        self.result.click.return_value = Message("System Status", chat_id=command.chat_id, message_id=2)

        with self.assertLogs("userbot.inline_menu", level="WARNING"):
            await self.send(command)
        command.delete.assert_awaited_once_with()
        self.assertEqual(command.edits, [])
        self.assertIn("System Status", self.page["text"])
        await self.press("Refresh")
        self.assertIn("System Status", self.page["text"])

    async def test_download_options_enqueue_only_after_click(self) -> None:
        url = "https://example.com/" + "video" * 70
        video = Message(f".yt {url}", chat_id=-123)
        await self.send(video)
        menu_message = self.inline_posts[-1]
        self.assertEqual(self.queue.list_history(), [])
        choose = self.buttons()["480p"]
        await self.press(choose)
        await self.press(choose)
        rows = self.queue.list_history()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["retry_cmd"], f"{url} 480")
        self.assertIn("Queued task", menu_message.replies[0].edits[-1])
        self.assertIn("View tasks", self.buttons())

        await self.send(Message(".ytaudio https://youtu.be/example"))
        await self.press("MP3")
        self.assertEqual(self.queue.list_history(1)[0]["retry_cmd"], "https://youtu.be/example mp3")

        self.ctx.mirror = object()
        await self.send(Message(".mirror https://example.com/archive.zip"))
        await self.press("Create direct link")
        await self.press("2h")
        self.assertEqual(self.queue.list_history(1)[0]["retry_cmd"], "https://example.com/archive.zip --ttl 2h")

    async def test_duplicate_downloads_open_one_active_task_per_format(self) -> None:
        url = "https://youtu.be/same"
        first, second = Message(f".yt {url} 720"), Message(f".link {url} --ttl 2h")
        second.delete = AsyncMock()
        await asyncio.gather(self.send(first), self.send(second))
        task, = self.queue.get_active_tasks()
        second.delete.assert_awaited_once_with()
        self.assertEqual(second.edits, [])
        self.assertIn(task.id, self.page["text"])
        self.assertIn("already has this source and format", self.page["text"])
        self.assertIn("Refresh", self.buttons())

        await self.send(Message(f".yt {url}"))
        await self.press("720p (default)")
        self.assertIn(task.id, self.page["text"])
        self.assertEqual(len(self.queue.list_history()), 1)

        await self.send(Message(f".yt {url} 480"))
        await self.send(Message(f".ytaudio {url} mp3"))
        self.assertEqual({row["retry_cmd"] for row in self.queue.list_history()}, {
            f"{url} 720", f"{url} 480", f"{url} mp3",
        })

    async def test_retained_file_survives_restart_and_reuse_with_auto_delete(self) -> None:
        await self.queue.start()
        url = "https://youtu.be/retained"
        path = self.ctx.config.download_dir / "sample.mp4"
        path.write_bytes(b"video")
        with (
            patch("bot.handlers.download_media", return_value=path) as download,
            patch("bot.handlers.upload_files", return_value=1) as upload,
        ):
            await self.send(Message(f".link {url} --ttl 2h", chat_id=42))
            await asyncio.wait_for(self.queue._queue.join(), timeout=5)
            entry, = self.links.list_active(limit=5)
            await self.queue.stop()
            self.queue = TaskQueue(self.ctx.config.db_path, self.ctx.config.temp_dir)
            self.addAsyncCleanup(self.queue.stop)
            self.ctx.queue = self.queue
            await self.queue.start()

            self.ctx.magnet_menu_username = None
            text_offer = Message(f".yt {url} 720")
            await self.send(text_offer)
            self.assertIn("--reuse", text_offer.edits[-1])
            self.assertIn("--fresh", text_offer.edits[-1])
            self.ctx.magnet_menu_username = "menu_bot"

            command = Message(f".yt {url} 720", chat_id=-123)
            command.delete = AsyncMock()
            await self.send(command)
            command.delete.assert_awaited_once_with()
            menu_message = self.inline_posts[-1]
            self.assertIn("Reuse saved file", self.buttons())
            self.assertEqual(len(self.queue.list_history()), 1)
            await self.press("Reuse saved file")
            await asyncio.wait_for(self.queue._queue.join(), timeout=5)
            download.assert_awaited_once()
            self.assertEqual(upload.await_args.args[:2], (self.ctx.client, command.chat_id))
            self.assertEqual(upload.await_args.kwargs["reply_to"], menu_message.replies[0].id)
            self.assertFalse(upload.await_args.kwargs["auto_delete"])
            self.assertEqual(self.links.resolve_request(entry.token, path.name), path)

            await self.send(Message(f".yt {url} 720"))
            path.write_bytes(b"replacement content")
            await self.press("Reuse saved file")
            self.assertIn("no longer available", self.page["text"])
            self.assertEqual(len(self.queue.list_history()), 2)
            download.assert_awaited_once()

    async def test_download_again_fetches_into_a_separate_aria2_folder(self) -> None:
        await self.queue.start()
        self.ctx.mirror = object()
        url = "https://example.com/repeat.zip"
        paths = []

        async def fetch(_client, *, download_dir, **kwargs):
            path = download_dir / "repeat.zip"
            paths.append(path)
            path.write_bytes(b"archive")
            return path

        with (
            patch("bot.handlers.resolve_http_source", side_effect=LinkSource),
            patch("bot.handlers.download_via_aria2", side_effect=fetch),
            patch("bot.handlers.upload_files", return_value=1),
        ):
            await self.send(Message(f".link {url} --ttl 2h", chat_id=42))
            await asyncio.wait_for(self.queue._queue.join(), timeout=5)
            await self.send(Message(f".mirror {url}"))
            await self.press("Upload to Telegram")
            await self.press("Download again")
            await asyncio.wait_for(self.queue._queue.join(), timeout=5)
        self.assertEqual(len(paths), 2)
        self.assertNotEqual(paths[0].parent, paths[1].parent)
        self.assertTrue(paths[0].is_file())
        self.assertFalse(paths[1].parent.exists())

    async def test_mega_folder_lists_files_and_downloads_only_the_file_selected(self) -> None:
        url = "https://mega.nz/folder/Folder01#AAAAAAAAAAAAAAAAAAAAAA"
        files = tuple(MegaFile(f"File{index:04d}", f"file-{index:02d}.zip", 3, ("nested",))
                      for index in range(12))
        folder = MegaFolder("Shared files", files)
        await self.queue.start()

        async def download(share, download_dir, reporter, cancel_event):
            self.assertEqual(share.node, files[10].handle)
            path = download_dir / files[10].name
            path.write_bytes(b"zip")
            return path

        with (
            patch("bot.handlers.list_mega_folder", return_value=folder) as listing,
            patch("bot.handlers.download_mega_file", side_effect=download) as transfer,
        ):
            await self.send(Message(f".link {url}", chat_id=42))
            self.assertIn("Shared files", self.page["text"])
            self.assertIn("Page 1/2", self.page["text"])
            self.assertEqual(self.queue.list_history(), [])
            transfer.assert_not_awaited()
            await self.press("Next")
            self.assertIn("Page 2/2", self.page["text"])
            await self.press("nested/file-10.zip")
            self.assertIn("file-10.zip", self.page["text"])
            self.assertEqual(self.queue.list_history(), [])
            await self.press("2h")
            await asyncio.wait_for(self.queue._queue.join(), timeout=5)
            transfer.assert_awaited_once()
            listing.assert_awaited_once()

        entry, = self.links.list_active(limit=5)
        self.assertEqual(entry.filename, files[10].name)
        self.assertEqual(entry.file_path.read_bytes(), b"zip")
        self.assertEqual(self.queue.list_history(1)[0]["retry_cmd"], f"{url}/file/{files[10].handle} --ttl 2h")

    async def test_mega_folder_text_listing_supports_pages_and_file_ids(self) -> None:
        url = "https://mega.nz/folder/Folder01#AAAAAAAAAAAAAAAAAAAAAA"
        files = tuple(MegaFile(f"File{index:04d}", f"file-{index:02d}.zip", 3) for index in range(11))
        self.ctx.magnet_menu_username = None
        command = Message(f".link {url} --page 2", chat_id=42)
        with patch("bot.handlers.list_mega_folder", return_value=MegaFolder("Shared", files)) as listing:
            await self.send(command)
            self.assertEqual(self.queue.list_history(), [])
            self.assertIn("Page 2/2", command.edits[-1])
            self.assertIn("`File0010`", command.edits[-1])
            self.assertIn("--file <file-id>", command.edits[-1])
            await self.send(Message(f".link {url} --file File0010 --ttl 1d", chat_id=42))
            listing.assert_awaited_once()
        self.assertEqual(self.queue.list_history(1)[0]["retry_cmd"], f"{url}/file/File0010 --ttl 1d")

    async def test_torrent_link_uses_the_original_reply_after_expiry_selection(self) -> None:
        await self.queue.start()
        self.ctx.self_id = 43
        self.ctx.mirror = object()
        torrent = SimpleNamespace(
            document=object(), file=SimpleNamespace(name="sample.torrent", mime_type="application/x-bittorrent"),
            download_media=AsyncMock(return_value=b"torrent attachment"),
        )
        command = Message(".link")
        command.is_reply = True
        command.get_reply_message = AsyncMock(return_value=torrent)
        command.delete = AsyncMock()
        result = self.ctx.config.download_dir / "sample.zip"
        result.write_bytes(b"archive")
        await self.send(command)
        command.delete.assert_awaited_once_with()
        menu_message = self.inline_posts[-1]
        torrent.download_media.assert_not_awaited()
        with patch("bot.handlers.download_via_aria2", return_value=result) as mirror:
            await self.press("1d")
            await asyncio.wait_for(self.queue._queue.join(), timeout=5)
        self.assertEqual(mirror.await_args.kwargs["torrent_bytes"], b"torrent attachment")
        entry, = self.links.list_active(limit=5)
        self.assertIn(entry.token, self.client.send_message.await_args.args[1])
        command.get_reply_message.assert_awaited_once_with()
        self.assertNotIn(entry.token, menu_message.replies[0].edits[-1])
        self.assertIsNone(self.queue.list_history(1)[0]["retry_cmd"])

    async def test_video_upload_uses_a_progress_reply_in_the_command_chat(self) -> None:
        await self.queue.start()
        path = self.ctx.config.download_dir / "sample.mp4"
        path.write_bytes(b"video")
        command = Message(".yt https://youtu.be/sample", chat_id=-123, message_id=7)
        command.delete = AsyncMock()
        with (
            patch("bot.handlers.download_media", return_value=path) as download,
            patch("bot.handlers.upload_files", return_value=1) as upload,
        ):
            await self.send(command)
            command.delete.assert_awaited_once_with()
            menu_message = self.inline_posts[-1]
            await self.press("720p (default)")
            await asyncio.wait_for(self.queue._queue.join(), timeout=5)
        self.assertEqual(download.await_args.kwargs["max_resolution"], 720)
        self.assertEqual(upload.await_args.args[:2], (self.ctx.client, command.chat_id))
        self.assertEqual(upload.await_args.kwargs["reply_to"], menu_message.replies[0].id)
        self.assertEqual(self.queue.list_history(1)[0]["status"], "completed")
        self.assertEqual(self.ctx.pending_progress_deletions, set())
        command.delete.assert_awaited_once_with()

    async def test_batch_keeps_multiline_input_and_opens_tasks(self) -> None:
        self.ctx.mirror = object()
        command = Message(".batch\nhttps://youtu.be/sample\nhttps://example.com/sample.zip")
        command.delete = AsyncMock()
        await self.send(command)
        self.assertIn("2/2 URLs queued", command.edits[-1])
        command.delete.assert_not_awaited()
        self.assertEqual({row["kind"] for row in self.queue.list_history()}, {"yt", "mirror"})
        self.assertEqual(sum(label.startswith("Cancel ") for label in self.buttons()), 2)

    async def test_torrent_mirror_keeps_progress_when_the_tasks_menu_opens(self) -> None:
        self.ctx.mirror = object()
        command = Message(".mirror")
        command.delete = AsyncMock()
        command.get_reply_message = AsyncMock(return_value=SimpleNamespace(
            document=object(), file=SimpleNamespace(name="test.torrent"),
            download_media=AsyncMock(return_value=b"torrent"),
        ))
        await self.send(command)
        command.delete.assert_not_awaited()
        self.assertIn("Queued task", command.edits[-1])
        self.assertIn("Active Tasks", self.page["text"])

    async def test_info_command_and_standalone_inline_preview(self) -> None:
        url = "https://youtu.be/sample"
        metadata = {
            "title": "Sample video", "duration": 125, "formats": [{"height": 480}, {"height": 720}],
            "thumbnail": "https://example.com/image.jpg",
        }
        command = Message(f".info {url}")
        command.delete = AsyncMock()
        with (
            patch("bot.handlers.inspect_metadata", return_value=metadata),
            patch("bot.handlers.InputMediaPhotoExternal", return_value=object()) as photo,
        ):
            await self.send(command)
        command.delete.assert_awaited_once_with()
        self.assertEqual(command.edits, ["Checking media metadata..."])
        self.assertEqual(command.replies, [])
        photo.assert_called_once_with(metadata["thumbnail"])
        self.assertEqual(len(self.inline_posts[-1].replies), 1)
        self.assertIn("Sample video", self.page["text"])
        await self.press("Download video")
        self.assertEqual(set(self.buttons()), {"480p", "720p (default)", "Back"})

        article = Mock(return_value=object())
        inline = SimpleNamespace(sender_id=42, builder=SimpleNamespace(article=article), answer=AsyncMock())
        denied = SimpleNamespace(sender_id=7, answer=AsyncMock())
        with patch("bot.download_menus.inspect_metadata", return_value=metadata) as inspect:
            await handle_info_query(denied, self.ctx, url)
            denied.answer.assert_awaited_once_with([], cache_time=0, private=True)
            inspect.assert_not_called()
            await handle_info_query(inline, self.ctx, url)
        self.assertEqual(article.call_args.args, ("Sample video",))
        self.assertIn("2m 5s", article.call_args.kwargs["text"])
        self.thumbnail.assert_called_once_with(
            url="https://example.com/image.jpg", size=0, mime_type="image/jpeg", attributes=[],
        )
        inline.answer.assert_awaited_once_with([article.return_value], cache_time=0, private=True)

    async def test_dashboard_shows_queue_state_and_toggles_queue(self) -> None:
        await self.send(Message(".menu"))
        self.assertIn("Queue: `running`", self.page["text"])
        self.assertIn("Storage:", self.page["text"])
        self.assertIn("Pause queue", self.buttons())
        await self.press("Pause queue")
        self.assertTrue(self.queue.paused)
        self.assertIn("Queue: `paused`", self.page["text"])
        self.assertIn("Resume queue", self.buttons())
        await self.press("Resume queue")
        self.assertFalse(self.queue.paused)
        self.assertIn("Pause queue", self.buttons())

    async def test_file_page_upload_and_info_buttons(self) -> None:
        folder = self.ctx.config.download_dir
        clip = folder / "clip.mp4"
        clip.write_bytes(b"video-bytes")
        await self.send(Message(".ls"))
        await self.press(self.button_for("clip.mp4 ·"))
        self.assertIn("Upload to Telegram", self.buttons())
        self.assertIn("Info", self.buttons())
        meta = SimpleNamespace(width=1280, height=720, duration=95)
        with patch("bot.command_menus.probe_video", AsyncMock(return_value=meta)) as probe:
            await self.press("Info")
        probe.assert_awaited_once()
        self.assertIn("1280x720", self.page["text"])
        self.assertIn("1m 35s", self.page["text"])
        self.assertIn("11 B", self.page["text"])
        await self.press("Back")
        await self.press(self.button_for("clip.mp4 ·"))
        with patch("bot.handlers.upload_files", return_value=1) as upload:
            await self.press("Upload to Telegram")
            self.assertIn("Queued upload", self.page["text"])
            row = self.queue.list_history(1)[0]
            self.assertEqual(row["kind"], "upload")
            self.assertEqual(row["source"], "clip.mp4")
            await self.queue.start()
            await asyncio.wait_for(self.queue._queue.join(), timeout=5)
        upload.assert_awaited_once()
        self.assertTrue(clip.exists())

    async def test_task_page_auto_refreshes_while_a_task_runs(self) -> None:
        release = asyncio.Event()

        async def runner(_task):
            await release.wait()
            return "done"

        task = self.queue.submit("mirror", "https://example.com/big.iso", runner)
        await self.send(Message(".status"))
        self.assertIn(f"Details {task.id}", self.buttons())
        self.assertIn(f"Cancel {task.id}", self.buttons())
        self.assertIn("Pause queue", self.buttons())
        with patch("bot.inline_menu.AUTO_REFRESH_SECONDS", 0.01):
            await self.press("Refresh")
            task.snapshot = ProgressSnapshot("download", "big.iso", 50, 100, speed=10, eta=5)
            for _ in range(100):
                if "50.0%" in self.page["text"]:
                    break
                await asyncio.sleep(0.01)
        self.assertIn("50.0%", self.page["text"])
        ok, _ = await self.queue.cancel(task.id)
        self.assertTrue(ok)
        menu, = self.ctx.inline_menus.values()
        if menu.refresh_task is not None:
            menu.refresh_task.cancel()
            await asyncio.gather(menu.refresh_task, return_exceptions=True)

    async def test_task_detail_get_link_for_completed_link_task(self) -> None:
        await self.queue.start()
        self.ctx.mirror = object()
        hold = asyncio.Event()
        started = asyncio.Event()

        async def fetch(_client, *, download_dir, **_kwargs):
            path = Path(download_dir) / "movie.zip"
            path.write_bytes(b"zip")
            started.set()
            await hold.wait()
            return path

        command = Message(".link https://example.com/movie.zip --ttl 2h", chat_id=42)
        with (
            patch("bot.handlers.resolve_http_source", side_effect=LinkSource),
            patch("bot.handlers.download_via_aria2", side_effect=fetch),
        ):
            await self.send(command)
            await asyncio.wait_for(started.wait(), timeout=5)
            task, = self.queue.get_active_tasks()
            await self.send(Message(".status", chat_id=42))
            await self.press(f"Details {task.id}")
            self.assertIn(task.id, self.page["text"])
            self.assertIn("Cancel", self.buttons())
            self.assertIn("Pause queue", self.buttons())
            self.assertNotIn("Get link", self.buttons())
            hold.set()
            await asyncio.wait_for(self.queue._queue.join(), timeout=5)
            await self.press("Refresh")
        self.assertIn("completed", self.page["text"])
        self.assertIn("Get link", self.buttons())
        await self.press("Get link")
        entries = self.links.list_active(limit=5)
        self.assertEqual(len(entries), 2)
        self.assertTrue(any(entry.token in self.page["text"] for entry in entries))
        self.assertIn("Back to task", self.buttons())

    async def test_menu_expiry_waits_while_tasks_are_active(self) -> None:
        command = Message(".menu")
        command.delete = AsyncMock()
        posted = Message("Userbot menu", chat_id=command.chat_id, message_id=2)
        posted.delete = AsyncMock()
        self.result.click.return_value = posted
        release = asyncio.Event()

        async def runner(_task):
            await release.wait()
            return "done"

        task = self.queue.submit("mirror", "https://example.com/big.iso", runner)
        with patch("bot.inline_menu.MENU_IDLE_TIMEOUT_SECONDS", 0.01):
            await self.send(command)
            menu, = self.ctx.inline_menus.values()
            await asyncio.sleep(0.05)
            self.assertIn(menu.menu_id, self.ctx.inline_menus)
            posted.delete.assert_not_awaited()
            release.set()
            await self.queue.start()
            await asyncio.wait_for(self.queue._queue.join(), timeout=5)
            for _ in range(100):
                if not self.ctx.inline_menus:
                    break
                await asyncio.sleep(0.01)
        self.assertEqual(task.status, "completed")
        self.assertEqual(self.ctx.inline_menus, {})
        posted.delete.assert_awaited_once_with()

    async def test_delegated_user_uses_download_menu_and_scope(self) -> None:
        self.ctx.command_grants.update(71, {"yt"}, grant=True)
        await self.queue.start()

        async def fetch(_url, *, download_dir, **_kwargs):
            path = Path(download_dir) / "video.mp4"
            path.write_bytes(b"video")
            return path

        command = Message(".yt https://youtu.be/shared", chat_id=71)
        command.sender_id = 71
        with (
            patch("bot.handlers.download_media", side_effect=fetch) as download,
            patch("bot.handlers.upload_files", return_value=1) as upload,
        ):
            await self.send(command)
            self.assertIn("720p (default)", self.buttons())
            denied = await self.press("720p (default)", sender_id=42)
            denied.assert_awaited_once_with("This menu belongs to another user.", alert=True)
            await self.press("720p (default)", sender_id=71)
            await asyncio.wait_for(self.queue._queue.join(), timeout=5)
        self.assertIsNone(download.await_args.kwargs["cookies_file"])
        self.assertEqual(upload.await_args.args[1], 71)
        row = self.queue.list_history(1)[0]
        self.assertEqual(row["status"], "completed")
        task = next(iter(self.queue._tasks.values()))
        self.assertEqual((task.scope.user_id, task.scope.chat_id), (71, 71))

    async def test_history_actions_upload_link_and_error(self) -> None:
        await self.queue.start()
        self.ctx.mirror = object()

        async def fake_download(_mirror, *, download_dir, **_kwargs):
            path = Path(download_dir) / "saved.bin"
            path.write_bytes(b"saved")
            return path

        with (
            patch("bot.handlers.resolve_http_source", side_effect=LinkSource),
            patch("bot.handlers.download_via_aria2", side_effect=fake_download),
        ):
            await self.send(Message(".link https://example.com/saved.bin --ttl 2h", chat_id=42))
            await asyncio.wait_for(self.queue._queue.join(), timeout=5)
        completed = next(row for row in self.queue.list_history(5) if row["kind"] == "link")
        self.assertEqual(completed["status"], "completed")

        async def failing(_task):
            raise RuntimeError("disk exploded")

        failed = self.queue.submit("yt", "https://youtu.be/bad", failing, retry_cmd="https://youtu.be/bad 720")
        with self.assertLogs("userbot.queue", level="ERROR"):
            await asyncio.wait_for(self.queue._queue.join(), timeout=5)
        self.assertEqual(failed.status, "failed")

        await self.send(Message(".history 5", chat_id=42))
        await self.press(f"Error {failed.id}")
        self.assertIn("disk exploded", self.page["text"])
        await self.press("Back to history")
        await self.press(f"Link {completed['id']}")
        self.assertIn("Default (12h)", self.buttons())
        await self.press("2h")
        self.assertIn("https://dl.example.com/", self.page["text"])
        self.assertIn("Back to files", self.buttons())

        await self.send(Message(".history 5", chat_id=42))
        with patch("bot.handlers.upload_files", return_value=1) as upload:
            await self.press(f"Upload {completed['id']}")
            await asyncio.wait_for(self.queue._queue.join(), timeout=5)
        upload.assert_awaited_once()
        self.assertIn("Queued upload", self.page["text"])

    async def test_inline_search_for_files_and_youtube(self) -> None:
        folder = self.ctx.config.download_dir
        (folder / "clip-one.mp4").write_bytes(b"12345")
        (folder / "song.mp3").write_bytes(b"123")

        def make_article(*args, **kwargs):
            return SimpleNamespace(args=args, kwargs=kwargs)

        article = Mock(side_effect=make_article)
        event = SimpleNamespace(sender_id=42, builder=SimpleNamespace(article=article), answer=AsyncMock())
        await handle_file_query(event, self.ctx, "clip")
        results = event.answer.await_args.args[0]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].args[0], "clip-one.mp4")
        self.assertEqual(results[0].kwargs["description"], "5 B")

        denied = SimpleNamespace(sender_id=7, builder=SimpleNamespace(article=article), answer=AsyncMock())
        await handle_file_query(denied, self.ctx, "clip")
        denied.answer.assert_awaited_once_with([], cache_time=0, private=True)

        found = [{"title": "Demo video", "url": "https://www.youtube.com/watch?v=abc", "duration": 65}]
        with patch("bot.inline_search.search_youtube", AsyncMock(return_value=found)) as search:
            await handle_yt_query(event, self.ctx, "demo")
        search.assert_awaited_once_with("demo", limit=5)
        yt_results = event.answer.await_args.args[0]
        self.assertEqual(len(yt_results), 1)
        self.assertEqual(yt_results[0].args[0], "Demo video")
        self.assertEqual(yt_results[0].kwargs["description"], "1m 5s")
        self.assertIn("https://www.youtube.com/watch?v=abc", yt_results[0].kwargs["text"])

        for query in ("file report", "yt demo song", "info https://youtu.be/x", "menu:0123456789abcdef"):
            self.assertIsNotNone(re.fullmatch(INLINE_QUERY_PATTERN, query), query)

    async def test_batch_tasks_show_their_batch_label_in_progress(self) -> None:
        self.ctx.mirror = object()
        await self.send(Message(".batch\nhttps://youtu.be/one\nhttps://example.com/two.zip", chat_id=42))
        labels = {task.id: task.batch_label for task in self.queue.get_active_tasks()}
        self.assertEqual(sorted(labels.values()), ["1/2", "2/2"])
        status = self.queue.format_status_text()
        self.assertIn("Batch: `1/2`", status)
        self.assertIn("Batch: `2/2`", status)

    async def test_status_reactions_are_best_effort(self) -> None:
        sent = []

        async def client(request):
            sent.append(request)
            return True

        ctx = SimpleNamespace(client=client, owner_id=42)
        event = SimpleNamespace(id=9, get_input_chat=AsyncMock(return_value="peer"))
        modules = {
            "telethon": SimpleNamespace(),
            "telethon.tl": SimpleNamespace(),
            "telethon.tl.functions": SimpleNamespace(),
            "telethon.tl.functions.messages": SimpleNamespace(SendReactionRequest=lambda **kwargs: kwargs),
            "telethon.tl.types": SimpleNamespace(ReactionEmoji=lambda **kwargs: kwargs),
        }
        with patch.dict(sys.modules, modules):
            await set_message_reaction(ctx, event, "✅")
        self.assertEqual(sent[0]["msg_id"], 9)
        self.assertEqual(sent[0]["peer"], "peer")
        self.assertEqual(sent[0]["reaction"], [{"emoticon": "✅"}])
        await set_message_reaction(SimpleNamespace(client=None, owner_id=42), event, "❌")

    async def test_menu_shows_custom_photo_and_gif_with_buttons(self) -> None:
        data_dir = self.ctx.config.data_dir
        data_dir.mkdir(parents=True, exist_ok=True)
        photo_file = data_dir / "menu-media.jpg"
        photo_file.write_bytes(b"jpeg")
        await self.send(Message(".menu", chat_id=42))
        self.assertEqual(self.page["kind"], "photo")
        self.assertEqual(self.page["args"][0], str(photo_file))
        self.assertIn("Userbot menu", self.page["text"])
        self.assertIn("Tasks", self.buttons())
        self.assertIn("Pause queue", self.buttons())

        command = Message(".menuimage", chat_id=42)
        command.get_reply_message = AsyncMock(return_value=MenuImageReply(b"GIF89a", mime_type="image/gif"))
        await self.send(command)
        self.assertIn("saved", command.edits[-1])
        gif_file = data_dir / "menu-media.gif"
        self.assertTrue(gif_file.is_file())
        self.assertFalse(photo_file.exists())

        await self.send(Message(".menu", chat_id=42))
        self.assertEqual(self.page["kind"], "document")
        self.assertEqual(self.page["args"][0], str(gif_file))
        self.assertEqual(self.page["type"], "gif")
        self.assertEqual(self.page["mime_type"], "image/gif")
        self.assertIn("Userbot menu", self.page["text"])
        self.assertIn("Tasks", self.buttons())

        photo_command = Message(".menuimage", chat_id=42)
        photo_command.get_reply_message = AsyncMock(return_value=MenuImageReply(
            b"jpeg", mime_type="image/jpeg", photo=object(), name="photo.jpg",
        ))
        await self.send(photo_command)
        self.assertTrue(photo_file.is_file())
        self.assertFalse(gif_file.exists())

        clear_command = Message(".menuimage clear", chat_id=42)
        await self.send(clear_command)
        self.assertIn("cleared", clear_command.edits[-1])
        self.assertFalse(photo_file.exists())
        await self.send(Message(".menu", chat_id=42))
        self.assertEqual(self.page["kind"], "article")
        self.assertIn("Userbot menu", self.page["text"])

    async def test_media_dashboard_swaps_messages_between_photo_and_text(self) -> None:
        data_dir = self.ctx.config.data_dir
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "menu-media.jpg").write_bytes(b"jpeg")
        await self.send(Message(".menu", chat_id=42))
        self.assertEqual(self.page["kind"], "photo")
        photo_posted = self.inline_posts[-1]
        photo_posted.delete = AsyncMock()
        menu, = self.ctx.inline_menus.values()
        self.assertTrue(menu.media_message)

        await self.press("Help")
        self.assertEqual(self.page["kind"], "article")
        self.assertIn("Command Help", self.page["text"])
        self.assertEqual(len(self.inline_posts), 2)
        photo_posted.delete.assert_awaited_once_with()
        self.assertIs(menu.message, self.inline_posts[-1])
        self.assertIs(menu.origin, self.inline_posts[-1])
        self.assertFalse(menu.media_message)
        self.assertIsNone(menu.event)

        text_posted = self.inline_posts[-1]
        text_posted.delete = AsyncMock()
        await self.press("Menu")
        self.assertEqual(self.page["kind"], "photo")
        self.assertIn("Userbot menu", self.page["text"])
        self.assertEqual(len(self.inline_posts), 3)
        text_posted.delete.assert_awaited_once_with()
        self.assertTrue(menu.media_message)
        self.assertIn("Tasks", self.buttons())

        posts = len(self.inline_posts)
        await self.press("Pause queue")
        self.assertEqual(len(self.inline_posts), posts)
        self.assertTrue(self.queue.paused)
        self.assertIn("paused", self.page["text"])
        self.assertIn("Resume queue", self.buttons())

    async def test_menuimage_requires_saved_messages_and_a_reply(self) -> None:
        wrong_chat = Message(".menuimage", chat_id=99)
        wrong_chat.get_reply_message = AsyncMock()
        await self.send(wrong_chat)
        self.assertIn("Saved Messages", wrong_chat.edits[-1])
        wrong_chat.get_reply_message.assert_not_awaited()

        no_reply = Message(".menuimage", chat_id=42)
        await self.send(no_reply)
        self.assertIn("Reply to a photo or GIF", no_reply.edits[-1])

        wrong_type = Message(".menuimage", chat_id=42)
        wrong_type.get_reply_message = AsyncMock(return_value=MenuImageReply(
            b"pdf", mime_type="application/pdf", name="doc.pdf",
        ))
        await self.send(wrong_type)
        self.assertIn("Reply to a photo or GIF", wrong_type.edits[-1])

        too_big = Message(".menuimage", chat_id=42)
        too_big.get_reply_message = AsyncMock(return_value=MenuImageReply(
            b"png", mime_type="image/png", name="big.png", size=MAX_MENU_MEDIA_BYTES + 1,
        ))
        await self.send(too_big)
        self.assertIn("10 MB", too_big.edits[-1])

        clear_empty = Message(".menuimage clear", chat_id=42)
        await self.send(clear_empty)
        self.assertIn("No custom menu image", clear_empty.edits[-1])

        extra = Message(".menuimage please", chat_id=42)
        await self.send(extra)
        self.assertIn("menuimage clear", extra.edits[-1])

    async def test_menu_media_setting_and_resolution_order(self) -> None:
        root = self.ctx.config.download_dir
        data_dir = self.ctx.config.data_dir
        data_dir.mkdir(parents=True, exist_ok=True)
        banner = root / "banner.png"
        banner.write_bytes(b"png")
        config = Config.load(environ={
            "API_ID": "123", "API_HASH": "test",
            "DOWNLOAD_DIR": str(root), "DATA_DIR": str(data_dir),
            "MENU_MEDIA": str(banner), "LINK_TTL_HOURS": "12",
        })
        self.assertEqual(config.menu_media, str(banner))
        self.assertEqual(resolve_menu_media(config), banner)

        ignored = root / "notes.txt"
        ignored.write_bytes(b"text")
        bad_config = Config.load(environ={
            "API_ID": "123", "API_HASH": "test",
            "DOWNLOAD_DIR": str(root), "DATA_DIR": str(data_dir),
            "MENU_MEDIA": str(ignored), "LINK_TTL_HOURS": "12",
        })
        self.assertIsNone(resolve_menu_media(bad_config))

        saved = data_dir / "menu-media.gif"
        saved.write_bytes(b"gif")
        self.assertEqual(resolve_menu_media(config), saved)

    async def test_media_failure_falls_back_to_text_dashboard(self) -> None:
        data_dir = self.ctx.config.data_dir
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "menu-media.jpg").write_bytes(b"jpeg")
        with (
            patch("bot.inline_menu._media_result", AsyncMock(side_effect=RuntimeError("upload failed"))),
            self.assertLogs("userbot.inline_menu", level="WARNING"),
        ):
            await self.send(Message(".menu", chat_id=42))
        self.assertEqual(self.page["kind"], "article")
        self.assertIn("Userbot menu", self.page["text"])
        self.assertIn("Tasks", self.buttons())
        menu, = self.ctx.inline_menus.values()
        self.assertFalse(menu.media_message)
