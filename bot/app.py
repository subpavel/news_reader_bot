"""Сборка и запуск приложения."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramUnauthorizedError
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand

from .bootstrap import backfill_search_text
from .config import AppSettings
from .handlers import BotContext, UserTracker, build_router
from .mentions_log import MentionsLog
from .monitor import Monitor
from .notifier import Notifier
from .sentiment import SentimentService
from .sources import TelegramSource
from .storage import Storage

logger = logging.getLogger(__name__)

BOT_COMMANDS = [
    BotCommand(command="start", description="Начать и получить настройки по умолчанию"),
    BotCommand(command="settings", description="Мои настройки: слова и источники"),
    BotCommand(command="digest", description="Упоминания за сутки"),
    BotCommand(command="export", description="CSV моих упоминаний"),
    BotCommand(command="search", description="Поиск по моим постам"),
    BotCommand(command="mentions", description="Последние упоминания"),
    BotCommand(command="keywords", description="Мои ключевые слова"),
    BotCommand(command="sources", description="Мои источники"),
    BotCommand(command="status", description="Моё состояние мониторинга"),
    BotCommand(command="help", description="Все команды"),
]


def build_bot(settings: AppSettings) -> Bot:
    session = None
    if settings.telegram.proxy:
        logger.info("Telegram Bot API через прокси %s", settings.telegram.proxy)
        session = AiohttpSession(proxy=settings.telegram.proxy)
    return Bot(
        token=settings.telegram.token,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )


async def check_telegram_sources(
    bot: Bot, instances: list[tuple[int, TelegramSource]]
) -> None:
    """Проверяет, что бот видит настроенные Telegram-чаты/каналы."""
    checked: set[int] = set()
    for user_id, source in instances:
        reference = source.cfg.chat_id or f"@{source.cfg.username}"
        try:
            chat = await bot.get_chat(reference)
        except Exception as exc:
            logger.warning(
                "Источник %s (пользователь %s): не удалось найти чат %s (%s). "
                "Добавьте бота в чат или проверьте chat_id.",
                source.id,
                user_id,
                reference,
                exc,
            )
            continue
        if chat.id in checked:
            continue
        checked.add(chat.id)
        try:
            member = await bot.get_chat_member(chat.id, bot.id)
            status = member.status
        except Exception as exc:  # pragma: no cover - зависит от прав бота
            logger.warning("Источник %s: не удалось получить статус бота (%s)", source.id, exc)
            continue

        if status in {"administrator", "creator"}:
            logger.info("Источник %s: бот администратор в «%s»", source.id, chat.title)
        elif status == "member":
            logger.warning(
                "Источник %s: бот участник «%s», но не администратор. "
                "Если privacy mode включён, бот не увидит обычные сообщения — "
                "отключите его в BotFather (/setprivacy) или назначьте бота админом.",
                source.id,
                chat.title,
            )
        else:
            logger.warning(
                "Источник %s: бот не участник «%s» (статус %s) — сообщения не будут приходить",
                source.id,
                chat.title,
                status,
            )


async def _cleanup_loop(storage: Storage, ttl_days: int) -> None:
    while True:
        try:
            removed = await storage.cleanup_history(ttl_days)
            if removed:
                logger.info("Очистка истории: удалено %d записей", removed)
        except asyncio.CancelledError:  # pragma: no cover
            raise
        except Exception:  # pragma: no cover
            logger.exception("Ошибка очистки истории")
        await asyncio.sleep(24 * 3600)


async def run(settings: AppSettings, *, bot_only: bool = False) -> None:
    storage = Storage(settings.database_file)
    await storage.connect()

    bot = build_bot(settings)
    notifier = Notifier(bot, storage, settings)
    mentions_log = MentionsLog(settings.mentions_log_file, settings.mentions_csv_file)
    sentiment = SentimentService(settings, storage)
    monitor = Monitor(
        settings,
        storage,
        notifier,
        mentions_log=mentions_log,
        poll_non_telegram=not bot_only,
        sentiment=sentiment,
    )

    # Тем, кто уже в базе, выдаём дефолтные слова и источники (если ещё не выданы).
    await monitor.seed_all_defaults()
    await backfill_search_text(settings, storage)

    ctx = BotContext(
        settings=settings,
        storage=storage,
        monitor=monitor,
        notifier=notifier,
        bot=bot,
        started_at=datetime.now(timezone.utc),
    )

    dispatcher = Dispatcher(storage=MemoryStorage())
    router = build_router(ctx)
    tracker = UserTracker(storage, monitor, settings.allowed_user_ids)
    router.message.outer_middleware(tracker)
    router.callback_query.outer_middleware(tracker)
    dispatcher.include_router(router)
    bg_tasks: list[asyncio.Task[None]] = []
    pending_task: asyncio.Task[None] | None = None
    sync_task: asyncio.Task[None] | None = None

    async def pending_loop() -> None:
        while True:
            await asyncio.sleep(10)
            try:
                await monitor.flush_pending_all(limit_per_user=10)
            except asyncio.CancelledError:  # pragma: no cover
                raise
            except Exception:  # pragma: no cover
                logger.exception("Ошибка отправки очереди уведомлений")

    async def sync_loop() -> None:
        while True:
            await asyncio.sleep(20)
            try:
                await monitor.sync_users()
            except asyncio.CancelledError:  # pragma: no cover
                raise
            except Exception:  # pragma: no cover
                logger.exception("Ошибка синхронизации настроек пользователей")

    async def on_startup() -> None:
        nonlocal pending_task, sync_task
        if not settings.allowed_user_ids:
            logger.warning(
                "ALLOWED_USER_IDS не задан — бот открыт любому пользователю Telegram. "
                "Ограничьте доступ в .env, чтобы принимались только нужные user_id."
            )
        me = await bot.get_me()
        logger.info("Бот @%s запущен%s", me.username, " (только Telegram)" if bot_only else "")
        await bot.set_my_commands(BOT_COMMANDS)
        if sentiment.enabled:
            await sentiment.start()
            bg_tasks.append(
                asyncio.create_task(sentiment.pending_loop(), name="sentiment")
            )
        await monitor.start()
        await check_telegram_sources(
            bot,
            [
                (instance.user_id, instance.source)
                for instance in monitor.telegram_instances()
                if isinstance(instance.source, TelegramSource)
            ],
        )
        if not bot_only:
            bg_tasks.append(
                asyncio.create_task(
                    _cleanup_loop(storage, settings.dedupe_ttl_days), name="cleanup"
                )
            )
        pending_task = asyncio.create_task(pending_loop(), name="pending")
        sync_task = asyncio.create_task(sync_loop(), name="sync")

    async def on_shutdown() -> None:
        nonlocal stopped
        if stopped:
            return
        stopped = True
        for task in bg_tasks:
            task.cancel()
        for task in (pending_task, sync_task):
            if task is not None:
                task.cancel()
        if bg_tasks:
            await asyncio.gather(*bg_tasks, return_exceptions=True)
        for task in (pending_task, sync_task):
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)
        await monitor.stop()
        await sentiment.close()
        await storage.close()
        await bot.session.close()

    stopped = False
    dispatcher.startup.register(on_startup)
    dispatcher.shutdown.register(on_shutdown)

    try:
        await dispatcher.start_polling(
            bot,
            allowed_updates=["message", "channel_post", "callback_query"],
        )
    except TelegramUnauthorizedError as exc:
        raise SystemExit(
            "Telegram отклонил токен бота. Проверьте TG_BOT_TOKEN в .env"
        ) from exc
    finally:
        await on_shutdown()
