from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from bot.config import AppSettings
from bot.keywords import KeywordMatcher
from bot.models import NewsItem
from bot.monitor import Monitor
from bot.storage import Storage


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[NewsItem] = []

    async def notify(self, item: NewsItem) -> int:
        self.sent.append(item)
        return 1


def make_settings(keywords_path: Path) -> AppSettings:
    return AppSettings(
        telegram={"token": "123:TEST"},
        keywords={"file": str(keywords_path)},
        poll_interval_sec=60,
        initial_backfill_hours=0,
        max_item_age_hours=6,
        max_notifications_per_poll=10,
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


@pytest.mark.asyncio
async def test_first_poll_is_silent_baseline(workdir: Path, keywords_file: Path) -> None:
    """Первый опрос источника только запоминает состояние — прошлое не приходит."""
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        settings = make_settings(keywords_file)
        matcher = KeywordMatcher(keywords_file)
        notifier = FakeNotifier()
        monitor = Monitor(settings, storage, matcher, notifier, [])
        source = SourceStub("src")

        fresh = make_item(uid="1", title="дефолт провела встречу", age_hours=2)
        archived = make_item(uid="2", title="дефолт: итоги года", age_hours=30)
        irrelevant = make_item(uid="3", title="Погода в Москве", age_hours=1)
        await monitor._process_items(source, [fresh, archived, irrelevant])

        assert notifier.sent == []
        assert await storage.post_exists("src", "1")
        assert await storage.post_exists("src", "2")

        # после базового снимка присылается только новый материал
        new = make_item(uid="4", title="дефолт: срочная новость", age_hours=0.2)
        await monitor._process_items(source, [fresh, archived, new])
        assert [item.uid for item in notifier.sent] == ["4"]

        # повторная выдача не дублируется
        await monitor._process_items(source, [fresh, archived, new])
        assert len(notifier.sent) == 1
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_stale_material_is_not_notified(workdir: Path, keywords_file: Path) -> None:
    """Материал старше max_item_age_hours не присылается даже впервые увиденный."""
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        settings = make_settings(keywords_file)  # окно свежести — 6 часов
        matcher = KeywordMatcher(keywords_file)
        notifier = FakeNotifier()
        monitor = Monitor(settings, storage, matcher, notifier, [])
        source = SourceStub("src")

        await monitor._process_items(source, [make_item(uid="base", title="Разминка")])
        await monitor._process_items(
            source, [make_item(uid="old", title="дефолт: новость недельной давности", age_hours=160)]
        )
        assert notifier.sent == []
        assert await storage.post_exists("src", "old")
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_initial_backfill_sends_recent_history(
    workdir: Path, keywords_file: Path
) -> None:
    """Если явно включить initial_backfill_hours, первый опрос пришлёт свежее окно."""
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        settings = make_settings(keywords_file)
        settings.initial_backfill_hours = 24
        matcher = KeywordMatcher(keywords_file)
        notifier = FakeNotifier()
        monitor = Monitor(settings, storage, matcher, notifier, [])

        fresh = make_item(uid="1", title="дефолт провела встречу", age_hours=2)
        archived = make_item(uid="2", title="дефолт: итоги года", age_hours=30)
        await monitor._process_items(SourceStub("src"), [fresh, archived])
        assert [item.uid for item in notifier.sent] == ["1"]
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_title_dedupe_across_sources(workdir: Path, keywords_file: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        settings = make_settings(keywords_file)
        matcher = KeywordMatcher(keywords_file)
        notifier = FakeNotifier()
        monitor = Monitor(settings, storage, matcher, notifier, [])

        title = "дефолт предложила единое окно информации на случай дефолта"
        # первый опрос каждого источника — базовый, он молчит
        await monitor._process_items(
            SourceStub("first"), [make_item(source_id="first", uid="warm", title="Разминка")]
        )
        await monitor._process_items(
            SourceStub("second"), [make_item(source_id="second", uid="warm", title="Разминка")]
        )

        await monitor._process_items(
            SourceStub("first"), [make_item(source_id="first", uid="a", title=title)]
        )
        await monitor._process_items(
            SourceStub("second"), [make_item(source_id="second", uid="b", title=title)]
        )
        assert len(notifier.sent) == 1
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_telegram_message_flow(workdir: Path, keywords_file: Path) -> None:
    from bot.config import SourceConfig
    from bot.sources.telegram_bot import TelegramSource

    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        settings = make_settings(keywords_file)
        matcher = KeywordMatcher(keywords_file)
        notifier = FakeNotifier()
        source = TelegramSource(
            SourceConfig(id="chat", type="telegram", title="Good Bonds", chat_id="@GoodBonds"),
            settings,
        )
        monitor = Monitor(settings, storage, matcher, notifier, [source])

        delivered = await monitor.handle_message(
            source,
            chat_id=-100123,
            chat_title="Good Bonds",
            message_id=10,
            text="дефолт готовит обращение в ЦБ",
            date=datetime.now(timezone.utc),
            username="GoodBonds",
        )
        assert delivered
        assert len(notifier.sent) == 1

        # повторная доставка того же сообщения игнорируется
        again = await monitor.handle_message(
            source,
            chat_id=-100123,
            chat_title="Good Bonds",
            message_id=10,
            text="дефолт готовит обращение в ЦБ",
            date=datetime.now(timezone.utc),
            username="GoodBonds",
        )
        assert not again
        assert len(notifier.sent) == 1
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_pause_blocks_notifications(workdir: Path, keywords_file: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        settings = make_settings(keywords_file)
        matcher = KeywordMatcher(keywords_file)
        notifier = FakeNotifier()
        monitor = Monitor(settings, storage, matcher, notifier, [])
        await monitor.set_paused(True)
        delivered = await monitor.handle_message(
            _telegram_source(settings),
            chat_id=-100123,
            chat_title="Чат",
            message_id=1,
            text="дефолт",
            date=datetime.now(timezone.utc),
            username=None,
        )
        assert not delivered
        assert not notifier.sent
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_poll_is_deferred_without_subscribers(
    workdir: Path, keywords_file: Path
) -> None:
    """Пока нет подписчиков, источники не опрашиваются — свежее не «сгорает»."""
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        settings = make_settings(keywords_file)
        matcher = KeywordMatcher(keywords_file)
        monitor = Monitor(settings, storage, matcher, FakeNotifier(), [])
        monitor._session = object()  # type: ignore[assignment]

        called = False

        class BoomSource(SourceStub):
            async def fetch(self, session):  # noqa: ANN001, D401
                nonlocal called
                called = True
                return []

        assert await monitor.poll_source(BoomSource("src")) == 0  # type: ignore[arg-type]
        assert not called

        await storage.add_subscriber(-1001, "Чат")
        assert await monitor.poll_source(BoomSource("src")) == 0  # type: ignore[arg-type]
        assert called
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_collect_digest_uses_history(workdir: Path, keywords_file: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        settings = make_settings(keywords_file)
        matcher = KeywordMatcher(keywords_file)
        monitor = Monitor(settings, storage, matcher, FakeNotifier(), [])

        fresh = make_item(uid="1", title="дефолт: свежая новость", age_hours=2)
        await storage.save_post(fresh, ["дефолт"], search_text=matcher.lemmatize(fresh.search_text()))
        old = make_item(uid="2", title="дефолт: старое", age_hours=40)
        await storage.save_post(old, ["дефолт"], search_text=matcher.lemmatize(old.search_text()))

        items = await monitor.collect_digest(24)
        assert [item.uid for item in items] == ["1"]
        assert items[0].matched == ["дефолт"]
        assert items[0].source_title == "Тест"
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_process_stores_all_posts_for_search(
    workdir: Path, keywords_file: Path
) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        settings = make_settings(keywords_file)
        matcher = KeywordMatcher(keywords_file)
        monitor = Monitor(settings, storage, matcher, FakeNotifier(), [])
        source = SourceStub("src")

        await monitor._process_items(source, [make_item(uid="base", title="Разминка")])
        await monitor._process_items(
            source,
            [
                make_item(uid="m", title="дефолт провела встречу", text="подробности"),
                make_item(uid="p", title="Погода в Москве", text="солнечно"),
            ],
        )
        # в базу попали оба поста, совпадение помечено
        assert await storage.post_count() == 3
        assert await storage.match_count() == 1
        rows = await storage.search_posts(matcher.lemmatize_tokens("погода"), limit=5)
        assert [row["uid"] for row in rows] == ["p"]
        assert rows[0]["is_match"] is False
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_add_remove_keyword_updates_matcher(
    workdir: Path, keywords_file: Path
) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        settings = make_settings(keywords_file)
        matcher = KeywordMatcher(entries=[])
        monitor = Monitor(settings, storage, matcher, FakeNotifier(), [])

        assert await monitor.add_keyword("дефолт Капитал", user_id=7)
        assert "дефолт Капитал" in matcher.labels()
        assert await storage.keyword_labels() == ["дефолт Капитал"]

        assert await monitor.remove_keyword("дефолт капитал")
        assert "дефолт Капитал" not in matcher.labels()
        assert await storage.keyword_labels() == []
    finally:
        await storage.close()


def _telegram_source(settings: AppSettings):
    from bot.config import SourceConfig
    from bot.sources.telegram_bot import TelegramSource

    return TelegramSource(
        SourceConfig(id="chat", type="telegram", title="Чат", chat_id="-100123"), settings
    )
