"""Базовые классы источников и общие HTTP-утилиты."""

from __future__ import annotations

import asyncio
import logging
import re
from abc import ABC, abstractmethod

import aiohttp
from bs4 import BeautifulSoup

from ..config import AppSettings, SourceConfig
from ..models import NewsItem

logger = logging.getLogger(__name__)

_TAG_RE = re.compile(r"<[^>]+>")


class SourceError(RuntimeError):
    """Источник временно недоступен или вернул некорректные данные."""


def html_to_text(html: str) -> str:
    """Превращает HTML-фрагмент в аккуратный plain-text."""
    if not html:
        return ""
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style"]):
        tag.decompose()
    text = soup.get_text("\n")
    text = text.replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


async def http_get_text(
    session: aiohttp.ClientSession,
    url: str,
    *,
    timeout: float = 30,
    attempts: int = 3,
    headers: dict[str, str] | None = None,
) -> str:
    """GET с повторами и понятной ошибкой."""
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            async with session.get(
                url, timeout=aiohttp.ClientTimeout(total=timeout), headers=headers
            ) as response:
                if response.status >= 400:
                    raise SourceError(f"HTTP {response.status} для {url}")
                return await response.text(errors="replace")
        except (aiohttp.ClientError, asyncio.TimeoutError, SourceError) as exc:
            last_error = exc
            if attempt < attempts:
                await asyncio.sleep(2 * attempt)
    raise SourceError(f"не удалось получить {url}: {last_error}") from last_error


class BaseSource(ABC):
    """Интерфейс источника: умеет отдать список свежих материалов."""

    type: str = "base"
    kind: str = "media"

    def __init__(self, cfg: SourceConfig, settings: AppSettings) -> None:
        self.cfg = cfg
        self.settings = settings

    @property
    def id(self) -> str:
        return self.cfg.id

    @property
    def title(self) -> str:
        return self.cfg.title or self.cfg.id

    @property
    def interval(self) -> int:
        return self.settings.source_interval(self.cfg)

    @property
    def max_items(self) -> int:
        return max(1, self.cfg.max_items)

    @abstractmethod
    async def fetch(self, session: aiohttp.ClientSession) -> list[NewsItem]:
        """Возвращает материалы (порядок не важен)."""

    def describe(self) -> str:
        return f"{self.title} ({self.type})"

    def __repr__(self) -> str:  # pragma: no cover - для логов
        return f"<{type(self).__name__} id={self.id!r}>"
