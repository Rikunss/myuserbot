"""Compress and convert local media files with ffmpeg through the task queue."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from .media import is_audio_file, is_video_file, probe_video
from .progress import ProgressSnapshot

logger = logging.getLogger("userbot.media_tools")
MEDIA_PROGRESS_INTERVAL = 0.5
MIN_CRF = 18
MAX_CRF = 35
DEFAULT_CRF = 28


def build_ffmpeg_args(
    ffmpeg: str,
    source: Path,
    target: Path,
    mode: str,
    crf: int = DEFAULT_CRF,
    options: dict[str, Any] | None = None,
) -> list[str]:
    """Build the ffmpeg command for media compression, conversion, and edits."""
    opts = options or {}
    command = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(source)]
    if mode == "compress":
        command.extend([
            "-map", "0:v:0", "-map", "0:a?",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
        ])
    elif mode == "convert":
        command.extend(["-vn", "-c:a", "libmp3lame", "-q:a", "2"])
    elif mode == "trim":
        start = float(opts.get("start", 0.0))
        end = float(opts.get("end", 0.0))
        command.extend([
            "-ss", f"{start:.3f}", "-to", f"{end:.3f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
        ])
    elif mode == "screenshot":
        seek = float(opts.get("seek", 1.0))
        command.extend(["-ss", f"{seek:.3f}", "-frames:v", "1", "-q:v", "2"])
    elif mode == "resize":
        width = int(opts.get("width", 1280))
        height = int(opts.get("height", 720))
        command.extend([
            "-vf", f"scale={width}:{height}:force_original_aspect_ratio=decrease",
        ])
        if target.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
            command.extend(["-frames:v", "1", "-q:v", "2"])
        else:
            command.extend([
                "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
                "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
            ])
    elif mode == "toaudio":
        command.extend(["-vn", "-c:a", "libmp3lame", "-q:a", "2"])
    elif mode == "tovideo":
        command.extend([
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-c:a", "aac", "-b:a", "128k", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        ])
    elif mode == "fit":
        kbps = max(50, int(opts.get("video_kbps", 500)))
        command.extend([
            "-map", "0:v:0", "-map", "0:a?",
            "-c:v", "libx264", "-preset", "veryfast", "-b:v", f"{kbps}k",
            "-maxrate", f"{kbps}k", "-bufsize", f"{max(kbps * 2, 200)}k",
            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
        ])
    else:
        raise ValueError("Unsupported media tool mode.")
    if mode != "screenshot":
        command.extend(["-progress", "pipe:1", "-nostats"])
    command.append(str(target))
    return command


async def run_ffmpeg(
    source: Path,
    target: Path,
    *,
    mode: str,
    crf: int = DEFAULT_CRF,
    duration: float = 0,
    options: dict[str, Any] | None = None,
    on_progress: Callable[[float], Awaitable[None]] | None = None,
    cancel_event: asyncio.Event | None = None,
) -> Path:
    """Run ffmpeg, report elapsed seconds, and delete the output on failure."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("Could not find ffmpeg on PATH.")
    command = build_ffmpeg_args(ffmpeg, source, target, mode, crf, options)
    process = await asyncio.create_subprocess_exec(
        *command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stderr_task = asyncio.create_task(process.stderr.read()) if process.stderr is not None else None
    last_report = 0.0
    try:
        assert process.stdout is not None
        async for raw_line in process.stdout:
            if cancel_event is not None and cancel_event.is_set():
                process.kill()
                break
            line = raw_line.decode("utf-8", errors="replace").strip()
            if on_progress is not None and duration > 0 and line.startswith("out_time_ms="):
                try:
                    seconds = int(line.split("=", 1)[1]) / 1_000_000.0
                except ValueError:
                    continue
                now = time.monotonic()
                if seconds >= duration or now - last_report >= MEDIA_PROGRESS_INTERVAL:
                    last_report = now
                    await on_progress(max(0.0, min(duration, seconds)))
        stderr = await stderr_task if stderr_task is not None else b""
        await process.wait()
    except asyncio.CancelledError:
        if process.returncode is None:
            process.kill()
            await process.wait()
        if stderr_task is not None and not stderr_task.done():
            stderr_task.cancel()
            await asyncio.gather(stderr_task, return_exceptions=True)
        target.unlink(missing_ok=True)
        raise
    except Exception:
        if process.returncode is None:
            process.kill()
            await process.wait()
        if stderr_task is not None and not stderr_task.done():
            stderr_task.cancel()
            await asyncio.gather(stderr_task, return_exceptions=True)
        target.unlink(missing_ok=True)
        raise
    if process.returncode != 0:
        target.unlink(missing_ok=True)
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("Media conversion cancelled.")
        error = stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"FFmpeg failed ({error[-300:] or 'unknown error'}).")
    if not target.is_file():
        raise RuntimeError("FFmpeg finished without an output file.")
    return target


async def compress_to_fit(
    source: Path,
    target: Path,
    limit_bytes: int,
    *,
    duration: float = 0.0,
    on_progress: Callable[[float], Awaitable[None]] | None = None,
    cancel_event: asyncio.Event | None = None,
) -> Path:
    """Compress a video so its size fits under limit_bytes, using a target bitrate."""
    if limit_bytes <= 0:
        raise ValueError("The upload limit must be greater than zero.")
    if duration <= 0 and is_video_file(source):
        meta = await probe_video(source)
        if meta is not None:
            duration = float(meta.duration)
    if duration <= 0:
        raise RuntimeError("Could not read the video duration for compression.")
    total_kbps = (limit_bytes * 8 * 0.92) / duration / 1000.0
    video_kbps = max(50, int(total_kbps - 128))
    await run_ffmpeg(
        source, target, mode="fit", duration=duration,
        options={"video_kbps": video_kbps},
        on_progress=on_progress, cancel_event=cancel_event,
    )
    if target.stat().st_size > limit_bytes:
        target.unlink(missing_ok=True)
        raise RuntimeError("The compressed video is still larger than the upload limit.")
    return target


def _clip(text: str, limit: int = 200) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


async def _queue_media_tool(event: Any, args: str, ctx: Any, mode: str) -> Any:
    from .download_tasks import DownloadOutput, _remember
    from .handlers import _make_reporter, safe_edit, set_message_reaction
    from .storage import format_bytes, resolve_safe_download_path

    prefix = ctx.config.cmd_prefix
    queue = ctx.queue
    if queue is None:
        await safe_edit(event, "The task queue is unavailable.")
        return None
    usage = (
        f"Use `{prefix}compress <file> [crf {MIN_CRF}-{MAX_CRF}]`."
        if mode == "compress"
        else f"Use `{prefix}convert <file> mp3`."
    )
    raw = args.strip()
    crf = DEFAULT_CRF
    if mode == "compress" and raw:
        parts = raw.rsplit(maxsplit=1)
        if len(parts) == 2 and parts[1].isdigit():
            value = int(parts[1])
            if not MIN_CRF <= value <= MAX_CRF:
                await safe_edit(event, f"Use a CRF value from {MIN_CRF} to {MAX_CRF}.")
                return None
            raw, crf = parts[0].strip(), value
    if len(raw) >= 2 and raw[0] in "\"'" and raw[-1] == raw[0]:
        raw = raw[1:-1]
    if not raw:
        await safe_edit(event, usage)
        return None
    if mode == "convert":
        name = raw[:-3].rstrip() if raw.lower().endswith(" mp3") else raw
        raw = name
    source = resolve_safe_download_path(ctx.config.download_dir, raw)
    if source is None or not source.is_file():
        await safe_edit(event, f"`{raw}` was not found in `{ctx.config.download_dir}`.")
        return None
    if mode == "compress" and not is_video_file(source):
        await safe_edit(event, f"Choose a video file for `{prefix}compress`.")
        return None
    if mode == "convert" and not (is_video_file(source) or is_audio_file(source)):
        await safe_edit(event, f"Choose a video or audio file for `{prefix}convert`.")
        return None
    if shutil.which("ffmpeg") is None:
        await safe_edit(event, "ffmpeg was not found on PATH. Install ffmpeg first.")
        return None
    if mode == "compress":
        target = source.with_name(f"{source.stem}.compressed.mp4")
    else:
        target = source.with_name(f"{source.stem}.mp3")
        if target == source:
            target = source.with_name(f"{source.stem}.converted.mp3")
    duration = 0.0
    if is_video_file(source):
        meta = await probe_video(source)
        if meta is not None:
            duration = float(meta.duration)
    tool = "compress" if mode == "compress" else "convert"

    async def runner(task: Any) -> str:
        reporter = _make_reporter(task, event)
        await reporter.update(
            ProgressSnapshot(stage="converting", filename=target.name, total=int(duration)), force=True,
        )

        async def progress(seconds: float) -> None:
            if task.cancel_event.is_set():
                raise asyncio.CancelledError
            await reporter.update(ProgressSnapshot(
                stage="converting", filename=target.name,
                downloaded=int(seconds), total=int(duration),
            ))

        await run_ffmpeg(
            source, target, mode=tool, crf=crf, duration=duration,
            on_progress=progress, cancel_event=task.cancel_event,
        )
        saved = _remember(DownloadOutput(target), ctx.config.download_dir)
        if saved is not None:
            task.download_output = saved
        return f"Completed task `{task.id}`: `{_clip(target.name, 80)}` ({format_bytes(target.stat().st_size)})"

    async def on_finish(summary: str) -> None:
        if task.status == "completed":
            await set_message_reaction(ctx, event, "✅")
        elif task.status == "failed":
            await set_message_reaction(ctx, event, "❌")
        await safe_edit(event, summary)
        from .activity_log import log_task_finished

        await log_task_finished(ctx, event, task, summary)

    task = queue.submit(tool, raw, runner, on_finish=on_finish)
    from .activity_log import log_task_queued

    await log_task_queued(ctx, event, task)
    await set_message_reaction(ctx, event, "👀")
    await safe_edit(event, f"Queued {tool} task `{task.id}` for `{_clip(source.name, 80)}`.")
    return task


async def handle_compress(event: Any, args: str, ctx: Any) -> Any:
    """Queue a video compression task with ffmpeg."""
    return await _queue_media_tool(event, args, ctx, "compress")


async def handle_convert(event: Any, args: str, ctx: Any) -> Any:
    """Queue an MP3 conversion task with ffmpeg."""
    return await _queue_media_tool(event, args, ctx, "convert")


IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}


def _split_first(raw: str) -> tuple[str, str]:
    value = raw.strip()
    if len(value) >= 2 and value[0] in "\"'":
        end = value.find(value[0], 1)
        if end > 0:
            return value[1:end].strip(), value[end + 1 :].strip()
    first, _, rest = value.partition(" ")
    return first.strip(), rest.strip()


def _parse_seconds(raw: str) -> float:
    value = raw.strip()
    if ":" in value:
        parts = value.split(":")
        if len(parts) > 3 or any(not part.replace('.', '', 1).isdigit() for part in parts):
            raise ValueError("invalid time")
        total = 0.0
        for part in parts:
            total = total * 60 + float(part)
        return total
    if not value.replace('.', '', 1).isdigit():
        raise ValueError("invalid time")
    return float(value)


async def _queue_extra_media_tool(event: Any, cmd: str, args: str, ctx: Any) -> Any:
    from .download_tasks import DownloadOutput, _remember
    from .handlers import _make_reporter, safe_edit, set_message_reaction
    from .storage import format_bytes, resolve_safe_download_path

    prefix = ctx.config.cmd_prefix
    queue = ctx.queue
    if queue is None:
        await safe_edit(event, "The task queue is unavailable.")
        return None
    usages = {
        "trim": f"Use `{prefix}trim <file> <start> <end>` (seconds or mm:ss).",
        "screenshot": f"Use `{prefix}screenshot <file> [seconds]`.",
        "resize": f"Use `{prefix}resize <file> <width>x<height>`.",
        "toaudio": f"Use `{prefix}toaudio <file>`.",
        "tovideo": f"Use `{prefix}tovideo <file>`.",
    }
    usage = usages[cmd]
    raw = args.strip()
    if not raw:
        await safe_edit(event, usage)
        return None
    filename, rest = _split_first(raw)
    options: dict[str, Any] = {}
    display_name = filename
    if cmd == "trim":
        start_raw, _, end_raw = rest.partition(" ")
        try:
            start = _parse_seconds(start_raw)
            end = _parse_seconds(end_raw)
        except ValueError:
            await safe_edit(event, usage)
            return None
        if start < 0 or end <= start:
            await safe_edit(event, "The end time must be greater than the start time.")
            return None
        options = {"start": start, "end": end}
    elif cmd == "screenshot":
        try:
            seek = _parse_seconds(rest) if rest else 1.0
        except ValueError:
            await safe_edit(event, usage)
            return None
        if seek < 0:
            await safe_edit(event, "The time must be zero or greater.")
            return None
        options = {"seek": seek}
    elif cmd == "resize":
        match = re.fullmatch(r"(\d{1,4})[xX](\d{1,4})", rest.strip())
        if match is None:
            await safe_edit(event, usage)
            return None
        width, height = int(match.group(1)), int(match.group(2))
        if not (16 <= width <= 4096 and 16 <= height <= 4096):
            await safe_edit(event, "Use a width and height from 16 to 4096 pixels.")
            return None
        options = {"width": width, "height": height}
    source = resolve_safe_download_path(ctx.config.download_dir, filename)
    if source is None or not source.is_file():
        await safe_edit(event, f"`{filename}` was not found in `{ctx.config.download_dir}`.")
        return None
    if cmd in {"toaudio"} and not (is_video_file(source) or is_audio_file(source)):
        await safe_edit(event, f"Choose a video or audio file for `{prefix}toaudio`.")
        return None
    if cmd in {"tovideo"} and not (is_video_file(source) or source.suffix.lower() == ".gif"):
        await safe_edit(event, f"Choose a video or GIF file for `{prefix}tovideo`.")
        return None
    if cmd == "resize" and not (
        is_video_file(source) or source.suffix.lower() in IMAGE_EXTENSIONS
    ):
        await safe_edit(event, f"Choose a video or image file for `{prefix}resize`.")
        return None
    if shutil.which("ffmpeg") is None:
        await safe_edit(event, "ffmpeg was not found on PATH. Install ffmpeg first.")
        return None
    if cmd == "trim":
        target = source.with_name(f"{source.stem}.trim.mp4")
    elif cmd == "screenshot":
        target = source.with_name(f"{source.stem}.screenshot.jpg")
    elif cmd == "resize":
        suffix = source.suffix if source.suffix.lower() in IMAGE_EXTENSIONS else ".mp4"
        target = source.with_name(f"{source.stem}.resized{suffix}")
    elif cmd == "toaudio":
        target = source.with_name(f"{source.stem}.mp3")
        if target == source:
            target = source.with_name(f"{source.stem}.audio.mp3")
    else:
        target = source.with_name(f"{source.stem}.mp4")
        if target == source:
            target = source.with_name(f"{source.stem}.converted.mp4")
    duration = 0.0
    if is_video_file(source):
        meta = await probe_video(source)
        if meta is not None:
            duration = float(meta.duration)
    if cmd == "trim":
        duration = max(0.0, min(duration, float(options["end"]) - float(options["start"]))) if duration else 0.0

    async def runner(task: Any) -> str:
        reporter = _make_reporter(task, event)
        await reporter.update(
            ProgressSnapshot(stage="converting", filename=target.name, total=int(duration)), force=True,
        )

        async def progress(seconds: float) -> None:
            if task.cancel_event.is_set():
                raise asyncio.CancelledError
            await reporter.update(ProgressSnapshot(
                stage="converting", filename=target.name,
                downloaded=int(seconds), total=int(duration),
            ))

        await run_ffmpeg(
            source, target, mode=cmd, duration=duration, options=options,
            on_progress=progress, cancel_event=task.cancel_event,
        )
        saved = _remember(DownloadOutput(target), ctx.config.download_dir)
        if saved is not None:
            task.download_output = saved
        return f"Completed task `{task.id}`: `{_clip(target.name, 80)}` ({format_bytes(target.stat().st_size)})"

    async def on_finish(summary: str) -> None:
        if task.status == "completed":
            await set_message_reaction(ctx, event, "✅")
        elif task.status == "failed":
            await set_message_reaction(ctx, event, "❌")
        await safe_edit(event, summary)
        from .activity_log import log_task_finished

        await log_task_finished(ctx, event, task, summary)

    task = queue.submit(cmd, display_name, runner, on_finish=on_finish)
    from .activity_log import log_task_queued

    await log_task_queued(ctx, event, task)
    await set_message_reaction(ctx, event, "👀")
    await safe_edit(event, f"Queued {cmd} task `{task.id}` for `{_clip(source.name, 80)}`.")
    return task


async def handle_extra_media(event: Any, cmd: str, args: str, ctx: Any) -> Any:
    """Queue one of the extra ffmpeg edit tasks."""
    return await _queue_extra_media_tool(event, cmd, args, ctx)
