"""Работа с часовыми поясами.

На Windows в стандартной поставке Python нет базы IANA — она приходит
отдельным пакетом ``tzdata``. Если его нет, бот не должен падать:
используем фиксированное смещение для основных российских зон.
"""

from __future__ import annotations

import logging
from datetime import timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

# Смещения на случай отсутствия базы IANA (без перехода на летнее время —
# в России его нет).
_FALLBACK_OFFSETS: dict[str, int] = {
    "Europe/Kaliningrad": 2,
    "Europe/Moscow": 3,
    "Europe/Volgograd": 3,
    "Europe/Samara": 4,
    "Asia/Yekaterinburg": 5,
    "Asia/Omsk": 6,
    "Asia/Novosibirsk": 7,
    "Asia/Krasnoyarsk": 7,
    "Asia/Irkutsk": 8,
    "Asia/Yakutsk": 9,
    "Asia/Vladivostok": 10,
    "Asia/Magadan": 11,
    "Asia/Kamchatka": 12,
    "UTC": 0,
}


def get_timezone(name: str) -> tzinfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        offset = _FALLBACK_OFFSETS.get(name)
        if offset is None:
            logger.warning(
                "Часовой пояс %r не найден, используется UTC. "
                "Установите пакет tzdata: pip install tzdata",
                name,
            )
            return timezone.utc
        logger.warning(
            "База часовых поясов недоступна, для %r используется смещение UTC%+d. "
            "Установите пакет tzdata для корректной работы.",
            name,
            offset,
        )
        return timezone(timedelta(hours=offset), name)
