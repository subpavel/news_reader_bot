"""Команды бота и обработка сообщений из отслеживаемых чатов."""

from __future__ import annotations

import hashlib
import html
import logging
import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)

from .config import AppSettings, ConfigError, decode_text
from .importer import import_keywords, import_sources
from .keywords import KeywordMatcher
from .models import NewsItem
from .monitor import Monitor
from .notifier import Notifier
from .sources import BaseSource, TelegramSource, find_telegram_source, message_text
from .storage import Storage, utcnow

logger = logging.getLogger(__name__)

MAX_REPLY = 3500
KEYWORDS_PER_PAGE = 6
DIGEST_COOLDOWN_SEC = 30
MAX_KEYWORD_LEN = 200
SEARCH_LIMIT = 10
MAX_IMPORT_FILE_BYTES = 512 * 1024


@dataclass
class BotContext:
    settings: AppSettings
    storage: Storage
    matcher: KeywordMatcher
    monitor: Monitor
    notifier: Notifier
    bot: Bot
    started_at: datetime


class KeywordStates(StatesGroup):
    adding = State()


class ImportStates(StatesGroup):
    keywords = State()
    sources = State()


class UserTracker(BaseMiddleware):
    """Сохраняет в БД сведения о пользователях, которые пишут боту."""

    def __init__(self, storage: Storage) -> None:
        self.storage = storage

    async def __call__(
        self,
        handler: Any,
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        # Отрицательные id — это каналы, их в пользователи не записываем.
        if user is not None and int(getattr(user, "id", 0)) > 0:
            try:
                await self.storage.touch_user(
                    user.id, user.username, user.first_name, user.last_name
                )
            except Exception:  # pragma: no cover - статистика не должна ломать обработку
                logger.exception("Не удалось сохранить пользователя %s", getattr(user, "id", "?"))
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


def _keyword_hash(label: str) -> str:
    return hashlib.sha1(label.encode("utf-8")).hexdigest()[:10]


def _shorten(text: str, limit: int = 40) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def build_router(ctx: BotContext) -> Router:
    router = Router(name="commands")
    digest_cooldown: dict[int, float] = {}

    async def is_admin(user_id: int | None) -> bool:
        if user_id is None:
            return False
        if user_id in ctx.settings.admin_ids:
            return True
        if not ctx.settings.admin_ids:
            owner = await ctx.storage.get_state("owner_id")
            if owner is None:
                await ctx.storage.set_state("owner_id", str(user_id))
                return True
            return owner == str(user_id)
        return False

    async def require_admin(message: Message) -> bool:
        user_id = message.from_user.id if message.from_user else None
        if await is_admin(user_id):
            return True
        await message.answer("⛔ Команда доступна только администратору бота.")
        return False

    async def require_admin_callback(callback: CallbackQuery) -> bool:
        user_id = callback.from_user.id if callback.from_user else None
        if await is_admin(user_id):
            return True
        await callback.answer("⛔ Только администратор может менять ключевые слова.", show_alert=True)
        return False

    # --- ключевые слова: представление и кнопки -----------------------

    def keyword_view(page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
        labels = ctx.matcher.labels()
        exclusions = ctx.matcher.exclusion_labels()
        total = len(labels)
        pages = max(1, math.ceil(total / KEYWORDS_PER_PAGE))
        page = max(0, min(page, pages - 1))
        start = page * KEYWORDS_PER_PAGE
        current = labels[start : start + KEYWORDS_PER_PAGE]

        header = f"<b>Ключевые слова</b> — {total}"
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
                        callback_data=f"kw:del:{_keyword_hash(label)}",
                    )
                ]
            )
        for label in exclusions:
            stored = f"!{label}"
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"❌ {_shorten(stored)}",
                        callback_data=f"kw:del:{_keyword_hash(stored)}",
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
            [InlineKeyboardButton(text="➕ Добавить слово", callback_data="kw:add")]
        )
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

    def cancel_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="Отмена", callback_data="kw:cancel")]]
        )

    async def add_keyword_reply(message: Message, phrase: str) -> None:
        phrase = " ".join(phrase.split())
        if len(phrase) > MAX_KEYWORD_LEN:
            await message.answer(
                f"Слишком длинная фраза ({len(phrase)} симв.), максимум {MAX_KEYWORD_LEN}."
            )
            return
        user_id = message.from_user.id if message.from_user else None
        if await ctx.monitor.add_keyword(phrase, user_id=user_id):
            await message.answer(
                f"✅ Добавлено: <b>{html.escape(phrase)}</b>\n"
                f"Всего слов: {len(ctx.matcher.labels())}.\n\n"
                "Посмотреть и удалить: /keywords",
                reply_markup=keyword_view(0)[1],
            )
        else:
            await message.answer(
                f"ℹ️ Такое слово уже есть: <b>{html.escape(phrase)}</b>\n"
                "Список: /keywords"
            )

    # --- добавление слова текстом (FSM) -------------------------------

    @router.message(KeywordStates.adding, F.text)
    async def process_new_keyword(message: Message, state: FSMContext) -> None:
        text = (message.text or "").strip()
        if text.startswith("/"):
            await state.clear()
            await message.answer("Добавление отменено.")
            return
        user_id = message.from_user.id if message.from_user else None
        if not await is_admin(user_id):
            await state.clear()
            await message.answer("⛔ Только администратор может менять ключевые слова.")
            return
        if not text:
            await message.answer("Пустая фраза. Пришлите текст или /cancel.")
            return
        await state.clear()
        await add_keyword_reply(message, text)

    # --- импорт файлов (FSM) -------------------------------------------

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

    @router.message(ImportStates.keywords, F.document)
    async def process_import_keywords_document(
        message: Message, state: FSMContext
    ) -> None:
        if not await is_admin(message.from_user.id if message.from_user else None):
            await state.clear()
            await message.answer("⛔ Только администратор может импортировать ключевые слова.")
            return
        state_data = await state.get_data()
        text = await _download_text(message)
        if text is None:
            return
        try:
            result = await import_keywords(
                ctx.storage, text, replace=bool(state_data.get("replace"))
            )
        except Exception as exc:  # pragma: no cover
            logger.exception("Ошибка импорта ключевых слов")
            await state.clear()
            await message.answer(f"Не удалось импортировать: {html.escape(str(exc)[:200])}")
            return
        await state.clear()
        await ctx.monitor.reload_keywords()
        total = len(ctx.matcher.labels()) + len(ctx.matcher.exclusion_labels())
        await message.answer(
            f"✅ Импорт ключевых слов: {result.keywords_summary()}.\n"
            f"Всего активно: {total}.\nСписок: /keywords"
        )

    @router.message(ImportStates.keywords)
    async def process_import_keywords_other(message: Message, state: FSMContext) -> None:
        await state.clear()
        if message.text and message.text.startswith("/"):
            await message.answer("Импорт отменён.")
        else:
            await message.answer(
                "Нужен файл .txt документом. Импорт отменён.\n"
                "Начать заново: /import_keywords"
            )

    @router.message(ImportStates.sources, F.document)
    async def process_import_sources_document(message: Message, state: FSMContext) -> None:
        if not await is_admin(message.from_user.id if message.from_user else None):
            await state.clear()
            await message.answer("⛔ Только администратор может импортировать источники.")
            return
        state_data = await state.get_data()
        text = await _download_text(message)
        if text is None:
            return
        try:
            result = import_sources(
                ctx.settings, text, replace=bool(state_data.get("replace"))
            )
        except ConfigError as exc:
            await state.clear()
            await message.answer(f"❌ Ошибка в файле: {html.escape(str(exc)[:500])}")
            return
        except Exception as exc:  # pragma: no cover
            logger.exception("Ошибка импорта источников")
            await state.clear()
            await message.answer(f"Не удалось импортировать: {html.escape(str(exc)[:200])}")
            return
        await state.clear()
        await message.answer(
            f"✅ Источники: {result.sources_summary()}.\n"
            f"Файл: <code>{html.escape(str(ctx.settings.sources_file_path))}</code>\n\n"
            "Чтобы изменения применились, перезапустите бота."
        )

    @router.message(ImportStates.sources)
    async def process_import_sources_other(message: Message, state: FSMContext) -> None:
        await state.clear()
        if message.text and message.text.startswith("/"):
            await message.answer("Импорт отменён.")
        else:
            await message.answer(
                "Нужен YAML-файл документом. Импорт отменён.\n"
                "Начать заново: /import_sources"
            )

    # --- базовые команды ---------------------------------------------

    @router.message(CommandStart())
    async def cmd_start(message: Message) -> None:
        chat = message.chat
        user_id = message.from_user.id if message.from_user else None
        added = await ctx.storage.add_subscriber(
            chat.id,
            chat.title or chat.full_name or "",
            chat_type=chat.type,
            added_by=user_id,
        )
        if user_id and not ctx.settings.admin_ids:
            owner = await ctx.storage.get_state("owner_id")
            if owner is None:
                await ctx.storage.set_state("owner_id", str(user_id))

        text = (
            "👋 <b>Мониторинг рисков для облигационеров</b>\n\n"
            "Бот следит за СМИ, Дзеном и Telegram и присылает сообщения "
            "об упоминаниях ключевых слов: дефолт, ФНС, арест и других.\n\n"
        )
        if added:
            text += "✅ Этот чат подписан на уведомления.\n\n"
        else:
            text += "✅ Этот чат уже подписан на уведомления.\n\n"
        text += "Команды: /help"
        await message.answer(text)

    @router.message(Command("help"))
    async def cmd_help(message: Message) -> None:
        await message.answer(
            "<b>Команды</b>\n"
            "/start — подписать чат на уведомления\n"
            "/stop — отписаться\n"
            "/status — состояние мониторинга и базы\n"
            "/digest — упоминания за сутки (можно /digest 12)\n"
            "/search &lt;текст&gt; — поиск по сохранённым постам\n"
            "/mentions [текст] — последние упоминания\n"
            "/keywords — список слов и кнопки удаления\n"
            "/add_keyword — добавить слово (спросит фразу)\n"
            "/del_keyword — удалить слово кнопкой или номером\n"
            "/sources — список источников\n"
            "/id — идентификаторы чата и пользователя\n"
            "/check — внеочередная проверка источников\n"
            "/test &lt;текст&gt; — проверить текст на совпадения\n"
            "/demo — прислать пример уведомления\n"
            "/import_keywords — импорт слов из .txt (админ)\n"
            "/import_sources — импорт источников из .yaml (админ)\n"
            "/reload — перечитать ключевые слова из базы\n"
            "/pause — приостановить уведомления\n"
            "/resume — возобновить уведомления\n"
            "/cancel — отменить ввод"
        )

    @router.message(Command("stop"))
    async def cmd_stop(message: Message) -> None:
        removed = await ctx.storage.remove_subscriber(message.chat.id)
        await message.answer(
            "🔕 Чат отписан от уведомлений." if removed else "Чат и так не был подписан."
        )

    @router.message(Command("id"))
    async def cmd_id(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else "—"
        await message.answer(
            f"chat_id: <code>{message.chat.id}</code>\n"
            f"тип чата: {message.chat.type}\n"
            f"user_id: <code>{user_id}</code>"
        )

    @router.message(Command("cancel"))
    async def cmd_cancel(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer("Действие отменено.")

    # --- информация ---------------------------------------------------

    @router.message(Command("keywords"))
    async def cmd_keywords(message: Message) -> None:
        await ctx.monitor.reload_keywords()
        text, keyboard = keyword_view(0)
        await message.answer(text, reply_markup=keyboard)

    @router.message(Command("sources"))
    async def cmd_sources(message: Message) -> None:
        lines = ["<b>Источники</b>", ""]
        for source in ctx.monitor.sources:
            state_text = "вкл" if source.cfg.enabled else "выкл"
            details = ""
            if source.cfg.type == "rss":
                details = source.cfg.url or ""
            elif source.cfg.type in {"google_news", "dzen"}:
                details = source.cfg.query or ""
            elif source.cfg.type == "telegram_web":
                details = f"@{source.cfg.username}"
            elif source.cfg.type == "telegram":
                details = source.cfg.chat_id or f"@{source.cfg.username}"
            lines.append(
                f"• <b>{html.escape(source.title)}</b> — {source.cfg.type}, "
                f"раз в {source.interval} с ({state_text})\n  <i>{html.escape(details or '')}</i>"
            )
        for chunk in _chunks(lines):
            await message.answer(chunk)

    @router.message(Command("status"))
    async def cmd_status(message: Message) -> None:
        monitor_status = ctx.monitor.status()
        stats = await ctx.storage.source_stats()
        totals = await ctx.storage.totals()
        db_stats = await ctx.storage.stats()

        lines = [
            "<b>Состояние мониторинга</b>",
            f"Работаю: {_uptime(ctx.started_at)}",
            f"Уведомления: {'⏸ на паузе' if monitor_status['paused'] else '▶️ включены'}",
            "",
            "<b>База данных</b>",
            f"Пользователей: {db_stats['users']}",
            f"Подписок на уведомления: {db_stats['subscriptions']}",
            f"Ключевых слов: {db_stats['keywords']}",
            f"Сохранено постов: {db_stats['posts']} (из них упоминаний: {db_stats['matches']})",
            f"Всего получено: {totals['fetched']}, совпадений: {totals['matched']}",
            f"Отправлено за сессию: {monitor_status['notifications']}",
            "",
            "<b>Источники</b>",
        ]
        for source in ctx.monitor.sources:
            row = stats.get(source.id, {})
            last_result = monitor_status["last_result"].get(source.id, "ещё не опрашивался")
            last_poll = monitor_status["last_poll"].get(source.id)
            last_poll_text = _fmt_date(
                datetime.fromisoformat(last_poll) if last_poll else None, ctx.settings.timezone
            )
            error = row.get("last_error")
            mark = "⚠️" if error else "✅"
            lines.append(
                f"{mark} <b>{html.escape(source.title)}</b> — {html.escape(str(last_result))}\n"
                f"   последний опрос: {last_poll_text}"
            )
            if error:
                lines.append(f"   <i>ошибка: {html.escape(str(error)[:200])}</i>")
        for chunk in _chunks(lines):
            await message.answer(chunk)

    # --- дневная сводка ------------------------------------------------

    @router.message(Command("digest", "today", "day"))
    async def cmd_digest(message: Message, command: CommandObject) -> None:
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

        chat_id = message.chat.id
        now = time.monotonic()
        last_request = digest_cooldown.get(chat_id, 0.0)
        if now - last_request < DIGEST_COOLDOWN_SEC:
            wait = int(DIGEST_COOLDOWN_SEC - (now - last_request)) + 1
            await message.answer(f"Сводку можно запрашивать раз в {DIGEST_COOLDOWN_SEC} с. Подождите ~{wait} с.")
            return
        digest_cooldown[chat_id] = now

        notice = await message.answer("🔎 Собираю упоминания…")
        try:
            items = await ctx.monitor.collect_digest(hours)
        except Exception as exc:  # pragma: no cover - защита от неожиданностей
            logger.exception("Ошибка сборки сводки")
            await notice.edit_text(f"Не удалось собрать сводку: {html.escape(str(exc)[:200])}")
            return

        messages = ctx.notifier.format_digest(items, hours)
        await notice.edit_text(messages[0])
        for extra in messages[1:]:
            await message.answer(extra)

    # --- поиск по сохранённым постам ----------------------------------

    async def _send_results(
        message: Message,
        items: list[NewsItem],
        *,
        header: str,
        empty_text: str,
    ) -> None:
        prefix = (
            f"Показаны последние {len(items)}"
            if len(items) >= SEARCH_LIMIT
            else None
        )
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
        query = (command.args or "").strip()
        if not query:
            await message.answer(
                "Поиск по сохранённым постам (заголовок и текст):\n"
                "<code>/search облигации</code>\n\n"
                "Учитываются словоформы: «облигация» найдёт «облигаций».\n"
                "Последние упоминания без запроса: /mentions"
            )
            return
        items = await ctx.monitor.search_posts(query, matches_only=False, limit=SEARCH_LIMIT)
        await _send_results(
            message,
            items,
            header=f"<b>🔎 Поиск: «{html.escape(query[:100])}»</b>",
            empty_text="По этому запросу ничего не найдено.",
        )

    @router.message(Command("mentions", "last"))
    async def cmd_mentions(message: Message, command: CommandObject) -> None:
        query = (command.args or "").strip()
        items = await ctx.monitor.search_posts(query, matches_only=True, limit=SEARCH_LIMIT)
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
        if not await require_admin(message):
            return
        notice = await message.answer("🔎 Проверяю источники…")
        sent, errors = await ctx.monitor.force_check()
        text = f"Готово. Отправлено уведомлений: {sent}."
        if errors:
            text += "\n\nОшибки:\n" + "\n".join(f"• {html.escape(err)}" for err in errors[:10])
        await notice.edit_text(text)

    @router.message(Command("reload"))
    async def cmd_reload(message: Message) -> None:
        if not await require_admin(message):
            return
        count = await ctx.monitor.reload_keywords()
        await message.answer(f"♻️ Ключевые слова перечитаны из базы: {count} фраз.")

    @router.message(Command("test"))
    async def cmd_test(message: Message, command: CommandObject) -> None:
        text = (command.args or "").strip()
        if not text:
            await message.answer(
                "Пришлите текст для проверки:\n"
                "<code>/test ФНС арестовала счета эмитента облигаций</code>"
            )
            return
        hits = ctx.matcher.match(text)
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
            title="ФНС арестовала счета эмитента облигаций",
            text=(
                "Налоговая служба наложила арест на счета компании-эмитента. "
                "Инвесторы обсуждают риск технического дефолта. Это "
                "демонстрационное сообщение: так выглядит реальное уведомление."
            ),
            url="https://example.com/demo",
            published_at=utcnow(),
            matched=["ФНС", "арест"],
        )
        await ctx.notifier.send_text(message.chat.id, ctx.notifier.format_item(item))

    @router.message(Command("add_keyword"))
    async def cmd_add_keyword(
        message: Message, command: CommandObject, state: FSMContext
    ) -> None:
        if not await require_admin(message):
            return
        phrase = (command.args or "").strip()
        if phrase:
            await add_keyword_reply(message, phrase)
            return
        await state.set_state(KeywordStates.adding)
        await message.answer(
            "✍️ Отправьте ключевую фразу одним сообщением.\n\n"
            "Например: <code>арест счетов</code>\n"
            "Или нажмите «Отмена» / отправьте /cancel.",
            reply_markup=cancel_keyboard(),
        )

    @router.message(Command("import_keywords"))
    async def cmd_import_keywords(
        message: Message, command: CommandObject, state: FSMContext
    ) -> None:
        if not await require_admin(message):
            return
        replace = (command.args or "").strip().lower() in {"replace", "заменить"}
        await state.set_state(ImportStates.keywords)
        await state.update_data(replace=replace)
        await message.answer(
            "📥 Пришлите <b>.txt</b>-файл с ключевыми словами документом.\n\n"
            "Формат: одна фраза на строку, <code>#</code> — комментарий, "
            "<code>!</code> — исключение, <code>re:</code> — регулярка.\n"
            + (
                "Режим: <b>заменить</b> текущий набор.\n"
                if replace
                else "Режим: <b>добавить</b> новые слова (существующие останутся).\n"
            )
            + "Отмена — /cancel."
        )

    @router.message(Command("import_sources"))
    async def cmd_import_sources(
        message: Message, command: CommandObject, state: FSMContext
    ) -> None:
        if not await require_admin(message):
            return
        replace = (command.args or "").strip().lower() in {"replace", "заменить"}
        await state.set_state(ImportStates.sources)
        await state.update_data(replace=replace)
        await message.answer(
            "📥 Пришлите <b>YAML</b>-файл с источниками документом.\n\n"
            "Формат: список <code>sources:</code>, поля как в config/config.yaml "
            "(id, type, title, url / query / username / chat_id, interval_sec).\n"
            "Пример — <code>config/sources.example.yaml</code>.\n"
            + (
                "Режим: <b>заменить</b> импортированный набор.\n"
                if replace
                else "Режим: <b>добавить/обновить</b> по id.\n"
            )
            + "Отмена — /cancel."
        )

    @router.message(Command("del_keyword"))
    async def cmd_del_keyword(message: Message, command: CommandObject) -> None:
        if not await require_admin(message):
            return
        argument = (command.args or "").strip()
        if not argument:
            text, keyboard = keyword_view(0)
            await message.answer(
                "Выберите слово для удаления кнопкой ниже.", reply_markup=keyboard
            )
            return

        labels = ctx.matcher.labels()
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

        if await ctx.monitor.remove_keyword(phrase):
            await message.answer(
                f"🗑 Удалено: <b>{html.escape(phrase)}</b>\n"
                f"Осталось слов: {len(ctx.matcher.labels())}."
            )
        else:
            text, keyboard = keyword_view(0)
            await message.answer(
                "Не нашёл такое слово. Вот текущий список — удалить можно кнопкой:",
                reply_markup=keyboard,
            )

    @router.message(Command("pause"))
    async def cmd_pause(message: Message) -> None:
        if not await require_admin(message):
            return
        await ctx.monitor.set_paused(True)
        await message.answer("⏸ Уведомления приостановлены. Источники продолжают опрашиваться.")

    @router.message(Command("resume"))
    async def cmd_resume(message: Message) -> None:
        if not await require_admin(message):
            return
        await ctx.monitor.set_paused(False)
        await message.answer("▶️ Уведомления возобновлены.")

    # --- кнопки под списком ключевых слов ----------------------------

    @router.callback_query(F.data == "kw:cancel")
    async def cb_cancel(callback: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await callback.answer("Отменено")
        if callback.message is not None:
            await callback.message.edit_text("Добавление отменено.")

    @router.callback_query(F.data == "kw:add")
    async def cb_add(callback: CallbackQuery, state: FSMContext) -> None:
        if not await require_admin_callback(callback):
            return
        await state.set_state(KeywordStates.adding)
        await callback.answer()
        if callback.message is not None:
            await callback.message.answer(
                "✍️ Отправьте ключевую фразу одним сообщением.\n"
                "Например: <code>арест счетов</code>\n"
                "Отмена — /cancel.",
                reply_markup=cancel_keyboard(),
            )

    @router.callback_query(F.data.startswith("kw:page:"))
    async def cb_page(callback: CallbackQuery) -> None:
        try:
            page = int(callback.data.rsplit(":", 1)[1])  # type: ignore[union-attr]
        except (TypeError, ValueError):
            page = 0
        text, keyboard = keyword_view(page)
        if callback.message is not None:
            await callback.message.edit_text(text, reply_markup=keyboard)
        await callback.answer()

    @router.callback_query(F.data.startswith("kw:del:"))
    async def cb_delete(callback: CallbackQuery) -> None:
        if not await require_admin_callback(callback):
            return
        key = callback.data.split(":", 2)[2]  # type: ignore[union-attr]
        candidates = list(ctx.matcher.labels()) + [
            f"!{label}" for label in ctx.matcher.exclusion_labels()
        ]
        label = next((item for item in candidates if _keyword_hash(item) == key), None)
        if label is None:
            await callback.answer("Это слово уже удалено", show_alert=True)
        else:
            await ctx.monitor.remove_keyword(label)
            await callback.answer(f"Удалено: {label}"[:190])
        text, keyboard = keyword_view(0)
        if callback.message is not None:
            await callback.message.edit_text(text, reply_markup=keyboard)

    # --- сообщения из отслеживаемых чатов ----------------------------

    async def _handle_chat_message(message: Message) -> None:
        if message.from_user and message.from_user.id == ctx.bot.id:
            return
        source = find_telegram_source(
            ctx.monitor.sources, message.chat.id, message.chat.username
        )
        if source is None:
            return
        text = message_text(message)
        if not text:
            return
        await ctx.monitor.handle_message(
            source,
            chat_id=message.chat.id,
            chat_title=message.chat.title or message.chat.full_name or "",
            message_id=message.message_id,
            text=text,
            date=message.date,
            username=message.chat.username,
        )

    @router.channel_post()
    async def on_channel_post(message: Message) -> None:
        await _handle_chat_message(message)

    @router.message()
    async def on_message(message: Message) -> None:
        await _handle_chat_message(message)

    return router


def telegram_sources(sources: list[BaseSource]) -> list[TelegramSource]:
    return [source for source in sources if isinstance(source, TelegramSource)]


__all__ = ["BotContext", "UserTracker", "build_router", "telegram_sources"]
