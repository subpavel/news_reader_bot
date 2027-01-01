"""Отчёт по упоминаниям: CLI и данные для /export в боте.

Запуск:
    python -m code.report --since 30d --group-by source,author
    python -m code.report --since 7d --format csv --output report.csv
    python -m code.report --since 30d --format xlsx --output report.xlsx
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import sys
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from .config import ConfigError, load_settings
from .storage import Storage, iso, utcnow
from .timeutil import get_timezone

SENTIMENT_LABELS = {
    "positive": "Позитив",
    "neutral": "Нейтрально",
    "negative": "Негативно",
}


def parse_since(value: str) -> datetime | None:
    """'30d', '24h', '2026-01-01' или 'all' → момент времени UTC."""
    text = (value or "").strip().lower()
    if text in {"all", "все", "весь", "0", ""}:
        return None
    if text[-1:] in {"d", "д"} and text[:-1].isdigit():
        return utcnow() - timedelta(days=int(text[:-1]))
    if text[-1:] in {"h", "ч"} and text[:-1].isdigit():
        return utcnow() - timedelta(hours=int(text[:-1]))
    try:
        day = date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"непонятный период: {value!r} (пример: 30d, 24h, 2026-01-01)") from exc
    return datetime.combine(day, time.min, tzinfo=timezone.utc)


def normalize_group_by(value: str) -> list[str]:
    parts = [part.strip().lower() for part in value.replace("+", ",").split(",") if part.strip()]
    aliases = {
        "source": "source",
        "источник": "source",
        "author": "author",
        "автор": "author",
        "day": "day",
        "день": "day",
        "дни": "day",
        "pair": "pair",
        "источник+автор": "pair",
    }
    result: list[str] = []
    for part in parts:
        mapped = aliases.get(part, part)
        if mapped == "pair":
            result.extend(["source", "author"])
        elif mapped in {"source", "author", "day"}:
            if mapped not in result:
                result.append(mapped)
        else:
            raise ValueError(f"неизвестная группировка: {part!r}")
    return result or ["source", "author"]


def _row_time(row: dict[str, Any]) -> datetime:
    raw = row.get("published_at") or row.get("found_at")
    if not raw:
        return utcnow()
    try:
        parsed = datetime.fromisoformat(str(raw))
    except ValueError:
        return utcnow()
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _group_value(row: dict[str, Any], field: str, tz) -> str:
    if field == "source":
        return str(row.get("source_title") or row.get("source_id") or "—")
    if field == "author":
        return str(row.get("author") or "не указан")
    if field == "day":
        return _row_time(row).astimezone(tz).strftime("%Y-%m-%d")
    return str(row.get(field) or "—")


def _sentiment_of(row: dict[str, Any], name: str) -> str | None:
    value = row.get(name)
    return str(value) if value else None


def build_summary(
    rows: list[dict[str, Any]],
    group_by: list[str],
    tz_name: str = "Europe/Moscow",
    *,
    include_sentiment: bool = True,
) -> dict[str, Any]:
    """Группирует строки и считает количества и тональные колонки."""
    tz = get_timezone(tz_name)
    total = len(rows)
    has_sentiment = include_sentiment and any(
        _sentiment_of(row, "sentiment") not in {None, "unknown"}
        or bool(row.get("sentiment_needs_review"))
        for row in rows
    )
    buckets: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        key = tuple(_group_value(row, field, tz) for field in group_by)
        buckets[key].append(row)

    def describe(key: tuple[str, ...], items: list[dict[str, Any]]) -> dict[str, Any]:
        entry: dict[str, Any] = {field: key[index] for index, field in enumerate(group_by)}
        entry["count"] = len(items)
        entry["share"] = round(100.0 * len(items) / total, 1) if total else 0.0
        if has_sentiment:
            entry["positive"] = sum(1 for r in items if r.get("sentiment") == "positive")
            entry["neutral"] = sum(1 for r in items if r.get("sentiment") == "neutral")
            entry["negative"] = sum(1 for r in items if r.get("sentiment") == "negative")
            entry["review"] = sum(1 for r in items if r.get("sentiment_needs_review"))
            entry["unknown"] = sum(
                1
                for r in items
                if r.get("sentiment") in {None, "unknown"}
                and not r.get("sentiment_needs_review")
            )
        return entry

    groups = [describe(key, items) for key, items in buckets.items()]
    if group_by == ["day"]:
        groups.sort(key=lambda g: g["day"])
    else:
        groups.sort(key=lambda g: (-g["count"], tuple(str(g[f]) for f in group_by)))
    return {
        "columns": list(group_by),
        "rows": groups,
        "total": describe(("Всего",) * len(group_by), rows),
        "has_sentiment": has_sentiment,
        "total_count": total,
    }


def _headers(summary: dict[str, Any]) -> list[str]:
    names = {"source": "Источник", "author": "Автор", "day": "День"}
    headers = [names.get(field, field) for field in summary["columns"]]
    headers += ["Количество", "Доля от общего, %"]
    if summary["has_sentiment"]:
        headers += ["Позитив", "Нейтрально", "Негативно", "Без оценки"]
    return headers


def _row_cells(summary: dict[str, Any], row: dict[str, Any]) -> list[str]:
    cells = [str(row.get(field, "")) for field in summary["columns"]]
    count = row.get("count", 0)
    cells += [str(count), f"{row.get('share', 0):g}"]
    if summary["has_sentiment"]:
        classified = int(row.get("positive", 0)) + int(row.get("neutral", 0)) + int(row.get("negative", 0))

        def pct(value: int) -> str:
            return f"{value} ({100 * value / classified:.0f}%)" if classified else f"{value} (—)"

        cells += [
            pct(int(row.get("positive", 0))),
            pct(int(row.get("neutral", 0))),
            pct(int(row.get("negative", 0))),
            str(row.get("unknown", 0)),
        ]
    return cells


def summary_to_table(summary: dict[str, Any], *, note: bool = True) -> str:
    headers = _headers(summary)
    body = [_row_cells(summary, row) for row in summary["rows"]]
    total_cells = _row_cells(summary, summary["total"])
    all_rows = body + [total_cells]
    widths = [len(h) for h in headers]
    for cells in all_rows:
        for i, cell in enumerate(cells):
            widths[i] = max(widths[i], len(cell))
    lines: list[str] = []
    if note:
        lines.append(
            f"Выборка: {summary['total_count']} упоминаний. "
            "«Доля» — от всех упоминаний выборки; проценты в тональных колонках — "
            "от классифицированных в группе."
        )
        lines.append("")
    lines.append("  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)))
    lines.append("  ".join("-" * widths[i] for i in range(len(headers))))
    for cells in body:
        lines.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(cells)))
    lines.append("  ".join("-" * widths[i] for i in range(len(headers))))
    lines.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(total_cells)))
    return "\n".join(lines)


def _safe_csv_cells(cells: list[str]) -> list[str]:
    """Keep external text inert when CSV is opened in spreadsheet software."""
    return [
        "'" + cell
        if cell and (cell[0] in "\t\r\n" or cell.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")))
        else cell
        for cell in cells
    ]


def _append_xlsx_text(sheet: Any, cells: list[str]) -> None:
    """Export strings as literal text, including values starting with '='."""
    sheet.append(cells)
    for cell in sheet[sheet.max_row]:
        if isinstance(cell.value, str):
            cell.data_type = "s"


def summary_to_csv(summary: dict[str, Any]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(_headers(summary))
    for row in summary["rows"]:
        writer.writerow(_safe_csv_cells(_row_cells(summary, row)))
    writer.writerow(_safe_csv_cells(_row_cells(summary, summary["total"])))
    return ("\ufeff" + buffer.getvalue()).encode("utf-8")


def summary_to_xlsx(summary: dict[str, Any], *, title: str = "Отчёт") -> bytes:
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font
    except ImportError as exc:  # pragma: no cover - опциональная зависимость
        raise RuntimeError("для XLSX установите openpyxl (materials/requirements.txt)") from exc
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = title[:31]
    sheet.append(_headers(summary))
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    for row in summary["rows"]:
        _append_xlsx_text(sheet, _row_cells(summary, row))
    _append_xlsx_text(sheet, _row_cells(summary, summary["total"]))
    for cell in sheet[sheet.max_row]:
        cell.font = Font(bold=True)
    for column_cells in sheet.columns:
        width = max(len(str(cell.value or "")) for cell in column_cells)
        sheet.column_dimensions[column_cells[0].column_letter].width = min(max(width + 2, 12), 60)
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def render_report(summary: dict[str, Any], fmt: str) -> tuple[bytes, str, str]:
    """Возвращает (содержимое, расширение, media type)."""
    if fmt == "csv":
        return summary_to_csv(summary), "csv", "text/csv; charset=utf-8"
    if fmt == "xlsx":
        return (
            summary_to_xlsx(summary),
            "xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    if fmt == "table":
        return summary_to_table(summary).encode("utf-8"), "txt", "text/plain; charset=utf-8"
    raise ValueError(f"неизвестный формат: {fmt!r}")


async def fetch_rows(
    storage: Storage,
    since: datetime | None,
    *,
    user_id: int | None = None,
) -> list[dict[str, Any]]:
    since_dt = since or datetime(1970, 1, 1, tzinfo=timezone.utc)
    return await storage.matches_for_report(since_dt, user_id=user_id)


async def build_report(
    storage: Storage,
    since: datetime | None,
    group_by: list[str],
    *,
    user_id: int | None = None,
    tz_name: str = "Europe/Moscow",
    include_sentiment: bool = True,
) -> dict[str, Any]:
    rows = await fetch_rows(storage, since, user_id=user_id)
    return build_summary(rows, group_by, tz_name, include_sentiment=include_sentiment)


def detail_headers(include_sentiment: bool = True) -> list[str]:
    headers = ["Дата", "Источник", "Автор", "Заголовок", "Ссылка", "Совпадения"]
    if include_sentiment:
        headers += ["Тональность", "Источник метки"]
    return headers


def detail_cells(
    row: dict[str, Any], tz: Any, *, include_sentiment: bool = True
) -> list[str]:
    cells = [
        _row_time(row).astimezone(tz).strftime("%d.%m.%Y %H:%M"),
        row.get("source_title") or row.get("source_id") or "",
        row.get("author") or "",
        row.get("title") or "",
        row.get("url") or "",
        "; ".join(row.get("matched") or []),
    ]
    if include_sentiment:
        cells += [row.get("sentiment") or "", row.get("sentiment_source") or ""]
    return cells


def detail_rows_csv(
    rows: list[dict[str, Any]],
    tz_name: str = "Europe/Moscow",
    *,
    include_sentiment: bool = True,
) -> bytes:
    """CSV с построчным журналом (для /export)."""
    tz = get_timezone(tz_name)
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(detail_headers(include_sentiment))
    for row in rows:
        writer.writerow(_safe_csv_cells(detail_cells(row, tz, include_sentiment=include_sentiment)))
    return ("\ufeff" + buffer.getvalue()).encode("utf-8")


def detail_rows_xlsx(
    rows: list[dict[str, Any]],
    tz_name: str = "Europe/Moscow",
    *,
    include_sentiment: bool = True,
) -> bytes:
    """XLSX с построчным журналом (для /export)."""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font
    except ImportError as exc:  # pragma: no cover - опциональная зависимость
        raise RuntimeError("для XLSX установите openpyxl (materials/requirements.txt)") from exc
    tz = get_timezone(tz_name)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Упоминания"
    sheet.append(detail_headers(include_sentiment))
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    for row in rows:
        _append_xlsx_text(sheet, detail_cells(row, tz, include_sentiment=include_sentiment))
    for column_cells in sheet.columns:
        width = max(len(str(cell.value or "")) for cell in column_cells)
        sheet.column_dimensions[column_cells[0].column_letter].width = min(
            max(width + 2, 12), 60
        )
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


async def _run_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Отчёт по упоминаниям из SQLite")
    parser.add_argument("--since", default="30d", help="период: 30d, 24h, 2026-01-01, all")
    parser.add_argument(
        "--group-by",
        default="source,author",
        help="source, author, source,author (pair), day; можно несколько через запятую",
    )
    parser.add_argument("--format", choices=["table", "csv", "xlsx"], default="table")
    parser.add_argument("--output", help="файл для сохранения (для xlsx обязателен)")
    parser.add_argument("--user-id", type=int, help="только посты одного пользователя")
    args = parser.parse_args(argv)

    try:
        settings = load_settings(require_token=False)
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 2
    try:
        since = parse_since(args.since)
        group_by = normalize_group_by(args.group_by)
    except ValueError as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 2

    storage = Storage(settings.database_file)
    await storage.connect()
    try:
        summary = await build_report(
            storage,
            since,
            group_by,
            user_id=args.user_id,
            tz_name=settings.timezone,
            include_sentiment=(
                settings.sentiment_enabled and settings.sentiment_mode == "active"
            ),
        )
    finally:
        await storage.close()

    content, extension, _ = render_report(summary, args.format)
    if args.format == "table" and not args.output:
        print(content.decode("utf-8"))
        return 0
    if args.format == "table":
        print(content.decode("utf-8"))
        if args.output:
            from pathlib import Path

            Path(args.output).write_bytes(content)
        return 0
    if args.output:
        from pathlib import Path

        Path(args.output).write_bytes(content)
        print(f"Сохранено: {args.output} ({len(summary['rows'])} групп)")
        return 0
    if args.format == "xlsx":
        print("Для xlsx укажите --output FILE", file=sys.stderr)
        return 2
    sys.stdout.buffer.write(content)
    return 0


def main() -> int:
    return asyncio.run(_run_cli())


if __name__ == "__main__":
    raise SystemExit(main())
