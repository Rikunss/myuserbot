"""Create encrypted state backups and apply pending restores on startup."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

logger = logging.getLogger("userbot.backup")
BACKUP_NAMES = {"state.db", "youtube-cookies.txt", "meta.json"}
MAX_BACKUP_BYTES = 100 * 1024 * 1024
MIN_PASSPHRASE_LENGTH = 4


class BackupError(ValueError):
    """Raised when a backup cannot be built, read, or restored."""


def build_backup_zip(config: Any) -> bytes:
    """Build a zip archive with a consistent state.db snapshot and YouTube cookies."""
    db_path = config.db_path
    if not db_path.is_file():
        raise BackupError("The state database is not available.")
    buffer = io.BytesIO()
    with tempfile.TemporaryDirectory() as temp:
        snapshot = Path(temp) / "state.db"
        source = sqlite3.connect(db_path)
        target = sqlite3.connect(snapshot)
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.write(snapshot, "state.db")
            cookies = config.managed_youtube_cookies_file
            if cookies.is_file():
                archive.write(cookies, "youtube-cookies.txt")
            archive.writestr("meta.json", json.dumps({
                "version": 1,
                "created_at": time.time(),
                "owner_id": getattr(config, "owner_id", None),
            }))
    return buffer.getvalue()


def parse_backup_zip(data: bytes) -> dict[str, bytes]:
    """Read and validate a backup archive."""
    if len(data) > MAX_BACKUP_BYTES:
        raise BackupError("The backup file is too large.")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise BackupError("The backup file is not a valid archive.") from None
    files: dict[str, bytes] = {}
    with archive:
        for info in archive.infolist():
            if info.filename not in BACKUP_NAMES:
                raise BackupError("The backup contains an unexpected file.")
            if info.file_size > MAX_BACKUP_BYTES:
                raise BackupError("The backup file is too large.")
            files[info.filename] = archive.read(info)
    state = files.get("state.db")
    if state is None:
        raise BackupError("The backup has no state database.")
    if not state.startswith(b"SQLite format 3\x00"):
        raise BackupError("The backup state database is not valid.")
    return files


def apply_pending_restore(config: Any) -> list[str]:
    """Replace files from a previous .restore after the bot restarts."""
    data_dir = config.data_dir
    applied: list[str] = []
    pending_db = data_dir / "state.db.restore"
    if pending_db.is_file():
        target = config.db_path
        target.parent.mkdir(parents=True, exist_ok=True)
        for suffix in ("-wal", "-shm", "-journal"):
            Path(f"{target}{suffix}").unlink(missing_ok=True)
        os.replace(pending_db, target)
        applied.append("state.db")
    pending_cookies = data_dir / "youtube-cookies.restore"
    if pending_cookies.is_file():
        target = config.managed_youtube_cookies_file
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(pending_cookies, target)
        applied.append("youtube-cookies.txt")
    return applied


async def _run_openssl(arguments: list[str], data: bytes, passphrase: str) -> bytes:
    openssl = shutil.which("openssl")
    if not openssl:
        raise BackupError("openssl is required on PATH to encrypt backups.")
    with tempfile.TemporaryDirectory() as temp:
        source = Path(temp) / "input"
        target = Path(temp) / "output"
        source.write_bytes(data)
        process = await asyncio.create_subprocess_exec(
            openssl, "enc", *arguments, "-pass", "stdin", "-in", str(source), "-out", str(target),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await process.communicate(passphrase.encode("utf-8") + b"\n")
        if process.returncode != 0:
            if "-d" in arguments:
                raise BackupError("Could not decrypt the backup. Check the passphrase.")
            raise BackupError("Could not encrypt the backup.")
        return target.read_bytes()


async def encrypt_bytes(data: bytes, passphrase: str) -> bytes:
    """Encrypt backup bytes with openssl AES-256-CBC and PBKDF2."""
    return await _run_openssl(["-aes-256-cbc", "-pbkdf2", "-salt"], data, passphrase)


async def decrypt_bytes(data: bytes, passphrase: str) -> bytes:
    """Decrypt backup bytes with openssl AES-256-CBC and PBKDF2."""
    return await _run_openssl(["-d", "-aes-256-cbc", "-pbkdf2"], data, passphrase)


def _in_saved_messages(event: Any, ctx: Any) -> bool:
    return (
        ctx.self_id is not None
        and getattr(event, "chat_id", None) == ctx.self_id
        and getattr(event, "sender_id", None) == ctx.self_id
    )


async def handle_backup(event: Any, args: str, ctx: Any) -> None:
    """Send an encrypted backup file to Saved Messages."""
    from .handlers import safe_edit
    from .storage import format_bytes

    prefix = ctx.config.cmd_prefix
    if not _in_saved_messages(event, ctx):
        await safe_edit(event, f"Run `{prefix}backup <passphrase>` in Saved Messages on the userbot account.")
        return
    passphrase = args.strip()
    if len(passphrase) < MIN_PASSPHRASE_LENGTH:
        await safe_edit(event, f"Use `{prefix}backup <passphrase>` with at least {MIN_PASSPHRASE_LENGTH} characters.")
        return
    if ctx.client is None:
        await safe_edit(event, "The Telegram client is unavailable.")
        return
    await safe_edit(event, "Creating the encrypted backup...")
    try:
        archive = await asyncio.to_thread(build_backup_zip, ctx.config)
        encrypted = await encrypt_bytes(archive, passphrase)
    except (BackupError, OSError, sqlite3.Error) as exc:
        await safe_edit(event, f"Could not create the backup (`{str(exc)[:200]}`).")
        return
    temp_dir = ctx.config.temp_dir
    temp_dir.mkdir(parents=True, exist_ok=True)
    path = temp_dir / f"userbot-backup-{int(time.time())}.bin"
    path.write_bytes(encrypted)
    caption = f"Userbot encrypted backup ({format_bytes(len(encrypted))}). Keep the passphrase safe."
    try:
        await ctx.client.send_file(ctx.self_id, str(path), caption=caption, force_document=True)
    except Exception as exc:
        logger.warning("Could not send the backup file (%s).", type(exc).__name__)
        await safe_edit(event, "Could not send the backup file to Saved Messages.")
        return
    finally:
        path.unlink(missing_ok=True)
    await safe_edit(
        event,
        f"Backup sent to Saved Messages ({format_bytes(len(encrypted))}). Keep the passphrase safe.",
    )


async def handle_restore(event: Any, args: str, ctx: Any) -> None:
    """Decode a replied encrypted backup and queue it for the next restart."""
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    if not _in_saved_messages(event, ctx):
        await safe_edit(event, f"Run `{prefix}restore <passphrase>` in Saved Messages on the userbot account.")
        return
    passphrase = args.strip()
    usage = f"Reply to an encrypted backup file with `{prefix}restore <passphrase>`."
    if len(passphrase) < MIN_PASSPHRASE_LENGTH:
        await safe_edit(event, f"Use a passphrase with at least {MIN_PASSPHRASE_LENGTH} characters.")
        return
    get_reply = getattr(event, "get_reply_message", None)
    reply = None
    if get_reply is not None:
        try:
            reply = await get_reply()
        except Exception:
            reply = None
    if reply is None or getattr(reply, "document", None) is None:
        await safe_edit(event, usage)
        return
    size = getattr(getattr(reply, "file", None), "size", None)
    if isinstance(size, int) and size > MAX_BACKUP_BYTES + 1024 * 1024:
        await safe_edit(event, "The backup file is too large.")
        return
    try:
        raw = await reply.download_media(file=bytes)
    except Exception:
        await safe_edit(event, "Could not download the backup file from Telegram.")
        return
    if not isinstance(raw, bytes) or not raw:
        await safe_edit(event, "Could not read the backup file.")
        return
    try:
        if len(raw) > MAX_BACKUP_BYTES + 1024 * 1024:
            raise BackupError("The backup file is too large.")
        decoded = await decrypt_bytes(raw, passphrase)
        files = await asyncio.to_thread(parse_backup_zip, decoded)
        data_dir = ctx.config.data_dir
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "state.db.restore").write_bytes(files["state.db"])
        cookies = files.get("youtube-cookies.txt")
        if cookies is not None:
            (data_dir / "youtube-cookies.restore").write_bytes(cookies)
    except (BackupError, OSError, sqlite3.Error) as exc:
        await safe_edit(event, f"Could not restore the backup (`{str(exc)[:200]}`).")
        return
    extra = " and YouTube cookies" if cookies is not None else ""
    await safe_edit(
        event,
        f"Backup decoded. The saved state database{extra} will replace the current files on the next restart. "
        f"Send `{prefix}restart` to apply it.",
    )
