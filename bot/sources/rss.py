"""Источники на основе RSS/Atom и новостного индекса Google News."""

from __future__ import annotations

import asyncio
import calendar
import logging
import urllib.parse
from datetime import datetime, timezone
from typing import Any

import aiohttp
import feedparser

from ..models import NewsItem
from .base import BaseSource, SourceError, html_to_text

logger = logging.getLogger(__name__)

GOOGLE_NEWS_ENDPOINT = "https://news.google.com/rss/search"


def _entry_datetime(entry: Any) -> datetime | None:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        value = entry.get(key)
        if value:
            try:
                return datetime.fromtimestamp(calendar.timegm(value), tz=timezone.utc)
            except (OverflowError, ValueError):
                continue
    return None


def _entry_text(entry: Any) -> str:
    content = entry.get("content")
    if content:
        try:
            raw = content[0].get("value", "")
        except (IndexError, TypeError, AttributeError):
            raw = ""
        if raw:
            return html_to_text(raw)
    return html_to_text(entry.get("summary", "") or entry.get("description", ""))


def _clean_author(value: Any) -> str:
    if not value:
        return ""
    if isinstance(value, dict):
        value = value.get("name") or value.get("title") or value.get("email") or ""
    raw = str(value).strip()
    if raw.startswith(("http://", "https://")):
        parsed = urllib.parse.urlparse(raw)
        last = parsed.path.strip("/").split("/")[-1] if parsed.path.strip("/") else ""
        return (urllib.parse.unquote(last) or parsed.netloc)[:300]
    text = html_to_text(raw).strip()
    if not text:
        return ""
    return text[:300]


def _entry_author(entry: Any) -> str:
    candidates: list[Any] = [
        entry.get("author"),
        entry.get("dc_creator"),
        entry.get("creator"),
    ]
    authors = entry.get("authors")
    if isinstance(authors, list):
        for author in authors:
            if isinstance(author, dict):
                candidates.append(author.get("name"))
    for candidate in candidates:
        cleaned = _clean_author(candidate)
        if cleaned:
            return cleaned
    return ""


class RssSource(BaseSource):
    """Обычная RSS/Atom-лента: подходит для СМИ и пресс-релизов."""

    type = "rss"
    kind = "media"

    async def fetch(self, session: aiohttp.ClientSession) -> list[NewsItem]:
        if not self.cfg.url:
            raise SourceError(f"у источника {self.id} не задан url")
        raw = await self._download(session, self.cfg.url)
        feed = await asyncio.to_thread(feedparser.parse, raw)
        entries = list(feed.entries or [])
        if not entries and getattr(feed, "bozo", 0):
            raise SourceError(f"не удалось разобрать RSS {self.cfg.url}: {feed.bozo_exception}")
        items: list[NewsItem] = []
        for entry in entries[: self.max_items]:
            item = self._to_item(entry)
            if item is not None:
                items.append(item)
        return items

    async def _download(self, session: aiohttp.ClientSession, url: str) -> str:
        from .base import http_get_text

        return await http_get_text(
            session,
            url,
            timeout=self.settings.http_timeout,
            headers={"Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml"},
        )

    def _to_item(self, entry: Any) -> NewsItem | None:
        title = html_to_text(entry.get("title", "") or "").strip()
        text = _entry_text(entry)
        link = (entry.get("link") or "").strip() or None
        if not title and not text:
            return None
        published = _entry_datetime(entry)
        uid = (
            str(entry.get("id") or "").strip()
            or link
            or f"{title}|{published.isoformat() if published else ''}"
        )
        return NewsItem(
            source_id=self.id,
            source_title=self.title,
            source_kind=self.kind,
            uid=uid,
            title=title[:1000],
            text=text[:8000],
            author=_entry_author(entry),
            url=link,
            published_at=published,
        )


class GoogleNewsSource(RssSource):
    """Поиск по новостному индексу Google News (RSS-выдача по запросу)."""

    type = "google_news"
    kind = "news"

    def __init__(self, cfg, settings, matcher=None) -> None:  # noqa: ANN001
        super().__init__(cfg, settings)
        self.matcher = matcher

    def _keywords_query(self) -> str:
        """Собирает поисковый запрос из ключевых слов бота."""
        if self.matcher is None:
            return ""
        phrases: list[str] = []
        for label in self.matcher.labels():
            lowered = label.lower()
            if lowered.startswith(("re:", "!")):
                continue
            clean = " ".join(label.split())
            if clean:
                phrases.append(f'"{clean}"')
            if len(phrases) >= 10:
                break
        return " OR ".join(phrases)

    def build_query(self) -> str:
        query = (self.cfg.query or "").strip()
        if query:
            return query
        query = self._keywords_query()
        if query and self.cfg.window_days > 0:
            query = f"({query}) when:{self.cfg.window_days}d"
        return query

    def build_url(self) -> str:
        query = self.build_query()
        if not query:
            raise SourceError(f"для источника {self.id} не задан query")
        language = (self.cfg.language or "ru").strip()
        params = {"q": query, "hl": language, "gl": "RU", "ceid": f"RU:{language}"}
        return f"{GOOGLE_NEWS_ENDPOINT}?{urllib.parse.urlencode(params)}"

    async def fetch(self, session: aiohttp.ClientSession) -> list[NewsItem]:
        url = self.cfg.url or self.build_url()
        raw = await self._download(session, url)
        feed = await asyncio.to_thread(feedparser.parse, raw)
        entries = list(feed.entries or [])
        if not entries and getattr(feed, "bozo", 0):
            raise SourceError(f"Google News вернул некорректный ответ: {feed.bozo_exception}")
        items: list[NewsItem] = []
        for entry in entries[: self.max_items]:
            item = self._to_google_item(entry)
            if item is not None:
                items.append(item)
        return items

    def _to_google_item(self, entry: Any) -> NewsItem | None:
        title = html_to_text(entry.get("title", "") or "").strip()
        source_name = ""
        source = entry.get("source")
        if isinstance(source, dict):
            source_name = str(source.get("title") or "").strip()
        if source_name and title.endswith(f" - {source_name}"):
            title = title[: -(len(source_name) + 3)].strip()

        item = self._to_item(entry)
        if item is None:
            return None
        if title:
            item.title = title[:1000]
        # В индексе Google News автора публикации нет — только издание.
        item.author = ""
        if source_name:
            item.source_title = f"{self.title}: {source_name}"
        return item


class DzenSource(GoogleNewsSource):
    """Упоминания на Дзен.

    У Дзена нет открытого RSS-поиска: страницы отдают SSO-заглушку и
    капчу для ботов. Поэтому Дзен мониторится через новостной индекс
    Google News с фильтром ``site:dzen.ru`` — это тот же контент,
    но без авторизации и капчи.

    Если в конфигурации не задан ``query``, поисковый запрос собирается
    из ключевых слов, чтобы индекс возвращал только релевантные материалы.
    """

    type = "dzen"
    kind = "dzen"

    def build_query(self) -> str:
        query = (self.cfg.query or "").strip()
        if query:
            return query if "site:" in query else f"{query} site:dzen.ru"
        keywords = self._keywords_query()
        if not keywords:
            return "site:dzen.ru"
        window = f" when:{self.cfg.window_days}d" if self.cfg.window_days > 0 else ""
        return f"site:dzen.ru ({keywords}){window}"
