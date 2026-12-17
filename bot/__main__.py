"""Точка входа: python -m bot."""

from __future__ import annotations

import asyncio
import logging
import sys

from .app import run
from .config import ConfigError, load_settings


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    logging.getLogger("aiogram.dispatcher").setLevel(logging.WARNING)


def main() -> int:
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 2

    setup_logging(settings.log_level)
    logging.getLogger(__name__).info(
        "Источников в конфигурации: %d, ключевые слова: %s",
        len(settings.sources),
        settings.keywords_path,
    )
    try:
        asyncio.run(run(settings))
    except KeyboardInterrupt:
        logging.getLogger(__name__).info("Остановлено пользователем")
    except SystemExit as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
