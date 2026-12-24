"""Поиск ключевых слов с учётом русской морфологии.

Сами слова хранятся в базе данных (таблица ``user_keywords``); этот модуль
умеет компилировать их в шаблоны и искать в тексте. Файл
``config/keywords.txt`` используется только как стартовый набор для новых
пользователей.

Поддерживаются:

* строки, начинающиеся с ``re:`` — регулярное выражение;
* строки, начинающиеся с ``!`` — слова-исключения: если они встречаются
  в тексте, материал не считается упоминанием (например, «!АВО Капитал»).

Аббревиатуры (одно слово капсом, например «АВО») ищутся с учётом регистра,
иначе случайные слова давали бы ложные срабатывания.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

TOKEN_RE = re.compile(r"[0-9A-Za-zА-Яа-яЁё]+")
COMMENT_PREFIX = "#"
REGEX_PREFIX = "re:"
# Ограничения сложности regex, чтобы шаблон не мог надолго занять поток.
MAX_REGEX_LENGTH = 500
MAX_REGEX_COUNT = 50
EXCLUDE_PREFIX = "!"


def normalize_text(text: str) -> str:
    """Приводит текст к виду, удобному для сравнения."""
    text = text.replace("\u00a0", " ").replace("\u202f", " ")
    text = text.lower().replace("ё", "е")
    return re.sub(r"\s+", " ", text).strip()


def normalize_phrase(text: str) -> str:
    """Нормализованный ключ ключевого слова (для проверки дублей)."""
    return normalize_text(text)


def tokenize(text: str) -> list[str]:
    return TOKEN_RE.findall(normalize_text(text))


def read_keyword_lines(path: Path) -> list[str]:
    """Читает файл-заготовку: одна фраза на строку, ``#`` — комментарий."""
    if not Path(path).is_file():
        return []
    lines: list[str] = []
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith(COMMENT_PREFIX):
            lines.append(line)
    return lines


@dataclass(slots=True)
class _Pattern:
    label: str
    tokens: tuple[str, ...] = ()
    """Леммы в нижнем регистре (для обычных слов)."""
    raw_tokens: tuple[str, ...] = ()
    """Слова как написаны — для аббревиатур, чувствительных к регистру."""
    case_sensitive: bool = False
    regex: re.Pattern[str] | None = None

    @property
    def is_regex(self) -> bool:
        return self.regex is not None


class _Lemmatizer:
    """Обёртка над pymorphy3 с кэшем: разбор одного токена — дорогая операция."""
    def __init__(self) -> None:
        self._morph = None
        self._cache: dict[str, str] = {}
        self.available = False
        try:  # pragma: no cover - зависит от окружения
            import pymorphy3

            self._morph = pymorphy3.MorphAnalyzer()
            self.available = True
        except Exception as exc:  # pragma: no cover
            logger.warning("pymorphy3 недоступен, морфология отключена: %s", exc)

    def lemma(self, token: str) -> str:
        cached = self._cache.get(token)
        if cached is not None:
            return cached
        result = token
        if self._morph is not None:
            try:
                result = self._morph.parse(token)[0].normal_form
            except Exception:  # pragma: no cover
                result = token
        self._cache[token] = result
        return result


_SHARED_LEMMATIZER: _Lemmatizer | None = None


def _get_lemmatizer() -> _Lemmatizer:
    """Один экземпляр pymorphy3 на процесс: у каждого пользователя свой матчер,
    но словарь морфологии общий, иначе память растёт с числом пользователей."""
    global _SHARED_LEMMATIZER
    if _SHARED_LEMMATIZER is None:
        _SHARED_LEMMATIZER = _Lemmatizer()
    return _SHARED_LEMMATIZER


class KeywordMatcher:
    """Хранит скомпилированные ключевые слова и ищет их в тексте."""

    def __init__(
        self,
        path: Path | None = None,
        *,
        entries: Iterable[str] | None = None,
        morphology: bool = True,
        min_token_length: int = 2,
        max_text_chars: int = 20_000,
        case_sensitive_acronyms: bool = True,
    ) -> None:
        self.path = Path(path) if path is not None else None
        self.morphology = morphology
        self.min_token_length = min_token_length
        self.max_text_chars = max_text_chars
        self.case_sensitive_acronyms = case_sensitive_acronyms
        self._lemmatizer = _get_lemmatizer() if morphology else None
        self._patterns: list[_Pattern] = []
        self._exclusions: list[_Pattern] = []
        if entries is None and self.path is not None:
            entries = read_keyword_lines(self.path)
        self.set_entries(entries or [])

    # --- загрузка -----------------------------------------------------

    def set_entries(self, entries: Iterable[str]) -> None:
        """Полностью заменяет набор слов (вызывается после изменений в БД)."""
        patterns: list[_Pattern] = []
        exclusions: list[_Pattern] = []
        regex_count = 0
        for raw in entries:
            line = " ".join(str(raw).split()).strip()
            if not line or line.startswith(COMMENT_PREFIX):
                continue
            is_exclusion = line.startswith(EXCLUDE_PREFIX)
            body = line[len(EXCLUDE_PREFIX):].strip() if is_exclusion else line
            if not body:
                continue
            pattern = self._build_pattern(body)
            if pattern is None:
                continue
            if pattern.is_regex:
                if regex_count >= MAX_REGEX_COUNT:
                    logger.warning(
                        "Слишком много регулярных выражений (максимум %d) — %r пропущено",
                        MAX_REGEX_COUNT,
                        body,
                    )
                    continue
                regex_count += 1
            (exclusions if is_exclusion else patterns).append(pattern)
        self._patterns = patterns
        self._exclusions = exclusions
        logger.info(
            "Ключевые слова загружены: %d фраз, %d исключений",
            len(patterns),
            len(exclusions),
        )

    def _build_pattern(self, body: str) -> _Pattern | None:
        if body.lower().startswith(REGEX_PREFIX):
            source = body[len(REGEX_PREFIX):].strip()
            if not source:
                return None
            if len(source) > MAX_REGEX_LENGTH:
                logger.warning(
                    "Регулярное выражение длиннее %d символов пропущено: %r…",
                    MAX_REGEX_LENGTH,
                    source[:60],
                )
                return None
            try:
                return _Pattern(label=body, regex=re.compile(source, re.IGNORECASE))
            except re.error as exc:
                logger.error("Некорректное регулярное выражение %r: %s", source, exc)
                return None

        raw_tokens = tuple(TOKEN_RE.findall(body))
        if not raw_tokens:
            return None
        if len(raw_tokens) == 1 and len(raw_tokens[0]) < self.min_token_length:
            return None

        case_sensitive = (
            self.case_sensitive_acronyms
            and len(raw_tokens) == 1
            and len(raw_tokens[0]) <= 8
            and raw_tokens[0].isupper()
        )
        lemmas = tuple(self._lemma(token) for token in raw_tokens)
        return _Pattern(
            label=body,
            tokens=lemmas,
            raw_tokens=raw_tokens,
            case_sensitive=case_sensitive,
        )

    def _lemma(self, token: str) -> str:
        lowered = token.lower()
        if self._lemmatizer is not None and self._lemmatizer.available:
            return self._lemmatizer.lemma(lowered)
        return lowered

    # --- поиск --------------------------------------------------------

    def _matches(
        self,
        patterns: list[_Pattern],
        lemmas: list[str],
        raw_tokens: list[str],
        normalized: str,
    ) -> list[str]:
        hits: list[str] = []
        for pattern in patterns:
            if pattern.is_regex:
                if pattern.regex.search(normalized):
                    hits.append(pattern.label)
                continue
            if pattern.case_sensitive:
                sequence = pattern.raw_tokens
                haystack = raw_tokens
            else:
                sequence = pattern.tokens
                haystack = lemmas
            length = len(sequence)
            if not length:
                continue
            first = sequence[0]
            for index, token in enumerate(haystack):
                if token != first:
                    continue
                if length == 1 or haystack[index : index + length] == list(sequence):
                    hits.append(pattern.label)
                    break
        return hits

    def match(self, *texts: str) -> list[str]:
        """Возвращает список сработавших ключевых слов (пустой — нет упоминания)."""
        joined = "\n".join(part for part in texts if part)
        if not joined.strip():
            return []
        joined = joined[: self.max_text_chars]
        raw_tokens = TOKEN_RE.findall(joined)
        lemmas = [self._lemma(token) for token in raw_tokens]
        normalized = normalize_text(joined)
        if self._matches(self._exclusions, lemmas, raw_tokens, normalized):
            return []
        return self._matches(self._patterns, lemmas, raw_tokens, normalized)

    def matches_text(self, text: str) -> list[str]:
        return self.match(text)

    # --- поиск по базе ------------------------------------------------

    def lemmatize_tokens(self, text: str) -> list[str]:
        """Слова текста в нормальной форме — для полнотекстового поиска."""
        text = (text or "")[: self.max_text_chars]
        return [self._lemma(token) for token in TOKEN_RE.findall(text)]

    def lemmatize(self, text: str) -> str:
        """Нормализованный текст: леммы через пробел (хранится в posts.search_text)."""
        return " ".join(self.lemmatize_tokens(text))

    # --- списки -------------------------------------------------------

    def labels(self) -> list[str]:
        return [pattern.label for pattern in self._patterns]

    def exclusion_labels(self) -> list[str]:
        return [pattern.label for pattern in self._exclusions]
