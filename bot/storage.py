"""Storage utilities, RAM and battery information, and download folder management."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class StorageInfo:
    """Disk capacity information for a mount point."""

    path: Path
    total: int
    used: int
    free: int


@dataclass(frozen=True)
class RamInfo:
    """System RAM information and the bot process's RSS."""

    total_bytes: int | None
    available_bytes: int | None
    process_rss_bytes: int | None


def format_bytes(num_bytes: int | float, *, iec_units: bool = False) -> str:
    """Format a size in multiples of 1024 with optional IEC unit labels."""
    size = float(max(0, num_bytes))
    units = ("B", "KiB", "MiB", "GiB", "TiB") if iec_units else ("B", "KB", "MB", "GB", "TB")
    for unit in units:
        if size < 1024.0 or unit == units[-1]:
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.2f} {unit}"
        size /= 1024.0
    return f"{size:.2f} {units[-1]}"


def format_duration(seconds: float) -> str:
    """Format a duration as a short string such as 1h 5m 12s."""
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    if minutes or hours or days:
        parts.append(f"{minutes}m")
    parts.append(f"{secs}s")
    return " ".join(parts)


def _find_existing_path(path: Path) -> Path | None:
    current = path.expanduser()
    try:
        current = current.resolve(strict=False)
    except OSError:
        pass
    while not current.exists():
        parent = current.parent
        if parent == current:
            return None
        current = parent
    return current


def get_storage_info(path: Path) -> StorageInfo | None:
    """Get disk space for the target path or its nearest existing parent."""
    existing = _find_existing_path(path)
    if existing is None:
        return None
    try:
        usage = shutil.disk_usage(existing)
    except OSError:
        return None
    return StorageInfo(
        path=existing,
        total=usage.total,
        used=usage.used,
        free=usage.free,
    )


def check_min_free_space(path: Path, min_free_gb: float) -> tuple[bool, int]:
    """Check whether free space at the path meets min_free_gb."""
    info = get_storage_info(path)
    if info is None:
        return False, 0
    required_bytes = int(min_free_gb * (1024 ** 3))
    return info.free >= required_bytes, info.free


def get_entry_size(path: Path) -> int:
    """Get a file's size or the total size of a directory's contents."""
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    if path.is_dir():
        for item in path.rglob("*"):
            if item.is_file():
                try:
                    total += item.stat().st_size
                except OSError:
                    pass
    return total


def resolve_safe_download_path(download_dir: Path, raw_name: str, *, exact: bool = False) -> Path | None:
    """Ensure the resolved path stays inside download_dir, including after following symlinks."""
    cleaned = raw_name if exact else raw_name.strip().lstrip("/\\")
    if not cleaned:
        return None
    try:
        base = download_dir.resolve()
        candidate = (base / cleaned).resolve()
    except (OSError, RuntimeError, ValueError):
        return None

    if candidate == base:
        return None
    try:
        candidate.relative_to(base)
    except ValueError:
        return None
    return candidate


def list_downloads(
    download_dir: Path, *, query: str = "", sort_by: str = "name"
) -> tuple[list[tuple[str, int, bool]], StorageInfo | None]:
    """Find files and folders and sort by name, size, or modification time."""
    info = get_storage_info(download_dir)
    if not download_dir.is_dir():
        return [], info

    query = query.casefold()
    items = sorted(
        (
            item for item in download_dir.iterdir()
            if not item.name.endswith(".aria2") and query in item.name.casefold()
        ),
        key=lambda item: (item.name.lower(), item.name),
    )
    if sort_by == "date":
        def modified_at(item: Path) -> float:
            try:
                return item.stat().st_mtime
            except OSError:
                return float("-inf")

        items.sort(key=modified_at, reverse=True)

    entries = [(item.name, get_entry_size(item), item.is_dir()) for item in items]
    if sort_by == "size":
        entries.sort(key=lambda entry: entry[1], reverse=True)
    return entries, info


def delete_download(download_dir: Path, target: str, *, exact: bool = False) -> tuple[bool, str]:
    """Delete one file or folder from download_dir, or clear it with 'all'."""
    if not download_dir.is_dir():
        return False, f"Download folder `{download_dir}` was not found."

    arg = target if exact else target.strip()
    if not arg:
        return False, "Specify a filename or `all`."

    if not exact and arg.lower() == "all":
        count = 0
        for item in list(download_dir.iterdir()):
            try:
                if item.is_dir():
                    shutil.rmtree(item)
                else:
                    item.unlink()
                count += 1
            except OSError:
                pass
        return True, f"Deleted {count} items from `{download_dir}`."

    safe_path = resolve_safe_download_path(download_dir, arg, exact=exact)
    if safe_path is None or not safe_path.exists():
        return False, f"File `{arg}` was not found in the download folder."

    if safe_path.is_dir():
        shutil.rmtree(safe_path)
    else:
        safe_path.unlink()
    return True, f"Deleted `{safe_path.name}`."


def get_ram_info() -> RamInfo:
    """Read total and available system RAM and the current process's RSS."""
    total_bytes: int | None = None
    available_bytes: int | None = None
    rss_bytes: int | None = None

    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        values_kb: dict[str, int] = {}
        try:
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                if ":" not in line:
                    continue
                key, rest = line.split(":", 1)
                parts = rest.strip().split()
                if parts and parts[0].isdigit():
                    values_kb[key] = int(parts[0])
            if "MemTotal" in values_kb:
                total_bytes = values_kb["MemTotal"] * 1024
            if "MemAvailable" in values_kb:
                available_bytes = values_kb["MemAvailable"] * 1024
            elif "MemFree" in values_kb:
                available_bytes = values_kb["MemFree"] * 1024
        except OSError:
            pass

    proc_status = Path("/proc/self/status")
    if proc_status.is_file():
        try:
            for line in proc_status.read_text(encoding="utf-8").splitlines():
                if line.startswith("VmRSS:"):
                    parts = line.split(":", 1)[1].strip().split()
                    if parts and parts[0].isdigit():
                        rss_bytes = int(parts[0]) * 1024
                    break
        except OSError:
            pass

    if rss_bytes is None and sys.platform != "win32":
        try:
            import resource

            ru = resource.getrusage(resource.RUSAGE_SELF)
            rss_bytes = ru.ru_maxrss * 1024
        except Exception:
            pass

    return RamInfo(
        total_bytes=total_bytes,
        available_bytes=available_bytes,
        process_rss_bytes=rss_bytes,
    )


async def get_battery_info(timeout: float = 3.0) -> str | None:
    """Get the battery level from termux-battery-status when Termux:API is available."""
    binary = shutil.which("termux-battery-status")
    if not binary:
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            binary,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (OSError, asyncio.TimeoutError):
        return None
    if proc.returncode != 0 or not stdout:
        return None
    try:
        data = json.loads(stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return None
    percentage = data.get("percentage")
    status = data.get("status")
    temperature = data.get("temperature")
    if percentage is None:
        return None
    details: list[str] = []
    if status:
        details.append(str(status))
    if isinstance(temperature, (int, float)):
        details.append(f"{temperature:.1f}°C")
    if details:
        return f"{percentage}% ({', '.join(details)})"
    return f"{percentage}%"


def same_filesystem(info_a: StorageInfo | None, info_b: StorageInfo | None) -> bool:
    """Check whether two StorageInfo objects refer to the same device or mount point."""
    if info_a is None or info_b is None:
        return False
    try:
        return os.stat(info_a.path).st_dev == os.stat(info_b.path).st_dev
    except OSError:
        return info_a.total == info_b.total and info_a.free == info_b.free


def get_cpu_info() -> tuple[int, tuple[float, float, float] | None]:
    """Get the CPU core count and load averages (1m, 5m, 15m) when available."""
    cores = os.cpu_count() or 1
    load_avg: tuple[float, float, float] | None = None
    getloadavg = getattr(os, "getloadavg", None)
    if getloadavg is not None:
        try:
            load_avg = getloadavg()
        except OSError:
            load_avg = None
    if load_avg is None:
        loadavg_file = Path("/proc/loadavg")
        if loadavg_file.is_file():
            try:
                parts = loadavg_file.read_text(encoding="utf-8").split()
                if len(parts) >= 3:
                    load_avg = (float(parts[0]), float(parts[1]), float(parts[2]))
            except (OSError, ValueError):
                pass
    return cores, load_avg


def read_log_tail(data_dir: Path, lines: int = 20, max_chars: int = 3500) -> str:
    """Read the last lines of DATA_DIR/userbot.log within the message length limit."""
    log_path = data_dir / "userbot.log"
    if not log_path.is_file():
        return "The log file is unavailable."
    count = max(1, min(50, lines))
    try:
        all_lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return f"Could not read the log ({exc})."
    if not all_lines:
        return "The log is empty."
    tail = "\n".join(all_lines[-count:])
    if len(tail) > max_chars:
        tail = "...\n" + tail[-max_chars:]
    return tail
