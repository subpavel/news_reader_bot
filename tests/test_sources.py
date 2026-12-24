from datetime import timezone
from pathlib import Path

import feedparser
import pytest
from bs4 import BeautifulSoup
from pydantic import ValidationError

from bot.config import AppSettings, SourceConfig, TelegramSettings
from bot.keywords import KeywordMatcher
from bot.sources.rss import DzenSource, GoogleNewsSource, RssSource
from bot.sources.telegram_web import TelegramWebSource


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
