"""Wrapper async subprocess untuk yt-dlp tanpa encode ulang video."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sys
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import parse_qs, urlparse

from .progress import ProgressReporter, ProgressSnapshot

logger = logging.getLogger("userbot.ytdl")

DEFAULT_MAX_RESOLUTION = 720
ALLOWED_RESOLUTIONS = {144, 240, 360, 480, 720, 1080, 1440, 2160}


class YtdlError(RuntimeError):
    """Error dari wrapper yt-dlp."""


def build_ytdlp_base_cmd() -> list[str]:
    """Gunakan binary yt-dlp jika ada, atau fallback ke python -m yt_dlp."""
    binary = shutil.which("yt-dlp")
    if binary:
        return [binary]
    return [sys.executable, "-m", "yt_dlp"]


def is_explicit_playlist_url(url: str) -> bool:
    """Deteksi URL playlist/channel YouTube yang berada di luar cakupan."""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False

    host = (parsed.netloc or "").lower()
    path = (parsed.path or "").lower().rstrip("/")
    query = parse_qs(parsed.query or "")

    if "youtube.com" in host or "youtu.be" in host:
        if path == "/playlist":
            return True
        if path.startswith(("/@", "/channel/", "/c/", "/user/")):
            return True
        if "list" in query and "v" not in query and "youtu.be" not in host:
            return True
    return False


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


async def inspect_metadata(url: str, timeout: float = 30.0) -> dict:
    """Ambil metadata singkat yt-dlp untuk menolak playlist dan membaca judul."""
    base = build_ytdlp_base_cmd()
    cmd = [
        *base,
        "--flat-playlist",
        "--dump-single-json",
        "--no-warnings",
        "--no-playlist",
        url,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise YtdlError("Timeout saat memeriksa metadata URL.") from exc

    if proc.returncode != 0:
        err = stderr.decode("utf-8", errors="replace").strip()
        raise YtdlError(f"Gagal membaca URL: {err[-300:] or 'URL tidak valid'}")

    try:
        data = json.loads(stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise YtdlError("Output metadata yt-dlp tidak valid.") from exc

    if data.get("_type") == "playlist" or (
        isinstance(data.get("entries"), list) and len(data["entries"]) > 1
    ):
        raise YtdlError("Download playlist/channel ditolak (di luar cakupan).")

    return data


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

    meta = await inspect_metadata(url)
    title_hint = str(meta.get("title") or "media")

    download_dir.mkdir(parents=True, exist_ok=True)
    temp_dir.mkdir(parents=True, exist_ok=True)

    base = build_ytdlp_base_cmd()
    cmd = [
        *base,
        "--no-playlist",
        "--newline",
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
            cmd.extend(["-f", "bestaudio/best", "-x", "--audio-format", "mp3", "--audio-quality", "0"])
        else:
            cmd.extend(["-f", "bestaudio[ext=m4a]/bestaudio/best"])
    else:
        cmd.extend(
            [
                "-f",
                build_video_format_selector(max_resolution),
                "--merge-output-format",
                "mp4/mkv",
            ]
        )

    cmd.append(url)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )

    if register_cancel_hook is not None:
        register_cancel_hook(lambda: _terminate_process(proc))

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
            await _terminate_process(proc)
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
        tail = "\n".join(last_lines[-5:])
        raise YtdlError(f"yt-dlp gagal (kode {rc}):\n{tail[-400:]}")

    if output_path is None or not output_path.is_file():
        raise YtdlError("File hasil yt-dlp tidak ditemukan setelah download selesai.")

    return output_path
