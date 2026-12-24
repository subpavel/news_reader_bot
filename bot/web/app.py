"""Веб-кабинет: журнал упоминаний, сводка, экспорт. FastAPI + Jinja2."""

from __future__ import annotations

import logging
import math
import re
import secrets
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from ..bootstrap import backfill_search_text, seed_user_defaults
from ..config import AppSettings, ConfigError, decode_text, load_settings
from ..handlers import parse_source_argument
from ..importer import import_keywords, import_sources, parse_keyword_lines
from ..report import (
    _headers as report_headers,
    _row_cells as report_row_cells,
    build_summary,
    normalize_group_by,
    render_report,
    summary_to_table,
)
from ..storage import Storage
from ..timeutil import get_timezone
from .auth import (
    csrf_token,
    current_user,
    hash_password,
    parse_web_users,
    verify_csrf,
    verify_password,
)
from .data import (
    PER_PAGE_OPTIONS,
    SENTIMENT_VALUES,
    SORT_OPTIONS,
    Filters,
    all_rows,
    filter_options,
    filters_to_query,
    get_mention,
    journal_rows,
    parse_filters,
    update_mention,
)

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
SENTIMENT_LABELS = {
    "positive": "Позитив",
    "neutral": "Нейтрально",
    "negative": "Негативно",
    "unknown": "Без оценки",
    "": "—",
}
GROUP_LABELS = {
    "source": "По источнику",
    "author": "По автору",
    "pair": "По источнику и автору",
    "day": "По дням",
}


def create_app(settings: AppSettings | None = None, *, storage: Storage | None = None) -> FastAPI:
    settings = settings or load_settings(require_token=False)
    env_users = parse_web_users(settings.web_users)
    own_storage = storage is None
    templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

    def local_time(value: object) -> str:
        if not value:
            return "—"
        try:
            parsed = datetime.fromisoformat(str(value))
        except ValueError:
            return str(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(get_timezone(settings.timezone)).strftime("%d.%m.%Y %H:%M")

    templates.env.filters["localtime"] = local_time

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        st = storage
        if st is None:
            st = Storage(settings.database_file)
            await st.connect()
        for login, password_hash in env_users.items():
            user_id = await st.ensure_env_web_account(login, password_hash, role="admin")
            if user_id is not None:
                await seed_user_defaults(settings, st, user_id)
        accounts = await st.web_account_count()
        if accounts == 0 and not settings.web_registration_enabled:
            raise RuntimeError(
                "Нет веб-пользователей: задайте WEB_USERS в .env "
                "или включите регистрацию (WEB_REGISTRATION_ENABLED=true)"
            )
        try:
            await backfill_search_text(settings, st)
        except Exception:  # pragma: no cover - поиск не критичен для старта
            logger.exception("Не удалось дозаполнить search_text")
        app.state.storage = st
        logger.info(
            "Веб-кабинет запущен: пользователей %d (регистрация %s), БД %s",
            accounts,
            "включена" if settings.web_registration_enabled else "выключена",
            settings.database_file,
        )
        try:
            yield
        finally:
            if own_storage:
                await st.close()

    app = FastAPI(
        title="Мониторинг упоминаний АВО",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.storage = storage

    secret = settings.web_secret_key or secrets.token_urlsafe(32)
    if not settings.web_secret_key:
        logger.warning(
            "WEB_SECRET_KEY не задан — используется случайный ключ: сессии сбросятся при перезапуске"
        )
    app.add_middleware(
        SessionMiddleware,
        secret_key=secret,
        session_cookie="dsh_web_session",
        max_age=8 * 3600,
        same_site="lax",
    )

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

    def login_redirect(request: Request) -> RedirectResponse:
        target = request.url.path
        if request.url.query:
            target += "?" + request.url.query
        return RedirectResponse(
            "/login?next=" + quote(target, safe="/"), status_code=303
        )

    def safe_next(value: str | None, default: str = "/") -> str:
        if value and value.startswith("/") and not value.startswith("//"):
            return value
        return default

    def base_context(request: Request, user: str) -> dict:
        return {
            "request": request,
            "user": user,
            "csrf": csrf_token(request),
            "settings": settings,
            "sentiment_labels": SENTIMENT_LABELS,
            "sentiment_active": (
                settings.sentiment_enabled and settings.sentiment_mode == "active"
            ),
            "sort_options": SORT_OPTIONS,
            "per_page_options": PER_PAGE_OPTIONS,
            "group_labels": GROUP_LABELS,
            "readonly": settings.web_readonly,
        }

    def require(request: Request) -> str | RedirectResponse:
        user = current_user(request)
        if not user:
            return login_redirect(request)
        return user

    @app.get("/healthz")
    async def healthz(request: Request) -> JSONResponse:
        try:
            cursor = await request.app.state.storage.db.execute("SELECT 1")
            await cursor.fetchone()
        except Exception as exc:  # pragma: no cover
            return JSONResponse({"status": "error", "error": str(exc)}, status_code=503)
        return JSONResponse({"status": "ok"})

    @app.get("/login", response_class=HTMLResponse)
    async def login_form(request: Request):
        if current_user(request):
            return RedirectResponse("/", status_code=303)
        next_url = safe_next(request.query_params.get("next"))
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "error": None,
                "next": next_url,
                "csrf": csrf_token(request),
                "registration_enabled": settings.web_registration_enabled,
            },
        )

    @app.post("/login", response_class=HTMLResponse)
    async def login_submit(request: Request):
        form = await request.form()
        username = str(form.get("username") or "").strip()
        password = str(form.get("password") or "")
        next_url = safe_next(str(form.get("next") or request.query_params.get("next") or "/"))
        account = await request.app.state.storage.get_web_account(username)
        if (
            account is None
            or not int(account.get("active") or 0)
            or not verify_password(password, str(account.get("password_hash") or ""))
        ):
            return templates.TemplateResponse(
                request,
                "login.html",
                {
                    "error": "Неверный логин или пароль",
                    "next": next_url,
                    "csrf": csrf_token(request),
                    "registration_enabled": settings.web_registration_enabled,
                },
                status_code=401,
            )
        request.session["user"] = str(account["login"])
        request.session["csrf"] = secrets.token_urlsafe(24)
        logger.info("Вход в веб-кабинет: %s", account["login"])
        return RedirectResponse(next_url, status_code=303)

    @app.get("/register", response_class=HTMLResponse)
    async def register_form(request: Request):
        if current_user(request):
            return RedirectResponse("/", status_code=303)
        if not settings.web_registration_enabled:
            return templates.TemplateResponse(
                request,
                "login.html",
                {
                    "error": "Регистрация новых пользователей выключена администратором",
                    "next": "/",
                    "csrf": csrf_token(request),
                    "registration_enabled": False,
                },
                status_code=403,
            )
        return templates.TemplateResponse(
            request,
            "register.html",
            {"error": None, "csrf": csrf_token(request), "next": "/"},
        )

    @app.post("/register", response_class=HTMLResponse)
    async def register_submit(request: Request):
        if not settings.web_registration_enabled:
            return HTMLResponse("Регистрация выключена", status_code=403)
        form = await request.form()
        if not verify_csrf(request, str(form.get("csrf") or "")):
            return HTMLResponse("Ошибка CSRF-токена", status_code=400)
        username = " ".join(str(form.get("username") or "").split()).strip()
        password = str(form.get("password") or "")
        password2 = str(form.get("password2") or "")
        next_url = safe_next(str(form.get("next") or "/"))
        error: str | None = None
        if not re.fullmatch(r"[\w.@-]{3,64}", username, re.UNICODE):
            error = "Логин: 3–64 символа, буквы/цифры/._@-"
        elif len(password) < 8:
            error = "Пароль должен быть не короче 8 символов"
        elif password != password2:
            error = "Пароли не совпадают"
        if error is None:
            storage = request.app.state.storage
            password_hash = hash_password(password)
            user_id = await storage.create_web_account(
                username, password_hash, role="user", source="registration"
            )
            if user_id is None:
                error = "Такой логин уже занят"
            else:
                await seed_user_defaults(settings, storage, user_id)
                request.session["user"] = username
                request.session["csrf"] = secrets.token_urlsafe(24)
                logger.info("Зарегистрирован веб-пользователь %s (user_id=%s)", username, user_id)
                return RedirectResponse(
                    "/settings?" + urlencode({"msg": "Аккаунт создан. Проверьте слова и источники."}),
                    status_code=303,
                )
        return templates.TemplateResponse(
            request,
            "register.html",
            {
                "error": error,
                "csrf": csrf_token(request),
                "next": next_url,
                "username": username,
            },
            status_code=400,
        )

    @app.get("/settings", response_class=HTMLResponse)
    async def settings_view(request: Request):
        user = require(request)
        if isinstance(user, RedirectResponse):
            return user
        storage = request.app.state.storage
        account = await storage.get_web_account(user)
        if account is None:
            request.session.clear()
            return RedirectResponse("/login", status_code=303)
        user_id = int(account["user_id"])
        keywords = [
            row for row in await storage.list_keywords(user_id) if int(row.get("active") or 0)
        ]
        sources = await storage.user_sources(user_id)
        context = base_context(request, user)
        context.update(
            {
                "keywords": keywords,
                "sources": sources,
                "user_id": user_id,
                "msg": request.query_params.get("msg") or "",
                "err": request.query_params.get("err") or "",
            }
        )
        return templates.TemplateResponse(request, "settings.html", context)

    async def _settings_user(request: Request):
        user = require(request)
        if isinstance(user, RedirectResponse):
            return user, None
        account = await request.app.state.storage.get_web_account(user)
        if account is None:
            return RedirectResponse("/login", status_code=303), None
        return user, int(account["user_id"])

    def _settings_redirect(msg: str | None = None, err: str | None = None) -> RedirectResponse:
        params = {}
        if msg:
            params["msg"] = msg
        if err:
            params["err"] = err
        target = "/settings"
        if params:
            target += "?" + urlencode(params)
        return RedirectResponse(target, status_code=303)

    async def _form_import_text(form, text_field: str = "text") -> str:
        upload = form.get("file")
        if upload is not None and getattr(upload, "filename", ""):
            data = await upload.read()
            if len(data) > 512 * 1024:
                raise ValueError("Файл слишком большой: максимум 512 КБ")
            return decode_text(data)
        return str(form.get(text_field) or "")

    @app.post("/settings/keywords/add", response_class=HTMLResponse)
    async def settings_add_keyword(request: Request):
        user, user_id = await _settings_user(request)
        if isinstance(user, RedirectResponse):
            return user
        form = await request.form()
        if not verify_csrf(request, str(form.get("csrf") or "")):
            return HTMLResponse("Ошибка CSRF-токена", status_code=400)
        phrase = " ".join(str(form.get("phrase") or "").split()).strip()
        labels, _ = parse_keyword_lines(phrase)
        if not labels:
            return _settings_redirect(err="Пустая или некорректная фраза (до 200 символов)")
        added = await request.app.state.storage.add_keyword(user_id, labels[0])
        return _settings_redirect(
            msg=("Добавлено" if added else "Такое слово уже есть") + f": {labels[0]}"
        )

    @app.post("/settings/keywords/delete", response_class=HTMLResponse)
    async def settings_delete_keyword(request: Request):
        user, user_id = await _settings_user(request)
        if isinstance(user, RedirectResponse):
            return user
        form = await request.form()
        if not verify_csrf(request, str(form.get("csrf") or "")):
            return HTMLResponse("Ошибка CSRF-токена", status_code=400)
        phrase = str(form.get("phrase") or "").strip()
        removed = await request.app.state.storage.remove_keyword(user_id, phrase)
        return _settings_redirect(
            msg=f"Удалено: {phrase}" if removed else f"Не найдено: {phrase}"
        )

    @app.post("/settings/keywords/import", response_class=HTMLResponse)
    async def settings_import_keywords(request: Request):
        user, user_id = await _settings_user(request)
        if isinstance(user, RedirectResponse):
            return user
        form = await request.form()
        if not verify_csrf(request, str(form.get("csrf") or "")):
            return HTMLResponse("Ошибка CSRF-токена", status_code=400)
        try:
            text = await _form_import_text(form)
        except ValueError as exc:
            return _settings_redirect(err=str(exc))
        if not text.strip():
            return _settings_redirect(err="Пришлите текст или .txt-файл со словами")
        result = await import_keywords(
            request.app.state.storage, user_id, text, replace=bool(form.get("replace"))
        )
        return _settings_redirect(msg="Импорт слов: " + result.keywords_summary())

    @app.post("/settings/sources/add", response_class=HTMLResponse)
    async def settings_add_source(request: Request):
        user, user_id = await _settings_user(request)
        if isinstance(user, RedirectResponse):
            return user
        form = await request.form()
        if not verify_csrf(request, str(form.get("csrf") or "")):
            return HTMLResponse("Ошибка CSRF-токена", status_code=400)
        argument = str(form.get("argument") or "").strip()
        try:
            cfg = parse_source_argument(argument)
        except Exception as exc:
            return _settings_redirect(err=f"Не понял источник: {str(exc)[:200]}")
        await request.app.state.storage.add_user_source(user_id, cfg)
        return _settings_redirect(msg=f"Источник добавлен: {cfg.title or cfg.id} ({cfg.type})")

    @app.post("/settings/sources/delete", response_class=HTMLResponse)
    async def settings_delete_source(request: Request):
        user, user_id = await _settings_user(request)
        if isinstance(user, RedirectResponse):
            return user
        form = await request.form()
        if not verify_csrf(request, str(form.get("csrf") or "")):
            return HTMLResponse("Ошибка CSRF-токена", status_code=400)
        source_id = str(form.get("source_id") or "").strip()
        removed = await request.app.state.storage.remove_user_source(user_id, source_id)
        return _settings_redirect(
            msg=f"Источник удалён: {source_id}" if removed else f"Не найден: {source_id}"
        )

    @app.post("/settings/sources/import", response_class=HTMLResponse)
    async def settings_import_sources(request: Request):
        user, user_id = await _settings_user(request)
        if isinstance(user, RedirectResponse):
            return user
        form = await request.form()
        if not verify_csrf(request, str(form.get("csrf") or "")):
            return HTMLResponse("Ошибка CSRF-токена", status_code=400)
        try:
            text = await _form_import_text(form)
        except ValueError as exc:
            return _settings_redirect(err=str(exc))
        if not text.strip():
            return _settings_redirect(err="Пришлите YAML-текст или файл")
        try:
            result = await import_sources(
                request.app.state.storage, user_id, text, replace=bool(form.get("replace"))
            )
        except ConfigError as exc:
            return _settings_redirect(err=f"Ошибка в описании источников: {str(exc)[:500]}")
        return _settings_redirect(msg="Импорт источников: " + result.sources_summary())

    @app.post("/logout")
    async def logout(request: Request):
        form = await request.form()
        if verify_csrf(request, str(form.get("csrf") or "")):
            request.session.clear()
        return RedirectResponse("/login", status_code=303)

    @app.get("/", response_class=HTMLResponse)
    async def journal(request: Request):
        user = require(request)
        if isinstance(user, RedirectResponse):
            return user
        st = request.app.state.storage
        filters = parse_filters(request.query_params)
        rows, total, pages = await journal_rows(st, filters, settings)
        options = await filter_options(st, settings)
        query_base = filters_to_query(filters, include_page=False)
        summary_query = filters_to_query(
            filters, include_page=False, extra={"group": "pair"}
        )
        context = base_context(request, user)
        context.update(
            {
                "filters": filters,
                "rows": rows,
                "total": total,
                "pages": pages,
                "options": options,
                "query_base": query_base,
                "summary_query": summary_query,
                "page_links": {
                    "first": 1,
                    "last": pages,
                    "prev": max(1, filters.page - 1),
                    "next": min(pages, filters.page + 1),
                },
            }
        )
        return templates.TemplateResponse(request, "journal.html", context)

    def _summary_data(rows: list[dict], group: str):
        group_by = normalize_group_by(group)
        include_sentiment = (
            settings.sentiment_enabled and settings.sentiment_mode == "active"
        )
        summary = build_summary(
            rows, group_by, settings.timezone, include_sentiment=include_sentiment
        )
        headers = report_headers(summary)
        body = [report_row_cells(summary, row) for row in summary["rows"]]
        total_cells = report_row_cells(summary, summary["total"])
        top_sources = Counter(
            str(row.get("source_title") or row.get("source_id") or "—") for row in rows
        ).most_common(10)
        top_authors = Counter(
            str(row.get("author") or "не указан") for row in rows
        ).most_common(10)
        return summary, headers, body, total_cells, top_sources, top_authors

    @app.get("/summary", response_class=HTMLResponse)
    async def summary_view(request: Request):
        user = require(request)
        if isinstance(user, RedirectResponse):
            return user
        st = request.app.state.storage
        filters = parse_filters(request.query_params)
        group = request.query_params.get("group") or "pair"
        try:
            normalize_group_by(group)
        except ValueError:
            group = "pair"
        rows = await all_rows(st, filters, settings)
        options = await filter_options(st, settings)
        summary, headers, body, total_cells, top_sources, top_authors = _summary_data(
            rows, group
        )
        shadow_counts = None
        shadow_review = 0
        if settings.sentiment_enabled and settings.sentiment_mode == "shadow":
            shadow_counts = Counter(
                str(row.get("sentiment"))
                for row in rows
                if row.get("sentiment") not in {None, ""}
            )
            shadow_review = sum(1 for row in rows if row.get("sentiment_needs_review"))
        context = base_context(request, user)
        context.update(
            {
                "filters": filters,
                "group": group,
                "options": options,
                "shadow_counts": shadow_counts,
                "shadow_review": shadow_review,
                "summary": summary,
                "headers": headers,
                "body": body,
                "total_cells": total_cells,
                "top_sources": top_sources,
                "top_authors": top_authors,
                "query_base": filters_to_query(filters, include_page=False),
                "export_csv": filters_to_query(
                    filters, include_page=False, extra={"group": group, "format": "csv"}
                ),
                "export_xlsx": filters_to_query(
                    filters, include_page=False, extra={"group": group, "format": "xlsx"}
                ),
                "journal_query": filters_to_query(filters, include_page=False),
                "table_text": summary_to_table(summary, note=False),
            }
        )
        return templates.TemplateResponse(request, "summary.html", context)

    @app.get("/export")
    async def export_view(request: Request):
        user = require(request)
        if isinstance(user, RedirectResponse):
            return user
        st = request.app.state.storage
        filters = parse_filters(request.query_params)
        group = request.query_params.get("group") or "pair"
        try:
            normalize_group_by(group)
        except ValueError:
            group = "pair"
        fmt = request.query_params.get("format") or "csv"
        if fmt not in {"csv", "xlsx"}:
            fmt = "csv"
        rows = await all_rows(st, filters, settings)
        summary, *_ = _summary_data(rows, group)
        content, extension, media_type = render_report(summary, fmt)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M")
        filename = f"mentions_{stamp}.{extension}"
        return Response(
            content=content,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/mention/{post_id}", response_class=HTMLResponse)
    async def mention_view(request: Request, post_id: int):
        user = require(request)
        if isinstance(user, RedirectResponse):
            return user
        st = request.app.state.storage
        row = await get_mention(st, post_id)
        if row is None:
            return HTMLResponse("<h1>Упоминание не найдено</h1>", status_code=404)
        back = safe_next(request.query_params.get("back"), "/")
        context = base_context(request, user)
        context.update({"row": row, "back": back})
        return templates.TemplateResponse(request, "mention.html", context)

    @app.post("/mention/{post_id}")
    async def mention_update(request: Request, post_id: int):
        user = require(request)
        if isinstance(user, RedirectResponse):
            return user
        if settings.web_readonly:
            return HTMLResponse("Кабинет в режиме только чтения", status_code=403)
        form = await request.form()
        if not verify_csrf(request, str(form.get("csrf") or "")):
            return HTMLResponse("Ошибка CSRF-токена", status_code=400)
        back = safe_next(str(form.get("back") or "/"), "/")
        sentiment = str(form.get("sentiment") or "")
        if sentiment not in {"", *SENTIMENT_VALUES, "clear"}:
            sentiment = ""
        await update_mention(
            request.app.state.storage,
            post_id,
            processed=bool(form.get("processed")),
            important=bool(form.get("important")),
            sentiment=sentiment,
        )
        return RedirectResponse(f"{back}#mention-{post_id}", status_code=303)

    return app
