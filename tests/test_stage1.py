"""Stage 1 tests for configuration, authentication, storage, and command handlers."""

from __future__ import annotations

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

from bot.auth import is_owner, resolve_owner_id
from bot.config import Config, ConfigError, setup_logging
from bot.handlers import AppContext, MessageNotModifiedError, dispatch_message, parse_command
from bot.inline_bot import start_inline_bot
from bot.storage import format_bytes, get_storage_info


class FakeEvent:
    """Mock Telethon event for testing userbot commands."""

    def __init__(self, sender_id: int, raw_text: str) -> None:
        self.sender_id = sender_id
        self.raw_text = raw_text
        self.edits: list[str] = []

    async def edit(self, text: str) -> None:
        self.edits.append(text)


class Stage1Tests(unittest.IsolatedAsyncioTestCase):
    def test_config_requires_api_credentials(self) -> None:
        with self.assertRaises(ConfigError):
            Config.load(environ={"API_ID": "", "API_HASH": "abc"})
        with self.assertRaises(ConfigError):
            Config.load(environ={"API_ID": "12345", "API_HASH": ""})

    def test_config_defaults_and_overrides(self) -> None:
        cfg = Config.load(
            environ={
                "API_ID": "999",
                "API_HASH": "secret_hash_value",
                "CMD_PREFIX": "!",
                "MAX_CONCURRENT": "3",
                "AUTO_DELETE": "false",
            }
        )
        self.assertEqual(cfg.api_id, 999)
        self.assertEqual(cfg.cmd_prefix, "!")
        self.assertEqual(cfg.max_concurrent, 3)
        self.assertFalse(cfg.auto_delete)
        self.assertEqual(cfg.upload_limit_mb, 2000)
        self.assertEqual(cfg.http_port, 8080)
        self.assertIsNone(cfg.owner_id)
        self.assertIsNone(cfg.ytdlp_cookies_file)

        with_cookies = Config.load(
            environ={
                "API_ID": "999",
                "API_HASH": "secret_hash_value",
                "YTDLP_COOKIES_FILE": " ~/.userbot/youtube-cookies.txt ",
            }
        )
        self.assertEqual(with_cookies.ytdlp_cookies_file, Path.home() / ".userbot" / "youtube-cookies.txt")

    def test_telegram_proxy_config(self) -> None:
        direct = Config.load(environ={"API_ID": "123", "API_HASH": "hash"})
        self.assertEqual(direct.telegram_proxy, "")
        self.assertIsNone(direct.telegram_proxy_config)

        socks = Config.load(environ={
            "API_ID": "123", "API_HASH": "hash",
            "TELEGRAM_PROXY": " socks5://user:p%40ss@127.0.0.1:1080 ",
        })
        self.assertEqual(socks.telegram_proxy_config, {
            "proxy_type": "socks5", "addr": "127.0.0.1", "port": 1080,
            "rdns": True, "username": "user", "password": "p@ss",
        })

        http = Config.load(environ={
            "API_ID": "123", "API_HASH": "hash", "TELEGRAM_PROXY": "http://proxy.local:8080",
        })
        self.assertEqual(http.telegram_proxy_config, {
            "proxy_type": "http", "addr": "proxy.local", "port": 8080, "rdns": True,
        })

        for bad in ("ftp://127.0.0.1:21", "socks5://127.0.0.1", "socks5://:1080", "http://host:99999"):
            with self.assertRaises(ConfigError):
                Config.load(environ={"API_ID": "123", "API_HASH": "hash", "TELEGRAM_PROXY": bad})

    def test_active_ytdlp_cookies_file_prefers_saved_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            fallback_file = data_dir / "fallback.txt"
            cfg = Config.load(
                environ={
                    "API_ID": "999",
                    "API_HASH": "secret_hash_value",
                    "DATA_DIR": str(data_dir),
                    "YTDLP_COOKIES_FILE": str(fallback_file),
                }
            )
            managed_file = data_dir / "youtube-cookies.txt"
            self.assertEqual(cfg.managed_youtube_cookies_file, managed_file)
            self.assertEqual(cfg.active_ytdlp_cookies_file, fallback_file)

            managed_file.touch()
            self.assertEqual(cfg.active_ytdlp_cookies_file, managed_file)

    def test_owner_filter(self) -> None:
        owner = resolve_owner_id(None, 111222)
        self.assertEqual(owner, 111222)
        self.assertTrue(is_owner(111222, owner))
        self.assertFalse(is_owner(999888, owner))
        self.assertFalse(is_owner(None, owner))
        self.assertEqual(resolve_owner_id(555, 111222), 555)

    def test_parse_command(self) -> None:
        self.assertEqual(parse_command(".ping", "."), ("ping", ""))
        self.assertEqual(parse_command("  .yt https://youtu.be/abc 720 ", "."), ("yt", "https://youtu.be/abc 720"))
        self.assertIsNone(parse_command("hello world", "."))
        self.assertIsNone(parse_command(".", "."))

    def test_storage_info_and_log_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            info = get_storage_info(tmp_path / "nonexistent_subdir")
            self.assertIsNotNone(info)
            assert info is not None
            self.assertGreater(info.total, 0)
            self.assertEqual(format_bytes(1024), "1.00 KB")

            logger = setup_logging(tmp_path, level="INFO", secrets_to_redact=["supersecret_hash"])
            logger.info("Connecting to Telegram with hash supersecret_hash")
            for handler in list(logger.handlers):
                handler.flush()
                handler.close()
                logger.removeHandler(handler)
            log_text = (tmp_path / "userbot.log").read_text(encoding="utf-8")
            self.assertNotIn("supersecret_hash", log_text)
            self.assertIn("[REDACTED]", log_text)

    async def test_stage1_commands_owner_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = Config.load(
                environ={
                    "API_ID": "123",
                    "API_HASH": "hash_xyz",
                    "DATA_DIR": str(tmp_path / "data"),
                    "DOWNLOAD_DIR": str(tmp_path / "dl"),
                }
            )
            ctx = AppContext(config=cfg, owner_id=42, started_at=time.monotonic() - 10)

            # Ignore messages from other accounts.
            non_owner_evt = FakeEvent(sender_id=99, raw_text=".ping")
            handled = await dispatch_message(non_owner_evt, ctx)
            self.assertFalse(handled)
            self.assertEqual(non_owner_evt.edits, [])

            menu_evt = FakeEvent(sender_id=42, raw_text=".menu")
            self.assertTrue(await dispatch_message(menu_evt, ctx))
            self.assertEqual(len(menu_evt.edits), 1)
            self.assertIn(".ping", menu_evt.edits[0])
            self.assertIn(".sys", menu_evt.edits[0])
            self.assertFalse(await dispatch_message(FakeEvent(sender_id=42, raw_text=".help"), ctx))

            # .ping
            ping_evt = FakeEvent(sender_id=42, raw_text=".ping")
            self.assertTrue(await dispatch_message(ping_evt, ctx))
            self.assertEqual(len(ping_evt.edits), 2)
            self.assertIn("Pong!", ping_evt.edits[-1])

            # .sys
            sys_evt = FakeEvent(sender_id=42, raw_text=".sys")
            self.assertTrue(await dispatch_message(sys_evt, ctx))
            self.assertEqual(len(sys_evt.edits), 1)
            self.assertIn("System Status", sys_evt.edits[0])
            self.assertIn("Storage:", sys_evt.edits[0])
            self.assertIn("CPU cores:", sys_evt.edits[0])
            self.assertIn("Services:", sys_evt.edits[0])

    async def test_menu_posts_dashboard_and_falls_back_to_text(self) -> None:
        cfg = Config.load(environ={"API_ID": "123", "API_HASH": "hash", "CMD_PREFIX": "!"})
        chat = object()
        result = SimpleNamespace(click=AsyncMock())
        client = SimpleNamespace(inline_query=AsyncMock(return_value=[result]))
        ctx = AppContext(
            config=cfg, owner_id=42, started_at=time.monotonic(), client=client, magnet_menu_username="menu_bot",
        )
        event = FakeEvent(sender_id=42, raw_text="!menu")
        event.id = 5
        event.get_input_chat = AsyncMock(return_value=chat)
        event.delete = AsyncMock()

        async def post_menu(**_kwargs):
            event.delete.assert_not_awaited()
            return SimpleNamespace()

        result.click.side_effect = post_menu

        self.assertTrue(await dispatch_message(event, ctx))
        client.inline_query.assert_awaited_once()
        username, query = client.inline_query.await_args.args
        self.assertEqual(username, "menu_bot")
        self.assertRegex(query, r"^menu:[0-9a-f]{16}$")
        self.assertEqual(client.inline_query.await_args.kwargs, {"entity": chat})
        result.click.assert_awaited_once_with(entity=chat, reply_to=None)
        event.delete.assert_awaited_once_with()
        self.assertEqual(event.edits, [])

        fallback = FakeEvent(sender_id=42, raw_text="!menu")
        fallback.id = 6
        fallback.get_input_chat = event.get_input_chat
        fallback.delete = AsyncMock()
        result.click.side_effect = RuntimeError("Inline messages are restricted")
        with self.assertLogs("userbot.inline_menu", level="WARNING"):
            self.assertTrue(await dispatch_message(fallback, ctx))
        fallback.delete.assert_not_awaited()
        self.assertEqual(len(fallback.edits), 1)
        for command in ("!sys", "!yt", "!mirror", "!history", "!link"):
            self.assertIn(command, fallback.edits[0])

    async def test_companion_bot_routes_dashboard_help_and_checks_owner(self) -> None:
        cfg = Config.load(environ={
            "API_ID": "123", "API_HASH": "hash", "CMD_PREFIX": "!", "MAGNET_MENU_BOT_TOKEN": "456:fake",
        })
        ctx = AppContext(config=cfg, owner_id=42, self_id=43, started_at=time.monotonic())
        handlers = {}

        def on(event):
            name, pattern = event

            def register(handler):
                handlers[name] = (re.compile(pattern), handler)
                return handler

            return register

        companion = SimpleNamespace(
            on=on,
            start=AsyncMock(),
            get_me=AsyncMock(return_value=SimpleNamespace(id=456, bot=True, username="menu_bot")),
        )
        telethon = SimpleNamespace(
            TelegramClient=Mock(return_value=companion),
            Button=SimpleNamespace(inline=lambda label, data: (label, data.encode("ascii"))),
            events=SimpleNamespace(
                InlineQuery=lambda pattern: ("query", pattern),
                CallbackQuery=lambda pattern: ("button", pattern),
                NewMessage=lambda pattern: ("start", pattern),
            ),
        )
        errors = SimpleNamespace(MessageNotModifiedError=MessageNotModifiedError)

        with patch.dict(sys.modules, {"telethon": telethon, "telethon.errors": errors}):
            await start_inline_bot(ctx)
            query_pattern, query_handler = handlers["query"]
            button_pattern, button_handler = handlers["button"]
            post = SimpleNamespace(click=AsyncMock())
            ctx.client = SimpleNamespace(inline_query=AsyncMock(return_value=[post]))
            command = FakeEvent(sender_id=42, raw_text="!menu")
            command.id = 5
            command.get_input_chat = AsyncMock(return_value=object())
            self.assertTrue(await dispatch_message(command, ctx))
            match = query_pattern.fullmatch(ctx.client.inline_query.await_args.args[1])
            self.assertIsNotNone(match)
            self.assertEqual(query_pattern.fullmatch("magnet:abc123")[1], "abc123")
            self.assertIsNotNone(button_pattern.match(b"magnet:abc123:page:0:1"))

            outsider = SimpleNamespace(sender_id=42, pattern_match=match, answer=AsyncMock())
            await query_handler(outsider)
            outsider.answer.assert_awaited_once_with([], cache_time=0, private=True)

            result = object()
            article = Mock(return_value=result)
            query = SimpleNamespace(
                sender_id=43, pattern_match=match, builder=SimpleNamespace(article=article), answer=AsyncMock(),
            )
            await query_handler(query)
            query.answer.assert_awaited_once_with([result], cache_time=0, private=True)
            overview = article.call_args.kwargs
            buttons = dict(button for row in overview["buttons"] for button in row)

            async def press(data, sender_id=42):
                self.assertIsNotNone(button_pattern.match(data))
                event = SimpleNamespace(sender_id=sender_id, data=data, answer=AsyncMock(), edit=AsyncMock())
                await button_handler(event)
                return event

            categories = {
                "System": "`!sys`",
                "YouTube & Media": "`!yt <url> [resolution]`",
                "Mirror & Storage": "`!mirror <url|magnet>`",
                "Tasks": "`!history [count]`",
                "Direct Links": "`!unlink <id>`",
                "Command Access": "`!grant <user_id> <commands>`",
                "Auto-reply & Moderation": "`!schedule <time> <text|reply>`",
                "Group & Extras": "`!afk [reason|off]`",
                "Automation & Ops": "`!autoforward <src> <dst>",
                "Prayer Times": "`!azan <tempat>`",
            }
            self.assertEqual(list(buttons), ["Tasks", "Files", "Links", "System", "Access", "Help", "Pause queue"])
            denied = await press(buttons["Help"], sender_id=7)
            denied.answer.assert_awaited_once_with("Only the userbot owner can use this menu.", alert=True)
            denied.edit.assert_not_awaited()

            help_page = await press(buttons["Help"])
            self.assertIn("Command Help", help_page.edit.await_args.args[0])
            choices = dict(button for row in help_page.edit.await_args.kwargs["buttons"] for button in row)
            self.assertEqual(list(choices), [*categories, "Menu"])
            for label, command_text in categories.items():
                category = await press(choices[label])
                category.answer.assert_awaited_once_with()
                self.assertIn(command_text, category.edit.await_args.args[0])
                navigation = dict(button for row in category.edit.await_args.kwargs["buttons"] for button in row)
                back = await press(navigation["Back"])
                choices = dict(button for row in back.edit.await_args.kwargs["buttons"] for button in row)

            home = await press(choices["Menu"])
            self.assertEqual(home.edit.await_args.args[0], overview["text"])
            self.assertEqual([label for row in home.edit.await_args.kwargs["buttons"] for label, _ in row], list(buttons))

            legacy = await press(b"help:system")
            legacy.answer.assert_awaited_once_with("This menu has expired. Send the command again.", alert=True)
            legacy.edit.assert_not_awaited()



class ProfileTests(unittest.IsolatedAsyncioTestCase):
    class User(SimpleNamespace):
        first_name = None
        last_name = None
        username = None
        usernames = None
        deleted = False
        bot = False
        verified = False

    class Photo:
        pass

    class RPCError(Exception):
        pass

    def setUp(self) -> None:
        self.me = self.User(id=43, first_name="Signed-in", last_name="Account", username="account")
        self.full = SimpleNamespace(about=None, profile_photo=None, fallback_photo=None)
        self.client = AsyncMock(return_value=SimpleNamespace(full_user=self.full, users=[]))
        self.client.get_me = AsyncMock(return_value=self.me)
        self.request = Mock(side_effect=lambda user: user)
        telegram = patch.dict(sys.modules, {
            "telethon": SimpleNamespace(),
            "telethon.errors": SimpleNamespace(RPCError=self.RPCError),
            "telethon.tl.functions.users": SimpleNamespace(GetFullUserRequest=self.request),
            "telethon.tl.types": SimpleNamespace(Photo=self.Photo, User=self.User),
        })
        telegram.start()
        self.addCleanup(telegram.stop)
        config = Config.load(environ={"API_ID": "123", "API_HASH": "test"})
        self.ctx = AppContext(config=config, owner_id=42, self_id=43, started_at=time.monotonic(), client=self.client)

    async def test_profile_uses_the_signed_in_account(self) -> None:
        event = FakeEvent(sender_id=42, raw_text=".profile")
        event.reply = AsyncMock()
        self.full.about = "Hello <world>"
        self.full.profile_photo = self.Photo()

        self.assertTrue(await dispatch_message(event, self.ctx))
        self.client.get_me.assert_awaited_once()
        self.request.assert_called_once_with(self.me)
        self.client.assert_awaited_once_with(self.me)
        event.reply.assert_awaited_once()
        text = event.reply.await_args.args[0]
        self.assertIn("Signed-in Account", text)
        self.assertIn("@account", text)
        self.assertIn("<code>43</code>", text)
        self.assertIn("Hello &lt;world&gt;", text)
        self.assertEqual(event.reply.await_args.kwargs, {"file": self.full.profile_photo, "parse_mode": "html"})

    async def test_profile_replies_to_the_sender_and_falls_back_when_media_is_blocked(self) -> None:
        sender = self.User(id=77, first_name="A&B", bot=True, usernames=[SimpleNamespace(active=True, username="demo")])
        original = SimpleNamespace(
            chat_id=-100, get_sender=AsyncMock(return_value=sender), reply=AsyncMock(side_effect=[self.RPCError(), None]),
        )
        event = FakeEvent(sender_id=42, raw_text=".profile")
        event.is_reply = True
        event.chat_id = -100
        event.get_reply_message = AsyncMock(return_value=original)
        event.reply = AsyncMock()
        self.full.fallback_photo = self.Photo()

        self.assertTrue(await dispatch_message(event, self.ctx))
        self.client.get_me.assert_not_awaited()
        self.client.assert_awaited_once_with(sender)
        event.reply.assert_not_awaited()
        first, second = original.reply.await_args_list
        self.assertIs(first.kwargs["file"], self.full.fallback_photo)
        self.assertEqual(second.kwargs, {"parse_mode": "html", "link_preview": False})
        self.assertIn("A&amp;B", second.args[0])
        self.assertIn("@demo", second.args[0])
        self.assertIn("<code>77</code>", second.args[0])
        self.assertIn("Bot", second.args[0])

    async def test_profile_keeps_basic_details_in_the_command_chat(self) -> None:
        sender = self.User(id=77, first_name="Example")
        original = SimpleNamespace(chat_id=-200, get_sender=AsyncMock(return_value=sender), reply=AsyncMock())
        event = FakeEvent(sender_id=42, raw_text=".profile")
        event.is_reply = True
        event.chat_id = -100
        event.get_reply_message = AsyncMock(return_value=original)
        event.reply = AsyncMock()
        self.client.side_effect = self.RPCError()

        self.assertTrue(await dispatch_message(event, self.ctx))
        original.reply.assert_not_awaited()
        event.reply.assert_awaited_once()
        self.assertIn("Example", event.reply.await_args.args[0])

    async def test_profile_ignores_non_owners_and_handles_unavailable_senders(self) -> None:
        outsider = FakeEvent(sender_id=7, raw_text=".profile")
        self.assertFalse(await dispatch_message(outsider, self.ctx))

        for original in (None, SimpleNamespace(get_sender=AsyncMock(return_value=SimpleNamespace(title="Channel")))):
            event = FakeEvent(sender_id=42, raw_text=".profile")
            event.is_reply = True
            event.get_reply_message = AsyncMock(return_value=original)
            event.reply = AsyncMock()
            self.assertTrue(await dispatch_message(event, self.ctx))
            event.reply.assert_awaited_once_with("This message has no visible Telegram user profile.")
        self.client.get_me.assert_not_awaited()
        self.client.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
