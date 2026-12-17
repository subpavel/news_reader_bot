"""Диагностика источников без Telegram.

Запуск:
    python -m bot.check                       # источники по умолчанию и слова из файла
    python -m bot.check --user-id 123456789   # источники и слова пользователя из базы
    python -m bot.check --source dzen
    python -m bot.check --full                # печатать все материалы
"""

from __future__ import annotations

import argparse
import asyncio
import ssl
import sys

import aiohttp
import certifi

from .config import ConfigError, load_settings
from .keywords import KeywordMatcher, read_keyword_lines
from .sources import build_source
from .storage import Storage


async def check(user_id: int | None, source_id: str | None, full: bool) -> int:
    try:
        settings = load_settings(require_token=False)
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 2

    labels: list[str] = []
    sources_cfg = []
    if user_id is not None:
        storage = Storage(settings.database_file)
        await storage.connect()
        try:
            labels = await storage.keyword_labels(user_id)
            sources_cfg = await storage.user_sources(user_id)
        finally:
            await storage.close()
        if not sources_cfg:
            print(f"У пользователя {user_id} нет источников")
            return 1
    else:
        labels = read_keyword_lines(settings.keywords_path)
        sources_cfg = list(settings.sources)

    matcher = KeywordMatcher(
        entries=labels,
        morphology=settings.keywords.morphology,
        min_token_length=settings.keywords.min_token_length,
        case_sensitive_acronyms=settings.keywords.case_sensitive_acronyms,
    )
    sources = [
        build_source(cfg, settings, matcher)
        for cfg in sources_cfg
        if not source_id or cfg.id == source_id
    ]
    if not sources:
        print("Источники не найдены")
        return 1

    async with aiohttp.ClientSession(
        headers={"User-Agent": settings.user_agent},
        connector=aiohttp.TCPConnector(ssl=ssl.create_default_context(cafile=certifi.where())),
    ) as session:
        for source in sources:
            if source.cfg.type == "telegram":
                print(f"\n=== {source.title} [{source.id}] — наполняется апдейтами, пропуск")
                continue
            print(f"\n=== {source.title} [{source.id}] ({source.cfg.type})")
            try:
                items = await source.fetch(session)
            except Exception as exc:
                print(f"  ошибка: {type(exc).__name__}: {exc}")
                continue
            print(f"  получено материалов: {len(items)}")
            matched = 0
            for item in sorted(
                items,
                key=lambda i: i.published_at.timestamp() if i.published_at else 0,
                reverse=True,
            ):
                hits = matcher.match(item.search_text())
                if hits:
                    matched += 1
                if not hits and not full:
                    continue
                when = item.published_at.strftime("%d.%m %H:%M") if item.published_at else "—"
                print(f"  * {when} | {item.title[:90] or item.text[:90]!r}")
                if item.url:
                    print(f"    {item.url}")
                if hits:
                    print(f"    совпадения: {', '.join(hits)}")
            print(f"  совпадений: {matched} из {len(items)}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Проверка источников бота")
    parser.add_argument("--user-id", type=int, help="проверить источники и слова пользователя")
    parser.add_argument("--source", help="id источника")
    parser.add_argument("--full", action="store_true", help="печатать все материалы")
    args = parser.parse_args()
    return asyncio.run(check(args.user_id, args.source, args.full))


if __name__ == "__main__":
    raise SystemExit(main())
