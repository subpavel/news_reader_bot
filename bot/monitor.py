"""Фоновый мониторинг: у каждого пользователя свои источники и ключевые слова."""

from __future__ import annotations

import asyncio
import logging
import random
import ssl
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import aiohttp
import certifi

from .config import AppSettings, SourceConfig
from .keywords import KeywordMatcher, read_keyword_lines
from .mentions_log import MentionsLog
from .models import NewsItem
from .notifier import Notifier
from .sentiment import SentimentService
from .sources import BaseSource, SourceError, TelegramSource, build_source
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


@dataclass(slots=True)
class SourceInstance:
    """Один источник одного пользователя."""

    user_id: int
    cfg: SourceConfig
    source: BaseSource
    key: str


class Monitor:
    """Опрашивает источники пользователей, фильтрует их словами и шлёт уведомления."""

    def __init__(
        self,
        settings: AppSettings,
        storage: Storage,
        notifier: Notifier,
        mentions_log: MentionsLog | None = None,
        *,
        poll_non_telegram: bool = True,
        sentiment: SentimentService | None = None,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.notifier = notifier
        self.mentions_log = mentions_log
        self.poll_non_telegram = poll_non_telegram
        self.sentiment = sentiment
        self._matchers: dict[int, KeywordMatcher] = {}
        self._source_sigs: dict[int, tuple] = {}
        self._keyword_sigs: dict[int, tuple[str, ...]] = {}
        self._instances: dict[str, SourceInstance] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._session: aiohttp.ClientSession | None = None
        self._stop = asyncio.Event()
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_poll: dict[str, datetime] = {}
        self._last_result: dict[str, str] = {}
        self._notifications_total = 0
        self._defaults_ready: set[int] = set()

    # --- жизненный цикл ----------------------------------------------

    async def seed_all_defaults(self) -> None:
        """Выдаёт дефолтные слова и источники пользователям, у которых их ещё нет."""
        for user_id in await self.storage.user_ids():
            await self._apply_defaults_if_needed(user_id)

    async def _apply_defaults_if_needed(self, user_id: int) -> bool:
        user = await self.storage.get_user(user_id)
        if user is None:
            return False
        if int(user.get("defaults_seeded") or 0) == 1:
            return False
        await self.storage.seed_keywords(
            user_id, read_keyword_lines(self.settings.keywords_path)
        )
        for cfg in self.settings.sources:
            await self.storage.add_user_source(user_id, cfg)
        await self.storage.mark_defaults_seeded(user_id)
        self._defaults_ready.add(user_id)
        logger.info("Пользователю %s выданы слова и источники по умолчанию", user_id)
        return True

    async def ensure_user_defaults(self, user_id: int) -> None:
        """Вызывается после регистрации пользователя: выдать дефолты и запустить опрос."""
        if user_id in self._defaults_ready:
            return
        changed = await self._apply_defaults_if_needed(user_id)
        if changed:
            await self.reload_user_sources(user_id)
        else:
            self._defaults_ready.add(user_id)

    async def start(self) -> None:
        self._session = aiohttp.ClientSession(
            headers={"User-Agent": self.settings.user_agent},
            timeout=aiohttp.ClientTimeout(total=self.settings.http_timeout),
            connector=aiohttp.TCPConnector(ssl=ssl.create_default_context(cafile=certifi.where())),
        )
        self._stop.clear()
        await self.sync_users(force=True)
        logger.info(
            "Запущен мониторинг: источников %d, пользователей %d",
            len(self._instances),
            len(await self.storage.user_ids()),
        )

    async def stop(self) -> None:
        self._stop.set()
        for task in self._tasks.values():
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        self._tasks.clear()
        for task in list(self._bg_tasks):
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
        self._bg_tasks.clear()
        self._instances.clear()
        if self._session is not None:
            await self._session.close()
            self._session = None
        logger.info("Мониторинг остановлен")

    # --- матчеры пользователей ----------------------------------------

    def _new_matcher(self, labels: list[str]) -> KeywordMatcher:
        return KeywordMatcher(
            entries=labels,
            morphology=self.settings.keywords.morphology,
            min_token_length=self.settings.keywords.min_token_length,
            max_text_chars=self.settings.keywords.max_text_chars,
            case_sensitive_acronyms=self.settings.keywords.case_sensitive_acronyms,
        )

    async def matcher_for(self, user_id: int) -> KeywordMatcher:
        matcher = self._matchers.get(user_id)
        if matcher is None:
            matcher = self._new_matcher(await self.storage.keyword_labels(user_id))
            self._matchers[user_id] = matcher
        return matcher

    @staticmethod
    def _configs_signature(configs: list[SourceConfig]) -> tuple:
        return tuple((cfg.id, cfg.model_dump_json()) for cfg in configs)

    async def sync_users(self, *, force: bool = False) -> None:
        """Подхватывает новые/изменённые источники и слова (в т.ч. из другого процесса)."""
        if force:
            self._source_sigs.clear()
            self._keyword_sigs.clear()
        for user_id in await self.storage.user_ids():
            labels = await self.storage.keyword_labels(user_id)
            configs = await self.storage.user_sources(user_id)
            keyword_sig = tuple(labels)
            source_sig = self._configs_signature(configs)
            keywords_changed = self._keyword_sigs.get(user_id) != keyword_sig
            sources_changed = self._source_sigs.get(user_id) != source_sig
            if not keywords_changed and not sources_changed:
                continue
            if keywords_changed:
                self._keyword_sigs[user_id] = keyword_sig
                self._matchers[user_id] = self._new_matcher(list(labels))
            if sources_changed:
                await self._rebuild_user_sources(user_id, configs)

    async def reload_keywords(self, user_id: int) -> int:
        labels = await self.storage.keyword_labels(user_id)
        self._keyword_sigs[user_id] = tuple(labels)
        self._matchers[user_id] = self._new_matcher(labels)
        # запросы Google News / Дзена строятся из слов — пересобираем источники
        await self.reload_user_sources(user_id)
        return len(labels)

    async def add_keyword(self, user_id: int, phrase: str) -> bool:
        added = await self.storage.add_keyword(user_id, phrase)
        if added:
            await self.reload_keywords(user_id)
        return added

    async def remove_keyword(self, user_id: int, phrase: str) -> bool:
        removed = await self.storage.remove_keyword(user_id, phrase)
        if removed:
            await self.reload_keywords(user_id)
        return removed

    # --- источники пользователя ---------------------------------------

    async def reload_user_sources(self, user_id: int) -> None:
        configs = await self.storage.user_sources(user_id)
        await self._rebuild_user_sources(user_id, configs)

    async def _rebuild_user_sources(
        self, user_id: int, configs: list[SourceConfig]
    ) -> None:
        matcher = await self.matcher_for(user_id)
        self._source_sigs[user_id] = self._configs_signature(configs)
        prefix = f"{user_id}:"
        for key in [k for k in self._instances if k.startswith(prefix)]:
            task = self._tasks.pop(key, None)
            if task is not None:
                task.cancel()
            self._instances.pop(key, None)
        for cfg in configs:
            if not cfg.enabled:
                continue
            key = f"{user_id}:{cfg.id}"
            source = build_source(cfg, self.settings, matcher)
            instance = SourceInstance(user_id=user_id, cfg=cfg, source=source, key=key)
            self._instances[key] = instance
            if (
                self.poll_non_telegram
                and self._session is not None
                and not isinstance(source, TelegramSource)
            ):
                self._tasks[key] = asyncio.create_task(
                    self._poll_loop(instance), name=f"poll:{key}"
                )

    def telegram_instances(self) -> list[SourceInstance]:
        return [
            instance
            for instance in self._instances.values()
            if isinstance(instance.source, TelegramSource)
        ]

    async def poll_user_sources(self, user_id: int) -> int:
        """Внеочередной опрос источников пользователя. Возвращает число уведомлений."""
        sent = 0
        for instance in list(self._instances.values()):
            if instance.user_id != user_id or isinstance(instance.source, TelegramSource):
                continue
            try:
                sent += await self.poll_instance(instance)
            except Exception:  # pragma: no cover
                logger.exception("Ошибка опроса %s", instance.key)
        return sent

    # --- опрос ---------------------------------------------------------

    def stats_key(self, instance: SourceInstance) -> str:
        return f"{instance.user_id}:{instance.cfg.id}"

    async def _poll_loop(self, instance: SourceInstance) -> None:
        await asyncio.sleep(random.uniform(1.0, 15.0))
        while not self._stop.is_set():
            try:
                await self.poll_instance(instance)
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover
                logger.exception("Неожиданная ошибка опроса %s", instance.key)
            interval = self.settings.source_interval(instance.cfg)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    async def poll_instance(self, instance: SourceInstance) -> int:
        if await self.storage.is_user_paused(instance.user_id):
            return 0
        session = self._session
        if session is None:
            return 0

        lock = self._locks.setdefault(instance.key, asyncio.Lock())
        if lock.locked():
            return 0

        async with lock:
            self._last_poll[instance.key] = utcnow()
            try:
                items = await asyncio.wait_for(
                    instance.source.fetch(session),
                    timeout=self.settings.http_timeout * 2,
                )
            except asyncio.TimeoutError:
                self._fail(instance, "таймаут запроса")
                return 0
            except SourceError as exc:
                self._fail(instance, str(exc))
                return 0
            except Exception as exc:  # pragma: no cover
                logger.exception("Ошибка источника %s", instance.key)
                self._fail(instance, f"{type(exc).__name__}: {exc}")
                return 0

            sent, matched = await self._process_items(instance, items)
            self._last_result[instance.key] = f"получено {len(items)}, совпадений {matched}"
            await self.storage.record_poll(
                self.stats_key(instance), ok=True, fetched=len(items), matched=matched
            )
            self._last_poll[instance.key] = utcnow()
            logger.info(
                "Источник %s: получено %d, совпадений %d, отправлено %d",
                instance.key,
                len(items),
                matched,
                sent,
            )
            return sent

    def _spawn(self, coro) -> None:
        """Фоновая задача с хранением ссылки, чтобы её не собрал GC."""
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _fail(self, instance: SourceInstance, reason: str) -> None:
        self._last_result[instance.key] = f"ошибка: {reason}"
        logger.warning("Источник %s недоступен: %s", instance.key, reason)
        self._spawn(
            self.storage.record_poll(
                self.stats_key(instance), ok=False, fetched=0, matched=0, error=reason
            )
        )

    # --- фильтрация и уведомления -------------------------------------

    async def _match(self, matcher: KeywordMatcher, text: str) -> list[str]:
        """Проверка слов в отдельном потоке с таймаутом — regex не блокирует цикл."""
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(matcher.match, text), timeout=2.0
            )
        except asyncio.TimeoutError:
            logger.warning("Проверка ключевых слов заняла больше 2 с — материал пропущен")
            return []
        except Exception:  # pragma: no cover
            logger.exception("Ошибка проверки ключевых слов")
            return []

    async def _write_mention(self, item: NewsItem, hits: list[str], **kwargs) -> None:
        if not hits or self.mentions_log is None:
            return
        try:
            await self.mentions_log.write(item, hits, **kwargs)
        except Exception:  # pragma: no cover
            logger.exception("Не удалось записать упоминание в файл-лог")

    async def _classify_and_log(self, item: NewsItem, hits: list[str]) -> None:
        fields: dict = {}
        try:
            if self.sentiment is not None and self.sentiment.enabled:
                fields = await self.sentiment.classify(item, hits)
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover
            logger.exception("Ошибка тональности для %s:%s", item.source_id, item.uid)
        await self._write_mention(
            item,
            hits,
            sentiment=fields.get("sentiment"),
            sentiment_source=fields.get("sentiment_source"),
            sentiment_confidence=fields.get("sentiment_confidence"),
            needs_review=bool(fields.get("sentiment_needs_review")),
        )

    async def _schedule_mention(self, item: NewsItem, hits: list[str]) -> None:
        if self.sentiment is not None and self.sentiment.enabled:
            self._spawn(self._classify_and_log(item, hits))
        else:
            await self._write_mention(item, hits)

    async def _notify_item(self, user_id: int, item: NewsItem) -> int:
        """Отправляет уведомление с учётом дедупликации и возраста материала."""
        if not item.matched:
            return 0
        if not await self.storage.is_bot_started(user_id):
            # Пользователь ещё не открывал чат с ботом — оставляем в очереди.
            return 0
        title_hash: str | None = None
        if self.settings.dedupe_by_title and len(item.title.strip()) >= 15:
            title_hash = make_title_hash(item.title)
            if await self.storage.is_title_seen(user_id, title_hash):
                await self.storage.mark_notified(user_id, item.source_id, item.uid)
                return 0
        age = item.age_hours()
        if age is not None and age > self.settings.max_item_age_hours:
            await self.storage.mark_notified(user_id, item.source_id, item.uid)
            return 0
        delivered = await self.notifier.notify(item, user_id)
        if not delivered:
            return 0
        await self.storage.mark_notified(user_id, item.source_id, item.uid)
        if title_hash is not None and self.settings.dedupe_by_title:
            await self.storage.mark_title_seen(user_id, title_hash)
        self._notifications_total += 1
        return 1

    async def _flush_pending(self, user_id: int, limit: int) -> int:
        """Досылает совпадения, не отправленные из-за лимита или сбоя."""
        if limit <= 0:
            return 0
        try:
            rows = await self.storage.pending_notifications(
                limit=limit * 3, user_id=user_id
            )
        except Exception:  # pragma: no cover
            logger.exception("Не удалось прочитать очередь уведомлений")
            return 0
        sent = 0
        for row in rows:
            if sent >= limit:
                break
            sent += await self._notify_item(user_id, self._row_to_item(row))
        return sent

    async def flush_pending_all(self, limit_per_user: int = 10) -> int:
        """Досылает очередь уведомлений всем пользователям (для отдельного бота)."""
        sent = 0
        for user_id in await self.storage.user_ids():
            sent += await self._flush_pending(user_id, limit_per_user)
        return sent

    async def _process_items(
        self, instance: SourceInstance, items: list[NewsItem]
    ) -> tuple[int, int]:
        user_id = instance.user_id
        matcher = await self.matcher_for(user_id)
        baseline_key = f"baseline:{user_id}:{instance.cfg.id}"
        baseline_done = await self.storage.get_state(baseline_key) == "1"
        now = utcnow()

        sent = 0
        matched = 0
        # Сначала досылаем накопившуюся очередь, чтобы новые материалы не
        # вытесняли старые неотправленные совпадения.
        sent += await self._flush_pending(user_id, self.settings.max_notifications_per_poll)
        newest_first = sorted(items, key=lambda item: item.published_at or now, reverse=True)
        for item in newest_first:
            if await self.storage.post_exists(user_id, item.source_id, item.uid):
                continue

            hits = await self._match(matcher, item.search_text())
            age = item.age_hours(now)

            should_notify = bool(hits)
            if should_notify and age is not None and age > self.settings.max_item_age_hours:
                should_notify = False
            if should_notify and not baseline_done:
                backfill = self.settings.initial_backfill_hours
                if backfill <= 0:
                    should_notify = False
                elif age is None or age > backfill:
                    should_notify = False

            await self.storage.save_post(
                user_id, item, hits, search_text=matcher.lemmatize(item.search_text())
            )
            if not hits:
                continue
            matched += 1
            item.matched = hits
            await self._schedule_mention(item, hits)

            if not should_notify:
                # Базовый/устаревший материал: не ставим в очередь уведомлений.
                await self.storage.mark_notified(user_id, item.source_id, item.uid)
                continue

            if sent >= self.settings.max_notifications_per_poll:
                logger.warning(
                    "Пользователь %s: достигнут лимит уведомлений за цикл (%d), "
                    "остальные будут отправлены в следующем цикле",
                    user_id,
                    self.settings.max_notifications_per_poll,
                )
                continue
            sent += await self._notify_item(user_id, item)

        if not baseline_done:
            await self.storage.set_state(baseline_key, "1")
        return sent, matched

    # --- Telegram-источники (чат/канал через Bot API) ------------------

    async def handle_chat_message(
        self,
        *,
        chat_id: int,
        chat_title: str,
        message_id: int,
        text: str,
        date: datetime | None,
        username: str | None,
        author: str = "",
        thread_label: str = "",
    ) -> int:
        """Обрабатывает сообщение чата для всех пользователей, следящих за ним."""
        if not text.strip():
            return 0
        notified = 0
        for instance in list(self._instances.values()):
            source = instance.source
            if not isinstance(source, TelegramSource):
                continue
            if not source.matches_chat(chat_id, username):
                continue
            user_id = instance.user_id
            if await self.storage.is_user_paused(user_id):
                continue
            item = source.make_item(
                chat_id=chat_id,
                chat_title=chat_title,
                message_id=message_id,
                text=text,
                date=date,
                username=username,
                author=author,
                thread_label=thread_label,
            )
            if await self.storage.post_exists(user_id, item.source_id, item.uid):
                continue
            matcher = await self.matcher_for(user_id)
            hits = await self._match(matcher, item.search_text())
            await self.storage.save_post(
                user_id, item, hits, search_text=matcher.lemmatize(item.search_text())
            )
            if not hits:
                continue
            item.matched = hits
            await self._schedule_mention(item, hits)
            await self.storage.record_poll(
                self.stats_key(instance), ok=True, fetched=1, matched=1
            )
            notified += await self._notify_item(user_id, item)
            # Досылаем то, что ранее не ушло из-за лимита/сбоя (для чатов без опросов).
            await self._flush_pending(user_id, 1)
        return notified

    # --- дневная сводка и поиск -----------------------------------------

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
            author=str(row.get("author") or ""),
            url=row.get("url"),  # type: ignore[arg-type]
            published_at=published,
            matched=list(row.get("matched") or []),  # type: ignore[arg-type]
        )

    async def collect_digest(self, user_id: int, hours: float = 24.0) -> list[NewsItem]:
        """Упоминания пользователя за период: история + свежий опрос его источников."""
        matcher = await self.matcher_for(user_id)
        since = utcnow() - timedelta(hours=hours)
        collected: dict[tuple[str, str], NewsItem] = {}

        for row in await self.storage.matches_since(user_id, since):
            item = self._row_to_item(row)
            collected[(item.source_id, item.uid)] = item

        session = self._session
        if session is not None:
            targets = [
                instance
                for instance in list(self._instances.values())
                if instance.user_id == user_id
                and not isinstance(instance.source, TelegramSource)
            ]

            async def fetch_one(
                instance: SourceInstance,
            ) -> tuple[SourceInstance, list[NewsItem] | None]:
                try:
                    fetched = await asyncio.wait_for(
                        instance.source.fetch(session), timeout=40
                    )
                    return instance, fetched
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "Сводка: источник %s недоступен: %s", instance.cfg.id, exc
                    )
                    return instance, None

            results: list[tuple[SourceInstance, list[NewsItem] | None]] = []
            if targets:
                results = await asyncio.gather(*(fetch_one(i) for i in targets))

            for instance, fetched in results:
                if not fetched:
                    continue
                for item in fetched:
                    age = item.age_hours()
                    if age is None or age > hours:
                        continue
                    hits = await self._match(matcher, item.search_text())
                    if not hits:
                        continue
                    item.matched = hits
                    collected[(item.source_id, item.uid)] = item

        seen_titles: set[str] = set()
        result: list[NewsItem] = []
        for item in sorted(
            collected.values(), key=lambda it: it.published_at or since, reverse=True
        ):
            if len(item.title.strip()) >= 15:
                title_hash = make_title_hash(item.title)
                if title_hash in seen_titles:
                    continue
                seen_titles.add(title_hash)
            result.append(item)
        return result

    async def search_posts(
        self,
        user_id: int,
        query: str,
        *,
        matches_only: bool = False,
        limit: int = 10,
    ) -> list[NewsItem]:
        matcher = await self.matcher_for(user_id)
        tokens = matcher.lemmatize_tokens(query)
        if tokens:
            rows = await self.storage.search_posts(
                user_id, tokens, limit=limit, matches_only=matches_only
            )
        else:
            rows = await self.storage.recent_posts(
                user_id, limit=limit, matches_only=matches_only
            )
        return [self._row_to_item(row) for row in rows]

    # --- пауза и статус --------------------------------------------------

    async def set_paused(self, user_id: int, value: bool) -> None:
        await self.storage.set_user_paused(user_id, value)
        logger.info("Уведомления пользователя %s %s", user_id, "на паузе" if value else "включены")

    async def status(self, user_id: int) -> dict[str, object]:
        prefix = f"{user_id}:"
        instances = [i for i in self._instances.values() if i.user_id == user_id]
        return {
            "paused": await self.storage.is_user_paused(user_id),
            "sources": len(instances),
            "active_pollers": sum(1 for key in self._tasks if key.startswith(prefix)),
            "notifications": self._notifications_total,
            "last_poll": {
                i.cfg.id: iso(self._last_poll[i.key])
                for i in instances
                if i.key in self._last_poll
            },
            "last_result": {
                i.cfg.id: self._last_result[i.key]
                for i in instances
                if i.key in self._last_result
            },
        }
