from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from code.config import SourceConfig
from code.keywords import KeywordMatcher
from code.models import NewsItem
from code.storage import Storage, make_title_hash


def _item(source_id: str, uid: str, title: str) -> NewsItem:
    return NewsItem(
        source_id=source_id,
        source_title="Тест",
        source_kind="test",
        uid=uid,
        title=title,
    )


def _source(source_id: str = "s1", url: str = "https://example.com/rss") -> SourceConfig:
    return SourceConfig(id=source_id, type="rss", title="Лента", url=url)


@pytest.mark.asyncio
async def test_users_are_separate(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        await storage.touch_user(1, "one", "Первый")
        await storage.touch_user(2, "two", "Второй")
        assert await storage.user_ids() == [1, 2]
        assert (await storage.get_user(1))["username"] == "one"

        await storage.set_user_paused(1, True)
        assert await storage.is_user_paused(1)
        assert not await storage.is_user_paused(2)
        await storage.set_user_paused(1, False)
        await storage.mark_defaults_seeded(1)
        assert (await storage.get_user(1))["defaults_seeded"] == 1
        assert (await storage.get_user(2))["defaults_seeded"] == 0
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_keywords_are_personal(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        await storage.add_keyword(1, "дефолт")
        await storage.add_keyword(1, "ФНС")
        await storage.add_keyword(2, "арест")

        assert await storage.keyword_labels(1) == ["дефолт", "ФНС"]
        assert await storage.keyword_labels(2) == ["арест"]
        assert await storage.keyword_count(1) == 2

        # дубль в рамках пользователя, но не в рамках другого
        assert not await storage.add_keyword(1, "дефолт")
        assert await storage.add_keyword(2, "дефолт")

        # удаление у первого не трогает второго
        assert await storage.remove_keyword(1, "дефолт")
        assert "дефолт" not in await storage.keyword_labels(1)
        assert "дефолт" in await storage.keyword_labels(2)

        # сид только если слов ещё нет
        await storage.add_keyword(3, "банкротство")
        assert await storage.seed_keywords(3, ["дефолт", "арест"]) == 0
        assert await storage.seed_keywords(4, ["дефолт", "арест"]) == 2
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_sources_are_personal(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        assert await storage.add_user_source(1, _source("s1"))
        assert await storage.add_user_source(2, _source("s2", "https://example.com/2.xml"))
        assert not await storage.add_user_source(1, _source("s1"))  # обновление, не новое

        assert [s.id for s in await storage.user_sources(1)] == ["s1"]
        assert [s.id for s in await storage.user_sources(2)] == ["s2"]
        assert await storage.user_source_count(1) == 1

        assert await storage.remove_user_source(1, "s1")
        assert await storage.user_sources(1) == []
        assert [s.id for s in await storage.user_sources(2)] == ["s2"]
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_posts_are_personal(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        assert not await storage.post_exists(1, "s1", "u1")
        await storage.save_post(1, _item("s1", "u1", "дефолт эмитента"), ["дефолт"], "дефолт эмитент")
        await storage.save_post(2, _item("s1", "u1", "дефолт эмитента"), ["дефолт"], "дефолт эмитент")
        assert await storage.post_exists(1, "s1", "u1")
        assert await storage.post_count(1) == 1
        assert await storage.post_count(2) == 1

        # повтор у пользователя не создаёт дубль
        await storage.save_post(1, _item("s1", "u1", "дефолт эмитента"), ["дефолт"], "дефолт эмитент")
        assert await storage.post_count(1) == 1
        assert await storage.match_count(1) == 1

        await storage.mark_notified(1, "s1", "u1")
        rows = await storage.recent_posts(1, limit=5, matches_only=True)
        assert rows[0]["notified"] is True
        assert rows[0]["matched"] == ["дефолт"]
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_search_posts_is_personal(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    matcher = KeywordMatcher(entries=["дефолт"])
    try:
        article = _item("src", "1", "Дефолты в 2027 году")
        article.text = "Эмитент предупредил о рисках"
        await storage.save_post(1, article, ["дефолт"], matcher.lemmatize(article.search_text()))
        other = _item("src", "2", "Погода в Москве")
        other.text = "Сегодня солнечно"
        await storage.save_post(2, other, [], matcher.lemmatize(other.search_text()))

        tokens = matcher.lemmatize_tokens("дефолт")
        rows = await storage.search_posts(1, tokens, limit=10)
        assert [row["uid"] for row in rows] == ["1"]
        assert await storage.search_posts(2, tokens, limit=10) == []

        tokens = matcher.lemmatize_tokens("погода")
        assert await storage.search_posts(2, tokens, limit=10, matches_only=True) == []
        assert len(await storage.search_posts(2, tokens, limit=10)) == 1
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_title_dedupe_is_personal(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        first = make_title_hash("дефолт предложила единое окно информации")
        second = make_title_hash("дефолт  предложила единое окно информации!")
        assert first == second
        assert not await storage.is_title_seen(1, first)
        await storage.mark_title_seen(1, first)
        assert await storage.is_title_seen(1, second)
        assert not await storage.is_title_seen(2, first)
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_matches_since_is_personal(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        now = datetime.now(timezone.utc)
        fresh = _item("src", "1", "дефолт: свежая новость")
        fresh.published_at = now - timedelta(hours=2)
        old = _item("src", "2", "дефолт: прошлогодняя новость")
        old.published_at = now - timedelta(days=300)

        await storage.save_post(1, fresh, ["дефолт"])
        await storage.save_post(1, old, ["дефолт"])
        await storage.save_post(2, fresh, ["дефолт"])

        rows = await storage.matches_since(1, now - timedelta(hours=24))
        assert [row["uid"] for row in rows] == ["1"]
        assert rows[0]["matched"] == ["дефолт"]
        assert rows[0]["is_match"] is True
        assert len(await storage.matches_since(2, now - timedelta(hours=24))) == 1
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_record_poll_and_state(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        await storage.record_poll("1:src", ok=True, fetched=5, matched=2)
        await storage.record_poll("1:src", ok=False, fetched=0, matched=0, error="timeout")
        await storage.record_poll("2:src", ok=True, fetched=7, matched=1)
        stats = await storage.source_stats()
        assert stats["1:src"]["fetched_total"] == 5
        assert stats["1:src"]["matched_total"] == 2
        assert stats["1:src"]["last_error"] == "timeout"

        await storage.set_state("paused", "1")
        assert await storage.get_state("paused") == "1"
        assert await storage.totals(1) == {"fetched": 5, "matched": 2}
        assert await storage.totals(2) == {"fetched": 7, "matched": 1}
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_author_bot_started_and_pending_queue(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        await storage.touch_user(1)
        item = _item("src", "1", "АВО провела встречу")
        item.author = "Иван Петров"
        first_id = await storage.save_post(1, item, ["АВО"])
        second_id = await storage.save_post(1, item, ["АВО"])
        assert first_id == second_id > 0

        rows = await storage.recent_posts(1, limit=1)
        assert rows[0]["author"] == "Иван Петров"
        assert await storage.is_bot_started(1) is False
        assert await storage.pending_notifications(user_id=1) == []

        await storage.set_bot_started(1)
        assert await storage.is_bot_started(1) is True
        pending = await storage.pending_notifications(user_id=1)
        assert [row["uid"] for row in pending] == ["1"]

        await storage.set_user_paused(1, True)
        assert await storage.pending_notifications(user_id=1) == []

        await storage.set_bot_started(1)  # снимает паузу и помечает чат открытым
        assert await storage.is_user_paused(1) is False
        assert len(await storage.pending_notifications(user_id=1)) == 1

        await storage.mark_notified(1, "src", "1")
        assert await storage.pending_notifications(user_id=1) == []
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_cleanup_keeps_matches(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        matched = _item("src", "1", "дефолт: важное")
        plain = _item("src", "2", "Ненужное")
        await storage.save_post(1, matched, ["дефолт"])
        await storage.save_post(1, plain, [])
        await storage.db.execute("UPDATE posts SET found_at = '2000-01-01T00:00:00+00:00'")
        await storage.db.commit()

        removed = await storage.cleanup_history(30)
        assert removed == 1
        assert await storage.match_count(1) == 1
        assert await storage.post_exists(1, "src", "1")
        assert not await storage.post_exists(1, "src", "2")
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_migration_from_global_schema(workdir: Path) -> None:
    import sqlite3

    path = workdir / "old.sqlite3"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            last_name TEXT,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            events_count INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE subscriptions (
            chat_id INTEGER PRIMARY KEY,
            chat_type TEXT,
            title TEXT,
            added_by INTEGER,
            added_at TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE keywords (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phrase TEXT NOT NULL,
            normalized TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL DEFAULT 'keyword',
            created_by INTEGER,
            created_at TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_id TEXT NOT NULL,
            source_title TEXT,
            source_kind TEXT,
            uid TEXT NOT NULL,
            title TEXT,
            text TEXT,
            search_text TEXT NOT NULL DEFAULT '',
            url TEXT,
            published_at TEXT,
            found_at TEXT NOT NULL,
            matched TEXT NOT NULL DEFAULT '[]',
            is_match INTEGER NOT NULL DEFAULT 0,
            notified INTEGER NOT NULL DEFAULT 0,
            notified_at TEXT,
            UNIQUE (source_id, uid)
        );
        CREATE TABLE seen_titles (
            title_hash TEXT PRIMARY KEY,
            seen_at TEXT NOT NULL
        );

        INSERT INTO subscriptions (chat_id, title, added_at, active)
            VALUES (111, 'User', '2026-12-13T10:00:00+00:00', 1);
        INSERT INTO subscriptions (chat_id, title, added_at, active)
            VALUES (-100, 'Group', '2026-12-13T10:00:00+00:00', 1);
        INSERT INTO keywords (phrase, normalized, kind, created_at, active)
            VALUES ('дефолт', 'дефолт', 'keyword', '2026-12-13T10:00:00+00:00', 1);
        INSERT INTO posts (source_id, uid, title, url, matched, published_at, found_at, is_match)
            VALUES ('src', '1', 'дефолт: старое', 'https://example.com/1',
                    '["дефолт"]', '2026-12-13T09:00:00+00:00', '2026-12-13T10:00:00+00:00', 1);
        INSERT INTO posts (source_id, uid, title, found_at, matched)
            VALUES ('src', '2', 'Просто новость', '2026-12-13T10:00:00+00:00', '[]');
        INSERT INTO seen_titles VALUES ('hash1', '2026-12-13T10:00:00+00:00');
        """
    )
    conn.commit()
    conn.close()

    storage = Storage(path)
    await storage.connect()
    try:
        assert await storage.user_ids() == [111]
        assert await storage.keyword_labels(111) == ["дефолт"]
        assert await storage.post_exists(111, "src", "1")
        assert await storage.post_exists(111, "src", "2")
        assert await storage.match_count(111) == 1
        assert await storage.is_title_seen(111, "hash1")
        assert await storage.is_bot_started(111) is True
        rows = await storage.recent_posts(111, limit=10, matches_only=True)
        assert rows[0]["title"] == "дефолт: старое"
        assert rows[0]["author"] == ""
        cursor = await storage.db.execute("SELECT author FROM posts WHERE user_id = 111 LIMIT 1")
        assert (await cursor.fetchone())["author"] == ""
        cursor = await storage.db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name IN ('subscribers', 'keywords')"
        )
        assert await cursor.fetchall() == []
        # search_text перенесён из старой таблицы
        cursor = await storage.db.execute(
            "SELECT search_text FROM posts WHERE user_id = 111 AND uid = '1'"
        )
        assert (await cursor.fetchone())["search_text"] == ""
    finally:
        await storage.close()

@pytest.mark.asyncio
async def test_source_selectors_roundtrip(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        await storage.touch_user(1)
        cfg = SourceConfig(
            id="forum",
            type="forum",
            title="Форум",
            url="https://example.com/forum",
            item_selector=".post",
            title_selector=".title",
            text_selector=".body",
            author_selector=".author",
            link_selector="a",
            date_selector="time",
        )
        await storage.add_user_source(1, cfg)
        loaded = (await storage.user_sources(1))[0]
        assert loaded.item_selector == ".post"
        assert loaded.title_selector == ".title"
        assert loaded.text_selector == ".body"
        assert loaded.author_selector == ".author"
        assert loaded.link_selector == "a"
        assert loaded.date_selector == "time"

        pulse = SourceConfig(id="pulse", type="pulse", title="Пульс", username="ivan")
        await storage.add_user_source(1, pulse)
        pulse_loaded = [s for s in await storage.user_sources(1) if s.id == "pulse"][0]
        assert pulse_loaded.type == "pulse"
        assert pulse_loaded.username == "ivan"
    finally:
        await storage.close()
