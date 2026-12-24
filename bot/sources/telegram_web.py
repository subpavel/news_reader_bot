"""Чтение публичных Telegram-каналов через веб-превью t.me/s/<канал>.

Способ не требует прав администратора в канале: Telegram отдаёт
последние посты в открытом HTML. Подходит для публичных каналов;
для закрытых чатов используйте источник типа ``telegram`` (Bot API).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

import aiohttp
from bs4 import BeautifulSoup

from ..models import NewsItem
from .base import BaseSource, SourceError, http_get_text

logger = logging.getLogger(__name__)


class TelegramWebSource(BaseSource):
    type = "telegram_web"
    kind = "telegram"

    @property
    def username(self) -> str:
        if not self.cfg.username:
            raise SourceError(f"у источника {self.id} не задан username")
        return self.cfg.username.lstrip("@")

    async def fetch(self, session: aiohttp.ClientSession) -> list[NewsItem]:
        url = f"https://t.me/s/{self.username}"
        html = await http_get_text(session, url, timeout=self.settings.http_timeout)
        soup = BeautifulSoup(html, "lxml")

        posts = soup.select("div.tgme_widget_message[data-post]")
        if not posts:
            raise SourceError(
                f"в {url} не найдено постов: канал закрыт, переименован или веб-превью недоступно"
            )

        channel_title = self.cfg.title
        if not channel_title:
            title_el = soup.select_one(".tgme_channel_info_header_title")
            channel_title = title_el.get_text(strip=True) if title_el else self.username

        items: list[NewsItem] = []
        for post in posts[-self.max_items:]:
            item = self._parse_post(post, channel_title)
            if item is not None:
                items.append(item)
        return items

    def _parse_post(self, post: BeautifulSoup, channel_title: str) -> NewsItem | None:
        data_post = post.get("data-post") or ""
        post_id = data_post.rsplit("/", 1)[-1] if data_post else ""
        if not post_id:
            return None

        text_el = post.select_one(".tgme_widget_message_text")
        text = text_el.get_text("\n").strip() if text_el else ""
        if not text:
            return None

        published: datetime | None = None
        time_el = post.select_one("time[datetime]")
        if time_el is not None:
            raw = time_el.get("datetime")
            if raw:
                try:
                    published = datetime.fromisoformat(raw)
                    if published.tzinfo is None:
                        published = published.replace(tzinfo=timezone.utc)
                except ValueError:
                    published = None

        link = f"https://t.me/{self.username}/{post_id}"
        link_el = post.select_one("a.tgme_widget_message_date")
        if link_el is not None and link_el.get("href"):
            link = str(link_el["href"])

        return NewsItem(
            source_id=self.id,
            source_title=channel_title,
            source_kind=self.kind,
            uid=f"{self.username}/{post_id}",
            title="",
            text=text[:8000],
            author=channel_title,
            url=link,
            published_at=published,
        )
