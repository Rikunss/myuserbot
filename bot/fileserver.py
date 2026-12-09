"""File server HTTP lokal (aiohttp) dengan token per file, TTL, dan dukungan HTTP Range."""

from __future__ import annotations

import contextlib
import logging
import mimetypes
import secrets
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

try:
    from aiohttp import web
except ImportError:  # pragma: no cover - fallback saat test tanpa aiohttp
    web = None

logger = logging.getLogger("userbot.fileserver")

STREAM_CHUNK_BYTES = 256 * 1024  # 256 KB agar hemat RAM


@dataclass(frozen=True)
class LinkEntry:
    """Data token link aktif untuk satu file di DOWNLOAD_DIR."""

    token: str
    filename: str
    file_path: Path
    expires_at: float


def parse_range_header(range_header: str, file_size: int) -> tuple[int, int] | None:
    """Parse header HTTP Range: bytes=start-end menjadi (start, end) inklusif.

    Mengembalikan None jika format tidak valid atau di luar ukuran file.
    """
    if file_size <= 0 or not range_header:
        return None
    raw = range_header.strip()
    if not raw.lower().startswith("bytes="):
        return None
    spec = raw[6:].strip()
    if "," in spec or "-" not in spec:
        return None

    start_s, end_s = spec.split("-", 1)
    start_s = start_s.strip()
    end_s = end_s.strip()

    try:
        if start_s == "":
            # Suffix range: bytes=-N
            if not end_s:
                return None
            suffix_len = int(end_s)
            if suffix_len <= 0:
                return None
            start = max(0, file_size - suffix_len)
            end = file_size - 1
            return start, end

        start = int(start_s)
        if start < 0 or start >= file_size:
            return None

        if end_s == "":
            end = file_size - 1
        else:
            end = int(end_s)
            if end < start:
                return None
            end = min(end, file_size - 1)
        return start, end
    except ValueError:
        return None


def is_path_within_dir(candidate: Path, base_dir: Path) -> bool:
    """Pastikan candidate (termasuk target symlink) berada di dalam base_dir."""
    try:
        resolved_base = base_dir.resolve(strict=True)
        resolved_candidate = candidate.resolve(strict=True)
        resolved_candidate.relative_to(resolved_base)
        return resolved_candidate.is_file()
    except (OSError, ValueError):
        return False


class LinkStore:
    """Penyimpanan token direct link berbasis SQLite dengan TTL."""

    def __init__(self, db_path: Path, download_dir: Path) -> None:
        self.db_path = db_path
        self.download_dir = download_dir

    @contextlib.contextmanager
    def _connect(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def init_db(self) -> None:
        """Buat tabel file_links jika belum ada."""
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS file_links (
                    token TEXT PRIMARY KEY,
                    filename TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )

    def purge_expired(self) -> int:
        """Hapus link yang sudah melewati masa berlaku."""
        self.init_db()
        now = time.time()
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM file_links WHERE expires_at <= ?", (now,))
            return cur.rowcount

    def create_link(self, file_path: Path, ttl_hours: float) -> LinkEntry:
        """Buat token acak baru untuk file yang valid di dalam DOWNLOAD_DIR."""
        if not is_path_within_dir(file_path, self.download_dir):
            raise ValueError("File berada di luar DOWNLOAD_DIR atau bukan file valid.")

        self.init_db()
        self.purge_expired()
        resolved = file_path.resolve(strict=True)
        token = secrets.token_urlsafe(18)
        now = time.time()
        expires_at = now + (ttl_hours * 3600.0)

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO file_links (token, filename, file_path, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (token, resolved.name, str(resolved), expires_at, now),
            )
        return LinkEntry(
            token=token,
            filename=resolved.name,
            file_path=resolved,
            expires_at=expires_at,
        )

    def list_active(self, *, limit: int, offset: int = 0) -> list[LinkEntry]:
        """Ambil satu halaman link yang belum kedaluwarsa, dari yang terbaru."""
        self.init_db()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT token, filename, file_path, expires_at
                FROM file_links
                WHERE expires_at > ?
                ORDER BY created_at DESC, token ASC
                LIMIT ? OFFSET ?
                """,
                (time.time(), limit, offset),
            ).fetchall()
        return [
            LinkEntry(
                token=row["token"],
                filename=row["filename"],
                file_path=Path(row["file_path"]),
                expires_at=row["expires_at"],
            )
            for row in rows
        ]

    def revoke(self, token: str) -> bool:
        """Cabut link aktif berdasarkan token lengkapnya."""
        self.init_db()
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM file_links WHERE token = ? AND expires_at > ?",
                (token, time.time()),
            )
            return cur.rowcount == 1

    def resolve_request(self, token: str, requested_filename: str) -> Path | None:
        """Validasi token, TTL, kecocokan nama file, dan keamanan path."""
        if not token or not requested_filename:
            return None

        decoded_name = unquote(requested_filename)
        if "/" in decoded_name or "\\" in decoded_name or ".." in decoded_name:
            return None

        self.init_db()
        now = time.time()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT filename, file_path, expires_at FROM file_links WHERE token = ?",
                (token,),
            ).fetchone()
            if row is None:
                return None
            if float(row["expires_at"]) <= now:
                conn.execute("DELETE FROM file_links WHERE token = ?", (token,))
                return None

        if decoded_name != row["filename"]:
            return None

        target = Path(row["file_path"])
        if not is_path_within_dir(target, self.download_dir):
            return None
        return target.resolve(strict=True)


class FileServer:
    """Server aiohttp lokal (127.0.0.1) untuk menyajikan file hasil download."""

    def __init__(
        self,
        *,
        store: LinkStore,
        port: int,
        public_base_url: str,
        ttl_hours: float,
    ) -> None:
        self.store = store
        self.port = port
        self.public_base_url = public_base_url.rstrip("/")
        self.ttl_hours = ttl_hours
        self._runner: Any = None
        self._site: Any = None

    def build_url(self, entry: LinkEntry) -> str:
        """Bangun URL publik (atau fallback lokal bila PUBLIC_BASE_URL kosong)."""
        base = self.public_base_url or f"http://127.0.0.1:{self.port}"
        return f"{base}/{entry.token}/{quote(entry.filename)}"

    async def start(self) -> None:
        """Mulai server HTTP hanya pada 127.0.0.1."""
        if web is None:
            raise RuntimeError("aiohttp belum terpasang.")
        self.store.init_db()
        self.store.purge_expired()

        app = web.Application()
        app.router.add_route("GET", "/{token}/{filename}", self._handle_file)
        app.router.add_route("HEAD", "/{token}/{filename}", self._handle_file)

        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, host="127.0.0.1", port=self.port)
        await self._site.start()
        logger.info("File server berjalan di http://127.0.0.1:%d", self.port)

    async def stop(self) -> None:
        """Hentikan server HTTP."""
        if self._runner is not None:
            await self._runner.cleanup()
        self._runner = None
        self._site = None

    async def _handle_file(self, request: Any) -> Any:
        token = request.match_info.get("token", "")
        filename = request.match_info.get("filename", "")
        file_path = self.store.resolve_request(token, filename)
        if file_path is None:
            return web.Response(status=404, text="Not Found")

        file_size = file_path.stat().st_size
        content_type, _ = mimetypes.guess_type(file_path.name)
        mime = content_type or "application/octet-stream"

        range_header = request.headers.get("Range")
        start = 0
        end = max(0, file_size - 1)
        status_code = 200

        if range_header:
            parsed = parse_range_header(range_header, file_size)
            if parsed is None:
                return web.Response(
                    status=416,
                    headers={"Content-Range": f"bytes */{file_size}"},
                    text="Range Not Satisfiable",
                )
            start, end = parsed
            status_code = 206

        content_length = (end - start + 1) if file_size > 0 else 0
        headers = {
            "Accept-Ranges": "bytes",
            "Content-Type": mime,
            "Content-Length": str(content_length),
            "Content-Disposition": f'attachment; filename="{file_path.name}"',
            "Cache-Control": "no-store",
        }
        if status_code == 206:
            headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

        if request.method == "HEAD":
            return web.Response(status=status_code, headers=headers)

        response = web.StreamResponse(status=status_code, headers=headers)
        await response.prepare(request)

        if content_length == 0:
            await response.write_eof()
            return response

        remaining = content_length
        with file_path.open("rb") as fh:
            fh.seek(start)
            while remaining > 0:
                chunk = fh.read(min(STREAM_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                await response.write(chunk)
                remaining -= len(chunk)

        await response.write_eof()
        return response
