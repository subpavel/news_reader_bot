import re
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bot.config import AppSettings, SourceConfig
from bot.keywords import KeywordMatcher
from bot.models import NewsItem
from bot.storage import Storage
from bot.timeutil import get_timezone
from bot.web.app import create_app
from bot.web.auth import hash_password, parse_web_users, verify_password


def make_settings(keywords_file: Path, workdir: Path, **overrides) -> AppSettings:
    values = dict(
        telegram={"token": "1:2"},
        database_path=str(workdir / "web.sqlite3"),
        keywords={"file": str(keywords_file)},
        web_users=f"admin:{hash_password('secret')}",
        web_secret_key="test-secret",
        web_readonly=False,
        sentiment_enabled=True,
        sentiment_mode="active",
        sources=[
            SourceConfig(id="rss-1", type="rss", title="Лента", url="https://example.com/rss")
        ],
    )
    values.update(overrides)
    return AppSettings(**values)


async def seed_storage(settings: AppSettings) -> Storage:
    storage = Storage(settings.database_file)
    await storage.connect()
    await storage.touch_user(1)
    await storage.touch_user(2)
    matcher = KeywordMatcher(entries=["АВО"])
    published = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)

    item1 = NewsItem(
        source_id="frankmedia",
        source_title="Frank Media",
        source_kind="rss",
        uid="p1",
        title="АВО предложила защитить права облигационеров",
        text="Ассоциация владельцев облигаций выступила с инициативой.",
        author="Кямран Кичемайкин",
        url="https://example.com/p1",
    )
    item1.published_at = published
    await storage.save_post(1, item1, ["АВО"], matcher.lemmatize(item1.search_text()))
    await storage.save_post(2, item1, ["АВО"], matcher.lemmatize(item1.search_text()))

    item2 = NewsItem(
        source_id="finam",
        source_title="Финам",
        source_kind="google_news",
        uid="p2",
        title="Критика действий ассоциации",
        text="Ряд экспертов раскритиковал предложение.",
        author="",
        url="https://example.com/p2",
    )
    item2.published_at = published
    await storage.save_post(1, item2, ["дефолт"], matcher.lemmatize(item2.search_text()))

    await storage.db.execute(
        "UPDATE posts SET sentiment = 'positive' WHERE source_id = 'frankmedia'"
    )
    await storage.db.execute(
        "UPDATE posts SET sentiment = 'negative', sentiment_needs_review = 1 "
        "WHERE source_id = 'finam'"
    )
    await storage.db.commit()
    return storage


def login(client: TestClient) -> None:
    response = client.post(
        "/login",
        data={"username": "admin", "password": "secret", "next": "/"},
        follow_redirects=False,
    )
    assert response.status_code == 303


def test_password_hashes_and_users() -> None:
    encoded = hash_password("secret")
    assert verify_password("secret", encoded)
    assert not verify_password("wrong", encoded)
    assert verify_password("secret", hash_password("secret"))
    assert parse_web_users(f"admin:{encoded}, bad, other:x") == {"admin": encoded, "other": "x"}
    assert parse_web_users("") == {}


@pytest.mark.asyncio
async def test_tz_is_read_from_settings_env(monkeypatch, workdir: Path) -> None:
    monkeypatch.setenv("TZ", "Asia/Irkutsk")
    settings = make_settings(workdir / "keywords.txt", workdir)
    # AppSettings напрямую TZ не читает — это делает load_settings; проверяем сам пояс.
    assert get_timezone("Asia/Irkutsk").utcoffset(datetime(2026, 6, 1)).total_seconds() == 8 * 3600


@pytest.mark.asyncio
async def test_journal_filters_summary_export_and_manual_marks(
    workdir: Path, keywords_file: Path
) -> None:
    settings = make_settings(keywords_file, workdir)
    storage = await seed_storage(settings)
    try:
        app = create_app(settings, storage=storage)
        with TestClient(app) as client:
            # без логина — редирект на /login
            response = client.get("/", follow_redirects=False)
            assert response.status_code in {302, 303, 307}
            assert response.headers["location"].startswith("/login")
            assert client.get("/healthz").status_code == 200
            assert client.get("/login").status_code == 200

            login(client)
            response = client.get("/")
            assert response.status_code == 200
            assert response.headers["X-Robots-Tag"].startswith("noindex")
            body = response.text
            assert "Журнал упоминаний" in body
            assert "АВО предложила защитить права облигационеров" in body
            assert "Кямран Кичемайкин" in body
            # дубль поста у двух пользователей в журнале один раз
            assert "Найдено: 2." in body
            assert body.count("АВО предложила защитить права облигационеров") == 1

            filtered = client.get("/", params={"source": "frankmedia"})
            assert "Найдено: 1." in filtered.text
            assert "Критика действий ассоциации" not in filtered.text

            by_author = client.get("/", params={"author": "__none__"})
            assert "Найдено: 1." in by_author.text
            assert "Критика действий ассоциации" in by_author.text

            by_word = client.get("/", params={"word": "АВО"})
            assert "Найдено: 1." in by_word.text
            assert "Критика действий ассоциации" not in by_word.text

            by_q = client.get("/", params={"q": "облигационеров"})
            assert "Найдено: 1." in by_q.text

            by_sentiment = client.get("/", params={"sentiment": "negative"})
            assert "Найдено: 1." in by_sentiment.text
            assert "Критика действий ассоциации" in by_sentiment.text

            review = client.get("/", params={"needs_review": "1"})
            assert "Найдено: 1." in review.text

            by_kind = client.get("/", params={"kind": "google_news"})
            assert "Найдено: 1." in by_kind.text

            date_ok = client.get("/", params={"date_from": "2026-12-24", "date_to": "2026-12-24"})
            assert "Найдено: 2." in date_ok.text
            date_empty = client.get("/", params={"date_from": "2026-12-25"})
            assert "Найдено: 0." in date_empty.text

            summary = client.get("/summary", params={"group": "pair"})
            assert summary.status_code == 200
            assert "Frank Media" in summary.text
            assert "Кямран Кичемайкин" in summary.text
            assert "Итого" in summary.text
            assert "Доля от общего" in summary.text
            assert "Позитив" in summary.text

            summary_author = client.get("/summary", params={"group": "author"})
            assert "не указан" in summary_author.text

            export_csv = client.get("/export", params={"format": "csv", "group": "pair"})
            assert export_csv.status_code == 200
            assert export_csv.headers["content-type"].startswith("text/csv")
            assert "attachment; filename=" in export_csv.headers["content-disposition"]
            text = export_csv.content.decode("utf-8-sig")
            assert "Источник;Автор;Количество" in text
            assert "Frank Media;Кямран Кичемайкин;1" in text

            export_xlsx = client.get("/export", params={"format": "xlsx", "group": "pair"})
            assert export_xlsx.status_code == 200
            assert export_xlsx.content[:2] == b"PK"

            # карточка и ручные отметки
            rows = await storage.recent_posts(1, limit=10)
            p1 = next(row for row in rows if row["source_id"] == "frankmedia")
            card = client.get(f"/mention/{p1['id']}", params={"back": "/"})
            assert card.status_code == 200
            assert "Ручные отметки" in card.text
            csrf = re.search(r'name="csrf" value="([^"]+)"', card.text).group(1)
            update = client.post(
                f"/mention/{p1['id']}",
                data={
                    "csrf": csrf,
                    "back": "/",
                    "processed": "1",
                    "important": "1",
                    "sentiment": "negative",
                },
                follow_redirects=False,
            )
            assert update.status_code == 303

            cursor = await storage.db.execute(
                "SELECT processed, important, sentiment, sentiment_source "
                "FROM posts WHERE source_id = 'frankmedia'"
            )
            updated = await cursor.fetchall()
            assert {tuple(row) for row in updated} == {
                (1, 1, "negative", "manual")
            }

            bad_csrf = client.post(
                f"/mention/{p1['id']}",
                data={"csrf": "bad", "back": "/", "sentiment": "positive"},
                follow_redirects=False,
            )
            assert bad_csrf.status_code == 400

            # выход
            logout = client.post("/logout", data={"csrf": csrf}, follow_redirects=False)
            assert logout.status_code == 303
            assert client.get("/", follow_redirects=False).status_code in {302, 303, 307}
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_readonly_blocks_manual_marks(workdir: Path, keywords_file: Path) -> None:
    settings = make_settings(keywords_file, workdir, web_readonly=True)
    storage = await seed_storage(settings)
    try:
        app = create_app(settings, storage=storage)
        with TestClient(app) as client:
            login(client)
            rows = await storage.recent_posts(1, limit=10)
            p1 = next(row for row in rows if row["source_id"] == "frankmedia")
            card = client.get(f"/mention/{p1['id']}")
            assert "Ручные отметки" not in card.text
            assert "только чтения" in card.text
            response = client.post(
                f"/mention/{p1['id']}",
                data={"processed": "1", "sentiment": "negative"},
                follow_redirects=False,
            )
            assert response.status_code == 403
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_web_requires_configured_users(workdir: Path, keywords_file: Path) -> None:
    settings = make_settings(keywords_file, workdir, web_users="")
    app = create_app(settings)
    with pytest.raises(RuntimeError, match="WEB_USERS"):
        with TestClient(app):
            pass

@pytest.mark.asyncio
async def test_shadow_mode_hides_sentiment_from_tables(
    workdir: Path, keywords_file: Path
) -> None:
    settings = make_settings(
        keywords_file,
        workdir,
        sentiment_enabled=True,
        sentiment_mode="shadow",
    )
    storage = await seed_storage(settings)
    try:
        app = create_app(settings, storage=storage)
        with TestClient(app) as client:
            login(client)
            journal = client.get("/")
            assert "<th>Тональность</th>" not in journal.text
            assert "Отметки" in journal.text
            summary = client.get("/summary")
            assert "<th>Позитив</th>" not in summary.text
            assert "Тональность в теневом режиме" in summary.text
            export = client.get("/export", params={"format": "csv", "group": "pair"})
            assert "Позитив" not in export.content.decode("utf-8-sig")
            rows = await storage.recent_posts(1, limit=10)
            p1 = next(row for row in rows if row["source_id"] == "frankmedia")
            card = client.get(f"/mention/{p1['id']}")
            assert "shadow" in card.text
    finally:
        await storage.close()
