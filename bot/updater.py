"""Pull updates from git and restart the userbot from Telegram."""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger("userbot.updater")
PROJECT_ROOT = Path(__file__).resolve().parents[1]
COMMAND_TIMEOUT = 60.0
PULL_TIMEOUT = 120.0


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
    await safe_edit(event, "Update pulled and compile check passed. Restarting the userbot...")
    ctx.restart_requested = True
    if ctx.stop_event is not None:
        ctx.stop_event.set()
