"""Upload file ke Telegram dengan atribut video streaming dan penanganan FloodWait."""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any, Sequence

from .media import is_video_file, probe_video
from .progress import ProgressReporter, ProgressSnapshot

try:
    from telethon.errors import FloodWaitError
    from telethon.tl.types import DocumentAttributeVideo
except ImportError:  # pragma: no cover - fallback saat test tanpa telethon
    class FloodWaitError(Exception):
        def __init__(self, seconds: int = 1) -> None:
            self.seconds = seconds
            super().__init__(f"FloodWait {seconds}s")

    class DocumentAttributeVideo:
        def __init__(
            self,
            duration: int = 0,
            w: int = 0,
            h: int = 0,
            supports_streaming: bool = False,
        ) -> None:
            self.duration = duration
            self.w = w
            self.h = h
            self.supports_streaming = supports_streaming


logger = logging.getLogger("userbot.uploader")


async def _send_single_file(
    client: Any,
    chat_id: int,
    file_path: Path,
    *,
    reply_to: int | None,
    caption: str | None,
    reporter: ProgressReporter | None,
    cancel_event: asyncio.Event | None,
) -> Any:
    is_split_part = ".part" in file_path.suffix or file_path.name.endswith(".part")
    attributes: list[Any] | None = None
    force_document = True

    if not is_split_part and is_video_file(file_path):
        meta = await probe_video(file_path)
        if meta is not None:
            attributes = [
                DocumentAttributeVideo(
                    duration=meta.duration,
                    w=meta.width,
                    h=meta.height,
                    supports_streaming=True,
                )
            ]
            force_document = False

    started_at = time.monotonic()

    def _progress_cb(sent: int, total: int) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("Upload dibatalkan oleh pengguna.")
        if reporter is None:
            return
        elapsed = max(0.1, time.monotonic() - started_at)
        speed = sent / elapsed
        eta = ((total - sent) / speed) if speed > 0 and total >= sent else None
        snap = ProgressSnapshot(
            stage="upload",
            filename=file_path.name,
            downloaded=sent,
            total=total,
            speed=speed,
            eta=eta,
        )
        asyncio.create_task(reporter.update(snap))

    if reporter is not None:
        size = file_path.stat().st_size if file_path.is_file() else 0
        await reporter.update(
            ProgressSnapshot(stage="upload", filename=file_path.name, downloaded=0, total=size),
            force=True,
        )

    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("Upload dibatalkan oleh pengguna.")
        try:
            return await client.send_file(
                chat_id,
                file=str(file_path),
                reply_to=reply_to,
                caption=caption,
                attributes=attributes,
                force_document=force_document,
                supports_streaming=not force_document,
                progress_callback=_progress_cb,
            )
        except FloodWaitError as exc:
            wait_sec = max(1, int(getattr(exc, "seconds", 1))) + 1
            logger.warning("FloodWait saat upload, menunggu %d detik.", wait_sec)
            await asyncio.sleep(wait_sec)


async def upload_files(
    client: Any,
    chat_id: int,
    paths: Sequence[Path],
    *,
    reply_to: int | None = None,
    reporter: ProgressReporter | None = None,
    auto_delete: bool = True,
    cancel_event: asyncio.Event | None = None,
) -> int:
    """Upload satu atau beberapa file ke chat Telegram; hapus file jika auto_delete=True."""
    total_parts = len(paths)
    uploaded = 0
    for idx, file_path in enumerate(paths, start=1):
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError("Upload dibatalkan oleh pengguna.")
        caption = (
            f"`{file_path.name}` (bagian {idx}/{total_parts})"
            if total_parts > 1
            else f"`{file_path.name}`"
        )
        await _send_single_file(
            client,
            chat_id,
            file_path,
            reply_to=reply_to,
            caption=caption,
            reporter=reporter,
            cancel_event=cancel_event,
        )
        uploaded += 1
        if auto_delete:
            try:
                file_path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Gagal menghapus file %s: %s", file_path, exc)
    return uploaded
