"""Exercise command grants and task isolation through message dispatch."""

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot.config import Config
from bot.handlers import AppContext, dispatch_message
from bot.mirror import TorrentFile
from bot.queue import TaskQueue


OWNER = 42
ALICE = 71
BOB = 72
GROUP = -100
MIRROR_URL = "https://example.com/archive.zip"


class CommandAccessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        self.config = Config.load(environ={
            "API_ID": "123",
            "API_HASH": "test",
            "DATA_DIR": str(folder / "data"),
            "DOWNLOAD_DIR": str(folder / "downloads"),
            "AUTO_DELETE": "false",
            "MIN_FREE_GB": "0",
        })
        self.queue = TaskQueue(self.config.db_path, self.config.temp_dir)
        self.queue.init_db()
        self.ctx = self.make_context()

    def make_context(self) -> AppContext:
        return AppContext(
            config=self.config, owner_id=OWNER, self_id=OWNER, started_at=time.monotonic(),
            client=SimpleNamespace(inline_query=AsyncMock()), queue=self.queue, mirror=object(),
            magnet_menu_username="menu_bot",
        )

    async def send(
        self, text: str, *, sender: int = OWNER, chat: int | None = None, reply=None, handled: bool = True,
    ) -> SimpleNamespace:
        response = SimpleNamespace(edit=AsyncMock())
        event = SimpleNamespace(
            sender_id=sender, chat_id=sender if chat is None else chat, id=100, raw_text=text,
            is_reply=reply is not None, get_reply_message=AsyncMock(return_value=reply),
            edit=AsyncMock(), reply=AsyncMock(return_value=response),
        )
        self.assertEqual(await dispatch_message(event, self.ctx), handled)
        if sender != OWNER:
            event.edit.assert_not_awaited()
        if not handled:
            event.reply.assert_not_awaited()
        return event

    def feedback(self, event: SimpleNamespace) -> str:
        if event.edit.await_args:
            return event.edit.await_args.args[0]
        response = event.reply.return_value
        if response.edit.await_args:
            return response.edit.await_args.args[0]
        return event.reply.await_args.args[0]

    async def start_queue(self) -> None:
        await self.queue.start()
        self.addAsyncCleanup(self.queue.stop)

    async def wait_for_downloads(self) -> None:
        await asyncio.wait_for(self.queue._queue.join(), timeout=5)

    async def test_owner_can_grant_list_and_revoke_persistent_permissions(self) -> None:
        await self.send(".ping", sender=ALICE, handled=False)
        grant = await self.send(".grant .mirror, ping", reply=SimpleNamespace(sender_id=ALICE))
        self.assertIn("`.mirror`, `.ping`", self.feedback(grant))
        await self.send(f".grant {ALICE} yt restart")

        self.ctx = self.make_context()
        self.ctx.magnet_menu_username = None
        self.ctx.client.get_entity = AsyncMock(return_value=SimpleNamespace(id=ALICE, first_name="Alice"))
        roster = self.feedback(await self.send(".access"))
        self.assertIn(f"`{ALICE}` · `Alice`\n`.mirror`, `.ping`", roster)
        self.assertIn("`.revoke <user_id> [commands]`", roster)
        self.assertIn("Use `.mirror", self.feedback(await self.send(".mirror", sender=ALICE)))
        self.assertIn("Pong!", self.feedback(await self.send(".ping", sender=ALICE)))
        await self.send(".yt", sender=ALICE, handled=False)
        await self.send(f".grant {BOB} mirror", sender=ALICE, handled=False)
        await self.send(".access", sender=ALICE, handled=False)
        await self.send(".restart", sender=ALICE, handled=False)
        await self.send(".mirror", sender=BOB, handled=False)

        await self.send(f".revoke {ALICE} mirror")
        await self.send(".mirror", sender=ALICE, handled=False)
        await self.send(".ping", sender=ALICE)
        await self.send(".revoke", reply=SimpleNamespace(sender_id=ALICE))
        await self.send(".ping", sender=ALICE, handled=False)

    async def test_mirror_upload_and_saved_copy_stay_in_the_request_scope(self) -> None:
        await self.send(f".grant {ALICE} mirror")
        await self.send(f".grant {BOB} mirror")
        await self.start_queue()

        async def fetch(_client, *, download_dir, **_options):
            path = download_dir / "archive.zip"
            path.write_bytes(b"sample archive")
            return path

        with (
            patch("bot.handlers.download_via_aria2", side_effect=fetch) as download,
            patch("bot.handlers.upload_files", return_value=1) as upload,
        ):
            await self.send(f".mirror {MIRROR_URL} --fresh")
            await self.wait_for_downloads()
            mirror = await self.send(f".mirror {MIRROR_URL}", sender=ALICE, chat=GROUP)
            await self.wait_for_downloads()
            self.assertIn("Completed task", self.feedback(mirror))
            self.assertEqual(upload.await_args.args[1], GROUP)
            self.assertEqual(upload.await_args.kwargs["reply_to"], mirror.id)
            self.assertNotEqual(
                download.await_args_list[0].kwargs["download_dir"],
                download.await_args_list[1].kwargs["download_dir"],
            )

            for sender, chat in [(BOB, GROUP), (ALICE, ALICE)]:
                with self.subTest(sender=sender, chat=chat):
                    result = await self.send(f".mirror {MIRROR_URL} --reuse", sender=sender, chat=chat)
                    self.assertIn("saved copy is no longer available", self.feedback(result))
            reuse = await self.send(f".mirror {MIRROR_URL} --reuse", sender=ALICE, chat=GROUP)
            await self.wait_for_downloads()
            self.assertIn("Completed task", self.feedback(reuse))
            self.assertEqual(download.await_count, 2)
            self.assertEqual(upload.await_count, 3)
            self.ctx.client.inline_query.assert_not_awaited()

    async def test_mirror_reply_uses_the_original_torrent_message(self) -> None:
        await self.send(f".grant {ALICE} mirror")
        await self.start_queue()
        attachment = SimpleNamespace(
            document=object(), file=SimpleNamespace(name="sample.torrent"),
            download_media=AsyncMock(return_value=b"torrent metadata"),
        )

        async def fetch(_client, *, download_dir, **_options):
            path = download_dir / "sample.bin"
            path.write_bytes(b"sample")
            return path

        with (
            patch("bot.handlers.download_via_aria2", side_effect=fetch) as download,
            patch("bot.handlers.upload_files", return_value=1),
        ):
            event = await self.send(".mirror", sender=ALICE, reply=attachment)
            await self.wait_for_downloads()
            attachment.download_media.assert_awaited_once_with(file=bytes)
            self.assertEqual(download.await_args.kwargs["torrent_bytes"], b"torrent metadata")
            self.assertIn("Completed task", self.feedback(event))

    async def test_only_the_requester_can_use_delegated_magnet_controls(self) -> None:
        await self.send(f".grant {ALICE} mirror")
        await self.send(f".grant {BOB} mirror")
        await self.start_queue()
        selecting = asyncio.Event()

        async def fetch(_client, *, download_dir, choose_files, **_options):
            path = download_dir / "sample.bin"
            selecting.set()
            chosen = await choose_files([TorrentFile(1, path, 6)])
            self.assertEqual(chosen, {1})
            path.write_bytes(b"sample")
            return download_dir

        with (
            patch("bot.handlers.download_via_aria2", side_effect=fetch),
            patch("bot.handlers.upload_files", return_value=1),
        ):
            magnet = await self.send(".mirror magnet:?xt=urn:btih:test", sender=ALICE, chat=GROUP)
            await asyncio.wait_for(selecting.wait(), timeout=5)
            task = self.queue.get_active_tasks()[0]
            self.assertIn(".select", self.feedback(magnet))
            status = await self.send(".status", sender=ALICE, chat=GROUP)
            self.assertIn(task.id, self.feedback(status))
            other_status = await self.send(".status", sender=BOB, chat=GROUP)
            self.assertNotIn(task.id, self.feedback(other_status))
            other_files = await self.send(f".files {task.id}", sender=ALICE)
            self.assertNotIn("sample.bin", self.feedback(other_files))
            other_selection = await self.send(f".select {task.id} all", sender=BOB, chat=GROUP)
            self.assertIn("no longer waiting", self.feedback(other_selection))
            other_cancel = await self.send(f".cancel {task.id}", sender=BOB, chat=GROUP)
            self.assertIn("was not found", self.feedback(other_cancel))
            self.assertTrue(self.ctx.magnet_selections[task.id].pending)
            files = await self.send(f".files {task.id}", sender=ALICE, chat=GROUP)
            self.assertIn("sample.bin", self.feedback(files))
            await self.send(f".select {task.id} 1", sender=ALICE, chat=GROUP)
            await self.wait_for_downloads()
            self.assertEqual(task.status, "completed")
            self.ctx.client.inline_query.assert_not_awaited()

    async def test_delegated_media_uses_its_granted_commands_and_skips_saved_cookies(self) -> None:
        await self.send(f".grant {ALICE} yt info")
        self.config.managed_youtube_cookies_file.write_text("owner cookies", encoding="utf-8")
        await self.start_queue()
        url = "https://youtu.be/sample"

        async def fetch(_url, *, download_dir, **_options):
            path = download_dir / "video.mp4"
            path.write_bytes(b"video")
            return path

        with (
            patch("bot.handlers.inspect_metadata", return_value={"title": "Example"}) as inspect,
            patch("bot.handlers.download_media", side_effect=fetch) as download,
            patch("bot.handlers.upload_files", return_value=1),
        ):
            info = await self.send(f".info {url}", sender=ALICE)
            self.assertIn("Example", self.feedback(info))
            inspect.assert_awaited_once_with(url, cookies_file=None)
            await self.send(f".ytaudio {url}", sender=ALICE, handled=False)
            video = await self.send(f".yt {url} 480", sender=ALICE)
            await self.wait_for_downloads()
            self.assertIn("Completed task", self.feedback(video))
            self.assertIsNone(download.await_args.kwargs["cookies_file"])
            self.ctx.client.inline_query.assert_not_awaited()
