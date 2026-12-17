"""Progress messages with edits limited to once every five seconds."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any, Callable, Coroutine

from .storage import format_bytes, format_duration

PROGRESS_INTERVAL_SECONDS = 5.0
STAGE_ICONS = {
    "queued": "⏳",
    "download": "⬇️",
    "selecting": "📂",
    "processing": "⚙️",
    "upload": "⬆️",
    "checking download URL": "🔎",
    "fetching magnet metadata": "🧲",
    "preparing upload": "📦",
}


@dataclass
class ProgressSnapshot:
    """Latest progress for a task during download, processing, or upload."""

    stage: str
    filename: str
    downloaded: int = 0
    total: int = 0
    speed: float = 0.0
    eta: float | None = None

    @property
    def percent(self) -> float:
        if self.total <= 0:
            return 0.0
        return min(100.0, (self.downloaded / self.total) * 100.0)


def _render_bar(percent: float, width: int = 12) -> str:
    filled = max(0, min(width, int(round((percent / 100.0) * width))))
    return f"{'█' * filled}{'░' * (width - filled)}"


def format_progress_message(task_id: str, snap: ProgressSnapshot, *, batch: str | None = None) -> str:
    """Build a progress message for the task."""
    name = snap.filename or "Preparing..."
    if len(name) > 80:
        name = name[:77] + "..."

    pct = snap.percent
    downloaded = format_bytes(snap.downloaded, iec_units=True)
    total = format_bytes(snap.total, iec_units=True) if snap.total > 0 else "?"
    size_part = f"{downloaded} / {total}"
    speed_part = f"{format_bytes(snap.speed, iec_units=True)}/s" if snap.speed > 0 else "-"
    eta_part = format_duration(snap.eta) if snap.eta is not None and snap.eta >= 0 else "-"
    icon = STAGE_ICONS.get(snap.stage, "•")

    lines = [
        f"**Task `{task_id}`** — {icon} `{snap.stage}`",
        f"• File: `{name}`",
    ]
    if batch:
        lines.append(f"• Batch: `{batch}`")
    lines.extend([
        f"• Progress: `{_render_bar(pct)} {pct:.1f}%`",
        f"• Size: `{size_part}`",
        f"• Speed: `{speed_part}` | ETA: `{eta_part}`",
    ])
    return "\n".join(lines)


EditFunc = Callable[[Any, str], Coroutine[Any, Any, bool]]


class ProgressReporter:
    """Manage progress messages with a minimum interval between edits."""

    def __init__(
        self,
        task_id: str,
        target: Any,
        edit_fn: EditFunc,
        *,
        interval: float = PROGRESS_INTERVAL_SECONDS,
        on_snapshot: Callable[[ProgressSnapshot], None] | None = None,
        batch: str | None = None,
    ) -> None:
        self.task_id = task_id
        self.target = target
        self._edit_fn = edit_fn
        self.interval = interval
        self._on_snapshot = on_snapshot
        self.batch = batch
        self._last_edit_at = 0.0
        self._last_text = ""
        self._lock = asyncio.Lock()

    async def update(self, snap: ProgressSnapshot, *, force: bool = False) -> bool:
        """Update the snapshot and edit the message after the interval or when force=True."""
        if self._on_snapshot is not None:
            self._on_snapshot(snap)

        now = time.monotonic()
        if not force and (now - self._last_edit_at) < self.interval:
            return False

        text = format_progress_message(self.task_id, snap, batch=self.batch)
        async with self._lock:
            now = time.monotonic()
            if not force and (now - self._last_edit_at) < self.interval:
                return False
            if text == self._last_text:
                return False
            ok = await self._edit_fn(self.target, text)
            if ok:
                self._last_edit_at = time.monotonic()
                self._last_text = text
            return ok
