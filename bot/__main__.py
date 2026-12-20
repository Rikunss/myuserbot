"""Main entry point for the Telegram Mirror Userbot."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import time
from pathlib import Path

from .activity_log import code_value, load_log_chat, log_activity
from .auth import resolve_owner_id
from .backup import apply_pending_restore
from .config import Config, ConfigError, ensure_not_root, resolve_aria2_secret, setup_logging
from .extras import handle_chat_action
from .fileserver import FileServer, LinkStore
from .handlers import AppContext, dispatch_message, resume_interrupted_tasks
from .inline_bot import start_inline_bot
from .mirror import Aria2Client
from .pm_permit import load_pm_enabled
from .queue import TaskQueue
from .storage import format_bytes
from .updater import notify_update_finished


async def run_bot() -> int:
    """Load the configuration, start Telethon and the task queue, and wait for shutdown."""
    try:
        ensure_not_root()
        config = Config.load()
    except ConfigError as exc:
        print(f"[ERROR] Invalid configuration. {exc}", file=sys.stderr)
        return 1

    aria2_secret = resolve_aria2_secret(config)
    logger = setup_logging(
        config.data_dir,
        level=config.log_level,
        secrets_to_redact=[
            config.api_hash, aria2_secret, config.magnet_menu_bot_token,
            config.backup_passphrase, config.telegram_proxy,
        ],
    )

    config.data_dir.mkdir(parents=True, exist_ok=True)
    config.temp_dir.mkdir(parents=True, exist_ok=True)
    try:
        config.download_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning(
            "Could not create DOWNLOAD_DIR at %s (%s).", config.download_dir, exc
        )

    restored = apply_pending_restore(config)
    if restored:
        logger.info("Restored backup files: %s", ", ".join(restored))

    try:
        from telethon import TelegramClient, events
    except ImportError:
        logger.error("Install Telethon by running pip install -r requirements.txt.")
        return 1

    queue = TaskQueue(
        db_path=config.db_path,
        temp_root=config.temp_dir,
        max_concurrent=config.max_concurrent,
        max_user_concurrent=config.max_user_concurrent,
        history_keep_days=config.history_keep_days,
    )
    recovered = await queue.start()
    if recovered:
        logger.info("Cleaned up %d interrupted tasks from the previous session.", recovered)

    aria2_conf = Path(__file__).resolve().parents[1] / "scripts" / "aria2.conf"
    mirror_client = Aria2Client(
        port=config.aria2_rpc_port,
        secret=aria2_secret,
        download_dir=config.download_dir,
        conf_path=aria2_conf if aria2_conf.is_file() else None,
    )

    link_store = LinkStore(
        db_path=config.db_path, download_dir=config.download_dir,
        auto_delete_files=config.auto_delete_links,
    )
    fileserver = FileServer(
        store=link_store,
        port=config.http_port,
        public_base_url=config.public_base_url,
        ttl_hours=config.link_ttl_hours,
    )
    await fileserver.start()

    client = TelegramClient(
        str(config.session_path),
        config.api_id,
        config.api_hash,
        connection_retries=-1,
        retry_delay=5,
        proxy=config.telegram_proxy_config,
    )

    logger.info("Starting the userbot...")
    await client.start()
    me = await client.get_me()
    owner_id = resolve_owner_id(config.owner_id, me.id)
    logger.info("Userbot is running. Owner ID=%d, prefix='%s'", owner_id, config.cmd_prefix)

    stop_event = asyncio.Event()
    ctx = AppContext(
        config=config,
        owner_id=owner_id,
        self_id=me.id,
        started_at=time.monotonic(),
        client=client,
        queue=queue,
        mirror=mirror_client,
        fileserver=fileserver,
        stop_event=stop_event,
    )
    ctx.log_chat_id = load_log_chat(config.db_path)
    ctx.pm_permit_enabled = load_pm_enabled(config.db_path)
    ctx.self_username = getattr(me, "username", None)

    async def _log_link_download(info: dict) -> None:
        detail = (
            f"File: {code_value(info.get('filename'), 100)}"
            f" · Ukuran: `{format_bytes(int(info.get('size') or 0))}`"
            f" · HTTP `{info.get('status')}`"
            f" · Remote: {code_value(info.get('remote') or '-', 60)}"
        )
        if info.get("range"):
            detail += f" · Range: {code_value(info.get('range'), 40)}"
        if info.get("user_agent"):
            detail += f" · Agen: {code_value(info.get('user_agent'), 80)}"
        await log_activity(
            ctx, action="Unduhan lewat link langsung", detail=detail, status="berhasil",
        )

    fileserver.on_download = _log_link_download

    @client.on(events.NewMessage())
    async def _on_new_message(event: events.NewMessage.Event) -> None:
        try:
            await dispatch_message(event, ctx)
        except Exception:
            logger.exception("Unexpected error while processing a message.")

    @client.on(events.ChatAction())
    async def _on_chat_action(event: events.ChatAction.Event) -> None:
        try:
            await handle_chat_action(event, ctx)
        except Exception:
            logger.exception("Unexpected error while processing a chat action.")
        try:
            from .captcha import handle_captcha_join

            await handle_captcha_join(event, ctx)
        except Exception:
            logger.exception("Unexpected error while processing a captcha join.")

    @client.on(events.MessageDeleted())
    async def _on_message_deleted(event: events.MessageDeleted.Event) -> None:
        try:
            from .automation import handle_message_deleted

            await handle_message_deleted(event, ctx)
        except Exception:
            logger.exception("Unexpected error while processing deleted messages.")

    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                pass

    client_task = asyncio.create_task(client.run_until_disconnected())
    stop_task = asyncio.create_task(stop_event.wait())
    try:
        await start_inline_bot(ctx)
        resumed = await resume_interrupted_tasks(ctx)
        if resumed:
            logger.info("Queued %d interrupted tasks again after the restart.", resumed)
        from .background import start_background_tasks

        restored_reminders = await start_background_tasks(ctx)
        if restored_reminders:
            logger.info("Restored %d saved reminders.", restored_reminders)
        await log_activity(
            ctx,
            action="Bot dimulai",
            detail=(
                f"Prefix {code_value(config.cmd_prefix, 10)}"
                f" · Akun: `{me.id}` · Tugas dilanjutkan: `{resumed}`"
                f" · Antrean aktif: `{len(queue.get_active_tasks())}`"
            ),
            status="berhasil",
        )
        try:
            await notify_update_finished(ctx)
        except Exception:
            logger.warning("Could not send the update confirmation message.", exc_info=True)
        done, pending = await asyncio.wait(
            {client_task, stop_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if stop_task in done:
            logger.info("Received a stop signal. Shutting down the userbot...")
            try:
                await log_activity(
                    ctx,
                    action="Bot berhenti",
                    detail="Restart diminta." if ctx.restart_requested else "Menerima sinyal berhenti.",
                    status="berhasil",
                )
            except (Exception, asyncio.CancelledError):
                logger.warning("Could not send the shutdown activity log.")
            await client.disconnect()
        for task in pending:
            task.cancel()
    finally:
        await queue.stop()
        lookup = ctx.inline_info_lookup
        if lookup is not None:
            lookup.cancel()
            await asyncio.gather(lookup, return_exceptions=True)
        if ctx.magnet_menu_bot is not None:
            await ctx.magnet_menu_bot.disconnect()
        pending_deletions = tuple(ctx.pending_progress_deletions | ctx.pending_menu_expirations)
        for deletion in pending_deletions:
            deletion.cancel()
        if pending_deletions:
            await asyncio.gather(*pending_deletions, return_exceptions=True)
        background = tuple(ctx.background_tasks) + tuple(ctx.automation_tasks)
        for task in background:
            task.cancel()
        if background:
            await asyncio.gather(*background, return_exceptions=True)
        extra_tasks = (*ctx.autodelete_tasks, *ctx.reminders.values())
        for task in extra_tasks:
            task.cancel()
        if extra_tasks:
            await asyncio.gather(*extra_tasks, return_exceptions=True)
        await fileserver.stop()
        await mirror_client.close()
        if client.is_connected():
            await client.disconnect()
        logger.info("The userbot stopped.")

    if ctx.restart_requested:
        logger.info("Restarting the userbot process...")
        os.execv(sys.executable, [sys.executable, "-m", "bot"])
    return 0


def main() -> int:
    """Run the asyncio event loop from the synchronous entry point."""
    try:
        return asyncio.run(run_bot())
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
