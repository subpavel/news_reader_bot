from datetime import datetime, timezone
from pathlib import Path

import feedparser
import pytest
from bs4 import BeautifulSoup
from pydantic import ValidationError

from code.config import AppSettings, SourceConfig, TelegramSettings
from code.keywords import KeywordMatcher
from code.sources.forum import ForumSource, parse_forum_date
from code.sources.pulse import PulseSource, parse_pulse_hashtag_id
from code.sources.rss import DzenSource, GoogleNewsSource, RssSource
from code.sources.telegram_bot import TelegramSource
from code.sources.telegram_web import TelegramWebSource


def make_settings(keywords_path: Path) -> AppSettings:
    return AppSettings(telegram={"token": "123:TEST"}, keywords={"file": str(keywords_path)})


RSS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<title>Тестовая лента</title>
<item>
  <title>дефолт провела круглый стол</title>
  <link>https://example.com/news/1</link>
  <description>&lt;p&gt;технический дефолт собрала экспертов.&lt;/p&gt;</description>
  <pubDate>Sat, 12 Dec 2026 10:00:00 +0300</pubDate>
  <author>Иван Петров</author>
  <guid>https://example.com/news/1</guid>
</item>
</channel></rss>
"""


def test_rss_item_parsing(workdir: Path) -> None:
    settings = make_settings(workdir / "kw.txt")
    source = RssSource(
        SourceConfig(id="rss", type="rss", title="Лента", url="https://example.com/rss"),
        settings,
    )
    feed = feedparser.parse(RSS_XML)
    item = source._to_item(feed.entries[0])
    assert item is not None
    assert item.uid == "https://example.com/news/1"
    assert item.url == "https://example.com/news/1"
    assert "технический дефолт" in item.text
    assert item.published_at is not None
    assert item.published_at.tzinfo is timezone.utc
    assert "дефолт провела круглый стол" in item.title
    assert item.author == "Иван Петров"


def test_rss_author_url_becomes_readable(workdir: Path) -> None:
    settings = make_settings(workdir / "kw.txt")
    source = RssSource(
        SourceConfig(id="rss", type="rss", title="Лента", url="https://example.com/rss"),
        settings,
    )
    feed = feedparser.parse(
        """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/"><channel><item>
          <title>АВО</title>
          <link>https://example.com/1</link>
          <dc:creator>https://smart-lab.ru/my/author/ivan-petrov/</dc:creator>
        </item></channel></rss>"""
    )
    item = source._to_item(feed.entries[0])
    assert item is not None
    assert item.author == "ivan-petrov"


def test_google_news_query_from_keywords(workdir: Path) -> None:
    keywords = workdir / "kw.txt"
    keywords.write_text("дефолт\nтехнический дефолт\n", encoding="utf-8")
    settings = make_settings(keywords)
    matcher = KeywordMatcher(keywords)
    source = GoogleNewsSource(
        SourceConfig(id="gn", type="google_news", title="Google News"), settings, matcher=matcher
    )
    url = source.build_url()
    assert "news.google.com/rss/search" in url
    assert "%D0%B4%D0%B5%D1%84%D0%BE%D0%BB%D1%82" in url  # «дефолт» в urlencode
    assert "when%3A7d" in url


def test_dzen_query_uses_site_filter(workdir: Path) -> None:
    keywords = workdir / "kw.txt"
    keywords.write_text("дефолт\n", encoding="utf-8")
    settings = make_settings(keywords)
    matcher = KeywordMatcher(keywords)
    source = DzenSource(SourceConfig(id="dzen", type="dzen"), settings, matcher=matcher)
    query = source.build_query()
    assert "site:dzen.ru" in query
    assert "when:7d" in query


def test_google_news_title_suffix_stripped(workdir: Path) -> None:
    settings = make_settings(workdir / "kw.txt")
    source = GoogleNewsSource(
        SourceConfig(id="gn", type="google_news", title="Google News"), settings
    )
    feed = feedparser.parse(
        """<?xml version="1.0"?><rss><channel><item>
        <title>дефолт выступила против аудита - Frank Media</title>
        <link>https://news.google.com/rss/articles/xyz</link>
        <source url="https://frankmedia.ru">Frank Media</source>
        <pubDate>Sat, 12 Dec 2026 10:00:00 GMT</pubDate>
        </item></channel></rss>"""
    )
    item = source._to_google_item(feed.entries[0])
    assert item is not None
    assert item.title == "дефолт выступила против аудита"
    assert item.source_title == "Google News: Frank Media"
    assert item.author == ""


POST_HTML = """
<div class="tgme_widget_message" data-post="example_channel/5598">
  <div class="tgme_widget_message_text js-message_text">дефолт провела встречу<br/>с Минфином</div>
  <a class="tgme_widget_message_date" href="https://t.me/example_channel/5598">
    <time datetime="2026-12-12T20:00:00+00:00"></time>
  </a>
</div>
"""


def test_telegram_web_post_parsing(workdir: Path) -> None:
    settings = make_settings(workdir / "kw.txt")
    source = TelegramWebSource(
        SourceConfig(id="tg", type="telegram_web", title="Канал", username="example_channel"),
        settings,
    )
    soup = BeautifulSoup(POST_HTML, "lxml")
    post = soup.select_one("div.tgme_widget_message[data-post]")
    item = source._parse_post(post, "Канал")
    assert item is not None
    assert item.uid == "example_channel/5598"
    assert item.url == "https://t.me/example_channel/5598"
    assert "дефолт провела встречу" in item.text
    assert item.published_at is not None
    assert item.author == "Канал"


def test_telegram_web_skips_textless_posts(workdir: Path) -> None:
    settings = make_settings(workdir / "kw.txt")
    source = TelegramWebSource(
        SourceConfig(id="tg", type="telegram_web", title="Канал", username="example_channel"),
        settings,
    )
    soup = BeautifulSoup(
        '<div class="tgme_widget_message" data-post="example_channel/1"></div>', "lxml"
    )
    assert source._parse_post(soup.select_one("div"), "Канал") is None


def test_mtproto_proxy_rejected() -> None:
    with pytest.raises(ValidationError):
        TelegramSettings(proxy="mtproto://127.0.0.1:1443")


def test_duplicate_source_ids_rejected() -> None:
    with pytest.raises(ValidationError):
        AppSettings(
            telegram={"token": "1:2"},
            sources=[
                {"id": "a", "type": "rss", "url": "https://example.com/1"},
                {"id": "a", "type": "rss", "url": "https://example.com/2"},
            ],
        )


def test_telegram_source_requires_chat() -> None:
    with pytest.raises(ValidationError):
        SourceConfig(id="chat", type="telegram")

FORUM_HTML = """
<html><body>
<div class="post">
  <a class="title" href="/thread/1">АВО: обсуждение инициативы</a>
  <span class="author">Иван Петров</span>
  <time datetime="2026-12-24T10:00:00+03:00"></time>
  <div class="body">Ассоциация владельцев облигаций предложила меры.</div>
</div>
<div class="post">
  <a class="title" href="https://example.com/thread/2">Второе сообщение</a>
  <span class="author">Пётр</span>
  <div class="body">Текст второго сообщения.</div>
</div>
</body></html>
"""


def test_forum_html_selectors(workdir: Path) -> None:
    settings = make_settings(workdir / "kw.txt")
    cfg = SourceConfig(
        id="forum-1",
        type="forum",
        title="Форум",
        url="https://example.com/forum/list",
        item_selector="div.post",
        title_selector="a.title",
        text_selector="div.body",
        author_selector="span.author",
        link_selector="a.title",
        date_selector="time",
    )
    source = ForumSource(cfg, settings)
    items = source._parse_html(FORUM_HTML)
    assert len(items) == 2
    first = items[0]
    assert first.source_kind == "forum"
    assert first.title == "АВО: обсуждение инициативы"
    assert "Ассоциация" in first.text
    assert first.author == "Иван Петров"
    assert first.url == "https://example.com/thread/1"
    assert first.uid == "https://example.com/thread/1"
    assert first.published_at is not None
    assert first.published_at.tzinfo is timezone.utc
    assert items[1].uid == "https://example.com/thread/2"


@pytest.mark.asyncio
async def test_forum_rss_mode(workdir: Path) -> None:
    settings = make_settings(workdir / "kw.txt")
    cfg = SourceConfig(id="forum-rss", type="forum", url="https://example.com/feed.xml")
    source = ForumSource(cfg, settings)
    assert source._looks_like_feed('<rss version="2.0"><channel>')
    items = await source._from_feed(RSS_XML)
    assert len(items) == 1
    assert items[0].source_kind == "forum"
    assert items[0].author == "Иван Петров"


def test_parse_forum_date_formats() -> None:
    assert parse_forum_date("2026-12-24T10:00:00Z").isoformat().startswith("2026-12-24T10:00:00")
    assert parse_forum_date("24.12.2026 13:00").isoformat().startswith("2026-12-24T13:00:00")
    assert parse_forum_date("24.12.2026").date().isoformat() == "2026-12-24"
    assert parse_forum_date("not a date") is None


def test_pulse_source_parses_posts(workdir: Path) -> None:
    settings = make_settings(workdir / "kw.txt")
    cfg = SourceConfig(id="pulse", type="pulse", title="Пульс", username="ivan")
    source = PulseSource(cfg, settings)
    payload = {
        "items": [
            {
                "id": "uuid-1",
                "nickname": "ivan",
                "inserted": "2026-12-24T10:00:00.000Z",
                "content": {"text": "**АВО** обсуждает инициативу"},
                "owner": {"nickname": "ivan"},
            },
            {"id": "uuid-2", "nickname": "ivan", "inserted": "2026-12-24T10:05:00Z", "text": ""},
        ]
    }
    items = source._parse_posts(payload["items"], "ivan")
    assert len(items) == 1
    item = items[0]
    assert item.source_id == "pulse"
    assert item.source_kind == "pulse"
    assert item.author == "ivan"
    assert item.title == ""
    assert item.uid == "uuid-1"
    assert "АВО" in item.text and "**" not in item.text
    assert item.url == "https://www.tbank.ru/invest/social/profile/ivan/uuid-1/"
    assert item.published_at == datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)


def test_telegram_thread_and_chat_in_source_title(workdir: Path) -> None:
    settings = make_settings(workdir / "kw.txt")
    cfg = SourceConfig(id="chat", type="telegram", title="Чат", chat_id="-100123")
    source = TelegramSource(cfg, settings)
    item = source.make_item(
        chat_id=-100123,
        chat_title="Форум АВО",
        message_id=5,
        text="АВО обсуждают",
        date=datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc),
        author="Иван Петров",
        thread_label="ветка #7",
    )
    assert "Форум АВО" in item.source_title
    assert "ветка #7" in item.source_title
    assert item.author == "Иван Петров"


def test_pulse_and_forum_require_fields() -> None:
    with pytest.raises(ValidationError):
        SourceConfig(id="pulse", type="pulse")
    with pytest.raises(ValidationError):
        SourceConfig(id="forum", type="forum")

def test_pulse_hashtag_state_parsing() -> None:
    state = {
        "social-hashtagpage@1": {
            "investSocialHashtags": {
                "%D0%90%D0%92%D0%9E": {
                    "id": "ecd76229-d4a4-4daf-925e-0bee8b6ef468",
                    "title": "аво",
                    "mentionsCount": 11,
                }
            }
        }
    }
    import json
    html = (
        '<html><script id="__TRAMVAI_CHILD_STATE__" type="application/json">'
        + json.dumps(state, ensure_ascii=False)
        + "</script></html>"
    )
    assert parse_pulse_hashtag_id(html, "АВО") == "ecd76229-d4a4-4daf-925e-0bee8b6ef468"
    assert parse_pulse_hashtag_id(html, "аво") == "ecd76229-d4a4-4daf-925e-0bee8b6ef468"
    assert parse_pulse_hashtag_id("<html></html>", "АВО") is None
    assert parse_pulse_hashtag_id(
        '<script id="__TRAMVAI_CHILD_STATE__" type="application/json">{bad</script>',
        "АВО",
    ) is None


def test_pulse_hashtag_source_config() -> None:
    cfg = SourceConfig(id="pulse-hashtag", type="pulse", query="#АВО")
    assert cfg.type == "pulse"
    assert cfg.query == "#АВО"


@pytest.mark.asyncio
async def test_http_get_text_forwards_custom_headers():
    from unittest.mock import AsyncMock, MagicMock

    from code.sources.base import http_get_text

    response = MagicMock(status=200)
    response.text = AsyncMock(return_value="feed")
    request = MagicMock()
    request.__aenter__ = AsyncMock(return_value=response)
    request.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.get.return_value = request
    headers = {"Accept": "application/rss+xml"}
    assert await http_get_text(session, "https://example.com/feed", headers=headers) == "feed"
    assert session.get.call_args.kwargs["headers"] == headers
