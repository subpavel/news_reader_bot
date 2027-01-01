import csv
import io
from datetime import datetime, timezone
from pathlib import Path

import pytest

from code.config import SourceConfig
from code.models import NewsItem
from code.report import (
    build_report,
    build_summary,
    detail_rows_csv,
    detail_rows_xlsx,
    normalize_group_by,
    parse_since,
    summary_to_csv,
    summary_to_table,
    summary_to_xlsx,
)
from code.storage import Storage


def rows_for_summary() -> list[dict]:
    def row(source: str, author: str, sentiment: str | None, review: bool = False) -> dict:
        return {
            "source_title": source,
            "source_id": source.lower(),
            "author": author,
            "sentiment": sentiment,
            "sentiment_needs_review": review,
            "published_at": "2026-12-24T10:00:00+00:00",
            "found_at": "2026-12-24T10:00:00+00:00",
            "matched": ["АВО"],
            "title": "АВО провела встречу",
            "url": "https://example.com/1",
        }

    return [
        row("Frank Media", "Кямран Кичемайкин", "negative"),
        row("Frank Media", "Кямран Кичемайкин", "neutral"),
        row("Frank Media", "Кямран Кичемайкин", "positive"),
        row("Финам", "", None),
        row("Финам", "", None, review=True),
    ]


def test_parse_since_and_group_by() -> None:
    assert parse_since("all") is None
    assert parse_since("7d") < datetime.now(timezone.utc)
    assert parse_since("24h") < datetime.now(timezone.utc)
    assert parse_since("2026-01-01") == datetime(2026, 1, 1, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        parse_since("вчера")
    assert normalize_group_by("pair") == ["source", "author"]
    assert normalize_group_by("source,author") == ["source", "author"]
    assert normalize_group_by("day") == ["day"]
    with pytest.raises(ValueError):
        normalize_group_by("unknown")


def test_summary_counts_shares_and_sentiment() -> None:
    summary = build_summary(rows_for_summary(), ["source", "author"])
    assert summary["total_count"] == 5
    assert summary["has_sentiment"] is True
    by_key = {(r["source"], r["author"]): r for r in summary["rows"]}
    frank = by_key[("Frank Media", "Кямран Кичемайкин")]
    assert frank["count"] == 3
    assert frank["share"] == 60.0
    assert frank["positive"] == 1
    assert frank["neutral"] == 1
    assert frank["negative"] == 1
    assert frank["review"] == 0
    assert frank["unknown"] == 0

    finam = by_key[("Финам", "не указан")]
    assert finam["count"] == 2
    assert finam["review"] == 1
    assert finam["unknown"] == 1
    total = summary["total"]
    assert total["count"] == 5
    assert total["share"] == 100.0
    assert total["positive"] == 1 and total["negative"] == 1


def test_summary_without_sentiment_has_no_sentiment_columns() -> None:
    rows = rows_for_summary()
    for row in rows:
        row["sentiment"] = None
        row["sentiment_needs_review"] = False
    summary = build_summary(rows, ["source"])
    assert summary["has_sentiment"] is False
    headers = summary_to_table(summary).splitlines()[2]
    assert "Позитив" not in headers
    assert "Количество" in headers
    csv_rows = list(csv.reader(io.StringIO(summary_to_csv(summary).decode("utf-8-sig")), delimiter=";"))
    assert "Позитив" not in csv_rows[0]


def test_table_csv_xlsx_and_detail_csv() -> None:
    summary = build_summary(rows_for_summary(), ["source", "author"])
    table = summary_to_table(summary)
    assert "Всего" in table
    assert "Доля от общего" in table
    assert "Выборка: 5 упоминаний" in table

    csv_text = summary_to_csv(summary).decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(csv_text), delimiter=";"))
    assert rows[0][:2] == ["Источник", "Автор"]
    assert rows[-1][2] == "5"

    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(summary_to_xlsx(summary)))
    sheet = workbook.active
    assert sheet.cell(row=1, column=1).value == "Источник"
    assert sheet.max_row == len(summary["rows"]) + 2  # заголовок + группы + итог

    detail = detail_rows_csv(rows_for_summary()).decode("utf-8-sig")
    detail_rows = list(csv.reader(io.StringIO(detail), delimiter=";"))
    assert detail_rows[0][0] == "Дата"
    assert "Кямран Кичемайкин" in detail
    assert len(detail_rows) == 6

    from openpyxl import load_workbook

    detail_workbook = load_workbook(
        io.BytesIO(detail_rows_xlsx(rows_for_summary()))
    )
    detail_sheet = detail_workbook.active
    assert detail_sheet.cell(row=1, column=1).value == "Дата"
    assert detail_sheet.cell(row=1, column=8).value == "Источник метки"
    assert detail_sheet.max_row == 6


@pytest.mark.asyncio
async def test_report_deduplicates_shared_posts_across_users(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        await storage.touch_user(1)
        await storage.touch_user(2)
        item = NewsItem(
            source_id="src",
            source_title="Frank Media",
            source_kind="rss",
            uid="post-1",
            title="АВО провела встречу",
            author="Иван Петров",
        )
        item.published_at = datetime.now(timezone.utc)
        await storage.save_post(1, item, ["АВО"])
        await storage.save_post(2, item, ["АВО"])
        user_only = NewsItem(
            source_id="src2",
            source_title="Финам",
            source_kind="rss",
            uid="post-2",
            title="АВО: ещё одна новость",
            author="",
        )
        user_only.published_at = datetime.now(timezone.utc)
        await storage.save_post(2, user_only, ["АВО"])

        summary = await build_report(
            storage,
            None,
            ["source", "author"],
            tz_name="Europe/Moscow",
        )
        assert summary["total_count"] == 2

        personal = await build_report(
            storage,
            None,
            ["source"],
            user_id=1,
            tz_name="Europe/Moscow",
        )
        assert personal["total_count"] == 1
    finally:
        await storage.close()


@pytest.mark.parametrize("value", ["=1+1", "+1", "-1", "@SUM(1)", "  =1+1", "\tvalue"])
def test_spreadsheet_exports_preserve_external_values_as_text(value):
    from openpyxl import load_workbook

    row = rows_for_summary()[0]
    row.update(source_title=value, author=value, title=value)
    summary = build_summary([row], ["source", "author"])
    for payload, column_ids in [
        (summary_to_csv(summary), [0, 1]),
        (detail_rows_csv([row]), [1, 2, 3]),
    ]:
        cells = list(csv.reader(io.StringIO(payload.decode("utf-8-sig")), delimiter=";"))[1]
        for column in column_ids:
            assert cells[column] == "'" + value
    for payload, column_ids in [
        (summary_to_xlsx(summary), [1, 2]),
        (detail_rows_xlsx([row]), [2, 3, 4]),
    ]:
        sheet = load_workbook(io.BytesIO(payload)).active
        for column in column_ids:
            cell = sheet.cell(2, column)
            assert cell.value == value
            assert cell.data_type == "s"
