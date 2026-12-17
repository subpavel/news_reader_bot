from pathlib import Path

from bot.keywords import (
    KeywordMatcher,
    normalize_phrase,
    normalize_text,
    read_keyword_lines,
    tokenize,
)


def test_tokenize_and_normalize() -> None:
    assert normalize_text("  Ёлка\u00a0и   АВО ") == "елка и аво"
    assert tokenize("АВО-инвестор, 2026 год") == ["аво", "инвестор", "2026", "год"]


def test_exact_acronym(keywords_file: Path) -> None:
    matcher = KeywordMatcher(keywords_file)
    assert matcher.match("Председатель АВО выступил") == ["АВО"]


def test_acronym_is_case_sensitive(keywords_file: Path) -> None:
    matcher = KeywordMatcher(keywords_file)
    # «Аво Увезян» — имя, это не упоминание ассоциации
    assert matcher.match("Аво Увезян. Сигарный король") == []


def test_morphology_phrase(keywords_file: Path) -> None:
    matcher = KeywordMatcher(keywords_file)
    assert matcher.match("на заседании ассоциации владельцев облигаций") == [
        "Ассоциация владельцев облигаций"
    ]


def test_multiword_with_acronym(keywords_file: Path) -> None:
    matcher = KeywordMatcher(keywords_file)
    hits = matcher.match("Состоялась встреча ассоциации инвесторов АВО с Минфином")
    assert "ассоциация инвесторов АВО" in hits


def test_exclusion(keywords_file: Path) -> None:
    matcher = KeywordMatcher(keywords_file)
    assert matcher.match("АВО-банк выдал кредит") == []


def test_no_false_positive_inside_word(keywords_file: Path) -> None:
    matcher = KeywordMatcher(keywords_file)
    assert matcher.match("авошный рынок и правовой режим") == []


def test_regex_keyword() -> None:
    matcher = KeywordMatcher(entries=["re:\\bАВО[\\s-]?инвест\\w*\\b"])
    assert matcher.match("АВО-инвестор опубликовал отчёт")


def test_set_entries_replaces_list() -> None:
    matcher = KeywordMatcher(entries=["АВО"])
    assert matcher.match("Облигационный рынок") == []
    matcher.set_entries(["АВО", "Облигационный рынок"])
    assert matcher.match("Облигационный рынок") == ["Облигационный рынок"]
    assert matcher.match("АВО") == ["АВО"]


def test_normalize_phrase_ignores_case_and_spaces() -> None:
    assert normalize_phrase("  АВО   Капитал ") == "аво капитал"


def test_read_keyword_lines(workdir: Path) -> None:
    path = workdir / "kw.txt"
    path.write_text("# комментарий\n\nАВО\n  Ассоциация  \n", encoding="utf-8")
    assert read_keyword_lines(path) == ["АВО", "Ассоциация"]
    assert read_keyword_lines(workdir / "missing.txt") == []


def test_lemmatize_for_search(keywords_file: Path) -> None:
    matcher = KeywordMatcher(keywords_file)
    assert matcher.lemmatize_tokens("Ассоциации владельцев облигаций") == [
        "ассоциация",
        "владелец",
        "облигация",
    ]
    assert matcher.lemmatize("АВО провела встречу") == "аво провести встреча"
