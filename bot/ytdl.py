"""Wrapper async subprocess untuk yt-dlp tanpa encode ulang video."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Awaitable, Callable, Iterator
from urllib.parse import parse_qs, urlparse

from .progress import ProgressReporter, ProgressSnapshot

logger = logging.getLogger("userbot.ytdl")

DEFAULT_MAX_RESOLUTION = 720
ALLOWED_RESOLUTIONS = {144, 240, 360, 480, 720, 1080, 1440, 2160}
COOKIE_ERROR_HINT = "Periksa format Netscape, masa berlaku cookie, dan akses akun ke video."


class YtdlError(RuntimeError):
    """Error dari wrapper yt-dlp."""


def build_ytdlp_base_cmd() -> list[str]:
    """Gunakan binary yt-dlp jika ada, atau fallback ke python -m yt_dlp."""
    binary = shutil.which("yt-dlp")
    if binary:
        return [binary]
    return [sys.executable, "-m", "yt_dlp"]


def is_youtube_url(url: str) -> bool:
    """Kenali domain YouTube sebelum meneruskan cookie akun."""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False
    host = (parsed.hostname or "").rstrip(".")
    return parsed.scheme in {"http", "https"} and (
        host in {"youtube.com", "youtu.be"} or host.endswith(".youtube.com")
    )


def is_explicit_playlist_url(url: str) -> bool:
    """Deteksi URL playlist/channel YouTube yang berada di luar cakupan."""
    if not is_youtube_url(url):
        return False
    parsed = urlparse(url.strip())
    path = (parsed.path or "").lower().rstrip("/")
    query = parse_qs(parsed.query or "")

    if path == "/playlist" or path.startswith(("/@", "/channel/", "/c/", "/user/")):
        return True
    return "list" in query and "v" not in query and (parsed.hostname or "").rstrip(".") != "youtu.be"


@contextmanager
def _youtube_cookie_args(
    url: str, cookies_file: Path | None, *, temp_root: Path | None = None
) -> Iterator[list[str]]:
    if cookies_file is None or not is_youtube_url(url):
        yield []
        return

    try:
        if temp_root is not None:
            temp_root.mkdir(parents=True, exist_ok=True)
        folder = tempfile.TemporaryDirectory(prefix="yt-cookies-", dir=temp_root)
    except OSError:
        raise YtdlError("Gagal menyiapkan direktori sementara untuk cookie YouTube.") from None

    with folder as work_dir:
        # yt-dlp dapat menulis cookie jar. Salinan privat ini dimiliki satu permintaan.
        jar = Path(work_dir) / "cookies.txt"
        try:
            shutil.copyfile(cookies_file, jar)
            jar.chmod(0o600)
        except OSError:
            raise YtdlError("YTDLP_COOKIES_FILE tidak bisa dibaca. Periksa lokasi dan izin file cookie.") from None
        yield ["--cookies", str(jar)]


def parse_resolution(raw: str | None) -> int:
    """Validasi argumen resolusi (mis. '720' atau '720p')."""
    if not raw or not raw.strip():
        return DEFAULT_MAX_RESOLUTION
    cleaned = raw.strip().lower().rstrip("p")
    if not cleaned.isdigit():
        raise YtdlError(f"Resolusi tidak valid: `{raw}`. Contoh: `480`, `720`, `1080`.")
    val = int(cleaned)
    if val not in ALLOWED_RESOLUTIONS:
        allowed = ", ".join(str(x) for x in sorted(ALLOWED_RESOLUTIONS))
        raise YtdlError(f"Resolusi `{val}p` tidak didukung. Pilihan: {allowed}.")
    return val


def build_video_format_selector(max_height: int) -> str:
    """Pilih stream terpisah yang tidak butuh re-encode (utamakan AVC/AAC MP4)."""
    return (
        f"bestvideo[height<={max_height}][vcodec^=avc1]+bestaudio[acodec^=mp4a]/"
        f"bestvideo[height<={max_height}][ext=mp4]+bestaudio[ext=m4a]/"
        f"bestvideo[height<={max_height}]+bestaudio/"
        f"best[height<={max_height}]/best"
    )


async def inspect_metadata(
    url: str, timeout: float = 30.0, *, cookies_file: Path | None = None
) -> dict:
    """Baca metadata satu media lewat yt-dlp tanpa mengunduh file."""
    with _youtube_cookie_args(url, cookies_file) as cookie_args:
        return await _inspect_metadata(url, timeout, cookie_args)


async def _inspect_metadata(
    url: str,
    timeout: float,
    cookie_args: list[str],
    register_cancel_hook: Callable[[Callable[[], Awaitable[None]]], None] | None = None,
) -> dict:
    base = build_ytdlp_base_cmd()
    cmd = [
        *base,
        *cookie_args,
        "--flat-playlist",
        "--dump-single-json",
        "--simulate",
        "--no-warnings",
        "--no-playlist",
        "--",
        url,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    if register_cancel_hook is not None:
        register_cancel_hook(lambda: _terminate_process(proc))

    # Terus baca pipe saat timeout atau pembatalan agar penantian proses tidak macet.
    output = asyncio.create_task(proc.communicate())
    try:
        stdout, stderr = await asyncio.wait_for(asyncio.shield(output), timeout=timeout)
    except asyncio.TimeoutError as exc:
        raise YtdlError("Timeout saat memeriksa metadata URL.") from exc
    finally:
        await _terminate_process(proc)
        await asyncio.gather(output, return_exceptions=True)

    if proc.returncode != 0:
        if cookie_args:
            raise YtdlError(f"Gagal membaca metadata YouTube dengan cookie. {COOKIE_ERROR_HINT}")
        err = stderr.decode("utf-8", errors="replace").strip()
        raise YtdlError(f"Gagal membaca URL: {err[-300:] or 'URL tidak valid'}")

    try:
        data = json.loads(stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise YtdlError("Output metadata yt-dlp tidak valid.") from exc

    if not isinstance(data, dict):
        raise YtdlError("Output metadata yt-dlp tidak valid.")
    if data.get("_type") == "playlist" or (
        isinstance(data.get("entries"), list) and len(data["entries"]) > 1
    ):
        raise YtdlError("Download playlist/channel ditolak (di luar cakupan).")

    return data


def media_duration(metadata: dict) -> float | None:
    """Baca durasi dalam detik jika tersedia dan valid."""
    duration = metadata.get("duration")
    if type(duration) in (int, float) and 0 < duration < float("inf"):
        return duration
    return None


def available_video_heights(metadata: dict) -> list[int]:
    """Ambil tinggi piksel unik dari format video yang dilaporkan yt-dlp."""
    formats = metadata.get("formats")
    entries = [*formats, metadata] if isinstance(formats, list) else [metadata]
    heights = {
        entry["height"]
        for entry in entries
        if isinstance(entry, dict)
        and entry.get("vcodec") != "none"
        and type(entry.get("height")) is int
        and entry["height"] > 0
    }
    return sorted(heights)


def _parse_float_field(val: str) -> float | None:
    if not val or val in {"NA", "None", "nan"}:
        return None
    try:
        return float(val)
    except ValueError:
        return None


def _parse_int_field(val: str) -> int:
    parsed = _parse_float_field(val)
    return int(parsed) if parsed is not None and parsed >= 0 else 0


async def _terminate_process(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        proc.terminate()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=3.0)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()


async def download_media(
    url: str,
    *,
    download_dir: Path,
    temp_dir: Path,
    cookies_file: Path | None = None,
    audio_only: bool = False,
    convert_mp3: bool = False,
    max_resolution: int = DEFAULT_MAX_RESOLUTION,
    reporter: ProgressReporter | None = None,
    cancel_event: asyncio.Event | None = None,
    register_cancel_hook: Callable[[Callable[[], Awaitable[None]]], None] | None = None,
) -> Path:
    """Download video atau audio lewat yt-dlp dengan progress dan dukungan cancel."""
    if is_explicit_playlist_url(url):
        raise YtdlError("Download playlist/channel ditolak (di luar cakupan).")

    options = [
        "--no-playlist",
        "--newline",
        # `--print` membuat yt-dlp masuk mode quiet, dan itu mematikan progress.
        # `--progress` memaksa progress tetap dicetak walau quiet.
        "--progress",
        "--no-simulate",
        "--no-warnings",
        "--paths",
        f"temp:{temp_dir}",
        "--paths",
        f"home:{download_dir}",
        "-o",
        "%(title).80B [%(id)s].%(ext)s",
        "--progress-template",
        "download:YTPROGRESS|%(progress.downloaded_bytes)s|%(progress.total_bytes)s|"
        "%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s|%(info.title)s",
        "--print",
        "after_move:YTOUTPUT|%(filepath)s",
    ]

    if audio_only:
        if convert_mp3:
            options.extend(["-f", "bestaudio/best", "-x", "--audio-format", "mp3", "--audio-quality", "0"])
        else:
            options.extend(["-f", "bestaudio[ext=m4a]/bestaudio/best"])
    else:
        options.extend(
            [
                "-f",
                build_video_format_selector(max_resolution),
                "--merge-output-format",
                "mp4/mkv",
            ]
        )

    with _youtube_cookie_args(url, cookies_file, temp_root=temp_dir) as cookie_args:
        meta = await _inspect_metadata(url, 30.0, cookie_args, register_cancel_hook)
        title_hint = str(meta.get("title") or "media")

        download_dir.mkdir(parents=True, exist_ok=True)
        temp_dir.mkdir(parents=True, exist_ok=True)

        proc = await asyncio.create_subprocess_exec(
            *build_ytdlp_base_cmd(), *cookie_args, *options, "--", url,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            if register_cancel_hook is not None:
                register_cancel_hook(lambda: _terminate_process(proc))
            return await _read_download_result(
                proc, title_hint, reporter, cancel_event, using_cookies=bool(cookie_args)
            )
        finally:
            if proc.returncode is None:
                output = asyncio.create_task(proc.communicate())
                await _terminate_process(proc)
                await asyncio.gather(output, return_exceptions=True)


async def _read_download_result(
    proc: asyncio.subprocess.Process,
    title_hint: str,
    reporter: ProgressReporter | None,
    cancel_event: asyncio.Event | None,
    *,
    using_cookies: bool,
) -> Path:
    output_path: Path | None = None
    last_lines: list[str] = []

    if reporter is not None:
        await reporter.update(
            ProgressSnapshot(stage="download", filename=title_hint),
            force=True,
        )

    assert proc.stdout is not None
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("Tugas dibatalkan oleh pengguna.")

        raw_line = await proc.stdout.readline()
        if not raw_line:
            break
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if not line:
            continue

        if line.startswith("YTPROGRESS|"):
            parts = line.split("|", 6)
            if len(parts) == 7 and reporter is not None:
                downloaded = _parse_int_field(parts[1])
                total = _parse_int_field(parts[2]) or _parse_int_field(parts[3])
                speed = _parse_float_field(parts[4]) or 0.0
                eta = _parse_float_field(parts[5])
                title = parts[6] if parts[6] and parts[6] != "NA" else title_hint
                await reporter.update(
                    ProgressSnapshot(
                        stage="download",
                        filename=title,
                        downloaded=downloaded,
                        total=total,
                        speed=speed,
                        eta=eta,
                    )
                )
        elif line.startswith("YTOUTPUT|"):
            candidate = line.split("|", 1)[1].strip()
            if candidate:
                output_path = Path(candidate)
        else:
            if not using_cookies:
                last_lines.append(line)
                if len(last_lines) > 20:
                    last_lines.pop(0)
            if "[Merger]" in line and reporter is not None:
                await reporter.update(
                    ProgressSnapshot(stage="proses (remux)", filename=title_hint),
                    force=True,
                )

    rc = await proc.wait()
    if cancel_event is not None and cancel_event.is_set():
        raise asyncio.CancelledError("Tugas dibatalkan oleh pengguna.")

    if rc != 0:
        if using_cookies:
            raise YtdlError(f"Unduhan YouTube dengan cookie gagal (kode {rc}). {COOKIE_ERROR_HINT}")
        tail = "\n".join(last_lines[-5:])
        raise YtdlError(f"yt-dlp gagal (kode {rc}):\n{tail[-400:]}")

    if output_path is None or not output_path.is_file():
        raise YtdlError("File hasil yt-dlp tidak ditemukan setelah download selesai.")

    return output_path
