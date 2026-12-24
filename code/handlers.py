"""Команды бота и обработка сообщений. У каждого пользователя свои слова и источники."""

from __future__ import annotations

import hashlib
import html
import logging
import math
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)

from .config import AppSettings, ConfigError, SourceConfig, decode_text
from .importer import import_keywords, import_sources
from .keywords import KeywordMatcher
from .models import NewsItem
from .monitor import Monitor
from .notifier import Notifier
from .report import detail_rows_csv, detail_rows_xlsx
from .sources import message_text
from .storage import Storage, utcnow

logger = logging.getLogger(__name__)

MAX_REPLY = 3500
KEYWORDS_PER_PAGE = 6
SOURCES_PER_PAGE = 5
DIGEST_COOLDOWN_SEC = 30
MAX_KEYWORD_LEN = 200
SEARCH_LIMIT = 10
MAX_IMPORT_FILE_BYTES = 512 * 1024
MAX_EXPORT_ROWS = 5000
MAX_EXPORT_BYTES = 20 * 1024 * 1024
EXPORT_FORMATS = {"csv", "xlsx"}


def parse_export_command(raw: str) -> tuple[int, str] | None:
    """'/export [дней] [csv|xlsx]' → (дни, формат) или None."""
    days = 30
    fmt = "csv"
    for token in (raw or "").strip().lower().split():
        if token in EXPORT_FORMATS:
            fmt = token
            continue
        value = token.rstrip("dд")
        if not value.isdigit():
            return None
        days = int(value)
    return max(1, min(days, 365)), fmt


def build_export_document(
    rows: list[dict[str, Any]],
    fmt: str,
    tz_name: str,
    *,
    include_sentiment: bool,
) -> tuple[bytes, str]:
    if fmt == "xlsx":
        return (
            detail_rows_xlsx(rows, tz_name, include_sentiment=include_sentiment),
            "xlsx",
        )
    return (
        detail_rows_csv(rows, tz_name, include_sentiment=include_sentiment),
        "csv",
    )


@dataclass
class BotContext:
    settings: AppSettings
    storage: Storage
    monitor: Monitor
    notifier: Notifier
    bot: Bot
    started_at: datetime


class KeywordStates(StatesGroup):
    adding = State()


class ImportStates(StatesGroup):
    keywords = State()
    sources = State()


class SourceStates(StatesGroup):
    adding = State()


class UserTracker(BaseMiddleware):
    """Сохраняет пользователя и выдаёт ему дефолтные слова/источники при первом событии."""

    def __init__(
        self,
        storage: Storage,
        monitor: Monitor,
        allowed_user_ids: list[int] | None = None,
    ) -> None:
        self.storage = storage
        self.monitor = monitor
        self.allowed_user_ids = set(allowed_user_ids or [])

    async def __call__(
        self,
        handler: Any,
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        if (
            self.allowed_user_ids
            and user is not None
            and int(getattr(user, "id", 0)) not in self.allowed_user_ids
        ):
            logger.warning("Доступ запрещён пользователю %s", getattr(user, "id", "?"))
            try:
                if isinstance(event, CallbackQuery):
                    await event.answer("Доступ ограничен.", show_alert=True)
                else:
                    answer = getattr(event, "answer", None)
                    if answer is not None:
                        await answer("Доступ ограничен.")
            except Exception:  # pragma: no cover
                pass
            return None
        # Отрицательные id — каналы, их в пользователи не записываем.
        if user is not None and int(getattr(user, "id", 0)) > 0:
            try:
                await self.storage.touch_user(
                    user.id, user.username, user.first_name, user.last_name
                )
            except Exception:  # pragma: no cover
                logger.exception("Не удалось сохранить пользователя %s", getattr(user, "id", "?"))
            try:
                await self.monitor.ensure_user_defaults(int(user.id))
            except Exception:  # pragma: no cover
                logger.exception("Не удалось выдать дефолты пользователю %s", user.id)
        return await handler(event, data)


def _chunks(lines: list[str], limit: int = MAX_REPLY) -> list[str]:
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for line in lines:
        extra = len(line) + 1
        if current and size + extra > limit:
            chunks.append("\n".join(current))
            current, size = [], 0
        current.append(line)
        size += extra
    if current:
        chunks.append("\n".join(current))
    return chunks


def _uptime(started_at: datetime) -> str:
    delta = datetime.now(timezone.utc) - started_at
    total_minutes = int(delta.total_seconds() // 60)
    days, rest = divmod(total_minutes, 60 * 24)
    hours, minutes = divmod(rest, 60)
    parts = []
    if days:
        parts.append(f"{days} д")
    if hours:
        parts.append(f"{hours} ч")
    parts.append(f"{minutes} мин")
    return " ".join(parts)


def _fmt_date(value: datetime | None, timezone_name: str = "Europe/Moscow") -> str:
    if value is None:
        return "—"
    from .timeutil import get_timezone

    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(get_timezone(timezone_name)).strftime("%d.%m.%Y %H:%M")


def _hash_label(value: str) -> str:
    return hashlib.sha1(value.encode("utf-8")).hexdigest()[:10]


def _shorten(text: str, limit: int = 40) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _uid(event: Message | CallbackQuery) -> int | None:
    user = getattr(event, "from_user", None)
    if user is None:
        return None
    user_id = int(getattr(user, "id", 0))
    return user_id if user_id > 0 else None


def _source_details(cfg: SourceConfig) -> str:
    if cfg.type == "rss":
        return cfg.url or ""
    if cfg.type in {"google_news", "dzen"}:
        return cfg.query or ""
    if cfg.type == "telegram_web":
        return f"@{cfg.username}" if cfg.username else ""
    if cfg.type == "telegram":
        return cfg.chat_id or (f"@{cfg.username}" if cfg.username else "")
    return ""


def parse_source_argument(argument: str) -> SourceConfig:
    """Быстрое добавление источника: RSS-URL или публичный Telegram-канал."""
    value = argument.strip()
    if not value:
        raise ValueError("пустая строка")
    lowered = value.lower()

    if lowered.startswith("@"):
        username = value[1:].strip().strip("/")
        if not username:
            raise ValueError("не указан username канала")
        return SourceConfig(
            id=f"tg-{_hash_label(username.lower())}",
            type="telegram_web",
            title=f"Telegram @{username}",
            username=username,
            interval_sec=300,
        )

    if "t.me/" in lowered:
        tail = value[lowered.index("t.me/") + len("t.me/"):]
        tail = tail.split("?", 1)[0].strip("/")
        if tail.startswith("+") or tail.lower().startswith(("joinchat/", "c/")):
            raise ValueError(
                "приватные и инвайт-ссылки (t.me/+…, t.me/joinchat/…, t.me/c/…) "
                "не поддерживаются: добавьте бота в чат и импортируйте источник "
                "типа telegram с chat_id"
            )
        if tail.startswith("s/"):
            tail = tail[2:]
        username = tail.lstrip("@")
        if not username or "/" in username:
            raise ValueError("укажите ссылку вида t.me/<канал> или @username")
        return SourceConfig(
            id=f"tg-{_hash_label(username.lower())}",
            type="telegram_web",
            title=f"Telegram @{username}",
            username=username,
            interval_sec=300,
        )

    if lowered.startswith(("http://", "https://")):
        host = urllib.parse.urlparse(value).netloc or "RSS"
        return SourceConfig(
            id=f"rss-{_hash_label(value)}",
            type="rss",
            title=host.removeprefix("www."),
            url=value,
            interval_sec=600,
        )

    raise ValueError("укажите URL RSS-ленты, ссылку t.me/... или @username канала")


def build_router(ctx: BotContext) -> Router:
    router = Router(name="commands")
    digest_cooldown: dict[int, float] = {}

    async def keyword_view(
        matcher: KeywordMatcher, page: int = 0
    ) -> tuple[str, InlineKeyboardMarkup]:
        labels = matcher.labels()
        exclusions = matcher.exclusion_labels()
        total = len(labels)
        pages = max(1, math.ceil(total / KEYWORDS_PER_PAGE))
        page = max(0, min(page, pages - 1))
        start = page * KEYWORDS_PER_PAGE
        current = labels[start : start + KEYWORDS_PER_PAGE]

        header = f"<b>Мои ключевые слова</b> — {total}"
        if pages > 1:
            header += f" (стр. {page + 1}/{pages})"
        lines = [header, ""]
        if total == 0:
            lines.append("Список пуст — добавьте первое слово кнопкой ниже.")
        for number, label in enumerate(current, start=start + 1):
            lines.append(f"{number}. {html.escape(label)}")
        if exclusions:
            lines += ["", "<b>Исключения</b>"]
            lines += [f"• {html.escape(label)}" for label in exclusions]
        lines += ["", "<i>Нажмите на слово, чтобы удалить его.</i>"]

        rows: list[list[InlineKeyboardButton]] = []
        for number, label in enumerate(current, start=start + 1):
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"❌ {number}. {_shorten(label)}",
                        callback_data=f"kw:del:{_hash_label(label)}",
                    )
                ]
            )
        for label in exclusions:
            stored = f"!{label}"
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"❌ {_shorten(stored)}",
                        callback_data=f"kw:del:{_hash_label(stored)}",
                    )
                ]
            )
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="◀️", callback_data=f"kw:page:{page - 1}"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton(text="▶️", callback_data=f"kw:page:{page + 1}"))
        if nav:
            rows.append(nav)
        rows.append(
            [
                InlineKeyboardButton(text="➕ Добавить слово", callback_data="kw:add"),
                InlineKeyboardButton(text="📥 Импорт", callback_data="kw:import"),
            ]
        )
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

    async def source_view(
        user_id: int, page: int = 0
    ) -> tuple[str, InlineKeyboardMarkup]:
        sources = await ctx.storage.user_sources(user_id)
        total = len(sources)
        pages = max(1, math.ceil(total / SOURCES_PER_PAGE))
        page = max(0, min(page, pages - 1))
        start = page * SOURCES_PER_PAGE
        current = sources[start : start + SOURCES_PER_PAGE]

        header = f"<b>Мои источники</b> — {total}"
        if pages > 1:
            header += f" (стр. {page + 1}/{pages})"
        lines = [header, ""]
        if total == 0:
            lines.append("Источников нет — добавьте кнопкой ниже или командой /import_sources.")
        for number, cfg in enumerate(current, start=start + 1):
            lines.append(
                f"{number}. <b>{html.escape(cfg.title or cfg.id)}</b> — {cfg.type}, "
                f"раз в {ctx.settings.source_interval(cfg)} с\n"
                f"   <i>{html.escape(_source_details(cfg) or cfg.id)}</i>"
            )
        lines += ["", "<i>Нажмите на источник, чтобы удалить его.</i>"]

        rows: list[list[InlineKeyboardButton]] = []
        for number, cfg in enumerate(current, start=start + 1):
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"❌ {number}. {_shorten(cfg.title or cfg.id)}",
                        callback_data=f"src:del:{_hash_label(cfg.id)}",
                    )
                ]
            )
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="◀️", callback_data=f"src:page:{page - 1}"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton(text="▶️", callback_data=f"src:page:{page + 1}"))
        if nav:
            rows.append(nav)
        rows.append(
            [
                InlineKeyboardButton(text="➕ Добавить источник", callback_data="src:add"),
                InlineKeyboardButton(text="📥 Импорт", callback_data="src:import"),
            ]
        )
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

    def cancel_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="Отмена", callback_data="kw:cancel")]]
        )

    def settings_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="➕ Добавить слово", callback_data="kw:add"),
                    InlineKeyboardButton(text="📥 Импорт слов", callback_data="kw:import"),
                ],
                [
                    InlineKeyboardButton(text="➕ Добавить источник", callback_data="src:add"),
                    InlineKeyboardButton(text="📥 Импорт источников", callback_data="src:import"),
                ],
                [
                    InlineKeyboardButton(text="📋 Мои слова", callback_data="kw:list"),
                    InlineKeyboardButton(text="📋 Мои источники", callback_data="src:list"),
                ],
                [
                    InlineKeyboardButton(text="❓ Как настроить", callback_data="setup:help"),
                ],
            ]
        )

    def setup_help_text() -> str:
        return (
            "<b>Как настроить мониторинг</b>\n\n"
            "<b>1. Слова.</b> /keywords → «➕ Добавить слово» (или /add_keyword). "
            "Добавить сразу несколько: /import_keywords → пришлите слова "
            "сообщением (по одной фразе на строку) или файлом .txt.\n\n"
            "<b>2. Источники.</b> /sources → «➕ Добавить источник» (или "
            "/add_source): RSS-ссылка, <code>t.me/канал</code> или "
            "<code>@username</code> публичного канала. Массово: /import_sources → "
            "YAML-текст или файл .yaml.\n\n"
            "<b>3. Проверка.</b> /test <i>текст</i> — сработают ли слова; "
            "/status — что настроено и когда шёл опрос; /digest — упоминания "
            "за сутки; /search — поиск по сохранённым постам.\n\n"
            "<i>Настройки у каждого свои и сохраняются в базе. Файлы "
            "config/config.yaml и config/keywords.txt — только стартовые значения "
            "для новых пользователей; ваши правки в них не подхватываются.</i>"
        )

    async def add_keyword_reply(message: Message, user_id: int, phrase: str) -> None:
        phrase = " ".join(phrase.split())
        if len(phrase) > MAX_KEYWORD_LEN:
            await message.answer(
                f"Слишком длинная фраза ({len(phrase)} симв.), максимум {MAX_KEYWORD_LEN}."
            )
            return
        if await ctx.monitor.add_keyword(user_id, phrase):
            matcher = await ctx.monitor.matcher_for(user_id)
            await message.answer(
                f"✅ Добавлено: <b>{html.escape(phrase)}</b>\n"
                f"Всего слов: {len(matcher.labels())}.\n\n"
                "Посмотреть и удалить: /keywords",
                reply_markup=(await keyword_view(matcher, 0))[1],
            )
        else:
            await message.answer(
                f"ℹ️ Такое слово уже есть: <b>{html.escape(phrase)}</b>\n"
                "Список: /keywords"
            )

    async def add_source_reply(message: Message, user_id: int, argument: str) -> None:
        try:
            cfg = parse_source_argument(argument)
        except ValueError as exc:
            await message.answer(
                f"Не понял: {html.escape(str(exc)[:200])}.\n\n"
                "Пришлите URL RSS-ленты или @username / t.me/канал."
            )
            return
        except Exception as exc:  # pragma: no cover - валидация SourceConfig
            await message.answer(f"Не получилось: {html.escape(str(exc)[:200])}")
            return
        await ctx.storage.add_user_source(user_id, cfg)
        await ctx.monitor.reload_user_sources(user_id)
        await message.answer(
            f"✅ Источник добавлен: <b>{html.escape(cfg.title or cfg.id)}</b> "
            f"({cfg.type}).\nСписок: /sources"
        )

    # --- добавление слова текстом (FSM) -------------------------------

    @router.message(KeywordStates.adding, F.text)
    async def process_new_keyword(message: Message, state: FSMContext) -> None:
        text = (message.text or "").strip()
        if text.startswith("/"):
            await state.clear()
            await message.answer("Добавление отменено.")
            return
        user_id = _uid(message)
        if user_id is None:
            await state.clear()
            return
        if not text:
            await message.answer("Пустая фраза. Пришлите текст или /cancel.")
            return
        await state.clear()
        await add_keyword_reply(message, user_id, text)

    # --- импорт файлов и текста (FSM) ---------------------------------

    async def _download_text(message: Message) -> str | None:
        document = message.document
        if document is None:
            await message.answer("Нужен файл документом, а не текстом.")
            return None
        if document.file_size and document.file_size > MAX_IMPORT_FILE_BYTES:
            await message.answer(
                f"Файл слишком большой: максимум {MAX_IMPORT_FILE_BYTES // 1024} КБ."
            )
            return None
        buffer = await ctx.bot.download(document)
        if buffer is None:
            await message.answer("Не удалось скачать файл.")
            return None
        return decode_text(buffer.read())

    def import_keywords_prompt(replace: bool) -> str:
        return (
            "📥 <b>Импорт ключевых слов</b>\n\n"
            "Пришлите слова следующим сообщением:\n"
            "• <b>текстом</b> — по одной фразе на строку, или\n"
            "• <b>файлом</b> .txt (скрепка → файл).\n\n"
            "Формат: <code>#</code> — комментарий, <code>!</code> — исключение, "
            "<code>re:</code> — регулярка.\n"
            + (
                "Режим: <b>заменить</b> мои слова.\n"
                if replace
                else "Режим: <b>добавить</b> к моим словам.\n"
            )
            + "Отмена — /cancel."
        )

    def import_sources_prompt(replace: bool) -> str:
        return (
            "📥 <b>Импорт источников</b>\n\n"
            "Пришлите следующим сообщением:\n"
            "• <b>YAML-текстом</b> или\n"
            "• <b>файлом</b> .yaml/.txt (скрепка → файл).\n\n"
            "Начало: <code>sources:</code>, дальше список с полями "
            "<code>id</code>, <code>type</code>, <code>title</code>, "
            "<code>url</code> (или <code>query</code>/<code>username</code>).\n"
            "Пример — <code>config/sources.example.yaml</code>.\n"
            + (
                "Режим: <b>заменить</b> мои источники.\n"
                if replace
                else "Режим: <b>добавить/обновить</b> мои источники.\n"
            )
            + "Отмена — /cancel."
        )

    async def _apply_keywords_import(
        message: Message, user_id: int, text: str, replace: bool
    ) -> bool:
        try:
            result = await import_keywords(
                ctx.storage, user_id, text, replace=replace
            )
        except Exception as exc:  # pragma: no cover
            logger.exception("Ошибка импорта ключевых слов")
            await message.answer(f"Не удалось импортировать: {html.escape(str(exc)[:200])}")
            return False
        await ctx.monitor.reload_keywords(user_id)
        matcher = await ctx.monitor.matcher_for(user_id)
        total = len(matcher.labels()) + len(matcher.exclusion_labels())
        await message.answer(
            f"✅ Ключевые слова импортированы: {result.keywords_summary()}.\n"
            f"Всего активно: {total}.\nСписок: /keywords"
        )
        return True

    async def _apply_sources_import(
        message: Message, user_id: int, text: str, replace: bool
    ) -> bool:
        try:
            result = await import_sources(ctx.storage, user_id, text, replace=replace)
        except ConfigError as exc:
            await message.answer(f"❌ Ошибка в описании источников: {html.escape(str(exc)[:500])}")
            return False
        except Exception as exc:  # pragma: no cover
            logger.exception("Ошибка импорта источников")
            await message.answer(f"Не удалось импортировать: {html.escape(str(exc)[:500])}")
            return False
        await ctx.monitor.reload_user_sources(user_id)
        await message.answer(
            f"✅ Источники импортированы: {result.sources_summary()}.\n"
            "Изменения уже применены. Список: /sources"
        )
        return True

    @router.message(ImportStates.keywords, F.document)
    async def process_import_keywords_document(
        message: Message, state: FSMContext
    ) -> None:
        user_id = _uid(message)
        if user_id is None:
            await state.clear()
            return
        state_data = await state.get_data()
        text = await _download_text(message)
        if text is None:
            return
        if await _apply_keywords_import(
            message, user_id, text, bool(state_data.get("replace"))
        ):
            await state.clear()

    @router.message(ImportStates.keywords, F.text)
    async def process_import_keywords_text(message: Message, state: FSMContext) -> None:
        text = (message.text or "").strip()
        if text.startswith("/"):
            await state.clear()
            await message.answer("Импорт отменён.")
            return
        user_id = _uid(message)
        if user_id is None:
            await state.clear()
            return
        state_data = await state.get_data()
        if await _apply_keywords_import(
            message, user_id, text, bool(state_data.get("replace"))
        ):
            await state.clear()

    @router.message(ImportStates.keywords)
    async def process_import_keywords_other(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer(
            "Пришлите текст или файл .txt. Импорт отменён.\n"
            "Начать заново: /import_keywords"
        )

    @router.message(ImportStates.sources, F.document)
    async def process_import_sources_document(message: Message, state: FSMContext) -> None:
        user_id = _uid(message)
        if user_id is None:
            await state.clear()
            return
        state_data = await state.get_data()
        text = await _download_text(message)
        if text is None:
            return
        if await _apply_sources_import(
            message, user_id, text, bool(state_data.get("replace"))
        ):
            await state.clear()

    @router.message(ImportStates.sources, F.text)
    async def process_import_sources_text(message: Message, state: FSMContext) -> None:
        text = (message.text or "").strip()
        if text.startswith("/"):
            await state.clear()
            await message.answer("Импорт отменён.")
            return
        user_id = _uid(message)
        if user_id is None:
            await state.clear()
            return
        state_data = await state.get_data()
        if await _apply_sources_import(
            message, user_id, text, bool(state_data.get("replace"))
        ):
            await state.clear()

    @router.message(ImportStates.sources)
    async def process_import_sources_other(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer(
            "Пришлите YAML-текст или файл. Импорт отменён.\n"
            "Начать заново: /import_sources"
        )

    # --- добавление источника текстом (FSM) --------------------------

    @router.message(SourceStates.adding, F.text)
    async def process_new_source(message: Message, state: FSMContext) -> None:
        text = (message.text or "").strip()
        if text.startswith("/"):
            await state.clear()
            await message.answer("Добавление источника отменено.")
            return
        user_id = _uid(message)
        if user_id is None:
            await state.clear()
            return
        await state.clear()
        await add_source_reply(message, user_id, text)

    # --- базовые команды ---------------------------------------------

    @router.message(CommandStart())
    async def cmd_start(message: Message) -> None:
        user_id = _uid(message)
        if user_id is None:
            return
        if message.chat.type == "private":
            # Пользователь открыл личный чат: можно писать первым, пауза снята.
            await ctx.storage.set_bot_started(user_id)
        stats = await ctx.storage.stats(user_id)
        text = (
            "👋 <b>Мониторинг упоминаний в СМИ</b>\n\n"
            "Все настройки личные: у каждого пользователя свои ключевые слова и "
            "источники. Уведомления приходят только вам.\n\n"
            f"Сейчас у вас: слов — {stats['keywords']}, источников — {stats['sources']}.\n\n"
        )
        if message.chat.type != "private":
            text += (
                "Уведомления приходят в личные сообщения с ботом. "
                "Откройте бота и отправьте /start в личном чате.\n\n"
            )
        text += (
            "Настроить: /settings — меню с кнопками.\n"
            "Слова: /add_keyword, /import_keywords.\n"
            "Источники: /add_source, /import_sources.\n"
            "Команды: /help"
        )
        await message.answer(text, reply_markup=settings_keyboard())

    @router.message(Command("settings", "menu"))
    async def cmd_settings(message: Message) -> None:
        user_id = _uid(message)
        if user_id is None:
            return
        stats = await ctx.storage.stats(user_id)
        await message.answer(
            f"<b>⚙️ Мои настройки</b>\n"
            f"Слов: {stats['keywords']} · Источников: {stats['sources']}\n\n"
            "Что изменить?",
            reply_markup=settings_keyboard(),
        )

    @router.message(Command("help"))
    async def cmd_help(message: Message) -> None:
        await message.answer(
            "<b>Как настроить</b>\n"
            "/settings — меню настроек с кнопками\n"
            "/keywords — мои слова, /sources — мои источники\n"
            "/add_keyword [фраза] — добавить слово\n"
            "/add_source [URL|@канал] — добавить источник\n"
            "/import_keywords [replace] — слова списком: текстом или .txt-файлом\n"
            "/import_sources [replace] — источники: YAML-текстом или файлом\n\n"
            "<b>Уведомления и поиск</b>\n"
            "/start — приветствие и дефолтные настройки\n"
            "/status — моё состояние и последние опросы\n"
            "/digest [часы] — упоминания за сутки (можно /digest 12)\n"
            "/export [дней] — CSV моих упоминаний за период\n"
            "/search &lt;текст&gt; — поиск по моим постам\n"
            "/mentions [текст] — последние упоминания\n"
            "/test &lt;текст&gt; — проверить текст на совпадения\n"
            "/demo — пример уведомления\n"
            "/check — проверить мои источники сейчас\n"
            "/pause, /resume, /stop — пауза и возобновление\n\n"
            "<b>Прочее</b>\n"
            "/reload — перечитать мои слова и источники из базы\n"
            "/id — мои идентификаторы\n"
            "/cancel — отменить ввод\n"
            "/help — эта справка"
        )

    @router.message(Command("stop"))
    async def cmd_stop(message: Message) -> None:
        user_id = _uid(message)
        if user_id is None:
            return
        await ctx.monitor.set_paused(user_id, True)
        await message.answer(
            "⏸ Уведомления остановлены — это пауза, бот продолжает работать. "
            "Включить снова: /resume"
        )

    @router.message(Command("id"))
    async def cmd_id(message: Message) -> None:
        user_id = _uid(message) or "—"
        await message.answer(
            f"user_id: <code>{user_id}</code>\n"
            f"chat_id: <code>{message.chat.id}</code>\n"
            f"тип чата: {message.chat.type}"
        )

    @router.message(Command("cancel"))
    async def cmd_cancel(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer("Действие отменено.")

    # --- информация ---------------------------------------------------

    @router.message(Command("keywords"))
    async def cmd_keywords(message: Message) -> None:
        user_id = _uid(message)
        if user_id is None:
            return
        matcher = await ctx.monitor.matcher_for(user_id)
        text, keyboard = await keyword_view(matcher, 0)
        await message.answer(text, reply_markup=keyboard)

    @router.message(Command("sources"))
    async def cmd_sources(message: Message) -> None:
        user_id = _uid(message)
        if user_id is None:
            return
        text, keyboard = await source_view(user_id, 0)
        await message.answer(text, reply_markup=keyboard)

    @router.message(Command("status"))
    async def cmd_status(message: Message) -> None:
        user_id = _uid(message)
        if user_id is None:
            return
        status = await ctx.monitor.status(user_id)
        stats = await ctx.storage.stats(user_id)
        totals = await ctx.storage.totals(user_id)
        sources = await ctx.storage.user_sources(user_id)

        lines = [
            "<b>Моё состояние мониторинга</b>",
            f"Работаю: {_uptime(ctx.started_at)}",
            f"Уведомления: {'⏸ на паузе' if status['paused'] else '▶️ включены'}",
            "",
            "<b>Мои настройки и база</b>",
            f"Ключевых слов: {stats['keywords']}",
            f"Источников: {stats['sources']}",
            f"Моих постов: {stats['posts']} (упоминаний: {stats['matches']})",
            f"Всего получено: {totals['fetched']}, совпадений: {totals['matched']}",
            f"Отправлено за сессию: {status['notifications']}",
            "",
            "<b>Мои источники</b>",
        ]
        last_poll = status["last_poll"]  # type: ignore[assignment]
        last_result = status["last_result"]  # type: ignore[assignment]
        for cfg in sources:
            result = last_result.get(cfg.id, "ещё не опрашивался")
            polled = last_poll.get(cfg.id)
            polled_text = _fmt_date(
                datetime.fromisoformat(polled) if polled else None, ctx.settings.timezone
            )
            mark = "⚠️" if str(result).startswith("ошибка") else "✅"
            lines.append(
                f"{mark} <b>{html.escape(cfg.title or cfg.id)}</b> — "
                f"{html.escape(str(result))}\n   последний опрос: {polled_text}"
            )
        for chunk in _chunks(lines):
            await message.answer(chunk)

    # --- дневная сводка ------------------------------------------------

    @router.message(Command("digest", "today", "day"))
    async def cmd_digest(message: Message, command: CommandObject) -> None:
        user_id = _uid(message)
        if user_id is None:
            return
        hours = 24.0
        argument = (command.args or "").strip().replace(",", ".")
        if argument:
            try:
                hours = float(argument)
            except ValueError:
                await message.answer(
                    "Использование: /digest или /digest <часы>\n"
                    "Например: /digest 12 — упоминания за последние 12 часов."
                )
                return
            hours = max(1.0, min(hours, 168.0))

        now = time.monotonic()
        last_request = digest_cooldown.get(user_id, 0.0)
        if now - last_request < DIGEST_COOLDOWN_SEC:
            wait = int(DIGEST_COOLDOWN_SEC - (now - last_request)) + 1
            await message.answer(
                f"Сводку можно запрашивать раз в {DIGEST_COOLDOWN_SEC} с. Подождите ~{wait} с."
            )
            return
        digest_cooldown[user_id] = now

        notice = await message.answer("🔎 Собираю упоминания…")
        try:
            items = await ctx.monitor.collect_digest(user_id, hours)
        except Exception as exc:  # pragma: no cover
            logger.exception("Ошибка сборки сводки")
            await notice.edit_text(f"Не удалось собрать сводку: {html.escape(str(exc)[:200])}")
            return

        messages = ctx.notifier.format_digest(items, hours)
        await notice.edit_text(messages[0])
        for extra in messages[1:]:
            await message.answer(extra)

    # --- экспорт упоминаний ---------------------------------------------

    @router.message(Command("export"))
    async def cmd_export(message: Message, command: CommandObject) -> None:
        user_id = _uid(message)
        if user_id is None:
            return
        parsed = parse_export_command(command.args or "")
        if parsed is None:
            await message.answer(
                "Использование: /export [дней] [csv|xlsx]. "
                "Например: /export 7 xlsx"
            )
            return
        days, fmt = parsed
        since = utcnow() - timedelta(days=days)
        rows = await ctx.storage.matches_for_report(since, user_id=user_id)
        if not rows:
            await message.answer(f"За {days} дн. упоминаний нет — экспортировать нечего.")
            return
        total = len(rows)
        export_rows = rows[:MAX_EXPORT_ROWS]
        include_sentiment = (
            ctx.settings.sentiment_enabled and ctx.settings.sentiment_mode == "active"
        )
        content, extension = build_export_document(
            export_rows,
            fmt,
            ctx.settings.timezone,
            include_sentiment=include_sentiment,
        )
        while len(content) > MAX_EXPORT_BYTES and len(export_rows) > 1:
            export_rows = export_rows[: max(1, len(export_rows) // 2)]
            content, extension = build_export_document(
                export_rows,
                fmt,
                ctx.settings.timezone,
                include_sentiment=include_sentiment,
            )
        if len(content) > MAX_EXPORT_BYTES:
            await message.answer(
                "Файл экспорта больше 20 МБ. Уменьшите период или число строк."
            )
            return
        caption = f"Упоминания за {days} дн.: {total}"
        if len(export_rows) < total:
            caption += f" (в файл попали первые {len(export_rows)})"
        await message.answer_document(
            BufferedInputFile(content, filename=f"mentions_{user_id}_{days}d.{extension}"),
            caption=caption,
        )

    # --- поиск по сохранённым постам ----------------------------------

    async def _send_results(
        message: Message,
        items: list[NewsItem],
        *,
        header: str,
        empty_text: str,
    ) -> None:
        prefix = f"Показаны последние {len(items)}" if len(items) >= SEARCH_LIMIT else None
        messages = ctx.notifier.format_results(
            items,
            header=header,
            empty_text=empty_text,
            show_matches=True,
            prefix=prefix,
        )
        for chunk in messages:
            await message.answer(chunk)

    @router.message(Command("search", "find"))
    async def cmd_search(message: Message, command: CommandObject) -> None:
        user_id = _uid(message)
        if user_id is None:
            return
        query = (command.args or "").strip()
        if not query:
            await message.answer(
                "Поиск по вашим сохранённым постам (заголовок и текст):\n"
                "<code>/search АВО</code>\n\n"
                "Учитываются словоформы: «облигации» найдёт «облигаций».\n"
                "Последние упоминания без запроса: /mentions"
            )
            return
        items = await ctx.monitor.search_posts(user_id, query, matches_only=False, limit=SEARCH_LIMIT)
        await _send_results(
            message,
            items,
            header=f"<b>🔎 Поиск: «{html.escape(query[:100])}»</b>",
            empty_text="По этому запросу ничего не найдено.",
        )

    @router.message(Command("mentions", "last"))
    async def cmd_mentions(message: Message, command: CommandObject) -> None:
        user_id = _uid(message)
        if user_id is None:
            return
        query = (command.args or "").strip()
        items = await ctx.monitor.search_posts(user_id, query, matches_only=True, limit=SEARCH_LIMIT)
        header = (
            f"<b>🎯 Упоминания: «{html.escape(query[:100])}»</b>"
            if query
            else "<b>🎯 Последние упоминания</b>"
        )
        await _send_results(
            message,
            items,
            header=header,
            empty_text=(
                "По этому запросу упоминаний не найдено."
                if query
                else "Упоминаний пока нет."
            ),
        )

    # --- ручное управление --------------------------------------------

    @router.message(Command("check"))
    async def cmd_check(message: Message) -> None:
        user_id = _uid(message)
        if user_id is None:
            return
        notice = await message.answer("🔎 Проверяю ваши источники…")
        sent = await ctx.monitor.poll_user_sources(user_id)
        await notice.edit_text(f"Готово. Отправлено уведомлений: {sent}.")

    @router.message(Command("reload"))
    async def cmd_reload(message: Message) -> None:
        user_id = _uid(message)
        if user_id is None:
            return
        count = await ctx.monitor.reload_keywords(user_id)
        await message.answer(
            f"♻️ Настройки перечитаны из базы: слов — {count}, источники обновлены."
        )

    @router.message(Command("test"))
    async def cmd_test(message: Message, command: CommandObject) -> None:
        user_id = _uid(message)
        if user_id is None:
            return
        text = (command.args or "").strip()
        if not text:
            await message.answer(
                "Пришлите текст для проверки:\n"
                "<code>/test АВО предложила защитить права облигационеров</code>"
            )
            return
        matcher = await ctx.monitor.matcher_for(user_id)
        hits = matcher.match(text)
        if hits:
            await message.answer("✅ Совпадения: " + html.escape(", ".join(hits)))
        else:
            await message.answer("❌ Совпадений нет.")

    @router.message(Command("demo"))
    async def cmd_demo(message: Message) -> None:
        """Присылает пример уведомления — удобно проверить формат."""
        item = NewsItem(
            source_id="demo",
            source_title="Демо-источник",
            source_kind="demo",
            uid=f"demo:{message.message_id}",
            title="АВО предложила защитить права облигационеров",
            text=(
                "Ассоциация владельцев облигаций выступила с инициативой. "
                "Это демонстрационное сообщение: так выглядит реальное уведомление."
            ),
            url="https://example.com/demo",
            published_at=utcnow(),
            matched=["АВО"],
        )
        await ctx.notifier.send_text(message.chat.id, ctx.notifier.format_item(item))

    @router.message(Command("add_keyword"))
    async def cmd_add_keyword(
        message: Message, command: CommandObject, state: FSMContext
    ) -> None:
        user_id = _uid(message)
        if user_id is None:
            return
        phrase = (command.args or "").strip()
        if phrase:
            await add_keyword_reply(message, user_id, phrase)
            return
        await state.set_state(KeywordStates.adding)
        await message.answer(
            "✍️ Отправьте ключевую фразу одним сообщением.\n\n"
            "Например: <code>АВО</code> или <code>Ассоциация владельцев облигаций</code>\n"
            "Или нажмите «Отмена» / отправьте /cancel.",
            reply_markup=cancel_keyboard(),
        )

    @router.message(Command("del_keyword"))
    async def cmd_del_keyword(message: Message, command: CommandObject) -> None:
        user_id = _uid(message)
        if user_id is None:
            return
        argument = (command.args or "").strip()
        matcher = await ctx.monitor.matcher_for(user_id)
        if not argument:
            text, keyboard = await keyword_view(matcher, 0)
            await message.answer(
                "Выберите слово для удаления кнопкой ниже.", reply_markup=keyboard
            )
            return

        labels = matcher.labels()
        if argument.isdigit():
            index = int(argument) - 1
            if not 0 <= index < len(labels):
                await message.answer(
                    f"Нет слова с номером {argument}. Всего слов: {len(labels)}."
                )
                return
            phrase = labels[index]
        else:
            phrase = argument

        if await ctx.monitor.remove_keyword(user_id, phrase):
            matcher = await ctx.monitor.matcher_for(user_id)
            await message.answer(
                f"🗑 Удалено: <b>{html.escape(phrase)}</b>\n"
                f"Осталось слов: {len(matcher.labels())}."
            )
        else:
            text, keyboard = await keyword_view(matcher, 0)
            await message.answer(
                "Не нашёл такое слово. Вот текущий список — удалить можно кнопкой:",
                reply_markup=keyboard,
            )

    @router.message(Command("import_keywords"))
    async def cmd_import_keywords(
        message: Message, command: CommandObject, state: FSMContext
    ) -> None:
        replace = (command.args or "").strip().lower() in {"replace", "заменить"}
        await state.set_state(ImportStates.keywords)
        await state.update_data(replace=replace)
        await message.answer(import_keywords_prompt(replace))

    @router.message(Command("import_sources"))
    async def cmd_import_sources(
        message: Message, command: CommandObject, state: FSMContext
    ) -> None:
        replace = (command.args or "").strip().lower() in {"replace", "заменить"}
        await state.set_state(ImportStates.sources)
        await state.update_data(replace=replace)
        await message.answer(import_sources_prompt(replace))

    @router.message(Command("add_source"))
    async def cmd_add_source(
        message: Message, command: CommandObject, state: FSMContext
    ) -> None:
        user_id = _uid(message)
        if user_id is None:
            return
        argument = (command.args or "").strip()
        if argument:
            await add_source_reply(message, user_id, argument)
            return
        await state.set_state(SourceStates.adding)
        await message.answer(
            "🔗 Пришлите ссылку на RSS-ленту, на публичный Telegram-канал "
            "(<code>t.me/имя</code>) или его <code>@username</code>.\n\n"
            "Для Google News и Telegram-чатов используйте /import_sources.\n"
            "Отмена — /cancel.",
            reply_markup=cancel_keyboard(),
        )

    @router.message(Command("pause"))
    async def cmd_pause(message: Message) -> None:
        user_id = _uid(message)
        if user_id is None:
            return
        await ctx.monitor.set_paused(user_id, True)
        await message.answer("⏸ Уведомления приостановлены. Включить: /resume")

    @router.message(Command("resume"))
    async def cmd_resume(message: Message) -> None:
        user_id = _uid(message)
        if user_id is None:
            return
        await ctx.monitor.set_paused(user_id, False)
        await message.answer("▶️ Уведомления возобновлены.")

    # --- меню настроек ------------------------------------------------

    @router.callback_query(F.data == "kw:list")
    async def cb_keywords_list(callback: CallbackQuery) -> None:
        user_id = _uid(callback)
        if user_id is None:
            await callback.answer()
            return
        matcher = await ctx.monitor.matcher_for(user_id)
        text, keyboard = await keyword_view(matcher, 0)
        if callback.message is not None:
            await callback.message.edit_text(text, reply_markup=keyboard)
        await callback.answer()

    @router.callback_query(F.data == "src:list")
    async def cb_sources_list(callback: CallbackQuery) -> None:
        user_id = _uid(callback)
        if user_id is None:
            await callback.answer()
            return
        text, keyboard = await source_view(user_id, 0)
        if callback.message is not None:
            await callback.message.edit_text(text, reply_markup=keyboard)
        await callback.answer()

    @router.callback_query(F.data == "kw:import")
    async def cb_keywords_import(callback: CallbackQuery, state: FSMContext) -> None:
        await state.set_state(ImportStates.keywords)
        await state.update_data(replace=False)
        await callback.answer()
        if callback.message is not None:
            await callback.message.answer(import_keywords_prompt(False))

    @router.callback_query(F.data == "src:import")
    async def cb_sources_import(callback: CallbackQuery, state: FSMContext) -> None:
        await state.set_state(ImportStates.sources)
        await state.update_data(replace=False)
        await callback.answer()
        if callback.message is not None:
            await callback.message.answer(import_sources_prompt(False))

    @router.callback_query(F.data == "setup:help")
    async def cb_setup_help(callback: CallbackQuery) -> None:
        if callback.message is not None:
            await callback.message.edit_text(setup_help_text())
        await callback.answer()

    # --- кнопки под списком ключевых слов ----------------------------

    @router.callback_query(F.data == "kw:cancel")
    async def cb_cancel(callback: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await callback.answer("Отменено")
        if callback.message is not None:
            await callback.message.edit_text("Действие отменено.")

    @router.callback_query(F.data == "kw:add")
    async def cb_add(callback: CallbackQuery, state: FSMContext) -> None:
        user_id = _uid(callback)
        if user_id is None:
            await callback.answer()
            return
        await state.set_state(KeywordStates.adding)
        await callback.answer()
        if callback.message is not None:
            await callback.message.answer(
                "✍️ Отправьте ключевую фразу одним сообщением.\n"
                "Например: <code>АВО</code>\n"
                "Отмена — /cancel.",
                reply_markup=cancel_keyboard(),
            )

    @router.callback_query(F.data.startswith("kw:page:"))
    async def cb_page(callback: CallbackQuery) -> None:
        user_id = _uid(callback)
        if user_id is None:
            await callback.answer()
            return
        try:
            page = int(callback.data.rsplit(":", 1)[1])  # type: ignore[union-attr]
        except (TypeError, ValueError):
            page = 0
        matcher = await ctx.monitor.matcher_for(user_id)
        text, keyboard = await keyword_view(matcher, page)
        if callback.message is not None:
            await callback.message.edit_text(text, reply_markup=keyboard)
        await callback.answer()

    @router.callback_query(F.data.startswith("kw:del:"))
    async def cb_delete(callback: CallbackQuery) -> None:
        user_id = _uid(callback)
        if user_id is None:
            await callback.answer()
            return
        key = callback.data.split(":", 2)[2]  # type: ignore[union-attr]
        matcher = await ctx.monitor.matcher_for(user_id)
        candidates = list(matcher.labels()) + [
            f"!{label}" for label in matcher.exclusion_labels()
        ]
        label = next((item for item in candidates if _hash_label(item) == key), None)
        if label is None:
            await callback.answer("Это слово уже удалено", show_alert=True)
        else:
            await ctx.monitor.remove_keyword(user_id, label)
            await callback.answer(f"Удалено: {label}"[:190])
        matcher = await ctx.monitor.matcher_for(user_id)
        text, keyboard = await keyword_view(matcher, 0)
        if callback.message is not None:
            await callback.message.edit_text(text, reply_markup=keyboard)

    # --- кнопки под списком источников -------------------------------

    @router.callback_query(F.data == "src:add")
    async def cb_source_add(callback: CallbackQuery, state: FSMContext) -> None:
        await state.set_state(SourceStates.adding)
        await callback.answer()
        if callback.message is not None:
            await callback.message.answer(
                "🔗 Пришлите ссылку на RSS-ленту, <code>t.me/имя</code> или "
                "<code>@username</code> публичного канала.\n"
                "Отмена — /cancel.",
                reply_markup=cancel_keyboard(),
            )

    @router.callback_query(F.data.startswith("src:page:"))
    async def cb_source_page(callback: CallbackQuery) -> None:
        user_id = _uid(callback)
        if user_id is None:
            await callback.answer()
            return
        try:
            page = int(callback.data.rsplit(":", 1)[1])  # type: ignore[union-attr]
        except (TypeError, ValueError):
            page = 0
        text, keyboard = await source_view(user_id, page)
        if callback.message is not None:
            await callback.message.edit_text(text, reply_markup=keyboard)
        await callback.answer()

    @router.callback_query(F.data.startswith("src:del:"))
    async def cb_source_delete(callback: CallbackQuery) -> None:
        user_id = _uid(callback)
        if user_id is None:
            await callback.answer()
            return
        key = callback.data.split(":", 2)[2]  # type: ignore[union-attr]
        sources = await ctx.storage.user_sources(user_id)
        target = next((cfg for cfg in sources if _hash_label(cfg.id) == key), None)
        if target is None:
            await callback.answer("Такого источника уже нет", show_alert=True)
        else:
            await ctx.storage.remove_user_source(user_id, target.id)
            await ctx.monitor.reload_user_sources(user_id)
            await callback.answer(f"Удалён: {target.title or target.id}"[:190])
        text, keyboard = await source_view(user_id, 0)
        if callback.message is not None:
            await callback.message.edit_text(text, reply_markup=keyboard)

    # --- сообщения из отслеживаемых чатов ----------------------------

    async def _handle_chat_message(message: Message) -> None:
        if message.from_user and message.from_user.id == ctx.bot.id:
            return
        text = message_text(message)
        if not text:
            return
        user = message.from_user
        author = ""
        if user is not None and not user.is_bot:
            author = " ".join(
                part for part in (user.first_name, user.last_name) if part
            ).strip() or (user.username or "")
        if not author:
            author = message.chat.title or message.chat.full_name or ""
        thread_label = ""
        thread_id = getattr(message, "message_thread_id", None)
        if getattr(message, "is_topic_message", False) or thread_id:
            created = getattr(
                getattr(message, "reply_to_message", None), "forum_topic_created", None
            )
            name = getattr(created, "name", None) if created is not None else None
            thread_label = name or (f"ветка #{thread_id}" if thread_id else "")
        await ctx.monitor.handle_chat_message(
            chat_id=message.chat.id,
            chat_title=message.chat.title or message.chat.full_name or "",
            message_id=message.message_id,
            text=text,
            date=message.date,
            username=message.chat.username,
            author=author,
            thread_label=thread_label,
        )

    @router.channel_post()
    async def on_channel_post(message: Message) -> None:
        await _handle_chat_message(message)

    @router.message()
    async def on_message(message: Message) -> None:
        await _handle_chat_message(message)

    return router


__all__ = ["BotContext", "UserTracker", "build_router", "parse_source_argument"]
