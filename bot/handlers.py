"""Parsing dan routing perintah userbot dengan balasan edit pesan."""

from __future__ import annotations

import asyncio
import logging
import platform
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .auth import is_owner
from .config import Config
from .fileserver import FileServer, LinkEntry
from .media import prepare_upload_paths
from .mirror import Aria2Client, download_via_aria2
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
from .ytdl import DEFAULT_MAX_RESOLUTION, YtdlError, download_media, parse_resolution

try:
    from telethon.errors import FloodWaitError, MessageNotModifiedError
except ImportError:  # pragma: no cover - fallback saat test tanpa telethon
    class FloodWaitError(Exception):
        def __init__(self, seconds: int = 1) -> None:
            self.seconds = seconds
            super().__init__(f"FloodWait {seconds}s")

    class MessageNotModifiedError(Exception):
        pass


logger = logging.getLogger("userbot.handlers")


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
        f"`{p}status` — Lihat daftar tugas aktif dan antrian\n"
        f"`{p}cancel <id>` — Batalkan tugas dan hapus file parsial\n\n"
        "**Mirror & Storage**\n"
        f"`{p}mirror <url|magnet>` — Mirror via aria2 (atau reply file `.torrent`)\n"
        f"`{p}ls` — Daftar file di folder download beserta ukuran\n"
        f"`{p}del <nama|all>` — Hapus file di folder download\n\n"
        "**Direct Link**\n"
        f"`{p}link <url|nama_file>` — Buat direct link HTTP tanpa upload ke Telegram"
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
) -> tuple[int, int]:
    """Proses split bila melebihi batas upload, lalu upload ke chat Telegram."""
    assert ctx.queue is not None
    assert task.temp_dir is not None

    total_size = get_entry_size(target_path)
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
    )
    for p in upload_paths:
        ctx.queue.track_partial_path(task, p)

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


async def handle_yt(event: Any, args: str, ctx: AppContext, *, audio_only: bool) -> None:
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

    async def _runner(task: TaskRecord) -> str:
        reporter = _make_reporter(task, event)
        assert task.temp_dir is not None
        out_path = await download_media(
            url,
            download_dir=ctx.config.download_dir,
            temp_dir=task.temp_dir,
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

    task = ctx.queue.submit(kind, url, _runner, on_finish=_on_finish)
    await safe_edit(event, f"Tugas `{task.id}` (`{kind}`) masuk antrian...")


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


async def handle_mirror(event: Any, args: str, ctx: AppContext) -> None:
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

    async def _runner(task: TaskRecord) -> str:
        reporter = _make_reporter(task, event)
        assert ctx.mirror is not None
        out_path = await download_via_aria2(
            ctx.mirror,
            uri=uri or None,
            torrent_bytes=torrent_bytes,
            download_dir=ctx.config.download_dir,
            reporter=reporter,
            cancel_event=task.cancel_event,
            register_cancel_hook=task.cancel_hooks.append,
            track_path=lambda p: ctx.queue.track_partial_path(task, p),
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

    task = ctx.queue.submit("mirror", source_label, _runner, on_finish=_on_finish)
    await safe_edit(event, f"Tugas `{task.id}` (`mirror`) masuk antrian...")


async def handle_ls(event: Any, ctx: AppContext) -> None:
    """Tampilkan daftar file di DOWNLOAD_DIR beserta ukurannya."""
    entries, info = list_downloads(ctx.config.download_dir)
    if not entries:
        free_str = f" (sisa `{format_bytes(info.free)}`)" if info else ""
        await safe_edit(event, f"Folder download `{ctx.config.download_dir}` kosong.{free_str}")
        return

    lines = [f"**Isi Folder Download** (`{ctx.config.download_dir}`)"]
    total_size = 0
    for name, size, is_dir in entries:
        total_size += size
        suffix = "/" if is_dir else ""
        lines.append(f"• `{name}{suffix}` — `{format_bytes(size)}`")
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


def _is_youtube_url(url: str) -> bool:
    try:
        host = (urlparse(url.strip()).netloc or "").lower()
    except ValueError:
        return False
    return any(dom in host for dom in ("youtube.com", "youtu.be", "music.youtube.com"))


def _format_links_reply(entries: list[LinkEntry], fileserver: FileServer, target_name: str) -> str:
    ttl = fileserver.ttl_hours
    ttl_str = f"{int(ttl)}" if ttl.is_integer() else f"{ttl:g}"
    lines = [f"**Direct Link** (`{target_name}`)", f"• Berlaku: `{ttl_str} jam`"]
    if not fileserver.public_base_url:
        lines.append("• Catatan: `PUBLIC_BASE_URL` belum diisi di `.env` (pakai URL lokal).")
    for entry in entries[:20]:
        url = fileserver.build_url(entry)
        size = format_bytes(entry.file_path.stat().st_size) if entry.file_path.is_file() else "?"
        lines.append(f"• `{entry.filename}` ({size}):\n{url}")
    if len(entries) > 20:
        lines.append(f"…dan {len(entries) - 20} file lainnya.")
    return "\n".join(lines)


def _create_links_for_target(target_path: Path, fileserver: FileServer) -> list[LinkEntry]:
    if target_path.is_dir():
        files = sorted(
            (p for p in target_path.rglob("*") if p.is_file() and not p.name.endswith(".aria2")),
            key=lambda p: str(p).lower(),
        )
        return [fileserver.store.create_link(f, fileserver.ttl_hours) for f in files]
    return [fileserver.store.create_link(target_path, fileserver.ttl_hours)]


async def handle_link(event: Any, args: str, ctx: AppContext) -> None:
    """Tangani perintah .link <url|nama_file> (tanpa upload ke Telegram)."""
    if ctx.fileserver is None:
        await safe_edit(event, "File server belum aktif.")
        return

    raw = args.strip()
    torrent_bytes: bytes | None = None
    source_label = raw

    if not raw:
        torrent_data = await _extract_torrent_reply(event)
        if torrent_data is None:
            await safe_edit(
                event,
                f"Pemakaian: `{ctx.config.cmd_prefix}link <url|nama_file>`",
            )
            return
        torrent_bytes, source_label = torrent_data

    # Kasus 1: Pakai file yang sudah ada di DOWNLOAD_DIR
    if torrent_bytes is None and not _is_remote_source(raw):
        existing = resolve_safe_download_path(ctx.config.download_dir, raw)
        if existing is None or not existing.exists():
            await safe_edit(event, f"File `{raw}` tidak ditemukan di `{ctx.config.download_dir}`.")
            return
        try:
            entries = _create_links_for_target(existing, ctx.fileserver)
        except ValueError as exc:
            await safe_edit(event, str(exc))
            return
        if not entries:
            await safe_edit(event, f"Tidak ada file yang bisa dibagikan di `{raw}`.")
            return
        await safe_edit(event, _format_links_reply(entries, ctx.fileserver, existing.name))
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

        if torrent_bytes is None and _is_youtube_url(raw):
            out_path = await download_media(
                raw,
                download_dir=ctx.config.download_dir,
                temp_dir=task.temp_dir,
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

        entries = _create_links_for_target(out_path, ctx.fileserver)
        return _format_links_reply(entries, ctx.fileserver, out_path.name)

    async def _on_finish(summary: str) -> None:
        await safe_edit(event, summary)

    task = ctx.queue.submit("link", source_label, _runner, on_finish=_on_finish)
    await safe_edit(event, f"Tugas `{task.id}` (`link`) masuk antrian...")


async def handle_speedtest(event: Any) -> None:
    """Jalankan uji kecepatan internet via aiohttp (Cloudflare Speedtest)."""

    async def _stage(msg: str) -> None:
        await safe_edit(event, f"**Speedtest**\n{msg}")

    try:
        res = await run_speedtest(on_stage=_stage)
    except Exception as exc:
        await safe_edit(event, f"Speedtest gagal: `{exc}`")
        return

    text = (
        "**Hasil Speedtest** (Cloudflare)\n"
        f"• Ping: `{res.ping_ms:.1f} ms`\n"
        f"• Download: `{res.download_mbps:.2f} Mbps` (`{format_bytes(res.download_bytes)}`)\n"
        f"• Upload: `{res.upload_mbps:.2f} Mbps` (`{format_bytes(res.upload_bytes)}`)"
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
    if cmd == "mirror":
        await handle_mirror(event, args, ctx)
        return True
    if cmd == "ls":
        await handle_ls(event, ctx)
        return True
    if cmd == "del":
        await handle_del(event, args, ctx)
        return True
    if cmd == "link":
        await handle_link(event, args, ctx)
        return True
    if cmd == "status":
        await handle_status(event, ctx)
        return True
    if cmd == "cancel":
        await handle_cancel(event, args, ctx)
        return True

    return False
