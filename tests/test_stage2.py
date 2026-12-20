"""Stage 2 tests for YouTube, progress reporting, task queues, and uploads."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import time
import unittest
from http.cookiejar import MozillaCookieJar
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bot.config import Config
from bot.handlers import AppContext, dispatch_message
from bot.media import VideoMeta
from bot.mirror import Aria2Client
from bot.progress import ProgressReporter, ProgressSnapshot, format_progress_message
from bot.queue import TaskQueue
from bot.uploader import upload_files
from bot.ytdl import (
    YtdlError,
    available_video_heights,
    build_video_format_selector,
    build_ytdlp_network_args,
    download_media,
    inspect_metadata,
    is_explicit_playlist_url,
    media_duration,
    parse_resolution,
)


class FakeEvent:
    def __init__(self, sender_id: int, raw_text: str, chat_id: int = 100, msg_id: int = 1) -> None:
        self.sender_id = sender_id
        self.raw_text = raw_text
        self.chat_id = chat_id
        self.id = msg_id
        self.edits: list[str] = []
        self.replies: list[FakeEvent] = []

    async def edit(self, text: str) -> None:
        self.edits.append(text)

    async def reply(self, text: str) -> FakeEvent:
        message = FakeEvent(self.sender_id, text, self.chat_id, self.id + len(self.replies) + 1)
        self.replies.append(message)
        return message


class FakeClient:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_file(self, chat_id: int, **kwargs):
        self.sent.append({"chat_id": chat_id, **kwargs})
        return True


class Stage2Tests(unittest.IsolatedAsyncioTestCase):
    async def test_progress_throttled_to_5s(self) -> None:
        edits: list[str] = []

        async def _fake_edit(_target, text: str) -> bool:
            edits.append(text)
            return True

        reporter = ProgressReporter("abc123", object(), _fake_edit, interval=5.0)
        snap1 = ProgressSnapshot("download", "video.mp4", 1024, 2048, speed=512, eta=2)
        snap2 = ProgressSnapshot("download", "video.mp4", 1500, 2048, speed=512, eta=1)
        snap3 = ProgressSnapshot("download", "video.mp4", 2048, 2048, speed=512, eta=0)

        self.assertTrue(await reporter.update(snap1))
        # Skip the next edit inside the five-second interval.
        self.assertFalse(await reporter.update(snap2))
        # force=True allows the edit immediately.
        self.assertTrue(await reporter.update(snap3, force=True))
        self.assertEqual(len(edits), 2)
        formatted = format_progress_message("abc123", snap1)
        self.assertIn("50.0%", formatted)
        self.assertIn("`1.00 KiB / 2.00 KiB`", formatted)
        self.assertIn("`512 B/s`", formatted)
        self.assertIn("video.mp4", formatted)

    def test_ytdl_helpers(self) -> None:
        self.assertTrue(is_explicit_playlist_url("https://www.youtube.com/playlist?list=PL123"))
        self.assertTrue(is_explicit_playlist_url("https://www.youtube.com/@SomeChannel"))
        self.assertFalse(is_explicit_playlist_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ"))
        self.assertEqual(parse_resolution(None), 720)
        self.assertEqual(parse_resolution("480p"), 480)
        with self.assertRaises(YtdlError):
            parse_resolution("999")
        selector = build_video_format_selector(720)
        self.assertIn("height<=720", selector)

    async def test_metadata_preview_simulates_and_reads_video_formats(self) -> None:
        output = b'''{
            "title": "Sample video",
            "duration": 90.5,
            "formats": [
                {"height": 720}, {"height": 360}, {"height": 720},
                {"height": 1080, "vcodec": "none"}, {}, {"height": null}
            ]
        }'''
        process = SimpleNamespace(communicate=AsyncMock(return_value=(output, b"")), returncode=0)
        url = "https://youtu.be/video"
        with patch("bot.ytdl.asyncio.create_subprocess_exec", return_value=process) as spawn:
            metadata = await inspect_metadata(url)

        self.assertIn("--simulate", spawn.await_args.args)
        self.assertIn("--no-playlist", spawn.await_args.args)
        self.assertEqual(spawn.await_args.args[-2:], ("--", url))
        self.assertEqual(metadata["title"], "Sample video")
        self.assertEqual(media_duration(metadata), 90.5)
        self.assertEqual(available_video_heights(metadata), [360, 720])
        self.assertEqual(available_video_heights({"height": 1280}), [1280])
        self.assertIsNone(media_duration({"duration": float("inf")}))

    async def test_info_previews_one_url_for_owner_without_queue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cookies_file = tmp_path / "youtube cookies.txt"
            cookies_file.write_bytes(b"# Netscape HTTP Cookie File\n")
            cfg = Config.load(
                environ={
                    "API_ID": "123",
                    "API_HASH": "hash",
                    "DATA_DIR": str(tmp_path / "data"),
                    "DOWNLOAD_DIR": str(tmp_path / "dl"),
                    "YTDLP_COOKIES_FILE": str(cookies_file),
                }
            )
            ctx = AppContext(config=cfg, owner_id=42, started_at=time.monotonic())
            url = "https://youtu.be/demo"
            thumbnail = "https://i.ytimg.com/vi/demo/hqdefault.jpg?size=large"
            photo = object()
            event = FakeEvent(sender_id=42, raw_text=f".info {url}")
            outsider = FakeEvent(sender_id=7, raw_text=f".info {url}")
            metadata = {
                "title": "Video demo",
                "duration": 125.3,
                "formats": [{"height": 720}, {"height": 360}],
                "thumbnail": "https://i.ytimg.com/vi_webp/demo/hqdefault.webp",
                "thumbnails": [{"url": thumbnail}],
            }
            with (
                patch("bot.handlers.inspect_metadata", return_value=metadata) as inspect,
                patch("bot.handlers.download_media") as download,
                patch("bot.handlers.InputMediaPhotoExternal", return_value=photo) as make_photo,
                patch.object(event, "reply", new_callable=AsyncMock) as reply,
            ):
                self.assertTrue(await dispatch_message(event, ctx))
                self.assertFalse(await dispatch_message(outsider, ctx))
                self.assertEqual(outsider.edits, [])
                for invalid in ("example", "https://youtube.com/playlist?list=PL123"):
                    rejected = FakeEvent(sender_id=42, raw_text=f".info {invalid}")
                    self.assertTrue(await dispatch_message(rejected, ctx))
                    self.assertTrue(rejected.edits)
                inspect.assert_awaited_once_with(url, cookies_file=cookies_file)
                download.assert_not_called()
                make_photo.assert_called_once_with(thumbnail)
                reply.assert_awaited_once_with("", file=photo)

                text = event.edits[-1]
                reply.side_effect = RuntimeError("Telegram could not fetch the image")
                with self.assertLogs("userbot.handlers", level="WARNING"):
                    self.assertTrue(await dispatch_message(event, ctx))
                self.assertEqual(event.edits[-1], text)

            for expected in ("Video demo", "2m 5s", "360p", "720p"):
                self.assertIn(expected, event.edits[-1])

    async def test_cookie_updates_saved_messages_and_uses_managed_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fallback = tmp_path / "manual-cookies.txt"
            fallback_contents = b"# Netscape HTTP Cookie File\n"
            fallback.write_bytes(fallback_contents)
            cfg = Config.load(
                environ={
                    "API_ID": "123",
                    "API_HASH": "hash",
                    "DATA_DIR": str(tmp_path / "data"),
                    "DOWNLOAD_DIR": str(tmp_path / "dl"),
                    "YTDLP_COOKIES_FILE": str(fallback),
                }
            )
            ctx = AppContext(config=cfg, owner_id=42, started_at=time.monotonic(), self_id=42)
            managed = cfg.data_dir / "youtube-cookies.txt"
            self.assertEqual(cfg.active_ytdlp_cookies_file, fallback)

            first = FakeEvent(42, ".cookie NAME=initial-demo; OTHER=value==", chat_id=42)
            self.assertTrue(await dispatch_message(first, ctx))
            self.assertTrue(first.edits)
            self.assertNotIn("initial-demo", " ".join(first.edits))
            self.assertNotIn("value==", " ".join(first.edits))

            jar = MozillaCookieJar(str(managed))
            jar.load(ignore_discard=True, ignore_expires=True)
            self.assertEqual(
                {cookie.name: cookie.value for cookie in jar},
                {"NAME": "initial-demo", "OTHER": "value=="},
            )
            original = managed.read_bytes()
            refused = (
                FakeEvent(42, ".cookie NAME=wrong-chat", chat_id=100),
                FakeEvent(7, ".cookie NAME=wrong-account", chat_id=7),
                FakeEvent(42, ".cookie invalid", chat_id=42),
            )
            for event in refused:
                await dispatch_message(event, ctx)
                self.assertEqual(managed.read_bytes(), original)

            wrong_self = AppContext(config=cfg, owner_id=42, started_at=time.monotonic(), self_id=7)
            await dispatch_message(FakeEvent(42, ".cookie NAME=wrong-self-id", chat_id=42), wrong_self)
            self.assertEqual(managed.read_bytes(), original)

            update = FakeEvent(42, ".cookie NAME=rotated-demo", chat_id=42)
            self.assertTrue(await dispatch_message(update, ctx))
            self.assertTrue(update.edits)
            self.assertNotIn("rotated-demo", " ".join(update.edits))
            self.assertEqual(cfg.active_ytdlp_cookies_file, managed)
            self.assertEqual(fallback.read_bytes(), fallback_contents)

            url = "https://youtu.be/demo"

            async def inspect_with_cookies(_url, *, cookies_file):
                active = MozillaCookieJar(str(cookies_file))
                active.load(ignore_discard=True, ignore_expires=True)
                self.assertEqual({cookie.name: cookie.value for cookie in active}, {"NAME": "rotated-demo"})
                return {"title": "Video demo"}

            preview = FakeEvent(42, f".info {url}", chat_id=42)
            with patch("bot.handlers.inspect_metadata", side_effect=inspect_with_cookies) as inspect:
                self.assertTrue(await dispatch_message(preview, ctx))
                inspect.assert_awaited_once_with(url, cookies_file=managed)
            self.assertIn("Video demo", preview.edits[-1])

    async def test_cookie_accepts_netscape_document_in_saved_messages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = Config.load(
                environ={
                    "API_ID": "123",
                    "API_HASH": "hash",
                    "DATA_DIR": str(tmp_path / "data"),
                    "DOWNLOAD_DIR": str(tmp_path / "dl"),
                }
            )
            ctx = AppContext(config=cfg, owner_id=42, started_at=time.monotonic(), self_id=42)
            contents = (
                b"# Netscape HTTP Cookie File\n"
                b".youtube.com\tTRUE\t/\tTRUE\t0\tNAME\tfixture-document\n"
            )
            reply = SimpleNamespace(
                document=object(),
                file=SimpleNamespace(size=len(contents), name="youtube-cookies.txt", mime_type="text/plain"),
                download_media=AsyncMock(return_value=contents),
            )
            event = FakeEvent(42, ".cookie", chat_id=42)
            event.get_reply_message = AsyncMock(return_value=reply)

            self.assertTrue(await dispatch_message(event, ctx))
            reply.download_media.assert_awaited_once_with(file=bytes)
            self.assertTrue(event.edits)
            self.assertNotIn("fixture-document", " ".join(event.edits))
            jar = MozillaCookieJar(str(cfg.active_ytdlp_cookies_file))
            jar.load(ignore_discard=True, ignore_expires=True)
            self.assertEqual({cookie.name: cookie.value for cookie in jar}, {"NAME": "fixture-document"})

    def test_ytdlp_network_args_enable_js_solver_and_proxy(self) -> None:
        self.assertEqual(build_ytdlp_network_args(), ["--remote-components", "ejs:github"])
        self.assertEqual(
            build_ytdlp_network_args("socks5://127.0.0.1:40000"),
            ["--remote-components", "ejs:github", "--proxy", "socks5h://127.0.0.1:40000"],
        )
        self.assertEqual(
            build_ytdlp_network_args("http://user:pass@proxy.local:8080"),
            ["--remote-components", "ejs:github", "--proxy", "http://user:pass@proxy.local:8080"],
        )

    async def test_download_media_keeps_progress_enabled(self) -> None:
        """yt-dlp must still report progress when `--print` enables quiet mode."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake = tmp_path / "fake_ytdlp.py"
            out_file = tmp_path / "Fake Video [abc].mp4"
            argv_file = tmp_path / "argv.txt"
            fake.write_text(
                "import json, sys\n"
                "from pathlib import Path\n"
                f"Path({str(argv_file)!r}).write_text('\\n'.join(sys.argv[1:]), encoding='utf-8')\n"
                "if '--dump-single-json' in sys.argv:\n"
                "    print(json.dumps({'title': 'Fake Video', '_type': 'video'}))\n"
                "    raise SystemExit(0)\n"
                f"out = Path({str(out_file)!r})\n"
                "out.write_bytes(b'x' * 2048)\n"
                "print('YTPROGRESS|512|2048|2048|2048|3|Fake Video', flush=True)\n"
                "print('YTPROGRESS|2048|2048|2048|2048|0|Fake Video', flush=True)\n"
                "print('YTOUTPUT|' + str(out), flush=True)\n",
                encoding="utf-8",
            )

            snapshots: list[ProgressSnapshot] = []
            reporter = ProgressReporter(
                "t1",
                object(),
                AsyncMock(return_value=True),
                on_snapshot=snapshots.append,
            )

            with patch(
                "bot.ytdl.build_ytdlp_base_cmd",
                return_value=[sys.executable, str(fake)],
            ):
                result = await download_media(
                    str(out_file),
                    download_dir=tmp_path / "dl",
                    temp_dir=tmp_path / "tmp",
                    reporter=reporter,
                )

            self.assertEqual(result.resolve(), out_file.resolve())
            self.assertIn(2048, [s.downloaded for s in snapshots])
            argv = argv_file.read_text(encoding="utf-8").splitlines()
            self.assertIn("--progress", argv)
            self.assertIn("--no-simulate", argv)
            self.assertNotIn("--cookies", argv)

    async def test_youtube_download_reuses_private_cookie_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cookies_file = tmp_path / "youtube cookies.txt"
            original = b"# Netscape HTTP Cookie File\n"
            updated = original + b"# Simulated cookie jar update\n"
            cookies_file.write_bytes(original)
            download_dir = tmp_path / "dl"
            out_file = download_dir / "video.mp4"
            url = "https://youtu.be/video"
            cookie_paths: list[Path] = []

            async def spawn(*args, **kwargs):
                cookie_path = Path(args[args.index("--cookies") + 1])
                cookie_paths.append(cookie_path)
                self.assertNotEqual(cookie_path.resolve(), cookies_file.resolve())
                self.assertEqual(args[-2:], ("--", url))
                if "--simulate" in args:
                    self.assertEqual(cookie_path.read_bytes(), original)
                    cookie_path.write_bytes(updated)
                    return SimpleNamespace(
                        communicate=AsyncMock(return_value=(b'{"title":"Video"}', b"")),
                        returncode=0,
                    )
                self.assertEqual(cookie_path.read_bytes(), updated)
                out_file.write_bytes(b"video")
                return SimpleNamespace(
                    stdout=SimpleNamespace(
                        readline=AsyncMock(side_effect=[f"YTOUTPUT|{out_file}\n".encode(), b""]),
                    ),
                    wait=AsyncMock(return_value=0),
                    returncode=0,
                )

            with patch("bot.ytdl.asyncio.create_subprocess_exec", side_effect=spawn):
                result = await download_media(
                    url,
                    download_dir=download_dir,
                    temp_dir=tmp_path / "task",
                    cookies_file=cookies_file,
                )

            self.assertEqual(result, out_file)
            self.assertEqual(len(cookie_paths), 2)
            self.assertEqual(cookie_paths[0], cookie_paths[1])
            self.assertFalse(cookie_paths[0].exists())
            self.assertEqual(cookies_file.read_bytes(), original)

    async def test_metadata_keeps_cookies_scoped_and_errors_private(self) -> None:
        youtube = "https://www.youtube.com/watch?v=demo"
        other_site = "https://youtube.com.example.test/video"
        private_output = b"private-subprocess-output"
        public_process = SimpleNamespace(
            communicate=AsyncMock(return_value=(b'{"title":"Video"}', b"")),
            returncode=0,
        )
        failed_process = SimpleNamespace(
            communicate=AsyncMock(return_value=(b"", private_output)),
            returncode=1,
        )
        with tempfile.TemporaryDirectory() as tmp:
            cookies_file = Path(tmp) / "missing-cookies.txt"
            with patch(
                "bot.ytdl.asyncio.create_subprocess_exec",
                side_effect=[public_process, failed_process],
            ) as spawn:
                with self.assertRaisesRegex(YtdlError, "YTDLP_COOKIES_FILE"):
                    await inspect_metadata(youtube, cookies_file=cookies_file)
                spawn.assert_not_awaited()

                await inspect_metadata(other_site, cookies_file=cookies_file)
                self.assertNotIn("--cookies", spawn.await_args.args)

                cookies_file.write_bytes(b"# Netscape HTTP Cookie File\n")
                with self.assertRaises(YtdlError) as failure:
                    await inspect_metadata(youtube, cookies_file=cookies_file)

                args = spawn.await_args.args
                cookie_path = Path(args[args.index("--cookies") + 1])
                self.assertNotEqual(cookie_path.resolve(), cookies_file.resolve())
                self.assertFalse(cookie_path.exists())
                self.assertNotIn(private_output.decode(), str(failure.exception))

    async def test_queue_concurrency_status_and_cancel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            queue = TaskQueue(tmp_path / "state.db", tmp_path / "tmp", max_concurrent=1)
            await queue.start()
            try:
                started = asyncio.Event()
                hook_called = False

                async def _runner_long(task):
                    nonlocal hook_called
                    assert task.temp_dir is not None
                    partial = task.temp_dir / "video.mp4.part"
                    partial.write_bytes(b"partial")

                    async def _hook():
                        nonlocal hook_called
                        hook_called = True

                    task.cancel_hooks.append(_hook)
                    started.set()
                    await asyncio.sleep(10)
                    return "ok"

                async def _runner_second(_task):
                    return "second ok"

                t1 = queue.submit("yt", "https://youtu.be/one", _runner_long)
                await started.wait()
                t2 = queue.submit("yt", "https://youtu.be/two", _runner_second)

                status_text = queue.format_status_text()
                self.assertIn(t1.id, status_text)
                self.assertIn(t2.id, status_text)
                self.assertEqual(t2.status, "queued")

                ok, msg = await queue.cancel(t1.id)
                self.assertTrue(ok)
                self.assertIn("cancelled", msg)
                self.assertTrue(hook_called)
                self.assertFalse((tmp_path / "tmp" / t1.id).exists())

                await asyncio.sleep(0.05)
                self.assertEqual(t2.status, "completed")
            finally:
                await queue.stop()

    async def test_uploader_video_attributes_and_auto_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "clip.mp4"
            video.write_bytes(b"fake-mp4-data")
            client = FakeClient()

            with patch("bot.uploader.probe_video", return_value=VideoMeta(duration=600, width=1280, height=720)):
                count = await upload_files(client, 100, [video], auto_delete=True)

            self.assertEqual(count, 1)
            self.assertFalse(video.exists())
            sent = client.sent[0]
            self.assertFalse(sent["force_document"])
            self.assertTrue(sent["supports_streaming"])
            attr = sent["attributes"][0]
            self.assertEqual((attr.duration, attr.w, attr.h), (600, 1280, 720))

    async def test_yt_handler_and_cancel_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dl_dir = tmp_path / "dl"
            dl_dir.mkdir()
            cfg = Config.load(
                environ={
                    "API_ID": "123",
                    "API_HASH": "hash",
                    "DATA_DIR": str(tmp_path / "data"),
                    "DOWNLOAD_DIR": str(dl_dir),
                    "AUTO_DELETE": "true",
                }
            )
            queue = TaskQueue(cfg.db_path, cfg.temp_dir, max_concurrent=1)
            await queue.start()
            client = FakeClient()
            ctx = AppContext(config=cfg, owner_id=42, started_at=time.monotonic(), client=client, queue=queue)

            async def _fake_download(url, *, download_dir, **_kwargs):
                out = download_dir / "sample.mp4"
                out.write_bytes(b"video-bytes")
                return out

            try:
                evt = FakeEvent(sender_id=42, raw_text=".yt https://youtu.be/abc 720")
                with (
                    patch("bot.handlers.download_media", side_effect=_fake_download),
                    patch("bot.uploader.probe_video", return_value=VideoMeta(duration=120, width=1280, height=720)),
                ):
                    handled = await dispatch_message(evt, ctx)
                    self.assertTrue(handled)
                    await asyncio.sleep(0.1)

                self.assertEqual(len(client.sent), 1)
                self.assertTrue(any("Completed task" in e for e in evt.edits))
                self.assertFalse((dl_dir / "sample.mp4").exists())
            finally:
                await queue.stop()

    async def test_batch_queues_mixed_sources_with_independent_progress(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = Config.load(
                environ={
                    "API_ID": "123",
                    "API_HASH": "hash",
                    "DATA_DIR": str(tmp_path / "data"),
                    "DOWNLOAD_DIR": str(tmp_path / "dl"),
                    "MIN_FREE_GB": "0",
                }
            )
            cfg.download_dir.mkdir()
            video = cfg.download_dir / "video.mp4"
            archive = cfg.download_dir / "archive.zip"
            video.write_bytes(b"video")
            archive.write_bytes(b"archive")
            video_url = "https://youtu.be/demo"
            archive_url = "https://example.com/archive.zip"
            event = FakeEvent(42, f".batch\n{video_url}\ninvalid-url\n{video_url}\n{archive_url}")
            queue = TaskQueue(cfg.db_path, cfg.temp_dir, max_concurrent=1)
            client = FakeClient()
            mirror = Aria2Client(port=6800, secret="unused", download_dir=cfg.download_dir)
            ctx = AppContext(cfg, 42, time.monotonic(), client=client, queue=queue, mirror=mirror)

            await queue.start()
            try:
                with (
                    patch("bot.handlers.download_media", return_value=video) as yt_download,
                    patch("bot.handlers.download_via_aria2", return_value=archive) as mirror_download,
                    patch("bot.uploader.probe_video", return_value=None),
                ):
                    self.assertTrue(await dispatch_message(event, ctx))
                    await asyncio.wait_for(queue._queue.join(), timeout=5)
                yt_download.assert_awaited_once()
                self.assertEqual(yt_download.await_args.args[0], video_url)
                mirror_download.assert_awaited_once()
                self.assertEqual(mirror_download.await_args.kwargs["uri"], archive_url)

                summary = event.edits[-1]
                self.assertIn("2/4 URLs queued", summary)
                self.assertIn("invalid URL", summary)
                self.assertIn("skipped duplicate", summary)
                self.assertEqual(len(event.replies), 2)
                history = {row["kind"]: row for row in queue.list_history()}
                self.assertEqual(set(history), {"yt", "mirror"})
                self.assertNotEqual(history["yt"]["id"], history["mirror"]["id"])
                for kind, progress in zip(("yt", "mirror"), event.replies):
                    task = history[kind]
                    self.assertEqual(task["status"], "completed")
                    self.assertIn(f"`{task['id']}` (`{kind}`)", summary)
                    self.assertIn(f"Completed task `{task['id']}`", progress.edits[-1])
                self.assertEqual(len(client.sent), 2)
                self.assertEqual(
                    {item["reply_to"]: Path(item["file"]).name for item in client.sent},
                    {event.replies[0].id: video.name, event.replies[1].id: archive.name},
                )
            finally:
                await queue.stop()


if __name__ == "__main__":
    unittest.main()
