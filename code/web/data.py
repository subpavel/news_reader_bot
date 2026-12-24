"""Запросы и фильтры веб-кабинета (общий журнал организации)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from urllib.parse import urlencode

from ..config import AppSettings
from ..keywords import KeywordMatcher
from ..storage import Storage, iso, utcnow
from ..timeutil import get_timezone

SORT_OPTIONS = {
    "date_desc": "Сначала новые",
    "date_asc": "Сначала старые",
    "source_asc": "По источнику",
    "author_asc": "По автору",
}
PER_PAGE_OPTIONS = (25, 50, 100)
SENTIMENT_VALUES = ("positive", "neutral", "negative", "unknown")
_LEMMATIZERS: dict[bool, KeywordMatcher] = {}


def _lemmatizer(morphology: bool) -> KeywordMatcher:
    matcher = _LEMMATIZERS.get(morphology)
    if matcher is None:
        matcher = KeywordMatcher(entries=[], morphology=morphology)
        _LEMMATIZERS[morphology] = matcher
    return matcher


@dataclass
class Filters:
    date_from: str = ""
    date_to: str = ""
    source: str = ""
    author: str = ""
    kind: str = ""
    sentiment: str = ""
    word: str = ""
    q: str = ""
    needs_review: bool = False
    processed: str = ""
    important: str = ""
    sort: str = "date_desc"
    page: int = 1
    per_page: int = 50


def parse_filters(params: Any) -> Filters:
    def get(name: str) -> str:
        return str(params.get(name) or "").strip()

    def choice(value: str, options: tuple[str, ...] | set[str], default: str = "") -> str:
        return value if value in options else default

    try:
        page = max(1, int(get("page") or "1"))
    except ValueError:
        page = 1
    try:
        per_page = int(get("per_page") or "50")
    except ValueError:
        per_page = 50
    if per_page not in PER_PAGE_OPTIONS:
        per_page = 50
    sort = get("sort")
    if sort not in SORT_OPTIONS:
        sort = "date_desc"
    return Filters(
        date_from=get("date_from"),
        date_to=get("date_to"),
        source=get("source"),
        author=get("author"),
        kind=get("kind"),
        sentiment=choice(get("sentiment"), SENTIMENT_VALUES),
        word=get("word"),
        q=get("q"),
        needs_review=get("needs_review") in {"1", "on", "true", "yes"},
        processed=choice(get("processed"), {"0", "1"}),
        important=choice(get("important"), {"0", "1"}),
        sort=sort,
        page=page,
        per_page=per_page,
    )


def filters_to_query(
    filters: Filters, *, include_page: bool = True, extra: dict[str, str] | None = None
) -> str:
    params: list[tuple[str, str]] = []
    for field in (
        "date_from",
        "date_to",
        "source",
        "author",
        "kind",
        "sentiment",
        "word",
        "q",
        "processed",
        "important",
    ):
        value = getattr(filters, field)
        if value:
            params.append((field, value))
    if filters.needs_review:
        params.append(("needs_review", "1"))
    if filters.sort != "date_desc":
        params.append(("sort", filters.sort))
    if filters.per_page != 50:
        params.append(("per_page", str(filters.per_page)))
    if include_page and filters.page > 1:
        params.append(("page", str(filters.page)))
    if extra:
        params.extend((key, value) for key, value in extra.items() if value)
    return urlencode(params)


def _date_conditions(filters: Filters, settings: AppSettings) -> tuple[list[str], list[Any]]:
    conditions: list[str] = []
    params: list[Any] = []
    tz = get_timezone(settings.timezone)
    if filters.date_from:
        try:
            day = date.fromisoformat(filters.date_from)
        except ValueError:
            day = None
        if day is not None:
            start = datetime.combine(day, time.min, tzinfo=tz).astimezone(timezone.utc)
            conditions.append("COALESCE(p.published_at, p.found_at) >= ?")
            params.append(iso(start))
    if filters.date_to:
        try:
            day = date.fromisoformat(filters.date_to)
        except ValueError:
            day = None
        if day is not None:
            end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz).astimezone(
                timezone.utc
            )
            conditions.append("COALESCE(p.published_at, p.found_at) < ?")
            params.append(iso(end))
    return conditions, params


def build_where(
    filters: Filters, settings: AppSettings, viewer_user_id: int | None = None
) -> tuple[str, list[Any]]:
    conditions = ["p.is_match = 1"]
    params: list[Any] = []
    if viewer_user_id is None:
        conditions.append(
            "NOT EXISTS (SELECT 1 FROM posts p2 WHERE p2.source_id = p.source_id "
            "AND p2.uid = p.uid AND p2.is_match = 1 AND p2.id < p.id)"
        )
    else:
        # Одна запись на (source_id, uid): если у зрителя есть своя копия —
        # показываем её (его тональность/метки), иначе самую раннюю чужую.
        conditions.append(
            "NOT EXISTS (SELECT 1 FROM posts p2 WHERE p2.source_id = p.source_id "
            "AND p2.uid = p.uid AND p2.is_match = 1 AND p2.id <> p.id AND ("
            "(p2.user_id = ? AND p.user_id <> ?) OR "
            "((p2.user_id = ?) = (p.user_id = ?) AND p2.id < p.id)))"
        )
        params.extend(
            [viewer_user_id, viewer_user_id, viewer_user_id, viewer_user_id]
        )
    date_conditions, date_params = _date_conditions(filters, settings)
    conditions += date_conditions
    params += date_params

    if filters.source:
        conditions.append("p.source_id = ?")
        params.append(filters.source)
    if filters.kind:
        conditions.append("p.source_kind = ?")
        params.append(filters.kind)
    if filters.author:
        if filters.author == "__none__":
            conditions.append("(p.author IS NULL OR p.author = '')")
        else:
            conditions.append("p.author = ?")
            params.append(filters.author)
    if filters.sentiment:
        if filters.sentiment == "unknown":
            conditions.append("(p.sentiment IS NULL OR p.sentiment = 'unknown')")
        else:
            conditions.append("p.sentiment = ?")
            params.append(filters.sentiment)
    if filters.needs_review:
        conditions.append("p.sentiment_needs_review = 1")
    if filters.word:
        conditions.append(
            "EXISTS (SELECT 1 FROM json_each(COALESCE(p.matched, '[]')) AS j WHERE j.value = ?)"
        )
        params.append(filters.word)
    if filters.processed:
        conditions.append("p.processed = ?")
        params.append(int(filters.processed))
    if filters.important:
        conditions.append("p.important = ?")
        params.append(int(filters.important))
    if filters.q:
        tokens = _lemmatizer(settings.keywords.morphology).lemmatize_tokens(filters.q)
        for token in tokens[:8]:
            conditions.append("(' ' || p.search_text || ' ') LIKE ?")
            params.append(f"% {token} %")
    return " AND ".join(conditions), params


def _order(sort: str) -> str:
    return {
        "date_asc": "COALESCE(p.published_at, p.found_at) ASC, p.id ASC",
        "source_asc": "COALESCE(p.source_title, p.source_id) ASC, "
        "COALESCE(p.published_at, p.found_at) DESC",
        "author_asc": "COALESCE(p.author, '') ASC, COALESCE(p.published_at, p.found_at) DESC",
    }.get(sort, "COALESCE(p.published_at, p.found_at) DESC, p.id DESC")


async def journal_rows(
    storage: Storage,
    filters: Filters,
    settings: AppSettings,
    viewer_user_id: int | None = None,
) -> tuple[list[dict[str, Any]], int, int]:
    where, params = build_where(filters, settings, viewer_user_id)
    cursor = await storage.db.execute(
        f"SELECT COUNT(*) AS n FROM posts p WHERE {where}", params
    )
    total = int((await cursor.fetchone())["n"])
    cursor = await storage.db.execute(
        f"SELECT p.* FROM posts p WHERE {where} ORDER BY {_order(filters.sort)} "
        "LIMIT ? OFFSET ?",
        [*params, filters.per_page, (filters.page - 1) * filters.per_page],
    )
    rows = [Storage._post_dict(row) for row in await cursor.fetchall()]
    pages = max(1, math.ceil(total / filters.per_page)) if total else 1
    return rows, total, pages


async def all_rows(
    storage: Storage,
    filters: Filters,
    settings: AppSettings,
    viewer_user_id: int | None = None,
) -> list[dict[str, Any]]:
    where, params = build_where(filters, settings, viewer_user_id)
    cursor = await storage.db.execute(
        f"SELECT p.* FROM posts p WHERE {where} ORDER BY {_order('date_desc')}", params
    )
    return [Storage._post_dict(row) for row in await cursor.fetchall()]


async def filter_options(storage: Storage, settings: AppSettings) -> dict[str, Any]:
    sources = [
        dict(row)
        for row in await (
            await storage.db.execute(
                "SELECT DISTINCT p.source_id AS id, "
                "COALESCE(NULLIF(p.source_title, ''), p.source_id) AS title "
                "FROM posts p WHERE p.is_match = 1 ORDER BY title"
            )
        ).fetchall()
    ]
    authors = [
        str(row["author"])
        for row in await (
            await storage.db.execute(
                "SELECT DISTINCT author FROM posts "
                "WHERE is_match = 1 AND author IS NOT NULL AND author <> '' "
                "ORDER BY author LIMIT 500"
            )
        ).fetchall()
    ]
    kinds = [
        str(row["source_kind"])
        for row in await (
            await storage.db.execute(
                "SELECT DISTINCT source_kind FROM posts "
                "WHERE is_match = 1 AND source_kind IS NOT NULL AND source_kind <> '' "
                "ORDER BY source_kind"
            )
        ).fetchall()
    ]
    words = [
        str(row["word"])
        for row in await (
            await storage.db.execute(
                "SELECT DISTINCT j.value AS word FROM posts p, "
                "json_each(COALESCE(p.matched, '[]')) AS j "
                "WHERE p.is_match = 1 AND j.value <> '' ORDER BY word LIMIT 200"
            )
        ).fetchall()
    ]
    return {"sources": sources, "authors": authors, "kinds": kinds, "words": words}


async def get_mention(storage: Storage, post_id: int) -> dict[str, Any] | None:
    cursor = await storage.db.execute(
        "SELECT * FROM posts WHERE id = ? AND is_match = 1", (post_id,)
    )
    row = await cursor.fetchone()
    return Storage._post_dict(row) if row is not None else None


async def update_mention(
    storage: Storage,
    post_id: int,
    *,
    processed: bool,
    important: bool,
    sentiment: str,
) -> bool:
    """Ручные отметки и ручная тональность — на всех копиях поста у пользователей."""
    row = await get_mention(storage, post_id)
    if row is None:
        return False
    source_id = row["source_id"]
    uid = row["uid"]
    async with storage._lock:
        await storage.db.execute(
            "UPDATE posts SET processed = ?, important = ? WHERE source_id = ? AND uid = ?",
            (1 if processed else 0, 1 if important else 0, source_id, uid),
        )
        if sentiment == "clear":
            await storage.db.execute(
                "UPDATE posts SET sentiment = NULL, sentiment_source = NULL, "
                "sentiment_needs_review = 0, sentiment_provider = NULL, "
                "sentiment_confidence = NULL, sentiment_at = NULL "
                "WHERE source_id = ? AND uid = ?",
                (source_id, uid),
            )
        elif sentiment in SENTIMENT_VALUES:
            await storage.db.execute(
                "UPDATE posts SET sentiment = ?, sentiment_source = 'manual', "
                "sentiment_provider = 'manual', sentiment_confidence = 1.0, "
                "sentiment_needs_review = 0, sentiment_at = ? "
                "WHERE source_id = ? AND uid = ?",
                (sentiment, iso(utcnow()), source_id, uid),
            )
        await storage.db.commit()
    return True
