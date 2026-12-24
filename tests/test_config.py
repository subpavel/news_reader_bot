from pathlib import Path

import pytest

import bot.config as config_module
from bot.config import ConfigError, load_settings

PROJECT = Path(__file__).resolve().parent.parent


def prepare_root(tmp_path: Path) -> Path:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "config.yaml").write_text(
        (PROJECT / "config" / "config.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (tmp_path / "config" / "keywords.txt").write_text("АВО\n", encoding="utf-8")
    return tmp_path / "config" / "config.yaml"


@pytest.fixture
def isolated_config(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = prepare_root(workdir)
    monkeypatch.setattr(config_module, "PROJECT_ROOT", workdir)
    for name in (
        "TG_BOT_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "BOT_TOKEN",
        "TELEGRAM_PROXY",
        "DATABASE_PATH",
        "TZ",
        "BOT_TIMEZONE",
        "LOG_LEVEL",
        "POLL_INTERVAL_SEC",
        "KEYWORDS_FILE",
        "ENABLE_TELEGRAM",
        "ALLOWED_USER_IDS",
        "MENTIONS_LOG_PATH",
        "MENTIONS_CSV_PATH",
        "WEB_ENABLED",
        "WEB_HOST",
        "WEB_PORT",
        "WEB_SECRET_KEY",
        "WEB_USERS",
        "WEB_READONLY",
        "WEB_REGISTRATION_ENABLED",
    ):
        monkeypatch.delenv(name, raising=False)
    return path


def test_load_without_token_when_telegram_disabled(
    isolated_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENABLE_TELEGRAM", "false")
    settings = load_settings(isolated_config, require_token=True)
    assert settings.enable_telegram is False
    # sources/дефолты из config.yaml загрузились
    assert settings.sources
    assert settings.initial_backfill_hours == 24


def test_token_required_when_telegram_enabled(
    isolated_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENABLE_TELEGRAM", "true")
    with pytest.raises(ConfigError, match="токен"):
        load_settings(isolated_config, require_token=True)
    # сборщик/веб могут работать и без токена
    settings = load_settings(isolated_config, require_token=False)
    assert settings.enable_telegram is True


def test_env_overrides_for_access_mentions_and_web(
    isolated_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENABLE_TELEGRAM", "false")
    monkeypatch.setenv("ALLOWED_USER_IDS", "111, 222, junk;333")
    monkeypatch.setenv("MENTIONS_LOG_PATH", "custom/mentions.jsonl")
    monkeypatch.setenv("WEB_HOST", "127.0.0.1")
    monkeypatch.setenv("WEB_PORT", "8099")
    monkeypatch.setenv("WEB_USERS", "admin:hashvalue")
    monkeypatch.setenv("WEB_READONLY", "false")
    settings = load_settings(isolated_config, require_token=False)
    assert settings.allowed_user_ids == [111, 222, 333]
    assert settings.mentions_log_path == "custom/mentions.jsonl"
    assert settings.web_host == "127.0.0.1"
    assert settings.web_port == 8099
    assert settings.web_users == "admin:hashvalue"
    assert settings.web_readonly is False
    assert settings.user_allowed(111) is True
    assert settings.user_allowed(999) is False


def test_invalid_web_port_is_config_error(
    isolated_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENABLE_TELEGRAM", "false")
    monkeypatch.setenv("WEB_PORT", "not-a-number")
    with pytest.raises(ConfigError, match="WEB_PORT"):
        load_settings(isolated_config, require_token=False)

def test_sentiment_env_overrides(
    isolated_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENABLE_TELEGRAM", "false")
    monkeypatch.setenv("SENTIMENT_ENABLED", "true")
    monkeypatch.setenv("SENTIMENT_MODE", "active")
    monkeypatch.setenv("SENTIMENT_PROVIDER", "rule")
    monkeypatch.setenv("SENTIMENT_NEG_THRESHOLD", "0.8")
    monkeypatch.setenv("JEV_MAX_RETRIES", "1")
    settings = load_settings(isolated_config, require_token=False)
    assert settings.sentiment_enabled is True
    assert settings.sentiment_mode == "active"
    assert settings.sentiment_provider == "rule"
    assert settings.sentiment_neg_threshold == 0.8
    assert settings.jev_max_retries == 1


def test_invalid_sentiment_provider_is_config_error(
    isolated_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENABLE_TELEGRAM", "false")
    monkeypatch.setenv("SENTIMENT_PROVIDER", "unknown")
    with pytest.raises(ConfigError):
        load_settings(isolated_config, require_token=False)

def test_hf_env_overrides(
    isolated_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENABLE_TELEGRAM", "false")
    monkeypatch.setenv("HF_MODEL", "local/model")
    monkeypatch.setenv("HF_CACHE_DIR", "models")
    monkeypatch.setenv("HF_DEVICE", "cpu")
    monkeypatch.setenv("HF_MAX_LENGTH", "256")
    monkeypatch.setenv("HF_LOCAL_FILES_ONLY", "true")
    monkeypatch.setenv("SENTIMENT_PROVIDER", "finrubert")
    settings = load_settings(isolated_config, require_token=False)
    assert settings.sentiment_provider == "finrubert"
    assert settings.hf_model == "local/model"
    assert settings.hf_cache_dir == "models"
    assert settings.hf_max_length == 256
    assert settings.hf_local_files_only is True
