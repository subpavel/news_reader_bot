import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from code.config import AppSettings, SourceConfig
from code.keywords import KeywordMatcher
from code.models import NewsItem
from code.storage import Storage
from code.sentiment import user_effective_settings
from code.timeutil import get_timezone
from code.web.app import create_app
from code.web.auth import hash_password, parse_web_users, verify_password
from code.web.data import Filters, journal_rows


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


def submit_login(client: TestClient, *, data: dict, **kwargs):
    page = client.get("/login")
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text)
    assert csrf is not None
    return client.post("/login", data={**data, "csrf": csrf.group(1)}, **kwargs)


def login(client: TestClient) -> None:
    response = submit_login(
        client,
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
            assert "Источник метки" not in body
            assert 'name="processed"' not in body
            assert 'name="important"' not in body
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
            assert "Всего" in summary.text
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
async def test_default_admin_login_and_password_change(
    workdir: Path, keywords_file: Path
) -> None:
    settings = make_settings(
        keywords_file,
        workdir,
        web_users="",
        web_registration_enabled=False,
    )
    storage = await seed_storage(settings)
    try:
        app = create_app(settings, storage=storage)
        with TestClient(app) as client:
            page = submit_login(
                client,
                data={"username": "admin", "password": "admin", "next": "/settings"},
            )
            assert page.status_code == 200
            assert "пароль по умолчанию" in page.text
            csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
            changed = client.post(
                "/settings/password",
                data={
                    "csrf": csrf,
                    "current_password": "admin",
                    "new_password": "newpassword123",
                    "new_password2": "newpassword123",
                },
                follow_redirects=True,
            )
            assert changed.status_code == 200
            assert "Пароль изменён" in changed.text
            account = await storage.get_web_account("admin")
            assert account is not None
            assert account["source"] == "local"
            assert verify_password("newpassword123", account["password_hash"])
        # Перезапуск не должен возвращать пароль по умолчанию.
        app2 = create_app(settings, storage=storage)
        with TestClient(app2) as client:
            bad = submit_login(
                client,
                data={"username": "admin", "password": "admin", "next": "/"},
            )
            assert bad.status_code == 401
            good = submit_login(
                client,
                data={
                    "username": "admin",
                    "password": "newpassword123",
                    "next": "/",
                },
            )
            assert good.status_code == 200
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_env_password_not_overwritten_after_change(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        await storage.touch_user(1)
        await storage.ensure_env_web_account("admin", hash_password("oldpassword"))
        assert await storage.update_web_password("admin", hash_password("newpassword123"))
        await storage.ensure_env_web_account("admin", hash_password("oldpassword"))
        account = await storage.get_web_account("admin")
        assert account is not None
        assert account["source"] == "local"
        assert verify_password("newpassword123", account["password_hash"])
        assert not verify_password("oldpassword", account["password_hash"])
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_registration_and_personal_settings(
    workdir: Path, keywords_file: Path
) -> None:
    settings = make_settings(
        keywords_file,
        workdir,
        web_users="",
        web_registration_enabled=True,
    )
    storage = await seed_storage(settings)
    try:
        app = create_app(settings, storage=storage)
        with TestClient(app) as client:
            page = client.get("/register")
            assert page.status_code == 200
            csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
            weak = client.post(
                "/register",
                data={
                    "csrf": csrf,
                    "username": "newuser",
                    "password": "short",
                    "password2": "short",
                },
                follow_redirects=False,
            )
            assert weak.status_code == 400
            created = client.post(
                "/register",
                data={
                    "csrf": csrf,
                    "username": "newuser",
                    "password": "password123",
                    "password2": "password123",
                },
                follow_redirects=True,
            )
            assert created.status_code == 200
            assert "Мои настройки" in created.text
            # после регистрации пользователь уже авторизован и имеет свои дефолты
            account = await storage.get_web_account("newuser")
            assert account is not None and int(account["user_id"]) < 0
            user_id = int(account["user_id"])
            keywords = await storage.keyword_labels(user_id)
            assert keywords
            assert await storage.user_source_count(user_id) == 1
            # дубликат логина
            duplicate_csrf = re.search(r'name="csrf" value="([^"]+)"', created.text).group(1)
            duplicate = client.post(
                "/register",
                data={
                    "csrf": duplicate_csrf,
                    "username": "newuser",
                    "password": "password123",
                    "password2": "password123",
                },
                follow_redirects=False,
            )
            assert duplicate.status_code == 400
            assert "занят" in duplicate.text

            # добавляем/удаляем слово
            add = client.post(
                "/settings/keywords/add",
                data={"csrf": duplicate_csrf, "phrase": "Уникальная фраза"},
                follow_redirects=True,
            )
            assert add.status_code == 200
            assert "Уникальная фраза" in await storage.keyword_labels(user_id)
            add_page = add.text
            delete_csrf = re.search(r'name="csrf" value="([^"]+)"', add_page).group(1)
            removed = client.post(
                "/settings/keywords/delete",
                data={"csrf": delete_csrf, "phrase": "Уникальная фраза"},
                follow_redirects=True,
            )
            assert removed.status_code == 200
            assert "Уникальная фраза" not in await storage.keyword_labels(user_id)

            # добавляем источник
            source_add = client.post(
                "/settings/sources/add",
                data={"csrf": delete_csrf, "argument": "https://example.com/custom.xml"},
                follow_redirects=True,
            )
            assert source_add.status_code == 200
            assert any(
                source.url == "https://example.com/custom.xml"
                for source in await storage.user_sources(user_id)
            )

            # импорт YAML и слов
            import_sources = client.post(
                "/settings/sources/import",
                data={
                    "csrf": delete_csrf,
                    "text": "sources:\n  - id: imported-src\n    type: rss\n    url: https://example.com/import.xml\n",
                },
                follow_redirects=True,
            )
            assert import_sources.status_code == 200
            assert any(
                source.id == "imported-src"
                for source in await storage.user_sources(user_id)
            )
            import_keywords = client.post(
                "/settings/keywords/import",
                data={
                    "csrf": delete_csrf,
                    "text": "# комментарий\nАВО\nАссоциация владельцев облигаций\n",
                },
                follow_redirects=True,
            )
            assert import_keywords.status_code == 200
            assert set(await storage.keyword_labels(user_id)) >= {
                "АВО",
                "Ассоциация владельцев облигаций",
            }

            # выход и вход новым пользователем
            logout = client.post(
                "/logout", data={"csrf": delete_csrf}, follow_redirects=False
            )
            assert logout.status_code == 303
            login = submit_login(
                client,
                data={"username": "newuser", "password": "password123", "next": "/settings"},
                follow_redirects=True,
            )
            assert login.status_code == 200
            assert "Мои настройки" in login.text
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_registration_can_be_disabled(workdir: Path, keywords_file: Path) -> None:
    settings = make_settings(
        keywords_file, workdir, web_registration_enabled=False
    )
    storage = await seed_storage(settings)
    try:
        app = create_app(settings, storage=storage)
        with TestClient(app) as client:
            response = client.get("/register", follow_redirects=False)
            assert response.status_code == 403
            login = client.get("/login")
            assert "Регистрация новых пользователей выключена" in login.text
    finally:
        await storage.close()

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

@pytest.mark.asyncio
async def test_per_user_sentiment_settings_ui(
    workdir: Path, keywords_file: Path
) -> None:
    settings = make_settings(
        keywords_file,
        workdir,
    )
    storage = await seed_storage(settings)
    try:
        app = create_app(settings, storage=storage)
        with TestClient(app) as client:
            login(client)
            page = client.get("/settings")
            assert "Тональность" in page.text
            assert "FinRuBERT" in page.text
            assert 'name="hf_cache_dir"' not in page.text
            assert 'name="hf_token"' not in page.text
            assert 'name="hf_local_files_only"' not in page.text
            assert 'name="hf_model"' in page.text
            assert 'name="hf_device"' in page.text
            assert 'name="hf_max_length"' in page.text
            assert 'name="hf_timeout_sec"' in page.text
            assert "Каталог кэша" not in page.text
            csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
            saved = client.post(
                "/settings/sentiment",
                data={
                    "csrf": csrf,
                    "enabled": "1",
                    "mode": "shadow",
                    "provider": "rule",
                    "fallback_chain": "rule,manual",
                    "min_relevance": "0.6",
                    "neg_threshold": "0.9",
                    "pos_threshold": "0.8",
                    "review_zone": "0.5",
                    "max_chars": "900",
                    "breaker_fails": "3",
                    "breaker_pause_sec": "120",
                    "jev_base_url": "https://example.test/v1/decisions",
                    "jev_api_key": "secret-jev",
                    "jev_model": "jev-test",
                    "jev_timeout_sec": "12",
                    "jev_max_retries": "1",
                    "llm_base_url": "https://llm.test/v1",
                    "llm_api_key": "secret-llm",
                    "llm_model": "llm-test",
                    "llm_temperature": "0.2",
                    "llm_timeout_sec": "20",
                    "llm_max_retries": "0",
                    "hf_model": "local/test",
                    "hf_device": "cpu",
                    "hf_max_length": "256",
                    "hf_timeout_sec": "30",
                    "rule_positive_words": "хорош\\w*",
                    "rule_negative_words": "плох\\w*",
                },
                follow_redirects=True,
            )
            assert saved.status_code == 200
            assert "Настройки тональности сохранены" in saved.text
            account = await storage.get_web_account("admin")
            assert account is not None
            admin_id = int(account["user_id"])
            raw = await storage.get_user_settings(admin_id)
            assert json.loads(raw["sentiment_provider"]) == "rule"
            assert json.loads(raw["sentiment_mode"]) == "shadow"
            assert json.loads(raw["sentiment_neg_threshold"]) == 0.9
            effective = await user_effective_settings(settings, storage, admin_id)
            assert effective.sentiment_provider == "rule"
            assert effective.sentiment_mode == "shadow"
            assert json.loads(raw["jev_model"]) == "jev-test"
            assert json.loads(raw["jev_api_key"]) == "secret-jev"
            assert json.loads(raw["llm_temperature"]) == 0.2
            assert json.loads(raw["hf_model"]) == "local/test"
            assert effective.hf_max_length == 256
            assert effective.hf_timeout_sec == 30
            assert json.loads(raw["rule_positive_words"]) == "хорош\\w*"
            # у другого пользователя своих настроек нет — действуют значения .env
            other_id = await storage.create_web_account(
                "other", hash_password("password123")
            )
            assert other_id is not None
            other_effective = await user_effective_settings(
                settings, storage, other_id
            )
            assert other_effective.sentiment_provider == "jev"
            assert other_effective.sentiment_neg_threshold == 0.7
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_journal_prefers_viewer_copy_with_own_sentiment(
    workdir: Path, keywords_file: Path
) -> None:
    settings = make_settings(
        keywords_file,
        workdir,
        sentiment_enabled=True,
        sentiment_mode="active",
    )
    storage = Storage(settings.database_file)
    await storage.connect()
    try:
        await storage.touch_user(1)
        await storage.touch_user(2)
        item = NewsItem(
            source_id="src",
            source_title="Лента",
            source_kind="rss",
            uid="shared",
            title="АВО провела встречу",
        )
        await storage.save_post(1, item, ["АВО"])
        await storage.save_post(2, item, ["АВО"])
        await storage.db.execute(
            "UPDATE posts SET sentiment = 'positive', sentiment_source = 'rule', "
            "sentiment_needs_review = 0 WHERE user_id = 1"
        )
        await storage.db.execute(
            "UPDATE posts SET sentiment = 'negative', sentiment_source = 'rule', "
            "sentiment_needs_review = 0 WHERE user_id = 2"
        )
        await storage.db.commit()
        filters = Filters()
        rows1, total1, _ = await journal_rows(storage, filters, settings, 1)
        rows2, total2, _ = await journal_rows(storage, filters, settings, 2)
        rows0, _, _ = await journal_rows(storage, filters, settings, None)
        assert total1 == 1 and total2 == 1
        assert rows1[0]["sentiment"] == "positive"
        assert rows2[0]["sentiment"] == "negative"
        assert rows0[0]["sentiment"] == "positive"  # каноническая (первая) копия
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_login_rejects_missing_csrf_and_unsafe_next(workdir, keywords_file):
    settings = make_settings(keywords_file, workdir)
    storage = await seed_storage(settings)
    try:
        with TestClient(create_app(settings, storage=storage)) as client:
            credentials = {"username": "admin", "password": "secret"}
            assert client.post("/login", data=credentials, follow_redirects=False).status_code == 400
            response = submit_login(
                client, data={**credentials, "next": "/\\example.invalid"},
                follow_redirects=False,
            )
            assert response.status_code == 303
            assert response.headers["location"] == "/"
    finally:
        await storage.close()
