"""Media utilities for ffprobe metadata, remuxing with stream copy, and large-file splitting."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("userbot.media")

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi"}
AUDIO_EXTENSIONS = {".m4a", ".mp3", ".opus", ".ogg", ".flac", ".aac", ".wav"}
SPLIT_IO_CHUNK_BYTES = 4 * 1024 * 1024  # 4 MB per iteration to limit memory use


@dataclass(frozen=True)
class VideoMeta:
    """Video metadata from ffprobe for Telegram streaming attributes."""

    duration: int
    width: int
    height: int


def is_video_file(path: Path) -> bool:
    """Check whether the file has a video extension."""
    return path.suffix.lower() in VIDEO_EXTENSIONS


def is_audio_file(path: Path) -> bool:
    """Check whether the file has an audio extension."""
    return path.suffix.lower() in AUDIO_EXTENSIONS


def compute_split_limit_bytes(upload_limit_mb: int) -> int:
    """Calculate a part size with a margin below Telegram's upload limit."""
    if upload_limit_mb < 100:
        return max(1, upload_limit_mb) * 1024 * 1024
    # Leave a 5% margin below both decimal (2 GB) and binary (2000 MiB) limits.
    return int(upload_limit_mb * 0.95 * 1024 * 1024)


async def split_file(
    file_path: Path,
    *,
    upload_limit_mb: int,
    output_dir: Path | None = None,
    cancel_event: asyncio.Event | None = None,
) -> list[Path]:
    """Split files that exceed the upload limit into .part001, .part002, and so on."""
    limit_bytes = compute_split_limit_bytes(upload_limit_mb)
    size = file_path.stat().st_size
    if size <= limit_bytes:
        return [file_path]

    dest_dir = output_dir or file_path.parent
    dest_dir.mkdir(parents=True, exist_ok=True)

    parts: list[Path] = []
    part_idx = 1

    with file_path.open("rb") as src:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                for p in parts:
                    p.unlink(missing_ok=True)
                raise asyncio.CancelledError("File splitting cancelled.")

            part_path = dest_dir / f"{file_path.name}.part{part_idx:03d}"
            written = 0
            eof = False

            with part_path.open("wb") as dst:
                while written < limit_bytes:
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    to_read = min(SPLIT_IO_CHUNK_BYTES, limit_bytes - written)
                    chunk = src.read(to_read)
                    if not chunk:
                        eof = True
                        break
                    dst.write(chunk)
                    written += len(chunk)
                    await asyncio.sleep(0)

            if cancel_event is not None and cancel_event.is_set():
                part_path.unlink(missing_ok=True)
                for p in parts:
                    p.unlink(missing_ok=True)
                raise asyncio.CancelledError("File splitting cancelled.")

            if written == 0:
                part_path.unlink(missing_ok=True)
                break

            parts.append(part_path)
            part_idx += 1
            if eof:
                break

    return parts


async def prepare_upload_paths(
    target_path: Path,
    *,
    upload_limit_mb: int,
    temp_dir: Path,
    cancel_event: asyncio.Event | None = None,
    selected_files: list[Path] | None = None,
) -> tuple[list[Path], list[Path]]:
    """Prepare files for upload and track the originals to clean up.

    Return (upload_paths, original_paths_to_cleanup).
    """
    if selected_files is not None:
        raw_files = selected_files
    elif target_path.is_dir():
        raw_files = sorted(
            (p for p in target_path.rglob("*") if p.is_file() and not p.name.endswith(".aria2")),
            key=lambda p: str(p).lower(),
        )
    else:
        raw_files = [target_path]

    upload_paths: list[Path] = []
    originals_split: list[Path] = []

    for index, fpath in enumerate(raw_files, start=1):
        parts = await split_file(
            fpath,
            upload_limit_mb=upload_limit_mb,
            output_dir=temp_dir / str(index) if len(raw_files) > 1 else temp_dir,
            cancel_event=cancel_event,
        )
        if parts != [fpath]:
            originals_split.append(fpath)
        upload_paths.extend(parts)

    return upload_paths, originals_split


async def probe_video(path: Path, timeout: float = 15.0) -> VideoMeta | None:
    """Get video duration and resolution with ffprobe."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe or not path.is_file():
        return None

    proc = await asyncio.create_subprocess_exec(
        ffprobe,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return None

    if proc.returncode != 0 or not stdout:
        return None

    try:
        data = json.loads(stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return None

    width = 0
    height = 0
    duration_f = 0.0

    for stream in data.get("streams", []):
        if stream.get("codec_type") == "video":
            width = int(stream.get("width") or 0)
            height = int(stream.get("height") or 0)
            if stream.get("duration") is not None:
                try:
                    duration_f = max(duration_f, float(stream["duration"]))
                except (TypeError, ValueError):
                    pass
            break

    fmt = data.get("format") or {}
    if fmt.get("duration") is not None:
        try:
            duration_f = max(duration_f, float(fmt["duration"]))
        except (TypeError, ValueError):
            pass

    if width <= 0 or height <= 0:
        return None
    return VideoMeta(duration=max(0, int(round(duration_f))), width=width, height=height)


async def remux_copy(src: Path, dst: Path) -> Path:
    """Remux the container with ffmpeg -c copy to preserve the encoding."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("Could not find ffmpeg on PATH.")

    cmd = [
        ffmpeg,
        "-y",
        "-i",
        str(src),
        "-c",
        "copy",
    ]
    if dst.suffix.lower() == ".mp4":
        cmd.extend(["-movflags", "+faststart"])
    cmd.append(str(dst))

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        err = stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"FFmpeg remux failed ({err[-300:]}).")
    return dst
