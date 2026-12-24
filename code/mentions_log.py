"""Файловый лог упоминаний: JSONL (машиночитаемый) и CSV (для Excel).

Запись идёт только для материалов, прошедших фильтр по словам (is_match=1).
Файлы общие для всех пользователей; повтор по uid не пишется. Ошибка записи
лога не должна ломать сбор и уведомления — монитор ловит исключения.
"""

from __future__ import annotations

import asyncio
import csv
import json
import logging
import threading
from pathlib import Path
from typing import Any

from filelock import FileLock

from .models import NewsItem
from .storage import iso, utcnow

logger = logging.getLogger(__name__)

CSV_COLUMNS = [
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
    "sentiment_needs_review",
]


class MentionsLog:
    def __init__(self, jsonl_path: str | Path, csv_path: str | Path) -> None:
        self.jsonl_path = Path(jsonl_path)
        self.csv_path = Path(csv_path)
        self._lock = asyncio.Lock()
        self._file_lock = threading.Lock()
        # Межпроцессный lock: collector и bot могут писать один и тот же лог.
        self._cross_process_lock = FileLock(str(self.jsonl_path) + ".lock", timeout=15)
        self._seen: set[str] = set()
        self._loaded = False

    @staticmethod
    def _key(source_id: str, uid: str) -> str:
        return f"{source_id}:{uid}"

    def _load_seen(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self.jsonl_path.exists():
            return
        try:
            with self.jsonl_path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    source_id = record.get("source_id")
                    uid = record.get("uid")
                    if source_id is not None and uid is not None:
                        self._seen.add(self._key(str(source_id), str(uid)))
        except OSError as exc:  # pragma: no cover - права/диск
            logger.warning("Не удалось прочитать %s: %s", self.jsonl_path, exc)

    def _record(
        self,
        item: NewsItem,
        matched: list[str],
        *,
        sentiment: str | None = None,
        sentiment_source: str | None = None,
        sentiment_confidence: float | None = None,
        needs_review: bool | None = None,
    ) -> dict[str, Any]:
        found_at = iso(utcnow())
        return {
            "found_at": found_at,
            "published_at": iso(item.published_at),
            "source_id": item.source_id,
            "source_title": item.source_title,
            "source_kind": item.source_kind,
            "author": item.author,
            "title": item.title,
            "url": item.url,
            "uid": item.uid,
            "matched": list(matched),
            "sentiment": sentiment,
            "sentiment_confidence": sentiment_confidence,
            "sentiment_source": sentiment_source,
            "sentiment_needs_review": (1 if needs_review else 0) if needs_review is not None else None,
        }

    def _append_sync(self, record: dict[str, Any]) -> None:
        with self._file_lock:
            self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
            with self.jsonl_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            self.csv_path.parent.mkdir(parents=True, exist_ok=True)
            csv_exists = self.csv_path.exists() and self.csv_path.stat().st_size > 0
            with self.csv_path.open("a", encoding="utf-8-sig", newline="") as handle:
                writer = csv.writer(handle, delimiter=";")
                if not csv_exists:
                    writer.writerow(CSV_COLUMNS)
                row = dict(record)
                row["matched"] = "; ".join(record.get("matched") or [])
                writer.writerow([row.get(column, "") for column in CSV_COLUMNS])

    async def write(
        self,
        item: NewsItem,
        matched: list[str],
        *,
        sentiment: str | None = None,
        sentiment_source: str | None = None,
        sentiment_confidence: float | None = None,
        needs_review: bool | None = None,
    ) -> bool:
        """Пишет запись один раз. Возвращает False, если uid уже был в логе."""
        if not matched:
            return False
        key = self._key(item.source_id, item.uid)
        record = self._record(
            item,
            matched,
            sentiment=sentiment,
            sentiment_source=sentiment_source,
            sentiment_confidence=sentiment_confidence,
            needs_review=needs_review,
        )
        async with self._lock:
            return await asyncio.to_thread(self._write_sync, key, record)

    def _write_sync(self, key: str, record: dict[str, Any]) -> bool:
        with self._cross_process_lock:
            if not self._loaded:
                self._load_seen()
            if key in self._seen:
                return False
            self._append_sync(record)
            self._seen.add(key)
            return True

    def _ensure_loaded_sync(self) -> None:
        with self._cross_process_lock:
            if not self._loaded:
                self._load_seen()

    async def ensure_loaded(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self._ensure_loaded_sync)
