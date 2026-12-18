"""Pull updates from git and restart the userbot from Telegram."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger("userbot.updater")
PROJECT_ROOT = Path(__file__).resolve().parents[1]
COMMAND_TIMEOUT = 60.0
PULL_TIMEOUT = 120.0
PENDING_UPDATE_KEY = "pending_update_notice"
SETTINGS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS bot_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
"""


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(db_path)


def save_pending_update(db_path: Path, chat_id: int, message_id: int) -> None:
    """Remember the .update message so the restarted bot can confirm the result."""
    payload = json.dumps({"chat_id": int(chat_id), "message_id": int(message_id)})
    conn = _connect(db_path)
    try:
        with conn:
            conn.execute(SETTINGS_TABLE_SQL)
            conn.execute(
                "INSERT INTO bot_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (PENDING_UPDATE_KEY, payload),
            )
    finally:
        conn.close()


def load_pending_update(db_path: Path) -> tuple[int, int] | None:
    """Return the saved update chat ID and message ID, if any."""
    try:
        conn = _connect(db_path)
        try:
            with conn:
                conn.execute(SETTINGS_TABLE_SQL)
                row = conn.execute(
                    "SELECT value FROM bot_settings WHERE key = ?", (PENDING_UPDATE_KEY,),
                ).fetchone()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return None
    if row is None:
        return None
    try:
        data = json.loads(row[0])
        return int(data["chat_id"]), int(data["message_id"])
    except (TypeError, ValueError, KeyError):
        return None


def clear_pending_update(db_path: Path) -> None:
    """Remove the saved update message notice."""
    try:
        conn = _connect(db_path)
        try:
            with conn:
                conn.execute(SETTINGS_TABLE_SQL)
                conn.execute("DELETE FROM bot_settings WHERE key = ?", (PENDING_UPDATE_KEY,))
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        logger.warning("Could not clear the pending update notice.", exc_info=True)


def _clip(text: str, limit: int = 700) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


async def run_command(*args: str, timeout: float = COMMAND_TIMEOUT) -> tuple[int, str]:
    """Run a local command and return its exit code and combined output."""
    try:
        process = await asyncio.create_subprocess_exec(
            *args,
            cwd=str(PROJECT_ROOT),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except FileNotFoundError:
        return 127, f"{args[0]} is not installed."
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        return 124, "The command timed out."
    output = stdout.decode("utf-8", errors="replace").strip() if stdout else ""
    return process.returncode or 0, output


async def git_status() -> tuple[bool, str]:
    """Return the current branch, commit, and last change."""
    code, branch = await run_command("git", "branch", "--show-current")
    if code != 0:
        return False, branch
    code, commit = await run_command("git", "rev-parse", "--short", "HEAD")
    if code != 0:
        return False, commit
    code, subject = await run_command("git", "log", "-1", "--format=%s")
    lines = [f"• Branch: `{branch or 'detached HEAD'}`", f"• Commit: `{commit}`"]
    if code == 0 and subject:
        lines.append(f"• Last change: `{_clip(subject, 100)}`")
    return True, "\n".join(lines)


async def git_pull() -> tuple[bool, str]:
    """Pull the current branch without merge commits."""
    code, output = await run_command("git", "pull", "--ff-only", timeout=PULL_TIMEOUT)
    return code == 0, output


async def check_compile() -> tuple[bool, str]:
    """Check that the bot and tests still compile after an update."""
    code, output = await run_command(sys.executable, "-m", "compileall", "-q", "bot", "tests")
    return code == 0, output


async def handle_update(event: Any, args: str, ctx: Any) -> None:
    """Show git status or pull updates and restart the bot."""
    from .handlers import safe_edit

    prefix = ctx.config.cmd_prefix
    if getattr(event, "chat_id", None) != ctx.owner_id:
        await safe_edit(event, f"Run `{prefix}update` in your private chat with the bot.")
        return
    action = args.strip().lower()
    if action == "status":
        ok, text = await git_status()
        if not ok:
            await safe_edit(event, f"Could not read the git status.\n`{_clip(text)}`")
            return
        await safe_edit(event, f"**Update status**\n{text}")
        return
    if action:
        await safe_edit(event, f"Use `{prefix}update` to pull updates or `{prefix}update status`.")
        return
    await safe_edit(event, "Pulling updates from git...")
    pulled, output = await git_pull()
    if not pulled:
        await safe_edit(event, f"Update failed.\n`{_clip(output) or 'git pull failed'}`")
        return
    if "already up to date" in output.lower():
        await safe_edit(event, "Already up to date.")
        return
    await safe_edit(event, "Checking that the updated code compiles...")
    compiled, errors = await check_compile()
    if not compiled:
        await safe_edit(
            event,
            f"Update pulled, but the compile check failed. Not restarting.\n`{_clip(errors) or 'compileall failed'}`",
        )
        return
    chat_id = getattr(event, "chat_id", None)
    message_id = getattr(event, "id", None)
    if chat_id is not None and message_id is not None:
        try:
            save_pending_update(ctx.config.db_path, chat_id, message_id)
        except (OSError, sqlite3.Error):
            logger.warning("Could not save the pending update notice.", exc_info=True)
    await safe_edit(event, "Update pulled and compile check passed. Restarting the userbot...")
    ctx.restart_requested = True
    if ctx.stop_event is not None:
        ctx.stop_event.set()


async def notify_update_finished(ctx: Any) -> bool:
    """Confirm in the original chat that the updated userbot restarted."""
    db_path = ctx.config.db_path
    pending = load_pending_update(db_path)
    if pending is None:
        return False
    clear_pending_update(db_path)
    chat_id, message_id = pending
    ok, status = await git_status()
    version = status if ok else "Could not read the current version."
    message = f"**Update done.** The userbot restarted on the latest version.\n{version}"
    client = getattr(ctx, "client", None)
    if client is None:
        return False
    try:
        await client.edit_message(chat_id, message_id, message)
        return True
    except Exception:
        logger.warning("Could not edit the update message; sending a new one.", exc_info=True)
    try:
        await client.send_message(chat_id, message)
        return True
    except Exception:
        logger.warning("Could not send the update confirmation message.", exc_info=True)
        return False
