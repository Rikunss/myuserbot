"""Parsing dan routing perintah userbot dengan balasan edit pesan."""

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
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .auth import is_owner
from .config import Config
from .cookies import MAX_COOKIE_FILE_BYTES, CookieInputError, parse_youtube_cookies, write_youtube_cookies
from .fileserver import FileServer, LinkEntry, is_path_within_dir
from .magnet_menu import MagnetSelection, format_magnet_page, get_magnet_page, send_magnet_menu
from .media import prepare_upload_paths
from .mirror import Aria2Client, TorrentFile, download_via_aria2
from .progress import ProgressReporter, ProgressSnapshot
from .queue import TaskQueue, TaskRecord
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
    YtdlError,
    available_video_heights,
    download_media,
    inspect_metadata,
    is_explicit_playlist_url,
    is_youtube_url,
    media_duration,
    parse_resolution,
)

try:
    from telethon.errors import FloodWaitError, MessageNotModifiedError
    from telethon.tl.types import InputMediaPhotoExternal
except ImportError:  # pragma: no cover - fallback saat test tanpa telethon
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
MAX_BATCH_URLS = 10


@dataclass
class AppContext:
    """Konteks runtime yang dibagikan ke handler perintah."""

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


def parse_command(text: str | None, prefix: str) -> tuple[str, str] | None:
    """Ekstrak (nama_perintah, argumen) jika pesan diawali prefix perintah."""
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
    """Edit pesan dengan penanganan FloodWaitError dan MessageNotModifiedError."""
    while True:
        try:
            await target.edit(text)
            return True
        except MessageNotModifiedError:
            return False
        except FloodWaitError as exc:
            wait_sec = max(1, int(getattr(exc, "seconds", 1))) + 1
            logger.warning("Terkena FloodWaitError, menunggu %d detik.", wait_sec)
            await asyncio.sleep(wait_sec)
        except Exception:
            logger.exception("Gagal mengedit pesan.")
            return False


def build_help_text(prefix: str) -> str:
    """Bangun teks daftar perintah dan contoh pemakaian."""
    p = prefix
    return (
        "**Daftar Perintah Userbot Mirror**\n\n"
        f"`{p}help` — Tampilkan daftar perintah ini\n"
        f"`{p}ping` — Cek status bot dan latensi edit pesan\n"
        f"`{p}sys` — Info sistem, storage, CPU, RAM, baterai, dan layanan\n"
        f"`{p}speedtest` — Uji ping, download, dan upload koneksi internet\n"
        f"`{p}logs [baris]` — Lihat baris terakhir log bot (default 20)\n"
        f"`{p}restart` — Mulai ulang proses userbot secara bersih\n\n"
        "**YouTube & Media**\n"
        f"`{p}yt <url> [resolusi]` — Download video (default maks 720p)\n"
        f"  Contoh: `{p}yt https://youtu.be/xxxx 480`\n"
        f"`{p}ytaudio <url> [mp3]` — Download audio saja (default m4a/opus, tambah `mp3` untuk konversi)\n"
        f"  Contoh: `{p}ytaudio https://youtu.be/xxxx mp3`\n"
        f"`{p}info <url>` — Lihat thumbnail, judul, durasi, dan resolusi video\n"
        f"`{p}cookie <nama=nilai>` — Perbarui cookie YouTube dari Saved Messages\n"
        f"`{p}batch` — Antrikan hingga {MAX_BATCH_URLS} URL, satu URL per baris\n"
        f"`{p}status` — Lihat daftar tugas aktif dan antrian\n"
        f"`{p}cancel <id>` — Batalkan tugas dan hapus file parsial\n\n"
        "**Mirror & Storage**\n"
        f"`{p}mirror <url|magnet>` — Mirror via aria2 (atau reply file `.torrent`)\n"
        f"`{p}files <id> [folder <nomor>] [halaman]` — Buka folder dan file magnet\n"
        f"`{p}select <id> <1,3-5|all>` — Pilih file magnet dan mulai download\n"
        f"`{p}ls [nama] [--sort name|size|date] [--page N]` — Cari dan urutkan file download\n"
        f"`{p}del <nama|all>` — Hapus file di folder download\n\n"
        "**Riwayat**\n"
        f"`{p}history [jumlah]` — Lihat riwayat tugas dari database (default 10)\n"
        f"`{p}retry <id>` — Jalankan ulang tugas yang `gagal` atau `dibatalkan`\n\n"
        "**Direct Link**\n"
        f"`{p}link <url|nama_file> [--ttl 2h]` — Buat direct link dengan masa berlaku\n"
        f"`{p}links [halaman]` — Lihat direct link aktif dan sisa waktunya\n"
        f"`{p}unlink <id>` — Cabut direct link"
    )


async def handle_ping(event: Any) -> None:
    """Ukur latensi round-trip edit pesan ke server Telegram."""
    start = time.monotonic()
    await safe_edit(event, "Pong...")
    elapsed_ms = (time.monotonic() - start) * 1000.0
    await safe_edit(event, f"Pong! `{elapsed_ms:.1f} ms`")


async def handle_sys(event: Any, ctx: AppContext) -> None:
    """Tampilkan ringkasan sistem lengkap dengan storage tergabung."""
    uptime_s = time.monotonic() - ctx.started_at
    internal_info = get_storage_info(ctx.config.data_dir)
    download_info = get_storage_info(ctx.config.download_dir)
    ram = get_ram_info()
    cores, load_avg = get_cpu_info()
    battery = await get_battery_info()

    lines = [
        "**Status Sistem**",
        f"• Uptime: `{format_duration(uptime_s)}`",
        f"• Runtime: `Python {platform.python_version()} ({platform.machine() or 'unknown'})`",
    ]

    if load_avg is not None:
        lines.append(
            f"• CPU: `{cores} core` | Load: `{load_avg[0]:.2f}, {load_avg[1]:.2f}, {load_avg[2]:.2f}`"
        )
    else:
        lines.append(f"• CPU: `{cores} core`")

    if same_filesystem(internal_info, download_info) and internal_info is not None:
        lines.append(
            f"• Storage: sisa `{format_bytes(internal_info.free)}` / `{format_bytes(internal_info.total)}` "
            f"(terpakai `{format_bytes(internal_info.used)}`)"
        )
    else:
        int_str = (
            f"sisa `{format_bytes(internal_info.free)}` / `{format_bytes(internal_info.total)}`"
            if internal_info is not None
            else "tidak terbaca"
        )
        dl_str = (
            f"sisa `{format_bytes(download_info.free)}` / `{format_bytes(download_info.total)}`"
            if download_info is not None
            else "tidak tersedia"
        )
        lines.append(f"• Storage: Internal {int_str} | Download/SD {dl_str}")

    if ram.total_bytes is not None and ram.available_bytes is not None:
        used_ram = max(0, ram.total_bytes - ram.available_bytes)
        ram_str = (
            f"terpakai `{format_bytes(used_ram)}` / `{format_bytes(ram.total_bytes)}` "
            f"(tersedia `{format_bytes(ram.available_bytes)}`)"
        )
    else:
        ram_str = "tidak tersedia di OS ini"

    if ram.process_rss_bytes is not None:
        ram_str += f" | Bot RSS: `{format_bytes(ram.process_rss_bytes)}`"
    lines.append(f"• RAM: {ram_str}")

    if battery is not None:
        lines.append(f"• Baterai: `{battery}`")
    else:
        lines.append("• Baterai: `Termux:API tidak tersedia`")

    active_tasks = ctx.queue.get_active_tasks() if ctx.queue is not None else []
    queued_count = sum(1 for t in active_tasks if t.status == "antri")
    running_count = len(active_tasks) - queued_count
    aria_state = "aktif" if (ctx.mirror is not None and await ctx.mirror.is_alive()) else "standby"
    fs_state = f"aktif (:{ctx.config.http_port})" if ctx.fileserver is not None else "nonaktif"
    lines.append(
        f"• Layanan: Tugas `{running_count}` jalan / `{queued_count}` antri | "
        f"aria2: `{aria_state}` | FileServer: `{fs_state}`"
    )

    await safe_edit(event, "\n".join(lines))


def _make_reporter(task: TaskRecord, event: Any) -> ProgressReporter:
    def _on_snap(snap: ProgressSnapshot) -> None:
        task.snapshot = snap

    return ProgressReporter(
        task.id,
        event,
        safe_edit,
        on_snapshot=_on_snap,
    )


async def _ensure_space_or_reply(event: Any, ctx: AppContext) -> bool:
    ctx.config.download_dir.mkdir(parents=True, exist_ok=True)
    enough, free_bytes = check_min_free_space(ctx.config.download_dir, ctx.config.min_free_gb)
    if not enough:
        await safe_edit(
            event,
            f"Download ditolak: sisa ruang di `{ctx.config.download_dir}` "
            f"(`{format_bytes(free_bytes)}`) kurang dari batas minimal "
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
) -> tuple[int, int]:
    """Proses split bila melebihi batas upload, lalu upload ke chat Telegram."""
    assert ctx.queue is not None
    assert task.temp_dir is not None

    total_size = (
        sum(get_entry_size(path) for path in selected_files)
        if selected_files is not None
        else get_entry_size(target_path)
    )
    ctx.queue.set_status(task, "proses")
    await reporter.update(
        ProgressSnapshot(stage="proses (siapkan upload)", filename=target_path.name, total=total_size),
        force=True,
    )

    upload_paths, originals_split = await prepare_upload_paths(
        target_path,
        upload_limit_mb=ctx.config.upload_limit_mb,
        temp_dir=task.temp_dir,
        cancel_event=task.cancel_event,
        selected_files=selected_files,
    )
    if selected_files is None:
        ctx.queue.track_partial_paths(task, upload_paths)

    ctx.queue.set_status(task, "upload")
    uploaded = await upload_files(
        ctx.client,
        event.chat_id,
        upload_paths,
        reply_to=getattr(event, "id", None),
        reporter=reporter,
        auto_delete=ctx.config.auto_delete,
        cancel_event=task.cancel_event,
    )

    if ctx.config.auto_delete:
        for orig in originals_split:
            orig.unlink(missing_ok=True)
        if target_path.is_dir():
            shutil.rmtree(target_path, ignore_errors=True)
        elif target_path.is_file():
            target_path.unlink(missing_ok=True)

    return uploaded, total_size


async def handle_yt(event: Any, args: str, ctx: AppContext, *, audio_only: bool) -> TaskRecord | None:
    """Tangani perintah .yt dan .ytaudio."""
    if ctx.queue is None:
        await safe_edit(event, "Antrian tugas belum siap.")
        return

    tokens = args.split()
    if not tokens:
        p = ctx.config.cmd_prefix
        usage = f"`{p}ytaudio <url> [mp3]`" if audio_only else f"`{p}yt <url> [resolusi]`"
        await safe_edit(event, f"Pemakaian: {usage}")
        return

    url = tokens[0]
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
                    f"Opsi `{tokens[1]}` tidak dikenal. Gunakan tanpa opsi (m4a/opus) atau `mp3`.",
                )
                return
    else:
        if len(tokens) > 1:
            try:
                max_res = parse_resolution(tokens[1])
            except YtdlError as exc:
                await safe_edit(event, str(exc))
                return

    if not await _ensure_space_or_reply(event, ctx):
        return

    kind = "ytaudio" if audio_only else "yt"
    if audio_only:
        retry_cmd = f"{url} mp3" if convert_mp3 else url
    else:
        retry_cmd = f"{url} {max_res}"

    async def _runner(task: TaskRecord) -> str:
        reporter = _make_reporter(task, event)
        assert task.temp_dir is not None
        out_path = await download_media(
            url,
            download_dir=ctx.config.download_dir,
            temp_dir=task.temp_dir,
            cookies_file=ctx.config.active_ytdlp_cookies_file,
            audio_only=audio_only,
            convert_mp3=convert_mp3,
            max_resolution=max_res,
            reporter=reporter,
            cancel_event=task.cancel_event,
            register_cancel_hook=task.cancel_hooks.append,
        )
        ctx.queue.track_partial_path(task, out_path)
        parts_count, size_bytes = await _upload_with_split(
            ctx=ctx,
            task=task,
            event=event,
            reporter=reporter,
            target_path=out_path,
        )
        part_note = f" ({parts_count} bagian)" if parts_count > 1 else ""
        deleted_note = " (file lokal dihapus)" if ctx.config.auto_delete else ""
        return (
            f"Selesai `{task.id}`: `{out_path.name}` "
            f"({format_bytes(size_bytes)}){part_note}{deleted_note}"
        )

    async def _on_finish(summary: str) -> None:
        await safe_edit(event, summary)

    task = ctx.queue.submit(kind, url, _runner, on_finish=_on_finish, retry_cmd=retry_cmd)
    await safe_edit(event, f"Tugas `{task.id}` (`{kind}`) masuk antrian...")
    return task


async def _extract_torrent_reply(event: Any) -> tuple[bytes, str] | None:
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
    data = await reply.download_media(file=bytes)
    if not data:
        return None
    return bytes(data), (name or "reply.torrent")


async def handle_mirror(event: Any, args: str, ctx: AppContext) -> TaskRecord | None:
    """Tangani perintah .mirror <url|magnet> atau reply ke file .torrent."""
    if ctx.queue is None or ctx.mirror is None:
        await safe_edit(event, "Modul mirror/antrian belum siap.")
        return

    uri = args.strip()
    torrent_bytes: bytes | None = None
    source_label = uri

    if not uri:
        torrent_data = await _extract_torrent_reply(event)
        if torrent_data is None:
            await safe_edit(
                event,
                f"Pemakaian: `{ctx.config.cmd_prefix}mirror <url|magnet>` atau reply file `.torrent`.",
            )
            return
        torrent_bytes, source_label = torrent_data

    if not await _ensure_space_or_reply(event, ctx):
        return

    is_magnet = uri.lower().startswith("magnet:")

    async def _runner(task: TaskRecord) -> str:
        reporter = _make_reporter(task, event)
        assert ctx.mirror is not None
        download_dir = ctx.config.download_dir
        selected_paths: list[Path] = []
        if is_magnet:
            download_dir = download_dir.resolve() / f"mirror-{task.id}"
            download_dir.mkdir(exist_ok=False)
            ctx.queue.track_partial_path(task, download_dir)

        async def _choose_files(files: list[TorrentFile]) -> set[int]:
            choice = asyncio.get_running_loop().create_future()
            selection = MagnetSelection(files, download_dir, choice, task.cancel_event)
            ctx.queue.set_status(task, "pilih")
            task.snapshot = ProgressSnapshot(stage="pilih file", filename="Magnet")
            ctx.magnet_selections[task.id] = selection
            try:
                prefix = ctx.config.cmd_prefix
                view = get_magnet_page(selection, 0, 1)
                message = format_magnet_page(task.id, selection, view, prefix=prefix)
                username = ctx.magnet_menu_username
                if ctx.magnet_menu_bot is not None and username:
                    try:
                        await asyncio.wait_for(
                            send_magnet_menu(ctx.magnet_menu_bot, ctx.owner_id, task.id, selection), timeout=10
                        )
                    except Exception as exc:
                        logger.warning("Gagal mengirim menu magnet (%s).", type(exc).__name__)
                        message += f"\nBuka @{username} dan tekan Start untuk melihat menu tombol."
                    else:
                        message = (f"Daftar folder magnet `{task.id}` tersedia di @{username}.\n"
                                   f"Daftar teks bisa dibuka dengan `{prefix}files {task.id}`.")
                await safe_edit(event, message)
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
            track_path=None if is_magnet else lambda p: ctx.queue.track_partial_path(task, p),
            choose_files=_choose_files if is_magnet else None,
        )
        ctx.queue.track_partial_path(task, out_path)
        parts_count, size_bytes = await _upload_with_split(
            ctx=ctx,
            task=task,
            event=event,
            reporter=reporter,
            target_path=out_path,
            selected_files=selected_paths if is_magnet else None,
        )
        part_note = f" ({parts_count} kiriman)" if parts_count > 1 else ""
        deleted_note = " (file lokal dihapus)" if ctx.config.auto_delete else ""
        name = out_path.name
        if selected_paths:
            name = selected_paths[0].name if len(selected_paths) == 1 else f"{len(selected_paths)} file magnet"
        return (
            f"Selesai `{task.id}`: `{name}` "
            f"({format_bytes(size_bytes)}){part_note}{deleted_note}"
        )

    async def _on_finish(summary: str) -> None:
        await safe_edit(event, summary)

    task = ctx.queue.submit(
        "mirror", source_label, _runner, on_finish=_on_finish, retry_cmd=uri or None
    )
    await safe_edit(event, f"Tugas `{task.id}` (`mirror`) masuk antrian...")
    return task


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
        await safe_edit(event, f"Gunakan `{ctx.config.cmd_prefix}files <id> [folder <nomor>] [halaman]`.")
        return

    task_id = parts[0].lower()
    selection = ctx.magnet_selections.get(task_id)
    if selection is None or not selection.pending:
        await safe_edit(event, "Tugas magnet ini tidak sedang menunggu pilihan file.")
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
        await safe_edit(event, f"Gunakan `{ctx.config.cmd_prefix}select <id> <1,3-5|all>`.")
        return
    task_id, raw = parts
    selection = ctx.magnet_selections.get(task_id.lower())
    if selection is None or not selection.pending:
        await safe_edit(event, "Tugas magnet ini tidak sedang menunggu pilihan file.")
        return

    try:
        indices = _parse_magnet_selection(raw, selection.files)
    except ValueError:
        await safe_edit(event, "Pilih nomor file yang terdaftar, misalnya `1,3-5`, atau `all`.")
        return

    error = selection.confirm(indices, ctx.config.min_free_gb)
    if error is not None:
        await safe_edit(event, error)
        return

    await safe_edit(event, f"Tugas `{task_id.lower()}` akan mengunduh {len(indices)} file yang dipilih.")


async def handle_ls(event: Any, args: str, ctx: AppContext) -> None:
    """Cari, urutkan, dan tampilkan satu halaman isi DOWNLOAD_DIR."""
    page = 1
    sort_by = "name"
    search_terms: list[str] = []
    try:
        tokens = iter(shlex.split(args))
        for token in tokens:
            if token == "--page":
                page = int(next(tokens, ""))
            elif token == "--sort":
                sort_by = next(tokens, "").lower()
            elif token.startswith("--"):
                raise ValueError("Opsi tidak dikenal")
            else:
                search_terms.append(token)
        if page < 1 or sort_by not in {"name", "size", "date"}:
            raise ValueError("Halaman atau urutan tidak valid")
    except ValueError:
        await safe_edit(
            event,
            f"Pemakaian: `{ctx.config.cmd_prefix}ls [nama] [--sort name|size|date] [--page N]`",
        )
        return

    query = " ".join(search_terms)
    entries, info = list_downloads(ctx.config.download_dir, query=query, sort_by=sort_by)
    if not entries:
        if query:
            await safe_edit(event, "Tidak ada file atau folder yang cocok dengan pencarian.")
            return
        free_str = f" (sisa `{format_bytes(info.free)}`)" if info else ""
        await safe_edit(event, f"Folder download `{ctx.config.download_dir}` kosong.{free_str}")
        return

    page_count = (len(entries) + FILE_PAGE_SIZE - 1) // FILE_PAGE_SIZE
    if page > page_count:
        await safe_edit(event, f"Halaman di luar rentang. Pilih halaman 1–{page_count}.")
        return
    start = (page - 1) * FILE_PAGE_SIZE
    lines = [
        f"**Isi Folder Download** (`{ctx.config.download_dir}`)",
        f"Halaman {page}/{page_count} · {len(entries)} item",
    ]
    for name, size, is_dir in entries[start : start + FILE_PAGE_SIZE]:
        suffix = "/" if is_dir else ""
        lines.append(f"• `{name}{suffix}` — `{format_bytes(size)}`")
    total_size = sum(size for _, size, _ in entries)
    lines.append(f"\nTotal: `{format_bytes(total_size)}`")
    if info is not None:
        lines.append(f"Sisa ruang: `{format_bytes(info.free)}` / `{format_bytes(info.total)}`")
    await safe_edit(event, "\n".join(lines))


async def handle_del(event: Any, args: str, ctx: AppContext) -> None:
    """Hapus file di DOWNLOAD_DIR atau seluruh isi folder ('all')."""
    if not args.strip():
        await safe_edit(event, f"Pemakaian: `{ctx.config.cmd_prefix}del <nama_file|all>`")
        return
    _, msg = delete_download(ctx.config.download_dir, args)
    await safe_edit(event, msg)


async def handle_status(event: Any, ctx: AppContext) -> None:
    """Tampilkan daftar tugas aktif dan mengantri."""
    if ctx.queue is None:
        await safe_edit(event, "Antrian tugas belum aktif.")
        return
    await safe_edit(event, ctx.queue.format_status_text())


async def handle_cancel(event: Any, args: str, ctx: AppContext) -> None:
    """Batalkan tugas berdasarkan ID."""
    if ctx.queue is None:
        await safe_edit(event, "Antrian tugas belum aktif.")
        return
    task_id = args.strip().split()[0] if args.strip() else ""
    if not task_id:
        await safe_edit(event, f"Pemakaian: `{ctx.config.cmd_prefix}cancel <id>`")
        return
    _, msg = await ctx.queue.cancel(task_id)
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


async def handle_info(event: Any, args: str, ctx: AppContext) -> None:
    """Tampilkan metadata dan thumbnail satu media."""
    url = args.strip()
    if not _is_http_url(url):
        await safe_edit(event, f"Pemakaian: `{ctx.config.cmd_prefix}info <url>` (HTTP/HTTPS)")
        return
    if is_explicit_playlist_url(url):
        await safe_edit(event, "Gunakan URL satu video untuk pratinjau.")
        return

    await safe_edit(event, "Memeriksa metadata media...")
    try:
        metadata = await inspect_metadata(url, cookies_file=ctx.config.active_ytdlp_cookies_file)
    except (OSError, YtdlError) as exc:
        await safe_edit(event, f"Pratinjau gagal: {exc}")
        return

    title = " ".join(str(metadata.get("title") or "").split())[:240] or "Tanpa judul"
    seconds = media_duration(metadata)
    duration = format_duration(seconds) if seconds is not None else "tidak terdeteksi"
    heights = ", ".join(f"{height}p" for height in available_video_heights(metadata))
    text = (
        f"**Info Media**\nJudul: `{title}`\nDurasi: `{duration}`\n"
        f"Resolusi video: `{heights or 'tidak terdeteksi'}`"
    )
    edited = await safe_edit(event, text)
    thumbnail = _thumbnail_url(metadata)
    if thumbnail is not None and InputMediaPhotoExternal is not None:
        try:
            # Telegram mengambil gambar dari URL metadata sebagai foto balasan.
            await event.reply("" if edited else text, file=InputMediaPhotoExternal(thumbnail))
        except Exception as exc:
            logger.warning("Gagal menampilkan thumbnail di Telegram (%s).", type(exc).__name__)


async def _read_cookie_reply(event: Any) -> str | None:
    if not hasattr(event, "get_reply_message"):
        return None
    try:
        reply = await event.get_reply_message()
        if reply is None or getattr(reply, "document", None) is None:
            return None
        size = getattr(getattr(reply, "file", None), "size", None)
        if not isinstance(size, int) or not 0 < size <= MAX_COOKIE_FILE_BYTES:
            raise CookieInputError("Gunakan file cookie berukuran maksimal 64 KiB.")
        data = await reply.download_media(file=bytes)
    except CookieInputError:
        raise
    except Exception:
        raise CookieInputError("Gagal mengambil file cookie dari Telegram.") from None

    if not isinstance(data, bytes) or len(data) > MAX_COOKIE_FILE_BYTES:
        raise CookieInputError("Gagal membaca file cookie dari Telegram.")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise CookieInputError("Gunakan file cookie teks berformat Netscape.") from None


async def handle_cookie(event: Any, args: str, ctx: AppContext) -> None:
    """Ganti cookie YouTube milik akun ini dari Saved Messages."""
    prefix = ctx.config.cmd_prefix
    if (
        ctx.self_id is None
        or getattr(event, "chat_id", None) != ctx.self_id
        or getattr(event, "sender_id", None) != ctx.self_id
    ):
        await safe_edit(event, f"Jalankan `{prefix}cookie` di Saved Messages akun userbot.")
        return

    try:
        async with ctx.cookie_update_lock:
            text = args or await _read_cookie_reply(event)
            if text is None:
                status = (
                    f"Kirim `{prefix}cookie NAMA=nilai; LAIN=nilai` atau balas file cookie "
                    f"Netscape dengan `{prefix}cookie`."
                )
            else:
                cookies = parse_youtube_cookies(text)
                write_youtube_cookies(
                    ctx.config.managed_youtube_cookies_file, cookies, download_dir=ctx.config.download_dir
                )
                status = "Cookie YouTube tersimpan. Permintaan berikutnya akan memakainya."
    except CookieInputError as exc:
        status = str(exc)
    except OSError:
        status = "Gagal menyimpan cookie YouTube. Periksa izin DATA_DIR."
    await safe_edit(event, status)


async def handle_batch(event: Any, args: str, ctx: AppContext) -> None:
    """Antrikan satu tugas dan pesan progres terpisah untuk setiap URL."""
    urls = [line.strip() for line in args.splitlines() if line.strip()]
    if not urls or len(urls) > MAX_BATCH_URLS:
        await safe_edit(
            event,
            f"Kirim `{ctx.config.cmd_prefix}batch` diikuti 1–{MAX_BATCH_URLS} URL, satu URL per baris.",
        )
        return
    if ctx.queue is None:
        await safe_edit(event, "Antrian tugas belum siap.")
        return
    if not await _ensure_space_or_reply(event, ctx):
        return

    queued = 0
    results: list[str] = []
    seen: set[str] = set()
    for index, url in enumerate(urls, start=1):
        is_magnet = url.lower().startswith("magnet:?") and not any(c.isspace() for c in url)
        if not (_is_http_url(url) or is_magnet):
            results.append(f"• URL {index} — format URL tidak valid.")
            continue
        if url in seen:
            results.append(f"• URL {index} — duplikat, dilewati.")
            continue
        seen.add(url)
        youtube = is_youtube_url(url)
        if youtube and is_explicit_playlist_url(url):
            results.append(f"• URL {index} — gunakan URL satu video.")
            continue
        if not youtube and ctx.mirror is None:
            results.append(f"• URL {index} — modul aria2 belum siap.")
            continue

        try:
            progress_message = await event.reply(f"Menyiapkan URL {index} dari {len(urls)}...")
        except Exception:
            logger.exception("Gagal mengirim pesan progres batch untuk URL %d.", index)
            results.append(f"• URL {index} — gagal membuat pesan progres.")
            continue

        try:
            if youtube:
                task = await handle_yt(progress_message, url, ctx, audio_only=False)
            else:
                task = await handle_mirror(progress_message, url, ctx)
        except Exception:
            logger.exception("Gagal menyiapkan tugas batch untuk URL %d.", index)
            await safe_edit(progress_message, f"URL {index} gagal masuk antrian.")
            task = None

        if task is None:
            results.append(f"• URL {index} — gagal masuk antrian. Lihat pesan progres.")
        else:
            queued += 1
            results.append(f"• URL {index} — `{task.id}` (`{task.kind}`)")

    heading = f"**Batch** · {queued}/{len(urls)} URL masuk antrian"
    await safe_edit(event, "\n".join([heading, *results]))


def _parse_link_args(args: str, default_ttl_hours: float) -> tuple[str, float, str | None]:
    """Baca opsi TTL di akhir sambil mempertahankan spasi dan apostrof dalam nama file."""
    source = args.strip()
    if len(source) >= 2 and source[0] in "\"'" and source[-1] == source[0]:
        return source[1:-1], default_ttl_hours, None

    match = re.search(r"(?:^|\s)--ttl(?:\s+(\S+))?$", source)
    if match is None:
        return source, default_ttl_hours, None

    ttl_arg = (match.group(1) or "").lower()
    duration = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([mhd])", ttl_arg)
    error = "TTL harus berupa durasi positif, misalnya `30m`, `2h`, atau `1d`."
    if duration is None:
        raise ValueError(error)
    factor = {"m": 1 / 60, "h": 1, "d": 24}[duration[2]]
    ttl_hours = float(duration[1]) * factor
    if ttl_hours <= 0 or not math.isfinite(ttl_hours * 3600):
        raise ValueError(error)

    source = source[: match.start()].rstrip()
    if len(source) >= 2 and source[0] in "\"'" and source[-1] == source[0]:
        source = source[1:-1]
    return source, ttl_hours, ttl_arg


def _format_links_reply(
    entries: list[LinkEntry], fileserver: FileServer, target_name: str, ttl_hours: float
) -> str:
    lines = [f"**Direct Link** (`{target_name}`)", f"• Berlaku: `{ttl_hours:g} jam`"]
    if not fileserver.public_base_url:
        lines.append("• Catatan: `PUBLIC_BASE_URL` belum diisi di `.env` (pakai URL lokal).")
    chars_left = 3500 - sum(len(line) + 1 for line in lines)
    shown = 0
    for entry in entries[:20]:
        url = fileserver.build_url(entry)
        size = format_bytes(entry.file_path.stat().st_size) if entry.file_path.is_file() else "?"
        line = f"• `{entry.filename}` ({size}):\n{url}"
        if len(line) + 1 > chars_left:
            break
        lines.append(line)
        chars_left -= len(line) + 1
        shown += 1
    if len(entries) > shown:
        lines.append(f"…dan {len(entries) - shown} file lainnya.")
    return "\n".join(lines)


def _create_links_for_target(target_path: Path, fileserver: FileServer, ttl_hours: float) -> list[LinkEntry]:
    if target_path.is_dir():
        files = sorted(
            (p for p in target_path.rglob("*") if p.is_file() and not p.name.endswith(".aria2")),
            key=lambda p: str(p).lower(),
        )
        return [fileserver.store.create_link(f, ttl_hours) for f in files]
    return [fileserver.store.create_link(target_path, ttl_hours)]


async def handle_link(event: Any, args: str, ctx: AppContext) -> None:
    """Tangani perintah .link <url|nama_file> (tanpa upload ke Telegram)."""
    if ctx.fileserver is None:
        await safe_edit(event, "File server belum aktif.")
        return

    usage = f"Pemakaian: `{ctx.config.cmd_prefix}link <url|nama_file> [--ttl 2h]`"
    try:
        raw, ttl_hours, ttl_arg = _parse_link_args(args, ctx.fileserver.ttl_hours)
    except ValueError as exc:
        await safe_edit(event, str(exc))
        return
    remote = _is_remote_source(raw)
    if remote and any(char.isspace() for char in raw):
        await safe_edit(event, usage)
        return

    torrent_bytes: bytes | None = None
    source_label = raw

    if not raw:
        torrent_data = await _extract_torrent_reply(event)
        if torrent_data is None:
            await safe_edit(event, usage)
            return
        torrent_bytes, source_label = torrent_data

    # Kasus 1: Pakai file yang sudah ada di DOWNLOAD_DIR
    if torrent_bytes is None and not remote:
        existing = resolve_safe_download_path(ctx.config.download_dir, raw)
        if existing is None or not existing.exists():
            await safe_edit(event, f"File `{raw}` tidak ditemukan di `{ctx.config.download_dir}`.")
            return
        try:
            entries = _create_links_for_target(existing, ctx.fileserver, ttl_hours)
        except ValueError as exc:
            await safe_edit(event, str(exc))
            return
        if not entries:
            await safe_edit(event, f"Tidak ada file yang bisa dibagikan di `{raw}`.")
            return
        await safe_edit(event, _format_links_reply(entries, ctx.fileserver, existing.name, ttl_hours))
        return

    # Kasus 2: Download dulu lalu buat direct link
    if ctx.queue is None:
        await safe_edit(event, "Antrian tugas belum siap.")
        return
    if not await _ensure_space_or_reply(event, ctx):
        return

    async def _runner(task: TaskRecord) -> str:
        reporter = _make_reporter(task, event)
        assert task.temp_dir is not None
        assert ctx.fileserver is not None

        if torrent_bytes is None and is_youtube_url(raw):
            out_path = await download_media(
                raw,
                download_dir=ctx.config.download_dir,
                temp_dir=task.temp_dir,
                cookies_file=ctx.config.active_ytdlp_cookies_file,
                audio_only=False,
                max_resolution=DEFAULT_MAX_RESOLUTION,
                reporter=reporter,
                cancel_event=task.cancel_event,
                register_cancel_hook=task.cancel_hooks.append,
            )
        else:
            if ctx.mirror is None:
                raise RuntimeError("Modul mirror aria2 belum siap.")
            out_path = await download_via_aria2(
                ctx.mirror,
                uri=raw or None,
                torrent_bytes=torrent_bytes,
                download_dir=ctx.config.download_dir,
                reporter=reporter,
                cancel_event=task.cancel_event,
                register_cancel_hook=task.cancel_hooks.append,
                track_path=lambda p: ctx.queue.track_partial_path(task, p),
            )

        entries = _create_links_for_target(out_path, ctx.fileserver, ttl_hours)
        return _format_links_reply(entries, ctx.fileserver, out_path.name, ttl_hours)

    async def _on_finish(summary: str) -> None:
        await safe_edit(event, summary)

    retry_cmd = f"{raw} --ttl {ttl_arg}" if ttl_arg is not None else raw
    task = ctx.queue.submit(
        "link",
        source_label,
        _runner,
        on_finish=_on_finish,
        retry_cmd=retry_cmd if remote else None,
    )
    await safe_edit(event, f"Tugas `{task.id}` (`link`) masuk antrian...")


async def handle_links(event: Any, args: str, ctx: AppContext) -> None:
    """Daftar direct link yang masa berlakunya belum habis."""
    if ctx.fileserver is None:
        await safe_edit(event, "File server belum aktif.")
        return
    try:
        page = int(args or "1")
        if not 1 <= page <= sys.maxsize // LINK_PAGE_SIZE:
            raise ValueError("Halaman di luar rentang")
    except ValueError:
        await safe_edit(event, f"Pemakaian: `{ctx.config.cmd_prefix}links [halaman]`")
        return

    entries = ctx.fileserver.store.list_active(
        limit=LINK_PAGE_SIZE + 1, offset=(page - 1) * LINK_PAGE_SIZE
    )
    if not entries:
        message = "Belum ada direct link aktif." if page == 1 else "Halaman ini tidak berisi direct link."
        await safe_edit(event, message)
        return

    now = time.time()
    lines = [f"**Direct Link Aktif** · Halaman {page}"]
    for entry in entries[:LINK_PAGE_SIZE]:
        seconds = entry.expires_at - now
        remaining = format_duration(seconds) if math.isfinite(seconds) else "tanpa batas"
        if is_path_within_dir(entry.file_path, ctx.fileserver.store.download_dir):
            access = f"[Buka]({ctx.fileserver.build_url(entry)})"
        else:
            access = "File tidak tersedia"
        lines.append(f"• `{entry.filename}` — {access}\n  ID `{entry.token}` · Sisa `{remaining}`")
    lines.append(f"\nCabut link: `{ctx.config.cmd_prefix}unlink <id>`")
    if len(entries) > LINK_PAGE_SIZE:
        lines.append(f"Halaman berikutnya: `{ctx.config.cmd_prefix}links {page + 1}`")
    await safe_edit(event, "\n".join(lines))


async def handle_unlink(event: Any, args: str, ctx: AppContext) -> None:
    """Cabut satu direct link berdasarkan ID token."""
    if ctx.fileserver is None:
        await safe_edit(event, "File server belum aktif.")
        return
    tokens = args.split()
    if len(tokens) != 1:
        await safe_edit(event, f"Pemakaian: `{ctx.config.cmd_prefix}unlink <id>`")
        return
    if ctx.fileserver.store.revoke(tokens[0]):
        await safe_edit(event, "Direct link dicabut.")
    else:
        await safe_edit(event, "ID direct link aktif tidak ditemukan.")


async def handle_speedtest(event: Any) -> None:
    """Jalankan uji kecepatan internet via aiohttp (Cloudflare Speedtest)."""

    async def _stage(msg: str) -> None:
        await safe_edit(event, f"**Speedtest**\n{msg}")

    try:
        res = await run_speedtest(on_stage=_stage)
    except Exception as exc:
        await safe_edit(event, f"Speedtest gagal: `{exc}`")
        return

    download_speed = format_bytes(res.download_mbps * 1_000_000 / 8, iec_units=True)
    upload_speed = format_bytes(res.upload_mbps * 1_000_000 / 8, iec_units=True)
    download_data = format_bytes(res.download_bytes, iec_units=True)
    upload_data = format_bytes(res.upload_bytes, iec_units=True)
    text = (
        "**Hasil Speedtest** (Cloudflare)\n"
        f"• Ping: `{res.ping_ms:.1f} ms`\n"
        f"• Download: `{res.download_mbps:.2f} Mbps` (`{download_speed}/s`)\n"
        f"• Upload: `{res.upload_mbps:.2f} Mbps` (`{upload_speed}/s`)\n"
        f"• Data uji unduh/unggah: `{download_data}` / `{upload_data}`"
    )
    await safe_edit(event, text)


async def handle_logs(event: Any, args: str, ctx: AppContext) -> None:
    """Tampilkan N baris terakhir dari file log bot."""
    count = 20
    if args.strip():
        token = args.strip().split()[0]
        if not token.isdigit():
            await safe_edit(event, f"Pemakaian: `{ctx.config.cmd_prefix}logs [jumlah_baris]`")
            return
        count = int(token)
    tail = read_log_tail(ctx.config.data_dir, lines=count)
    await safe_edit(event, f"**Log Terakhir ({min(50, max(1, count))} baris)**\n```\n{tail}\n```")


async def handle_restart(event: Any, ctx: AppContext) -> None:
    """Minta bot menutup koneksi dengan bersih lalu restart proses."""
    await safe_edit(event, "Merestart userbot...")
    ctx.restart_requested = True
    if ctx.stop_event is not None:
        ctx.stop_event.set()


async def handle_history(event: Any, args: str, ctx: AppContext) -> None:
    """Tampilkan riwayat tugas terbaru dari tabel tasks."""
    if ctx.queue is None:
        await safe_edit(event, "Antrian tugas belum aktif.")
        return

    limit = 10
    if args.strip():
        token = args.strip().split()[0]
        if not token.isdigit():
            await safe_edit(event, f"Pemakaian: `{ctx.config.cmd_prefix}history [jumlah]`")
            return
        limit = int(token)

    rows = ctx.queue.list_history(limit)
    if not rows:
        await safe_edit(event, "Riwayat tugas masih kosong.")
        return

    lines = [f"**Riwayat Tugas ({len(rows)} terakhir)**"]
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
        if row["status"] == "gagal" and error:
            if len(error) > 80:
                error = error[:77] + "..."
            lines.append(f"  ↳ error: `{error}`")

    if any(row["status"] in {"gagal", "dibatalkan"} for row in rows):
        lines.append(f"\nJalankan ulang: `{ctx.config.cmd_prefix}retry <id>`")
    await safe_edit(event, "\n".join(lines))


RETRYABLE_STATUSES = {"gagal", "dibatalkan"}


async def handle_retry(event: Any, args: str, ctx: AppContext) -> None:
    """Jalankan ulang tugas gagal/dibatalkan memakai sumber yang tersimpan di database."""
    if ctx.queue is None:
        await safe_edit(event, "Antrian tugas belum aktif.")
        return

    task_id = args.strip().split()[0].lower() if args.strip() else ""
    if not task_id:
        await safe_edit(event, f"Pemakaian: `{ctx.config.cmd_prefix}retry <id>`")
        return

    row = ctx.queue.get_task_row(task_id)
    if row is None:
        await safe_edit(event, f"Tugas `{task_id}` tidak ada di riwayat.")
        return

    status = str(row.get("status") or "")
    if status not in RETRYABLE_STATUSES:
        await safe_edit(
            event,
            f"Tugas `{task_id}` berstatus `{status}`. Hanya tugas `gagal` atau `dibatalkan` "
            "yang bisa diulang.",
        )
        return

    kind = str(row.get("kind") or "")
    retry_cmd = str(row.get("retry_cmd") or "").strip()
    if not retry_cmd:
        await safe_edit(
            event,
            f"Tugas `{task_id}` tidak menyimpan sumber yang bisa diulang (mis. dari reply `.torrent`).",
        )
        return

    if kind in {"yt", "ytaudio"}:
        await handle_yt(event, retry_cmd, ctx, audio_only=(kind == "ytaudio"))
    elif kind == "mirror":
        await handle_mirror(event, retry_cmd, ctx)
    elif kind == "link":
        await handle_link(event, retry_cmd, ctx)
    else:
        await safe_edit(event, f"Jenis tugas `{kind}` tidak mendukung retry.")


async def dispatch_message(event: Any, ctx: AppContext) -> bool:
    """Proses pesan masuk/keluar jika berasal dari owner dan cocok dengan prefix."""
    sender_id = getattr(event, "sender_id", None)
    if not is_owner(sender_id, ctx.owner_id):
        return False

    parsed = parse_command(getattr(event, "raw_text", None), ctx.config.cmd_prefix)
    if parsed is None:
        return False

    cmd, args = parsed

    if cmd == "help":
        await safe_edit(event, build_help_text(ctx.config.cmd_prefix))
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
        await handle_batch(event, args, ctx)
        return True
    if cmd == "mirror":
        await handle_mirror(event, args, ctx)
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
