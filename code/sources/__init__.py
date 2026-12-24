"""Реестр источников: собирает объекты источников по конфигурации."""

from __future__ import annotations

from ..config import AppSettings, SourceConfig
from .base import BaseSource, SourceError
from .forum import ForumSource
from .pulse import PulseSource
from .rss import DzenSource, GoogleNewsSource, RssSource
from .telegram_bot import TelegramSource, find_telegram_source, message_text
from .telegram_web import TelegramWebSource

SOURCE_CLASSES: dict[str, type[BaseSource]] = {
    "rss": RssSource,
    "google_news": GoogleNewsSource,
    "dzen": DzenSource,
    "telegram_web": TelegramWebSource,
    "telegram": TelegramSource,
    "forum": ForumSource,
    "pulse": PulseSource,
}

__all__ = [
    "BaseSource",
    "DzenSource",
    "ForumSource",
    "GoogleNewsSource",
    "PulseSource",
    "RssSource",
    "SourceError",
    "SOURCE_CLASSES",
    "TelegramSource",
    "TelegramWebSource",
    "build_source",
    "build_sources",
    "find_telegram_source",
    "message_text",
]


def build_source(
    cfg: SourceConfig, settings: AppSettings, matcher: object | None = None
) -> BaseSource:
    try:
        source_class = SOURCE_CLASSES[cfg.type]
    except KeyError as exc:  # pragma: no cover - защита от опечаток в конфиге
        raise SourceError(f"неизвестный тип источника: {cfg.type}") from exc
    if issubclass(source_class, GoogleNewsSource):
        return source_class(cfg, settings, matcher=matcher)
    return source_class(cfg, settings)


def build_sources(settings: AppSettings, matcher: object | None = None) -> list[BaseSource]:
    return [build_source(cfg, settings, matcher) for cfg in settings.enabled_sources]
