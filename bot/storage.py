"""Utilitas penyimpanan, info sistem (storage, RAM, baterai), dan manajemen folder download."""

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
    """Informasi kapasitas disk pada suatu mount point."""

    path: Path
    total: int
    used: int
    free: int


@dataclass(frozen=True)
class RamInfo:
    """Informasi RAM sistem dan pemakaian RSS proses bot."""

    total_bytes: int | None
    available_bytes: int | None
    process_rss_bytes: int | None


def format_bytes(num_bytes: int | float) -> str:
    """Format ukuran byte ke satuan yang mudah dibaca."""
    size = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.2f} {unit}"
        size /= 1024.0
    return f"{size:.2f} TB"


def format_duration(seconds: float) -> str:
    """Format durasi detik menjadi string ringkas (mis. 1j 05m 12d)."""
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}h")
    if hours or days:
        parts.append(f"{hours}j")
    if minutes or hours or days:
        parts.append(f"{minutes}m")
    parts.append(f"{secs}d")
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
    """Ambil statistik ruang disk untuk path target (atau parent terdekat yang ada)."""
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
    """Periksa apakah ruang bebas di path >= min_free_gb."""
    info = get_storage_info(path)
    if info is None:
        return False, 0
    required_bytes = int(min_free_gb * (1024 ** 3))
    return info.free >= required_bytes, info.free


def get_entry_size(path: Path) -> int:
    """Hitung ukuran file atau total ukuran isi direktori."""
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


def resolve_safe_download_path(download_dir: Path, raw_name: str) -> Path | None:
    """Pastikan target path berada di dalam download_dir (anti path traversal & symlink escape)."""
    cleaned = raw_name.strip().lstrip("/\\")
    if not cleaned:
        return None
    try:
        base = download_dir.resolve()
        candidate = (base / cleaned).resolve()
    except OSError:
        return None

    if candidate == base:
        return None
    try:
        candidate.relative_to(base)
    except ValueError:
        return None
    return candidate


def list_downloads(download_dir: Path) -> tuple[list[tuple[str, int, bool]], StorageInfo | None]:
    """Daftar file/folder di download_dir beserta ukurannya."""
    info = get_storage_info(download_dir)
    if not download_dir.is_dir():
        return [], info
    entries: list[tuple[str, int, bool]] = []
    for item in sorted(download_dir.iterdir(), key=lambda p: p.name.lower()):
        if item.name.endswith(".aria2"):
            continue
        is_dir = item.is_dir()
        entries.append((item.name, get_entry_size(item), is_dir))
    return entries, info


def delete_download(download_dir: Path, target: str) -> tuple[bool, str]:
    """Hapus satu file/folder di download_dir atau semuanya ('all')."""
    if not download_dir.is_dir():
        return False, f"Folder download `{download_dir}` tidak ditemukan."

    arg = target.strip()
    if not arg:
        return False, "Sebutkan nama file atau `all`."

    if arg.lower() == "all":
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
        return True, f"Menghapus {count} item dari `{download_dir}`."

    safe_path = resolve_safe_download_path(download_dir, arg)
    if safe_path is None or not safe_path.exists():
        return False, f"File `{arg}` tidak ditemukan di folder download."

    if safe_path.is_dir():
        shutil.rmtree(safe_path)
    else:
        safe_path.unlink()
    return True, f"Terhapus: `{safe_path.name}`."


def get_ram_info() -> RamInfo:
    """Baca total/available RAM sistem dan RSS proses saat ini."""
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
    """Ambil level baterai lewat termux-battery-status jika Termux:API tersedia."""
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
    if percentage is None:
        return None
    if status:
        return f"{percentage}% ({status})"
    return f"{percentage}%"
