from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from code.config import AppSettings, SourceConfig
from code.keywords import KeywordMatcher
from code.mentions_log import MentionsLog
from code.models import NewsItem
from code.monitor import Monitor, SourceInstance
from code.storage import Storage, make_title_hash


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[int, NewsItem]] = []

    async def notify(self, item: NewsItem, user_id: int) -> int:
        self.sent.append((user_id, item))
        return 1


def make_settings(keywords_path: Path, sources: list[SourceConfig] | None = None) -> AppSettings:
    return AppSettings(
        telegram={"token": "123:TEST"},
        keywords={"file": str(keywords_path)},
        poll_interval_sec=60,
        initial_backfill_hours=0,
        max_item_age_hours=6,
        max_notifications_per_poll=10,
        sources=sources or [],
    )


def make_item(
    *,
    source_id: str = "src",
    uid: str,
    title: str,
    text: str = "",
    age_hours: float = 1,
) -> NewsItem:
    return NewsItem(
        source_id=source_id,
        source_title="Тест",
        source_kind="test",
        uid=uid,
        title=title,
        text=text,
        published_at=datetime.now(timezone.utc) - timedelta(hours=age_hours),
    )


class SourceStub:
    def __init__(self, source_id: str) -> None:
        self.id = source_id
        self.title = source_id


def rss_cfg(source_id: str = "src") -> SourceConfig:
    return SourceConfig(id=source_id, type="rss", title="Тест", url="https://example.com/rss")


def instance_for(user_id: int, source_id: str = "src") -> SourceInstance:
    return SourceInstance(
        user_id=user_id,
        cfg=rss_cfg(source_id),
        source=SourceStub(source_id),  # type: ignore[arg-type]
        key=f"{user_id}:{source_id}",
    )


async def setup_storage(workdir: Path) -> Storage:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    return storage


@pytest.mark.asyncio
async def test_first_poll_is_silent_baseline(workdir: Path, keywords_file: Path) -> None:
    """Первый опрос источника только запоминает состояние — прошлое не приходит."""
    storage = await setup_storage(workdir)
    try:
        settings = make_settings(keywords_file)
        notifier = FakeNotifier()
        monitor = Monitor(settings, storage, notifier)
        await storage.touch_user(1)
        await storage.set_bot_started(1)
        await storage.add_keyword(1, "дефолт")

        fresh = make_item(uid="1", title="дефолт провела встречу", age_hours=2)
        archived = make_item(uid="2", title="дефолт: итоги года", age_hours=30)
        irrelevant = make_item(uid="3", title="Погода в Москве", age_hours=1)
        await monitor._process_items(instance_for(1), [fresh, archived, irrelevant])

        assert notifier.sent == []
        assert await storage.post_exists(1, "src", "1")
        assert await storage.post_exists(1, "src", "2")

        new = make_item(uid="4", title="дефолт: срочная новость", age_hours=0.2)
        await monitor._process_items(instance_for(1), [fresh, archived, new])
        assert [(uid, item.uid) for uid, item in notifier.sent] == [(1, "4")]

        await monitor._process_items(instance_for(1), [fresh, archived, new])
        assert len(notifier.sent) == 1
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_stale_material_is_not_notified(workdir: Path, keywords_file: Path) -> None:
    storage = await setup_storage(workdir)
    try:
        settings = make_settings(keywords_file)
        notifier = FakeNotifier()
        monitor = Monitor(settings, storage, notifier)
        await storage.touch_user(1)
        await storage.set_bot_started(1)
        await storage.add_keyword(1, "дефолт")

        await monitor._process_items(instance_for(1), [make_item(uid="base", title="Разминка")])
        await monitor._process_items(
            instance_for(1),
            [make_item(uid="old", title="дефолт: новость недельной давности", age_hours=160)],
        )
        assert notifier.sent == []
        assert await storage.post_exists(1, "src", "old")
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_initial_backfill_sends_recent_history(
    workdir: Path, keywords_file: Path
) -> None:
    storage = await setup_storage(workdir)
    try:
        settings = make_settings(keywords_file)
        settings.initial_backfill_hours = 24
        notifier = FakeNotifier()
        monitor = Monitor(settings, storage, notifier)
        await storage.touch_user(1)
        await storage.set_bot_started(1)
        await storage.add_keyword(1, "дефолт")

        fresh = make_item(uid="1", title="дефолт провела встречу", age_hours=2)
        archived = make_item(uid="2", title="дефолт: итоги года", age_hours=30)
        await monitor._process_items(instance_for(1), [fresh, archived])
        assert [item.uid for _, item in notifier.sent] == ["1"]
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_title_dedupe_across_sources(workdir: Path, keywords_file: Path) -> None:
    storage = await setup_storage(workdir)
    try:
        settings = make_settings(keywords_file)
        notifier = FakeNotifier()
        monitor = Monitor(settings, storage, notifier)
        await storage.touch_user(1)
        await storage.set_bot_started(1)
        await storage.add_keyword(1, "дефолт")

        title = "дефолт предложила единое окно информации на случай кризиса"
        await monitor._process_items(instance_for(1, "first"), [make_item(source_id="first", uid="warm", title="Разминка")])
        await monitor._process_items(instance_for(1, "second"), [make_item(source_id="second", uid="warm", title="Разминка")])
        await monitor._process_items(instance_for(1, "first"), [make_item(source_id="first", uid="a", title=title)])
        await monitor._process_items(instance_for(1, "second"), [make_item(source_id="second", uid="b", title=title)])
        assert len(notifier.sent) == 1
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_users_have_independent_keywords(workdir: Path, keywords_file: Path) -> None:
    storage = await setup_storage(workdir)
    try:
        settings = make_settings(keywords_file)
        notifier = FakeNotifier()
        monitor = Monitor(settings, storage, notifier)
        await storage.touch_user(1)
        await storage.set_bot_started(1)
        await storage.touch_user(2)
        await storage.set_bot_started(2)
        await storage.add_keyword(1, "дефолт")
        await storage.add_keyword(2, "арест")

        item = make_item(source_id="src", uid="1", title="дефолт эмитента", age_hours=0.1)
        await monitor._process_items(instance_for(1), [make_item(uid="base1", title="Разминка")])
        await monitor._process_items(instance_for(2), [make_item(uid="base2", title="Разминка")])
        await monitor._process_items(instance_for(1), [make_item(uid="m", title="дефолт эмитента", age_hours=0.1)])
        await monitor._process_items(instance_for(2), [make_item(uid="m", title="дефолт эмитента", age_hours=0.1)])

        assert [(uid, item.uid) for uid, item in notifier.sent] == [(1, "m")]
        # пост сохранён обоим, но совпадение только у первого
        assert await storage.post_exists(2, "src", "m")
        assert await storage.match_count(1) == 1
        assert await storage.match_count(2) == 0
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_defaults_are_seeded(workdir: Path, keywords_file: Path) -> None:
    storage = await setup_storage(workdir)
    try:
        default_source = SourceConfig(
            id="default-rss", type="rss", title="Дефолт", url="https://example.com/rss"
        )
        settings = make_settings(keywords_file, sources=[default_source])
        monitor = Monitor(settings, storage, FakeNotifier())
        await storage.touch_user(1)
        await storage.set_bot_started(1)
        await monitor.ensure_user_defaults(1)

        labels = await storage.keyword_labels(1)
        assert "дефолт" in labels and "ФНС" in labels
        assert [s.id for s in await storage.user_sources(1)] == ["default-rss"]
        user = await storage.get_user(1)
        assert user["defaults_seeded"] == 1
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_pause_blocks_notifications(workdir: Path, keywords_file: Path) -> None:
    storage = await setup_storage(workdir)
    try:
        settings = make_settings(keywords_file)
        notifier = FakeNotifier()
        monitor = Monitor(settings, storage, notifier)
        await storage.touch_user(1)
        await storage.set_bot_started(1)
        await storage.add_keyword(1, "дефолт")
        await monitor.set_paused(1, True)

        delivered = await monitor.handle_chat_message(
            chat_id=-100123,
            chat_title="Чат",
            message_id=1,
            text="дефолт",
            date=datetime.now(timezone.utc),
            username=None,
        )
        assert delivered == 0
        assert not notifier.sent
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_telegram_chat_per_user(workdir: Path, keywords_file: Path) -> None:
    from code.sources.telegram_bot import TelegramSource

    storage = await setup_storage(workdir)
    try:
        settings = make_settings(keywords_file)
        notifier = FakeNotifier()
        monitor = Monitor(settings, storage, notifier)
        await storage.touch_user(1)
        await storage.set_bot_started(1)
        await storage.add_keyword(1, "дефолт")

        cfg = SourceConfig(
            id="chat", type="telegram", title="Чат", chat_id="@GoodBonds"
        )
        monitor._instances["1:chat"] = SourceInstance(
            user_id=1, cfg=cfg, source=TelegramSource(cfg, settings), key="1:chat"
        )
        delivered = await monitor.handle_chat_message(
            chat_id=-100123,
            chat_title="Чат",
            message_id=10,
            text="дефолт эмитента обсуждают",
            date=datetime.now(timezone.utc),
            username="GoodBonds",
            author="Иван Петров",
            thread_label="ветка #77",
        )
        assert delivered == 1
        assert len(notifier.sent) == 1
        rows = await storage.recent_posts(1, limit=1)
        assert rows[0]["author"] == "Иван Петров"
        assert "ветка #77" in rows[0]["source_title"]

        again = await monitor.handle_chat_message(
            chat_id=-100123,
            chat_title="Чат",
            message_id=10,
            text="дефолт эмитента обсуждают",
            date=datetime.now(timezone.utc),
            username="GoodBonds",
        )
        assert again == 0
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_collect_digest_uses_user_history(workdir: Path, keywords_file: Path) -> None:
    storage = await setup_storage(workdir)
    try:
        settings = make_settings(keywords_file)
        monitor = Monitor(settings, storage, FakeNotifier())
        await storage.touch_user(1)
        await storage.set_bot_started(1)
        await storage.add_keyword(1, "дефолт")
        matcher = await monitor.matcher_for(1)

        fresh = make_item(uid="1", title="дефолт: свежая новость", age_hours=2)
        await storage.save_post(1, fresh, ["дефолт"], matcher.lemmatize(fresh.search_text()))
        old = make_item(uid="2", title="дефолт: старое", age_hours=40)
        await storage.save_post(1, old, ["дефолт"], matcher.lemmatize(old.search_text()))

        items = await monitor.collect_digest(1, 24)
        assert [item.uid for item in items] == ["1"]
        assert items[0].matched == ["дефолт"]
        assert items[0].source_title == "Тест"
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_search_posts_for_user(workdir: Path, keywords_file: Path) -> None:
    storage = await setup_storage(workdir)
    try:
        settings = make_settings(keywords_file)
        monitor = Monitor(settings, storage, FakeNotifier())
        await storage.touch_user(1)
        await storage.set_bot_started(1)
        await storage.add_keyword(1, "дефолт")
        matcher = await monitor.matcher_for(1)

        article = make_item(uid="1", title="Дефолты эмитентов")
        article.text = "подробности"
        await storage.save_post(1, article, ["дефолт"], matcher.lemmatize(article.search_text()))
        other = make_item(uid="2", title="Погода")
        await storage.save_post(1, other, [], matcher.lemmatize(other.search_text()))

        items = await monitor.search_posts(1, "дефолт", limit=5)
        assert [item.uid for item in items] == ["1"]
        assert await monitor.search_posts(1, "погода", matches_only=True) == []
    finally:
        await storage.close()

class FlakyNotifier(FakeNotifier):
    def __init__(self, fail_times: int = 0) -> None:
        super().__init__()
        self.fail_times = fail_times

    async def notify(self, item: NewsItem, user_id: int) -> int:
        if self.fail_times > 0:
            self.fail_times -= 1
            return 0
        return await super().notify(item, user_id)


@pytest.mark.asyncio
async def test_notification_limit_is_lossless(workdir: Path, keywords_file: Path) -> None:
    storage = await setup_storage(workdir)
    try:
        settings = make_settings(keywords_file)
        settings.max_notifications_per_poll = 1
        notifier = FakeNotifier()
        monitor = Monitor(settings, storage, notifier)
        await storage.touch_user(1)
        await storage.set_bot_started(1)
        await storage.add_keyword(1, "дефолт")

        await monitor._process_items(instance_for(1), [make_item(uid="warm", title="Разминка")])
        first = make_item(uid="m1", title="дефолт: важное событие недели", age_hours=0.2)
        second = make_item(uid="m2", title="дефолт: ещё одно событие недели", age_hours=0.1)
        await monitor._process_items(instance_for(1), [first, second])

        assert len(notifier.sent) == 1
        pending = await storage.pending_notifications(user_id=1)
        assert len(pending) == 1
        assert pending[0]["uid"] in {"m1", "m2"}
        assert await storage.is_title_seen(1, make_title_hash(notifier.sent[0][1].title)) is True

        # следующий цикл досылает оставшееся, даже если новых материалов нет
        await monitor._process_items(instance_for(1), [first, second])
        assert len(notifier.sent) == 2
        assert await storage.pending_notifications(user_id=1) == []
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_failed_notification_is_retried(workdir: Path, keywords_file: Path) -> None:
    storage = await setup_storage(workdir)
    try:
        settings = make_settings(keywords_file)
        notifier = FlakyNotifier(fail_times=1)
        monitor = Monitor(settings, storage, notifier)
        await storage.touch_user(1)
        await storage.set_bot_started(1)
        await storage.add_keyword(1, "дефолт")
        await monitor._process_items(instance_for(1), [make_item(uid="warm", title="Разминка")])

        item = make_item(uid="m", title="дефолт: сбой при отправке", age_hours=0.1)
        await monitor._process_items(instance_for(1), [item])
        assert notifier.sent == []
        assert len(await storage.pending_notifications(user_id=1)) == 1

        await monitor._process_items(instance_for(1), [])
        assert len(notifier.sent) == 1
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_not_started_user_gets_pending_after_start(
    workdir: Path, keywords_file: Path
) -> None:
    storage = await setup_storage(workdir)
    try:
        settings = make_settings(keywords_file)
        notifier = FakeNotifier()
        monitor = Monitor(settings, storage, notifier)
        await storage.touch_user(1)
        await storage.add_keyword(1, "дефолт")
        await monitor._process_items(instance_for(1), [make_item(uid="warm", title="Разминка")])

        item = make_item(uid="m", title="дефолт: пользователь ещё не открывал чат", age_hours=0.1)
        await monitor._process_items(instance_for(1), [item])
        assert notifier.sent == []
        # очередь существует, но для ещё не открывшего чат не выбирается
        assert await storage.pending_notifications(user_id=1) == []

        await storage.set_bot_started(1)
        await monitor._process_items(instance_for(1), [])
        assert len(notifier.sent) == 1
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_mentions_log_receives_matches_once(workdir: Path, keywords_file: Path) -> None:
    storage = await setup_storage(workdir)
    try:
        settings = make_settings(keywords_file)
        notifier = FakeNotifier()
        log = MentionsLog(workdir / "mentions.jsonl", workdir / "mentions.csv")
        monitor = Monitor(settings, storage, notifier, mentions_log=log)
        for user_id in (1, 2):
            await storage.touch_user(user_id)
            await storage.set_bot_started(user_id)
            await storage.add_keyword(user_id, "дефолт")

        item = NewsItem(
            source_id="src",
            source_title="Тест",
            source_kind="test",
            uid="shared",
            title="дефолт: общая новость",
            author="Иван Петров",
        )
        item.published_at = datetime.now(timezone.utc) - timedelta(minutes=5)

        await monitor._process_items(instance_for(1), [make_item(uid="warm1", title="Разминка")])
        await monitor._process_items(instance_for(2), [make_item(uid="warm2", title="Разминка")])
        await monitor._process_items(instance_for(1), [item])
        await monitor._process_items(instance_for(2), [item])

        lines = (workdir / "mentions.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        assert "Иван Петров" in lines[0]
        assert "дефолт" in lines[0]
        rows = await storage.recent_posts(1, limit=1)
        assert rows[0]["author"] == "Иван Петров"
    finally:
        await storage.close()

@pytest.mark.asyncio
async def test_bot_only_does_not_start_source_pollers(
    workdir: Path, keywords_file: Path
) -> None:
    storage = await setup_storage(workdir)
    try:
        default_source = SourceConfig(
            id="rss-1", type="rss", title="Лента", url="https://example.com/rss"
        )
        settings = make_settings(keywords_file)
        await storage.touch_user(1)
        await storage.set_bot_started(1)
        await storage.add_keyword(1, "дефолт")
        await storage.add_user_source(1, default_source)

        bot_only = Monitor(settings, storage, FakeNotifier(), poll_non_telegram=False)
        await bot_only.start()
        try:
            assert bot_only._tasks == {}
            assert len(bot_only._instances) == 1
        finally:
            await bot_only.stop()

        collector = Monitor(settings, storage, FakeNotifier(), poll_non_telegram=True)
        await collector.start()
        try:
            assert len(collector._tasks) == 1
        finally:
            await collector.stop()
    finally:
        await storage.close()
