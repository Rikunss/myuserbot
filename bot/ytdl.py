"""Run yt-dlp asynchronously and preserve the original video encoding."""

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
MAX_PLAYLIST_ITEMS = 10
COOKIE_ERROR_HINT = "Check the Netscape format, cookie expiration, and whether the account can access the video."


class YtdlError(RuntimeError):
    """An error from the yt-dlp wrapper."""


def build_ytdlp_base_cmd() -> list[str]:
    """Use the yt-dlp binary when available or fall back to python -m yt_dlp."""
    binary = shutil.which("yt-dlp")
    if binary:
        return [binary]
    return [sys.executable, "-m", "yt_dlp"]


def build_ytdlp_network_args(proxy: str | None = None) -> list[str]:
    """Return yt-dlp flags for YouTube JS challenges and an optional proxy."""
    args = ["--remote-components", "ejs:github"]
    text = (proxy or "").strip()
    if text:
        if text.lower().startswith("socks5://"):
            text = "socks5h://" + text[len("socks5://"):]
        args.extend(["--proxy", text])
    return args


def is_youtube_url(url: str) -> bool:
    """Identify YouTube domains before passing account cookies."""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False
    host = (parsed.hostname or "").rstrip(".")
    return parsed.scheme in {"http", "https"} and (
        host in {"youtube.com", "youtu.be"} or host.endswith(".youtube.com")
    )


# Media sites where yt-dlp reads the page and aria2 would only save HTML.
YTDLP_SITE_HOSTS = ("vimeo.com", "tiktok.com", "x.com", "twitter.com", "instagram.com")


def is_ytdlp_url(url: str) -> bool:
    """Check whether a URL belongs to YouTube or another yt-dlp media site."""
    if is_youtube_url(url):
        return True
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False
    host = (parsed.hostname or "").rstrip(".").lower()
    return parsed.scheme in {"http", "https"} and any(
        host == site or host.endswith(f".{site}") for site in YTDLP_SITE_HOSTS
    )


def is_explicit_playlist_url(url: str) -> bool:
    """Detect unsupported YouTube playlist and channel URLs."""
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
        raise YtdlError("Could not create a temporary directory for YouTube cookies.") from None

    with folder as work_dir:
        # yt-dlp can write to the cookie jar. Give each request a private copy.
        jar = Path(work_dir) / "cookies.txt"
        try:
            shutil.copyfile(cookies_file, jar)
            jar.chmod(0o600)
        except OSError:
            raise YtdlError("Could not read YTDLP_COOKIES_FILE. Check the cookie file's path and permissions.") from None
        yield ["--cookies", str(jar)]


def parse_resolution(raw: str | None) -> int:
    """Validate a resolution argument such as '720' or '720p'."""
    if not raw or not raw.strip():
        return DEFAULT_MAX_RESOLUTION
    cleaned = raw.strip().lower().rstrip("p")
    if not cleaned.isdigit():
        raise YtdlError(f"Invalid resolution `{raw}`. Use a value such as `480`, `720`, or `1080`.")
    val = int(cleaned)
    if val not in ALLOWED_RESOLUTIONS:
        allowed = ", ".join(str(x) for x in sorted(ALLOWED_RESOLUTIONS))
        raise YtdlError(f"Resolution `{val}p` is unsupported. Choose one of {allowed}.")
    return val


def build_video_format_selector(max_height: int) -> str:
    """Select streams that can be merged without re-encoding, preferring AVC/AAC in MP4."""
    return (
        f"bestvideo[height<={max_height}][vcodec^=avc1]+bestaudio[acodec^=mp4a]/"
        f"bestvideo[height<={max_height}][ext=mp4]+bestaudio[ext=m4a]/"
        f"bestvideo[height<={max_height}]+bestaudio/"
        f"best[height<={max_height}]/best"
    )


async def inspect_metadata(
    url: str, timeout: float = 30.0, *, cookies_file: Path | None = None,
    proxy: str | None = None,
) -> dict:
    """Read metadata for one item with yt-dlp without downloading the file."""
    with _youtube_cookie_args(url, cookies_file) as cookie_args:
        return await _inspect_metadata(url, timeout, cookie_args, proxy=proxy)


def _header_args(headers: dict[str, str] | None) -> list[str]:
    args: list[str] = []
    for name, value in (headers or {}).items():
        args.extend(["--add-header", f"{name}: {value}"])
    return args


async def _inspect_metadata(
    url: str,
    timeout: float,
    cookie_args: list[str],
    register_cancel_hook: Callable[[Callable[[], Awaitable[None]]], None] | None = None,
    *,
    referer: str | None = None,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
) -> dict:
    base = build_ytdlp_base_cmd()
    cmd = [
        *base,
        *cookie_args,
        *build_ytdlp_network_args(proxy),
        *(["--referer", referer] if referer else []),
        *_header_args(headers),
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

    # Keep draining the pipes on timeout or cancellation so the process can exit.
    output = asyncio.create_task(proc.communicate())
    try:
        stdout, stderr = await asyncio.wait_for(asyncio.shield(output), timeout=timeout)
    except asyncio.TimeoutError as exc:
        raise YtdlError("Timed out while checking the URL's metadata.") from exc
    finally:
        await _terminate_process(proc)
        await asyncio.gather(output, return_exceptions=True)

    if proc.returncode != 0:
        if cookie_args:
            raise YtdlError(f"Could not read YouTube metadata with the saved cookies. {COOKIE_ERROR_HINT}")
        err = stderr.decode("utf-8", errors="replace").strip()
        raise YtdlError(f"Could not read the URL ({err[-300:] or 'invalid URL'}).")

    try:
        data = json.loads(stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise YtdlError("yt-dlp returned invalid metadata.") from exc

    if not isinstance(data, dict):
        raise YtdlError("yt-dlp returned invalid metadata.")
    if data.get("_type") == "playlist" or (
        isinstance(data.get("entries"), list) and len(data["entries"]) > 1
    ):
        raise YtdlError("Playlist and channel downloads are unsupported.")

    return data


def media_duration(metadata: dict) -> float | None:
    """Read the duration in seconds if it is available and valid."""
    duration = metadata.get("duration")
    if type(duration) in (int, float) and 0 < duration < float("inf"):
        return duration
    return None


def available_video_heights(metadata: dict) -> list[int]:
    """Get the unique pixel heights of the video formats reported by yt-dlp."""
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


async def search_youtube(query: str, *, limit: int = 5, timeout: float = 20.0) -> list[dict]:
    """Search YouTube with yt-dlp and return basic video entries without downloading."""
    query = query.strip()
    if not query:
        return []
    count = max(1, min(10, limit))
    cmd = [
        *build_ytdlp_base_cmd(),
        "--flat-playlist",
        "--dump-single-json",
        "--simulate",
        "--no-warnings",
        "--",
        f"ytsearch{count}:{query}",
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    output = asyncio.create_task(proc.communicate())
    try:
        stdout, _ = await asyncio.wait_for(asyncio.shield(output), timeout=timeout)
    except asyncio.TimeoutError:
        await _terminate_process(proc)
        await asyncio.gather(output, return_exceptions=True)
        return []
    await asyncio.gather(output, return_exceptions=True)
    if proc.returncode != 0 or not stdout:
        return []
    try:
        data = json.loads(stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return []
    entries = data.get("entries") if isinstance(data, dict) else None
    results: list[dict] = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        video_id = entry.get("id")
        title = str(entry.get("title") or "").strip()
        if not isinstance(video_id, str) or not video_id or not title:
            continue
        results.append({
            "title": title,
            "url": f"https://www.youtube.com/watch?v={video_id}",
            "duration": entry.get("duration"),
        })
        if len(results) >= count:
            break
    return results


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


async def list_playlist_items(
    url: str,
    *,
    start: int = 1,
    end: int | None = None,
    limit: int = MAX_PLAYLIST_ITEMS,
    cookies_file: Path | None = None,
    timeout: float = 30.0,
    proxy: str | None = None,
) -> list[dict]:
    """List videos in a YouTube playlist for a bounded item range."""
    if not is_youtube_url(url):
        raise YtdlError("Playlist downloads support YouTube playlist links only.")
    start = int(start)
    max_items = max(1, min(MAX_PLAYLIST_ITEMS, int(limit)))
    if start < 1:
        raise YtdlError("The playlist start number must be 1 or more.")
    if end is None:
        end = start + max_items - 1
    else:
        end = int(end)
        if end < start:
            raise YtdlError("The playlist end number must be at least the start number.")
    if end - start + 1 > max_items:
        raise YtdlError(f"Playlist downloads are limited to {max_items} items at a time.")
    with _youtube_cookie_args(url, cookies_file) as cookie_args:
        cmd = [
            *build_ytdlp_base_cmd(), *cookie_args, *build_ytdlp_network_args(proxy),
            "--flat-playlist", "--dump-single-json", "--simulate", "--no-warnings",
            "--playlist-start", str(start), "--playlist-end", str(end), "--", url,
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        output = asyncio.create_task(proc.communicate())
        try:
            stdout, stderr = await asyncio.wait_for(asyncio.shield(output), timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise YtdlError("Timed out while reading the playlist.") from exc
        finally:
            await _terminate_process(proc)
            await asyncio.gather(output, return_exceptions=True)
        if proc.returncode != 0:
            err = stderr.decode("utf-8", errors="replace").strip()
            raise YtdlError(f"Could not read the playlist ({err[-200:] or 'invalid URL'}).")
    try:
        data = json.loads(stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise YtdlError("yt-dlp returned invalid playlist data.") from exc
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not entries:
        raise YtdlError("This URL does not contain playlist items.")
    results: list[dict] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("title") or "Untitled").strip() or "Untitled"
        webpage = entry.get("webpage_url") or entry.get("url")
        video_id = entry.get("id")
        if isinstance(webpage, str) and webpage.startswith(("http://", "https://")):
            item_url = webpage
        elif isinstance(video_id, str) and video_id:
            item_url = f"https://www.youtube.com/watch?v={video_id}"
        else:
            continue
        duration = entry.get("duration")
        results.append({
            "title": title[:200],
            "url": item_url,
            "duration": duration if isinstance(duration, (int, float)) else None,
        })
        if len(results) >= max_items:
            break
    if not results:
        raise YtdlError("No downloadable videos were found in that playlist range.")
    return results


async def download_media(
    url: str,
    *,
    download_dir: Path,
    temp_dir: Path,
    cookies_file: Path | None = None,
    audio_only: bool = False,
    convert_mp3: bool = False,
    max_resolution: int = DEFAULT_MAX_RESOLUTION,
    filename_tag: str = "",
    reporter: ProgressReporter | None = None,
    cancel_event: asyncio.Event | None = None,
    register_cancel_hook: Callable[[Callable[[], Awaitable[None]]], None] | None = None,
    referer: str | None = None,
    headers: dict[str, str] | None = None,
    rate_limit: str | None = None,
    proxy: str | None = None,
) -> Path:
    """Download video or audio with yt-dlp, with progress reporting and cancellation."""
    if is_explicit_playlist_url(url):
        raise YtdlError("Playlist and channel downloads are unsupported.")

    output_tag = f" [{filename_tag}]" if filename_tag else ""
    options = [
        "--no-playlist",
        "--newline",
        # `--print` enables quiet mode in yt-dlp and suppresses progress output.
        # `--progress` restores progress output in quiet mode.
        "--progress",
        "--no-simulate",
        "--no-warnings",
        "--paths",
        f"temp:{temp_dir}",
        "--paths",
        f"home:{download_dir}",
        "-o",
        f"%(title).80B [%(id)s]{output_tag}.%(ext)s",
        "--progress-template",
        "download:YTPROGRESS|%(progress.downloaded_bytes)s|%(progress.total_bytes)s|"
        "%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s|%(info.title)s",
        "--print",
        "after_move:YTOUTPUT|%(filepath)s",
    ]
    if rate_limit:
        options.extend(["--limit-rate", rate_limit])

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
        meta = await _inspect_metadata(
            url, 30.0, cookie_args, register_cancel_hook, referer=referer, headers=headers, proxy=proxy,
        )
        title_hint = str(meta.get("title") or "media")

        download_dir.mkdir(parents=True, exist_ok=True)
        temp_dir.mkdir(parents=True, exist_ok=True)

        proc = await asyncio.create_subprocess_exec(
            *build_ytdlp_base_cmd(), *cookie_args, *build_ytdlp_network_args(proxy),
            *(["--referer", referer] if referer else []),
            *_header_args(headers), *options, "--", url,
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
            raise asyncio.CancelledError("Task cancelled by the user.")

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
                    ProgressSnapshot(stage="remuxing", filename=title_hint),
                    force=True,
                )

    rc = await proc.wait()
    if cancel_event is not None and cancel_event.is_set():
        raise asyncio.CancelledError("Task cancelled by the user.")

    if rc != 0:
        if using_cookies:
            raise YtdlError(f"YouTube download with the saved cookies failed (exit code {rc}). {COOKIE_ERROR_HINT}")
        tail = "\n".join(last_lines[-5:])
        raise YtdlError(f"yt-dlp failed with exit code {rc}.\n{tail[-400:]}")

    if output_path is None or not output_path.is_file():
        raise YtdlError("Could not find the yt-dlp output file after the download finished.")

    return output_path
