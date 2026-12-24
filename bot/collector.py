"""Сборщик без Telegram-бота: python -m bot collector.

Опрашивает все не-Telegram источники (RSS, Google News, Дзен, t.me/s, форумы,
Пульс), пишет посты в SQLite, файл-лог упоминаний и ставит совпадения в
очередь уведомлений (notified=0). Отправкой занимается сервис bot.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from .bootstrap import backfill_search_text
from .config import AppSettings
from .mentions_log import MentionsLog
from .monitor import Monitor
from .notifier import NullNotifier
from .sentiment import SentimentService
from .storage import Storage, iso, utcnow

logger = logging.getLogger(__name__)


async def _heartbeat_loop(path: Path) -> None:
    while True:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(iso(utcnow()), encoding="utf-8")
        except Exception:  # pragma: no cover - диск/права
            logger.exception("Не удалось обновить heartbeat %s", path)
        await asyncio.sleep(15)


async def _sync_loop(monitor: Monitor, interval: float = 20.0) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            await monitor.sync_users()
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover
            logger.exception("Ошибка синхронизации настроек пользователей")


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


async def run_collector(settings: AppSettings) -> None:
    storage = Storage(settings.database_file)
    await storage.connect()
    sentiment = SentimentService(settings, storage)
    monitor = Monitor(
        settings,
        storage,
        NullNotifier(),
        mentions_log=MentionsLog(settings.mentions_log_file, settings.mentions_csv_file),
        poll_non_telegram=True,
        sentiment=sentiment,
    )
    heartbeat = settings.database_file.parent / "collector.heartbeat"
    tasks: list[asyncio.Task[None]] = []
    try:
        if sentiment.enabled:
            await sentiment.start()
            tasks.append(asyncio.create_task(sentiment.pending_loop(), name="sentiment"))
        await monitor.seed_all_defaults()
        await backfill_search_text(settings, storage)
        await monitor.start()
        tasks += [
            asyncio.create_task(_heartbeat_loop(heartbeat), name="heartbeat"),
            asyncio.create_task(_sync_loop(monitor), name="sync"),
            asyncio.create_task(
                _cleanup_loop(storage, settings.dedupe_ttl_days), name="cleanup"
            ),
        ]
        logger.info(
            "Сборщик запущен (%d источников); уведомления отправляет отдельный bot",
            len(monitor._instances),
        )
        await asyncio.Event().wait()
    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await monitor.stop()
        await sentiment.close()
        await storage.close()
