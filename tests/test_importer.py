from pathlib import Path

import pytest

from bot.config import (
    AppSettings,
    ConfigError,
    decode_text,
    load_settings,
    parse_sources_data,
)
from bot.importer import (
    import_keywords,
    import_sources,
    parse_keyword_lines,
)
from bot.storage import Storage

KEYWORDS_TEXT = """\
# комментарий

дефолт
ФНС
арест
re:\\bбанкротств\\w*\\b
!дефолт по вкладам
дефолт
re:[невалидный
"""

SOURCES_YAML = """\
sources:
  - id: test-rss
    type: rss
    title: Тестовая лента
    url: https://example.com/rss.xml
    interval_sec: 600
  - id: test-channel
    type: telegram_web
    username: example_channel
"""


def test_decode_text_supports_cp1251() -> None:
    assert decode_text("дефолт".encode("cp1251")) == "дефолт"
    assert decode_text("дефолт".encode("utf-8")) == "дефолт"


def test_parse_keyword_lines_skips_bad_lines() -> None:
    labels, skipped = parse_keyword_lines(KEYWORDS_TEXT)
    assert labels == ["дефолт", "ФНС", "арест", "re:\\bбанкротств\\w*\\b", "!дефолт по вкладам"]
    # дубль «дефолт» и невалидная регулярка
    assert skipped == 2


@pytest.mark.asyncio
async def test_import_keywords_additive_and_replace(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        first = await import_keywords(storage, "дефолт\nФНС\n")
        assert (first.added, first.existing) == (2, 0)

        second = await import_keywords(storage, "ФНС\nарест\n")
        assert (second.added, second.existing) == (1, 1)
        assert await storage.keyword_labels() == ["дефолт", "ФНС", "арест"]

        replaced = await import_keywords(storage, "арест\n", replace=True)
        assert (replaced.added, replaced.removed) == (0, 2)
        assert await storage.keyword_labels() == ["арест"]
    finally:
        await storage.close()


def test_parse_sources_validates_fields() -> None:
    sources = parse_sources_data(SOURCES_YAML)
    assert [source.id for source in sources] == ["test-rss", "test-channel"]
    assert sources[0].url == "https://example.com/rss.xml"

    with pytest.raises(ConfigError):
        parse_sources_data("sources:\n  - id: bad\n    type: rss\n")  # нет url
    with pytest.raises(ConfigError):
        parse_sources_data(
            "sources:\n  - id: a\n    type: rss\n    url: https://e.com/a\n"
            "  - id: a\n    type: rss\n    url: https://e.com/b\n"
        )  # дубль id
    with pytest.raises(ConfigError):
        parse_sources_data(
            "sources:\n  - id: a\n    type: rss\n    url: https://e.com/a\n    typo: 1\n"
        )  # неизвестное поле


def test_import_sources_merge_and_replace(workdir: Path) -> None:
    target = workdir / "sources.yaml"
    settings = AppSettings(
        telegram={"token": "1:2"},
        sources=[],
        sources_file=str(target),
    )

    first = import_sources(settings, SOURCES_YAML)
    assert (first.added, first.existing) == (2, 0)
    assert [s.id for s in parse_sources_data(target.read_text(encoding="utf-8"))] == [
        "test-rss",
        "test-channel",
    ]

    update = """\
sources:
  - id: test-rss
    type: rss
    title: Обновлённая лента
    url: https://example.com/new.xml
"""
    second = import_sources(settings, update)
    assert (second.added, second.existing) == (0, 1)
    current = parse_sources_data(target.read_text(encoding="utf-8"))
    assert [s.id for s in current] == ["test-rss", "test-channel"]
    assert current[0].url == "https://example.com/new.xml"
    assert current[0].title == "Обновлённая лента"

    replaced = import_sources(settings, update, replace=True)
    assert replaced.removed == 1
    assert [s.id for s in parse_sources_data(target.read_text(encoding="utf-8"))] == [
        "test-rss"
    ]


def test_load_settings_merges_imported_sources(workdir: Path) -> None:
    imported = workdir / "sources.yaml"
    imported.write_text(
        """\
sources:
  - id: a
    type: rss
    url: https://example.com/a2.xml
  - id: b
    type: rss
    url: https://example.com/b.xml
""",
        encoding="utf-8",
    )
    config = workdir / "config.yaml"
    config.write_text(
        f"""\
timezone: Europe/Moscow
sources_file: {imported.as_posix()}
sources:
  - id: a
    type: rss
    title: A
    url: https://example.com/a.xml
""",
        encoding="utf-8",
    )

    settings = load_settings(config, require_token=False)
    assert [source.id for source in settings.sources] == ["a", "b"]
    assert settings.sources[0].url == "https://example.com/a2.xml"
    assert settings.sources[0].title == ""
    assert settings.sources[1].url == "https://example.com/b.xml"
