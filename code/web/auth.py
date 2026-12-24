"""Пароли и сессии веб-кабинета (без внешних крипто-зависимостей)."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Any

PBKDF2_ITERATIONS = 260_000
DEFAULT_ADMIN_LOGIN = "admin"
DEFAULT_ADMIN_PASSWORD = "admin"


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt), PBKDF2_ITERATIONS
    )
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, iterations, salt, expected = encoded.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt), int(iterations)
        )
        return hmac.compare_digest(digest.hex(), expected)
    except (ValueError, TypeError):
        return False


def parse_web_users(raw: str) -> dict[str, str]:
    """'login:хеш,login2:хеш' → {'login': 'хеш', ...}."""
    users: dict[str, str] = {}
    for item in (raw or "").split(","):
        item = item.strip()
        if not item or ":" not in item:
            continue
        login, _, encoded = item.partition(":")
        login = login.strip()
        encoded = encoded.strip()
        if login and encoded:
            users[login] = encoded
    return users


def current_user(request: Any) -> str | None:
    session = getattr(request, "session", None)
    if not session:
        return None
    user = session.get("user")
    return str(user) if user else None


def csrf_token(request: Any) -> str:
    session = request.session
    token = session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(24)
        session["csrf"] = token
    return str(token)


def verify_csrf(request: Any, token: str | None) -> bool:
    expected = request.session.get("csrf")
    return bool(expected and token and hmac.compare_digest(str(expected), str(token)))
