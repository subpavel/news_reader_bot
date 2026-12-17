"""Фоновый мониторинг источников и обработка найденных упоминаний."""

from __future__ import annotations

import asyncio
import logging
import random
import ssl
from datetime import datetime, timedelta, timezone

import aiohttp
import certifi

from .config import AppSettings
from .keywords import KeywordMatcher
from .models import NewsItem
from .notifier import Notifier
from .sources import BaseSource, SourceError, TelegramSource
from .storage import Storage, iso, make_title_hash, utcnow

logger = logging.getLogger(__name__)


def _parse_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


class Monitor:
    """Опрашивает источники, фильтрует по ключевым словам и шлёт уведомления."""

    def __init__(
        self,
        settings: AppSettings,
        storage: Storage,
        matcher: KeywordMatcher,
        notifier: Notifier,
        sources: list[BaseSource],
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.matcher = matcher
        self.notifier = notifier
        self.sources = sources
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._session: aiohttp.ClientSession | None = None
        self._stop = asyncio.Event()
        self._paused = settings.paused
        self._locks: dict[str, asyncio.Lock] = {source.id: asyncio.Lock() for source in sources}
        self._last_poll: dict[str, datetime] = {}
        self._last_result: dict[str, str] = {}
        self._notifications_total = 0

    # --- жизненный цикл ----------------------------------------------

    async def start(self) -> None:
        paused = await self.storage.get_state("paused")
        if paused is not None:
            self._paused = paused == "1"
        self._session = aiohttp.ClientSession(
            headers={"User-Agent": self.settings.user_agent},
            timeout=aiohttp.ClientTimeout(total=self.settings.http_timeout),
            # certifi: на Windows/без системных сертификатов cbr.ru и другие
            # сайты с неполной цепочкой иначе падают на проверке TLS.
            connector=aiohttp.TCPConnector(ssl=ssl.create_default_context(cafile=certifi.where())),
        )
        self._stop.clear()
        for source in self.sources:
            if isinstance(source, TelegramSource):
                continue  # наполняется апдейтами
            self._tasks[source.id] = asyncio.create_task(
                self._poll_loop(source), name=f"poll:{source.id}"
            )
        logger.info("Запущен мониторинг %d источников", len(self._tasks))

    async def stop(self) -> None:
        self._stop.set()
        for task in self._tasks.values():
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        self._tasks.clear()
        if self._session is not None:
            await self._session.close()
            self._session = None
        logger.info("Мониторинг остановлен")

    @property
    def paused(self) -> bool:
        return self._paused

    async def _has_targets(self) -> bool:
        if self.settings.notify_chat_ids:
            return True
        return await self.storage.subscriber_count() > 0

    async def set_paused(self, value: bool) -> None:
        self._paused = value
        await self.storage.set_state("paused", "1" if value else "0")
        logger.info("Уведомления %s", "приостановлены" if value else "возобновлены")

    # --- опрос ---------------------------------------------------------

    async def _poll_loop(self, source: BaseSource) -> None:
        # Небольшая случайная задержка, чтобы источники не били одновременно.
        await asyncio.sleep(random.uniform(1.0, 15.0))
        while not self._stop.is_set():
            try:
                await self.poll_source(source)
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover - защитный барьер цикла
                logger.exception("Неожиданная ошибка опроса источника %s", source.id)

            try:
                await asyncio.wait_for(self._stop.wait(), timeout=source.interval)
            except asyncio.TimeoutError:
                continue

    async def poll_source(self, source: BaseSource) -> int:
        """Один цикл опроса источника. Возвращает число отправленных уведомлений."""
        if self._paused:
            return 0
        session = self._session
        if session is None:
            return 0
        if not await self._has_targets():
            # Некому отправлять: не «сжигаем» свежие материалы впустую,
            # иначе после /start пользователь не получит сегодняшние упоминания.
            logger.debug("Нет подписчиков — опрос %s отложен", source.id)
            return 0

        lock = self._locks.setdefault(source.id, asyncio.Lock())
        if lock.locked():
            logger.debug("Опрос %s уже идёт, пропускаю", source.id)
            return 0

        async with lock:
            self._last_poll[source.id] = utcnow()
            try:
                items = await asyncio.wait_for(
                    source.fetch(session), timeout=self.settings.http_timeout * 2
                )
            except asyncio.TimeoutError:
                self._fail(source, "таймаут запроса")
                return 0
            except SourceError as exc:
                self._fail(source, str(exc))
                return 0
            except Exception as exc:  # pragma: no cover - неожиданные ошибки парсеров
                logger.exception("Ошибка источника %s", source.id)
                self._fail(source, f"{type(exc).__name__}: {exc}")
                return 0

            sent, matched = await self._process_items(source, items)
            self._last_result[source.id] = f"получено {len(items)}, совпадений {matched}"
            await self.storage.record_poll(
                source.id, ok=True, fetched=len(items), matched=matched
            )
            self._last_poll[source.id] = utcnow()
            logger.info(
                "Источник %s: получено %d, совпадений %d, отправлено %d",
                source.id,
                len(items),
                matched,
                sent,
            )
            return sent

    def _fail(self, source: BaseSource, reason: str) -> None:
        self._last_result[source.id] = f"ошибка: {reason}"
        logger.warning("Источник %s недоступен: %s", source.id, reason)
        # Записываем ошибку без блокировки: record_poll сам сериализует доступ.
        asyncio.create_task(
            self.storage.record_poll(source.id, ok=False, fetched=0, matched=0, error=reason)
        )

    # --- фильтрация и уведомления -------------------------------------

    async def _process_items(
        self, source: BaseSource, items: list[NewsItem]
    ) -> tuple[int, int]:
        baseline_key = f"baseline:{source.id}"
        baseline_done = await self.storage.get_state(baseline_key) == "1"
        now = utcnow()

        sent = 0
        matched = 0
        newest_first = sorted(items, key=lambda item: item.published_at or now, reverse=True)
        for item in newest_first:
            if await self.storage.post_exists(source.id, item.uid):
                continue

            hits = self.matcher.match(item.search_text())
            age = item.age_hours(now)

            should_notify = bool(hits)
            # «Прошлое» не присылаем: только материалы в пределах окна свежести.
            if should_notify and age is not None and age > self.settings.max_item_age_hours:
                should_notify = False
            if should_notify and not baseline_done:
                # Самый первый опрос источника — это снимок текущего состояния.
                # По умолчанию он проходит молча (initial_backfill_hours = 0),
                # чтобы не присылать вчерашние и позавчерашние публикации.
                backfill = self.settings.initial_backfill_hours
                if backfill <= 0:
                    should_notify = False
                elif age is None or age > backfill:
                    should_notify = False

            await self.storage.save_post(
                item, hits, search_text=self.matcher.lemmatize(item.search_text())
            )

            if not should_notify:
                continue

            if self.settings.dedupe_by_title and len(item.title.strip()) >= 15:
                title_hash = make_title_hash(item.title)
                if await self.storage.is_title_seen(title_hash):
                    logger.debug("Дубликат по заголовку пропущен: %s", item.title)
                    continue
                await self.storage.mark_title_seen(title_hash)

            item.matched = hits
            matched += 1
            if sent >= self.settings.max_notifications_per_poll:
                logger.warning(
                    "Источник %s: достигнут лимит уведомлений за цикл (%d)",
                    source.id,
                    self.settings.max_notifications_per_poll,
                )
                continue
            delivered = await self.notifier.notify(item)
            if delivered:
                await self.storage.mark_notified(source.id, item.uid)
                sent += 1
                self._notifications_total += 1

        if not baseline_done:
            await self.storage.set_state(baseline_key, "1")
        return sent, matched

    async def handle_message(
        self,
        source: TelegramSource,
        *,
        chat_id: int,
        chat_title: str,
        message_id: int,
        text: str,
        date: datetime | None,
        username: str | None,
    ) -> bool:
        """Обрабатывает одно сообщение из Telegram-источника."""
        if self._paused or not text.strip():
            return False
        item = source.make_item(
            chat_id=chat_id,
            chat_title=chat_title,
            message_id=message_id,
            text=text,
            date=date,
            username=username,
        )
        if await self.storage.post_exists(item.source_id, item.uid):
            return False

        hits = self.matcher.match(item.search_text())
        await self.storage.save_post(
            item, hits, search_text=self.matcher.lemmatize(item.search_text())
        )
        if not hits:
            return False

        item.matched = hits
        delivered = await self.notifier.notify(item)
        if delivered:
            await self.storage.mark_notified(item.source_id, item.uid)
            self._notifications_total += 1
        await self.storage.record_poll(item.source_id, ok=True, fetched=1, matched=1)
        return bool(delivered)

    # --- дневная сводка -----------------------------------------------

    def _source_title(self, source_id: str) -> str:
        for source in self.sources:
            if source.id == source_id:
                return source.title
        return source_id

    async def collect_digest(self, hours: float = 24.0) -> list[NewsItem]:
        """Собирает упоминания за период: из истории бота + свежий опрос источников.

        Ничего не помечает просмотренным и не рассылает — только возвращает список.
        """
        since = utcnow() - timedelta(hours=hours)
        collected: dict[tuple[str, str], NewsItem] = {}

        for row in await self.storage.matches_since(since):
            item = self._row_to_item(row)
            collected[(item.source_id, item.uid)] = item

        session = self._session
        if session is not None:
            for source in self.sources:
                if isinstance(source, TelegramSource):
                    continue
                try:
                    fetched = await asyncio.wait_for(source.fetch(session), timeout=40)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # сводка не должна падать из-за одного источника
                    logger.warning("Сводка: источник %s недоступен: %s", source.id, exc)
                    continue
                for item in fetched:
                    age = item.age_hours()
                    if age is None or age > hours:
                        continue
                    hits = self.matcher.match(item.search_text())
                    if not hits:
                        continue
                    item.matched = hits
                    collected[(item.source_id, item.uid)] = item

        # Один и тот же материал из разных источников показываем один раз.
        seen_titles: set[str] = set()
        result: list[NewsItem] = []
        for item in sorted(
            collected.values(),
            key=lambda it: it.published_at or since,
            reverse=True,
        ):
            if len(item.title.strip()) >= 15:
                title_hash = make_title_hash(item.title)
                if title_hash in seen_titles:
                    continue
                seen_titles.add(title_hash)
            result.append(item)
        return result

    # --- ключевые слова: БД + матчер -----------------------------------

    async def add_keyword(self, phrase: str, user_id: int | None = None) -> bool:
        added = await self.storage.add_keyword(phrase, created_by=user_id)
        if added:
            self.matcher.set_entries(await self.storage.keyword_labels())
        return added

    async def remove_keyword(self, phrase: str) -> bool:
        removed = await self.storage.remove_keyword(phrase)
        if removed:
            self.matcher.set_entries(await self.storage.keyword_labels())
        return removed

    async def reload_keywords(self) -> int:
        self.matcher.set_entries(await self.storage.keyword_labels())
        return len(self.matcher.labels())

    # --- поиск по сохранённым постам -----------------------------------

    @staticmethod
    def _row_to_item(row: dict[str, object]) -> NewsItem:
        published = _parse_datetime(row.get("published_at") or row.get("found_at"))
        return NewsItem(
            source_id=str(row["source_id"]),
            source_title=str(row.get("source_title") or row["source_id"]),
            source_kind=str(row.get("source_kind") or ""),
            uid=str(row["uid"]),
            title=str(row.get("title") or ""),
            text=str(row.get("text") or ""),
            url=row.get("url"),  # type: ignore[arg-type]
            published_at=published,
            matched=list(row.get("matched") or []),  # type: ignore[arg-type]
        )

    async def search_posts(
        self,
        query: str,
        *,
        matches_only: bool = False,
        limit: int = 10,
    ) -> list[NewsItem]:
        """Поиск по сохранённым постам (морфология учитывается)."""
        tokens = self.matcher.lemmatize_tokens(query)
        if tokens:
            rows = await self.storage.search_posts(
                tokens, limit=limit, matches_only=matches_only
            )
        else:
            rows = await self.storage.recent_posts(limit=limit, matches_only=matches_only)
        return [self._row_to_item(row) for row in rows]

    # --- ручные вызовы -------------------------------------------------

    async def force_check(self) -> tuple[int, list[str]]:
        """Внеочередной опрос всех источников (для команды /check)."""
        sent = 0
        errors: list[str] = []
        for source in self.sources:
            if isinstance(source, TelegramSource):
                continue
            try:
                sent += await self.poll_source(source)
            except Exception as exc:  # pragma: no cover
                errors.append(f"{source.title}: {exc}")
        return sent, errors

    # --- статус --------------------------------------------------------

    def status(self) -> dict[str, object]:
        return {
            "paused": self._paused,
            "sources": len(self.sources),
            "active_pollers": len(self._tasks),
            "notifications": self._notifications_total,
            "last_poll": {key: iso(value) for key, value in self._last_poll.items()},
            "last_result": dict(self._last_result),
        }
