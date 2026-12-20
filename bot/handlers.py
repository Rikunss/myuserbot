"""Parse and route userbot commands and respond in the command chat."""

from __future__ import annotations

import asyncio
import logging
import math
import platform
import re
import shlex
import shutil
import sys
import time
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .auth import GRANTABLE_COMMANDS, CommandGrants, is_owner
from .config import Config
from .cookies import MAX_COOKIE_FILE_BYTES, CookieInputError, parse_youtube_cookies, write_youtube_cookies
from .download_tasks import (
    DownloadOutput,
    DownloadRequest,
    create_task_download_dir,
    parse_download_mode,
    resolve_task_output,
    submit_download,
)
from .fileserver import FileServer, LinkEntry, is_path_within_dir
from .inline_bot import send_inline_menu
from .inline_menu import InlineMenu, MenuClick, display_name, is_owner_chat
from .link_sources import LinkSource, LinkSourceError, is_html_page, resolve_http_source
from .magnet_menu import MagnetSelection, format_magnet_page, get_magnet_page
from .media import prepare_upload_paths
from .mega import HANDLE as MEGA_HANDLE, MegaError, download_mega_file, list_mega_folder, parse_mega_share
from .mirror import Aria2Client, TorrentFile, download_via_aria2
from .progress import ProgressReporter, ProgressSnapshot
from .queue import TaskQueue, TaskRecord, TaskScope
from .speedtest import run_speedtest
from .storage import (
    check_min_free_space,
    delete_download,
    format_bytes,
    format_duration,
    get_battery_info,
    get_cpu_info,
    get_entry_size,
    get_ram_info,
    get_storage_info,
    list_downloads,
    read_log_tail,
    resolve_safe_download_path,
    same_filesystem,
)
from .uploader import upload_files
from .ytdl import (
    DEFAULT_MAX_RESOLUTION,
    MAX_PLAYLIST_ITEMS,
    YtdlError,
    available_video_heights,
    download_media,
    inspect_metadata,
    is_explicit_playlist_url,
    is_youtube_url,
    is_ytdlp_url,
    list_playlist_items,
    media_duration,
    parse_resolution,
)

try:
    from telethon.errors import FloodWaitError, MessageNotModifiedError
    from telethon.tl.types import InputMediaPhotoExternal
except ImportError:  # pragma: no cover - fallback for tests without Telethon
    InputMediaPhotoExternal = None

    class FloodWaitError(Exception):
        def __init__(self, seconds: int = 1) -> None:
            self.seconds = seconds
            super().__init__(f"FloodWait {seconds}s")

    class MessageNotModifiedError(Exception):
        pass


logger = logging.getLogger("userbot.handlers")
FILE_PAGE_SIZE = 10
LINK_PAGE_SIZE = 10
LINK_TTL_PRESETS = ("30m", "2h", "1d")
MAX_BATCH_URLS = 10
HELP_TITLE = "**Telegram Mirror Userbot Commands**"


@dataclass
class AppContext:
    """Runtime context shared by command handlers."""

    config: Config
    owner_id: int
    started_at: float
    client: Any = None
    queue: TaskQueue | None = None
    mirror: Aria2Client | None = None
    fileserver: FileServer | None = None
    stop_event: asyncio.Event | None = None
    restart_requested: bool = False
    self_id: int | None = None
    cookie_update_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    magnet_selections: dict[str, MagnetSelection] = field(default_factory=dict)
    magnet_menu_bot: Any = None
    magnet_menu_username: str | None = None
    inline_menus: dict[str, InlineMenu] = field(default_factory=dict)
    inline_info_lookup: asyncio.Task[dict] | None = None
    pending_progress_deletions: set[asyncio.Task[None]] = field(default_factory=set)
    pending_menu_expirations: set[asyncio.Task[None]] = field(default_factory=set)
    log_chat_id: int | None = None
    activity_cache: dict[int, str] = field(default_factory=dict)
    pm_permit_enabled: bool = False
    pm_warned: dict[int, float] = field(default_factory=dict)
    pm_pending: dict[int, dict[str, Any]] = field(default_factory=dict)
    self_username: str | None = None
    afk_replies: dict[int, float] = field(default_factory=dict)
    flood_hits: dict[tuple[int, int], list[float]] = field(default_factory=dict)
    reminders: dict[int, asyncio.Task[Any]] = field(default_factory=dict)
    reminder_counter: int = 0
    autodelete_tasks: set[asyncio.Task[None]] = field(default_factory=set)
    automation_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    antidelete_cache: dict[int, Any] = field(default_factory=dict)
    autodl_seen: dict[str, float] = field(default_factory=dict)
    background_tasks: list[asyncio.Task[Any]] = field(default_factory=list)
    health_alerts: dict[str, float] = field(default_factory=dict)
    night_paused: bool = False
    storage_paused: bool = False
    queue_pause_owned: bool = False
    last_health_check: float = 0.0
    command_grants: CommandGrants = field(init=False)

    def __post_init__(self) -> None:
        self.command_grants = CommandGrants(self.config.db_path, self.owner_id)


class DelegatedCommand:
    """Keep the incoming command as context and edit a bot-authored reply."""

    def __init__(self, origin: Any, scope: TaskScope) -> None:
        self.origin = origin
        self.scope = scope
        self._response = None
        self._edit_lock = asyncio.Lock()

    def __getattr__(self, name: str) -> Any:
        return getattr(self.origin, name)

    async def edit(self, text: str) -> None:
        async with self._edit_lock:
            if self._response is None:
                self._response = await self.origin.reply(text, link_preview=False)
            else:
                await self._response.edit(text, link_preview=False)

    async def reply(self, *args: Any, **kwargs: Any) -> Any:
        # Keep the delegated scope when a handler replies and uses the reply as a target.
        reply = await self.origin.reply(*args, **kwargs)
        return DelegatedCommand(reply, self.scope)


def delegated_task_scope(event: Any) -> TaskScope | None:
    return event.scope if isinstance(event, DelegatedCommand) else None


def parse_command(text: str | None, prefix: str) -> tuple[str, str] | None:
    """Return the command name and arguments if the message starts with the command prefix."""
    if not text:
        return None
    stripped = text.strip()
    if not stripped.startswith(prefix):
        return None
    body = stripped[len(prefix) :].strip()
    if not body:
        return None
    parts = body.split(maxsplit=1)
    cmd = parts[0].lower()
    args = parts[1].strip() if len(parts) > 1 else ""
    return cmd, args


async def safe_edit(target: Any, text: str) -> bool:
    """Edit a message and handle FloodWaitError and MessageNotModifiedError."""
    while True:
        try:
            await target.edit(text)
            return True
        except MessageNotModifiedError:
            return False
        except FloodWaitError as exc:
            wait_sec = max(1, int(getattr(exc, "seconds", 1))) + 1
            logger.warning("FloodWait while editing a message. Waiting %d seconds.", wait_sec)
            await asyncio.sleep(wait_sec)
        except Exception:
            logger.exception("Could not edit the message.")
            return False


async def set_message_reaction(ctx: AppContext, event: Any, emoji: str) -> None:
    """Put a status emoji on a command message. Failures are ignored."""
    client = ctx.client
    message_id = getattr(event, "id", None)
    get_input_chat = getattr(event, "get_input_chat", None)
    if client is None or not callable(client) or not isinstance(message_id, int) or not callable(get_input_chat):
        return
    try:
        from telethon.tl.functions.messages import SendReactionRequest
        from telethon.tl.types import ReactionEmoji

        peer = await get_input_chat()
        await client(SendReactionRequest(
            peer=peer, msg_id=message_id, reaction=[ReactionEmoji(emoticon=emoji)],
        ))
    except Exception as exc:
        logger.debug("Could not set a message reaction (%s).", type(exc).__name__)


def owns_command_message(event: Any, ctx: AppContext) -> bool:
    return not isinstance(event, DelegatedCommand) and (
        ctx.self_id is None or getattr(event, "sender_id", None) == ctx.self_id
    )


async def command_feedback(event: Any, ctx: AppContext, text: str) -> Any:
    """Show feedback and return the message carrying it."""
    if owns_command_message(event, ctx):
        return event if await safe_edit(event, text) else None
    return await event.reply(text)


async def handle_access(event: Any, cmd: str, args: str, ctx: AppContext) -> None:
    """List, grant, or revoke access from the owner's command."""
    if cmd == "access":
        from .command_menus import handle_access_menu

        await handle_access_menu(event, ctx, args)
        return

    prefix = ctx.config.cmd_prefix
    parts = args.replace(",", " ").split()
    user_id = None
    if parts and re.fullmatch(r"[0-9]{1,19}", parts[0]):
        user_id = int(parts.pop(0))
    elif getattr(event, "is_reply", False):
        reply = await event.get_reply_message()
        user_id = getattr(reply, "sender_id", None)
    if not isinstance(user_id, int) or not 0 < user_id < 2**63:
        await command_feedback(event, ctx, "Enter a Telegram user ID or reply to a message from that user.")
        return
    if user_id in {ctx.owner_id, ctx.self_id}:
        await command_feedback(event, ctx, "Choose a Telegram user other than the owner or userbot account.")
        return

    commands = {part.removeprefix(prefix).lower() for part in parts}
    try:
        remaining = ctx.command_grants.update(user_id, commands, grant=(cmd == "grant"))
    except ValueError:
        choices = ", ".join(f"`{prefix}{command}`" for command in sorted(GRANTABLE_COMMANDS))
        await command_feedback(event, ctx, f"Choose from {choices}.")
        return

    listed = ", ".join(f"`{prefix}{command}`" for command in remaining)
    message = (
        f"User `{user_id}` can use {listed}." if listed
        else f"User `{user_id}` has no delegated commands."
    )
    await command_feedback(event, ctx, message)


def help_sections(prefix: str) -> dict[str, tuple[str, str]]:
    p = prefix
    return {
        "system": (
            "System",
            f"`{p}menu`, `{p}profile`, `{p}ping`, `{p}sys`, `{p}speedtest`, `{p}logs [count]`, `{p}setlog [off|status]`\n"
            f"`{p}pmpermit [on|off]`, `{p}approve|disapprove|block|unblock [id]`, `{p}listapproved`\n"
            f"`{p}update [status]`, `{p}restart`, `{p}backup <pass>`, `{p}restore <pass>`",
        ),
        "media": (
            "YouTube & Media",
            f"`{p}yt <url> [resolution]`, `{p}ytaudio <url> [mp3]`, `{p}info <url>`, `{p}ytplay <url> [start-end] [resolution]`\n"
            f"`{p}cookie <NAME=value>`, `{p}menuimage [clear]`, `{p}preview <file|folder>`, `{p}peek` / `{p}peek <chat> [count]`, `{p}thumb <file> [seconds]`\n"
            f"`{p}compress <file> [crf]`, `{p}convert <file> mp3`, `{p}trim <file> <start> <end>`, "
            f"`{p}screenshot <file> [sec]`, `{p}resize <file> <wxh>`, `{p}toaudio|tovideo <file>`",
        ),
        "mirror": (
            "Mirror & Storage",
            f"`{p}mirror <url|magnet>`, `{p}grab [all]`, `{p}batch` — Queue downloads from links, magnets, or replies\n"
            f"`{p}ls [keyword]`, `{p}del <file|all>`, `{p}upload <filename|folder>`, `{p}dupes`, `{p}files <id>`, `{p}select <id> <files>`",
        ),
        "tasks": (
            "Tasks",
            f"`{p}status`, `{p}cancel <id>`, `{p}history [count]`, `{p}retry <id>`",
        ),
        "links": (
            "Direct Links",
            f"`{p}link [url|filename] [--ttl 2h] [--share] [--once|--max N]`, `{p}links [page]`, `{p}unlink <id>`",
        ),
        "access": (
            "Command Access",
            f"`{p}grant <user_id> <commands>`, `{p}revoke <user_id> [commands]`, `{p}access [page]`",
        ),
        "autoreply": (
            "Auto-reply & Moderation",
            f"`{p}schedule <time> <text|reply>`, `{p}addsnip|remsnip|listsnip`, `{p}addfilter|remfilter|listfilter`\n"
            f"`{p}purge`, `{p}ban|unban|kick|mute|unmute [user_id]`, `{p}warn|warns|resetwarns [user_id]`, "
            f"`{p}addblacklist|remblacklist|listblacklist`",
        ),
        "extras": (
            "Group & Extras",
            f"`{p}afk [reason|off]`, `{p}setwelcome|setgoodbye <text|off>`, `{p}welcome|goodbye on|off`\n"
            f"`{p}antilink|antiforward|antichannel on|off`, `{p}antiflood <n> [s]`, `{p}save|get|clear <name>`, `{p}notes`\n"
            f"`{p}id`, `{p}whois`, `{p}adminlist`, `{p}promote|demote`, `{p}pin|unpin`, `{p}lock|unlock`\n"
            f"`{p}remind <time> <text>|list|del <id>|snooze <id> <time>`, `{p}autodelete <seconds|off>`\n"
            f"`{p}every <time> <text>|list|del <id>`, `{p}todo add <text>|list [all]|done <id>|del <id>`",
        ),
        "automation": (
            "Automation & Ops",
            f"`{p}autoforward <src> <dst> [copy|forward|upload] [all|media|text]`, `{p}autoforward list|off <src>`\n"
            f"`{p}antidelete on|off|status`, `{p}autodl <chat> [resolution]`, `{p}autodl list|off <chat>`\n"
            f"`{p}find <keyword> [--chat <id>] [--limit N]`, `{p}export <chat|here> [limit] [--media]`\n"
            f"`{p}captcha on [seconds]|off|status`, `{p}rss add <url> [chat] [--download]|list|del <id>`\n"
            f"`{p}autobackup <interval> [keep N]|off|status`, `{p}autocompress on|off|status`\n"
            f"`{p}storage`, `{p}clean [--days N] [--dry-run]`, `{p}health`, `{p}speedlimit <rate|off>`, "
            f"`{p}nightonly on|off|<start>-<end>|status`",
        ),
        "prayer": (
            "Prayer Times",
            f"`{p}azan <tempat>` — Jadwal sholat hari ini untuk kota/kecamatan di Indonesia (contoh `{p}azan tangerang`)",
        ),
    }


def build_help_text(prefix: str) -> str:
    """Build the full command list for chats where inline help is unavailable."""
    sections = [HELP_TITLE]
    sections.extend(f"**{title}**\n{commands}" for title, commands in help_sections(prefix).values())
    return "\n\n".join(sections)


async def handle_ping(event: Any) -> None:
    """Measure the round-trip time for a Telegram message edit."""
    start = time.monotonic()
    await safe_edit(event, "Pong...")
    elapsed_ms = (time.monotonic() - start) * 1000.0
    await safe_edit(event, f"Pong! `{elapsed_ms:.1f} ms`")


async def format_system_status(ctx: AppContext) -> str:
    """Build the system summary for the text command and inline controls."""
    uptime_s = time.monotonic() - ctx.started_at
    internal_info = get_storage_info(ctx.config.data_dir)
    download_info = get_storage_info(ctx.config.download_dir)
    ram = get_ram_info()
    cores, load_avg = get_cpu_info()
    battery = await get_battery_info()

    lines = [
        "**System Status**",
        f"• Uptime: `{format_duration(uptime_s)}`",
        f"• Runtime: `Python {platform.python_version()} ({platform.machine() or 'unknown'})`",
    ]

    if load_avg is not None:
        lines.append(
            f"• CPU cores: `{cores}` | Load: `{load_avg[0]:.2f}, {load_avg[1]:.2f}, {load_avg[2]:.2f}`"
        )
    else:
        lines.append(f"• CPU cores: `{cores}`")

    if same_filesystem(internal_info, download_info) and internal_info is not None:
        lines.append(
            f"• Storage: `{format_bytes(internal_info.free)}` free of `{format_bytes(internal_info.total)}` "
            f"(`{format_bytes(internal_info.used)}` used)"
        )
    else:
        int_str = (
            f"`{format_bytes(internal_info.free)}` free of `{format_bytes(internal_info.total)}`"
            if internal_info is not None
            else "unavailable"
        )
        dl_str = (
            f"`{format_bytes(download_info.free)}` free of `{format_bytes(download_info.total)}`"
            if download_info is not None
            else "unavailable"
        )
        lines.append(f"• Storage: Internal {int_str} | Download/SD {dl_str}")

    if ram.total_bytes is not None and ram.available_bytes is not None:
        used_ram = max(0, ram.total_bytes - ram.available_bytes)
        ram_str = (
            f"`{format_bytes(used_ram)}` used of `{format_bytes(ram.total_bytes)}` "
            f"(`{format_bytes(ram.available_bytes)}` available)"
        )
    else:
        ram_str = "unavailable on this OS"

    if ram.process_rss_bytes is not None:
        ram_str += f" | Bot RSS: `{format_bytes(ram.process_rss_bytes)}`"
    lines.append(f"• RAM: {ram_str}")

    if battery is not None:
        lines.append(f"• Battery: `{battery}`")
    else:
        lines.append("• Battery: `Termux:API unavailable`")

    active_tasks = ctx.queue.get_active_tasks() if ctx.queue is not None else []
    queued_count = sum(1 for t in active_tasks if t.status == "queued")
    running_count = len(active_tasks) - queued_count
    aria_state = "active" if (ctx.mirror is not None and await ctx.mirror.is_alive()) else "standby"
    fs_state = f"active (:{ctx.config.http_port})" if ctx.fileserver is not None else "inactive"
    lines.append(
        f"• Services: Tasks `{running_count}` running / `{queued_count}` queued | "
        f"aria2: `{aria_state}` | FileServer: `{fs_state}`"
    )
    lines.append(
        f"• Queue: concurrency `{ctx.config.max_concurrent}` | per-user `{ctx.config.max_user_concurrent}`"
    )

    return "\n".join(lines)


async def handle_sys(event: Any, ctx: AppContext) -> None:
    await command_feedback(event, ctx, await format_system_status(ctx))


def _make_reporter(task: TaskRecord, event: Any) -> ProgressReporter:
    def _on_snap(snap: ProgressSnapshot) -> None:
        task.snapshot = snap

    return ProgressReporter(
        task.id,
        event,
        safe_edit,
        on_snapshot=_on_snap,
        batch=task.batch_label,
    )


async def _ensure_space_or_reply(event: Any, ctx: AppContext) -> bool:
    ctx.config.download_dir.mkdir(parents=True, exist_ok=True)
    enough, free_bytes = check_min_free_space(ctx.config.download_dir, ctx.config.min_free_gb)
    if not enough:
        await safe_edit(
            event,
            f"Not enough free space in `{ctx.config.download_dir}`. "
            f"Available `{format_bytes(free_bytes)}`, minimum required "
            f"`{ctx.config.min_free_gb:g} GB`.",
        )
        return False
    return True


async def _upload_with_split(
    *,
    ctx: AppContext,
    task: TaskRecord,
    event: Any,
    reporter: ProgressReporter,
    target_path: Path,
    selected_files: list[Path] | None = None,
    preserve_source: bool = False,
) -> tuple[int, int]:
    """Split files that exceed the upload limit, then upload them to the Telegram chat."""
    assert ctx.queue is not None
    assert task.temp_dir is not None

    upload_target = target_path
    compressed_path: Path | None = None
    if selected_files is None and target_path.is_file():
        from .maintenance import is_autocompress_enabled
        from .media import is_video_file

        limit_bytes = ctx.config.upload_limit_mb * 1024 * 1024
        if (
            is_autocompress_enabled(ctx.config.db_path)
            and target_path.stat().st_size > limit_bytes
            and is_video_file(target_path)
            and shutil.which("ffmpeg") is not None
        ):
            out_dir = task.temp_dir or ctx.config.temp_dir
            out_dir.mkdir(parents=True, exist_ok=True)
            compressed_target = out_dir / f"{target_path.stem}.fit.mp4"
            try:
                await reporter.update(
                    ProgressSnapshot(
                        stage="compressing to fit upload limit",
                        filename=target_path.name,
                        total=target_path.stat().st_size,
                    ),
                    force=True,
                )
                from .media_tools import compress_to_fit

                compressed_path = await compress_to_fit(
                    target_path, compressed_target, limit_bytes, cancel_event=task.cancel_event,
                )
                upload_target = compressed_path
            except asyncio.CancelledError:
                compressed_target.unlink(missing_ok=True)
                raise
            except Exception as exc:
                logger.warning("Auto-compress failed; the file will be split (%s).", type(exc).__name__)
                compressed_target.unlink(missing_ok=True)
                compressed_path = None
                upload_target = target_path
    total_size = (
        sum(get_entry_size(path) for path in selected_files)
        if selected_files is not None
        else get_entry_size(upload_target)
    )
    try:
        ctx.queue.set_status(task, "processing")
        await reporter.update(
            ProgressSnapshot(stage="preparing upload", filename=upload_target.name, total=total_size),
            force=True,
        )

        upload_paths, originals_split = await prepare_upload_paths(
            upload_target,
            upload_limit_mb=ctx.config.upload_limit_mb,
            temp_dir=task.temp_dir,
            cancel_event=task.cancel_event,
            selected_files=selected_files,
        )
        if selected_files is None and not preserve_source:
            tracked = [path for path in upload_paths if path != compressed_path]
            if tracked:
                ctx.queue.track_partial_paths(task, tracked)

        ctx.queue.set_status(task, "upload")
        auto_delete = ctx.config.auto_delete and not preserve_source
        uploaded = await upload_files(
            ctx.client,
            event.chat_id,
            upload_paths,
            reply_to=getattr(event, "id", None),
            reporter=reporter,
            auto_delete=auto_delete,
            cancel_event=task.cancel_event,
        )

        if auto_delete:
            for orig in originals_split:
                orig.unlink(missing_ok=True)
            if target_path.is_dir():
                shutil.rmtree(target_path, ignore_errors=True)
            elif target_path.is_file():
                target_path.unlink(missing_ok=True)

        return uploaded, total_size
    finally:
        if compressed_path is not None:
            compressed_path.unlink(missing_ok=True)


async def deliver_upload(
    ctx: AppContext, task: TaskRecord, reporter: ProgressReporter, output: DownloadOutput, reused: bool,
) -> str:
    uploaded, size = await _upload_with_split(
        ctx=ctx, task=task, event=reporter.target, reporter=reporter, target_path=output.path,
        selected_files=output.selected_files, preserve_source=reused,
    )
    name = output.path.name
    if output.selected_files:
        name = (
            output.selected_files[0].name if len(output.selected_files) == 1
            else f"{len(output.selected_files)} selected files"
        )
    upload_note = f" ({uploaded} uploads)" if uploaded > 1 else ""
    delete_note = " (local copy deleted)" if ctx.config.auto_delete and not reused else ""
    return f"Completed task `{task.id}` for `{display_name(name)}` ({format_bytes(size)}){upload_note}{delete_note}"


async def handle_yt(
    event: Any, args: str, ctx: AppContext, *, audio_only: bool, menu: MenuClick | None = None,
    batch_label: str | None = None,
) -> TaskRecord | None:
    """Handle the .yt and .ytaudio commands."""
    if ctx.queue is None:
        await safe_edit(event, "The task queue is unavailable.")
        return

    args, mode = parse_download_mode(args)
    tokens = args.split()
    if not tokens:
        p = ctx.config.cmd_prefix
        usage = f"`{p}ytaudio <url> [mp3]`" if audio_only else f"`{p}yt <url> [resolution]`"
        await safe_edit(event, f"Use {usage}")
        return

    url = tokens[0]
    delegated = delegated_task_scope(event) is not None
    if delegated and not _is_http_url(url):
        await safe_edit(event, "Use an HTTP or HTTPS URL.")
        return

    convert_mp3 = False
    max_res = DEFAULT_MAX_RESOLUTION

    if audio_only:
        if len(tokens) > 1:
            opt = tokens[1].lower()
            if opt == "mp3":
                convert_mp3 = True
            else:
                await safe_edit(
                    event,
                    f"Unknown option `{tokens[1]}`. Omit the option for m4a or opus, or use `mp3`.",
                )
                return
    else:
        if len(tokens) > 1:
            try:
                max_res = parse_resolution(tokens[1])
            except YtdlError as exc:
                await safe_edit(event, str(exc))
                return

    kind = "ytaudio" if audio_only else "yt"
    if audio_only:
        retry_cmd = f"{url} mp3" if convert_mp3 else url
        download_format = "audio:mp3" if convert_mp3 else "audio:original"
    else:
        retry_cmd = f"{url} {max_res}"
        download_format = f"video:{max_res}"

    async def fetch(task: TaskRecord, reporter: ProgressReporter, _fresh: bool) -> DownloadOutput:
        assert task.temp_dir is not None
        from .maintenance import get_speed_limit

        download_dir = create_task_download_dir(ctx, task, kind) if delegated else ctx.config.download_dir
        out_path = await download_media(
            url,
            download_dir=download_dir,
            temp_dir=task.temp_dir,
            cookies_file=None if delegated else ctx.config.active_ytdlp_cookies_file,
            audio_only=audio_only,
            convert_mp3=convert_mp3,
            max_resolution=max_res,
            filename_tag=task.id,
            reporter=reporter,
            cancel_event=task.cancel_event,
            register_cancel_hook=task.cancel_hooks.append,
            rate_limit=get_speed_limit(ctx.config.db_path),
            **({"proxy": ctx.config.telegram_proxy} if ctx.config.telegram_proxy and not delegated else {}),
        )
        if delegated:
            return resolve_task_output(out_path, download_dir)
        ctx.queue.track_partial_path(task, out_path)
        return DownloadOutput(out_path)

    return await submit_download(
        event, ctx, DownloadRequest(kind, url, download_format, retry_cmd, batch_label=batch_label),
        fetch, partial(deliver_upload, ctx), mode=mode, menu=menu,
    )


async def handle_ytplay(event: Any, args: str, ctx: AppContext) -> int | None:
    """Queue up to MAX_PLAYLIST_ITEMS videos from a YouTube playlist."""
    prefix = ctx.config.cmd_prefix
    usage = (
        f"Use `{prefix}ytplay <url> [start-end] [resolution]` "
        f"(up to {MAX_PLAYLIST_ITEMS} items, for example `1-5 480`)."
    )
    tokens = args.split()
    if not tokens:
        await safe_edit(event, usage)
        return None
    url = tokens[0]
    if not (_is_http_url(url) and is_youtube_url(url)):
        await safe_edit(event, "Use a YouTube playlist URL.")
        return None
    start: int | None = None
    end: int | None = None
    max_res = DEFAULT_MAX_RESOLUTION
    for token in tokens[1:]:
        range_match = re.fullmatch(r"(\d+)-(\d+)", token)
        if range_match is not None:
            start, end = int(range_match.group(1)), int(range_match.group(2))
            if start < 1 or end < start:
                await safe_edit(event, "Use a range like `1-5` where the end is after the start.")
                return None
            if end - start + 1 > MAX_PLAYLIST_ITEMS:
                await safe_edit(event, f"Playlist downloads are limited to {MAX_PLAYLIST_ITEMS} items at a time.")
                return None
            continue
        try:
            max_res = parse_resolution(token)
        except YtdlError as exc:
            await safe_edit(event, str(exc))
            return None
    if ctx.queue is None:
        await safe_edit(event, "The task queue is unavailable.")
        return None
    await safe_edit(event, "Reading the playlist...")
    try:
        items = await list_playlist_items(
            url, start=start or 1, end=end,
            cookies_file=ctx.config.active_ytdlp_cookies_file,
            **({"proxy": ctx.config.telegram_proxy} if ctx.config.telegram_proxy else {}),
        )
    except (OSError, YtdlError) as exc:
        await safe_edit(event, f"Could not read the playlist ({str(exc)[:200]}).")
        return None
    if not items:
        await safe_edit(event, "No videos were found in that playlist range.")
        return None
    items = items[:MAX_PLAYLIST_ITEMS]
    await safe_edit(event, f"Playlist: `{len(items)}` item(s). Queueing...")
    queued = 0
    results: list[str] = []
    for index, item in enumerate(items, start=1):
        title = display_name(str(item.get("title") or "Untitled"))
        try:
            progress = await event.reply(f"Playlist {index}/{len(items)}: {title}")
        except Exception:
            logger.exception("Could not send a playlist progress message.")
            results.append(f"• {index}. Could not create a progress message.")
            continue
        try:
            task = await handle_yt(
                progress, f"{item['url']} {max_res}", ctx, audio_only=False,
                batch_label=f"{index}/{len(items)}",
            )
        except Exception:
            logger.exception("Could not queue playlist item %d.", index)
            await safe_edit(progress, f"Could not queue playlist item {index}.")
            task = None
        if task is None:
            results.append(f"• {index}. {title} — see its progress message.")
        else:
            queued += 1
            results.append(f"• {index}. `{task.id}` — {title}")
    summary = f"**Playlist** · {queued}/{len(items)} queued\n" + "\n".join(results[:MAX_PLAYLIST_ITEMS])
    if len(summary) > 4000:
        summary = summary[:3997] + "…"
    await safe_edit(event, summary)
    return queued


async def get_torrent_reply(event: Any) -> tuple[Any, str] | None:
    if not hasattr(event, "get_reply_message"):
        return None
    reply = await event.get_reply_message()
    if reply is None or getattr(reply, "document", None) is None:
        return None
    file_obj = getattr(reply, "file", None)
    name = (getattr(file_obj, "name", None) or "").strip()
    mime = (getattr(file_obj, "mime_type", None) or "").lower()
    if not name.lower().endswith(".torrent") and mime != "application/x-bittorrent":
        return None
    return reply, (name or "reply.torrent")


async def _download_torrent(torrent: tuple[Any, str] | None) -> tuple[bytes, str] | None:
    if torrent is None:
        return None
    reply, name = torrent
    data = await reply.download_media(file=bytes)
    if not data:
        return None
    return bytes(data), name


async def handle_mirror(
    event: Any, args: str, ctx: AppContext, *, menu: MenuClick | None = None,
    batch_label: str | None = None,
) -> TaskRecord | None:
    """Handle .mirror with a URL, a magnet link, or a reply to a .torrent file."""
    if ctx.queue is None or ctx.mirror is None:
        await safe_edit(event, "Mirroring requires aria2 and an active task queue.")
        return

    args, mode = parse_download_mode(args)
    uri = args.strip()
    torrent_bytes: bytes | None = None
    source_label = uri

    if not uri:
        torrent_data = await _download_torrent(await get_torrent_reply(event))
        if torrent_data is None:
            await safe_edit(
                event,
                f"Use `{ctx.config.cmd_prefix}mirror <url|magnet>` or reply to a `.torrent` file with `{ctx.config.cmd_prefix}mirror`.",
            )
            return
        torrent_bytes, source_label = torrent_data

    is_magnet = uri.lower().startswith("magnet:")
    delegated = delegated_task_scope(event) is not None
    if delegated and uri and not (_is_http_url(uri) or _is_magnet_url(uri)):
        await safe_edit(event, "Use an HTTP or HTTPS URL or a magnet link.")
        return

    download_format = ("magnet:selected" if is_magnet else "file") if uri else None

    async def fetch(task: TaskRecord, reporter: ProgressReporter, fresh: bool) -> DownloadOutput:
        assert ctx.mirror is not None
        from .maintenance import apply_aria2_rate, get_speed_limit

        rate_limit = get_speed_limit(ctx.config.db_path)
        if rate_limit:
            ensure_daemon = getattr(ctx.mirror, "ensure_daemon", None)
            try:
                if callable(ensure_daemon):
                    await ensure_daemon()
                await apply_aria2_rate(ctx, rate_limit)
            except Exception as exc:
                logger.warning("Could not apply the aria2 speed limit (%s).", type(exc).__name__)
        download_dir = ctx.config.download_dir
        selected_paths: list[Path] = []
        if is_magnet or fresh or delegated:
            download_dir = create_task_download_dir(ctx, task, "mirror")

        async def _choose_files(files: list[TorrentFile]) -> set[int]:
            choice = asyncio.get_running_loop().create_future()
            selection = MagnetSelection(files, download_dir, choice, task.cancel_event, scope=task.scope)
            ctx.queue.set_status(task, "selecting")
            task.snapshot = ProgressSnapshot(stage="selecting files", filename="Magnet")
            ctx.magnet_selections[task.id] = selection
            try:
                prefix = ctx.config.cmd_prefix
                view = get_magnet_page(selection, 0, 1)
                message = format_magnet_page(task.id, selection, view, prefix=prefix)
                username = ctx.magnet_menu_username
                if ctx.client is not None and username:
                    try:
                        await asyncio.wait_for(
                            send_inline_menu(ctx.client, username, reporter.target, f"magnet:{task.id}"), timeout=10
                        )
                    except Exception as exc:
                        logger.warning("Could not send the magnet menu to the original chat (%s).", type(exc).__name__)
                    else:
                        message = f"Use the buttons in the reply to select files for magnet task `{task.id}`."
                await safe_edit(reporter.target, message)
                indices = await selection.choice
            finally:
                ctx.magnet_selections.pop(task.id, None)

            selected_paths.extend(item.path for item in files if item.index in indices)
            ctx.queue.set_status(task, "download")
            return indices

        out_path = await download_via_aria2(
            ctx.mirror,
            uri=uri or None,
            torrent_bytes=torrent_bytes,
            download_dir=download_dir,
            reporter=reporter,
            cancel_event=task.cancel_event,
            register_cancel_hook=task.cancel_hooks.append,
            track_path=None if is_magnet or delegated else lambda p: ctx.queue.track_partial_path(task, p),
            choose_files=_choose_files if is_magnet else None,
        )
        if not is_magnet and (fresh or delegated):
            return resolve_task_output(out_path, download_dir)
        ctx.queue.track_partial_path(task, out_path)
        return DownloadOutput(out_path, selected_paths if is_magnet else None)

    return await submit_download(
        event, ctx, DownloadRequest("mirror", source_label, download_format, uri or None, batch_label=batch_label),
        fetch, partial(deliver_upload, ctx), mode=mode, menu=menu,
    )


def _pending_magnet_selection(event: Any, ctx: AppContext, task_id: str) -> MagnetSelection | None:
    selection = ctx.magnet_selections.get(task_id.lower())
    scope = delegated_task_scope(event)
    if selection is not None and selection.pending and (scope is None or selection.scope == scope):
        return selection
    return None


async def handle_files(event: Any, args: str, ctx: AppContext) -> None:
    parts = args.split()
    try:
        if 1 <= len(parts) <= 2:
            folder_id = 0
            page = int(parts[1]) if len(parts) == 2 else 1
        elif len(parts) in {3, 4} and parts[1].lower() == "folder":
            folder_id = int(parts[2])
            page = int(parts[3]) if len(parts) == 4 else 1
        else:
            raise ValueError
    except ValueError:
        await safe_edit(event, f"Use `{ctx.config.cmd_prefix}files <id> [folder <number>] [page]`.")
        return

    task_id = parts[0].lower()
    selection = _pending_magnet_selection(event, ctx, task_id)
    if selection is None:
        await safe_edit(event, "This magnet task is no longer waiting for a file selection.")
        return
    try:
        view = get_magnet_page(selection, folder_id, page)
    except ValueError as exc:
        await safe_edit(event, str(exc))
        return
    await safe_edit(event, format_magnet_page(task_id, selection, view, prefix=ctx.config.cmd_prefix))


def _parse_magnet_selection(raw: str, files: list[TorrentFile]) -> set[int]:
    available = {item.index for item in files}
    if raw.lower() == "all":
        return available

    selected: set[int] = set()
    for part in raw.split(","):
        match = re.fullmatch(r"([1-9][0-9]*)(?:\s*-\s*([1-9][0-9]*))?", part.strip())
        if match is None:
            raise ValueError
        first = int(match[1])
        last = int(match[2]) if match[2] is not None else first
        if first not in available or last not in available or not 0 <= last - first < len(available):
            raise ValueError
        selected.update(range(first, last + 1))
    if not selected.issubset(available):
        raise ValueError
    return selected


async def handle_select(event: Any, args: str, ctx: AppContext) -> None:
    parts = args.split(maxsplit=1)
    if len(parts) != 2:
        await safe_edit(event, f"Use `{ctx.config.cmd_prefix}select <id> <1,3-5|all>`.")
        return
    task_id, raw = parts
    selection = _pending_magnet_selection(event, ctx, task_id)
    if selection is None:
        await safe_edit(event, "This magnet task is no longer waiting for a file selection.")
        return

    try:
        indices = _parse_magnet_selection(raw, selection.files)
    except ValueError:
        await safe_edit(event, "Choose file numbers from the list, such as `1,3-5`, or choose `all`.")
        return

    error = selection.confirm(indices, ctx.config.min_free_gb)
    if error is not None:
        await safe_edit(event, error)
        return

    await safe_edit(event, f"Task `{task_id.lower()}` will download the selected files ({len(indices)}).")


def parse_listing_args(args: str) -> tuple[str, str, int]:
    page = 1
    sort_by = "name"
    search_terms: list[str] = []
    tokens = iter(shlex.split(args))
    for token in tokens:
        if token == "--page":
            page = int(next(tokens, ""))
        elif token == "--sort":
            sort_by = next(tokens, "").lower()
        elif token.startswith("--"):
            raise ValueError("Unknown option")
        else:
            search_terms.append(token)
    if page < 1 or sort_by not in {"name", "size", "date"}:
        raise ValueError("Invalid page or sort order")
    return " ".join(search_terms), sort_by, page


async def handle_ls(event: Any, args: str, ctx: AppContext) -> None:
    """Search and sort the contents of DOWNLOAD_DIR and show one page."""
    try:
        query, sort_by, page = parse_listing_args(args)
    except ValueError:
        await safe_edit(
            event,
            f"Use `{ctx.config.cmd_prefix}ls [keyword] [--sort name|size|date] [--page N]`",
        )
        return

    entries, info = list_downloads(ctx.config.download_dir, query=query, sort_by=sort_by)
    if not entries:
        if query:
            await safe_edit(event, "No files or folders match your search.")
            return
        free_str = f" (`{format_bytes(info.free)}` free)" if info else ""
        await safe_edit(event, f"The download folder `{ctx.config.download_dir}` is empty.{free_str}")
        return

    page_count = (len(entries) + FILE_PAGE_SIZE - 1) // FILE_PAGE_SIZE
    if page > page_count:
        await safe_edit(event, f"Page out of range. Choose a page from 1 to {page_count}.")
        return
    start = (page - 1) * FILE_PAGE_SIZE
    lines = [
        f"**Download Folder** (`{ctx.config.download_dir}`)",
        f"Page {page}/{page_count} · Total items {len(entries)}",
    ]
    for name, size, is_dir in entries[start : start + FILE_PAGE_SIZE]:
        suffix = "/" if is_dir else ""
        lines.append(f"• `{name}{suffix}` — `{format_bytes(size)}`")
    total_size = sum(size for _, size, _ in entries)
    lines.append(f"\nTotal: `{format_bytes(total_size)}`")
    if info is not None:
        lines.append(f"Free space: `{format_bytes(info.free)}` of `{format_bytes(info.total)}`")
    await safe_edit(event, "\n".join(lines))


async def handle_del(event: Any, args: str, ctx: AppContext) -> None:
    """Delete files in DOWNLOAD_DIR, or clear the directory with 'all'."""
    if not args.strip():
        await safe_edit(event, f"Use `{ctx.config.cmd_prefix}del <filename|all>`.")
        return
    _, msg = delete_download(ctx.config.download_dir, args)
    await safe_edit(event, msg)


async def handle_status(event: Any, ctx: AppContext) -> None:
    """List running and queued tasks."""
    if ctx.queue is None:
        await safe_edit(event, "The task queue is unavailable.")
        return
    await safe_edit(event, ctx.queue.format_status_text(scope=delegated_task_scope(event)))


async def handle_cancel(event: Any, args: str, ctx: AppContext) -> None:
    """Cancel a task by ID."""
    if ctx.queue is None:
        await safe_edit(event, "The task queue is unavailable.")
        return
    task_id = args.strip().split()[0] if args.strip() else ""
    if not task_id:
        await safe_edit(event, f"Use `{ctx.config.cmd_prefix}cancel <id>`.")
        return
    _, msg = await ctx.queue.cancel(task_id, scope=delegated_task_scope(event))
    await safe_edit(event, msg)


def _is_remote_source(text: str) -> bool:
    lowered = text.strip().lower()
    return lowered.startswith(("http://", "https://", "magnet:"))


def _is_http_url(url: str) -> bool:
    if any(char.isspace() for char in url):
        return False
    try:
        parsed = urlparse(url)
        return parsed.scheme in {"http", "https"} and bool(parsed.hostname)
    except ValueError:
        return False


def _is_magnet_url(url: str) -> bool:
    return url.lower().startswith("magnet:?") and not any(char.isspace() for char in url)


def _thumbnail_url(metadata: dict) -> str | None:
    candidates = [metadata.get("thumbnail")]
    thumbnails = metadata.get("thumbnails")
    if isinstance(thumbnails, list):
        candidates.extend(item.get("url") for item in reversed(thumbnails) if isinstance(item, dict))

    first_url = None
    for url in candidates:
        if not isinstance(url, str) or not _is_http_url(url):
            continue
        if urlparse(url).path.lower().endswith((".jpg", ".jpeg", ".png")):
            return url
        if first_url is None:
            first_url = url
    return first_url


def format_media_info(metadata: dict) -> str:
    title = " ".join(str(metadata.get("title") or "").replace("`", "'").split())[:240] or "Untitled"
    seconds = media_duration(metadata)
    duration = format_duration(seconds) if seconds is not None else "unknown"
    heights = ", ".join(f"{height}p" for height in available_video_heights(metadata))
    return (
        f"**Media Info**\nTitle: `{title}`\nDuration: `{duration}`\n"
        f"Video resolutions: `{heights or 'unknown'}`"
    )


async def handle_info(event: Any, args: str, ctx: AppContext) -> None:
    """Show metadata and a thumbnail for one media item."""
    url = args.strip()
    if not _is_http_url(url):
        await safe_edit(event, f"Use `{ctx.config.cmd_prefix}info <url>` (HTTP/HTTPS)")
        return
    if is_explicit_playlist_url(url):
        await safe_edit(event, "Use the URL of a single video to preview it.")
        return

    delegated = delegated_task_scope(event) is not None
    await safe_edit(event, "Checking media metadata...")
    try:
        metadata = await inspect_metadata(
            url,
            cookies_file=None if delegated else ctx.config.active_ytdlp_cookies_file,
            **({"proxy": ctx.config.telegram_proxy} if ctx.config.telegram_proxy and not delegated else {}),
        )
    except (OSError, YtdlError) as exc:
        await safe_edit(event, f"Could not load the preview ({exc}).")
        return

    text = format_media_info(metadata)
    menu = None
    if ctx.client is not None and ctx.magnet_menu_username and ctx.queue is not None:
        from .download_menus import open_media_menu

        menu = await open_media_menu(event, ctx, url, text, available_video_heights(metadata))
    if menu is not None and menu.message is not None:
        event = menu.message
        edited = True
    else:
        edited = await safe_edit(event, text)
    thumbnail = _thumbnail_url(metadata)
    if thumbnail is not None and InputMediaPhotoExternal is not None:
        try:
            # Telegram fetches the image from the metadata URL and sends it as a photo reply.
            await event.reply("" if edited else text, file=InputMediaPhotoExternal(thumbnail))
        except Exception as exc:
            logger.warning("Could not show the thumbnail in Telegram (%s).", type(exc).__name__)


async def _read_cookie_reply(event: Any) -> str | None:
    if not hasattr(event, "get_reply_message"):
        return None
    try:
        reply = await event.get_reply_message()
        if reply is None or getattr(reply, "document", None) is None:
            return None
        size = getattr(getattr(reply, "file", None), "size", None)
        if not isinstance(size, int) or not 0 < size <= MAX_COOKIE_FILE_BYTES:
            raise CookieInputError("Use a cookie file no larger than 64 KiB.")
        data = await reply.download_media(file=bytes)
    except CookieInputError:
        raise
    except Exception:
        raise CookieInputError("Could not download the cookie file from Telegram.") from None

    if not isinstance(data, bytes) or len(data) > MAX_COOKIE_FILE_BYTES:
        raise CookieInputError("Could not read the Telegram cookie attachment.")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise CookieInputError("Use a plain-text cookie file in Netscape format.") from None


async def handle_cookie(event: Any, args: str, ctx: AppContext) -> None:
    """Replace this account's YouTube cookies from Saved Messages."""
    prefix = ctx.config.cmd_prefix
    if (
        ctx.self_id is None
        or getattr(event, "chat_id", None) != ctx.self_id
        or getattr(event, "sender_id", None) != ctx.self_id
    ):
        await safe_edit(event, f"Run `{prefix}cookie` in Saved Messages on the userbot account.")
        return

    try:
        async with ctx.cookie_update_lock:
            text = args or await _read_cookie_reply(event)
            if text is None:
                status = (
                    f"Send `{prefix}cookie NAME=value; OTHER=value` or reply to a "
                    f"Netscape cookie file with `{prefix}cookie`."
                )
            else:
                cookies = parse_youtube_cookies(text)
                write_youtube_cookies(
                    ctx.config.managed_youtube_cookies_file, cookies, download_dir=ctx.config.download_dir
                )
                status = "YouTube cookies saved. The next request will use them."
    except CookieInputError as exc:
        status = str(exc)
    except OSError:
        status = "Could not save YouTube cookies. Check DATA_DIR permissions."
    await safe_edit(event, status)


async def handle_batch(event: Any, args: str, ctx: AppContext) -> int | None:
    """Queue a separate task and create a progress message for each URL."""
    urls = [line.strip() for line in args.splitlines() if line.strip()]
    if not urls or len(urls) > MAX_BATCH_URLS:
        await safe_edit(
            event,
            f"Send `{ctx.config.cmd_prefix}batch` followed by 1–{MAX_BATCH_URLS} URLs, one per line.",
        )
        return
    if ctx.queue is None:
        await safe_edit(event, "The task queue is unavailable.")
        return
    if not await _ensure_space_or_reply(event, ctx):
        return

    queued = 0
    results: list[str] = []
    seen: set[str] = set()
    for index, url in enumerate(urls, start=1):
        if not (_is_http_url(url) or _is_magnet_url(url)):
            results.append(f"• URL {index} — invalid URL.")
            continue
        if url in seen:
            results.append(f"• URL {index} — skipped duplicate.")
            continue
        seen.add(url)
        youtube = is_youtube_url(url)
        if youtube and is_explicit_playlist_url(url):
            results.append(f"• URL {index} — use the URL of a single video.")
            continue
        if not youtube and ctx.mirror is None:
            results.append(f"• URL {index} — aria2 is unavailable.")
            continue

        try:
            progress_message = await event.reply(f"Preparing URL {index} of {len(urls)}...")
        except Exception:
            logger.exception("Could not send a batch progress message for URL %d.", index)
            results.append(f"• URL {index} — could not create a progress message.")
            continue

        try:
            batch_label = f"{index}/{len(urls)}"
            if youtube:
                task = await handle_yt(progress_message, url, ctx, audio_only=False, batch_label=batch_label)
            else:
                task = await handle_mirror(progress_message, url, ctx, batch_label=batch_label)
        except Exception:
            logger.exception("Could not prepare a batch task for URL %d.", index)
            await safe_edit(progress_message, f"Could not queue URL {index}.")
            task = None

        if task is None:
            results.append(f"• URL {index} — see its progress message for details.")
        else:
            queued += 1
            results.append(f"• URL {index} — `{task.id}` (`{task.kind}`)")

    heading = f"**Batch** · {queued}/{len(urls)} URLs queued"
    await safe_edit(event, "\n".join([heading, *results]))
    return queued


HEADER_NAME_PATTERN = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
FORBIDDEN_HEADERS = {"host", "content-length", "transfer-encoding", "connection"}
COOKIE_ERROR = 'Set `--cookie` to a value like `"name=value; other=value"`.'
HEADER_ERROR = 'Set `--header` to a value like `"Name: Value"`.'


def _parse_cookie_option(raw: str) -> str:
    value = raw.strip()
    if (
        not value or len(value) > 4096 or "=" not in value
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ValueError(COOKIE_ERROR)
    return value


def _parse_header_option(raw: str) -> tuple[str, str]:
    name, separator, value = raw.partition(":")
    name, value = name.strip(), value.strip()
    if (
        not separator or HEADER_NAME_PATTERN.fullmatch(name) is None or not value
        or len(value) > 2048
        or any((ord(char) < 32 and char != "\t") or ord(char) == 127 for char in value)
    ):
        raise ValueError(HEADER_ERROR)
    if name.lower() in FORBIDDEN_HEADERS:
        raise ValueError(f"The `{name}` header cannot be changed.")
    return name, value


def _parse_link_args(
    args: str, default_ttl_hours: float,
) -> tuple[str, float, str | None, bool, int | None, dict[str, str]]:
    """Parse trailing options while preserving quoted filenames."""
    source = args.strip()
    share = False
    ttl_hours = default_ttl_hours
    ttl_arg: str | None = None
    max_downloads: int | None = None
    extra_headers: dict[str, str] = {}
    ttl_error = "TTL must be a positive duration such as `30m`, `2h`, or `1d`."
    while True:
        cookie_match = re.search(r'''(?:^|\s)--cookie(?:\s+(?:"([^"]*)"|'([^']*)'|(\S+)))?$''', source)
        if cookie_match is not None:
            raw_cookie = next((group for group in cookie_match.groups() if group is not None), "")
            cookie_value = _parse_cookie_option(raw_cookie)
            if any(name.lower() == "cookie" for name in extra_headers):
                raise ValueError("Use `--cookie` or a `Cookie` header once, not both.")
            extra_headers["Cookie"] = cookie_value
            source = source[: cookie_match.start()].rstrip()
            continue
        header_match = re.search(r'''(?:^|\s)--header(?:\s+(?:"([^"]+)"|'([^']+)'|(\S+)))?$''', source)
        if header_match is not None:
            raw_header = next((group for group in header_match.groups() if group is not None), "")
            header_name, header_value = _parse_header_option(raw_header)
            if any(name.lower() == header_name.lower() for name in extra_headers):
                raise ValueError(f"Header `{header_name}` is set more than once.")
            extra_headers[header_name] = header_value
            source = source[: header_match.start()].rstrip()
            continue
        share_match = re.search(r"(?:^|\s)--share$", source)
        if share_match is not None:
            share = True
            source = source[: share_match.start()].rstrip()
            continue
        ttl_match = re.search(r"(?:^|\s)--ttl(?:\s+(\S+))?$", source)
        if ttl_match is not None:
            ttl_arg = (ttl_match.group(1) or "").lower()
            duration = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([mhd])", ttl_arg)
            if duration is None:
                raise ValueError(ttl_error)
            factor = {"m": 1 / 60, "h": 1, "d": 24}[duration[2]]
            ttl_hours = float(duration[1]) * factor
            if ttl_hours <= 0 or not math.isfinite(ttl_hours * 3600):
                raise ValueError(ttl_error)
            source = source[: ttl_match.start()].rstrip()
            continue
        once_match = re.search(r"(?:^|\s)--once$", source)
        if once_match is not None:
            if max_downloads is not None:
                raise ValueError("Use either `--once` or `--max N`, not both.")
            max_downloads = 1
            source = source[: once_match.start()].rstrip()
            continue
        max_match = re.search(r"(?:^|\s)--max(?:\s+(\S+))?$", source)
        if max_match is not None:
            if max_downloads is not None:
                raise ValueError("Use either `--once` or `--max N`, not both.")
            raw_max = max_match.group(1) or ""
            if not raw_max.isdecimal() or int(raw_max) < 1:
                raise ValueError("Set `--max` to a whole number of downloads (1 or more).")
            max_downloads = int(raw_max)
            source = source[: max_match.start()].rstrip()
            continue
        break
    if len(source) >= 2 and source[0] in "\"'" and source[-1] == source[0]:
        source = source[1:-1]
    return source, ttl_hours, ttl_arg, share, max_downloads, extra_headers


def _format_links_reply(
    entries: list[LinkEntry], fileserver: FileServer, target_name: str, ttl_hours: float
) -> str:
    lines = [f"**Direct Link** (`{display_name(target_name)}`)", f"• Valid for `{ttl_hours:g}h`"]
    limit = entries[0].max_downloads if entries else None
    if limit is not None:
        lines.append(f"• Limit: `{limit} download{'s' if limit != 1 else ''}`")
    if not fileserver.public_base_url:
        lines.append("• Using a local URL because `PUBLIC_BASE_URL` is blank in `.env`.")
    chars_left = 3500 - sum(len(line) + 1 for line in lines)
    shown = 0
    for entry in entries[:20]:
        url = fileserver.build_url(entry)
        size = format_bytes(entry.file_path.stat().st_size) if entry.file_path.is_file() else "?"
        line = f"• `{display_name(entry.filename)}` ({size}):\n{url}"
        if len(line) + 1 > chars_left:
            break
        lines.append(line)
        chars_left -= len(line) + 1
        shown += 1
    if len(entries) > shown:
        lines.append(f"…and {len(entries) - shown} more.")
    return "\n".join(lines)


def _create_links_for_target(
    target_path: Path, fileserver: FileServer, ttl_hours: float, *, max_downloads: int | None = None,
) -> list[LinkEntry]:
    if target_path.is_dir():
        files = sorted(
            (p for p in target_path.rglob("*") if p.is_file() and not p.name.endswith(".aria2")),
            key=lambda p: str(p).lower(),
        )
        return [fileserver.store.create_link(f, ttl_hours, max_downloads=max_downloads) for f in files]
    return [fileserver.store.create_link(target_path, ttl_hours, max_downloads=max_downloads)]


async def send_private_links(ctx: AppContext, text: str) -> str:
    try:
        await ctx.client.send_message(ctx.owner_id, text, link_preview=False)
    except Exception as exc:
        logger.warning("Could not send a direct link privately (%s).", type(exc).__name__)
        return f"Open `{ctx.config.cmd_prefix}links` in your private chat to retrieve the link."
    return "Sent the direct link information to your private chat."


async def deliver_links(
    event: Any, ctx: AppContext, output: DownloadOutput, ttl_hours: float, *, share: bool = False,
    max_downloads: int | None = None,
) -> str:
    fileserver = ctx.fileserver
    assert fileserver is not None
    entries = (
        [fileserver.store.create_link(path, ttl_hours, max_downloads=max_downloads) for path in output.selected_files]
        if output.selected_files is not None
        else _create_links_for_target(output.path, fileserver, ttl_hours, max_downloads=max_downloads)
    )
    if not entries:
        return "There are no shareable files in this folder."
    target_name = entries[0].filename if len(entries) == 1 else output.path.name
    summary = _format_links_reply(entries, fileserver, target_name, ttl_hours)
    return await send_private_links(ctx, summary) if not share and not is_owner_chat(event, ctx) else summary


async def handle_link(
    event: Any, args: str, ctx: AppContext, *, torrent: tuple[Any, str] | None = None, menu: MenuClick | None = None,
) -> TaskRecord | None:
    """Create direct links for .link without uploading files to Telegram."""
    if ctx.fileserver is None:
        await safe_edit(event, "The file server is unavailable.")
        return

    usage = (
        f"Use `{ctx.config.cmd_prefix}link <url|filename> [--ttl 2h] [--share] [--once|--max N]` "
        f"[--cookie \"name=value\"] [--header \"Name: Value\"] or reply to a `.torrent` file."
    )
    args, mode = parse_download_mode(args)
    try:
        raw, ttl_hours, ttl_arg, share, max_downloads, extra_headers = _parse_link_args(
            args, ctx.fileserver.ttl_hours,
        )
    except ValueError as exc:
        await safe_edit(event, str(exc))
        return
    parts = raw.split()
    mega_page = 1
    try:
        mega = parse_mega_share(parts[0]) if parts else None
        if mega is not None and len(parts) > 1:
            if not mega.is_folder or len(parts) != 3:
                raise MegaError("Use `--page <number>` or `--file <file-id>` with a MEGA folder link.")
            url, option, value = parts
            if option == "--page" and value.isdecimal() and 0 < int(value):
                mega_page = int(value)
                raw = url
            elif option == "--file" and MEGA_HANDLE.fullmatch(value):
                raw = mega.file_url(value)
                mega = parse_mega_share(raw)
            else:
                raise MegaError("Use `--page <number>` or `--file <file-id>` with a MEGA folder link.")
    except MegaError as exc:
        await command_feedback(event, ctx, str(exc))
        return
    remote = _is_remote_source(raw)
    if remote and any(char.isspace() for char in raw):
        await safe_edit(event, usage)
        return

    torrent_bytes: bytes | None = None
    source_label = raw

    if not raw:
        if torrent is None:
            torrent = await get_torrent_reply(event)
        torrent_data = await _download_torrent(torrent)
        if torrent_data is None:
            await safe_edit(event, usage)
            return
        torrent_bytes, source_label = torrent_data

    # Use an existing file in DOWNLOAD_DIR.
    if torrent_bytes is None and not remote:
        existing = resolve_safe_download_path(ctx.config.download_dir, raw)
        if existing is None or not existing.exists():
            await safe_edit(event, f"File `{raw}` was not found in `{ctx.config.download_dir}`.")
            return
        try:
            summary = await deliver_links(
                event, ctx, DownloadOutput(existing), ttl_hours, share=share, max_downloads=max_downloads,
            )
        except ValueError as exc:
            await safe_edit(event, str(exc))
            return
        await safe_edit(event, summary)
        return

    # Download the file before creating a direct link.
    if ctx.queue is None:
        await safe_edit(event, "The task queue is unavailable.")
        return
    if mega is not None and mega.is_folder:
        from .download_menus import show_mega_folder

        try:
            folder = await list_mega_folder(mega)
        except MegaError as exc:
            await command_feedback(event, ctx, str(exc))
            return
        options = " ".join(
            option for option in (
                f"--ttl {ttl_arg}" if ttl_arg else "", "--share" if share else "", f"--{mode}" if mode != "ask" else "",
            ) if option
        )
        await show_mega_folder(event, ctx, mega, folder, page=mega_page, options=options)
        return None

    use_youtube = torrent_bytes is None and is_youtube_url(raw)
    use_ytdlp = torrent_bytes is None and is_ytdlp_url(raw)
    check_download_page = mega is None and not use_ytdlp and _is_http_url(raw)

    async def can_reuse(output: DownloadOutput) -> bool:
        try:
            if not is_html_page(output.path):
                return True
            source = await (
                resolve_http_source(raw, headers=extra_headers) if extra_headers
                else resolve_http_source(raw)
            )
            return source.url == raw and source.attachment
        except (OSError, LinkSourceError):
            return False

    async def fetch(task: TaskRecord, reporter: ProgressReporter, fresh: bool) -> DownloadOutput:
        assert task.temp_dir is not None
        if mega is not None:
            folder = create_task_download_dir(ctx, task, "mega")
            path = await download_mega_file(mega, folder, reporter, task.cancel_event)
            return resolve_task_output(path, folder)

        source = LinkSource(raw, media=use_ytdlp)
        if check_download_page:
            await reporter.update(ProgressSnapshot(stage="checking download URL", filename="Link"))
            source = await (
                resolve_http_source(raw, headers=extra_headers) if extra_headers
                else resolve_http_source(raw)
            )

        use_task_folder = not use_ytdlp and (fresh or source.media or source.url != raw)
        download_dir = (
            create_task_download_dir(ctx, task, "download") if use_task_folder else ctx.config.download_dir
        )
        if source.media:
            from .maintenance import get_speed_limit

            try:
                out_path = await download_media(
                    source.url,
                    download_dir=download_dir,
                    temp_dir=task.temp_dir,
                    cookies_file=ctx.config.active_ytdlp_cookies_file if use_youtube else None,
                    audio_only=False,
                    max_resolution=DEFAULT_MAX_RESOLUTION,
                    filename_tag=task.id,
                    reporter=reporter,
                    cancel_event=task.cancel_event,
                    register_cancel_hook=task.cancel_hooks.append,
                    referer=source.referer,
                    rate_limit=get_speed_limit(ctx.config.db_path),
                    **({"headers": extra_headers} if extra_headers else {}),
                    **({"proxy": ctx.config.telegram_proxy} if ctx.config.telegram_proxy else {}),
                )
            except (OSError, YtdlError) as exc:
                if use_ytdlp:
                    raise
                reason = " ".join(str(exc).split())
                if len(reason) > 180:
                    reason = reason[:177] + "..."
                suffix = f" ({reason})" if reason else ""
                lowered = reason.lower()
                if "piracy" in lowered or "no longer supported" in lowered:
                    hint = "The site is blocked by yt-dlp. Use a direct file URL."
                else:
                    hint = "Try a direct file URL or add --cookie/--header."
                raise LinkSourceError(
                    f"Could not download media from this page{suffix}. {hint}"
                ) from exc
        else:
            if ctx.mirror is None:
                raise RuntimeError("The aria2 mirror service is unavailable.")
            out_path = await download_via_aria2(
                ctx.mirror,
                uri=source.url or None,
                torrent_bytes=torrent_bytes,
                download_dir=download_dir,
                reporter=reporter,
                cancel_event=task.cancel_event,
                register_cancel_hook=task.cancel_hooks.append,
                track_path=lambda p: ctx.queue.track_partial_path(task, p),
                referer=source.referer,
                **({"headers": extra_headers} if extra_headers else {}),
            )
        if use_task_folder and not out_path.resolve(strict=True).is_relative_to(download_dir):
            raise ValueError("The new download is outside its task folder.")

        ctx.queue.track_partial_path(task, out_path)
        if check_download_page and not source.attachment and is_html_page(out_path):
            raise LinkSourceError("The download server returned a web page. Try a direct file URL.")
        return DownloadOutput(out_path)

    async def deliver(
        task: TaskRecord, reporter: ProgressReporter, output: DownloadOutput, reused: bool,
    ) -> str:
        return await deliver_links(
            reporter.target, ctx, output, ttl_hours, share=share, max_downloads=max_downloads,
        )

    download_format = "mega-file" if mega is not None else (f"video:{DEFAULT_MAX_RESOLUTION}" if use_ytdlp else "file")
    retry_cmd = f"{raw} --ttl {ttl_arg}" if ttl_arg is not None else raw
    if max_downloads == 1:
        retry_cmd = f"{retry_cmd} --once"
    elif max_downloads is not None:
        retry_cmd = f"{retry_cmd} --max {max_downloads}"
    return await submit_download(
        event, ctx, DownloadRequest(
            "link", source_label, download_format if remote else None, retry_cmd if remote else None,
            can_reuse=can_reuse if check_download_page else None,
        ),
        fetch, deliver, mode=mode, menu=menu,
    )


async def handle_upload(event: Any, args: str, ctx: AppContext) -> TaskRecord | None:
    """Upload a file or folder that already exists in DOWNLOAD_DIR."""
    if ctx.queue is None:
        await safe_edit(event, "The task queue is unavailable.")
        return

    prefix = ctx.config.cmd_prefix
    raw = args.strip()
    if len(raw) >= 2 and raw[0] in "\"'" and raw[-1] == raw[0]:
        raw = raw[1:-1]
    if not raw:
        await safe_edit(event, f"Use `{prefix}upload <filename|folder>`.")
        return

    target = resolve_safe_download_path(ctx.config.download_dir, raw)
    if target is None or not target.exists():
        await safe_edit(event, f"`{raw}` was not found in `{ctx.config.download_dir}`.")
        return
    if target.is_dir() and not any(
        path.is_file() and not path.name.endswith(".aria2") for path in target.rglob("*")
    ):
        await safe_edit(event, f"Folder `{target.name}` has no files to upload.")
        return

    async def fetch(task: TaskRecord, reporter: ProgressReporter, _fresh: bool) -> DownloadOutput:
        if not target.exists():
            raise FileNotFoundError(f"`{raw}` was removed before the upload started.")
        return DownloadOutput(target)

    async def deliver(
        task: TaskRecord, reporter: ProgressReporter, output: DownloadOutput, _reused: bool,
    ) -> str:
        # Keep the existing local copy. AUTO_DELETE applies to new downloads only.
        return await deliver_upload(ctx, task, reporter, output, True)

    return await submit_download(
        event, ctx, DownloadRequest("upload", raw, retry_cmd=raw), fetch, deliver,
    )


def parse_links_page(args: str) -> int:
    page = int(args or "1")
    if not 1 <= page <= sys.maxsize // LINK_PAGE_SIZE:
        raise ValueError("Page out of range")
    return page


async def handle_links(event: Any, args: str, ctx: AppContext) -> None:
    """List unexpired direct links."""
    if ctx.fileserver is None:
        await safe_edit(event, "The file server is unavailable.")
        return
    try:
        page = parse_links_page(args)
    except ValueError:
        await safe_edit(event, f"Use `{ctx.config.cmd_prefix}links [page]`.")
        return

    entries = ctx.fileserver.store.list_active(
        limit=LINK_PAGE_SIZE + 1, offset=(page - 1) * LINK_PAGE_SIZE
    )
    if not entries:
        message = "There are no active direct links." if page == 1 else "There are no direct links on this page."
        await safe_edit(event, message)
        return

    now = time.time()
    lines = [f"**Active Direct Links** · Page {page}"]
    for entry in entries[:LINK_PAGE_SIZE]:
        seconds = entry.expires_at - now
        remaining = format_duration(seconds) if math.isfinite(seconds) else "no expiration"
        if is_path_within_dir(entry.file_path, ctx.fileserver.store.download_dir):
            access = f"[Open]({ctx.fileserver.build_url(entry)})"
        else:
            access = "File unavailable"
        lines.append(f"• `{entry.filename}` — {access}\n  ID `{entry.token}` · Remaining `{remaining}`")
    lines.append(f"\nRevoke a link with `{ctx.config.cmd_prefix}unlink <id>`.")
    if len(entries) > LINK_PAGE_SIZE:
        lines.append(f"Go to the next page with `{ctx.config.cmd_prefix}links {page + 1}`.")
    text = "\n".join(lines)
    if not is_owner_chat(event, ctx):
        text = await send_private_links(ctx, text)
    await safe_edit(event, text)


async def handle_unlink(event: Any, args: str, ctx: AppContext) -> None:
    """Revoke a direct link by its token ID."""
    if ctx.fileserver is None:
        await safe_edit(event, "The file server is unavailable.")
        return
    tokens = args.split()
    if len(tokens) != 1:
        await safe_edit(event, f"Use `{ctx.config.cmd_prefix}unlink <id>`.")
        return
    if ctx.fileserver.store.revoke(tokens[0]):
        await safe_edit(event, "Direct link revoked.")
    else:
        await safe_edit(event, "No active direct link matches that ID.")


async def handle_speedtest(event: Any) -> None:
    """Test internet speed with aiohttp and Cloudflare Speedtest."""

    async def _stage(msg: str) -> None:
        await safe_edit(event, f"**Speedtest**\n{msg}")

    try:
        res = await run_speedtest(on_stage=_stage)
    except Exception as exc:
        await safe_edit(event, f"Speed test failed (`{exc}`).")
        return

    download_speed = format_bytes(res.download_mbps * 1_000_000 / 8, iec_units=True)
    upload_speed = format_bytes(res.upload_mbps * 1_000_000 / 8, iec_units=True)
    download_data = format_bytes(res.download_bytes, iec_units=True)
    upload_data = format_bytes(res.upload_bytes, iec_units=True)
    text = (
        "**Speed Test Results** (Cloudflare)\n"
        f"• Ping: `{res.ping_ms:.1f} ms`\n"
        f"• Download: `{res.download_mbps:.2f} Mbps` (`{download_speed}/s`)\n"
        f"• Upload: `{res.upload_mbps:.2f} Mbps` (`{upload_speed}/s`)\n"
        f"• Data used (download / upload): `{download_data}` / `{upload_data}`"
    )
    await safe_edit(event, text)


def format_recent_logs(ctx: AppContext, count: int) -> str:
    count = min(50, max(1, count))
    tail = read_log_tail(ctx.config.data_dir, lines=count)
    return f"**Recent Logs (up to {count} lines)**\n```\n{tail}\n```"


async def handle_logs(event: Any, args: str, ctx: AppContext) -> None:
    """Show the requested number of lines from the end of the bot log."""
    count = 20
    if args.strip():
        token = args.strip().split()[0]
        if not token.isdigit():
            await safe_edit(event, f"Use `{ctx.config.cmd_prefix}logs [count]`.")
            return
        count = int(token)
    await safe_edit(event, format_recent_logs(ctx, count))


async def handle_restart(event: Any, ctx: AppContext) -> None:
    """Request a clean shutdown and process restart."""
    await safe_edit(event, "Restarting the userbot...")
    ctx.restart_requested = True
    if ctx.stop_event is not None:
        ctx.stop_event.set()


async def handle_history(event: Any, args: str, ctx: AppContext) -> None:
    """Show recent task history from the tasks table."""
    if ctx.queue is None:
        await safe_edit(event, "The task queue is unavailable.")
        return

    limit = 10
    if args.strip():
        token = args.strip().split()[0]
        if not token.isdigit():
            await safe_edit(event, f"Use `{ctx.config.cmd_prefix}history [count]`.")
            return
        limit = int(token)

    rows = ctx.queue.list_history(limit)
    if not rows:
        await safe_edit(event, "There are no tasks in history yet.")
        return

    lines = [f"**Task History ({len(rows)} most recent)**"]
    for row in rows:
        created = time.strftime("%d-%m %H:%M", time.localtime(float(row["created_at"])))
        source = str(row.get("source") or "").strip()
        if len(source) > 60:
            source = source[:57] + "..."
        lines.append(
            f"• `{row['id']}` — `{row['kind']}` — `{row['status']}` — {created}\n"
            f"  ↳ `{source}`"
        )
        error = str(row.get("error") or "").strip()
        if row["status"] == "failed" and error:
            if len(error) > 80:
                error = error[:77] + "..."
            lines.append(f"  ↳ error: `{error}`")

    if any(row["status"] in RETRYABLE_STATUSES for row in rows):
        lines.append(f"\nRerun a task with `{ctx.config.cmd_prefix}retry <id>`.")
    await safe_edit(event, "\n".join(lines))


RETRYABLE_STATUSES = {"failed", "cancelled"}


async def handle_retry(event: Any, args: str, ctx: AppContext) -> TaskRecord | None:
    """Retry a failed or cancelled task using the source saved in the database."""
    if ctx.queue is None:
        await safe_edit(event, "The task queue is unavailable.")
        return

    task_id = args.strip().split()[0].lower() if args.strip() else ""
    if not task_id:
        await safe_edit(event, f"Use `{ctx.config.cmd_prefix}retry <id>`.")
        return

    row = ctx.queue.get_task_row(task_id)
    if row is None:
        await safe_edit(event, f"Task `{task_id}` was not found in history.")
        return

    status = str(row.get("status") or "")
    if status not in RETRYABLE_STATUSES:
        await safe_edit(
            event,
            f"Task `{task_id}` is `{status}`. You can only retry tasks that are "
            "`failed` or `cancelled`.",
        )
        return

    kind = str(row.get("kind") or "")
    retry_cmd = str(row.get("retry_cmd") or "").strip()
    if not retry_cmd:
        await safe_edit(
            event,
            f"Task `{task_id}` has no saved source for retry. Submit the original attachment again.",
        )
        return

    if kind in {"yt", "ytaudio"}:
        return await handle_yt(event, retry_cmd, ctx, audio_only=(kind == "ytaudio"))
    if kind == "mirror":
        return await handle_mirror(event, retry_cmd, ctx)
    if kind == "link":
        return await handle_link(event, retry_cmd, ctx)
    if kind == "upload":
        return await handle_upload(event, retry_cmd, ctx)
    await safe_edit(event, f"Task type `{kind}` does not support retries.")
    return None


class _ResumeEvent:
    """Small command context that posts startup resume notices to the owner."""

    def __init__(self, ctx: AppContext) -> None:
        self.ctx = ctx
        self.raw_text = ""
        self.chat_id = ctx.owner_id
        self.sender_id = ctx.owner_id
        self.id: Any = None
        self._message: Any = None
        self._lock = asyncio.Lock()

    async def get_input_chat(self) -> Any:
        return self.ctx.owner_id

    async def edit(self, text: str, **_kwargs: Any) -> None:
        async with self._lock:
            if self._message is None:
                client = self.ctx.client
                if client is None:
                    return
                self._message = await client.send_message(self.ctx.owner_id, text, link_preview=False)
                self.id = getattr(self._message, "id", None)
            else:
                await self._message.edit(text)

    async def reply(self, text: str, **kwargs: Any) -> Any:
        client = self.ctx.client
        if client is None:
            raise RuntimeError("The Telegram client is unavailable.")
        return await client.send_message(self.ctx.owner_id, text, link_preview=False, **kwargs)

    async def delete(self) -> None:
        message = self._message
        if message is not None and callable(getattr(message, "delete", None)):
            await message.delete()


async def resume_interrupted_tasks(ctx: AppContext) -> int:
    """Queue interrupted download tasks again after the userbot restarts."""
    if ctx.queue is None:
        return 0
    rows = ctx.queue.take_resumable_interrupted()
    resumed = 0
    for row in rows:
        kind = str(row.get("kind") or "")
        retry_cmd = str(row.get("retry_cmd") or "").strip()
        if not retry_cmd or kind not in {"yt", "ytaudio", "mirror", "link", "upload"}:
            continue
        event = _ResumeEvent(ctx)
        try:
            if kind in {"yt", "ytaudio"}:
                task = await handle_yt(event, retry_cmd, ctx, audio_only=(kind == "ytaudio"))
            elif kind == "mirror":
                task = await handle_mirror(event, retry_cmd, ctx)
            elif kind == "link":
                task = await handle_link(event, retry_cmd, ctx)
            else:
                task = await handle_upload(event, retry_cmd, ctx)
        except Exception:
            logger.exception("Could not queue interrupted task %s again.", row.get("id"))
            continue
        if task is not None:
            resumed += 1
            logger.info("Queued interrupted task %s again as task %s.", row.get("id"), task.id)
    return resumed


async def dispatch_message(event: Any, ctx: AppContext) -> bool:
    """Handle commands from the owner and users with the required grant."""
    from .automation import handle_antidelete_cache, handle_automation_message
    from .pm_permit import handle_pm_message

    try:
        await handle_antidelete_cache(event, ctx)
    except Exception:
        logger.exception("Could not cache a message for anti-delete.")
    if await handle_pm_message(event, ctx):
        return False
    parsed = parse_command(getattr(event, "raw_text", None), ctx.config.cmd_prefix)
    if parsed is None:
        try:
            if await handle_automation_message(event, ctx):
                return False
        except Exception:
            logger.exception("Could not process automation rules.")
        from .moderation import handle_moderation

        if await handle_moderation(event, ctx):
            return False
        from .extras import handle_extra_message

        if await handle_extra_message(event, ctx):
            return False
        from .autoreply import handle_autoreply

        await handle_autoreply(event, ctx)
        return False

    cmd, args = parsed
    sender_id = getattr(event, "sender_id", None)
    owner = is_owner(sender_id, ctx.owner_id)
    if not owner:
        chat_id = getattr(event, "chat_id", None)
        if (
            not isinstance(sender_id, int) or sender_id <= 0
            or not isinstance(chat_id, int)
            or not ctx.command_grants.allowed(sender_id, cmd)
        ):
            from .activity_log import log_command

            await log_command(event, ctx, cmd, args, allowed=False, role="Pengguna tanpa akses")
            return False
        event = DelegatedCommand(event, TaskScope(sender_id, chat_id))

    from .activity_log import log_command

    await log_command(
        event, ctx, cmd, args, allowed=True, role="Owner" if owner else "Pengguna delegasi",
    )
    if owner and cmd != "autodelete":
        from .extras import schedule_autodelete

        schedule_autodelete(event, ctx)

    if owner and cmd == "setlog":
        from .activity_log import handle_setlog

        await handle_setlog(event, args, ctx)
        return True
    if owner and cmd == "pmpermit":
        from .pm_permit import handle_pmpermit

        await handle_pmpermit(event, args, ctx)
        return True
    if owner and cmd in {"approve", "disapprove", "block", "unblock", "listapproved"}:
        from .pm_permit import handle_pm_command

        await handle_pm_command(event, cmd, args, ctx)
        return True
    if owner and cmd == "schedule":
        from .scheduling import handle_schedule

        await handle_schedule(event, args, ctx)
        return True
    if owner and cmd in {"addsnip", "remsnip", "listsnip", "addfilter", "remfilter", "listfilter"}:
        from .autoreply import handle_autoreply_command

        await handle_autoreply_command(event, cmd, args, ctx)
        return True
    if owner and cmd in {
        "purge", "ban", "unban", "kick", "mute", "unmute", "warn", "warns", "resetwarns",
        "addblacklist", "remblacklist", "listblacklist",
    }:
        from .moderation import handle_moderation_command

        await handle_moderation_command(event, cmd, args, ctx)
        return True
    if owner and cmd in {
        "afk", "setwelcome", "setgoodbye", "welcome", "goodbye", "antispam", "antilink",
        "antiforward", "antichannel", "antiflood", "save", "get", "notes", "clear",
        "remind", "every", "todo", "autodelete",
    }:
        from .extras import handle_extra_command

        await handle_extra_command(event, cmd, args, ctx)
        return True
    if owner and cmd in {"autoforward", "antidelete", "autodl"}:
        from .automation import handle_automation_command

        await handle_automation_command(event, cmd, args, ctx)
        return True
    if owner and cmd in {"find", "export"}:
        from .search import handle_search_command

        await handle_search_command(event, cmd, args, ctx)
        return True
    if owner and cmd in {
        "storage", "clean", "autobackup", "autocompress", "speedlimit", "nightonly", "health",
    }:
        from .maintenance import handle_maintenance_command

        await handle_maintenance_command(event, cmd, args, ctx)
        return True
    if owner and cmd == "captcha":
        from .captcha import handle_captcha_command

        await handle_captcha_command(event, args, ctx)
        return True
    if owner and cmd == "rss":
        from .rss import handle_rss_command

        await handle_rss_command(event, args, ctx)
        return True
    if owner and cmd == "azan":
        from .azan import handle_azan

        await handle_azan(event, args, ctx)
        return True
    if owner and cmd in {
        "id", "whois", "adminlist", "promote", "demote", "pin", "unpin", "lock", "unlock",
    }:
        from .group_admin import handle_group_admin_command

        await handle_group_admin_command(event, cmd, args, ctx)
        return True
    if owner and cmd in {"grant", "revoke", "access"}:
        await handle_access(event, cmd, args, ctx)
        return True
    if owner and cmd == "menuimage":
        from .menu_media import handle_menu_image

        await handle_menu_image(event, args, ctx)
        return True
    if owner and cmd in {"backup", "restore"}:
        from .backup import handle_backup, handle_restore

        if cmd == "backup":
            await handle_backup(event, args, ctx)
        else:
            await handle_restore(event, args, ctx)
        return True
    if owner and cmd == "update":
        from .updater import handle_update

        await handle_update(event, args, ctx)
        return True
    if owner and cmd == "dupes":
        from .duplicates import handle_dupes

        await handle_dupes(event, args, ctx)
        return True
    if owner and cmd in {"preview", "peek", "thumb"}:
        from . import preview

        if cmd == "preview":
            await preview.handle_preview(event, args, ctx)
        elif cmd == "peek":
            await preview.handle_peek(event, args, ctx)
        else:
            await preview.handle_thumb(event, args, ctx)
        return True
    if cmd == "menu":
        from .command_menus import handle_dashboard

        await handle_dashboard(event, ctx)
        return True
    if cmd == "grab":
        from .reply_download import handle_grab

        await handle_grab(event, args, ctx)
        return True
    if ctx.client is not None and ctx.magnet_menu_username:
        from .command_menus import open_command_menu
        from .download_menus import open_download_menu

        if owner:
            if await open_command_menu(event, ctx, cmd, args) or await open_download_menu(event, ctx, cmd, args):
                return True
        elif cmd in {"yt", "ytaudio", "mirror"} and await open_download_menu(event, ctx, cmd, args):
            return True

    if cmd == "profile":
        from .profile import handle_profile

        await handle_profile(event, ctx)
        return True
    if cmd == "ping":
        await handle_ping(event)
        return True
    if cmd == "sys":
        await handle_sys(event, ctx)
        return True
    if cmd == "speedtest":
        await handle_speedtest(event)
        return True
    if cmd == "logs":
        await handle_logs(event, args, ctx)
        return True
    if cmd == "restart":
        await handle_restart(event, ctx)
        return True
    if cmd == "ytplay":
        await handle_ytplay(event, args, ctx)
        return True
    if cmd == "yt":
        await handle_yt(event, args, ctx, audio_only=False)
        return True
    if cmd == "ytaudio":
        await handle_yt(event, args, ctx, audio_only=True)
        return True
    if cmd == "info":
        await handle_info(event, args, ctx)
        return True
    if cmd == "cookie":
        await handle_cookie(event, args, ctx)
        return True
    if cmd == "batch":
        queued = await handle_batch(event, args, ctx)
        if queued and ctx.magnet_menu_username:
            from .command_menus import open_tasks_menu

            await open_tasks_menu(event, ctx, replace_command=False)
        return True
    if cmd == "mirror":
        task = await handle_mirror(event, args, ctx)
        if owner and task is not None and not args and ctx.magnet_menu_username:
            from .command_menus import open_tasks_menu

            await open_tasks_menu(event, ctx, replace_command=False)
        return True
    if cmd == "files":
        await handle_files(event, args, ctx)
        return True
    if cmd == "select":
        await handle_select(event, args, ctx)
        return True
    if cmd == "ls":
        await handle_ls(event, args, ctx)
        return True
    if cmd == "del":
        await handle_del(event, args, ctx)
        return True
    if cmd == "upload":
        await handle_upload(event, args, ctx)
        return True
    if cmd == "compress":
        from .media_tools import handle_compress

        await handle_compress(event, args, ctx)
        return True
    if cmd == "convert":
        from .media_tools import handle_convert

        await handle_convert(event, args, ctx)
        return True
    if cmd in {"trim", "screenshot", "resize", "toaudio", "tovideo"}:
        from .media_tools import handle_extra_media

        await handle_extra_media(event, cmd, args, ctx)
        return True
    if cmd == "link":
        await handle_link(event, args, ctx)
        return True
    if cmd == "links":
        await handle_links(event, args, ctx)
        return True
    if cmd == "unlink":
        await handle_unlink(event, args, ctx)
        return True
    if cmd == "status":
        await handle_status(event, ctx)
        return True
    if cmd == "cancel":
        await handle_cancel(event, args, ctx)
        return True
    if cmd == "history":
        await handle_history(event, args, ctx)
        return True
    if cmd == "retry":
        await handle_retry(event, args, ctx)
        return True

    return False
