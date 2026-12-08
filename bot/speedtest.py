"""Tes kecepatan internet async via aiohttp (endpoint Cloudflare Speedtest)."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Awaitable, Callable

try:
    import aiohttp
except ImportError:  # pragma: no cover - fallback saat test tanpa aiohttp
    aiohttp = None

PING_URL = "https://speed.cloudflare.com/__down?bytes=0"
DOWNLOAD_URL = "https://speed.cloudflare.com/__down?bytes=10000000"  # 10 MB
UPLOAD_URL = "https://speed.cloudflare.com/__up"
UPLOAD_BYTES = 2_000_000  # 2 MB agar cepat & hemat kuota


@dataclass(frozen=True)
class SpeedtestResult:
    """Hasil pengukuran latensi, download, dan upload."""

    ping_ms: float
    download_mbps: float
    upload_mbps: float
    download_bytes: int
    upload_bytes: int


def bytes_per_sec_to_mbps(num_bytes: int, elapsed_sec: float) -> float:
    """Konversi byte per detik ke Megabit per detik (Mbps)."""
    if elapsed_sec <= 0:
        return 0.0
    return (num_bytes * 8.0) / (elapsed_sec * 1_000_000.0)


async def run_speedtest(
    on_stage: Callable[[str], Awaitable[None]] | None = None,
    *,
    timeout_sec: float = 20.0,
) -> SpeedtestResult:
    """Jalankan uji ping, download (10 MB), dan upload (2 MB) secara async."""
    if aiohttp is None:
        raise RuntimeError("aiohttp belum terpasang.")

    timeout = aiohttp.ClientTimeout(total=timeout_sec)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        if on_stage is not None:
            await on_stage("Mengukur latensi (ping)...")
        ping_samples: list[float] = []
        for _ in range(3):
            t0 = time.monotonic()
            async with session.get(PING_URL) as resp:
                await resp.read()
                if resp.status >= 400:
                    raise RuntimeError(f"Server speedtest membalas HTTP {resp.status}")
            ping_samples.append((time.monotonic() - t0) * 1000.0)
        ping_ms = sum(ping_samples) / len(ping_samples)

        if on_stage is not None:
            await on_stage("Menguji kecepatan download...")
        dl_bytes = 0
        dl_start = time.monotonic()
        async with session.get(DOWNLOAD_URL) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"Download test gagal (HTTP {resp.status})")
            async for chunk in resp.content.iter_chunked(65536):
                dl_bytes += len(chunk)
        dl_elapsed = max(0.001, time.monotonic() - dl_start)
        dl_mbps = bytes_per_sec_to_mbps(dl_bytes, dl_elapsed)

        if on_stage is not None:
            await on_stage("Menguji kecepatan upload...")
        payload = b"0" * UPLOAD_BYTES
        ul_start = time.monotonic()
        async with session.post(UPLOAD_URL, data=payload) as resp:
            await resp.read()
            if resp.status >= 400:
                raise RuntimeError(f"Upload test gagal (HTTP {resp.status})")
        ul_elapsed = max(0.001, time.monotonic() - ul_start)
        ul_mbps = bytes_per_sec_to_mbps(UPLOAD_BYTES, ul_elapsed)

    return SpeedtestResult(
        ping_ms=ping_ms,
        download_mbps=dl_mbps,
        upload_mbps=ul_mbps,
        download_bytes=dl_bytes,
        upload_bytes=UPLOAD_BYTES,
    )
