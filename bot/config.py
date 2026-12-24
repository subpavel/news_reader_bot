"""Загрузка и валидация конфигурации.

Источники настройки (в порядке возрастания приоритета):
1. ``config/config.yaml`` — основной файл;
2. переменные окружения — перекрывают отдельные параметры
   (токен, прокси, путь к БД и т.п.).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent

SourceType = Literal["rss", "google_news", "dzen", "telegram", "telegram_web", "forum", "pulse"]

SUPPORTED_PROXY_SCHEMES = {"http", "https", "socks4", "socks5", "socks5h"}

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class ConfigError(RuntimeError):
    """Ошибка конфигурации с понятным для человека текстом."""


def decode_text(data: bytes) -> str:
    """Декодирует файл: UTF-8 (с BOM и без), затем cp1251 (Windows-блокнот)."""
    for encoding in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def parse_sources_data(text: str) -> list[SourceConfig]:
    """Разбирает список источников из YAML (``sources:`` или просто список)."""
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"ошибка YAML: {exc}") from exc

    if isinstance(raw, dict):
        if "sources" not in raw:
            if raw:
                raise ConfigError("ожидался ключ sources со списком источников")
            raw = []
        else:
            raw = raw.get("sources") or []
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise ConfigError("ожидался список источников: sources: [ ... ]")

    sources: list[SourceConfig] = []
    seen: set[str] = set()
    for index, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise ConfigError(f"источник #{index}: ожидался словарь с полями id/type/...")
        try:
            source = SourceConfig.model_validate(item)
        except ValidationError as exc:
            raise ConfigError(f"источник #{index}: {exc}") from exc
        if source.id in seen:
            raise ConfigError(f"источник #{index}: id={source.id!r} повторяется")
        seen.add(source.id)
        sources.append(source)
    return sources


def merge_sources(base: list[SourceConfig], extra: list[SourceConfig]) -> list[SourceConfig]:
    """Добавляет источники к базовым; источник с тем же id заменяется."""
    by_id: dict[str, SourceConfig] = {source.id: source for source in base}
    for source in extra:
        by_id[source.id] = source
    return list(by_id.values())


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on", "да"}


class KeywordSettings(BaseModel):
    """Параметры поиска ключевых слов."""

    file: str = "config/keywords.txt"
    morphology: bool = True
    case_sensitive_acronyms: bool = True
    min_token_length: int = 2
    max_text_chars: int = 20_000


class TelegramSettings(BaseModel):
    """Параметры подключения к Telegram Bot API."""

    token: str = ""
    proxy: str | None = None
    request_timeout: int = 60

    @field_validator("proxy")
    @classmethod
    def _validate_proxy(cls, value: str | None) -> str | None:
        if not value:
            return None
        value = value.strip()
        if "://" not in value:
            raise ValueError(
                "прокси нужно указывать со схемой, например socks5://127.0.0.1:1080"
            )
        scheme = value.split("://", 1)[0].lower()
        if scheme == "mtproto":
            raise ValueError(
                "Bot API не умеет работать через MTProto-прокси. "
                "Укажите HTTP/SOCKS5-прокси (например, socks5://127.0.0.1:1080) "
                "или оставьте proxy пустым для прямого подключения."
            )
        if scheme not in SUPPORTED_PROXY_SCHEMES:
            raise ValueError(
                f"неизвестная схема прокси {scheme!r}; "
                f"поддерживаются: {', '.join(sorted(SUPPORTED_PROXY_SCHEMES))}"
            )
        return value


class SourceConfig(BaseModel):
    """Описание одного источника мониторинга."""

    model_config = ConfigDict(extra="forbid")

    id: str
    type: SourceType
    title: str = ""
    enabled: bool = True

    # rss / google_news / dzen
    url: str | None = None
    query: str | None = None

    # telegram_web / telegram
    username: str | None = None
    chat_id: str | None = None

    # forum: CSS-селекторы для HTML-страниц (если url отдаёт RSS, не нужны)
    item_selector: str = ""
    title_selector: str = ""
    text_selector: str = ""
    author_selector: str = ""
    link_selector: str = ""
    date_selector: str = ""

    interval_sec: int | None = None
    max_items: int = 30
    window_days: int = 7
    language: str = "ru"

    @field_validator("id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("id источника не может быть пустым")
        if any(ch.isspace() for ch in value):
            raise ValueError("id источника не должен содержать пробелы")
        return value

    @field_validator("username")
    @classmethod
    def _clean_username(cls, value: str | None) -> str | None:
        if not value:
            return None
        value = value.strip()
        for prefix in ("https://t.me/", "http://t.me/", "https://telegram.me/", "t.me/"):
            if value.startswith(prefix):
                value = value[len(prefix):]
        value = value.lstrip("@").strip("/")
        return value or None

    @field_validator("chat_id")
    @classmethod
    def _clean_chat_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = str(value).strip()
        return value or None

    @model_validator(mode="after")
    def _check_required_fields(self) -> "SourceConfig":
        if not self.enabled:
            # Выключенный источник может быть заготовкой — не требуем полей.
            return self
        if self.type == "rss" and not self.url:
            raise ValueError(f"для источника {self.id!r} типа rss нужен url")
        # google_news/dzen: запрос может быть пустым — он собирается из ключевых слов.
        if self.type == "dzen" and not (self.url or self.query):
            # Запрос по умолчанию соберёт сам источник из ключевых слов.
            self.query = ""
        if self.type == "telegram_web" and not self.username:
            raise ValueError(
                f"для источника {self.id!r} типа telegram_web нужен username канала"
            )
        if self.type == "telegram" and not (self.chat_id or self.username):
            raise ValueError(
                f"для источника {self.id!r} типа telegram нужен chat_id или username"
            )
        if self.type == "forum" and not self.url:
            raise ValueError(f"для источника {self.id!r} типа forum нужен url")
        if self.type == "pulse" and not (self.query or self.username):
            raise ValueError(
                f"для источника {self.id!r} типа pulse нужен query (тикер) "
                "или username (ник профиля)"
            )
        return self

    def chat_identifiers(self) -> set[str]:
        """Все варианты идентификатора чата для сопоставления с апдейтами."""
        ids: set[str] = set()
        if self.chat_id:
            ids.add(self.chat_id.lstrip("@").lower())
        if self.username:
            ids.add(self.username.lower())
        return ids


class AppSettings(BaseModel):
    """Полная конфигурация приложения."""

    timezone: str = "Europe/Moscow"
    log_level: str = "INFO"
    database_path: str = "data/bot.sqlite3"
    config_path: str | None = None

    poll_interval_sec: int = 300
    # Сколько часов «прошлого» прислать при самом первом опросе источника.
    # 0 — не присылать ничего: первый опрос только запоминает текущее состояние,
    # дальше уведомления идут только по новым материалам.
    initial_backfill_hours: float = 0.0
    # Материалы старше этого возраста не уведомляются (но помечаются обработанными).
    max_item_age_hours: float = 6.0
    max_notifications_per_poll: int = 15
    dedupe_ttl_days: int = 120
    dedupe_by_title: bool = True
    http_timeout: int = 30
    user_agent: str = DEFAULT_USER_AGENT

    # Режим без Telegram-бота: сборщик и веб-кабинет работают без токена.
    enable_telegram: bool = True
    # Пустой список — бот открыт всем; иначе только этим user_id.
    allowed_user_ids: list[int] = Field(default_factory=list)
    mentions_log_path: str = "data/mentions.jsonl"
    mentions_csv_path: str = "data/mentions.csv"

    # Веб-кабинет (запускается отдельным процессом python -m bot.web).
    web_enabled: bool = True
    web_host: str = "0.0.0.0"
    web_port: int = 8080
    web_secret_key: str = ""
    web_users: str = ""
    web_readonly: bool = True
    # Открытая регистрация новых веб-пользователей.
    web_registration_enabled: bool = True

    # Тональность (опциональный слой, по умолчанию выключен).
    sentiment_enabled: bool = False
    sentiment_mode: Literal["off", "shadow", "active"] = "shadow"
    sentiment_provider: Literal[
        "jev", "llm", "rule", "manual", "none", "finrubert"
    ] = "jev"
    sentiment_fallback_chain: str = "jev,llm,rule,manual"
    jev_base_url: str = "https://api.aitunnel.ru/v1/decisions"
    jev_api_key: str = ""
    jev_model: str = "jev-1.14"
    jev_timeout_sec: int = 15
    jev_max_retries: int = 2
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_temperature: float = 0.0
    llm_timeout_sec: int = 30
    llm_max_retries: int = 2
    # Локальная модель FinRuBERT — только файлы в models/ (без скачивания).
    hf_model: str = "models/finrubert"
    # HF_CACHE_DIR/HF_TOKEN/HF_LOCAL_FILES_ONLY оставлены для совместимости:
    # внутри провайдера скачивание из Hugging Face принудительно отключено.
    hf_cache_dir: str = ""
    hf_device: str = "cpu"
    hf_max_length: int = 512
    hf_timeout_sec: int = 60
    hf_local_files_only: bool = True
    hf_token: str = ""
    # Словарные шаблоны провайдера rule (регулярные выражения).
    rule_positive_words: str = (
        r"поддерж\w*|одобр\w*|поздрав\w*|поблагодар\w*|призна\w+ заслуг|"
        r"защит\w*|в поддержку|конструктивн\w+ предложен\w*|высоко оцени\w*"
    )
    rule_negative_words: str = (
        r"критик\w*|раскритик\w*|обвин\w*|скандал\w*|претенз\w*|провал\w*|"
        r"мошенн\w*|обман\w*|негативн\w*|возмущ\w*|жалоб\w*|дискредит\w*"
    )
    sentiment_min_relevance: float = 0.6
    sentiment_neg_threshold: float = 0.7
    sentiment_pos_threshold: float = 0.7
    sentiment_review_zone: float = 0.6
    sentiment_breaker_fails: int = 5
    sentiment_breaker_pause_sec: int = 600
    sentiment_max_chars: int = 1200
    sentiment_prompt_version: str = "v1"

    keywords: KeywordSettings = Field(default_factory=KeywordSettings)
    telegram: TelegramSettings = Field(default_factory=TelegramSettings)
    sources: list[SourceConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_sources(self) -> "AppSettings":
        seen: set[str] = set()
        for source in self.sources:
            if source.id in seen:
                raise ValueError(f"источник с id={source.id!r} описан дважды")
            seen.add(source.id)
        return self

    # --- пути ---------------------------------------------------------

    def resolve_path(self, value: str) -> Path:
        path = Path(value)
        if path.is_absolute():
            return path
        return (PROJECT_ROOT / path).resolve()

    @property
    def keywords_path(self) -> Path:
        return self.resolve_path(self.keywords.file)

    @property
    def database_file(self) -> Path:
        return self.resolve_path(self.database_path)

    @property
    def mentions_log_file(self) -> Path:
        return self.resolve_path(self.mentions_log_path)

    @property
    def mentions_csv_file(self) -> Path:
        return self.resolve_path(self.mentions_csv_path)

    @property
    def is_user_allowed(self) -> bool:
        return not self.allowed_user_ids

    def user_allowed(self, user_id: int) -> bool:
        return not self.allowed_user_ids or user_id in self.allowed_user_ids

    @property
    def enabled_sources(self) -> list[SourceConfig]:
        return [source for source in self.sources if source.enabled]

    def source_interval(self, source: SourceConfig) -> int:
        return source.interval_sec or self.poll_interval_sec


def _read_env_file(path: Path) -> dict[str, str]:
    """Минимальный парсер .env — без внешних зависимостей."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            values[key] = value
    return values


def _as_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on", "да"}


def _as_int_list(value: str | None) -> list[int]:
    if not value:
        return []
    ids: list[int] = []
    for part in value.replace(";", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            ids.append(int(part))
    return ids


def _apply_env_overrides(raw: dict[str, Any]) -> dict[str, Any]:
    env = dict(_read_env_file(PROJECT_ROOT / ".env"))
    env.update(os.environ)

    raw = dict(raw or {})
    telegram = dict(raw.get("telegram") or {})
    keywords = dict(raw.get("keywords") or {})

    token = env.get("TG_BOT_TOKEN") or env.get("TELEGRAM_BOT_TOKEN") or env.get("BOT_TOKEN")
    if token:
        telegram["token"] = token.strip()

    if env.get("TELEGRAM_PROXY") is not None:
        telegram["proxy"] = env["TELEGRAM_PROXY"].strip() or None

    if env.get("DATABASE_PATH"):
        raw["database_path"] = env["DATABASE_PATH"]
    if env.get("TZ") or env.get("BOT_TIMEZONE"):
        raw["timezone"] = env.get("TZ") or env.get("BOT_TIMEZONE")
    if env.get("LOG_LEVEL"):
        raw["log_level"] = env["LOG_LEVEL"]
    if env.get("POLL_INTERVAL_SEC"):
        raw["poll_interval_sec"] = int(env["POLL_INTERVAL_SEC"])
    if env.get("KEYWORDS_FILE"):
        keywords["file"] = env["KEYWORDS_FILE"]
    if env.get("ENABLE_TELEGRAM") is not None:
        raw["enable_telegram"] = _as_bool(env.get("ENABLE_TELEGRAM"), True)
    if env.get("ALLOWED_USER_IDS") is not None:
        raw["allowed_user_ids"] = _as_int_list(env.get("ALLOWED_USER_IDS"))
    if env.get("MENTIONS_LOG_PATH"):
        raw["mentions_log_path"] = env["MENTIONS_LOG_PATH"]
    if env.get("MENTIONS_CSV_PATH"):
        raw["mentions_csv_path"] = env["MENTIONS_CSV_PATH"]
    if env.get("WEB_ENABLED") is not None:
        raw["web_enabled"] = _as_bool(env.get("WEB_ENABLED"), True)
    if env.get("WEB_HOST"):
        raw["web_host"] = env["WEB_HOST"]
    if env.get("WEB_PORT"):
        try:
            raw["web_port"] = int(env["WEB_PORT"])
        except ValueError as exc:
            raise ConfigError(f"WEB_PORT должен быть числом: {env['WEB_PORT']!r}") from exc
    if env.get("WEB_SECRET_KEY") is not None:
        raw["web_secret_key"] = env["WEB_SECRET_KEY"]
    if env.get("WEB_USERS") is not None:
        raw["web_users"] = env["WEB_USERS"]
    if env.get("WEB_READONLY") is not None:
        raw["web_readonly"] = _as_bool(env.get("WEB_READONLY"), True)
    if env.get("WEB_REGISTRATION_ENABLED") is not None:
        raw["web_registration_enabled"] = _as_bool(env.get("WEB_REGISTRATION_ENABLED"), True)

    if env.get("SENTIMENT_ENABLED") is not None:
        raw["sentiment_enabled"] = _as_bool(env.get("SENTIMENT_ENABLED"), False)
    for env_name, field_name in (
        ("SENTIMENT_MODE", "sentiment_mode"),
        ("SENTIMENT_PROVIDER", "sentiment_provider"),
        ("SENTIMENT_FALLBACK_CHAIN", "sentiment_fallback_chain"),
        ("JEV_BASE_URL", "jev_base_url"),
        ("JEV_API_KEY", "jev_api_key"),
        ("JEV_MODEL", "jev_model"),
        ("LLM_BASE_URL", "llm_base_url"),
        ("LLM_API_KEY", "llm_api_key"),
        ("LLM_MODEL", "llm_model"),
        ("HF_MODEL", "hf_model"),
        ("HF_CACHE_DIR", "hf_cache_dir"),
        ("HF_DEVICE", "hf_device"),
        ("HF_TOKEN", "hf_token"),
        ("RULE_POSITIVE_WORDS", "rule_positive_words"),
        ("RULE_NEGATIVE_WORDS", "rule_negative_words"),
        ("SENTIMENT_PROMPT_VERSION", "sentiment_prompt_version"),
    ):
        if env.get(env_name) is not None:
            raw[field_name] = env[env_name]
    for env_name, field_name, cast in (
        ("JEV_TIMEOUT_SEC", "jev_timeout_sec", int),
        ("JEV_MAX_RETRIES", "jev_max_retries", int),
        ("LLM_TEMPERATURE", "llm_temperature", float),
        ("LLM_TIMEOUT_SEC", "llm_timeout_sec", int),
        ("LLM_MAX_RETRIES", "llm_max_retries", int),
        ("HF_MAX_LENGTH", "hf_max_length", int),
        ("HF_TIMEOUT_SEC", "hf_timeout_sec", int),
        ("HF_LOCAL_FILES_ONLY", "hf_local_files_only", _as_bool),
        ("SENTIMENT_MIN_RELEVANCE", "sentiment_min_relevance", float),
        ("SENTIMENT_NEG_THRESHOLD", "sentiment_neg_threshold", float),
        ("SENTIMENT_POS_THRESHOLD", "sentiment_pos_threshold", float),
        ("SENTIMENT_REVIEW_ZONE", "sentiment_review_zone", float),
        ("SENTIMENT_BREAKER_FAILS", "sentiment_breaker_fails", int),
        ("SENTIMENT_BREAKER_PAUSE_SEC", "sentiment_breaker_pause_sec", int),
        ("SENTIMENT_MAX_CHARS", "sentiment_max_chars", int),
    ):
        if env.get(env_name) is not None:
            try:
                raw[field_name] = cast(env[env_name])
            except ValueError as exc:
                raise ConfigError(f"{env_name} имеет неверное значение: {env[env_name]!r}") from exc
    raw["telegram"] = telegram
    raw["keywords"] = keywords
    return raw


def load_settings(
    config_path: str | os.PathLike[str] | None = None, *, require_token: bool = True
) -> AppSettings:
    """Читает YAML-конфиг, применяет переменные окружения и валидирует его."""
    path = Path(config_path or os.environ.get("CONFIG_PATH") or PROJECT_ROOT / "config/config.yaml")
    if not path.is_file():
        raise ConfigError(f"не найден файл конфигурации: {path}")

    try:
        raw = yaml.safe_load(decode_text(path.read_bytes())) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"ошибка YAML в {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: ожидался словарь на верхнем уровне")

    raw = _apply_env_overrides(raw)
    raw["config_path"] = str(path)

    try:
        settings = AppSettings.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"некорректная конфигурация {path}:\n{exc}") from exc

    if require_token and settings.enable_telegram and not settings.telegram.token:
        raise ConfigError(
            "не задан токен бота: укажите TG_BOT_TOKEN в файле .env "
            "(шаблон — .env.example) или выключите бота: ENABLE_TELEGRAM=false"
        )
    if not settings.sources:
        raise ConfigError("в конфигурации нет ни одного источника")
    return settings
