from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from bot.keywords import KeywordMatcher
from bot.models import NewsItem
from bot.storage import Storage, make_title_hash


def _item(source_id: str, uid: str, title: str) -> NewsItem:
    return NewsItem(
        source_id=source_id,
        source_title="Тест",
        source_kind="test",
        uid=uid,
        title=title,
    )


@pytest.mark.asyncio
async def test_subscriptions(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        assert await storage.add_subscriber(-1001, "Чат", chat_type="supergroup", added_by=42)
        assert not await storage.add_subscriber(-1001, "Чат")
        assert await storage.subscribers() == [-1001]
        assert await storage.subscriber_count() == 1
        assert await storage.remove_subscriber(-1001)
        assert await storage.subscribers() == []
        # повторная подписка снова даёт True
        assert await storage.add_subscriber(-1001, "Чат")
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_users(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        await storage.touch_user(7, "pavel", "Павел", "Иванов")
        await storage.touch_user(7, "pavel_new", "Павел", None)
        assert await storage.user_count() == 1
        assert (await storage.stats())["users"] == 1
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_keywords_crud_and_seed(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        assert await storage.seed_keywords(["дефолт", "!дефолт-банк", "re:\\bдефолт\\b"]) == 3
        # повторный сид не дублирует
        assert await storage.seed_keywords(["дефолт"]) == 0
        assert await storage.keyword_labels() == ["дефолт", "!дефолт-банк", "re:\\bдефолт\\b"]

        assert await storage.add_keyword("дефолт Капитал", created_by=7)
        assert not await storage.add_keyword("дефолт капитал")
        assert "дефолт Капитал" in await storage.keyword_labels()

        assert await storage.remove_keyword("дефолт Капитал")
        assert "дефолт Капитал" not in await storage.keyword_labels()
        # вернуть удалённое слово можно тем же добавлением
        assert await storage.add_keyword("дефолт Капитал")
        kinds = {row["phrase"]: row["kind"] for row in await storage.list_keywords()}
        assert kinds["!дефолт-банк"] == "exclusion"
        assert kinds["re:\\bдефолт\\b"] == "regex"
        assert kinds["дефолт"] == "keyword"
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_posts_dedupe_and_notified(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        assert not await storage.post_exists("src", "1")
        await storage.save_post(_item("src", "1", "дефолт провела встречу"), ["дефолт"], "дефолт провести встреча")
        assert await storage.post_exists("src", "1")
        assert not await storage.post_exists("other", "1")
        # повтор не создаёт вторую запись
        await storage.save_post(_item("src", "1", "дефолт провела встречу"), ["дефолт"], "дефолт провести встреча")
        assert await storage.post_count() == 1
        assert await storage.match_count() == 1

        await storage.mark_notified("src", "1")
        rows = await storage.recent_posts(limit=5, matches_only=True)
        assert rows[0]["notified"] is True
        assert rows[0]["matched"] == ["дефолт"]
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_search_posts_by_lemmas(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    matcher = KeywordMatcher(entries=["дефолт"])
    try:
        article = _item("src", "1", "Дефолты в 2027 году")
        article.text = "технический дефолт предупредила о рисках"
        await storage.save_post(article, ["технический дефолт"], matcher.lemmatize(article.search_text()))
        other = _item("src", "2", "Погода в Москве")
        other.text = "Сегодня солнечно и тепло"
        await storage.save_post(other, [], matcher.lemmatize(other.search_text()))

        tokens = matcher.lemmatize_tokens("дефолт")
        rows = await storage.search_posts(tokens, limit=10)
        assert [row["uid"] for row in rows] == ["1"]

        # поиск только по упоминаниям исключает не-совпадение
        tokens = matcher.lemmatize_tokens("погода")
        assert await storage.search_posts(tokens, limit=10, matches_only=True) == []
        assert len(await storage.search_posts(tokens, limit=10, matches_only=False)) == 1
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_title_dedupe(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        first = make_title_hash("дефолт предложила единое окно информации")
        second = make_title_hash("дефолт  предложила единое окно информации!")
        assert first == second
        assert not await storage.is_title_seen(first)
        await storage.mark_title_seen(first)
        assert await storage.is_title_seen(second)
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_matches_since(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        now = datetime.now(timezone.utc)
        fresh = _item("src", "1", "дефолт: свежая новость")
        fresh.published_at = now - timedelta(hours=2)
        old = _item("src", "2", "дефолт: прошлогодняя новость")
        old.published_at = now - timedelta(days=300)

        await storage.save_post(fresh, ["дефолт"])
        await storage.save_post(old, ["дефолт"])

        rows = await storage.matches_since(now - timedelta(hours=24))
        assert [row["uid"] for row in rows] == ["1"]
        assert rows[0]["matched"] == ["дефолт"]
        assert rows[0]["is_match"] is True
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_record_poll_and_state(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        await storage.record_poll("src", ok=True, fetched=5, matched=2)
        await storage.record_poll("src", ok=False, fetched=0, matched=0, error="timeout")
        stats = await storage.source_stats()
        assert stats["src"]["fetched_total"] == 5
        assert stats["src"]["matched_total"] == 2
        assert stats["src"]["last_error"] == "timeout"

        await storage.set_state("paused", "1")
        assert await storage.get_state("paused") == "1"
        assert await storage.totals() == {"fetched": 5, "matched": 2}
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_cleanup_keeps_matches(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        matched = _item("src", "1", "дефолт: важное")
        matched.published_at = datetime.now(timezone.utc) - timedelta(days=400)
        plain = _item("src", "2", "Ненужное")
        plain.published_at = datetime.now(timezone.utc) - timedelta(days=400)
        await storage.save_post(matched, ["дефолт"])
        await storage.save_post(plain, [])
        # состариваем found_at через state-независимый путь: перезаписываем
        await storage.db.execute("UPDATE posts SET found_at = '2000-01-01T00:00:00+00:00'")
        await storage.db.commit()

        removed = await storage.cleanup_history(30)
        assert removed == 1
        assert await storage.match_count() == 1
        assert await storage.post_exists("src", "1")
        assert not await storage.post_exists("src", "2")
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_migration_from_old_schema(workdir: Path) -> None:
    import sqlite3

    path = workdir / "old.sqlite3"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE subscribers (
            chat_id INTEGER PRIMARY KEY,
            title TEXT,
            subscribed_at TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE seen (
            source_id TEXT NOT NULL,
            uid TEXT NOT NULL,
            title TEXT,
            url TEXT,
            matched TEXT,
            published_at TEXT,
            found_at TEXT NOT NULL,
            PRIMARY KEY (source_id, uid)
        );
        INSERT INTO subscribers VALUES (247902004, 'Pavel', '2026-12-13T10:00:00+00:00', 1);
        INSERT INTO seen VALUES ('src', '1', 'дефолт: старое', 'https://example.com/1',
                                 '["дефолт"]', '2026-12-13T09:00:00+00:00', '2026-12-13T10:00:00+00:00');
        INSERT INTO seen VALUES ('src', '2', 'Просто новость', NULL, '[]',
                                 '2026-12-13T09:00:00+00:00', '2026-12-13T10:00:00+00:00');
        """
    )
    conn.commit()
    conn.close()

    storage = Storage(path)
    await storage.connect()
    try:
        assert await storage.subscribers() == [247902004]
        assert await storage.post_exists("src", "1")
        assert await storage.post_exists("src", "2")
        assert await storage.match_count() == 1
        rows = await storage.recent_posts(limit=10, matches_only=True)
        assert rows[0]["title"] == "дефолт: старое"
        # старые таблицы удалены
        cursor = await storage.db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('subscribers', 'seen')"
        )
        assert await cursor.fetchall() == []
        # поисковый индекс пуст — его дозаполняет приложение
        cursor = await storage.db.execute("SELECT COUNT(*) AS n FROM posts WHERE search_text = ''")
        assert (await cursor.fetchone())["n"] == 2
    finally:
        await storage.close()
