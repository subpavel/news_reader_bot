"""Источник Telegram-чата/канала, который наполняется апдейтами Bot API.

Бот получает новые сообщения, если:
* он администратор канала (посты приходят как ``channel_post``);
* он участник чата и либо администратор, либо в BotFather отключён
  privacy mode (иначе бот видит только команды и ответы ему).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

import aiohttp

from ..config import SourceConfig
from ..models import NewsItem
from .base import BaseSource

logger = logging.getLogger(__name__)


class TelegramSource(BaseSource):
    type = "telegram"
    kind = "telegram"

    async def fetch(self, session: aiohttp.ClientSession) -> list[NewsItem]:
        # Сообщения приходят через апдейты, отдельный опрос не нужен.
        return []

    def matches_chat(self, chat_id: int, username: str | None) -> bool:
        identifiers = self.cfg.chat_identifiers()
        if not identifiers:
            return False
        if str(chat_id) in identifiers:
            return True
        if username and username.lstrip("@").lower() in identifiers:
            return True
        return False

    def make_item(
        self,
        *,
        chat_id: int,
        chat_title: str,
        message_id: int,
        text: str,
        date: datetime | None,
        username: str | None = None,
        author: str = "",
        thread_label: str = "",
    ) -> NewsItem:
        link = None
        if username:
            link = f"https://t.me/{username.lstrip('@')}/{message_id}"
        if date is None:
            date = datetime.now(timezone.utc)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        base = self.title or chat_title
        parts = [base]
        if chat_title and chat_title != base:
            parts.append(chat_title)
        if thread_label:
            parts.append(thread_label)
        return NewsItem(
            source_id=self.id,
            source_title=" · ".join(parts)[:200],
            source_kind=self.kind,
            uid=f"{chat_id}:{message_id}",
            title="",
            text=text[:8000],
            author=(author or chat_title)[:300],
            url=link,
            published_at=date,
        )


def find_telegram_source(
    sources: list[BaseSource], chat_id: int, username: str | None
) -> TelegramSource | None:
    for source in sources:
        if isinstance(source, TelegramSource) and source.matches_chat(chat_id, username):
            return source
    return None


def message_text(message: Any) -> str:
    """Текст сообщения или подпись к медиа."""
    return (getattr(message, "text", None) or getattr(message, "caption", None) or "").strip()
