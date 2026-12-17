"""Хранилище на SQLite (aiosqlite).

Таблицы:
    users          — пользователи Telegram: id, имена, даты активности;
    subscriptions  — чаты, куда присылать уведомления (кто и когда подписал);
    keywords       — ключевые слова, исключения и регулярки (кто и когда добавил);
    posts          — все найденные материалы: текст, ссылка, даты, совпадения;
    seen_titles    — дедупликация по заголовку между источниками;
    state          — служебные значения (например, «первый запуск источника»);
    source_stats   — статистика и последние ошибки по источникам.

Почему SQLite: один процесс-бот, низкая интенсивность записи (десятки
материалов в день), нет отдельного сервера и паролей, резервная копия —
это файл. Схема написана обычным SQL, при росте нагрузки её несложно
перенести на PostgreSQL.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiosqlite

from .keywords import EXCLUDE_PREFIX, REGEX_PREFIX, normalize_phrase
from .models import NewsItem

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id       INTEGER PRIMARY KEY,
    username      TEXT,
    first_name    TEXT,
    last_name     TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL,
    events_count  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS subscriptions (
    chat_id   INTEGER PRIMARY KEY,
    chat_type TEXT,
    title     TEXT,
    added_by  INTEGER,
    added_at  TEXT NOT NULL,
    active    INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS keywords (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    phrase     TEXT NOT NULL,
    normalized TEXT NOT NULL UNIQUE,
    kind       TEXT NOT NULL DEFAULT 'keyword',
    created_by INTEGER,
    created_at TEXT NOT NULL,
    active     INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS posts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id    TEXT NOT NULL,
    source_title TEXT,
    source_kind  TEXT,
    uid          TEXT NOT NULL,
    title        TEXT,
    text         TEXT,
    search_text  TEXT NOT NULL DEFAULT '',
    url          TEXT,
    published_at TEXT,
    found_at     TEXT NOT NULL,
    matched      TEXT NOT NULL DEFAULT '[]',
    is_match     INTEGER NOT NULL DEFAULT 0,
    notified     INTEGER NOT NULL DEFAULT 0,
    notified_at  TEXT,
    UNIQUE (source_id, uid)
);

CREATE INDEX IF NOT EXISTS idx_posts_published ON posts (published_at);
CREATE INDEX IF NOT EXISTS idx_posts_found ON posts (found_at);
CREATE INDEX IF NOT EXISTS idx_posts_match ON posts (is_match, published_at);

CREATE TABLE IF NOT EXISTS seen_titles (
    title_hash TEXT PRIMARY KEY,
    seen_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS state (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS source_stats (
    source_id     TEXT PRIMARY KEY,
    last_ok_at    TEXT,
    last_error_at TEXT,
    last_error    TEXT,
    fetched_total INTEGER NOT NULL DEFAULT 0,
    matched_total INTEGER NOT NULL DEFAULT 0
);
"""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def make_title_hash(title: str) -> str:
    """Нормализованный отпечаток заголовка для кросс-источниковой дедупликации."""
    normalized = re.sub(r"[^0-9a-zа-яё]+", " ", title.lower().replace("ё", "е")).strip()
    return hashlib.sha1(normalized.encode("utf-8")).hexdigest()


def iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def keyword_kind(phrase: str) -> str:
    if phrase.startswith(EXCLUDE_PREFIX):
        return "exclusion"
    if phrase.lower().startswith(REGEX_PREFIX):
        return "regex"
    return "keyword"


class Storage:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._db: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    # --- жизненный цикл ----------------------------------------------

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self.path)
        self._db.row_factory = aiosqlite.Row
        await self._db.executescript(SCHEMA)
        await self._migrate()
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.commit()
        logger.info("База данных открыта: %s", self.path)

    async def _table_exists(self, name: str) -> bool:
        cursor = await self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        )
        return await cursor.fetchone() is not None

    async def _migrate(self) -> None:
        """Переносит данные из старой схемы (subscribers, seen) в новую."""
        if await self._table_exists("subscribers"):
            await self.db.execute(
                """
                INSERT OR IGNORE INTO subscriptions (chat_id, title, added_at, active)
                SELECT chat_id, title, subscribed_at, active FROM subscribers
                """
            )
            await self.db.execute("DROP TABLE subscribers")
            logger.info("Миграция: subscribers → subscriptions")

        if await self._table_exists("seen"):
            await self.db.execute(
                """
                INSERT OR IGNORE INTO posts
                    (source_id, uid, title, url, matched, published_at, found_at,
                     is_match, notified, notified_at, text, search_text,
                     source_title, source_kind)
                SELECT source_id, uid, title, url, COALESCE(matched, '[]'),
                       published_at, found_at,
                       CASE WHEN matched IS NOT NULL AND matched != '[]' THEN 1 ELSE 0 END,
                       CASE WHEN matched IS NOT NULL AND matched != '[]' THEN 1 ELSE 0 END,
                       CASE WHEN matched IS NOT NULL AND matched != '[]' THEN found_at ELSE NULL END,
                       '', '', '', ''
                FROM seen
                """
            )
            await self.db.execute("DROP TABLE seen")
            logger.info("Миграция: seen → posts")
        await self.db.commit()

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("Storage.connect() не был вызван")
        return self._db

    # --- пользователи -------------------------------------------------

    async def touch_user(
        self,
        user_id: int,
        username: str | None = None,
        first_name: str | None = None,
        last_name: str | None = None,
    ) -> None:
        now = iso(utcnow())
        async with self._lock:
            await self.db.execute(
                """
                INSERT INTO users (user_id, username, first_name, last_name,
                                   first_seen_at, last_seen_at, events_count)
                VALUES (?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(user_id) DO UPDATE SET
                    username     = COALESCE(excluded.username, users.username),
                    first_name   = COALESCE(excluded.first_name, users.first_name),
                    last_name    = COALESCE(excluded.last_name, users.last_name),
                    last_seen_at = excluded.last_seen_at,
                    events_count = users.events_count + 1
                """,
                (user_id, username, first_name, last_name, now, now),
            )
            await self.db.commit()

    async def user_count(self) -> int:
        cursor = await self.db.execute("SELECT COUNT(*) AS n FROM users")
        row = await cursor.fetchone()
        return int(row["n"]) if row else 0

    # --- подписки (чаты-получатели) -----------------------------------

    async def add_subscriber(
        self,
        chat_id: int,
        title: str = "",
        *,
        chat_type: str | None = None,
        added_by: int | None = None,
    ) -> bool:
        """Подписывает чат. Возвращает True, если подписка появилась заново."""
        async with self._lock:
            cursor = await self.db.execute(
                "SELECT active FROM subscriptions WHERE chat_id = ?", (chat_id,)
            )
            row = await cursor.fetchone()
            was_active = row is not None and int(row["active"]) == 1
            await self.db.execute(
                """
                INSERT INTO subscriptions (chat_id, chat_type, title, added_by, added_at, active)
                VALUES (?, ?, ?, ?, ?, 1)
                ON CONFLICT(chat_id) DO UPDATE SET
                    chat_type = COALESCE(excluded.chat_type, subscriptions.chat_type),
                    title = excluded.title,
                    added_by = CASE WHEN subscriptions.active = 0
                                    THEN excluded.added_by ELSE subscriptions.added_by END,
                    added_at = CASE WHEN subscriptions.active = 0
                                    THEN excluded.added_at ELSE subscriptions.added_at END,
                    active = 1
                """,
                (chat_id, chat_type, title, added_by, iso(utcnow())),
            )
            await self.db.commit()
        return not was_active

    async def remove_subscriber(self, chat_id: int) -> bool:
        async with self._lock:
            cursor = await self.db.execute(
                "UPDATE subscriptions SET active = 0 WHERE chat_id = ? AND active = 1",
                (chat_id,),
            )
            await self.db.commit()
            return cursor.rowcount > 0

    async def deactivate_subscriber(self, chat_id: int) -> None:
        await self.remove_subscriber(chat_id)

    async def subscribers(self) -> list[int]:
        cursor = await self.db.execute(
            "SELECT chat_id FROM subscriptions WHERE active = 1 ORDER BY chat_id"
        )
        rows = await cursor.fetchall()
        return [int(row["chat_id"]) for row in rows]

    async def subscriber_count(self) -> int:
        cursor = await self.db.execute(
            "SELECT COUNT(*) AS n FROM subscriptions WHERE active = 1"
        )
        row = await cursor.fetchone()
        return int(row["n"]) if row else 0

    # --- ключевые слова -----------------------------------------------

    async def keyword_count(self, *, include_inactive: bool = False) -> int:
        query = "SELECT COUNT(*) AS n FROM keywords"
        if not include_inactive:
            query += " WHERE active = 1"
        cursor = await self.db.execute(query)
        row = await cursor.fetchone()
        return int(row["n"]) if row else 0

    async def keyword_labels(self, *, active_only: bool = True) -> list[str]:
        query = "SELECT phrase FROM keywords"
        if active_only:
            query += " WHERE active = 1"
        query += " ORDER BY id"
        cursor = await self.db.execute(query)
        rows = await cursor.fetchall()
        return [str(row["phrase"]) for row in rows]

    async def list_keywords(self) -> list[dict[str, Any]]:
        cursor = await self.db.execute("SELECT * FROM keywords ORDER BY id")
        return [dict(row) for row in await cursor.fetchall()]

    async def add_keyword(self, phrase: str, created_by: int | None = None) -> bool:
        """Добавляет слово. False — если такое уже активно."""
        phrase = " ".join(phrase.split()).strip()
        if not phrase:
            return False
        normalized = normalize_phrase(phrase)
        kind = keyword_kind(phrase)
        now = iso(utcnow())
        async with self._lock:
            cursor = await self.db.execute(
                "SELECT id, active FROM keywords WHERE normalized = ?", (normalized,)
            )
            row = await cursor.fetchone()
            if row is None:
                await self.db.execute(
                    "INSERT INTO keywords (phrase, normalized, kind, created_by, created_at, active) "
                    "VALUES (?, ?, ?, ?, ?, 1)",
                    (phrase, normalized, kind, created_by, now),
                )
                added = True
            elif int(row["active"]) == 0:
                await self.db.execute(
                    "UPDATE keywords SET active = 1, phrase = ?, kind = ?, "
                    "created_by = ?, created_at = ? WHERE id = ?",
                    (phrase, kind, created_by, now, int(row["id"])),
                )
                added = True
            else:
                added = False
            await self.db.commit()
        return added

    async def remove_keyword(self, phrase: str) -> bool:
        normalized = normalize_phrase(phrase)
        async with self._lock:
            cursor = await self.db.execute(
                "UPDATE keywords SET active = 0 WHERE normalized = ? AND active = 1",
                (normalized,),
            )
            await self.db.commit()
            return cursor.rowcount > 0

    async def seed_keywords(
        self, labels: Iterable[str], created_by: int | None = None
    ) -> int:
        """Начальное наполнение из файла — только если таблица пуста."""
        if await self.keyword_count(include_inactive=True) > 0:
            return 0
        inserted = 0
        for label in labels:
            label = " ".join(label.split()).strip()
            if label and await self.add_keyword(label, created_by):
                inserted += 1
        return inserted

    # --- посты ---------------------------------------------------------

    @staticmethod
    def _post_dict(row: aiosqlite.Row) -> dict[str, Any]:
        try:
            matched = json.loads(row["matched"]) if row["matched"] else []
        except json.JSONDecodeError:
            matched = []
        return {
            "id": row["id"],
            "source_id": row["source_id"],
            "source_title": row["source_title"] or "",
            "source_kind": row["source_kind"] or "",
            "uid": row["uid"],
            "title": row["title"] or "",
            "text": row["text"] or "",
            "url": row["url"],
            "published_at": row["published_at"],
            "found_at": row["found_at"],
            "matched": matched,
            "is_match": bool(row["is_match"]),
            "notified": bool(row["notified"]),
        }

    async def post_exists(self, source_id: str, uid: str) -> bool:
        cursor = await self.db.execute(
            "SELECT 1 FROM posts WHERE source_id = ? AND uid = ?", (source_id, uid)
        )
        return await cursor.fetchone() is not None

    async def save_post(
        self,
        item: NewsItem,
        matched: list[str] | None = None,
        search_text: str = "",
    ) -> int:
        """Сохраняет материал. Повторный (source_id, uid) игнорируется."""
        matched = matched if matched is not None else item.matched
        async with self._lock:
            cursor = await self.db.execute(
                """
                INSERT OR IGNORE INTO posts
                    (source_id, source_title, source_kind, uid, title, text,
                     search_text, url, published_at, found_at, matched,
                     is_match, notified, notified_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL)
                """,
                (
                    item.source_id,
                    item.source_title[:200],
                    item.source_kind,
                    item.uid,
                    item.title[:1000],
                    item.text[:20000],
                    search_text[:60000],
                    item.url,
                    iso(item.published_at),
                    iso(utcnow()),
                    json.dumps(matched, ensure_ascii=False),
                    1 if matched else 0,
                ),
            )
            await self.db.commit()
            if cursor.lastrowid:
                return int(cursor.lastrowid)
            cursor = await self.db.execute(
                "SELECT id FROM posts WHERE source_id = ? AND uid = ?",
                (item.source_id, item.uid),
            )
            row = await cursor.fetchone()
            return int(row["id"]) if row else 0

    async def mark_notified(self, source_id: str, uid: str) -> None:
        async with self._lock:
            await self.db.execute(
                "UPDATE posts SET notified = 1, notified_at = ? "
                "WHERE source_id = ? AND uid = ?",
                (iso(utcnow()), source_id, uid),
            )
            await self.db.commit()

    async def post_count(self) -> int:
        cursor = await self.db.execute("SELECT COUNT(*) AS n FROM posts")
        row = await cursor.fetchone()
        return int(row["n"]) if row else 0

    async def match_count(self) -> int:
        cursor = await self.db.execute("SELECT COUNT(*) AS n FROM posts WHERE is_match = 1")
        row = await cursor.fetchone()
        return int(row["n"]) if row else 0

    async def stats(self) -> dict[str, int]:
        return {
            "users": await self.user_count(),
            "subscriptions": await self.subscriber_count(),
            "keywords": await self.keyword_count(),
            "posts": await self.post_count(),
            "matches": await self.match_count(),
        }

    async def matches_since(self, since: datetime) -> list[dict[str, Any]]:
        """Упоминания за период (для дневной сводки)."""
        cursor = await self.db.execute(
            """
            SELECT * FROM posts
            WHERE is_match = 1 AND COALESCE(published_at, found_at) >= ?
            ORDER BY COALESCE(published_at, found_at) DESC
            """,
            (iso(since),),
        )
        return [self._post_dict(row) for row in await cursor.fetchall()]

    async def search_posts(
        self,
        tokens: list[str],
        *,
        limit: int = 10,
        matches_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Поиск по сохранённым постам: все слова запроса должны встретиться.

        ``tokens`` — уже лемматизированные слова (см. KeywordMatcher.lemmatize_tokens).
        """
        where: list[str] = []
        params: list[Any] = []
        if matches_only:
            where.append("is_match = 1")
        for token in tokens:
            where.append("instr(' ' || search_text || ' ', ?) > 0")
            params.append(f" {token} ")
        query = "SELECT * FROM posts"
        if where:
            query += " WHERE " + " AND ".join(where)
        query += " ORDER BY COALESCE(published_at, found_at) DESC LIMIT ?"
        params.append(int(limit))
        cursor = await self.db.execute(query, params)
        return [self._post_dict(row) for row in await cursor.fetchall()]

    async def recent_posts(
        self, *, limit: int = 10, matches_only: bool = True
    ) -> list[dict[str, Any]]:
        where = " WHERE is_match = 1" if matches_only else ""
        cursor = await self.db.execute(
            "SELECT * FROM posts"
            + where
            + " ORDER BY COALESCE(published_at, found_at) DESC LIMIT ?",
            (int(limit),),
        )
        return [self._post_dict(row) for row in await cursor.fetchall()]

    async def backfill_search_text(self, lemmatize: Callable[[str], str]) -> int:
        """Заполняет search_text у постов, перенесённых из старой схемы."""
        cursor = await self.db.execute(
            "SELECT id, title, text FROM posts "
            "WHERE search_text = '' AND (COALESCE(title, '') != '' OR COALESCE(text, '') != '')"
        )
        rows = await cursor.fetchall()
        if not rows:
            return 0
        updates = []
        for row in rows:
            source = " ".join(part for part in (row["title"], row["text"]) if part)
            updates.append((lemmatize(source)[:60000], int(row["id"])))
        async with self._lock:
            await self.db.executemany(
                "UPDATE posts SET search_text = ? WHERE id = ?", updates
            )
            await self.db.commit()
        return len(updates)

    # --- дедупликация по заголовку ------------------------------------

    async def is_title_seen(self, title_hash: str) -> bool:
        cursor = await self.db.execute(
            "SELECT 1 FROM seen_titles WHERE title_hash = ?", (title_hash,)
        )
        return await cursor.fetchone() is not None

    async def mark_title_seen(self, title_hash: str) -> None:
        async with self._lock:
            await self.db.execute(
                "INSERT OR IGNORE INTO seen_titles (title_hash, seen_at) VALUES (?, ?)",
                (title_hash, iso(utcnow())),
            )
            await self.db.commit()

    async def cleanup_history(self, ttl_days: int) -> int:
        """Удаляет старые материалы, не являющиеся упоминаниями.

        Упоминания хранятся бессрочно — ради поиска по истории.
        """
        if ttl_days <= 0:
            return 0
        threshold = iso(utcnow() - timedelta(days=ttl_days))
        async with self._lock:
            cursor = await self.db.execute(
                "DELETE FROM posts WHERE is_match = 0 AND found_at < ?", (threshold,)
            )
            await self.db.execute("DELETE FROM seen_titles WHERE seen_at < ?", (threshold,))
            await self.db.commit()
            return cursor.rowcount

    # --- служебное состояние -----------------------------------------

    async def get_state(self, key: str) -> str | None:
        cursor = await self.db.execute("SELECT value FROM state WHERE key = ?", (key,))
        row = await cursor.fetchone()
        return str(row["value"]) if row else None

    async def set_state(self, key: str, value: str) -> None:
        async with self._lock:
            await self.db.execute(
                "INSERT INTO state (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
            await self.db.commit()

    # --- статистика источников ---------------------------------------

    async def record_poll(
        self,
        source_id: str,
        *,
        ok: bool,
        fetched: int,
        matched: int,
        error: str | None = None,
    ) -> None:
        now = iso(utcnow())
        async with self._lock:
            await self.db.execute(
                """
                INSERT INTO source_stats (source_id, last_ok_at, last_error_at, last_error,
                                          fetched_total, matched_total)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_id) DO UPDATE SET
                    last_ok_at    = CASE WHEN excluded.last_ok_at IS NOT NULL
                                         THEN excluded.last_ok_at ELSE source_stats.last_ok_at END,
                    last_error_at = CASE WHEN excluded.last_error_at IS NOT NULL
                                         THEN excluded.last_error_at ELSE source_stats.last_error_at END,
                    last_error    = CASE WHEN excluded.last_error_at IS NOT NULL
                                         THEN excluded.last_error ELSE source_stats.last_error END,
                    fetched_total = source_stats.fetched_total + excluded.fetched_total,
                    matched_total = source_stats.matched_total + excluded.matched_total
                """,
                (
                    source_id,
                    now if ok else None,
                    None if ok else now,
                    None if ok else (error or "")[:500],
                    fetched,
                    matched,
                ),
            )
            await self.db.commit()

    async def source_stats(self) -> dict[str, dict[str, Any]]:
        cursor = await self.db.execute("SELECT * FROM source_stats")
        rows = await cursor.fetchall()
        return {str(row["source_id"]): dict(row) for row in rows}

    async def totals(self) -> dict[str, int]:
        cursor = await self.db.execute(
            "SELECT COALESCE(SUM(fetched_total), 0) AS f, COALESCE(SUM(matched_total), 0) AS m "
            "FROM source_stats"
        )
        row = await cursor.fetchone()
        return {"fetched": int(row["f"]), "matched": int(row["m"])}
