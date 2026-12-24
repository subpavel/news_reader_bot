from pathlib import Path

import pytest

from code.config import ConfigError, decode_text, parse_sources_data
from code.importer import import_keywords, import_sources, parse_keyword_lines
from code.storage import Storage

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
    assert skipped == 2


@pytest.mark.asyncio
async def test_import_keywords_per_user(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        await storage.touch_user(1)
        await storage.touch_user(2)
        first = await import_keywords(storage, 1, "дефолт\nФНС\n")
        assert (first.added, first.existing) == (2, 0)

        second = await import_keywords(storage, 1, "ФНС\nарест\n")
        assert (second.added, second.existing) == (1, 1)
        assert await storage.keyword_labels(1) == ["дефолт", "ФНС", "арест"]
        # у второго пользователя слова не изменились
        assert await storage.keyword_labels(2) == []

        replaced = await import_keywords(storage, 1, "арест\n", replace=True)
        assert (replaced.added, replaced.removed) == (0, 2)
        assert await storage.keyword_labels(1) == ["арест"]
    finally:
        await storage.close()


def test_parse_sources_validates_fields() -> None:
    sources = parse_sources_data(SOURCES_YAML)
    assert [source.id for source in sources] == ["test-rss", "test-channel"]
    assert sources[0].url == "https://example.com/rss.xml"

    with pytest.raises(ConfigError):
        parse_sources_data("sources:\n  - id: bad\n    type: rss\n")
    with pytest.raises(ConfigError):
        parse_sources_data(
            "sources:\n  - id: a\n    type: rss\n    url: https://e.com/a\n"
            "  - id: a\n    type: rss\n    url: https://e.com/b\n"
        )
    with pytest.raises(ConfigError):
        parse_sources_data(
            "sources:\n  - id: a\n    type: rss\n    url: https://e.com/a\n    typo: 1\n"
        )


@pytest.mark.asyncio
async def test_import_sources_per_user(workdir: Path) -> None:
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        await storage.touch_user(1)
        await storage.touch_user(2)

        first = await import_sources(storage, 1, SOURCES_YAML)
        assert (first.added, first.existing) == (2, 0)
        assert [s.id for s in await storage.user_sources(1)] == ["test-rss", "test-channel"]
        assert await storage.user_sources(2) == []

        update = """\
sources:
  - id: test-rss
    type: rss
    title: Обновлённая лента
    url: https://example.com/new.xml
"""
        second = await import_sources(storage, 1, update)
        assert (second.added, second.existing) == (0, 1)
        current = await storage.user_sources(1)
        assert [s.id for s in current] == ["test-rss", "test-channel"]
        assert current[0].url == "https://example.com/new.xml"
        assert current[0].title == "Обновлённая лента"

        replaced = await import_sources(storage, 1, update, replace=True)
        assert replaced.removed == 1
        assert [s.id for s in await storage.user_sources(1)] == ["test-rss"]
    finally:
        await storage.close()
