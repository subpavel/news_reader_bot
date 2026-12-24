"""Запуск веб-кабинета: python -m bot.web."""

from __future__ import annotations

import argparse
import getpass
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Веб-кабинет мониторинга упоминаний")
    parser.add_argument(
        "--hash-password",
        action="store_true",
        help="сгенерировать строку для WEB_USERS (логин:хеш) и выйти",
    )
    parser.add_argument("--login", default="admin", help="логин для --hash-password")
    parser.add_argument("--password", help="пароль для --hash-password (иначе спросит)")
    parser.add_argument("--force", action="store_true", help="запустить даже при WEB_ENABLED=false")
    args = parser.parse_args(argv)

    if args.hash_password:
        from .auth import hash_password

        password = args.password or getpass.getpass("Пароль: ")
        if not password:
            print("Пустой пароль недопустим", file=sys.stderr)
            return 2
        if args.password is None and password != getpass.getpass("Повторите пароль: "):
            print("Пароли не совпадают", file=sys.stderr)
            return 2
        print(f"{args.login}:{hash_password(password)}")
        print(
            "Добавьте это в .env: WEB_USERS=логин:хеш "
            "(несколько пользователей — через запятую)",
            file=sys.stderr,
        )
        return 0

    from ..config import ConfigError, load_settings

    try:
        settings = load_settings(require_token=False)
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 2
    if not settings.web_enabled and not args.force:
        print("WEB_ENABLED=false — веб-кабинет выключен (запустите с --force, если нужно)", file=sys.stderr)
        return 2
    if not settings.web_users and not settings.web_registration_enabled:
        print(
            "WEB_USERS не задан, а регистрация выключена. Сгенерируйте хеш: "
            "python -m bot.web --hash-password и добавьте строку вида "
            "WEB_USERS=admin:pbkdf2_sha256$... в .env",
            file=sys.stderr,
        )
        return 2
    if not settings.web_users:
        print(
            "WEB_USERS не задан — используется регистрация новых пользователей на /register",
            file=sys.stderr,
        )

    import logging

    import uvicorn

    from .app import create_app

    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    app = create_app(settings)
    print(f"Веб-кабинет: http://{settings.web_host}:{settings.web_port}", file=sys.stderr)
    uvicorn.run(
        app,
        host=settings.web_host,
        port=settings.web_port,
        log_level="warning",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
