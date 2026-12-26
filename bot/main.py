"""Application entrypoint: wires config, DB, queue, aiogram Bot, and heartbeat."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand

from bot.access import PrivateAccessMiddleware, build_admin_router
from bot.config import Settings, load_settings
from bot.cookies import CookieStore
from bot.db import BotDatabase
from bot.downloader import Downloader
from bot.handlers import build_download_router
from bot.queue import JobQueue

HEARTBEAT_PATH = Path("/tmp/bot_heartbeat")
logger = logging.getLogger(__name__)


async def _maintenance_loop(db: BotDatabase, settings: Settings) -> None:
    ticks = 0
    while True:
        try:
            HEARTBEAT_PATH.parent.mkdir(parents=True, exist_ok=True)
            HEARTBEAT_PATH.touch()
        except OSError:
            pass
        if ticks % 240 == 0:  # Every ~1 hour
            try:
                pruned = await db.prune_expired_tokens(settings.link_token_ttl_hours)
                if pruned:
                    logger.info("Pruned %d expired link tokens", pruned)
            except Exception as exc:
                logger.warning("Failed to prune expired link tokens: %s", exc)
        ticks += 1
        await asyncio.sleep(15)


async def run() -> None:
    settings = load_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    db = BotDatabase(settings.db_path)
    await db.init()
    await db.ensure_initial_users(settings.owner_user_id, settings.allowed_user_ids)

    queue = JobQueue(settings.max_concurrent_jobs, settings.tmp_dir)
    removed = queue.cleanup_stale_workdirs()
    if removed:
        logger.info("Cleaned up %d stale temp job directories", removed)

    cookies = CookieStore(settings.cookies_dir)
    downloader = Downloader(settings, cookies)

    bot = Bot(token=settings.bot_token)
    dp = Dispatcher()

    access_mw = PrivateAccessMiddleware(settings, db)
    dp.message.middleware(access_mw)
    dp.callback_query.middleware(access_mw)

    dp.include_router(build_admin_router(settings, db, cookies, queue))
    dp.include_router(build_download_router(settings, db, downloader, queue))

    try:
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="Начать"),
                BotCommand(command="help", description="Как пользоваться"),
                BotCommand(command="report", description="Отправить жалобу"),
            ]
        )
    except Exception as exc:
        logger.warning("Could not set bot commands: %s", exc)

    maint_task = asyncio.create_task(_maintenance_loop(db, settings))
    logger.info("Starting bdownload_bot polling (owner=%s)", settings.owner_user_id)
    try:
        await dp.start_polling(bot)
    finally:
        maint_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await maint_task
        await bot.session.close()
        await db.close()


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
