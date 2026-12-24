import csv
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from code.mentions_log import CSV_COLUMNS, MentionsLog
from code.models import NewsItem


def make_item(uid: str, title: str = "АВО провела встречу", author: str = "Иван Петров") -> NewsItem:
    return NewsItem(
        source_id="src",
        source_title="Лента",
        source_kind="rss",
        uid=uid,
        title=title,
        author=author,
        url=f"https://example.com/{uid}",
        published_at=datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc),
    )


def read_csv(path: Path) -> list[list[str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.reader(handle, delimiter=";"))


@pytest.mark.asyncio
async def test_writes_jsonl_and_csv_with_fields(workdir: Path) -> None:
    log = MentionsLog(workdir / "mentions.jsonl", workdir / "mentions.csv")
    item = make_item("1")
    assert await log.write(item, ["АВО"]) is True

    lines = (workdir / "mentions.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    for field in (
        "found_at",
        "published_at",
        "source_id",
        "source_title",
        "source_kind",
        "author",
        "title",
        "url",
        "uid",
        "matched",
        "sentiment",
        "sentiment_confidence",
        "sentiment_source",
    ):
        assert field in record
    assert record["author"] == "Иван Петров"
    assert record["matched"] == ["АВО"]
    assert record["sentiment"] is None
    assert record["published_at"].startswith("2026-12-24T10:00:00")

    rows = read_csv(workdir / "mentions.csv")
    assert rows[0] == CSV_COLUMNS
    assert len(rows) == 2
    body = dict(zip(rows[0], rows[1]))
    assert body["author"] == "Иван Петров"
    assert body["matched"] == "АВО"


@pytest.mark.asyncio
async def test_duplicate_uid_is_not_written_twice(workdir: Path) -> None:
    log = MentionsLog(workdir / "mentions.jsonl", workdir / "mentions.csv")
    item = make_item("1")
    assert await log.write(item, ["АВО"]) is True
    assert await log.write(item, ["АВО"]) is False

    other = make_item("2", title="АВО: другое")
    assert await log.write(other, ["АВО"]) is True
    assert len((workdir / "mentions.jsonl").read_text(encoding="utf-8").splitlines()) == 2

    # после «перезапуска» дубль определяется по уже существующему файлу
    restarted = MentionsLog(workdir / "mentions.jsonl", workdir / "mentions.csv")
    assert await restarted.write(item, ["АВО"]) is False
    assert await restarted.write(make_item("3"), ["АВО"]) is True


@pytest.mark.asyncio
async def test_no_write_without_matches(workdir: Path) -> None:
    log = MentionsLog(workdir / "mentions.jsonl", workdir / "mentions.csv")
    assert await log.write(make_item("1"), []) is False
    assert not (workdir / "mentions.jsonl").exists()
