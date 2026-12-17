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

from .config import AppSettings
from .handlers import BotContext, UserTracker, build_router, telegram_sources
from .keywords import KeywordMatcher, read_keyword_lines
from .monitor import Monitor
from .notifier import Notifier
from .sources import TelegramSource, build_sources
from .storage import Storage

logger = logging.getLogger(__name__)

BOT_COMMANDS = [
    BotCommand(command="start", description="Подписаться на уведомления"),
    BotCommand(command="digest", description="Упоминания за сутки"),
    BotCommand(command="search", description="Поиск по сохранённым постам"),
    BotCommand(command="mentions", description="Последние упоминания"),
    BotCommand(command="status", description="Состояние мониторинга"),
    BotCommand(command="keywords", description="Ключевые слова и удаление"),
    BotCommand(command="sources", description="Источники"),
    BotCommand(command="check", description="Проверить источники сейчас"),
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
    bot: Bot, monitors: list[TelegramSource], settings: AppSettings
) -> None:
    """Проверяет, что бот видит настроенные Telegram-источники."""
    for source in monitors:
        reference = source.cfg.chat_id or f"@{source.cfg.username}"
        try:
            chat = await bot.get_chat(reference)
        except Exception as exc:
            logger.warning(
                "Источник %s: не удалось найти чат %s (%s). "
                "Добавьте бота в чат или проверьте chat_id.",
                source.id,
                reference,
                exc,
            )
            continue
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


async def run(settings: AppSettings) -> None:
    storage = Storage(settings.database_file)
    await storage.connect()

    # Ключевые слова живут в базе. Файл — только стартовое наполнение пустой базы.
    seed_lines = read_keyword_lines(settings.keywords_path)
    seeded = await storage.seed_keywords(seed_lines)
    if seeded:
        logger.info(
            "Ключевые слова импортированы из %s: %d", settings.keywords_path, seeded
        )

    matcher = KeywordMatcher(
        entries=await storage.keyword_labels(),
        morphology=settings.keywords.morphology,
        min_token_length=settings.keywords.min_token_length,
        max_text_chars=settings.keywords.max_text_chars,
        case_sensitive_acronyms=settings.keywords.case_sensitive_acronyms,
    )
    backfilled = await storage.backfill_search_text(matcher.lemmatize)
    if backfilled:
        logger.info("Поисковый индекс заполнен для %d постов", backfilled)

    sources = build_sources(settings, matcher)

    bot = build_bot(settings)
    notifier = Notifier(bot, storage, settings)
    monitor = Monitor(settings, storage, matcher, notifier, sources)
    ctx = BotContext(
        settings=settings,
        storage=storage,
        matcher=matcher,
        monitor=monitor,
        notifier=notifier,
        bot=bot,
        started_at=datetime.now(timezone.utc),
    )

    dispatcher = Dispatcher(storage=MemoryStorage())
    router = build_router(ctx)
    tracker = UserTracker(storage)
    router.message.outer_middleware(tracker)
    router.callback_query.outer_middleware(tracker)
    dispatcher.include_router(router)
    cleanup_task: asyncio.Task[None] | None = None

    async def on_startup() -> None:
        nonlocal cleanup_task
        me = await bot.get_me()
        logger.info("Бот @%s запущен", me.username)
        await bot.set_my_commands(BOT_COMMANDS)
        await monitor.start()
        await check_telegram_sources(bot, telegram_sources(sources), settings)
        cleanup_task = asyncio.create_task(
            _cleanup_loop(storage, settings.dedupe_ttl_days), name="cleanup"
        )

    async def on_shutdown() -> None:
        nonlocal cleanup_task, stopped
        if stopped:
            return
        stopped = True
        if cleanup_task is not None:
            cleanup_task.cancel()
        await monitor.stop()
        await storage.close()
        await bot.session.close()

    stopped = False
    dispatcher.startup.register(on_startup)
    dispatcher.shutdown.register(on_shutdown)

    try:
        await dispatcher.start_polling(
            bot,
            allowed_updates=["message", "channel_post"],
        )
    except TelegramUnauthorizedError as exc:
        raise SystemExit(
            "Telegram отклонил токен бота. Проверьте TG_BOT_TOKEN в .env"
        ) from exc
    finally:
        await on_shutdown()
