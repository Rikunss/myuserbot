"""Operations helpers: auto-backup, cleanup, storage guard, speed limit, night mode, and health."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .activity_log import log_activity
from .backup import build_backup_zip, encrypt_bytes
from .scheduling import parse_duration
from .settings import get_setting, set_setting
from .storage import (
    format_bytes,
    format_duration,
    get_battery_info,
    get_entry_size,
    get_ram_info,
    get_storage_info,
)

logger = logging.getLogger("userbot.maintenance")
AUTOCOMPRESS_KEY = "autocompress"
SPEED_LIMIT_KEY = "speed_limit"
NIGHT_ENABLED_KEY = "night_only"
NIGHT_WINDOW_KEY = "night_window"
NIGHT_DEFAULT_WINDOW = "23:00-06:00"
MIN_AUTOBACKUP_SECONDS = 60
MAX_AUTOBACKUP_SECONDS = 30 * 24 * 3600
MAX_AUTOBACKUP_KEEP = 20
AUTOBACKUP_INTERVAL_KEY = "autobackup_interval"
AUTOBACKUP_KEEP_KEY = "autobackup_keep"
AUTOBACKUP_NEXT_KEY = "autobackup_next_at"
AUTOBACKUP_MESSAGES_KEY = "autobackup_messages"
HEALTH_COOLDOWN = 3600.0
HEALTH_INTERVAL = 300.0
HEALTH_RAM_RATIO = 0.08
HEALTH_RAM_MIN_BYTES = 150 * 1024 * 1024
HEALTH_BATTERY_LEVEL = 15
RATE_PATTERN = re.compile(r"^(\d+(?:\.\d+)?)\s*([KMG])$", re.I)
WINDOW_PATTERN = re.compile(r"^(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})$")
BATTERY_PATTERN = re.compile(r"(\d{1,3})\s*%")


# --- Auto-compress setting ---------------------------------------------------

def is_autocompress_enabled(db_path: Path) -> bool:
    return get_setting(db_path, AUTOCOMPRESS_KEY) == "1"


# --- Speed limit -------------------------------------------------------------

def normalize_rate(raw: str) -> str:
    """Normalize a rate like 500K or 2M and validate its range."""
    match = RATE_PATTERN.fullmatch(raw.strip())
    if match is None:
        raise ValueError("Use a rate such as `500K` or `2M`.")
    number = float(match.group(1))
    unit = match.group(2).upper()
    multiplier = {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3}[unit]
    value = number * multiplier
    if value < 1024 or value > 200 * 1024 ** 2:
        raise ValueError("Keep the speed limit between 1K and 200M.")
    if value >= 1024 ** 2:
        return f"{max(1, int(round(value / 1024 ** 2)))}M"
    return f"{max(1, int(round(value / 1024)))}K"


def get_speed_limit(db_path: Path) -> str | None:
    value = get_setting(db_path, SPEED_LIMIT_KEY)
    return value or None


async def apply_aria2_rate(ctx: Any, rate: str | None) -> bool:
    mirror = getattr(ctx, "mirror", None)
    rpc_call = getattr(mirror, "rpc_call", None)
    if not callable(rpc_call):
        return False
    try:
        await asyncio.wait_for(
            rpc_call("aria2.changeGlobalOption", [{"max-overall-download-limit": rate or "0"}]),
            timeout=10,
        )
        return True
    except Exception as exc:
        logger.warning("Could not apply the aria2 speed limit (%s).", type(exc).__name__)
        return False


# --- Night mode --------------------------------------------------------------

def get_night_settings(db_path: Path) -> dict[str, Any]:
    window = get_setting(db_path, NIGHT_WINDOW_KEY, NIGHT_DEFAULT_WINDOW) or NIGHT_DEFAULT_WINDOW
    try:
        start, end = parse_window(window)
    except ValueError:
        start, end = "23:00", "06:00"
    return {
        "enabled": get_setting(db_path, NIGHT_ENABLED_KEY) == "1",
        "start": start,
        "end": end,
    }


def parse_window(raw: str) -> tuple[str, str]:
    match = WINDOW_PATTERN.fullmatch(raw.strip())
    if match is None:
        raise ValueError("Use a window like `23:00-06:00`.")
    start_h, start_m, end_h, end_m = (int(value) for value in match.groups())
    if not (0 <= start_h <= 23 and 0 <= start_m <= 59 and 0 <= end_h <= 23 and 0 <= end_m <= 59):
        raise ValueError("Use hours 00-23 and minutes 00-59.")
    if (start_h, start_m) == (end_h, end_m):
        raise ValueError("The start and end times must be different.")
    return f"{start_h:02d}:{start_m:02d}", f"{end_h:02d}:{end_m:02d}"


def _minutes(clock: str) -> int:
    hours, minutes = clock.split(":")
    return int(hours) * 60 + int(minutes)


def night_window_active(when: Any, start: str, end: str) -> bool:
    current = when.hour * 60 + when.minute
    start_m, end_m = _minutes(start), _minutes(end)
    if start_m <= end_m:
        return start_m <= current < end_m
    return current >= start_m or current < end_m


def _pause_queue_for_ops(ctx: Any, flag: str) -> None:
    """Pause the queue for a maintenance reason without claiming a manual pause."""
    setattr(ctx, flag, True)
    queue = getattr(ctx, "queue", None)
    if queue is None or queue.paused:
        return
    queue.pause()
    ctx.queue_pause_owned = True


def _resume_queue_if_unblocked(ctx: Any) -> bool:
    """Resume the queue only when no maintenance reason is active and the bot paused it."""
    if getattr(ctx, "night_paused", False) or getattr(ctx, "storage_paused", False):
        return False
    queue = getattr(ctx, "queue", None)
    if queue is None or not getattr(ctx, "queue_pause_owned", False):
        return False
    ctx.queue_pause_owned = False
    queue.resume()
    return True


async def apply_night_mode(ctx: Any, *, now: datetime | None = None) -> str:
    """Pause the queue outside the night window, and resume it inside the window."""
    settings = get_night_settings(ctx.config.db_path)
    if not settings["enabled"]:
        if getattr(ctx, "night_paused", False):
            ctx.night_paused = False
            _resume_queue_if_unblocked(ctx)
        return "off"
    current = now or datetime.now()
    active = night_window_active(current, settings["start"], settings["end"])
    if not active:
        first_pause = not getattr(ctx, "night_paused", False)
        _pause_queue_for_ops(ctx, "night_paused")
        if first_pause:
            await log_activity(
                ctx, action="Mode malam: antrean dijeda",
                detail=f"Jendela: `{settings['start']}-{settings['end']}`",
            )
        return "paused"
    if getattr(ctx, "night_paused", False):
        ctx.night_paused = False
        if _resume_queue_if_unblocked(ctx):
            await log_activity(
                ctx, action="Mode malam: antrean dilanjutkan",
                detail=f"Jendela: `{settings['start']}-{settings['end']}`",
            )
            return "resumed"
        if getattr(ctx, "storage_paused", False):
            return "paused"
    return "active"


# --- Auto-backup -------------------------------------------------------------

def _backup_messages(db_path: Path) -> list[int]:
    raw = get_setting(db_path, AUTOBACKUP_MESSAGES_KEY, "[]") or "[]"
    try:
        values = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return [int(value) for value in values if isinstance(value, int)]


def get_autobackup(db_path: Path) -> dict[str, Any] | None:
    interval = get_setting(db_path, AUTOBACKUP_INTERVAL_KEY)
    if not interval or not interval.isdigit() or int(interval) <= 0:
        return None
    keep_raw = get_setting(db_path, AUTOBACKUP_KEEP_KEY, "3") or "3"
    next_raw = get_setting(db_path, AUTOBACKUP_NEXT_KEY, "0") or "0"
    return {
        "interval": int(interval),
        "keep": max(1, min(MAX_AUTOBACKUP_KEEP, int(keep_raw) if keep_raw.isdigit() else 3)),
        "next_at": float(next_raw) if re.fullmatch(r"\d+(?:\.\d+)?", next_raw) else 0.0,
        "messages": _backup_messages(db_path),
    }


async def run_autobackup(ctx: Any) -> bool:
    """Create and send one encrypted backup to Saved Messages, then prune old ones."""
    passphrase = getattr(ctx.config, "backup_passphrase", "") or ""
    if len(passphrase) < 4:
        logger.warning("Auto-backup needs BACKUP_PASSPHRASE in .env (at least 4 characters).")
        return False
    client = getattr(ctx, "client", None)
    send_file = getattr(client, "send_file", None)
    if not callable(send_file):
        return False
    path: Path | None = None
    try:
        archive = await asyncio.to_thread(build_backup_zip, ctx.config)
        encrypted = await encrypt_bytes(archive, passphrase)
        temp_dir = ctx.config.temp_dir
        temp_dir.mkdir(parents=True, exist_ok=True)
        path = temp_dir / f"userbot-autobackup-{int(time.time())}.bin"
        path.write_bytes(encrypted)
        caption = f"Userbot automatic encrypted backup ({format_bytes(len(encrypted))}). Keep the passphrase safe."
        sent = await asyncio.wait_for(
            send_file(ctx.self_id, str(path), caption=caption, force_document=True), timeout=180,
        )
    except Exception as exc:
        logger.warning("Auto-backup failed (%s).", type(exc).__name__)
        return False
    finally:
        if path is not None:
            path.unlink(missing_ok=True)
    db_path = ctx.config.db_path
    settings = get_autobackup(db_path)
    if settings is None:
        return True
    interval, keep = settings["interval"], settings["keep"]
    messages = list(settings["messages"])
    message_id = getattr(sent, "id", None)
    if isinstance(message_id, int):
        messages.append(message_id)
    old_ids = messages[:-keep] if len(messages) > keep else []
    kept_ids = messages[-keep:]
    delete = getattr(client, "delete_messages", None)
    if old_ids and callable(delete):
        try:
            await asyncio.wait_for(delete(ctx.self_id, old_ids), timeout=30)
        except Exception as exc:
            logger.warning("Could not prune old auto-backups (%s).", type(exc).__name__)
            kept_ids = messages
    set_setting(db_path, AUTOBACKUP_NEXT_KEY, str(time.time() + interval))
    set_setting(db_path, AUTOBACKUP_MESSAGES_KEY, json.dumps(kept_ids))
    await log_activity(
        ctx, action="Auto-backup terkirim",
        detail=f"Interval: `{format_duration(interval)}` · Simpan: `{keep}` · Dihapus: `{len(old_ids)}`",
    )
    return True


async def autobackup_tick(ctx: Any, *, now: float | None = None) -> bool:
    """Run auto-backup when it is due."""
    settings = get_autobackup(ctx.config.db_path)
    if settings is None:
        return False
    current = time.time() if now is None else now
    if current < settings["next_at"]:
        return False
    ok = await run_autobackup(ctx)
    if not ok:
        set_setting(ctx.config.db_path, AUTOBACKUP_NEXT_KEY, str(current + settings["interval"]))
    return ok


# --- Storage & cleanup -------------------------------------------------------

def _dir_stats(path: Path) -> tuple[int, int]:
    if not path.is_dir():
        return 0, 0
    count = 0
    total = 0
    try:
        for child in path.iterdir():
            count += 1
            total += get_entry_size(child)
    except OSError:
        pass
    return count, total


def format_storage_report(ctx: Any) -> str:
    download = ctx.config.download_dir
    info = get_storage_info(download)
    count, total = _dir_stats(download)
    temp_count, temp_total = _dir_stats(ctx.config.temp_dir)
    db_path = ctx.config.db_path
    db_size = db_path.stat().st_size if db_path.is_file() else 0
    log_path = ctx.config.data_dir / "userbot.log"
    log_size = log_path.stat().st_size if log_path.is_file() else 0
    lines = [
        "**Storage**",
        f"• Download folder `{download}`: `{count}` items, `{format_bytes(total)}`",
    ]
    if info is not None:
        lines.append(
            f"• Free space: `{format_bytes(info.free)}` of `{format_bytes(info.total)}` "
            f"(minimum `{ctx.config.min_free_gb:g} GB`)"
        )
    else:
        lines.append("• Free space: unavailable")
    lines.append(f"• Temp folder: `{temp_count}` items, `{format_bytes(temp_total)}`")
    lines.append(f"• State DB: `{format_bytes(db_size)}` · Log: `{format_bytes(log_size)}`")
    queue = getattr(ctx, "queue", None)
    if queue is not None:
        active = len(queue.get_active_tasks())
        state = "paused" if queue.paused else "running"
        lines.append(f"• Queue: `{state}` · Active tasks: `{active}`")
    if getattr(ctx, "storage_paused", False):
        lines.append("• Storage guard: paused because free space is low.")
    return "\n".join(lines)


def clean_temp(ctx: Any, *, days: float = 1.0, dry_run: bool = False, now: float | None = None) -> tuple[int, int]:
    """Delete old entries in the temp folder while keeping active task folders."""
    temp_root = ctx.config.temp_dir
    if not temp_root.is_dir():
        return 0, 0
    current = time.time() if now is None else now
    cutoff = current - max(0.0, days) * 86400
    protected: list[Path] = []
    queue = getattr(ctx, "queue", None)
    if queue is not None:
        try:
            for task in queue.get_active_tasks():
                temp_dir = getattr(task, "temp_dir", None)
                if temp_dir is not None:
                    protected.append(Path(temp_dir).resolve())
        except Exception:
            pass
    removed_count = 0
    removed_bytes = 0
    for child in list(temp_root.iterdir()):
        try:
            resolved = child.resolve()
            if any(resolved == item or item.is_relative_to(resolved) for item in protected):
                continue
            modified = child.stat().st_mtime
        except OSError:
            continue
        if modified > cutoff:
            continue
        size = get_entry_size(child)
        if not dry_run:
            try:
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
            except OSError:
                continue
        removed_count += 1
        removed_bytes += size
    return removed_count, removed_bytes


async def storage_guard_tick(ctx: Any) -> str:
    """Pause the queue when free space is below MIN_FREE_GB and resume after it recovers."""
    min_free_gb = float(ctx.config.min_free_gb)
    if min_free_gb <= 0:
        return "disabled"
    info = get_storage_info(ctx.config.download_dir)
    if info is None:
        return "unknown"
    required = int(min_free_gb * 1024 ** 3)
    queue = getattr(ctx, "queue", None)
    if info.free < required:
        first_pause = not getattr(ctx, "storage_paused", False)
        _pause_queue_for_ops(ctx, "storage_paused")
        if first_pause:
            await notify_owner(
                ctx,
                "**Storage guard** — free space is low: "
                f"`{format_bytes(info.free)}` left (minimum `{min_free_gb:g} GB`). "
                "The queue is paused.",
            )
            await log_activity(
                ctx, action="Storage guard: antrean dijeda",
                detail=f"Sisa: `{format_bytes(info.free)}` · Minimum: `{min_free_gb:g} GB`", status="sebagian",
            )
        return "paused"
    resume_at = required + max(100 * 1024 * 1024, required // 10)
    if getattr(ctx, "storage_paused", False) and info.free >= resume_at:
        ctx.storage_paused = False
        if _resume_queue_if_unblocked(ctx):
            await notify_owner(
                ctx,
                f"**Storage guard** — free space recovered: `{format_bytes(info.free)}`. The queue is running again.",
            )
            await log_activity(ctx, action="Storage guard: antrean dilanjutkan", detail=f"Sisa: `{format_bytes(info.free)}`")
        else:
            await notify_owner(
                ctx,
                f"**Storage guard** — free space recovered: `{format_bytes(info.free)}`. The queue stays paused.",
            )
            await log_activity(ctx, action="Storage guard: ruang pulih", detail=f"Sisa: `{format_bytes(info.free)}`")
        return "resumed"
    return "paused" if getattr(ctx, "storage_paused", False) else "ok"


# --- Health ------------------------------------------------------------------

def parse_battery(text: str | None) -> tuple[int | None, bool]:
    if not text:
        return None, False
    match = BATTERY_PATTERN.search(text)
    level = int(match.group(1)) if match else None
    lowered = text.lower()
    charging = (
        "charging" in lowered
        and "discharging" not in lowered
        and "not_charging" not in lowered
        and "not charging" not in lowered
    )
    return level, charging


async def format_health_report(ctx: Any) -> str:
    ram = get_ram_info()
    info = get_storage_info(ctx.config.download_dir)
    battery = await get_battery_info()
    lines = ["**Health**"]
    if ram.total_bytes and ram.available_bytes is not None:
        percent = ram.available_bytes / ram.total_bytes * 100
        lines.append(
            f"• RAM: `{format_bytes(ram.available_bytes)}` available of `{format_bytes(ram.total_bytes)}` "
            f"(`{percent:.1f}%`)"
        )
    else:
        lines.append("• RAM: unavailable")
    if info is not None:
        lines.append(f"• Disk free: `{format_bytes(info.free)}` of `{format_bytes(info.total)}` (minimum `{ctx.config.min_free_gb:g} GB`)")
    else:
        lines.append("• Disk free: unavailable")
    if battery:
        level, charging = parse_battery(battery)
        state = "charging" if charging else "not charging"
        lines.append(f"• Battery: `{battery}`" + (f" (`{level}%`, {state})" if level is not None else ""))
    else:
        lines.append("• Battery: Termux:API unavailable")
    queue = getattr(ctx, "queue", None)
    if queue is not None:
        lines.append(f"• Queue: `{'paused' if queue.paused else 'running'}`")
    if getattr(ctx, "health_alerts", None):
        lines.append(f"• Alerts sent: `{len(ctx.health_alerts)}`")
    return "\n".join(lines)


async def health_tick(ctx: Any, *, now: float | None = None) -> list[str]:
    """Send at most one alert per issue every HEALTH_COOLDOWN seconds."""
    current = time.time() if now is None else now
    alerts: list[str] = []

    ram = get_ram_info()
    if ram.total_bytes and ram.available_bytes is not None:
        ratio = ram.available_bytes / ram.total_bytes
        if ratio < HEALTH_RAM_RATIO or ram.available_bytes < HEALTH_RAM_MIN_BYTES:
            alerts.append(("ram", f"RAM is low: `{format_bytes(ram.available_bytes)}` available."))

    min_free_gb = float(ctx.config.min_free_gb)
    if min_free_gb > 0:
        info = get_storage_info(ctx.config.download_dir)
        if info is not None and info.free < int(min_free_gb * 1024 ** 3):
            alerts.append(("disk", f"Disk space is low: `{format_bytes(info.free)}` free."))

    battery = await get_battery_info()
    level, charging = parse_battery(battery)
    if level is not None and level <= HEALTH_BATTERY_LEVEL and not charging:
        alerts.append(("battery", f"Battery is low: `{level}%`."))

    sent_keys: list[str] = []
    fresh: list[str] = []
    for key, message in alerts:
        last = ctx.health_alerts.get(key)
        if last is None or current - float(last) >= HEALTH_COOLDOWN:
            ctx.health_alerts[key] = current
            sent_keys.append(key)
            fresh.append(f"• {message}")
    if fresh:
        await notify_owner(ctx, "**Health alert**\n" + "\n".join(fresh))
    return sent_keys


async def notify_owner(ctx: Any, text: str) -> bool:
    client = getattr(ctx, "client", None)
    send = getattr(client, "send_message", None)
    if not callable(send):
        return False
    targets = []
    log_chat = getattr(ctx, "log_chat_id", None)
    if isinstance(log_chat, int):
        targets.append(log_chat)
    if ctx.owner_id not in targets:
        targets.append(ctx.owner_id)
    for target in targets:
        try:
            await asyncio.wait_for(send(target, text, link_preview=False), timeout=10)
            return True
        except Exception as exc:
            logger.warning("Could not send a notification to %s (%s).", target, type(exc).__name__)
    return False


async def ops_tick(ctx: Any) -> None:
    """Periodic operations called by the background loop."""
    try:
        await apply_night_mode(ctx)
    except Exception:
        logger.exception("Night mode check failed.")
    try:
        await autobackup_tick(ctx)
    except Exception:
        logger.exception("Auto-backup check failed.")
    try:
        await storage_guard_tick(ctx)
    except Exception:
        logger.exception("Storage guard check failed.")
    current = time.time()
    if current - float(getattr(ctx, "last_health_check", 0.0)) >= HEALTH_INTERVAL:
        ctx.last_health_check = current
        try:
            await health_tick(ctx, now=current)
        except Exception:
            logger.exception("Health check failed.")


# --- Commands ----------------------------------------------------------------

async def _handle_storage(event: Any, ctx: Any) -> None:
    from .handlers import safe_edit

    await safe_edit(event, format_storage_report(ctx))


async def _handle_clean(event: Any, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    tokens = args.split()
    days = 1.0
    dry_run = False
    index = 0
    while index < len(tokens):
        token = tokens[index].lower()
        if token == "--dry-run":
            dry_run = True
        elif token == "--days" and index + 1 < len(tokens):
            value = tokens[index + 1]
            try:
                days = float(value)
            except ValueError:
                await safe_edit(event, f"Use `{prefix}clean [--days N] [--dry-run]`.")
                return
            if not 0 <= days <= 365:
                await safe_edit(event, "Choose days from 0 to 365.")
                return
            index += 2
            continue
        else:
            await safe_edit(event, f"Use `{prefix}clean [--days N] [--dry-run]`.")
            return
        index += 1
    count, size = clean_temp(ctx, days=days, dry_run=dry_run)
    if dry_run:
        await safe_edit(
            event,
            f"Clean would remove `{count}` item(s) (`{format_bytes(size)}`) from `{ctx.config.temp_dir}`. "
            "Active task folders and DOWNLOAD_DIR files are kept.",
        )
    else:
        await safe_edit(
            event,
            f"Removed `{count}` item(s) (`{format_bytes(size)}`) from `{ctx.config.temp_dir}`. "
            "Active task folders and DOWNLOAD_DIR files are kept.",
        )
        if count:
            await log_activity(ctx, action="Clean temp selesai", detail=f"Item: `{count}` · Ukuran: `{format_bytes(size)}`")


async def _handle_autobackup(event: Any, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    db_path = ctx.config.db_path
    raw = args.strip()
    tokens = raw.split()
    action = tokens[0].lower() if tokens else "status"
    usage = f"Use `{prefix}autobackup <interval> [keep N]`, `{prefix}autobackup off`, or `{prefix}autobackup status`."
    if not tokens or action == "status":
        settings = get_autobackup(db_path)
        passphrase_ok = len(getattr(ctx.config, "backup_passphrase", "") or "") >= 4
        if settings is None:
            await safe_edit(
                event,
                "Auto-backup is `off`.\n"
                f"BACKUP_PASSPHRASE in .env: `{'set' if passphrase_ok else 'missing'}`.",
            )
            return
        due = settings["next_at"] - time.time()
        await safe_edit(
            event,
            "**Auto-backup**\n"
            f"• Status: `on`\n• Every: `{format_duration(settings['interval'])}`\n"
            f"• Keep: `{settings['keep']}`\n• Next: `{format_duration(max(0, due))}`\n"
            f"• BACKUP_PASSPHRASE: `{'set' if passphrase_ok else 'missing'}`",
        )
        return
    if action == "off":
        for key in (AUTOBACKUP_INTERVAL_KEY, AUTOBACKUP_KEEP_KEY, AUTOBACKUP_NEXT_KEY, AUTOBACKUP_MESSAGES_KEY):
            set_setting(db_path, key, None)
        await safe_edit(event, "Auto-backup is off.")
        return
    try:
        seconds = parse_duration(tokens[0])
    except ValueError:
        await safe_edit(event, usage)
        return
    if not MIN_AUTOBACKUP_SECONDS <= seconds <= MAX_AUTOBACKUP_SECONDS:
        await safe_edit(event, "Use an interval from 1 minute to 30 days.")
        return
    keep = 3
    rest = tokens[1:]
    if len(rest) == 2 and rest[0].lower() == "keep" and rest[1].isdigit():
        keep = int(rest[1])
    elif len(rest) == 1 and rest[0].isdigit():
        keep = int(rest[0])
    elif rest:
        await safe_edit(event, usage)
        return
    if not 1 <= keep <= MAX_AUTOBACKUP_KEEP:
        await safe_edit(event, f"Choose keep from 1 to {MAX_AUTOBACKUP_KEEP}.")
        return
    if len(getattr(ctx.config, "backup_passphrase", "") or "") < 4:
        await safe_edit(event, "Set `BACKUP_PASSPHRASE` in `.env` (at least 4 characters) first, then restart.")
        return
    set_setting(db_path, AUTOBACKUP_INTERVAL_KEY, str(seconds))
    set_setting(db_path, AUTOBACKUP_KEEP_KEY, str(keep))
    set_setting(db_path, AUTOBACKUP_NEXT_KEY, str(time.time() + seconds))
    await safe_edit(
        event,
        f"Auto-backup is on: every `{format_duration(seconds)}`, keep `{keep}` newest backup(s) in Saved Messages.",
    )
    await log_activity(
        ctx, action="Auto-backup diatur",
        detail=f"Interval: `{format_duration(seconds)}` · Simpan: `{keep}`",
    )


async def _handle_autocompress(event: Any, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    raw = args.strip().lower()
    db_path = ctx.config.db_path
    if raw in {"on", "off"}:
        set_setting(db_path, AUTOCOMPRESS_KEY, "1" if raw == "on" else None)
        await safe_edit(
            event,
            (
                f"Auto-compress is on. Video uploads larger than `{ctx.config.upload_limit_mb} MB` "
                "are compressed with ffmpeg before upload; if that fails, they are split."
                if raw == "on" else "Auto-compress is off."
            ),
        )
        return
    if not raw or raw == "status":
        enabled = is_autocompress_enabled(db_path)
        await safe_edit(
            event,
            f"Auto-compress is `{'on' if enabled else 'off'}`. Upload limit: `{ctx.config.upload_limit_mb} MB`. "
            "Only files that exceed the limit are compressed.",
        )
        return
    await safe_edit(event, f"Use `{prefix}autocompress on`, `off`, or `status`.")


async def _handle_speedlimit(event: Any, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    db_path = ctx.config.db_path
    raw = args.strip()
    lowered = raw.lower()
    if not lowered or lowered == "status":
        current = get_speed_limit(db_path)
        await safe_edit(
            event,
            f"Speed limit is `{current or 'off'}`. It applies to aria2 mirrors and yt-dlp downloads.",
        )
        return
    if lowered in {"off", "0", "none", "unlimited"}:
        set_setting(db_path, SPEED_LIMIT_KEY, None)
        applied = await apply_aria2_rate(ctx, None)
        await safe_edit(
            event,
            "Speed limit is off." + ("" if applied or ctx.mirror is None else " The aria2 setting could not be updated."),
        )
        return
    try:
        rate = normalize_rate(raw)
    except ValueError as exc:
        await safe_edit(event, f"{exc} Use `{prefix}speedlimit <rate|off>`.")
        return
    set_setting(db_path, SPEED_LIMIT_KEY, rate)
    applied = await apply_aria2_rate(ctx, rate)
    text = f"Speed limit set to `{rate}` per second for aria2 mirrors and yt-dlp downloads."
    if not applied and ctx.mirror is not None:
        text += " The aria2 setting could not be updated; it will apply after aria2 responds."
    await safe_edit(event, text)
    await log_activity(ctx, action="Batas kecepatan diatur", detail=f"Batas: `{rate}/s`")


async def _handle_nightonly(event: Any, args: str, ctx: Any) -> None:
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    db_path = ctx.config.db_path
    raw = args.strip()
    lowered = raw.lower()
    if not raw or lowered == "status":
        settings = get_night_settings(db_path)
        active = night_window_active(datetime.now(), settings["start"], settings["end"])
        await safe_edit(
            event,
            f"Night-only downloads are `{'on' if settings['enabled'] else 'off'}` "
            f"(`{settings['start']}-{settings['end']}`, currently `{'night' if active else 'day'}`). "
            f"Queue pause from this mode: `{'yes' if getattr(ctx, 'night_paused', False) else 'no'}`.",
        )
        return
    if lowered == "off":
        set_setting(db_path, NIGHT_ENABLED_KEY, None)
        resumed = False
        if getattr(ctx, "night_paused", False):
            ctx.night_paused = False
            resumed = _resume_queue_if_unblocked(ctx)
        await safe_edit(event, "Night-only downloads are off." + (" The queue is running again." if resumed else ""))
        return
    if lowered == "on":
        set_setting(db_path, NIGHT_ENABLED_KEY, "1")
        settings = get_night_settings(db_path)
        await safe_edit(
            event,
            f"Night-only downloads are on (`{settings['start']}-{settings['end']}`). "
            "The queue runs inside the window and pauses outside it.",
        )
        return
    try:
        start, end = parse_window(raw)
    except ValueError as exc:
        await safe_edit(event, f"{exc} Use `{prefix}nightonly on`, `off`, `<start>-<end>`, or `status`.")
        return
    set_setting(db_path, NIGHT_WINDOW_KEY, f"{start}-{end}")
    set_setting(db_path, NIGHT_ENABLED_KEY, "1")
    await safe_edit(event, f"Night-only downloads are on: `{start}-{end}`. The queue pauses outside this window.")
    await log_activity(ctx, action="Mode malam diatur", detail=f"Jendela: `{start}-{end}`")


async def _handle_health(event: Any, ctx: Any) -> None:
    from .handlers import safe_edit

    await safe_edit(event, await format_health_report(ctx))


async def handle_maintenance_command(event: Any, cmd: str, args: str, ctx: Any) -> None:
    """Route maintenance commands."""
    if cmd == "storage":
        await _handle_storage(event, ctx)
    elif cmd == "clean":
        await _handle_clean(event, args, ctx)
    elif cmd == "autobackup":
        await _handle_autobackup(event, args, ctx)
    elif cmd == "autocompress":
        await _handle_autocompress(event, args, ctx)
    elif cmd == "speedlimit":
        await _handle_speedlimit(event, args, ctx)
    elif cmd == "nightonly":
        await _handle_nightonly(event, args, ctx)
    elif cmd == "health":
        await _handle_health(event, ctx)
