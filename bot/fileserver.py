"""Local aiohttp file server with per-file tokens, expiration, and HTTP Range support."""

from __future__ import annotations

import asyncio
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
except ImportError:  # pragma: no cover - fallback for tests without aiohttp
    web = None

logger = logging.getLogger("userbot.fileserver")

STREAM_CHUNK_BYTES = 256 * 1024  # 256 KB to limit memory use
LINK_CLEANUP_SECONDS = 30.0


@dataclass(frozen=True)
class LinkEntry:
    """An active link token for a file in DOWNLOAD_DIR."""

    token: str
    filename: str
    file_path: Path
    expires_at: float
    max_downloads: int | None = None
    downloads: int = 0


def parse_range_header(range_header: str, file_size: int) -> tuple[int, int] | None:
    """Parse an HTTP Range header into inclusive (start, end) byte offsets.

    Return None when the range is invalid or starts outside the file.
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
    """Check that the resolved candidate path stays within base_dir."""
    try:
        resolved_base = base_dir.resolve(strict=True)
        resolved_candidate = candidate.resolve(strict=True)
        resolved_candidate.relative_to(resolved_base)
        return resolved_candidate.is_file()
    except (OSError, ValueError):
        return False


class LinkStore:
    """SQLite storage for direct link tokens and their expiration times."""

    def __init__(
        self, db_path: Path, download_dir: Path, *, auto_delete_files: bool = True,
    ) -> None:
        self.db_path = db_path
        self.download_dir = download_dir
        self.auto_delete_files = auto_delete_files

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
        """Create the file_links table if needed."""
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS file_links (
                    token TEXT PRIMARY KEY,
                    filename TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    created_at REAL NOT NULL,
                    max_downloads INTEGER,
                    download_count INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(file_links)").fetchall()}
            if "max_downloads" not in cols:
                conn.execute("ALTER TABLE file_links ADD COLUMN max_downloads INTEGER")
            if "download_count" not in cols:
                conn.execute(
                    "ALTER TABLE file_links ADD COLUMN download_count INTEGER NOT NULL DEFAULT 0"
                )

    def purge_expired(self) -> int:
        """Delete expired link rows without touching files."""
        self.init_db()
        now = time.time()
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM file_links WHERE expires_at <= ?", (now,))
            return cur.rowcount

    def cleanup_expired(self) -> tuple[int, list[Path]]:
        """Delete expired or used-up links and files whose last link ended."""
        self.init_db()
        now = time.time()
        deleted_files: list[Path] = []
        condition = (
            "expires_at <= ? OR (max_downloads IS NOT NULL AND download_count >= max_downloads)"
        )
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT DISTINCT file_path FROM file_links WHERE {condition}", (now,)
            ).fetchall()
            expired_paths = [Path(row["file_path"]) for row in rows]
            cur = conn.execute(f"DELETE FROM file_links WHERE {condition}", (now,))
            removed = max(0, cur.rowcount)
            for path in expired_paths:
                remaining = conn.execute(
                    "SELECT 1 FROM file_links WHERE file_path = ? LIMIT 1", (str(path),)
                ).fetchone()
                if not self.auto_delete_files or remaining is not None:
                    continue
                if not is_path_within_dir(path, self.download_dir):
                    continue
                try:
                    path.unlink(missing_ok=True)
                    deleted_files.append(path)
                except OSError:
                    logger.warning("Could not delete the file for an expired link (%s).", path.name)
        return removed, deleted_files

    def create_link(
        self, file_path: Path, ttl_hours: float, *, max_downloads: int | None = None,
    ) -> LinkEntry:
        """Create a random token for a valid file in DOWNLOAD_DIR."""
        if not is_path_within_dir(file_path, self.download_dir):
            raise ValueError("Choose an existing file inside DOWNLOAD_DIR.")
        if max_downloads is not None:
            if isinstance(max_downloads, bool) or not isinstance(max_downloads, int) or max_downloads < 1:
                raise ValueError("Set --max to a whole number of downloads (1 or more).")

        self.init_db()
        resolved = file_path.resolve(strict=True)
        token = secrets.token_urlsafe(18)
        now = time.time()
        expires_at = now + (ttl_hours * 3600.0)

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO file_links (
                    token, filename, file_path, expires_at, created_at, max_downloads, download_count
                )
                VALUES (?, ?, ?, ?, ?, ?, 0)
                """,
                (token, resolved.name, str(resolved), expires_at, now, max_downloads),
            )
        return LinkEntry(
            token=token,
            filename=resolved.name,
            file_path=resolved,
            expires_at=expires_at,
            max_downloads=max_downloads,
            downloads=0,
        )

    def list_active(self, *, limit: int, offset: int = 0) -> list[LinkEntry]:
        """Get one page of unexpired links, newest first."""
        self.init_db()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT token, filename, file_path, expires_at, max_downloads, download_count
                FROM file_links
                WHERE expires_at > ?
                AND (max_downloads IS NULL OR download_count < max_downloads)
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
                max_downloads=row["max_downloads"],
                downloads=int(row["download_count"] or 0),
            )
            for row in rows
        ]

    def revoke(self, token: str) -> bool:
        """Revoke an active link by its full token."""
        self.init_db()
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM file_links WHERE token = ? AND expires_at > ?",
                (token, time.time()),
            )
            return cur.rowcount == 1

    def resolve_request(self, token: str, requested_filename: str, *, consume: bool = False) -> Path | None:
        """Validate the token, expiration time, download limit, filename, and path."""
        if not token or not requested_filename:
            return None

        decoded_name = unquote(requested_filename)
        if "/" in decoded_name or "\\" in decoded_name or ".." in decoded_name:
            return None

        self.init_db()
        now = time.time()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT filename, file_path, expires_at, max_downloads, download_count "
                "FROM file_links WHERE token = ?",
                (token,),
            ).fetchone()
            if row is None:
                return None
            if float(row["expires_at"]) <= now:
                return None
            max_downloads = row["max_downloads"]
            if max_downloads is not None and int(row["download_count"] or 0) >= int(max_downloads):
                return None

        if decoded_name != row["filename"]:
            return None

        target = Path(row["file_path"])
        if not is_path_within_dir(target, self.download_dir):
            return None
        resolved = target.resolve(strict=True)
        if consume:
            with self._connect() as conn:
                conn.execute(
                    "UPDATE file_links SET download_count = download_count + 1 WHERE token = ?",
                    (token,),
                )
        return resolved


class FileServer:
    """Local aiohttp server that serves downloaded files on loopback."""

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
        self.on_download: Any = None
        self._runner: Any = None
        self._site: Any = None
        self._cleanup_task: asyncio.Task[None] | None = None

    def build_url(self, entry: LinkEntry) -> str:
        """Build a public URL or use a local URL when PUBLIC_BASE_URL is blank."""
        base = self.public_base_url or f"http://127.0.0.1:{self.port}"
        return f"{base}/{entry.token}/{quote(entry.filename)}"

    async def start(self) -> None:
        """Start the HTTP server on 127.0.0.1 only."""
        if web is None:
            raise RuntimeError("aiohttp is required to start the file server.")
        self.store.init_db()
        self.store.cleanup_expired()

        app = web.Application()
        app.router.add_route("GET", "/{token}/{filename}", self._handle_file)
        app.router.add_route("HEAD", "/{token}/{filename}", self._handle_file)

        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, host="127.0.0.1", port=self.port)
        await self._site.start()
        self._cleanup_task = asyncio.create_task(self._cleanup_loop())
        logger.info("File server listening at http://127.0.0.1:%d", self.port)

    async def _cleanup_loop(self) -> None:
        while True:
            await asyncio.sleep(LINK_CLEANUP_SECONDS)
            try:
                self.store.cleanup_expired()
            except Exception as exc:
                logger.warning("Could not clean up expired links (%s).", type(exc).__name__)

    async def stop(self) -> None:
        """Stop the HTTP server."""
        if self._cleanup_task is not None:
            self._cleanup_task.cancel()
            await asyncio.gather(self._cleanup_task, return_exceptions=True)
            self._cleanup_task = None
        if self._runner is not None:
            await self._runner.cleanup()
        self._runner = None
        self._site = None

    async def _handle_file(self, request: Any) -> Any:
        token = request.match_info.get("token", "")
        filename = request.match_info.get("filename", "")
        file_path = self.store.resolve_request(token, filename, consume=request.method == "GET")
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
        await self._notify_download(request, token, file_path, file_size, status_code, range_header)
        return response

    async def _notify_download(
        self, request: Any, token: str, file_path: Path, file_size: int,
        status_code: int, range_header: str | None,
    ) -> None:
        callback = self.on_download
        if callback is None:
            return
        info = {
            "token": token,
            "filename": file_path.name,
            "size": file_size,
            "status": status_code,
            "remote": getattr(request, "remote", "") or "",
            "user_agent": (request.headers.get("User-Agent") or "")[:120],
            "range": range_header or "",
        }
        try:
            await callback(info)
        except Exception as exc:
            logger.debug("Could not report a link download (%s).", type(exc).__name__)
