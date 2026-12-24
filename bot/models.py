"""Модели данных, общие для источников и пайплайна."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone


@dataclass(slots=True)
class NewsItem:
    """Одна найденная публикация/сообщение."""

    source_id: str
    source_title: str
    source_kind: str
    uid: str
    title: str = ""
    text: str = ""
    author: str = ""
    url: str | None = None
    published_at: datetime | None = None
    matched: list[str] = field(default_factory=list)

    def search_text(self) -> str:
        """Текст, по которому ищем ключевые слова."""
        return "\n".join(part for part in (self.title, self.text) if part)

    def age_hours(self, now: datetime | None = None) -> float | None:
        if self.published_at is None:
            return None
        now = now or datetime.now(timezone.utc)
        published = self.published_at
        if published.tzinfo is None:
            published = published.replace(tzinfo=timezone.utc)
        return (now - published).total_seconds() / 3600.0
