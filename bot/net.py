"""Общий SSL-контекст для HTTP-запросов.

Берём системное хранилище сертификатов (на Windows туда входит российский
доверенный корневой сертификат, нужный для tbank.ru/Пульса) и добавляем к нему
certifi — чтобы стандартные CA были доступны и в Linux-контейнере.
"""

from __future__ import annotations

import logging
import ssl

import certifi

logger = logging.getLogger(__name__)


def build_ssl_context() -> ssl.SSLContext:
    try:
        context = ssl.create_default_context()
    except Exception:  # pragma: no cover - экзотическое окружение
        context = ssl.create_default_context(cafile=certifi.where())
        return context
    try:
        context.load_verify_locations(cafile=certifi.where())
    except Exception:  # pragma: no cover
        logger.debug("Не удалось добавить сертификаты certifi к системному контексту")
    return context
