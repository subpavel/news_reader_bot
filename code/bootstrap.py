"""Общая инициализация хранилища для бота и сборщика."""

from __future__ import annotations

import logging

from .config import AppSettings
from .keywords import KeywordMatcher, read_keyword_lines
from .storage import Storage

logger = logging.getLogger(__name__)


async def seed_user_defaults(
    settings: AppSettings, storage: Storage, user_id: int
) -> bool:
    """Выдаёт пользователю дефолтные слова/источники, если они ещё не выданы."""
    user = await storage.get_user(user_id)
    if user is None:
        return False
    if int(user.get("defaults_seeded") or 0) == 1:
        return False
    await storage.seed_keywords(user_id, read_keyword_lines(settings.keywords_path))
    for cfg in settings.sources:
        await storage.add_user_source(user_id, cfg)
    await storage.mark_defaults_seeded(user_id)
    return True


async def backfill_search_text(settings: AppSettings, storage: Storage) -> int:
    """Заполняет posts.search_text для старых записей (нужен для поиска)."""
    lemmatizer = KeywordMatcher(
        entries=read_keyword_lines(settings.keywords_path),
        morphology=settings.keywords.morphology,
        min_token_length=settings.keywords.min_token_length,
        max_text_chars=settings.keywords.max_text_chars,
        case_sensitive_acronyms=settings.keywords.case_sensitive_acronyms,
    )
    backfilled = await storage.backfill_search_text(lemmatizer.lemmatize)
    if backfilled:
        logger.info("Поисковый индекс заполнен для %d постов", backfilled)
    return backfilled
