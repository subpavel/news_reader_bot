"""Веб-форумы: RSS/Atom по URL или HTML-страница с настраиваемыми селекторами."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import urllib.parse
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import aiohttp
import feedparser
from bs4 import BeautifulSoup, Tag

from ..models import NewsItem
from .base import BaseSource, SourceError, html_to_text, http_get_text
from .rss import RssSource

logger = logging.getLogger(__name__)

_DATE_FORMATS = (
    "%d.%m.%Y %H:%M",
    "%d.%m.%Y",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
)


def parse_forum_date(value: str | None, node: Any = None) -> datetime | None:
    if node is not None and isinstance(node, Tag):
        attr = node.get("datetime") or node.get("data-time")
        if attr:
            value = str(attr)
    if not value:
        return None
    text = " ".join(str(value).split())
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        pass
    try:
        parsed = parsedate_to_datetime(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        pass
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


class ForumSource(BaseSource):
    """Форум/доска: если URL отдаёт RSS — парсим как ленту, иначе HTML по селекторам."""

    type = "forum"
    kind = "forum"

    async def fetch(self, session: aiohttp.ClientSession) -> list[NewsItem]:
        if not self.cfg.url:
            raise SourceError(f"у источника {self.id} не задан url")
        raw = await http_get_text(
            session,
            self.cfg.url,
            timeout=self.settings.http_timeout,
            headers={"Accept": "text/html,application/xhtml+xml,application/rss+xml,application/xml"},
        )
        if self._looks_like_feed(raw):
            return await self._from_feed(raw)
        if not self.cfg.item_selector:
            raise SourceError(
                f"источник {self.id}: URL не похож на RSS; укажите item_selector "
                "и селекторы title/text/link/author/date в описании источника"
            )
        return await asyncio.to_thread(self._parse_html, raw)

    @staticmethod
    def _looks_like_feed(raw: str) -> bool:
        head = raw.lstrip()[:600].lower()
        return head.startswith("<?xml") or "<rss" in head or "<feed" in head

    async def _from_feed(self, raw: str) -> list[NewsItem]:
        feed = await asyncio.to_thread(feedparser.parse, raw)
        entries = list(feed.entries or [])
        if not entries and getattr(feed, "bozo", 0):
            raise SourceError(f"не удалось разобрать RSS {self.cfg.url}: {feed.bozo_exception}")
        helper = RssSource(self.cfg, self.settings)
        items: list[NewsItem] = []
        for entry in entries[: self.max_items]:
            item = helper._to_item(entry)
            if item is not None:
                item.source_kind = self.kind
                items.append(item)
        return items

    def _parse_html(self, raw: str) -> list[NewsItem]:
        soup = BeautifulSoup(raw, "lxml")
        nodes = soup.select(self.cfg.item_selector)
        items: list[NewsItem] = []
        base_url = self.cfg.url or ""
        for node in nodes[: self.max_items]:
            item = self._node_to_item(node, base_url)
            if item is not None:
                items.append(item)
        return items

    @staticmethod
    def _select_text(node: Tag, selector: str) -> str:
        if not selector:
            return ""
        found = node.select_one(selector)
        if found is None:
            return ""
        return html_to_text(str(found)).strip()

    def _node_to_item(self, node: Tag, base_url: str) -> NewsItem | None:
        title = self._select_text(node, self.cfg.title_selector)
        text = self._select_text(node, self.cfg.text_selector)
        if not title and not text:
            title = html_to_text(str(node)).strip()[:1000]
        if not title and not text:
            return None

        author = self._select_text(node, self.cfg.author_selector)
        link: str | None = None
        if self.cfg.link_selector:
            link_node = node.select_one(self.cfg.link_selector)
            if link_node is not None:
                href = link_node.get("href") if isinstance(link_node, Tag) else None
                if href:
                    link = urllib.parse.urljoin(base_url, str(href))
        if not link and isinstance(node, Tag):
            anchor = node.find("a", href=True)
            if anchor is not None:
                link = urllib.parse.urljoin(base_url, str(anchor.get("href")))

        published: datetime | None = None
        if self.cfg.date_selector:
            date_node = node.select_one(self.cfg.date_selector)
            if date_node is not None:
                published = parse_forum_date(date_node.get_text(" ", strip=True), date_node)
        if published is None and isinstance(node, Tag):
            time_node = node.find("time")
            if time_node is not None:
                published = parse_forum_date(time_node.get_text(" ", strip=True), time_node)

        if link:
            uid = link
        else:
            digest = hashlib.sha1(
                f"{title}|{text[:200]}|{published.isoformat() if published else ''}".encode(
                    "utf-8"
                )
            ).hexdigest()
            uid = f"forum-{digest}"

        return NewsItem(
            source_id=self.id,
            source_title=self.title,
            source_kind=self.kind,
            uid=uid,
            title=title[:1000],
            text=text[:8000],
            author=author[:300],
            url=link,
            published_at=published,
        )
