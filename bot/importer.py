"""Импорт ключевых слов и источников из файлов.

Запуск из командной строки:
    python -m bot.importer keywords keywords.txt
    python -m bot.importer keywords keywords.txt --replace
    python -m bot.importer sources sources.yaml
    python -m bot.importer sources sources.yaml --replace

Ключевые слова добавляются в базу; источники — в файл config/sources.yaml,
который подхватывается при старте бота. Форматы описаны в README.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import yaml

from .config import (
    AppSettings,
    ConfigError,
    SourceConfig,
    decode_text,
    load_settings,
    merge_sources,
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
    storage: Storage, text: str, *, replace: bool = False
) -> ImportResult:
    """Импортирует ключевые слова в базу.

    По умолчанию — добавляет недостающие. При ``replace=True`` слова,
    которых нет в файле, деактивируются.
    """
    labels, skipped = parse_keyword_lines(text)
    result = ImportResult(skipped=skipped)

    if replace:
        new_normalized = {normalize_phrase(label) for label in labels}
        for current in await storage.keyword_labels():
            if normalize_phrase(current) not in new_normalized:
                if await storage.remove_keyword(current):
                    result.removed += 1

    for label in labels:
        if await storage.add_keyword(label):
            result.added += 1
        else:
            result.existing += 1
    return result


def import_sources(
    settings: AppSettings, text: str, *, replace: bool = False
) -> ImportResult:
    """Импортирует источники в ``config/sources.yaml``.

    По умолчанию — дополняет и обновляет по id. При ``replace=True``
    файл импортированных источников заменяется содержимым импорта.
    """
    imported = parse_sources_data(text)
    target = settings.sources_file_path

    current: list[SourceConfig] = []
    if target.is_file():
        try:
            current = parse_sources_data(decode_text(target.read_bytes()))
        except ConfigError as exc:
            raise ConfigError(f"ошибка в {target}: {exc}") from exc

    result = ImportResult()
    current_ids = {source.id for source in current}
    for source in imported:
        if source.id in current_ids:
            result.existing += 1
        else:
            result.added += 1

    if replace:
        new_ids = {source.id for source in imported}
        result.removed = sum(1 for source in current if source.id not in new_ids)
        merged = list(imported)
    else:
        merged = merge_sources(current, imported)

    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "sources": [
            source.model_dump(exclude_defaults=True, exclude_none=True)
            for source in merged
        ]
    }
    target.write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return result


async def _import_keywords_cli(settings: AppSettings, text: str, replace: bool) -> ImportResult:
    storage = Storage(settings.database_file)
    await storage.connect()
    try:
        return await import_keywords(storage, text, replace=replace)
    finally:
        await storage.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m bot.importer",
        description="Импорт ключевых слов и источников из файлов",
    )
    subparsers = parser.add_subparsers(dest="kind", required=True)
    for name, help_text in (
        ("keywords", "ключевые слова (текстовый файл)"),
        ("sources", "источники (YAML)"),
    ):
        sub = subparsers.add_parser(name, help=help_text)
        sub.add_argument("file", help="путь к файлу импорта")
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

    try:
        settings = load_settings(require_token=False)
        if args.kind == "keywords":
            result = asyncio.run(_import_keywords_cli(settings, text, args.replace))
            print(f"Ключевые слова: {result.keywords_summary()}.")
            print("Если бот уже запущен — отправьте ему /reload или перезапустите.")
        else:
            result = import_sources(settings, text, replace=args.replace)
            print(f"Источники: {result.sources_summary()}.")
            print(f"Файл: {settings.sources_file_path}")
            print("Перезапустите бота, чтобы источники применились.")
    except (ConfigError, ValueError, OSError) as exc:
        print(f"Ошибка импорта: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
