"""Background loop for recurring messages, captcha expiry, RSS, backups, and guards."""

from __future__ import annotations

import asyncio
import logging
import time

logger = logging.getLogger("userbot.background")
TICK_SECONDS = 15.0
OPS_INTERVAL = 30.0
RSS_INTERVAL = 900.0


async def background_loop(ctx: object) -> None:
    """Run periodic jobs until cancelled."""
    last_ops = 0.0
    last_rss = time.monotonic()
    while True:
        from .captcha import run_captcha_expiry
        from .extras import deliver_due_recurring

        try:
            await deliver_due_recurring(ctx)
        except Exception:
            logger.exception("Recurring message check failed.")
        try:
            await run_captcha_expiry(ctx)
        except Exception:
            logger.exception("Captcha expiry check failed.")
        now = time.monotonic()
        if now - last_ops >= OPS_INTERVAL:
            last_ops = now
            try:
                from .maintenance import ops_tick

                await ops_tick(ctx)
            except Exception:
                logger.exception("Operations check failed.")
        if now - last_rss >= RSS_INTERVAL:
            last_rss = now
            try:
                from .rss import poll_rss_feeds

                await poll_rss_feeds(ctx)
            except Exception:
                logger.exception("RSS check failed.")
        await asyncio.sleep(TICK_SECONDS)


async def start_background_tasks(ctx: object) -> int:
    """Resume saved reminders and start the background loop. Returns resumed reminders."""
    from .extras import resume_reminders

    resumed = 0
    try:
        resumed = await resume_reminders(ctx)
    except Exception:
        logger.exception("Could not resume saved reminders.")
    task = asyncio.create_task(background_loop(ctx))
    tasks = getattr(ctx, "background_tasks", None)
    if tasks is not None:
        tasks.append(task)
    return resumed
