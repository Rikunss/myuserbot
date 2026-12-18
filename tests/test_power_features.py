"""Tests for resume, ffmpeg tools, updates, duplicates, link limits, queue fairness, grab all, and backups."""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import sys
import tempfile
import time
import unittest
import zipfile
import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bot.backup import BackupError, apply_pending_restore, build_backup_zip, parse_backup_zip
from bot.config import Config
from bot.duplicates import find_duplicate_file, find_duplicates
from bot.fileserver import FileServer, LinkStore
from bot.handlers import (
    AppContext,
    _parse_link_args,
    dispatch_message,
    format_system_status,
    resume_interrupted_tasks,
)
from bot.media_tools import build_ffmpeg_args
from bot.queue import RESTART_ERROR, RESUMED_ERROR, TaskQueue, TaskScope


class FakeMessage:
    def __init__(self, text: str, chat_id: int = 42, message_id: int = 1, sender_id: int = 42) -> None:
        self.raw_text = text
        self.chat_id = chat_id
        self.id = message_id
        self.sender_id = sender_id
        self.edits: list[str] = []
        self.replies: list[FakeMessage] = []
        self.deleted = False

    async def edit(self, text: str, **kwargs) -> None:
        self.edits.append(text)

    async def reply(self, text: str, **kwargs) -> FakeMessage:
        message = FakeMessage(text, self.chat_id, self.id + len(self.replies) + 1, self.sender_id)
        self.replies.append(message)
        return message

    async def delete(self) -> None:
        self.deleted = True

    async def get_input_chat(self) -> int:
        return self.chat_id


class PowerFeatureTests(unittest.IsolatedAsyncioTestCase):
    def make_config(self, root: Path, **extra: str) -> Config:
        env = {
            "API_ID": "123",
            "API_HASH": "hash",
            "DOWNLOAD_DIR": str(root / "dl"),
            "DATA_DIR": str(root / "data"),
            "MIN_FREE_GB": "0",
            "LINK_TTL_HOURS": "12",
        }
        env.update(extra)
        config = Config.load(environ=env)
        config.download_dir.mkdir(parents=True, exist_ok=True)
        config.data_dir.mkdir(parents=True, exist_ok=True)
        return config

    def make_ctx(self, config: Config, **extra) -> AppContext:
        values = {
            "config": config,
            "owner_id": 42,
            "self_id": 42,
            "started_at": time.monotonic(),
            "stop_event": asyncio.Event(),
        }
        values.update(extra)
        return AppContext(**values)

    def test_config_reads_queue_and_link_cleanup_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self.make_config(
                Path(tmp), MAX_USER_CONCURRENT="3", AUTO_DELETE_LINKS="false",
            )
            self.assertEqual(config.max_user_concurrent, 3)
            self.assertFalse(config.auto_delete_links)
            default = self.make_config(Path(tmp) / "other")
            self.assertTrue(default.auto_delete_links)

    async def test_queue_retries_transient_network_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self.make_config(Path(tmp))
            queue = TaskQueue(
                config.db_path, config.temp_dir, max_concurrent=1, network_retry_delays=(0.0,),
            )
            await queue.start()
            self.addAsyncCleanup(queue.stop)
            attempts = 0

            async def runner(_task) -> str:
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise ConnectionError("network dropped")
                return "done"

            task = queue.submit("mirror", "https://example.com/file.zip", runner)
            await asyncio.wait_for(queue._queue.join(), timeout=5)
            self.assertEqual(attempts, 2)
            self.assertEqual(task.status, "completed")

    async def test_interrupted_tasks_resume_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self.make_config(Path(tmp))
            queue = TaskQueue(config.db_path, config.temp_dir)
            queue.init_db()
            kept = queue.temp_root / "abc123"
            kept.mkdir(parents=True)
            (kept / "part.bin").write_bytes(b"partial")
            now = time.time()
            with contextlib.closing(sqlite3.connect(config.db_path)) as conn:
                with conn:
                    conn.execute(
                        "INSERT INTO tasks (id, kind, source, status, temp_dir, retry_cmd, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        ("abc123", "mirror", "https://example.com/file.zip", "download", str(kept),
                         "https://example.com/file.zip", now, now),
                    )
            cleaned = queue.recover_interrupted()
            self.assertEqual(cleaned, 1)
            row = queue.get_task_row("abc123")
            self.assertEqual(row["status"], "failed")
            self.assertEqual(row["error"], RESTART_ERROR)
            self.assertTrue((kept / "part.bin").is_file())

            client = SimpleNamespace(send_message=AsyncMock())
            ctx = self.make_ctx(config, queue=queue, client=client)
            with patch(
                "bot.handlers.handle_mirror",
                AsyncMock(return_value=SimpleNamespace(id="newtask")),
            ) as mirror:
                resumed = await resume_interrupted_tasks(ctx)
            self.assertEqual(resumed, 1)
            mirror.assert_awaited_once()
            self.assertEqual(mirror.await_args.args[1], "https://example.com/file.zip")
            self.assertEqual(queue.get_task_row("abc123")["error"], RESUMED_ERROR)
            self.assertEqual(queue.take_resumable_interrupted(), [])

    async def test_queue_prefers_owner_and_limits_one_user(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self.make_config(Path(tmp))
            queue = TaskQueue(
                config.db_path, config.temp_dir, max_concurrent=1, max_user_concurrent=1,
                network_retry_delays=(),
            )
            await queue.start()
            self.addAsyncCleanup(queue.stop)
            started: dict[str, asyncio.Event] = {}
            release: dict[str, asyncio.Event] = {}

            def runner_for(name: str):
                async def runner(_task) -> str:
                    started[name].set()
                    await release[name].wait()
                    return name
                return runner

            for name in ("owner1", "delegated", "owner2"):
                started[name] = asyncio.Event()
                release[name] = asyncio.Event()
            owner1 = queue.submit("mirror", "o1", runner_for("owner1"))
            delegated = queue.submit(
                "mirror", "d1", runner_for("delegated"), scope=TaskScope(71, 71),
            )
            owner2 = queue.submit("mirror", "o2", runner_for("owner2"))
            await asyncio.wait_for(started["owner1"].wait(), timeout=5)
            await asyncio.sleep(0.05)
            self.assertFalse(started["owner2"].is_set())
            self.assertFalse(started["delegated"].is_set())
            release["owner1"].set()
            await asyncio.wait_for(started["owner2"].wait(), timeout=5)
            self.assertFalse(started["delegated"].is_set())
            release["owner2"].set()
            await asyncio.wait_for(started["delegated"].wait(), timeout=5)
            release["delegated"].set()
            await asyncio.wait_for(queue._queue.join(), timeout=5)
            self.assertEqual(
                [owner1.status, owner2.status, delegated.status],
                ["completed", "completed", "completed"],
            )

            # A delegated user cannot run two tasks at the same time when the limit is 1.
            started2: dict[str, asyncio.Event] = {}
            release2: dict[str, asyncio.Event] = {}

            def runner2(name: str):
                async def runner(_task) -> str:
                    started2[name].set()
                    await release2[name].wait()
                    return name
                return runner

            for name in ("u71a", "u71b", "u72"):
                started2[name] = asyncio.Event()
                release2[name] = asyncio.Event()
            queue.max_concurrent = 2
            queue.max_user_concurrent = 1
            # Start a second worker for this part.
            queue._workers.append(asyncio.create_task(queue._worker_loop(1)))
            queue.submit("mirror", "a", runner2("u71a"), scope=TaskScope(71, 71))
            queue.submit("mirror", "b", runner2("u71b"), scope=TaskScope(71, 71))
            queue.submit("mirror", "c", runner2("u72"), scope=TaskScope(72, 72))
            await asyncio.wait_for(started2["u71a"].wait(), timeout=5)
            await asyncio.sleep(0.05)
            self.assertFalse(started2["u71b"].is_set())
            await asyncio.wait_for(started2["u72"].wait(), timeout=5)
            release2["u71a"].set()
            await asyncio.wait_for(started2["u71b"].wait(), timeout=5)
            for gate in release2.values():
                gate.set()
            await asyncio.wait_for(queue._queue.join(), timeout=5)

    async def test_compress_and_convert_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self.make_config(Path(tmp))
            source = config.download_dir / "clip.mp4"
            source.write_bytes(b"video")
            queue = TaskQueue(config.db_path, config.temp_dir, max_concurrent=1)
            await queue.start()
            self.addAsyncCleanup(queue.stop)
            ctx = self.make_ctx(config, queue=queue)

            async def fake_run(src, target, **_kwargs):
                target.write_bytes(b"output")
                return target

            args = build_ffmpeg_args("ffmpeg", source, source.with_suffix(".out.mp4"), "compress", 26)
            self.assertIn("libx264", args)
            self.assertIn("26", args)
            mp3_args = build_ffmpeg_args("ffmpeg", source, source.with_suffix(".mp3"), "convert")
            self.assertIn("libmp3lame", mp3_args)

            with (
                patch("bot.media_tools.shutil.which", return_value="/usr/bin/ffmpeg"),
                patch("bot.media_tools.probe_video", AsyncMock(return_value=SimpleNamespace(duration=10))),
                patch("bot.media_tools.run_ffmpeg", AsyncMock(side_effect=fake_run)),
            ):
                event = FakeMessage(".compress clip.mp4 26", chat_id=42)
                self.assertTrue(await dispatch_message(event, ctx))
                await asyncio.wait_for(queue._queue.join(), timeout=5)
                self.assertTrue(any("Queued compress" in text for text in event.edits))
                self.assertTrue((config.download_dir / "clip.compressed.mp4").is_file())

                convert_event = FakeMessage(".convert clip.mp4 mp3", chat_id=42)
                self.assertTrue(await dispatch_message(convert_event, ctx))
                await asyncio.wait_for(queue._queue.join(), timeout=5)
                self.assertTrue(any("Queued convert" in text for text in convert_event.edits))
                self.assertTrue((config.download_dir / "clip.mp3").is_file())

                bad = FakeMessage(".compress clip.mp4 99", chat_id=42)
                self.assertTrue(await dispatch_message(bad, ctx))
                self.assertIn("CRF value", bad.edits[-1])

            history = queue.list_history(5)
            self.assertEqual({row["kind"] for row in history}, {"compress", "convert"})

    async def test_update_status_pull_and_compile_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self.make_config(Path(tmp))
            ctx = self.make_ctx(config)
            with (
                patch("bot.updater.git_status", AsyncMock(return_value=(True, "• Branch: `main`"))),
                patch("bot.updater.git_pull", AsyncMock(return_value=(True, "Fast-forward")) ) as pull,
                patch("bot.updater.check_compile", AsyncMock(return_value=(True, ""))) as compile_check,
            ):
                status_event = FakeMessage(".update status", chat_id=42)
                self.assertTrue(await dispatch_message(status_event, ctx))
                self.assertIn("Update status", status_event.edits[-1])
                pull.assert_not_awaited()

                update_event = FakeMessage(".update", chat_id=42)
                self.assertTrue(await dispatch_message(update_event, ctx))
                self.assertTrue(ctx.restart_requested)
                self.assertTrue(ctx.stop_event.is_set())
                self.assertIn("Restarting", update_event.edits[-1])
                from bot.updater import load_pending_update
                self.assertEqual(load_pending_update(config.db_path), (42, 1))

                ctx.restart_requested = False
                ctx.stop_event.clear()
                compile_check.return_value = (False, "SyntaxError")
                failed = FakeMessage(".update", chat_id=42)
                self.assertTrue(await dispatch_message(failed, ctx))
                self.assertFalse(ctx.restart_requested)
                self.assertIn("compile check failed", failed.edits[-1])

                ctx.restart_requested = False
                pull.return_value = (False, "fatal: not possible")
                broken = FakeMessage(".update", chat_id=42)
                self.assertTrue(await dispatch_message(broken, ctx))
                self.assertIn("Update failed", broken.edits[-1])

                private = FakeMessage(".update", chat_id=99)
                self.assertTrue(await dispatch_message(private, ctx))
                self.assertIn("private chat", private.edits[-1])

    async def test_update_confirmation_is_sent_after_restart(self) -> None:
        from bot.updater import load_pending_update, notify_update_finished, save_pending_update

        with tempfile.TemporaryDirectory() as tmp:
            config = self.make_config(Path(tmp))
            save_pending_update(config.db_path, 42, 7)
            self.assertEqual(load_pending_update(config.db_path), (42, 7))
            client = SimpleNamespace(edit_message=AsyncMock())
            ctx = self.make_ctx(config, client=client)
            status = (True, "• Branch: `main`\n• Commit: `abc1234`")
            with patch("bot.updater.git_status", AsyncMock(return_value=status)):
                self.assertTrue(await notify_update_finished(ctx))
            args = client.edit_message.await_args.args
            self.assertEqual(args[:2], (42, 7))
            self.assertIn("Update done", args[2])
            self.assertIn("abc1234", args[2])
            self.assertIsNone(load_pending_update(config.db_path))
            self.assertFalse(await notify_update_finished(ctx))
            self.assertEqual(client.edit_message.await_count, 1)

            save_pending_update(config.db_path, 42, 8)
            client2 = SimpleNamespace(
                edit_message=AsyncMock(side_effect=RuntimeError("message gone")),
                send_message=AsyncMock(),
            )
            ctx2 = self.make_ctx(config, client=client2)
            with patch("bot.updater.git_status", AsyncMock(return_value=status)):
                self.assertTrue(await notify_update_finished(ctx2))
            client2.send_message.assert_awaited_once()
            self.assertEqual(client2.send_message.await_args.args[0], 42)
            self.assertIn("Update done", client2.send_message.await_args.args[1])

    async def test_updater_helpers_treat_zero_exit_code_as_success(self) -> None:
        from bot.updater import check_compile, git_pull

        with patch("bot.updater.run_command", AsyncMock(return_value=(0, "Fast-forward"))) as run:
            self.assertEqual(await git_pull(), (True, "Fast-forward"))
            self.assertEqual(await check_compile(), (True, "Fast-forward"))
            self.assertEqual(run.await_args_list[0].args[:2], ("git", "pull"))
            self.assertIn("-m", run.await_args_list[1].args)
        with patch("bot.updater.run_command", AsyncMock(return_value=(1, "fatal: error"))):
            self.assertEqual(await git_pull(), (False, "fatal: error"))
            self.assertEqual(await check_compile(), (False, "fatal: error"))

    async def test_duplicates_command_and_reuse_existing_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self.make_config(Path(tmp))
            dl = config.download_dir
            (dl / "a.bin").write_bytes(b"same content")
            (dl / "nested").mkdir()
            (dl / "nested" / "b.bin").write_bytes(b"same content")
            (dl / "c.bin").write_bytes(b"different")
            groups = find_duplicates(dl, config.db_path)
            self.assertEqual(len(groups), 1)
            self.assertEqual({path.name for path in groups[0].files}, {"a.bin", "b.bin"})
            new_copy = dl / "new.bin"
            new_copy.write_bytes(b"same content")
            self.assertIn(find_duplicate_file(new_copy, dl, config.db_path).name, {"a.bin", "b.bin"})
            new_copy.unlink()

            queue = TaskQueue(config.db_path, config.temp_dir, max_concurrent=1)
            await queue.start()
            self.addAsyncCleanup(queue.stop)
            ctx = self.make_ctx(config, queue=queue, mirror=object())
            dupes_event = FakeMessage(".dupes", chat_id=42)
            self.assertTrue(await dispatch_message(dupes_event, ctx))
            self.assertIn("Duplicate files", dupes_event.edits[-1])
            self.assertIn("a.bin", dupes_event.edits[-1])

            (dl / "old.bin").write_bytes(b"mirror payload")

            async def fake_aria2(_mirror, *, download_dir, **_kwargs):
                target = Path(download_dir) / "new.bin"
                target.write_bytes(b"mirror payload")
                return target

            with (
                patch("bot.handlers.download_via_aria2", side_effect=fake_aria2),
                patch("bot.handlers.upload_files", AsyncMock(return_value=1)) as upload,
            ):
                event = FakeMessage(".mirror https://example.com/new.bin", chat_id=42)
                self.assertTrue(await dispatch_message(event, ctx))
                await asyncio.wait_for(queue._queue.join(), timeout=5)
            self.assertFalse((dl / "new.bin").exists())
            self.assertTrue((dl / "old.bin").exists())
            upload.assert_awaited_once()
            uploaded = upload.await_args.args[2]
            self.assertEqual([Path(path).name for path in uploaded], ["old.bin"])

    async def test_link_once_max_and_auto_delete_files(self) -> None:
        self.assertEqual(_parse_link_args("movie.mp4 --once", 12)[4], 1)
        self.assertEqual(_parse_link_args("movie.mp4 --max 5", 12)[4], 5)
        with self.assertRaises(ValueError):
            _parse_link_args("movie.mp4 --once --max 2", 12)
        with self.assertRaises(ValueError):
            _parse_link_args("movie.mp4 --max 0", 12)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dl = root / "dl"
            dl.mkdir()
            sample = dl / "movie.mp4"
            sample.write_bytes(b"video")
            store = LinkStore(root / "state.db", dl)
            entry = store.create_link(sample, 24, max_downloads=1)
            self.assertEqual(entry.max_downloads, 1)
            self.assertEqual(store.resolve_request(entry.token, "movie.mp4", consume=True), sample.resolve())
            self.assertIsNone(store.resolve_request(entry.token, "movie.mp4", consume=True))
            removed, deleted = store.cleanup_expired()
            self.assertEqual(removed, 1)
            self.assertEqual(deleted, [sample.resolve()])
            self.assertFalse(sample.exists())

            # Another active link keeps the file alive.
            other = dl / "other.mp4"
            other.write_bytes(b"other")
            first = store.create_link(other, 24, max_downloads=1)
            second = store.create_link(other, 24)
            store.resolve_request(first.token, "other.mp4", consume=True)
            _, deleted = store.cleanup_expired()
            self.assertEqual(deleted, [])
            self.assertTrue(other.exists())
            store.revoke(second.token)
            _, deleted = store.cleanup_expired()
            self.assertTrue(other.exists())
            with contextlib.closing(sqlite3.connect(root / "state.db")) as conn:
                with conn:
                    conn.execute(
                        "INSERT INTO file_links (token, filename, file_path, expires_at, created_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        ("expired-token", other.name, str(other.resolve()), 1.0, 1.0),
                    )
            _, deleted = store.cleanup_expired()
            self.assertEqual(deleted, [other.resolve()])
            self.assertFalse(other.exists())

            # AUTO_DELETE_LINKS=false keeps files after links end.
            keep_dir = root / "keep"
            keep_dir.mkdir()
            kept = keep_dir / "kept.mp4"
            kept.write_bytes(b"kept")
            store2 = LinkStore(root / "keep.db", keep_dir, auto_delete_files=False)
            link = store2.create_link(kept, 24, max_downloads=1)
            store2.resolve_request(link.token, "kept.mp4", consume=True)
            removed, deleted = store2.cleanup_expired()
            self.assertEqual((removed, deleted), (1, []))
            self.assertTrue(kept.exists())

            # The .link command reports the download limit.
            config = self.make_config(root / "app")
            fileserver = FileServer(
                store=LinkStore(config.db_path, config.download_dir),
                port=8080, public_base_url="https://dl.example.com", ttl_hours=12,
            )
            (config.download_dir / "show.mp4").write_bytes(b"show")
            ctx = self.make_ctx(config, fileserver=fileserver)
            event = FakeMessage(".link show.mp4 --once", chat_id=42)
            self.assertTrue(await dispatch_message(event, ctx))
            self.assertIn("Limit: `1 download`", event.edits[-1])

    async def test_grab_all_queues_every_link(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self.make_config(Path(tmp))
            ctx = self.make_ctx(config, mirror=object())
            reply = FakeMessage(
                "https://example.com/one.zip https://youtu.be/abc https://example.com/one.zip",
                chat_id=42,
            )
            event = FakeMessage(".grab all", chat_id=42)
            event.get_reply_message = AsyncMock(return_value=reply)
            with (
                patch("bot.reply_download.handle_mirror", AsyncMock(return_value=SimpleNamespace(id="m1"))) as mirror,
                patch("bot.reply_download.handle_yt", AsyncMock(return_value=SimpleNamespace(id="y1"))) as yt,
            ):
                self.assertTrue(await dispatch_message(event, ctx))
            mirror.assert_awaited_once()
            yt.assert_awaited_once()
            self.assertEqual(len(event.replies), 2)
            self.assertIn("Queued 2 of 2 links.", event.edits[-1])

            many = " ".join(f"https://example.com/file{i}.zip" for i in range(12))
            reply_many = FakeMessage(many, chat_id=42)
            event_many = FakeMessage(".grab all", chat_id=42)
            event_many.get_reply_message = AsyncMock(return_value=reply_many)
            with patch(
                "bot.reply_download.handle_mirror", AsyncMock(return_value=SimpleNamespace(id="m")),
            ) as mirror_many:
                self.assertTrue(await dispatch_message(event_many, ctx))
            self.assertEqual(mirror_many.await_count, 10)
            self.assertIn("Only the first 10 links were queued.", event_many.edits[-1])

    async def test_backup_restore_and_pending_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self.make_config(Path(tmp))
            with contextlib.closing(sqlite3.connect(config.db_path)) as conn:
                with conn:
                    conn.execute("CREATE TABLE sample (value TEXT)")
                    conn.execute("INSERT INTO sample VALUES ('kept')")
            config.managed_youtube_cookies_file.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

            archive = build_backup_zip(config)
            files = parse_backup_zip(archive)
            self.assertEqual(set(files), {"state.db", "youtube-cookies.txt", "meta.json"})
            with self.assertRaises(BackupError):
                parse_backup_zip(b"not a zip")
            bad = io.BytesIO()
            with zipfile.ZipFile(bad, "w") as handle:
                handle.writestr("secret.txt", "x")
            with self.assertRaises(BackupError):
                parse_backup_zip(bad.getvalue())

            data_dir = config.data_dir
            (data_dir / "state.db.restore").write_bytes(files["state.db"])
            (data_dir / "youtube-cookies.restore").write_bytes(b"cookies")
            self.assertEqual(apply_pending_restore(config), ["state.db", "youtube-cookies.txt"])
            self.assertEqual(config.managed_youtube_cookies_file.read_text(encoding="utf-8"), "cookies")
            with contextlib.closing(sqlite3.connect(config.db_path)) as conn:
                self.assertEqual(conn.execute("SELECT value FROM sample").fetchone()[0], "kept")
            self.assertEqual(apply_pending_restore(config), [])

            client = SimpleNamespace(send_file=AsyncMock())
            ctx = self.make_ctx(config, client=client)
            with (
                patch("bot.backup.build_backup_zip", return_value=b"zipbytes"),
                patch("bot.backup.encrypt_bytes", AsyncMock(return_value=b"encrypted")),
            ):
                backup_event = FakeMessage(".backup secret123", chat_id=42)
                self.assertTrue(await dispatch_message(backup_event, ctx))
            client.send_file.assert_awaited_once()
            self.assertIn("Backup sent to Saved Messages", backup_event.edits[-1])

            reply = SimpleNamespace(
                document=object(), file=SimpleNamespace(size=len(b"encrypted")),
                download_media=AsyncMock(return_value=b"encrypted"),
            )
            restore_event = FakeMessage(".restore secret123", chat_id=42)
            restore_event.get_reply_message = AsyncMock(return_value=reply)
            with (
                patch("bot.backup.decrypt_bytes", AsyncMock(return_value=b"zipbytes")),
                patch(
                    "bot.backup.parse_backup_zip",
                    Mock(return_value={"state.db": files["state.db"], "youtube-cookies.txt": b"cookies2"}),
                ),
            ):
                self.assertTrue(await dispatch_message(restore_event, ctx))
            self.assertIn("next restart", restore_event.edits[-1])
            self.assertTrue((config.data_dir / "state.db.restore").is_file())
            self.assertEqual((config.data_dir / "youtube-cookies.restore").read_bytes(), b"cookies2")

            wrong_chat = FakeMessage(".backup secret123", chat_id=99)
            self.assertTrue(await dispatch_message(wrong_chat, ctx))
            self.assertIn("Saved Messages", wrong_chat.edits[-1])
            short = FakeMessage(".backup 12", chat_id=42)
            self.assertTrue(await dispatch_message(short, ctx))
            self.assertIn("at least 4 characters", short.edits[-1])

    async def test_system_status_shows_queue_limits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self.make_config(Path(tmp), MAX_CONCURRENT="3", MAX_USER_CONCURRENT="2")
            ctx = self.make_ctx(config)
            text = await format_system_status(ctx)
            self.assertIn("concurrency `3`", text)
            self.assertIn("per-user `2`", text)


if __name__ == "__main__":
    unittest.main()
