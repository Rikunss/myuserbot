"""Entry point utama userbot Telegram Mirror."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
import time
from pathlib import Path

from .auth import resolve_owner_id
from .config import Config, ConfigError, ensure_not_root, resolve_aria2_secret, setup_logging
from .fileserver import FileServer, LinkStore
from .handlers import AppContext, dispatch_message
from .magnet_menu import start_magnet_menu
from .mirror import Aria2Client
from .queue import TaskQueue


async def run_bot() -> int:
    """Muat konfigurasi, jalankan Telethon userbot, antrian tugas, dan tunggu sampai berhenti."""
    try:
        ensure_not_root()
        config = Config.load()
    except ConfigError as exc:
        print(f"[ERROR] Konfigurasi tidak valid: {exc}", file=sys.stderr)
        return 1

    aria2_secret = resolve_aria2_secret(config)
    logger = setup_logging(
        config.data_dir,
        level=config.log_level,
        secrets_to_redact=[config.api_hash, aria2_secret, config.magnet_menu_bot_token],
    )

    config.data_dir.mkdir(parents=True, exist_ok=True)
    config.temp_dir.mkdir(parents=True, exist_ok=True)
    try:
        config.download_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning(
            "Belum bisa membuat DOWNLOAD_DIR (%s): %s", config.download_dir, exc
        )

    try:
        from telethon import TelegramClient, events
    except ImportError:
        logger.error("Telethon belum terpasang. Jalankan pip install -r requirements.txt")
        return 1

    queue = TaskQueue(
        db_path=config.db_path,
        temp_root=config.temp_dir,
        max_concurrent=config.max_concurrent,
        history_keep_days=config.history_keep_days,
    )
    recovered = await queue.start()
    if recovered:
        logger.info("Membersihkan %d tugas terputus dari sesi sebelumnya.", recovered)

    aria2_conf = Path(__file__).resolve().parents[1] / "scripts" / "aria2.conf"
    mirror_client = Aria2Client(
        port=config.aria2_rpc_port,
        secret=aria2_secret,
        download_dir=config.download_dir,
        conf_path=aria2_conf if aria2_conf.is_file() else None,
    )

    link_store = LinkStore(db_path=config.db_path, download_dir=config.download_dir)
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
    )

    logger.info("Memulai userbot...")
    await client.start()
    me = await client.get_me()
    owner_id = resolve_owner_id(config.owner_id, me.id)
    logger.info("Userbot aktif. Owner ID=%d, prefix='%s'", owner_id, config.cmd_prefix)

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

    @client.on(events.NewMessage())
    async def _on_new_message(event: events.NewMessage.Event) -> None:
        try:
            await dispatch_message(event, ctx)
        except Exception:
            logger.exception("Error tidak terduga saat memproses pesan.")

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
        await start_magnet_menu(ctx)
        done, pending = await asyncio.wait(
            {client_task, stop_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        if stop_task in done:
            logger.info("Menerima sinyal berhenti, menutup userbot...")
            await client.disconnect()
    finally:
        await queue.stop()
        if ctx.magnet_menu_bot is not None:
            await ctx.magnet_menu_bot.disconnect()
        await fileserver.stop()
        await mirror_client.close()
        if client.is_connected():
            await client.disconnect()
        logger.info("Userbot berhenti.")

    if ctx.restart_requested:
        logger.info("Menjalankan ulang proses userbot...")
        os.execv(sys.executable, [sys.executable, "-m", "bot"])
    return 0


def main() -> int:
    """Wrapper sinkron untuk menjalankan event loop asyncio."""
    try:
        return asyncio.run(run_bot())
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
