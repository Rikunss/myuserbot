"""Tests for local media previews, folder albums, thumbs, and Telegram/chat peek."""

from __future__ import annotations

import asyncio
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
from bot.fileserver import FileServer, LinkStore
from bot.handlers import AppContext, build_help_text, dispatch_message
from bot.inline_menu import handle_menu_button, handle_menu_query
from bot.inline_search import handle_file_query
from bot.media import VideoMeta
from bot.preview import build_clip_args, build_thumbnail_args
from bot.queue import TaskQueue


class Message:
    def __init__(self, text: str, chat_id: int = 42, message_id: int = 1, sender_id: int = 42) -> None:
        self.raw_text = text
        self.chat_id = chat_id
        self.id = message_id
        self.sender_id = sender_id
        self.edits: list[str] = []
        self.replies: list[Message] = []
        self.reply_kwargs: dict = {}
        self.deleted = False

    async def get_input_chat(self) -> int:
        return self.chat_id

    async def edit(self, text: str, **_kwargs) -> None:
        self.edits.append(text)

    async def reply(self, text: str, **kwargs) -> Message:
        message = Message(text, self.chat_id, self.id + len(self.replies) + 1, self.sender_id)
        message.reply_kwargs = kwargs
        self.replies.append(message)
        return message

    async def delete(self) -> None:
        self.deleted = True


class DocumentAttributeVideo:
    def __init__(self, w: int = 1280, h: int = 720, duration: int = 65) -> None:
        self.w = w
        self.h = h
        self.duration = duration


def media_message(message_id: int, *, photo: bool, name: str | None, size: int, caption: str = ""):
    document = None if photo else SimpleNamespace(attributes=[DocumentAttributeVideo()])
    return SimpleNamespace(
        id=message_id,
        photo=object() if photo else None,
        document=document,
        file=SimpleNamespace(name=name, size=size, mime_type="image/jpeg" if photo else "video/mp4"),
        raw_text=caption,
        date=None,
    )


class PreviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.config = Config.load(environ={
            "API_ID": "123", "API_HASH": "test", "DOWNLOAD_DIR": str(root / "downloads"),
            "DATA_DIR": str(root / "data"), "MIN_FREE_GB": "0", "LINK_TTL_HOURS": "12",
        })
        self.config.download_dir.mkdir()
        self.config.data_dir.mkdir()
        self.queue = TaskQueue(self.config.db_path, self.config.temp_dir)
        self.queue.init_db()
        self.addAsyncCleanup(self.queue.stop)
        self.links = LinkStore(self.config.db_path, self.config.download_dir)
        self.client = SimpleNamespace(
            inline_query=AsyncMock(side_effect=self.inline_query),
            send_message=AsyncMock(),
            get_entity=AsyncMock(),
            get_messages=AsyncMock(),
            forward_messages=AsyncMock(),
        )
        self.ctx = AppContext(
            config=self.config, owner_id=42, self_id=42, started_at=time.monotonic(),
            client=self.client, queue=self.queue, magnet_menu_username="menu_bot",
            fileserver=FileServer(
                store=self.links, port=8080, public_base_url="https://dl.example.com", ttl_hours=12,
            ),
            stop_event=asyncio.Event(),
        )
        self.page: dict = {}
        self.inline_posts: list[Message] = []
        self.result = SimpleNamespace(click=AsyncMock(wraps=self.post_inline_result))
        telegram = patch.dict(sys.modules, {
            "telethon": SimpleNamespace(Button=SimpleNamespace(inline=lambda label, data: (label, data.encode()))),
            "telethon.tl.types": SimpleNamespace(InputWebDocument=Mock()),
        })
        telegram.start()
        self.addCleanup(telegram.stop)

    async def inline_query(self, username: str, query: str, *, entity: int) -> list:
        self.assertEqual(username, "menu_bot")
        article = Mock(return_value=self.result)
        photo = AsyncMock(return_value=self.result)
        document = AsyncMock(return_value=self.result)
        event = SimpleNamespace(
            sender_id=self.ctx.self_id,
            builder=SimpleNamespace(article=article, photo=photo, document=document),
            answer=AsyncMock(),
        )
        await handle_menu_query(event, self.ctx, query.removeprefix("menu:"))
        for kind, builder in (("article", article), ("photo", photo), ("document", document)):
            if builder.called:
                self.page = {"kind": kind, "args": builder.call_args.args, **builder.call_args.kwargs}
                break
        return [self.result]

    async def post_inline_result(self, *, entity: int, reply_to: int | None) -> Message:
        message = Message(self.page["text"], chat_id=entity, message_id=100 + len(self.inline_posts))
        self.inline_posts.append(message)
        return message

    async def send(self, message: Message) -> bool:
        return await dispatch_message(message, self.ctx)

    def buttons(self) -> dict[str, bytes]:
        return dict(button for row in (self.page.get("buttons") or []) for button in row)

    def button_for(self, prefix: str) -> str:
        return next(label for label in self.buttons() if label.startswith(prefix))

    async def press(self, button: str | bytes, *, sender_id: int = 42) -> None:
        data = self.buttons()[button] if isinstance(button, str) else button
        self.assertLessEqual(len(data), 64)

        async def edit(text: str, **kwargs) -> None:
            self.page = {"text": text, **kwargs}

        event = SimpleNamespace(sender_id=sender_id, data=data, answer=AsyncMock(), edit=AsyncMock(side_effect=edit))
        await handle_menu_button(event, self.ctx)

    def preview_dir(self) -> Path:
        return self.config.data_dir / "previews"

    async def test_preview_photo_and_files_menu_button(self) -> None:
        photo = self.config.download_dir / "pic.jpg"
        photo.write_bytes(b"jpegdata")
        message = Message(".preview pic.jpg", chat_id=42)
        message.delete = AsyncMock()
        self.assertTrue(await self.send(message))
        self.assertEqual(self.page["kind"], "photo")
        self.assertEqual(Path(self.page["args"][0]), photo.resolve())
        self.assertIn("File preview", self.page["text"])
        self.assertIn("8 B", self.page["text"])
        for label in ("Upload to Telegram", "Create direct link", "Info", "Delete", "Back"):
            self.assertIn(label, self.buttons())
        message.delete.assert_awaited_once_with()

        self.assertTrue(await self.send(Message(".ls", chat_id=42)))
        self.assertIn("Download Folder", self.page["text"])
        await self.press(self.button_for("pic.jpg"))
        self.assertIn("Preview", self.buttons())
        await self.press("Preview")
        self.assertEqual(self.page["kind"], "photo")
        self.assertEqual(Path(self.page["args"][0]), photo.resolve())
        self.assertIn("File preview", self.page["text"])

    async def test_preview_video_uses_thumbnail_and_metadata(self) -> None:
        video = self.config.download_dir / "clip.mp4"
        video.write_bytes(b"video")
        thumb = self.preview_dir() / "clip-thumb.jpg"
        thumb.parent.mkdir(parents=True, exist_ok=True)
        thumb.write_bytes(b"jpg")
        with (
            patch("bot.preview.probe_video", AsyncMock(return_value=VideoMeta(65, 1280, 720))),
            patch("bot.preview.ensure_thumbnail", AsyncMock(return_value=thumb)) as ensure,
        ):
            self.assertTrue(await self.send(Message(".preview clip.mp4", chat_id=42)))
        self.assertEqual(self.page["kind"], "photo")
        self.assertEqual(self.page["args"][0], str(thumb))
        self.assertIn("1280x720", self.page["text"])
        self.assertIn("1m 5s", self.page["text"])
        ensure.assert_awaited_once_with(video.resolve(), self.preview_dir(), second=1.0)

    async def test_preview_non_media_file_is_text_card(self) -> None:
        (self.config.download_dir / "notes.txt").write_text("hello", encoding="utf-8")
        self.assertTrue(await self.send(Message(".preview notes.txt", chat_id=42)))
        self.assertEqual(self.page["kind"], "article")
        self.assertIn("File preview", self.page["text"])
        self.assertIn("Type: `File`", self.page["text"])
        self.assertIn("Upload to Telegram", self.buttons())

    async def test_preview_folder_sends_album_and_limits_ten(self) -> None:
        album = self.config.download_dir / "album"
        album.mkdir()
        for index in range(9):
            (album / f"img-{index:02}.jpg").write_bytes(b"img")
        (album / "video.mp4").write_bytes(b"video")
        (album / "notes.txt").write_text("skip", encoding="utf-8")

        async def fake_clip(source, target, seconds, **_kwargs):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"clip")
            return target

        with patch("bot.preview.make_clip", AsyncMock(side_effect=fake_clip)) as clip:
            event = Message(".preview album", chat_id=42)
            self.assertTrue(await self.send(event))
        clip.assert_awaited_once()
        self.assertEqual(len(event.replies), 1)
        files = event.replies[0].reply_kwargs["file"]
        self.assertEqual(len(files), 10)
        self.assertTrue(files[-1].endswith(".mp4"))
        self.assertIn("Folder preview", event.replies[0].raw_text)
        self.assertIn("10 media found", event.replies[0].raw_text)
        self.assertIn("Sent 10 previews from `album`.", event.edits[-1])
        self.assertEqual(list((self.config.temp_dir / "previews").glob("*.mp4")), [])

        many = self.config.download_dir / "many"
        many.mkdir()
        for index in range(11):
            (many / f"many-{index:02}.jpg").write_bytes(b"img")
        event_many = Message(".preview many", chat_id=42)
        self.assertTrue(await self.send(event_many))
        self.assertEqual(len(event_many.replies[0].reply_kwargs["file"]), 10)
        self.assertIn("Showing the first 10 of 11 media.", event_many.edits[-1])

    async def test_thumb_creates_jpeg_and_clip(self) -> None:
        video = self.config.download_dir / "clip.mp4"
        video.write_bytes(b"video")
        (self.config.download_dir / "notes.txt").write_text("x", encoding="utf-8")

        async def fake_thumb(source, target, **_kwargs):
            target.write_bytes(b"jpg")
            return target

        async def fake_clip(source, target, seconds, **_kwargs):
            target.write_bytes(b"mp4")
            return target

        with (
            patch("bot.preview.shutil.which", return_value="/usr/bin/ffmpeg"),
            patch("bot.preview.make_thumbnail", AsyncMock(side_effect=fake_thumb)),
            patch("bot.preview.make_clip", AsyncMock(side_effect=fake_clip)),
        ):
            image_event = Message(".thumb clip.mp4", chat_id=42)
            self.assertTrue(await self.send(image_event))
            target = self.config.download_dir / "clip.thumb.jpg"
            self.assertTrue(target.is_file())
            self.assertEqual(image_event.replies[0].reply_kwargs["file"], str(target))
            self.assertIn("clip.thumb.jpg", image_event.edits[-1])

            clip_event = Message(".thumb clip.mp4 5", chat_id=42)
            self.assertTrue(await self.send(clip_event))
            clip_target = self.config.download_dir / "clip.preview.mp4"
            self.assertTrue(clip_target.is_file())
            self.assertEqual(clip_event.replies[0].reply_kwargs["file"], str(clip_target))
            self.assertIn("clip.preview.mp4", clip_event.edits[-1])

            bad_seconds = Message(".thumb clip.mp4 99", chat_id=42)
            self.assertTrue(await self.send(bad_seconds))
            self.assertIn("1 to 15", bad_seconds.edits[-1])

            not_video = Message(".thumb notes.txt", chat_id=42)
            self.assertTrue(await self.send(not_video))
            self.assertIn("Choose a video", not_video.edits[-1])

        self.assertIn("-frames:v", build_thumbnail_args("ffmpeg", Path("a.mp4"), Path("a.jpg")))
        clip_args = build_clip_args("ffmpeg", Path("a.mp4"), Path("a.mp4"), 5)
        self.assertIn("-t", clip_args)
        self.assertIn("5.00", clip_args)

    async def test_peek_reply_shows_details_and_saved_copy(self) -> None:
        (self.config.download_dir / "clip.mp4").write_bytes(b"0123456789")
        (self.config.download_dir / "photo.jpg").write_bytes(b"123456")

        video_reply = media_message(7, photo=False, name="clip.mp4", size=10, caption="demo")
        event = Message(".peek", chat_id=42)
        event.get_reply_message = AsyncMock(return_value=video_reply)
        self.assertTrue(await self.send(event))
        text = event.edits[-1]
        self.assertIn("Telegram media", text)
        self.assertIn("1280x720", text)
        self.assertIn("1m 5s", text)
        self.assertIn("Saved copy: `clip.mp4` (same name and size)", text)
        self.assertIn("Caption: `demo`", text)

        photo_reply = media_message(8, photo=True, name=None, size=6)
        photo_event = Message(".peek", chat_id=42)
        photo_event.get_reply_message = AsyncMock(return_value=photo_reply)
        self.assertTrue(await self.send(photo_event))
        self.assertIn("Type: `Photo`", photo_event.edits[-1])
        self.assertIn("Saved copy: `photo.jpg` (same size)", photo_event.edits[-1])

        empty = Message(".peek", chat_id=42)
        empty.get_reply_message = AsyncMock(return_value=None)
        self.assertTrue(await self.send(empty))
        self.assertIn("Reply to a photo", empty.edits[-1])

    async def test_peek_chat_lists_media_and_forwards(self) -> None:
        entity = SimpleNamespace(id=-100123, username="mychannel")
        self.client.get_entity = AsyncMock(return_value=entity)
        messages = [
            media_message(101, photo=True, name=None, size=100, caption="sunset"),
            SimpleNamespace(id=103, photo=None, document=None, file=None, raw_text="text only", date=None),
            media_message(102, photo=False, name="dance.mp4", size=200, caption=""),
        ]
        self.client.get_messages = AsyncMock(return_value=messages)
        self.client.forward_messages = AsyncMock()

        event = Message(".peek @mychannel 2", chat_id=42)
        self.assertTrue(await self.send(event))
        self.assertIn("Media in @mychannel", self.page["text"])
        self.assertIn("Photo", self.page["text"])
        self.assertIn("Video", self.page["text"])
        self.assertIn("dance.mp4", self.page["text"])
        self.assertIn("Show 1", self.buttons())
        self.assertIn("Show 2", self.buttons())
        self.client.get_entity.assert_awaited_with("mychannel")

        await self.press("Show 2")
        self.client.forward_messages.assert_awaited_once_with(42, 102, from_peer=entity)
        self.assertIn("Showed the media in this chat.", self.page["text"])
        self.assertIn("Media in @mychannel", self.page["text"])

        bad_count = Message(".peek @mychannel 99", chat_id=42)
        self.assertTrue(await self.send(bad_count))
        self.assertIn("1 to 10", bad_count.edits[-1])

        denied = Message(".peek @mychannel", chat_id=42, sender_id=7)
        self.assertFalse(await self.send(denied))

    async def test_inline_search_shows_photo_and_video_previews(self) -> None:
        folder = self.config.download_dir
        picture = folder / "pic.jpg"
        video = folder / "vid.mp4"
        song = folder / "song.mp3"
        picture.write_bytes(b"jpeg")
        video.write_bytes(b"video")
        song.write_bytes(b"mp3")
        thumb = self.preview_dir() / "vid.jpg"
        thumb.parent.mkdir(parents=True, exist_ok=True)
        thumb.write_bytes(b"jpg")

        def make_result(kind: str):
            def factory(*args, **kwargs):
                return SimpleNamespace(kind=kind, args=args, kwargs=kwargs)
            return factory

        async def make_photo(*args, **kwargs):
            return make_result("photo")(*args, **kwargs)

        builder = SimpleNamespace(
            article=Mock(side_effect=make_result("article")),
            photo=AsyncMock(side_effect=make_photo),
        )
        event = SimpleNamespace(sender_id=42, builder=builder, answer=AsyncMock())
        with patch("bot.preview.ensure_thumbnail", AsyncMock(return_value=thumb)):
            await handle_file_query(event, self.ctx, "")
        results = event.answer.await_args.args[0]
        self.assertEqual(len(results), 3)
        by_kind = {result.kind: result for result in results}
        self.assertEqual(by_kind["article"].args[0], "song.mp3")
        photo_calls = builder.photo.await_args_list
        self.assertEqual(len(photo_calls), 2)
        self.assertEqual(photo_calls[0].args[0], str(picture.resolve()))
        self.assertEqual(photo_calls[1].args[0], str(thumb))
        self.assertIn("pic.jpg", photo_calls[0].kwargs["text"])
        self.assertIn("vid.mp4", photo_calls[1].kwargs["text"])

        denied = SimpleNamespace(sender_id=7, builder=builder, answer=AsyncMock())
        await handle_file_query(denied, self.ctx, "")
        denied.answer.assert_awaited_once_with([], cache_time=0, private=True)

    async def test_help_lists_preview_commands(self) -> None:
        text = build_help_text(".")
        self.assertLessEqual(len(text), 4096)
        self.assertIn(".preview <file|folder>", text)
        self.assertIn(".thumb <file> [seconds]", text)
        self.assertIn(".peek <chat> [count]", text)


if __name__ == "__main__":
    unittest.main()
