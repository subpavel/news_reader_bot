from pathlib import Path

from code.keywords import (
    KeywordMatcher,
    normalize_phrase,
    normalize_text,
    read_keyword_lines,
    tokenize,
)


def test_tokenize_and_normalize() -> None:
    assert normalize_text("  Ёлка\u00a0и   ФНС ") == "елка и фнс"
    assert tokenize("ФНС-проверка, 2026 год") == ["фнс", "проверка", "2026", "год"]


def test_exact_acronym(keywords_file: Path) -> None:
    matcher = KeywordMatcher(keywords_file)
    assert matcher.match("Сотрудники ФНС выступили") == ["ФНС"]


def test_acronym_is_case_sensitive(keywords_file: Path) -> None:
    matcher = KeywordMatcher(keywords_file)
    # строчное «фнс» не считается аббревиатурой
    assert matcher.match("фнс провела проверку") == []


def test_morphology_phrase(keywords_file: Path) -> None:
    matcher = KeywordMatcher(keywords_file)
    hits = matcher.match("на фоне технического дефолта эмитента")
    assert "технический дефолт" in hits
    assert "дефолт" in hits


def test_multiword_with_acronym(keywords_file: Path) -> None:
    matcher = KeywordMatcher(keywords_file)
    hits = matcher.match("ФНС сообщила об аресте счетов")
    assert "ФНС" in hits
    assert "арест" in hits


def test_exclusion(keywords_file: Path) -> None:
    matcher = KeywordMatcher(keywords_file)
    assert matcher.match("арест имущества компании") == []


def test_no_false_positive_inside_word(keywords_file: Path) -> None:
    matcher = KeywordMatcher(keywords_file)
    assert matcher.match("дефолтный сценарий и арестанты") == []


def test_regex_keyword() -> None:
    matcher = KeywordMatcher(entries=["re:\\bФНС\\b"])
    assert matcher.match("ФНС сообщила о проверке")


def test_set_entries_replaces_list() -> None:
    matcher = KeywordMatcher(entries=["дефолт"])
    assert matcher.match("арест счетов") == []
    matcher.set_entries(["дефолт", "арест"])
    assert matcher.match("арест счетов") == ["арест"]
    assert matcher.match("дефолт эмитента") == ["дефолт"]


def test_normalize_phrase_ignores_case_and_spaces() -> None:
    assert normalize_phrase("  ФНС   проверка ") == "фнс проверка"


def test_read_keyword_lines(workdir: Path) -> None:
    path = workdir / "kw.txt"
    path.write_text("# комментарий\n\nдефолт\n  арест  \n", encoding="utf-8")
    assert read_keyword_lines(path) == ["дефолт", "арест"]
    assert read_keyword_lines(workdir / "missing.txt") == []


def test_lemmatize_for_search(keywords_file: Path) -> None:
    matcher = KeywordMatcher(keywords_file)
    assert matcher.lemmatize_tokens("Технические дефолты эмитентов") == [
        "технический",
        "дефолт",
        "эмитент",
    ]
    assert matcher.lemmatize("ФНС арестовала счета") == "фнс арестовать счёт"

def test_regex_length_and_count_limits() -> None:
    long_regex = "re:" + "a" * 600
    entries = [long_regex, "АВО"] + [f"re:x{index}" for index in range(60)]
    matcher = KeywordMatcher(entries=entries)
    labels = matcher.labels()
    assert long_regex not in labels
    regex_labels = [label for label in labels if label.startswith("re:")]
    assert len(regex_labels) == 50
    assert "АВО" in labels
