"""Форматирование и отправка уведомлений в Telegram."""

from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime, timezone

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from .config import AppSettings
from .models import NewsItem
from .storage import Storage
from .timeutil import get_timezone

logger = logging.getLogger(__name__)

MAX_MESSAGE_LEN = 3800
SNIPPET_LEN = 700


def _safe_url(url: str | None) -> str | None:
    if not url:
        return None
    url = url.strip()
    if url.startswith(("http://", "https://")):
        return url
    return None


class NullNotifier:
    """Заглушка для сборщика без Telegram: совпадения остаются в очереди."""

    async def notify(self, item: NewsItem, user_id: int) -> int:
        return 0


class Notifier:
    def __init__(self, bot: Bot, storage: Storage, settings: AppSettings) -> None:
        self.bot = bot
        self.storage = storage
        self.settings = settings
        self._tz = get_timezone(settings.timezone)
        self._send_lock = asyncio.Lock()

    # --- форматирование ----------------------------------------------

    def format_item(self, item: NewsItem) -> str:
        message = self._compose(item, snippet_limit=SNIPPET_LEN)
        if len(message) > MAX_MESSAGE_LEN:
            # Гарантированно валидный HTML: убираем фрагмент текста целиком,
            # а не режем сообщение посередине тега.
            message = self._compose(item, snippet_limit=0)
        return message

    def _compose(self, item: NewsItem, *, snippet_limit: int) -> str:
        parts: list[str] = ["<b>🔔 Новое упоминание</b>", ""]

        source_line = f"<b>{html.escape(item.source_title)}</b>"
        if item.published_at is not None:
            published = item.published_at
            if published.tzinfo is None:
                published = published.replace(tzinfo=timezone.utc)
            source_line += f" · {published.astimezone(self._tz):%d.%m.%Y %H:%M}"
        parts.append(source_line)
        if item.author:
            parts.append(f"Автор: {html.escape(item.author[:200])}")

        if item.title:
            parts.append("")
            parts.append(f"<b>{html.escape(item.title[:500])}</b>")

        snippet = (item.text or "").strip()
        if snippet and snippet_limit > 0:
            if len(snippet) > snippet_limit:
                snippet = snippet[:snippet_limit].rstrip() + "…"
            parts.append("")
            parts.append(html.escape(snippet))

        if item.matched:
            parts.append("")
            parts.append("🎯 " + html.escape("; ".join(item.matched[:4])))

        url = _safe_url(item.url)
        if url:
            parts.append("")
            parts.append(f'<a href="{html.escape(url, quote=True)}">Открыть публикацию</a>')

        return "\n".join(parts)

    # --- дневная сводка -----------------------------------------------

    @staticmethod
    def _period_label(hours: float) -> str:
        if abs(hours - 24) < 0.01:
            return "сутки"
        if abs(hours - 48) < 0.01:
            return "двое суток"
        return f"{hours:g} ч"

    def _local_time(self, value: datetime | None) -> str:
        if value is None:
            return "—"
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(self._tz).strftime("%d.%m %H:%M")

    def format_results(
        self,
        items: list[NewsItem],
        *,
        header: str,
        empty_text: str = "Ничего не найдено.",
        show_matches: bool = False,
        prefix: str | None = None,
    ) -> list[str]:
        """Список материалов (сводка, поиск). Возвращает сообщения по 3500 символов."""
        if not items:
            return [f"{header}\n\n{empty_text}"]

        blocks: list[str] = []
        for index, item in enumerate(items, 1):
            url = _safe_url(item.url)
            if item.title.strip():
                title = html.escape(item.title.strip()[:200])
                body = f'<a href="{html.escape(url, quote=True)}">{title}</a>' if url else title
            else:
                raw_text = " ".join((item.text or "").strip().split())
                snippet = raw_text[:140] + ("…" if len(raw_text) > 140 else "")
                snippet = snippet or "(без текста)"
                escaped = html.escape(snippet)
                body = f'<a href="{html.escape(url, quote=True)}">{escaped}</a>' if url else escaped
            meta = html.escape(item.source_title)
            if item.author:
                meta += " · " + html.escape(item.author[:120])
            meta += " · " + self._local_time(item.published_at)
            block = f"{index}. {body}\n   {meta}"
            if show_matches and item.matched:
                block += "\n   🎯 " + html.escape("; ".join(item.matched[:3]))
            blocks.append(block)

        prefix_line = prefix if prefix is not None else f"Найдено: {len(items)}"
        chunks: list[str] = []
        buffer: list[str] = []
        size = 0
        for block in blocks:
            extra = len(block) + 2
            if buffer and size + extra > 3500:
                chunks.append("\n\n".join(buffer))
                buffer, size = [], 0
            buffer.append(block)
            size += extra
        if buffer:
            chunks.append("\n\n".join(buffer))
        chunks[0] = f"{header}\n{prefix_line}\n\n{chunks[0]}"
        return chunks

    def format_digest(self, items: list[NewsItem], hours: float = 24.0) -> list[str]:
        """Компактная сводка за период."""
        return self.format_results(
            items,
            header=f"<b>📊 Упоминания за {self._period_label(hours)}</b>",
        )

    # --- отправка -----------------------------------------------------

    async def notify(self, item: NewsItem, user_id: int) -> int:
        """Отправляет уведомление лично пользователю (в его чат с ботом)."""
        if not await self.storage.is_bot_started(user_id):
            logger.info("Пользователь %s ещё не открывал чат с ботом — уведомление отложено", user_id)
            return 0
        return 1 if await self.send_text(user_id, self.format_item(item)) else 0

    async def send_text(self, chat_id: int, text: str) -> bool:
        async with self._send_lock:
            try:
                await self.bot.send_message(
                    chat_id,
                    text,
                    disable_web_page_preview=False,
                    disable_notification=False,
                )
                await asyncio.sleep(0.05)
                return True
            except TelegramRetryAfter as exc:
                logger.warning("Telegram просит подождать %s с (чат %s)", exc.retry_after, chat_id)
                await asyncio.sleep(exc.retry_after + 1)
                try:
                    await self.bot.send_message(chat_id, text, disable_web_page_preview=False)
                    return True
                except Exception as retry_exc:  # pragma: no cover - сетевые сбои
                    logger.error("Не удалось отправить сообщение в %s: %s", chat_id, retry_exc)
                    return False
            except TelegramForbiddenError as exc:
                message = str(exc).lower()
                if "blocked" in message or "deactivated" in message:
                    logger.warning(
                        "Пользователь %s заблокировал бота — уведомления поставлены на паузу",
                        chat_id,
                    )
                    await self.storage.set_user_paused(chat_id, True)
                else:
                    # Например, «bot can't initiate conversation with a user»:
                    # пользователь ещё не открывал чат, пауза не нужна.
                    logger.info(
                        "Telegram запретил отправку в %s (%s)", chat_id, exc
                    )
                return False
            except TelegramBadRequest as exc:
                logger.error("Некорректный запрос для чата %s: %s", chat_id, exc)
                return False
            except Exception as exc:  # pragma: no cover - сетевые сбои
                logger.error("Ошибка отправки в чат %s: %s", chat_id, exc)
                return False
