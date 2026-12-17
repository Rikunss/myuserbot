"""Find duplicate files by SHA-256 with a small cache in the state database."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

HASH_CHUNK_BYTES = 1024 * 1024
IGNORED_SUFFIXES = (".aria2", ".part")


@dataclass(frozen=True)
class DuplicateGroup:
    """A set of files that have the same content."""

    sha256: str
    size: int
    files: list[Path]


def file_sha256(path: Path, *, chunk_size: int = HASH_CHUNK_BYTES) -> str:
    """Compute the SHA-256 digest of a file in small chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


class HashIndex:
    """Cache file hashes in SQLite and group equal files in DOWNLOAD_DIR."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path
        self._memory: dict[str, tuple[int, int, str]] = {}

    @contextlib.contextmanager
    def _connect(self):
        if self.db_path is None:
            yield None
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS file_hashes (
                        path TEXT PRIMARY KEY,
                        size INTEGER NOT NULL,
                        mtime_ns INTEGER NOT NULL,
                        sha256 TEXT NOT NULL
                    )
                    """
                )
                yield conn
        finally:
            conn.close()

    def _cached_hash(self, path: Path, size: int, mtime_ns: int) -> str:
        key = str(path)
        if self.db_path is None:
            entry = self._memory.get(key)
        else:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT size, mtime_ns, sha256 FROM file_hashes WHERE path = ?", (key,)
                ).fetchone()
            entry = (row["size"], row["mtime_ns"], row["sha256"]) if row is not None else None
        if entry is not None and entry[0] == size and entry[1] == mtime_ns:
            return entry[2]
        digest = file_sha256(path)
        if self.db_path is None:
            self._memory[key] = (size, mtime_ns, digest)
        else:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO file_hashes (path, size, mtime_ns, sha256)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(path) DO UPDATE SET
                        size = excluded.size,
                        mtime_ns = excluded.mtime_ns,
                        sha256 = excluded.sha256
                    """,
                    (key, size, mtime_ns, digest),
                )
        return digest

    def _hash_path(self, path: Path) -> str | None:
        try:
            stats = path.stat()
        except OSError:
            return None
        if not path.is_file():
            return None
        try:
            return self._cached_hash(path, stats.st_size, stats.st_mtime_ns)
        except OSError:
            return None

    def _files(self, download_dir: Path) -> list[Path]:
        try:
            root = download_dir.resolve(strict=True)
        except OSError:
            return []
        return sorted(
            (
                path for path in root.rglob("*")
                if path.is_file() and not path.name.endswith(IGNORED_SUFFIXES)
            ),
            key=lambda path: str(path).lower(),
        )

    def find_duplicates(self, download_dir: Path) -> list[DuplicateGroup]:
        """Return file groups with identical content and at least two copies."""
        files = self._files(download_dir)
        by_size: dict[int, list[Path]] = {}
        for path in files:
            try:
                size = path.stat().st_size
            except OSError:
                continue
            by_size.setdefault(size, []).append(path)
        groups: list[DuplicateGroup] = []
        for size, paths in by_size.items():
            if len(paths) < 2:
                continue
            by_hash: dict[str, list[Path]] = {}
            for path in paths:
                digest = self._hash_path(path)
                if digest is not None:
                    by_hash.setdefault(digest, []).append(path)
            for digest, matches in by_hash.items():
                if len(matches) > 1:
                    groups.append(DuplicateGroup(digest, size, sorted(matches, key=lambda p: str(p).lower())))
        groups.sort(key=lambda group: (group.size * (len(group.files) - 1), str(group.files[0])), reverse=True)
        return groups

    def find_duplicate(self, path: Path, download_dir: Path) -> Path | None:
        """Find an existing file in DOWNLOAD_DIR with the same content as path."""
        try:
            resolved = path.resolve(strict=True)
            size = resolved.stat().st_size
            digest = self._cached_hash(resolved, size, resolved.stat().st_mtime_ns)
        except OSError:
            return None
        for candidate in self._files(download_dir):
            try:
                if candidate.resolve() == resolved:
                    continue
                if candidate.stat().st_size != size:
                    continue
            except OSError:
                continue
            if self._hash_path(candidate) == digest:
                return candidate
        return None


def find_duplicates(download_dir: Path, db_path: Path | None = None) -> list[DuplicateGroup]:
    return HashIndex(db_path).find_duplicates(download_dir)


def find_duplicate_file(path: Path, download_dir: Path, db_path: Path | None = None) -> Path | None:
    return HashIndex(db_path).find_duplicate(path, download_dir)


def _clip(text: str, limit: int = 90) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


async def handle_dupes(event: Any, args: str, ctx: Any) -> None:
    """Show groups of files in DOWNLOAD_DIR that have the same content."""
    from .handlers import safe_edit
    from .storage import format_bytes

    download_dir = ctx.config.download_dir
    db_path = ctx.config.db_path
    try:
        groups = await asyncio.to_thread(find_duplicates, download_dir, db_path)
    except (OSError, sqlite3.Error):
        await safe_edit(event, "Could not scan the download folder for duplicates.")
        return
    if not groups:
        await safe_edit(event, "No duplicate files found.")
        return
    wasted = sum(group.size * (len(group.files) - 1) for group in groups)
    lines = [f"**Duplicate files** ({len(groups)} groups · `{format_bytes(wasted)}` wasted)"]
    try:
        root = download_dir.resolve()
    except OSError:
        root = download_dir
    max_groups = 6
    for group in groups[:max_groups]:
        lines.append(
            f"• `{group.sha256[:8]}` · `{format_bytes(group.size)}` × {len(group.files)} files"
        )
        for path in group.files[:4]:
            try:
                shown = str(path.relative_to(root))
            except ValueError:
                shown = path.name
            lines.append(f"  `{_clip(shown)}`")
        if len(group.files) > 4:
            lines.append(f"  …and {len(group.files) - 4} more")
    if len(groups) > max_groups:
        lines.append(f"…and {len(groups) - max_groups} more groups")
    lines.append("Delete extra copies with `.del <filename>`.")
    await safe_edit(event, "\n".join(lines))
