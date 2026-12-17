from datetime import datetime, timezone
from pathlib import Path

from bot.config import AppSettings
from bot.models import NewsItem
from bot.notifier import MAX_MESSAGE_LEN, Notifier


def make_notifier() -> Notifier:
    settings = AppSettings(telegram={"token": "1:2"}, timezone="Europe/Moscow")
    return Notifier(bot=None, storage=None, settings=settings)  # type: ignore[arg-type]


def make_item(**kwargs) -> NewsItem:
    defaults = dict(
        source_id="src",
        source_title="Frank Media",
        source_kind="media",
        uid="1",
        title="АВО предложила единое окно",
        text="Ассоциация владельцев облигаций выступила с инициативой.",
        url="https://example.com/news/1?utm=1&x=2",
        published_at=datetime(2026, 12, 13, 11, 0, tzinfo=timezone.utc),
        matched=["АВО"],
    )
    defaults.update(kwargs)
    return NewsItem(**defaults)


def test_format_contains_source_link_and_keywords() -> None:
    text = make_notifier().format_item(make_item())
    assert "Frank Media" in text
    assert "13.12.2026 14:00" in text
    assert "https://example.com/news/1?utm=1&amp;x=2" in text
    assert "АВО" in text
    assert text.startswith("<b>🔔 Новое упоминание</b>")


def test_format_escapes_html() -> None:
    text = make_notifier().format_item(
        make_item(title="<script>alert(1)</script>", text="a & b < c")
    )
    assert "<script>" not in text
    assert "&lt;script&gt;" in text
    assert "a &amp; b &lt; c" in text


def test_format_fits_telegram_limit() -> None:
    text = make_notifier().format_item(make_item(text="слово " * 5000))
    assert len(text) <= MAX_MESSAGE_LEN
    assert text.count("<b>") == text.count("</b>")


def test_results_show_matched_keywords() -> None:
    notifier = make_notifier()
    text = notifier.format_results(
        [make_item()],
        header="<b>🔎 Поиск</b>",
        show_matches=True,
    )[0]
    assert "🎯 АВО" in text
    assert "Найдено: 1" in text


def test_format_without_url_and_title() -> None:
    text = make_notifier().format_item(make_item(title="", url=None))
    assert "Открыть публикацию" not in text
    assert "Frank Media" in text


def test_digest_format() -> None:
    notifier = make_notifier()
    items = [
        make_item(uid="1", title="АВО предложила единое окно"),
        make_item(
            uid="2",
            title="",
            text="Ассоциация владельцев облигаций сообщила о встрече",
            url="https://t.me/example/2",
        ),
    ]
    messages = notifier.format_digest(items, 24)
    assert len(messages) == 1
    text = messages[0]
    assert "Упоминания за сутки" in text
    assert "Найдено: 2" in text
    assert "1. <a href=" in text
    assert "2. <a href=" in text
    assert "Frank Media" in text


def test_digest_empty() -> None:
    messages = make_notifier().format_digest([], 24)
    assert len(messages) == 1
    assert "Ничего не найдено" in messages[0]


def test_digest_splits_long_lists() -> None:
    notifier = make_notifier()
    long_title = "АВО: " + "очень длинный заголовок новости " * 6
    items = [make_item(uid=str(number), title=long_title) for number in range(30)]
    messages = notifier.format_digest(items, 24)
    assert len(messages) > 1
    assert all(len(message) <= 4096 for message in messages)

