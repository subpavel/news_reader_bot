"""Импорт ключевых слов и источников из файлов.

У каждого пользователя свои слова и источники, поэтому импорт всегда адресуется
пользователю (user_id).

Запуск из командной строки:
    python -m code.importer keywords keywords.txt --user-id 123456789
    python -m code.importer keywords keywords.txt --user-id 123456789 --replace
    python -m code.importer sources sources.yaml --user-id 123456789
    python -m code.importer sources sources.yaml --user-id 123456789 --replace

В боте то же самое делают команды /import_keywords и /import_sources.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from .config import (
    AppSettings,
    ConfigError,
    decode_text,
    load_settings,
    parse_sources_data,
)
from .keywords import normalize_phrase
from .storage import Storage

MAX_KEYWORD_LEN = 200


@dataclass
class ImportResult:
    added: int = 0
    existing: int = 0
    removed: int = 0
    skipped: int = 0

    def keywords_summary(self) -> str:
        return (
            f"добавлено {self.added}, уже было {self.existing}, "
            f"удалено {self.removed}, пропущено {self.skipped}"
        )

    def sources_summary(self) -> str:
        return (
            f"добавлено {self.added}, обновлено {self.existing}, "
            f"удалено {self.removed}"
        )


def parse_keyword_lines(text: str) -> tuple[list[str], int]:
    """Разбирает текстовый файл ключевых слов.

    Возвращает (валидные фразы, количество пропущенных строк).
    """
    labels: list[str] = []
    seen: set[str] = set()
    skipped = 0
    for raw in text.splitlines():
        line = " ".join(raw.strip().split())
        if not line or line.startswith("#"):
            continue
        if len(line) > MAX_KEYWORD_LEN:
            skipped += 1
            continue
        normalized = normalize_phrase(line)
        if normalized in seen:
            skipped += 1
            continue
        if line.lower().startswith("re:"):
            pattern = line[3:].strip()
            if not pattern:
                skipped += 1
                continue
            try:
                re.compile(pattern, re.IGNORECASE)
            except re.error:
                skipped += 1
                continue
        seen.add(normalized)
        labels.append(line)
    return labels, skipped


async def import_keywords(
    storage: Storage, user_id: int, text: str, *, replace: bool = False
) -> ImportResult:
    """Импортирует ключевые слова пользователю.

    По умолчанию — добавляет недостающие. При ``replace=True`` слова,
    которых нет в файле, деактивируются.
    """
    labels, skipped = parse_keyword_lines(text)
    result = ImportResult(skipped=skipped)

    if replace:
        new_normalized = {normalize_phrase(label) for label in labels}
        for current in await storage.keyword_labels(user_id):
            if normalize_phrase(current) not in new_normalized:
                if await storage.remove_keyword(user_id, current):
                    result.removed += 1

    for label in labels:
        if await storage.add_keyword(user_id, label):
            result.added += 1
        else:
            result.existing += 1
    return result


async def import_sources(
    storage: Storage, user_id: int, text: str, *, replace: bool = False
) -> ImportResult:
    """Импортирует источники пользователю (в таблицу user_sources).

    По умолчанию — дополняет и обновляет по id. При ``replace=True``
    источники пользователя, которых нет в файле, удаляются.
    """
    imported = parse_sources_data(text)
    current = await storage.user_sources(user_id)
    current_ids = {source.id for source in current}

    result = ImportResult()
    for source in imported:
        if source.id in current_ids:
            result.existing += 1
        else:
            result.added += 1

    if replace:
        new_ids = {source.id for source in imported}
        for source in current:
            if source.id not in new_ids and await storage.remove_user_source(user_id, source.id):
                result.removed += 1

    for source in imported:
        await storage.add_user_source(user_id, source)
    return result


async def _sqlite_connect(settings: AppSettings) -> Storage:
    storage = Storage(settings.database_file)
    await storage.connect()
    return storage


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m code.importer",
        description="Импорт ключевых слов и источников из файлов (для пользователя)",
    )
    subparsers = parser.add_subparsers(dest="kind", required=True)
    for name, help_text in (
        ("keywords", "ключевые слова (текстовый файл)"),
        ("sources", "источники (YAML)"),
    ):
        sub = subparsers.add_parser(name, help=help_text)
        sub.add_argument("file", help="путь к файлу импорта")
        sub.add_argument(
            "--user-id",
            type=int,
            required=True,
            help="Telegram user_id, которому импортируются настройки",
        )
        sub.add_argument(
            "--replace",
            action="store_true",
            help="заменить текущий набор содержимым файла",
        )
    args = parser.parse_args(argv)

    try:
        text = decode_text(Path(args.file).read_bytes())
    except OSError as exc:
        print(f"Не удалось прочитать файл: {exc}", file=sys.stderr)
        return 2

    async def run() -> ImportResult:
        settings = load_settings(require_token=False)
        storage = await _sqlite_connect(settings)
        try:
            if await storage.get_user(args.user_id) is None:
                raise ConfigError(
                    f"пользователь {args.user_id} ещё не писал боту — "
                    "пусть сначала отправит /start"
                )
            if args.kind == "keywords":
                return await import_keywords(
                    storage, args.user_id, text, replace=args.replace
                )
            return await import_sources(storage, args.user_id, text, replace=args.replace)
        finally:
            await storage.close()

    try:
        result = asyncio.run(run())
    except (ConfigError, ValueError, OSError) as exc:
        print(f"Ошибка импорта: {exc}", file=sys.stderr)
        return 2

    if args.kind == "keywords":
        print(f"Ключевые слова пользователя {args.user_id}: {result.keywords_summary()}.")
        print("Если бот запущен — отправьте /reload или перезапустите его.")
    else:
        print(f"Источники пользователя {args.user_id}: {result.sources_summary()}.")
        print("Если бот запущен — отправьте /reload или перезапустите его.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
