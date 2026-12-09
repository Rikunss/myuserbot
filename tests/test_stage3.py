"""Stage 3 tests for aria2 mirroring, storage checks, .ls, .del, and file splitting."""

from __future__ import annotations

import asyncio
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bot.config import Config
from bot.handlers import AppContext, dispatch_message
from bot.magnet_menu import MagnetSelection, handle_magnet_button, handle_magnet_query
from bot.media import prepare_upload_paths, split_file
from bot.mirror import Aria2Client, TorrentFile, download_via_aria2
from bot.queue import TaskQueue
from bot.storage import check_min_free_space, delete_download, list_downloads, resolve_safe_download_path


class FakeEvent:
    def __init__(self, sender_id: int, raw_text: str, chat_id: int = 100, msg_id: int = 1, reply=None) -> None:
        self.sender_id = sender_id
        self.raw_text = raw_text
        self.chat_id = chat_id
        self.id = msg_id
        self.edits: list[str] = []
        self._reply = reply

    async def edit(self, text: str) -> None:
        self.edits.append(text)

    async def get_reply_message(self):
        return self._reply


class FakeClient:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_file(self, chat_id: int, **kwargs):
        self.sent.append({"chat_id": chat_id, **kwargs})
        return True


class Stage3Tests(unittest.IsolatedAsyncioTestCase):
    async def test_split_file_reassembly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "big.bin"
            # A 2.5 MB file with a 1 MB limit splits into three parts.
            payload = (b"A" * 1024 * 1024) + (b"B" * 1024 * 1024) + (b"C" * 512 * 1024)
            src.write_bytes(payload)

            parts = await split_file(src, upload_limit_mb=1, output_dir=tmp_path / "parts")
            self.assertEqual(len(parts), 3)
            self.assertEqual([p.name for p in parts], ["big.bin.part001", "big.bin.part002", "big.bin.part003"])
            reassembled = b"".join(p.read_bytes() for p in parts)
            self.assertEqual(reassembled, payload)

    def test_storage_ls_del_and_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dl_dir = tmp_path / "dl"
            dl_dir.mkdir()
            outside = tmp_path / "secret.txt"
            outside.write_text("keep this file", encoding="utf-8")

            f1 = dl_dir / "ubuntu.iso"
            f1.write_bytes(b"123456")
            sub = dl_dir / "folder"
            sub.mkdir()
            (sub / "a.bin").write_bytes(b"abcd")

            entries, _ = list_downloads(dl_dir)
            self.assertEqual(len(entries), 2)

            # Reject path traversal.
            self.assertIsNone(resolve_safe_download_path(dl_dir, "../secret.txt"))
            ok_bad, _ = delete_download(dl_dir, "../secret.txt")
            self.assertFalse(ok_bad)
            self.assertTrue(outside.exists())

            ok_one, _ = delete_download(dl_dir, "ubuntu.iso")
            self.assertTrue(ok_one)
            self.assertFalse(f1.exists())

            ok_all, _ = delete_download(dl_dir, "all")
            self.assertTrue(ok_all)
            entries_after, _ = list_downloads(dl_dir)
            self.assertEqual(entries_after, [])

    def test_list_downloads_filters_and_sorts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dl_dir = Path(tmp)
            for name, size, modified in (
                ("Film A.mp4", 3, 1_700_000_200),
                ("film B.mkv", 9, 1_700_000_100),
                ("Film C.mp4", 3, 1_700_000_200),
                ("Film part.aria2", 20, 1_700_000_300),
                ("music.mp3", 15, 1_700_000_400),
            ):
                item = dl_dir / name
                item.write_bytes(b"x" * size)
                os.utime(item, (modified, modified))

            by_size, _ = list_downloads(dl_dir, query="FILM", sort_by="size")
            self.assertEqual(
                by_size,
                [("film B.mkv", 9, False), ("Film A.mp4", 3, False), ("Film C.mp4", 3, False)],
            )

            by_date, _ = list_downloads(dl_dir, query="fiLM", sort_by="date")
            self.assertEqual([name for name, _, _ in by_date], ["Film A.mp4", "Film C.mp4", "film B.mkv"])

    async def test_ls_dispatch_filters_sorts_and_paginates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dl_dir = tmp_path / "dl"
            dl_dir.mkdir()
            for size in range(1, 13):
                (dl_dir / f"film-{size:02d}.mp4").write_bytes(b"x" * size)
            (dl_dir / "music.mp3").write_bytes(b"x" * 100)
            cfg = Config.load(
                environ={
                    "API_ID": "123",
                    "API_HASH": "hash",
                    "DATA_DIR": str(tmp_path / "data"),
                    "DOWNLOAD_DIR": str(dl_dir),
                }
            )
            ctx = AppContext(config=cfg, owner_id=42, started_at=time.monotonic())

            page_two = FakeEvent(sender_id=42, raw_text=".ls FILM --sort size --page 2")
            self.assertTrue(await dispatch_message(page_two, ctx))
            result = page_two.edits[-1]
            self.assertIn("Page 2/2", result)
            names = [line.split("`")[1] for line in result.splitlines() if line.startswith("• ")]
            self.assertEqual(names, ["film-02.mp4", "film-01.mp4"])

            page_three = FakeEvent(sender_id=42, raw_text=".ls FILM --sort size --page 3")
            self.assertTrue(await dispatch_message(page_three, ctx))
            self.assertIn("Page out of range", page_three.edits[-1])

    async def test_min_free_space_rejects_mirror_when_insufficient(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = Config.load(
                environ={
                    "API_ID": "123",
                    "API_HASH": "hash",
                    "DATA_DIR": str(tmp_path / "data"),
                    "DOWNLOAD_DIR": str(tmp_path / "dl"),
                    "MIN_FREE_GB": "999999",  # Deliberately exceeds the disk capacity.
                }
            )
            queue = TaskQueue(cfg.db_path, cfg.temp_dir)
            await queue.start()
            mirror = Aria2Client(port=6800, secret="sec", download_dir=cfg.download_dir)
            ctx = AppContext(config=cfg, owner_id=42, started_at=time.monotonic(), queue=queue, mirror=mirror)
            try:
                evt = FakeEvent(sender_id=42, raw_text=".mirror https://example.com/file.zip")
                await dispatch_message(evt, ctx)
                self.assertTrue(any("Not enough free space" in e for e in evt.edits))
                self.assertEqual(queue.get_active_tasks(), [])
            finally:
                await queue.stop()

    async def test_aria2_magnet_followed_by_and_ls_del_handlers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dl_dir = tmp_path / "dl"
            dl_dir.mkdir()
            final_file = dl_dir / "distro.iso"
            final_file.write_bytes(b"X" * (2 * 1024 * 1024 + 100))

            mirror = Aria2Client(port=6800, secret="sec", download_dir=dl_dir)
            mirror.ensure_daemon = AsyncMock(return_value=True)
            mirror.add_uri = AsyncMock(return_value="gid_meta")
            mirror.force_remove = AsyncMock()
            mirror.rpc_call = AsyncMock(return_value="OK")
            mirror.tell_status = AsyncMock(
                side_effect=[
                    {
                        "gid": "gid_meta",
                        "status": "complete",
                        "followedBy": ["gid_data"],
                        "totalLength": "0",
                        "completedLength": "0",
                        "downloadSpeed": "0",
                        "files": [{"path": "[METADATA]distro"}],
                    },
                    {
                        "gid": "gid_data",
                        "status": "complete",
                        "totalLength": str(final_file.stat().st_size),
                        "completedLength": str(final_file.stat().st_size),
                        "downloadSpeed": "1024",
                        "files": [{"path": str(final_file)}],
                    },
                ]
            )

            out = await download_via_aria2(
                mirror,
                uri="magnet:?xt=urn:btih:123",
                download_dir=dl_dir,
                poll_interval=0.01,
            )
            self.assertEqual(out, final_file)

            # Check that prepare_upload_paths splits files larger than UPLOAD_LIMIT_MB.
            cfg = Config.load(
                environ={
                    "API_ID": "123",
                    "API_HASH": "hash",
                    "DATA_DIR": str(tmp_path / "data"),
                    "DOWNLOAD_DIR": str(dl_dir),
                    "UPLOAD_LIMIT_MB": "1",
                    "MIN_FREE_GB": "0",
                }
            )
            queue = TaskQueue(cfg.db_path, cfg.temp_dir)
            await queue.start()
            client = FakeClient()
            ctx = AppContext(config=cfg, owner_id=42, started_at=time.monotonic(), client=client, queue=queue, mirror=mirror)
            try:
                ls_evt = FakeEvent(sender_id=42, raw_text=".ls")
                await dispatch_message(ls_evt, ctx)
                self.assertIn("distro.iso", ls_evt.edits[-1])

                del_evt = FakeEvent(sender_id=42, raw_text=".del distro.iso")
                await dispatch_message(del_evt, ctx)
                self.assertIn("Deleted", del_evt.edits[-1])
                self.assertFalse(final_file.exists())
            finally:
                await queue.stop()

    async def test_mirror_waits_for_selection_and_uploads_only_chosen_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config.load(environ={
                "API_ID": "123",
                "API_HASH": "hash",
                "DATA_DIR": str(root / "data"),
                "DOWNLOAD_DIR": str(root / "dl"),
                "MIN_FREE_GB": "0",
            })
            queue = TaskQueue(cfg.db_path, cfg.temp_dir, max_concurrent=1)
            await queue.start()
            mirror = Aria2Client(port=6800, secret="test", download_dir=cfg.download_dir)
            mirror.ensure_daemon = AsyncMock(return_value=True)
            mirror.add_uri = AsyncMock(return_value="metadata")
            mirror.force_remove = AsyncMock()
            metadata = {"status": "complete", "followedBy": ["payload"]}
            files = [
                {"index": str(index), "path": f"archive/file-{index:02}.bin", "length": "4"}
                for index in range(1, 13)
            ]
            paused = {"status": "paused", "files": files}
            mirror.tell_status = AsyncMock(side_effect=[metadata, paused, {"status": "complete"}])
            client = FakeClient()
            chat = object()
            inline_menu = SimpleNamespace(click=AsyncMock())
            client.inline_query = AsyncMock(return_value=[inline_menu])
            ctx = AppContext(config=cfg, owner_id=42, started_at=time.monotonic(), client=client,
                             queue=queue, mirror=mirror, magnet_menu_username="mirror_test_bot")
            magnet = FakeEvent(42, ".mirror magnet:?xt=urn:btih:" + "0" * 40)
            magnet.get_input_chat = AsyncMock(return_value=chat)
            listed = asyncio.Event()

            async def _notify(text: str) -> None:
                magnet.edits.append(text)
                if "Use the buttons" in text or "Page 1/2" in text:
                    listed.set()

            async def _rpc(method: str, _params: list) -> str:
                if method == "aria2.unpause":
                    destination = mirror.add_uri.await_args.args[1] / "archive"
                    destination.mkdir()
                    # Shared torrent pieces can leave neighboring files on disk.
                    for index in (1, 2, 11, 12):
                        (destination / f"file-{index:02}.bin").write_bytes(b"demo")
                return "OK"

            mirror.rpc_call = AsyncMock(side_effect=_rpc)
            try:
                with patch.object(magnet, "edit", side_effect=_notify):
                    await dispatch_message(magnet, ctx)
                    await asyncio.wait_for(listed.wait(), timeout=5)
                    task, = queue.get_active_tasks()
                    self.assertEqual(task.status, "selecting")
                    self.assertEqual(mirror.add_uri.await_args.kwargs, {"pause_metadata": True})
                    self.assertEqual(len(task.tracked_paths), 1)
                    self.assertIn("Use the buttons", magnet.edits[-1])
                    client.inline_query.assert_awaited_once_with("mirror_test_bot", f"magnet:{task.id}", entity=chat)
                    inline_menu.click.assert_awaited_once_with(entity=chat, reply_to=magnet.id)
                    mirror.rpc_call.assert_not_awaited()
                    self.assertEqual(client.sent, [])

                    for command, expected in (
                        (".ping", "Pong"),
                        (".status", "selecting files"),
                        (f".files {task.id} 2", "file-11.bin"),
                        (f".select {task.id} 13", "Choose file numbers from the list"),
                    ):
                        event = FakeEvent(42, command)
                        self.assertTrue(await dispatch_message(event, ctx))
                        self.assertIn(expected, event.edits[-1])
                    mirror.rpc_call.assert_not_awaited()

                    await dispatch_message(FakeEvent(42, f".select {task.id} 1,11-12"), ctx)
                    await asyncio.wait_for(queue._queue.join(), timeout=5)

                mirror.rpc_call.assert_has_awaits([
                    call("aria2.changeOption", ["payload", {"select-file": "1,11,12"}]),
                    call("aria2.unpause", ["payload"]),
                ])
                self.assertEqual([Path(item["file"]).name for item in client.sent],
                                 ["file-01.bin", "file-11.bin", "file-12.bin"])
                self.assertEqual(task.status, "completed")
                self.assertEqual(ctx.magnet_selections, {})

                listed.clear()
                client.inline_query.return_value = []
                mirror.tell_status.side_effect = [metadata, paused, paused]
                mirror.rpc_call.reset_mock()
                mirror.force_remove.reset_mock()
                with patch.object(magnet, "edit", side_effect=_notify):
                    await dispatch_message(magnet, ctx)
                    await asyncio.wait_for(listed.wait(), timeout=5)
                    pending, = queue.get_active_tasks()
                    self.assertIn("file-01.bin", magnet.edits[-1])
                    self.assertNotIn("file-11.bin", magnet.edits[-1])
                    self.assertIn(f".select {pending.id}", magnet.edits[-1])
                    inline_menu.click.assert_awaited_once()
                    await dispatch_message(FakeEvent(42, f".cancel {pending.id}"), ctx)
                    await asyncio.wait_for(queue._queue.join(), timeout=5)
                self.assertEqual(pending.status, "cancelled")
                self.assertFalse(pending.tracked_paths[0].exists())
                self.assertEqual(ctx.magnet_selections, {})
                mirror.force_remove.assert_awaited_with("payload")
                mirror.rpc_call.assert_not_awaited()
            finally:
                await asyncio.wait_for(queue.stop(), timeout=5)

    async def test_magnet_menu_opens_folders_and_keeps_choices_across_pages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config.load(environ={"API_ID": "123", "API_HASH": "hash", "MIN_FREE_GB": "0"})
            files = [
                TorrentFile(index, root / "archive" / "A" / f"file-{index:02}.bin", 4)
                for index in range(1, 13)
            ]
            files.append(TorrentFile(13, root / "archive" / "B" / "other.bin", 4))
            selection = MagnetSelection(files, root, asyncio.get_running_loop().create_future(), asyncio.Event())
            ctx = AppContext(config=cfg, owner_id=42, self_id=43, started_at=time.monotonic(),
                             magnet_selections={"abc123": selection})
            result = object()
            query = SimpleNamespace(
                sender_id=43,
                pattern_match=re.match(r"magnet:(\w+)", "magnet:abc123"),
                builder=SimpleNamespace(article=Mock(return_value=result)),
                answer=AsyncMock(),
            )
            telethon = SimpleNamespace(Button=SimpleNamespace(inline=lambda label, data: (label, data)))

            async def _press(button, sender_id=42):
                event = SimpleNamespace(sender_id=sender_id, chat_id=-1001234567890, data=button[1].encode(),
                                        answer=AsyncMock(), edit=AsyncMock())
                await handle_magnet_button(event, ctx)
                return event

            def _button(rows, label):
                return next(button for row in rows for button in row if button[0].startswith(label))

            with patch.dict(sys.modules, {"telethon": telethon}):
                unauthorized = SimpleNamespace(sender_id=7, pattern_match=query.pattern_match, answer=AsyncMock())
                await handle_magnet_query(unauthorized, ctx)
                unauthorized.answer.assert_awaited_once_with([], cache_time=0, private=True)

                await handle_magnet_query(query, ctx)
                query.answer.assert_awaited_once_with([result], cache_time=0, private=True)
                article = query.builder.article.call_args.kwargs
                self.assertNotIn("file-01.bin", article["text"])
                folders = article["buttons"]
                self.assertEqual([row[0][0] for row in folders], ["📁 A", "📁 B"])

                outsider = await _press(folders[0][0], sender_id=7)
                outsider.answer.assert_awaited_with("Only the userbot owner can use this menu.", alert=True)
                outsider.edit.assert_not_awaited()

                page_one = await _press(folders[0][0])
                first_text = page_one.edit.await_args.args[0]
                self.assertIn("Page 1/2", first_text)
                self.assertIn("file-01.bin", first_text)
                self.assertNotIn("other.bin", first_text)
                marked = await _press(_button(page_one.edit.await_args.kwargs["buttons"], "☐ 1."))
                page_two = await _press(_button(marked.edit.await_args.kwargs["buttons"], "➡️"))
                self.assertIn("file-11.bin", page_two.edit.await_args.args[0])
                self.assertIn("Selected files (1)", page_two.edit.await_args.args[0])
                back = await _press(_button(page_two.edit.await_args.kwargs["buttons"], "⬅️"))
                self.assertIn("✅ `1`", back.edit.await_args.args[0])
                parent = await _press(_button(back.edit.await_args.kwargs["buttons"], "⬆️ Parent folder"))
                self.assertNotIn("file-01.bin", parent.edit.await_args.args[0])

                text = FakeEvent(42, ".files abc123 folder 1 2")
                await dispatch_message(text, ctx)
                self.assertIn("file-11.bin", text.edits[-1])
                self.assertFalse(selection.choice.done())

                await _press(_button(parent.edit.await_args.kwargs["buttons"], "Download selected files (1)"))
                self.assertEqual(selection.choice.result(), {1})
                query.answer.reset_mock()
                await handle_magnet_query(query, ctx)
                query.answer.assert_awaited_once_with([], cache_time=0, private=True)


if __name__ == "__main__":
    unittest.main()
