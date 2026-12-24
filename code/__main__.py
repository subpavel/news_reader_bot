"""Точка входа: python -m code [collector|bot|full]."""

from __future__ import annotations

import asyncio
import logging
import sys

from .app import run
from .collector import run_collector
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
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    mode = args[0].lower() if args else "auto"
    if mode not in {"auto", "collector", "bot", "full"}:
        print("Использование: python -m code [collector|bot|full]", file=sys.stderr)
        return 2

    try:
        settings = load_settings(require_token=False)
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 2

    setup_logging(settings.log_level)
    logger = logging.getLogger(__name__)

    if mode == "auto":
        mode = "full" if settings.enable_telegram else "collector"

    if mode in {"bot", "full"}:
        if not settings.enable_telegram:
            print(
                "ENABLE_TELEGRAM=false: Telegram-бот выключен. "
                "Включите его в .env или запустите collector.",
                file=sys.stderr,
            )
            return 2
        if not settings.telegram.token:
            print(
                "Не задан токен бота: укажите TG_BOT_TOKEN в .env "
                "(или работайте без бота: ENABLE_TELEGRAM=false / python -m code collector).",
                file=sys.stderr,
            )
            return 2

    logger.info(
        "Режим: %s; источников по умолчанию: %d; слова: %s",
        mode,
        len(settings.sources),
        settings.keywords_path,
    )
    try:
        if mode == "collector":
            asyncio.run(run_collector(settings))
        else:
            asyncio.run(run(settings, bot_only=(mode == "bot")))
    except KeyboardInterrupt:
        logger.info("Остановлено пользователем")
    except SystemExit as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
