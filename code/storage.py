"""Хранилище на SQLite (aiosqlite). Всё личное: у каждого пользователя свои
ключевые слова и источники.

Таблицы:
    users         — пользователи Telegram, флаг паузы, признак выданных дефолтов;
    user_keywords — ключевые слова пользователя (у каждого свои);
    user_sources  — источники пользователя (у каждого свои);
    posts         — найденные материалы пользователя: текст, ссылка, совпадения;
    seen_titles   — дедупликация по заголовку в рамках пользователя;
    state         — служебные значения (базовый опрос источников);
    source_stats  — статистика и ошибки по источникам пользователей.

Почему SQLite: один процесс-бот, низкая интенсивность записи, нет отдельного
сервера и паролей, резервная копия — файл. Схема обычным SQL, при росте
нагрузки переносится на PostgreSQL.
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

from .config import SourceConfig
from .keywords import EXCLUDE_PREFIX, REGEX_PREFIX, normalize_phrase
from .models import NewsItem

logger = logging.getLogger(__name__)

USERS_TABLE = """
CREATE TABLE IF NOT EXISTS users (
    user_id         INTEGER PRIMARY KEY,
    username        TEXT,
    first_name      TEXT,
    last_name       TEXT,
    first_seen_at   TEXT NOT NULL,
    last_seen_at    TEXT NOT NULL,
    events_count    INTEGER NOT NULL DEFAULT 0,
    paused          INTEGER NOT NULL DEFAULT 0,
    defaults_seeded INTEGER NOT NULL DEFAULT 0,
    bot_started     INTEGER NOT NULL DEFAULT 0
);
"""

WEB_USERS_TABLE = """
CREATE TABLE IF NOT EXISTS web_users (
    login         TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL,
    user_id       INTEGER NOT NULL UNIQUE,
    role          TEXT NOT NULL DEFAULT 'user',
    source        TEXT NOT NULL DEFAULT 'registration',
    created_at    TEXT NOT NULL,
    active        INTEGER NOT NULL DEFAULT 1
);
"""

USER_SETTINGS_TABLE = """
CREATE TABLE IF NOT EXISTS user_settings (
    user_id    INTEGER NOT NULL,
    key        TEXT NOT NULL,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, key)
);
"""

USER_KEYWORDS_TABLE = """
CREATE TABLE IF NOT EXISTS user_keywords (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    phrase     TEXT NOT NULL,
    normalized TEXT NOT NULL,
    kind       TEXT NOT NULL DEFAULT 'keyword',
    created_at TEXT NOT NULL,
    active     INTEGER NOT NULL DEFAULT 1,
    UNIQUE (user_id, normalized)
);
"""

USER_SOURCES_TABLE = """
CREATE TABLE IF NOT EXISTS user_sources (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL,
    source_id    TEXT NOT NULL,
    type         TEXT NOT NULL,
    title        TEXT,
    enabled      INTEGER NOT NULL DEFAULT 1,
    url          TEXT,
    query        TEXT,
    username     TEXT,
    chat_id      TEXT,
    item_selector  TEXT NOT NULL DEFAULT '',
    title_selector TEXT NOT NULL DEFAULT '',
    text_selector  TEXT NOT NULL DEFAULT '',
    author_selector TEXT NOT NULL DEFAULT '',
    link_selector  TEXT NOT NULL DEFAULT '',
    date_selector  TEXT NOT NULL DEFAULT '',
    interval_sec INTEGER,
    max_items    INTEGER NOT NULL DEFAULT 30,
    window_days  INTEGER NOT NULL DEFAULT 7,
    language     TEXT NOT NULL DEFAULT 'ru',
    created_at   TEXT NOT NULL,
    UNIQUE (user_id, source_id)
);
"""

POSTS_TABLE = """
CREATE TABLE IF NOT EXISTS posts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL,
    source_id    TEXT NOT NULL,
    source_title TEXT,
    source_kind  TEXT,
    uid          TEXT NOT NULL,
    title        TEXT,
    text         TEXT,
    author       TEXT NOT NULL DEFAULT '',
    search_text  TEXT NOT NULL DEFAULT '',
    url          TEXT,
    published_at TEXT,
    found_at     TEXT NOT NULL,
    matched      TEXT NOT NULL DEFAULT '[]',
    is_match     INTEGER NOT NULL DEFAULT 0,
    notified     INTEGER NOT NULL DEFAULT 0,
    notified_at  TEXT,
    sentiment                 TEXT,
    sentiment_p_positive      REAL,
    sentiment_p_neutral       REAL,
    sentiment_p_negative      REAL,
    sentiment_confidence      REAL,
    sentiment_relevant_p      REAL,
    sentiment_source          TEXT,
    sentiment_provider        TEXT,
    sentiment_model           TEXT,
    sentiment_prompt_version  TEXT,
    sentiment_raw             TEXT,
    sentiment_cost_rub        REAL,
    sentiment_at              TEXT,
    sentiment_needs_review    INTEGER NOT NULL DEFAULT 0,
    processed    INTEGER NOT NULL DEFAULT 0,
    important    INTEGER NOT NULL DEFAULT 0,
    UNIQUE (user_id, source_id, uid)
);
"""

SEEN_TITLES_TABLE = """
CREATE TABLE IF NOT EXISTS seen_titles (
    user_id    INTEGER NOT NULL,
    title_hash TEXT NOT NULL,
    seen_at    TEXT NOT NULL,
    PRIMARY KEY (user_id, title_hash)
);
"""

OTHER_TABLES = """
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

INDEXES = """
CREATE INDEX IF NOT EXISTS idx_posts_user_published ON posts (user_id, published_at);
CREATE INDEX IF NOT EXISTS idx_posts_user_match ON posts (user_id, is_match, published_at);
CREATE INDEX IF NOT EXISTS idx_posts_user_source ON posts (user_id, source_id);
CREATE INDEX IF NOT EXISTS idx_posts_user_author ON posts (user_id, author);
CREATE INDEX IF NOT EXISTS idx_posts_user_sentiment ON posts (user_id, sentiment);
CREATE INDEX IF NOT EXISTS idx_posts_pending ON posts (is_match, notified, found_at);
CREATE INDEX IF NOT EXISTS idx_user_keywords_user ON user_keywords (user_id, active);
CREATE INDEX IF NOT EXISTS idx_user_sources_user ON user_sources (user_id);
"""

SCHEMA = (
    USERS_TABLE
    + WEB_USERS_TABLE
    + USER_SETTINGS_TABLE
    + USER_KEYWORDS_TABLE
    + USER_SOURCES_TABLE
    + POSTS_TABLE
    + SEEN_TITLES_TABLE
    + OTHER_TABLES
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def make_title_hash(title: str) -> str:
    """Нормализованный отпечаток заголовка для дедупликации внутри пользователя."""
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
        self._mark_existing_started = False

    # --- жизненный цикл ----------------------------------------------

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self.path)
        self._db.row_factory = aiosqlite.Row
        await self._db.executescript(SCHEMA)
        await self._migrate()
        await self._db.executescript(INDEXES)
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.commit()
        logger.info("База данных открыта: %s", self.path)

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("Storage.connect() не был вызван")
        return self._db

    async def _table_exists(self, name: str) -> bool:
        cursor = await self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        )
        return await cursor.fetchone() is not None

    async def _columns(self, table: str) -> list[str]:
        cursor = await self.db.execute(f"PRAGMA table_info({table})")
        return [str(row["name"]) for row in await cursor.fetchall()]

    async def _ensure_column(self, table: str, name: str, definition: str) -> None:
        if name not in await self._columns(table):
            await self.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
            await self.db.commit()

    async def _migrate(self) -> None:
        """Переносит данные из старой глобальной схемы в пользовательскую."""
        await self._ensure_column("users", "paused", "INTEGER NOT NULL DEFAULT 0")
        await self._ensure_column("users", "defaults_seeded", "INTEGER NOT NULL DEFAULT 0")
        for column in (
            "item_selector",
            "title_selector",
            "text_selector",
            "author_selector",
            "link_selector",
            "date_selector",
        ):
            await self._ensure_column("user_sources", column, "TEXT NOT NULL DEFAULT ''")
        if "bot_started" not in await self._columns("users"):
            await self._ensure_column("users", "bot_started", "INTEGER NOT NULL DEFAULT 0")
            # Старые пользователи уже общались с ботом — считаем, что чат открыт.
            await self.db.execute("UPDATE users SET bot_started = 1")
            await self.db.commit()
            self._mark_existing_started = True

        # Старые подписки на чаты → пользователи (только личные чаты).
        if await self._table_exists("subscriptions"):
            now = iso(utcnow())
            cursor = await self.db.execute(
                "SELECT chat_id, title FROM subscriptions WHERE active = 1 AND chat_id > 0"
            )
            for row in await cursor.fetchall():
                await self.db.execute(
                    "INSERT OR IGNORE INTO users "
                    "(user_id, first_name, first_seen_at, last_seen_at, events_count) "
                    "VALUES (?, ?, ?, ?, 0)",
                    (int(row["chat_id"]), row["title"], now, now),
                )
            await self.db.execute("DROP TABLE subscriptions")
            await self.db.commit()
            logger.info("Миграция: subscriptions → users")

        # Глобальные ключевые слова → каждому существующему пользователю.
        if await self._table_exists("keywords"):
            cursor = await self.db.execute(
                "SELECT phrase, normalized, kind FROM keywords WHERE active = 1"
            )
            keywords = await cursor.fetchall()
            cursor = await self.db.execute("SELECT user_id FROM users")
            users = await cursor.fetchall()
            now = iso(utcnow())
            for user in users:
                for keyword in keywords:
                    await self.db.execute(
                        "INSERT OR IGNORE INTO user_keywords "
                        "(user_id, phrase, normalized, kind, created_at, active) "
                        "VALUES (?, ?, ?, ?, ?, 1)",
                        (
                            int(user["user_id"]),
                            keyword["phrase"],
                            keyword["normalized"],
                            keyword["kind"],
                            now,
                        ),
                    )
            await self.db.execute("DROP TABLE keywords")
            await self.db.commit()
            logger.info("Миграция: keywords → user_keywords")

        if "user_id" not in await self._columns("posts"):
            await self._rebuild_posts()
        if "user_id" not in await self._columns("seen_titles"):
            await self._rebuild_seen_titles()

        # Аддитивные колонки ТЗ: автор, тональность, ручные отметки.
        for column, definition in (
            ("author", "TEXT NOT NULL DEFAULT ''"),
            ("sentiment", "TEXT"),
            ("sentiment_p_positive", "REAL"),
            ("sentiment_p_neutral", "REAL"),
            ("sentiment_p_negative", "REAL"),
            ("sentiment_confidence", "REAL"),
            ("sentiment_relevant_p", "REAL"),
            ("sentiment_source", "TEXT"),
            ("sentiment_provider", "TEXT"),
            ("sentiment_model", "TEXT"),
            ("sentiment_prompt_version", "TEXT"),
            ("sentiment_raw", "TEXT"),
            ("sentiment_cost_rub", "REAL"),
            ("sentiment_at", "TEXT"),
            ("sentiment_needs_review", "INTEGER NOT NULL DEFAULT 0"),
            ("processed", "INTEGER NOT NULL DEFAULT 0"),
            ("important", "INTEGER NOT NULL DEFAULT 0"),
        ):
            await self._ensure_column("posts", column, definition)
        if self._mark_existing_started:
            await self.db.execute("UPDATE users SET bot_started = 1")
        await self.db.commit()

    async def _user_ids_or_zero(self) -> list[int]:
        cursor = await self.db.execute("SELECT user_id FROM users")
        user_ids = [int(row["user_id"]) for row in await cursor.fetchall()]
        return user_ids or [0]

    async def _rebuild_posts(self) -> None:
        cursor = await self.db.execute("SELECT * FROM posts")
        rows = await cursor.fetchall()
        user_ids = await self._user_ids_or_zero()
        await self.db.execute("ALTER TABLE posts RENAME TO posts_old")
        await self.db.execute(POSTS_TABLE)
        for row in rows:
            for user_id in user_ids:
                await self.db.execute(
                    "INSERT OR IGNORE INTO posts "
                    "(user_id, source_id, source_title, source_kind, uid, title, text, "
                    " search_text, url, published_at, found_at, matched, is_match, "
                    " notified, notified_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        user_id,
                        row["source_id"],
                        row["source_title"],
                        row["source_kind"],
                        row["uid"],
                        row["title"],
                        row["text"],
                        row["search_text"],
                        row["url"],
                        row["published_at"],
                        row["found_at"],
                        row["matched"],
                        row["is_match"],
                        row["notified"],
                        row["notified_at"],
                    ),
                )
        await self.db.execute("DROP TABLE posts_old")
        await self.db.commit()
        logger.info("Миграция: posts получили user_id (%d строк)", len(rows))

    async def _rebuild_seen_titles(self) -> None:
        cursor = await self.db.execute("SELECT title_hash, seen_at FROM seen_titles")
        rows = await cursor.fetchall()
        user_ids = await self._user_ids_or_zero()
        await self.db.execute("ALTER TABLE seen_titles RENAME TO seen_titles_old")
        await self.db.execute(SEEN_TITLES_TABLE)
        for row in rows:
            for user_id in user_ids:
                await self.db.execute(
                    "INSERT OR IGNORE INTO seen_titles (user_id, title_hash, seen_at) "
                    "VALUES (?, ?, ?)",
                    (user_id, row["title_hash"], row["seen_at"]),
                )
        await self.db.execute("DROP TABLE seen_titles_old")
        await self.db.commit()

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

    async def get_user(self, user_id: int) -> dict[str, Any] | None:
        cursor = await self.db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def user_ids(self) -> list[int]:
        cursor = await self.db.execute("SELECT user_id FROM users ORDER BY user_id")
        return [int(row["user_id"]) for row in await cursor.fetchall()]

    async def user_count(self) -> int:
        cursor = await self.db.execute("SELECT COUNT(*) AS n FROM users")
        row = await cursor.fetchone()
        return int(row["n"]) if row else 0

    async def set_user_paused(self, user_id: int, paused: bool) -> None:
        async with self._lock:
            await self.db.execute(
                "UPDATE users SET paused = ? WHERE user_id = ?", (1 if paused else 0, user_id)
            )
            await self.db.commit()

    async def is_user_paused(self, user_id: int) -> bool:
        cursor = await self.db.execute("SELECT paused FROM users WHERE user_id = ?", (user_id,))
        row = await cursor.fetchone()
        return bool(row and int(row["paused"]))

    async def mark_defaults_seeded(self, user_id: int) -> None:
        async with self._lock:
            await self.db.execute(
                "UPDATE users SET defaults_seeded = 1 WHERE user_id = ?", (user_id,)
            )
            await self.db.commit()

    # --- веб-пользователи ---------------------------------------------

    async def get_web_account(self, login: str) -> dict[str, Any] | None:
        cursor = await self.db.execute(
            "SELECT * FROM web_users WHERE login = ?", (str(login).strip(),)
        )
        row = await cursor.fetchone()
        return dict(row) if row is not None else None

    async def web_account_count(self) -> int:
        cursor = await self.db.execute("SELECT COUNT(*) AS n FROM web_users WHERE active = 1")
        row = await cursor.fetchone()
        return int(row["n"]) if row is not None else 0

    async def web_admin_count(self) -> int:
        cursor = await self.db.execute(
            "SELECT COUNT(*) AS n FROM web_users WHERE active = 1 AND role = 'admin'"
        )
        row = await cursor.fetchone()
        return int(row["n"]) if row is not None else 0

    async def promote_web_admin(self, login: str) -> int:
        async with self._lock:
            cursor = await self.db.execute(
                "UPDATE web_users SET role = 'admin' WHERE login = ? AND active = 1",
                (str(login).strip(),),
            )
            await self.db.commit()
            return cursor.rowcount

    async def update_web_password(self, login: str, password_hash: str) -> bool:
        """Меняет пароль; source='local' защищает его от перезаписи из WEB_USERS."""
        async with self._lock:
            cursor = await self.db.execute(
                "UPDATE web_users SET password_hash = ?, source = 'local' "
                "WHERE login = ? AND active = 1",
                (password_hash, str(login).strip()),
            )
            await self.db.commit()
            return cursor.rowcount > 0

    async def _next_web_user_id(self) -> int:
        cursor = await self.db.execute(
            "SELECT COALESCE(MIN(user_id), 0) AS min_id FROM users WHERE user_id < 0"
        )
        row = await cursor.fetchone()
        min_id = int(row["min_id"] or 0) if row is not None else 0
        return min_id - 1 if min_id < 0 else -1

    async def _insert_web_account_locked(
        self,
        login: str,
        password_hash: str,
        *,
        role: str = "user",
        source: str = "registration",
    ) -> int | None:
        cursor = await self.db.execute("SELECT 1 FROM web_users WHERE login = ?", (login,))
        if await cursor.fetchone() is not None:
            return None
        user_id = await self._next_web_user_id()
        now = iso(utcnow())
        await self.db.execute(
            "INSERT INTO users "
            "(user_id, username, first_name, first_seen_at, last_seen_at, "
            " events_count, paused, defaults_seeded, bot_started) "
            "VALUES (?, ?, ?, ?, ?, 0, 0, 0, 0)",
            (user_id, login, login, now, now),
        )
        await self.db.execute(
            "INSERT INTO web_users "
            "(login, password_hash, user_id, role, source, created_at, active) "
            "VALUES (?, ?, ?, ?, ?, ?, 1)",
            (login, password_hash, user_id, role, source, now),
        )
        await self.db.commit()
        return user_id

    async def create_web_account(
        self,
        login: str,
        password_hash: str,
        *,
        role: str = "user",
        source: str = "registration",
    ) -> int | None:
        login = " ".join(str(login).split()).strip()
        if not login:
            return None
        async with self._lock:
            try:
                return await self._insert_web_account_locked(
                    login, password_hash, role=role, source=source
                )
            except Exception:
                await self.db.rollback()
                raise

    async def ensure_env_web_account(
        self, login: str, password_hash: str, *, role: str = "admin"
    ) -> int | None:
        """Создаёт/обновляет служебный аккаунт из WEB_USERS (без регистрации)."""
        login = " ".join(str(login).split()).strip()
        if not login:
            return None
        async with self._lock:
            cursor = await self.db.execute(
                "SELECT user_id, source FROM web_users WHERE login = ?", (login,)
            )
            row = await cursor.fetchone()
            if row is not None:
                if row["source"] == "env":
                    await self.db.execute(
                        "UPDATE web_users SET password_hash = ?, role = ?, active = 1 "
                        "WHERE login = ?",
                        (password_hash, role, login),
                    )
                    await self.db.commit()
                return int(row["user_id"])
            try:
                return await self._insert_web_account_locked(
                    login, password_hash, role=role, source="env"
                )
            except Exception:
                await self.db.rollback()
                raise

    async def set_bot_started(self, user_id: int) -> None:
        """Пользователь открыл личный чат с ботом — ему можно писать первым."""
        async with self._lock:
            await self.db.execute(
                "UPDATE users SET bot_started = 1, paused = 0 WHERE user_id = ?",
                (user_id,),
            )
            await self.db.commit()

    async def is_bot_started(self, user_id: int) -> bool:
        cursor = await self.db.execute(
            "SELECT bot_started FROM users WHERE user_id = ?", (user_id,)
        )
        row = await cursor.fetchone()
        return bool(row and int(row["bot_started"]))

    # --- ключевые слова пользователя ----------------------------------

    async def keyword_count(self, user_id: int, *, include_inactive: bool = False) -> int:
        query = "SELECT COUNT(*) AS n FROM user_keywords WHERE user_id = ?"
        if not include_inactive:
            query += " AND active = 1"
        cursor = await self.db.execute(query, (user_id,))
        row = await cursor.fetchone()
        return int(row["n"]) if row else 0

    async def keyword_labels(self, user_id: int, *, active_only: bool = True) -> list[str]:
        query = "SELECT phrase FROM user_keywords WHERE user_id = ?"
        if active_only:
            query += " AND active = 1"
        query += " ORDER BY id"
        cursor = await self.db.execute(query, (user_id,))
        return [str(row["phrase"]) for row in await cursor.fetchall()]

    async def list_keywords(self, user_id: int) -> list[dict[str, Any]]:
        cursor = await self.db.execute(
            "SELECT * FROM user_keywords WHERE user_id = ? ORDER BY id", (user_id,)
        )
        return [dict(row) for row in await cursor.fetchall()]

    async def add_keyword(self, user_id: int, phrase: str) -> bool:
        """Добавляет слово пользователю. False — если такое уже активно."""
        phrase = " ".join(phrase.split()).strip()
        if not phrase:
            return False
        normalized = normalize_phrase(phrase)
        kind = keyword_kind(phrase)
        now = iso(utcnow())
        async with self._lock:
            cursor = await self.db.execute(
                "SELECT id, active FROM user_keywords WHERE user_id = ? AND normalized = ?",
                (user_id, normalized),
            )
            row = await cursor.fetchone()
            if row is None:
                await self.db.execute(
                    "INSERT INTO user_keywords "
                    "(user_id, phrase, normalized, kind, created_at, active) "
                    "VALUES (?, ?, ?, ?, ?, 1)",
                    (user_id, phrase, normalized, kind, now),
                )
                added = True
            elif int(row["active"]) == 0:
                await self.db.execute(
                    "UPDATE user_keywords SET active = 1, phrase = ?, kind = ?, created_at = ? "
                    "WHERE id = ?",
                    (phrase, kind, now, int(row["id"])),
                )
                added = True
            else:
                added = False
            await self.db.commit()
        return added

    async def remove_keyword(self, user_id: int, phrase: str) -> bool:
        normalized = normalize_phrase(phrase)
        async with self._lock:
            for candidate in (normalized, f"!{normalized}"):
                cursor = await self.db.execute(
                    "UPDATE user_keywords SET active = 0 "
                    "WHERE user_id = ? AND normalized = ? AND active = 1",
                    (user_id, candidate),
                )
                if cursor.rowcount > 0:
                    await self.db.commit()
                    return True
            await self.db.commit()
            return False

    async def seed_keywords(self, user_id: int, labels: Iterable[str]) -> int:
        """Начальное наполнение слов пользователя — только если их ещё нет."""
        if await self.keyword_count(user_id, include_inactive=True) > 0:
            return 0
        inserted = 0
        for label in labels:
            label = " ".join(label.split()).strip()
            if label and await self.add_keyword(user_id, label):
                inserted += 1
        return inserted

    # --- источники пользователя ---------------------------------------

    @staticmethod
    def _source_from_row(row: aiosqlite.Row) -> SourceConfig:
        return SourceConfig.model_validate(
            {
                "id": row["source_id"],
                "type": row["type"],
                "title": row["title"] or "",
                "enabled": bool(row["enabled"]),
                "url": row["url"],
                "query": row["query"],
                "username": row["username"],
                "chat_id": row["chat_id"],
                "item_selector": row["item_selector"] or "",
                "title_selector": row["title_selector"] or "",
                "text_selector": row["text_selector"] or "",
                "author_selector": row["author_selector"] or "",
                "link_selector": row["link_selector"] or "",
                "date_selector": row["date_selector"] or "",
                "interval_sec": row["interval_sec"],
                "max_items": int(row["max_items"]),
                "window_days": int(row["window_days"]),
                "language": row["language"] or "ru",
            }
        )

    async def add_user_source(self, user_id: int, cfg: SourceConfig) -> bool:
        """Добавляет или обновляет источник пользователя. True — если новый."""
        now = iso(utcnow())
        async with self._lock:
            cursor = await self.db.execute(
                "SELECT 1 FROM user_sources WHERE user_id = ? AND source_id = ?",
                (user_id, cfg.id),
            )
            exists = await cursor.fetchone() is not None
            await self.db.execute(
                """
                INSERT INTO user_sources
                    (user_id, source_id, type, title, enabled, url, query,
                     username, chat_id, item_selector, title_selector, text_selector,
                     author_selector, link_selector, date_selector,
                     interval_sec, max_items, window_days,
                     language, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, source_id) DO UPDATE SET
                    type = excluded.type,
                    title = excluded.title,
                    enabled = excluded.enabled,
                    url = excluded.url,
                    query = excluded.query,
                    username = excluded.username,
                    chat_id = excluded.chat_id,
                    item_selector = excluded.item_selector,
                    title_selector = excluded.title_selector,
                    text_selector = excluded.text_selector,
                    author_selector = excluded.author_selector,
                    link_selector = excluded.link_selector,
                    date_selector = excluded.date_selector,
                    interval_sec = excluded.interval_sec,
                    max_items = excluded.max_items,
                    window_days = excluded.window_days,
                    language = excluded.language
                """,
                (
                    user_id,
                    cfg.id,
                    cfg.type,
                    cfg.title,
                    int(cfg.enabled),
                    cfg.url,
                    cfg.query,
                    cfg.username,
                    cfg.chat_id,
                    cfg.item_selector,
                    cfg.title_selector,
                    cfg.text_selector,
                    cfg.author_selector,
                    cfg.link_selector,
                    cfg.date_selector,
                    cfg.interval_sec,
                    cfg.max_items,
                    cfg.window_days,
                    cfg.language,
                    now,
                ),
            )
            await self.db.commit()
        return not exists

    async def remove_user_source(self, user_id: int, source_id: str) -> bool:
        async with self._lock:
            cursor = await self.db.execute(
                "DELETE FROM user_sources WHERE user_id = ? AND source_id = ?",
                (user_id, source_id),
            )
            await self.db.commit()
            return cursor.rowcount > 0

    async def user_sources(self, user_id: int) -> list[SourceConfig]:
        cursor = await self.db.execute(
            "SELECT * FROM user_sources WHERE user_id = ? ORDER BY id", (user_id,)
        )
        rows = await cursor.fetchall()
        sources: list[SourceConfig] = []
        for row in rows:
            try:
                sources.append(self._source_from_row(row))
            except Exception:  # pragma: no cover - защита от битой записи в БД
                logger.exception("Некорректный источник %s у пользователя %s", row["source_id"], user_id)
        return sources

    async def user_source_count(self, user_id: int) -> int:
        cursor = await self.db.execute(
            "SELECT COUNT(*) AS n FROM user_sources WHERE user_id = ?", (user_id,)
        )
        row = await cursor.fetchone()
        return int(row["n"]) if row else 0

    # --- посты пользователя --------------------------------------------

    @staticmethod
    def _post_dict(row: aiosqlite.Row) -> dict[str, Any]:
        try:
            matched = json.loads(row["matched"]) if row["matched"] else []
        except json.JSONDecodeError:
            matched = []
        return {
            "id": row["id"],
            "user_id": row["user_id"],
            "source_id": row["source_id"],
            "source_title": row["source_title"] or "",
            "source_kind": row["source_kind"] or "",
            "uid": row["uid"],
            "title": row["title"] or "",
            "text": row["text"] or "",
            "author": row["author"] or "",
            "url": row["url"],
            "published_at": row["published_at"],
            "found_at": row["found_at"],
            "matched": matched,
            "is_match": bool(row["is_match"]),
            "notified": bool(row["notified"]),
            "sentiment": row["sentiment"],
            "sentiment_p_positive": row["sentiment_p_positive"],
            "sentiment_p_neutral": row["sentiment_p_neutral"],
            "sentiment_p_negative": row["sentiment_p_negative"],
            "sentiment_confidence": row["sentiment_confidence"],
            "sentiment_relevant_p": row["sentiment_relevant_p"],
            "sentiment_source": row["sentiment_source"],
            "sentiment_provider": row["sentiment_provider"],
            "sentiment_model": row["sentiment_model"],
            "sentiment_prompt_version": row["sentiment_prompt_version"],
            "sentiment_raw": row["sentiment_raw"],
            "sentiment_cost_rub": row["sentiment_cost_rub"],
            "sentiment_at": row["sentiment_at"],
            "sentiment_needs_review": bool(row["sentiment_needs_review"]),
            "processed": bool(row["processed"]),
            "important": bool(row["important"]),
        }

    async def post_exists(self, user_id: int, source_id: str, uid: str) -> bool:
        cursor = await self.db.execute(
            "SELECT 1 FROM posts WHERE user_id = ? AND source_id = ? AND uid = ?",
            (user_id, source_id, uid),
        )
        return await cursor.fetchone() is not None

    async def save_post(
        self,
        user_id: int,
        item: NewsItem,
        matched: list[str] | None = None,
        search_text: str = "",
    ) -> int:
        """Сохраняет материал пользователя. Повтор игнорируется."""
        matched = matched if matched is not None else item.matched
        async with self._lock:
            cursor = await self.db.execute(
                """
                INSERT OR IGNORE INTO posts
                    (user_id, source_id, source_title, source_kind, uid, title, text,
                     author, search_text, url, published_at, found_at, matched,
                     is_match, notified, notified_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL)
                """,
                (
                    user_id,
                    item.source_id,
                    item.source_title[:200],
                    item.source_kind,
                    item.uid,
                    item.title[:1000],
                    item.text[:20000],
                    item.author[:300],
                    search_text[:60000],
                    item.url,
                    iso(item.published_at),
                    iso(utcnow()),
                    json.dumps(matched, ensure_ascii=False),
                    1 if matched else 0,
                ),
            )
            await self.db.commit()
            if cursor.rowcount > 0 and cursor.lastrowid:
                return int(cursor.lastrowid)
            cursor = await self.db.execute(
                "SELECT id FROM posts WHERE user_id = ? AND source_id = ? AND uid = ?",
                (user_id, item.source_id, item.uid),
            )
            row = await cursor.fetchone()
            return int(row["id"]) if row else 0

    # --- тональность ----------------------------------------------------

    @staticmethod
    def _canonical_post_condition() -> str:
        return (
            "p.id = (SELECT MIN(p2.id) FROM posts p2 "
            "WHERE p2.source_id = p.source_id AND p2.uid = p.uid AND p2.is_match = 1)"
        )

    async def get_user_settings(self, user_id: int) -> dict[str, str]:
        cursor = await self.db.execute(
            "SELECT key, value FROM user_settings WHERE user_id = ?", (user_id,)
        )
        return {str(row["key"]): str(row["value"]) for row in await cursor.fetchall()}

    async def set_user_settings(self, user_id: int, values: dict[str, str]) -> None:
        if not values:
            return
        now = iso(utcnow())
        async with self._lock:
            for key, value in values.items():
                await self.db.execute(
                    "INSERT INTO user_settings (user_id, key, value, updated_at) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT(user_id, key) DO UPDATE SET "
                    "value = excluded.value, updated_at = excluded.updated_at",
                    (user_id, key, value, now),
                )
            await self.db.commit()

    async def delete_user_settings(
        self, user_id: int, keys: list[str] | None = None
    ) -> int:
        async with self._lock:
            if keys is None:
                cursor = await self.db.execute(
                    "DELETE FROM user_settings WHERE user_id = ?", (user_id,)
                )
            else:
                if not keys:
                    return 0
                placeholders = ",".join("?" for _ in keys)
                cursor = await self.db.execute(
                    f"DELETE FROM user_settings WHERE user_id = ? AND key IN ({placeholders})",
                    [user_id, *keys],
                )
            await self.db.commit()
            return cursor.rowcount

    async def reset_sentiment_for_user(self, user_id: int) -> int:
        """Сбрасывает автоматическую тональность пользователя для переобработки."""
        async with self._lock:
            cursor = await self.db.execute(
                "UPDATE posts SET sentiment = NULL, sentiment_p_positive = NULL, "
                "sentiment_p_neutral = NULL, sentiment_p_negative = NULL, "
                "sentiment_confidence = NULL, sentiment_relevant_p = NULL, "
                "sentiment_source = NULL, sentiment_provider = NULL, "
                "sentiment_model = NULL, sentiment_prompt_version = NULL, "
                "sentiment_raw = NULL, sentiment_cost_rub = NULL, sentiment_at = NULL, "
                "sentiment_needs_review = 0 "
                "WHERE user_id = ? AND is_match = 1 "
                "AND COALESCE(sentiment_source, '') <> 'manual'",
                (user_id,),
            )
            await self.db.commit()
            return cursor.rowcount

    async def sentiment_for(
        self, source_id: str, uid: str, user_id: int | None = None
    ) -> dict[str, Any] | None:
        if user_id is not None:
            cursor = await self.db.execute(
                "SELECT * FROM posts WHERE user_id = ? AND source_id = ? AND uid = ? "
                "AND is_match = 1 LIMIT 1",
                (user_id, source_id, uid),
            )
        else:
            cursor = await self.db.execute(
                "SELECT * FROM posts WHERE source_id = ? AND uid = ? AND is_match = 1 "
                "ORDER BY (CASE WHEN sentiment_source = 'manual' THEN 0 ELSE 1 END), id LIMIT 1",
                (source_id, uid),
            )
        row = await cursor.fetchone()
        return self._post_dict(row) if row is not None else None

    async def sentiment_pending(self, limit: int = 50) -> list[dict[str, Any]]:
        cursor = await self.db.execute(
            """
            SELECT p.* FROM posts p
            WHERE p.is_match = 1
              AND p.sentiment_source IS NULL
            ORDER BY COALESCE(p.published_at, p.found_at) ASC
            LIMIT ?
            """,
            (int(limit),),
        )
        return [self._post_dict(row) for row in await cursor.fetchall()]

    async def sentiment_reclassify_rows(
        self, since: datetime, *, limit: int | None = None
    ) -> list[dict[str, Any]]:
        query = """
            SELECT p.* FROM posts p
            WHERE p.is_match = 1
              AND COALESCE(p.published_at, p.found_at) >= ?
              AND COALESCE(p.sentiment_source, '') <> 'manual'
            ORDER BY COALESCE(p.published_at, p.found_at) DESC
        """
        params: list[Any] = [iso(since)]
        if limit is not None:
            query += " LIMIT ?"
            params.append(int(limit))
        cursor = await self.db.execute(query, params)
        return [self._post_dict(row) for row in await cursor.fetchall()]

    async def sentiment_candidates(
        self,
        since: datetime,
        *,
        provider: str,
        model: str,
        prompt_version: str,
        force: bool = False,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        query = f"""
            SELECT p.* FROM posts p
            WHERE p.is_match = 1
              AND COALESCE(p.published_at, p.found_at) >= ?
              AND COALESCE(p.sentiment_source, '') <> 'manual'
              AND {self._canonical_post_condition()}
        """
        params: list[Any] = [iso(since)]
        if not force:
            query += (
                " AND (p.sentiment_source IS NULL OR p.sentiment = 'unknown' OR NOT ("
                "p.sentiment_provider = ? AND p.sentiment_model = ? "
                "AND p.sentiment_prompt_version = ?))"
            )
            params.extend([provider, model, prompt_version])
        query += " ORDER BY COALESCE(p.published_at, p.found_at) DESC"
        if limit is not None:
            query += " LIMIT ?"
            params.append(int(limit))
        cursor = await self.db.execute(query, params)
        return [self._post_dict(row) for row in await cursor.fetchall()]

    @staticmethod
    def _sentiment_assignments(fields: dict[str, Any]) -> dict[str, Any]:
        allowed = {
            "sentiment",
            "sentiment_p_positive",
            "sentiment_p_neutral",
            "sentiment_p_negative",
            "sentiment_confidence",
            "sentiment_relevant_p",
            "sentiment_source",
            "sentiment_provider",
            "sentiment_model",
            "sentiment_prompt_version",
            "sentiment_raw",
            "sentiment_cost_rub",
            "sentiment_at",
            "sentiment_needs_review",
        }
        return {key: value for key, value in fields.items() if key in allowed}

    async def update_sentiment(
        self, source_id: str, uid: str, fields: dict[str, Any]
    ) -> int:
        """Пишет результат тональности во все копии поста, кроме ручных меток."""
        updates = self._sentiment_assignments(fields)
        if not updates:
            return 0
        assignments = ", ".join(f"{key} = ?" for key in updates)
        params: list[Any] = list(updates.values()) + [source_id, uid]
        async with self._lock:
            cursor = await self.db.execute(
                f"UPDATE posts SET {assignments} WHERE source_id = ? AND uid = ? "
                "AND COALESCE(sentiment_source, '') <> 'manual'",
                params,
            )
            await self.db.commit()
            return cursor.rowcount

    async def update_sentiment_for_user(
        self, user_id: int, source_id: str, uid: str, fields: dict[str, Any]
    ) -> int:
        """Пишет тональность только в копию конкретного пользователя."""
        updates = self._sentiment_assignments(fields)
        if not updates:
            return 0
        assignments = ", ".join(f"{key} = ?" for key in updates)
        params: list[Any] = list(updates.values()) + [user_id, source_id, uid]
        async with self._lock:
            cursor = await self.db.execute(
                f"UPDATE posts SET {assignments} "
                "WHERE user_id = ? AND source_id = ? AND uid = ? "
                "AND COALESCE(sentiment_source, '') <> 'manual'",
                params,
            )
            await self.db.commit()
            return cursor.rowcount

    async def mark_notified(self, user_id: int, source_id: str, uid: str) -> None:
        async with self._lock:
            await self.db.execute(
                "UPDATE posts SET notified = 1, notified_at = ? "
                "WHERE user_id = ? AND source_id = ? AND uid = ?",
                (iso(utcnow()), user_id, source_id, uid),
            )
            await self.db.commit()

    async def pending_notifications(
        self, limit: int = 20, user_id: int | None = None
    ) -> list[dict[str, Any]]:
        """Неотправленные совпадения пользователей, которым уже можно писать."""
        query = """
            SELECT p.* FROM posts p
            JOIN users u ON u.user_id = p.user_id
            WHERE p.is_match = 1 AND p.notified = 0
              AND u.bot_started = 1 AND u.paused = 0
        """
        params: list[Any] = []
        if user_id is not None:
            query += " AND p.user_id = ?"
            params.append(user_id)
        query += " ORDER BY COALESCE(p.published_at, p.found_at) DESC LIMIT ?"
        params.append(int(limit))
        cursor = await self.db.execute(query, params)
        return [self._post_dict(row) for row in await cursor.fetchall()]

    async def matches_for_report(
        self,
        since: datetime,
        *,
        user_id: int | None = None,
        include_non_matches: bool = False,
    ) -> list[dict[str, Any]]:
        """Материалы для отчёта и веб-журнала.

        Без user_id — общий журнал организации: посты разных пользователей
        с одинаковым (source_id, uid) схлопываются в одну запись.
        """
        since_iso = iso(since)
        match_filter = "" if include_non_matches else "AND p.is_match = 1"
        params: list[Any] = [since_iso, since_iso]
        if user_id is not None:
            query = f"""
                SELECT p.* FROM posts p
                WHERE COALESCE(p.published_at, p.found_at) >= ?
                  {match_filter}
                  AND p.user_id = ?
                ORDER BY COALESCE(p.published_at, p.found_at) DESC
            """
            params = [since_iso, int(user_id)]
        else:
            query = f"""
                SELECT p.* FROM posts p
                WHERE COALESCE(p.published_at, p.found_at) >= ?
                  {match_filter}
                  AND NOT EXISTS (
                      SELECT 1 FROM posts p2
                      WHERE p2.source_id = p.source_id
                        AND p2.uid = p.uid
                        AND p2.is_match = 1
                        AND p2.id < p.id
                  )
                ORDER BY COALESCE(p.published_at, p.found_at) DESC
            """
            params = [since_iso]
        cursor = await self.db.execute(query, params)
        return [self._post_dict(row) for row in await cursor.fetchall()]

    async def post_count(self, user_id: int) -> int:
        cursor = await self.db.execute(
            "SELECT COUNT(*) AS n FROM posts WHERE user_id = ?", (user_id,)
        )
        row = await cursor.fetchone()
        return int(row["n"]) if row else 0

    async def match_count(self, user_id: int) -> int:
        cursor = await self.db.execute(
            "SELECT COUNT(*) AS n FROM posts WHERE user_id = ? AND is_match = 1", (user_id,)
        )
        row = await cursor.fetchone()
        return int(row["n"]) if row else 0

    async def stats(self, user_id: int) -> dict[str, int]:
        return {
            "keywords": await self.keyword_count(user_id),
            "sources": await self.user_source_count(user_id),
            "posts": await self.post_count(user_id),
            "matches": await self.match_count(user_id),
        }

    async def matches_since(self, user_id: int, since: datetime) -> list[dict[str, Any]]:
        """Упоминания пользователя за период (для дневной сводки)."""
        cursor = await self.db.execute(
            """
            SELECT * FROM posts
            WHERE user_id = ? AND is_match = 1
              AND COALESCE(published_at, found_at) >= ?
            ORDER BY COALESCE(published_at, found_at) DESC
            """,
            (user_id, iso(since)),
        )
        return [self._post_dict(row) for row in await cursor.fetchall()]

    async def search_posts(
        self,
        user_id: int,
        tokens: list[str],
        *,
        limit: int = 10,
        matches_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Поиск по сохранённым постам пользователя (уже лемматизированные токены)."""
        where: list[str] = ["user_id = ?"]
        params: list[Any] = [user_id]
        if matches_only:
            where.append("is_match = 1")
        for token in tokens:
            where.append("instr(' ' || search_text || ' ', ?) > 0")
            params.append(f" {token} ")
        query = "SELECT * FROM posts WHERE " + " AND ".join(where)
        query += " ORDER BY COALESCE(published_at, found_at) DESC LIMIT ?"
        params.append(int(limit))
        cursor = await self.db.execute(query, params)
        return [self._post_dict(row) for row in await cursor.fetchall()]

    async def recent_posts(
        self, user_id: int, *, limit: int = 10, matches_only: bool = True
    ) -> list[dict[str, Any]]:
        where = "user_id = ?"
        if matches_only:
            where += " AND is_match = 1"
        cursor = await self.db.execute(
            "SELECT * FROM posts WHERE "
            + where
            + " ORDER BY COALESCE(published_at, found_at) DESC LIMIT ?",
            (user_id, int(limit)),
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

    # --- дедупликация по заголовку (в рамках пользователя) ------------

    async def is_title_seen(self, user_id: int, title_hash: str) -> bool:
        cursor = await self.db.execute(
            "SELECT 1 FROM seen_titles WHERE user_id = ? AND title_hash = ?",
            (user_id, title_hash),
        )
        return await cursor.fetchone() is not None

    async def mark_title_seen(self, user_id: int, title_hash: str) -> None:
        async with self._lock:
            await self.db.execute(
                "INSERT OR IGNORE INTO seen_titles (user_id, title_hash, seen_at) "
                "VALUES (?, ?, ?)",
                (user_id, title_hash, iso(utcnow())),
            )
            await self.db.commit()

    async def cleanup_history(self, ttl_days: int) -> int:
        """Удаляет старые материалы, не являющиеся упоминаниями, у всех пользователей."""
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
        stats_key: str,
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
                    stats_key,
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

    async def totals(self, user_id: int) -> dict[str, int]:
        prefix = f"{user_id}:%"
        cursor = await self.db.execute(
            "SELECT COALESCE(SUM(fetched_total), 0) AS f, "
            "COALESCE(SUM(matched_total), 0) AS m "
            "FROM source_stats WHERE source_id LIKE ?",
            (prefix,),
        )
        row = await cursor.fetchone()
        return {"fetched": int(row["f"]), "matched": int(row["m"])}
