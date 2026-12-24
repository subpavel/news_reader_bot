"""Опциональная тональность упоминаний: провайдеры, правила, предохранитель.

CLI:
    python -m code.sentiment --reclassify --since 30d --provider llm
    python -m code.sentiment --evaluate labels.csv
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import importlib.util
import json
import logging
import os
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiohttp

from .config import ConfigError, AppSettings, load_settings
from .models import NewsItem
from .net import build_ssl_context
from .report import parse_since
from .storage import Storage, iso, utcnow

logger = logging.getLogger(__name__)

TARGET = "АВО"
POSITIVE_WORDS = re.compile(
    r"поддерж\w*|одобр\w*|поздрав\w*|поблагодар\w*|призна\w+ заслуг|"
    r"защит\w*|в поддержку|конструктивн\w+ предложен\w*|высоко оцени\w*",
    re.IGNORECASE,
)
NEGATIVE_WORDS = re.compile(
    r"критик\w*|раскритик\w*|обвин\w*|скандал\w*|претенз\w*|провал\w*|"
    r"мошенн\w*|обман\w*|негативн\w*|возмущ\w*|жалоб\w*|дискредит\w*",
    re.IGNORECASE,
)


class SentimentProviderError(RuntimeError):
    pass


@dataclass
class RawSentiment:
    probabilities: dict[str, float] = field(default_factory=dict)
    confidence: float | None = None
    relevant: float | None = None
    cost_rub: float | None = None
    raw: str = ""
    evidence: str = ""


def _as_prob(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number > 1.0 and number <= 100.0:
        number /= 100.0
    return max(0.0, min(1.0, number))


def _dig(data: Any, *keys: str) -> Any:
    current = data
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def _first_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, dict):
        for key in ("value", "probability", "noul", "score", "confidence"):
            if key in value:
                found = _first_number(value[key])
                if found is not None:
                    return found
        for inner in value.values():
            found = _first_number(inner)
            if found is not None:
                return found
    return None


def _first_str(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("value", "choice", "label", "answer"):
            inner = value.get(key)
            if isinstance(inner, str):
                return inner
        for inner in value.values():
            found = _first_str(inner)
            if found:
                return found
    return None


def _normalize_probs(raw: Any) -> dict[str, float]:
    probs: dict[str, float] = {}
    if isinstance(raw, dict):
        for key in ("positive", "neutral", "negative"):
            value = _as_prob(raw.get(key))
            if value is not None:
                probs[key] = value
    return probs


def _ensure_probs(sentiment: str | None, confidence: float | None, probs: dict[str, float]) -> dict[str, float]:
    if probs:
        return probs
    label = (sentiment or "neutral").lower()
    if label not in {"positive", "neutral", "negative"}:
        label = "neutral"
    conf = _as_prob(confidence) or 0.5
    rest = max(0.0, (1.0 - conf) / 2)
    return {
        key: (conf if key == label else rest)
        for key in ("positive", "neutral", "negative")
    }


def parse_jev_response(data: dict[str, Any]) -> tuple[RawSentiment, str | None]:
    answers = data.get("answers") if isinstance(data, dict) else {}
    relevant = _first_number(_dig(answers, "is_relevant", "noul"))
    sentiment_node = _dig(answers, "sentiment") or {}
    probs_raw = _dig(sentiment_node, "probabilities")
    probs = _normalize_probs(probs_raw)
    choice = _first_str(_dig(sentiment_node, "choice"))
    confidence = _first_number(_dig(sentiment_node, "confidence"))
    probs = _ensure_probs(choice, confidence, probs)
    cost = _first_number(_dig(data, "usage", "cost_rub"))
    return (
        RawSentiment(
            probabilities=probs,
            confidence=confidence,
            relevant=relevant,
            cost_rub=cost,
            raw=json.dumps(data, ensure_ascii=False)[:30000],
        ),
        choice,
    )


def parse_llm_content(content: str) -> RawSentiment:
    text = (content or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SentimentProviderError(f"LLM вернул не JSON: {text[:160]!r}") from exc
    if not isinstance(data, dict):
        raise SentimentProviderError("LLM вернул не JSON-объект")
    probs = _normalize_probs(data.get("probabilities"))
    sentiment = str(data.get("sentiment") or "").lower()
    if sentiment not in {"positive", "neutral", "negative"}:
        sentiment = "neutral"
    confidence = _as_prob(data.get("confidence"))
    probs = _ensure_probs(sentiment, confidence, probs)
    relevant_value = data.get("relevant")
    relevant = _first_number(relevant_value)
    if relevant is None and isinstance(relevant_value, str):
        relevant = 1.0 if relevant_value.lower() in {"true", "yes", "1", "да"} else 0.0
    return RawSentiment(
        probabilities=probs,
        confidence=confidence,
        relevant=relevant,
        raw=json.dumps(data, ensure_ascii=False)[:30000],
        evidence=str(data.get("evidence") or "")[:1000],
    )


def map_label_probabilities(
    id2label: dict[Any, Any], probabilities: list[float]
) -> dict[str, float]:
    """Приводит выходы модели к меткам positive/neutral/negative."""
    result: dict[str, float] = {}
    for index, probability in enumerate(probabilities):
        label = id2label.get(index)
        if label is None:
            label = id2label.get(str(index), str(index))
        key = str(label).strip().lower()
        if key not in {"positive", "neutral", "negative"}:
            raise SentimentProviderError(
                f"FinRuBERT: неизвестная метка модели {label!r}"
            )
        result[key] = float(probability)
    missing = {"positive", "neutral", "negative"} - result.keys()
    if missing:
        raise SentimentProviderError(
            "FinRuBERT: в модели нет меток " + ", ".join(sorted(missing))
        )
    return result


def decide_sentiment(raw: RawSentiment, settings: AppSettings) -> dict[str, Any]:
    probs = {key: float(raw.probabilities.get(key) or 0.0) for key in ("positive", "neutral", "negative")}
    max_prob = max(probs.values()) if probs else 0.0
    relevant = raw.relevant if raw.relevant is not None else 1.0
    confidence = raw.confidence if raw.confidence is not None else max_prob
    if relevant < settings.sentiment_min_relevance:
        return {
            "sentiment": "unknown",
            "needs_review": False,
            "confidence": confidence,
            "probabilities": probs,
            "relevant": relevant,
        }
    if probs["negative"] >= settings.sentiment_neg_threshold:
        sentiment = "negative"
    elif probs["positive"] >= settings.sentiment_pos_threshold:
        sentiment = "positive"
    else:
        sentiment = "neutral"
    needs_review = False
    if max_prob < settings.sentiment_review_zone:
        # Неуверенный ответ — просто нейтральный, без пугающей пометки
        # «на проверке»: нейтральность здесь и есть корректный результат.
        sentiment = "neutral"
    return {
        "sentiment": sentiment,
        "needs_review": needs_review,
        "confidence": confidence,
        "probabilities": probs,
        "relevant": relevant,
    }


# ---------------------------------------------------------------------------
# Провайдеры


class BaseProvider:
    name = "base"

    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings

    @property
    def model(self) -> str:
        return ""

    def ready(self) -> bool:
        return True

    async def classify(self, state: dict[str, Any], session: aiohttp.ClientSession) -> RawSentiment:
        raise NotImplementedError

    def retries(self) -> int:
        return 0


class JevProvider(BaseProvider):
    name = "jev"

    @property
    def model(self) -> str:
        return self.settings.jev_model

    def ready(self) -> bool:
        return bool(self.settings.jev_base_url and self.settings.jev_api_key)

    def retries(self) -> int:
        return max(0, self.settings.jev_max_retries)

    async def classify(self, state: dict[str, Any], session: aiohttp.ClientSession) -> RawSentiment:
        payload = {
            "model": self.settings.jev_model,
            "state": state,
            "questions": {
                "is_relevant": {
                    "type": "noul",
                    "instructions": "Текст содержит упоминание организации АВО, а не другого субъекта?",
                },
                "sentiment": {
                    "type": "choice",
                    "instructions": (
                        "Тональность упоминания АВО по отношению к самой организации, "
                        "а не к рынку или другим лицам. neutral — если явной оценки АВО "
                        "нет или оценки сбалансированы."
                    ),
                    "criteria": {
                        "positive": "Поддержка, одобрение, признание заслуг, конструктивное предложение в адрес АВО",
                        "neutral": "Факт, цитата, повестка, упоминание без оценки АВО",
                        "negative": "Критика, обвинения, скандал, претензии, провал, негативная оценка АВО",
                    },
                },
                "importance": {
                    "type": "score",
                    "instructions": "Насколько важно упоминание для АВО?",
                    "criteria": ["Фоновое упоминание", "Заметное упоминание", "Требует реакции"],
                },
            },
        }
        headers = {
            "Authorization": f"Bearer {self.settings.jev_api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        timeout = aiohttp.ClientTimeout(total=self.settings.jev_timeout_sec)
        async with session.post(
            self.settings.jev_base_url, json=payload, headers=headers, timeout=timeout
        ) as response:
            body = await response.text()
            if response.status >= 400:
                raise SentimentProviderError(
                    f"Jev HTTP {response.status}: {body[:200]}"
                )
        try:
            data = json.loads(body)
        except json.JSONDecodeError as exc:
            raise SentimentProviderError(f"Jev вернул не JSON: {body[:200]!r}") from exc
        if not isinstance(data, dict):
            raise SentimentProviderError("Jev вернул не объект")
        raw, _ = parse_jev_response(data)
        return raw


class LlmProvider(BaseProvider):
    name = "llm"

    @property
    def model(self) -> str:
        return self.settings.llm_model

    def ready(self) -> bool:
        return bool(self.settings.llm_base_url and self.settings.llm_model)

    def retries(self) -> int:
        return max(0, self.settings.llm_max_retries)

    async def classify(self, state: dict[str, Any], session: aiohttp.ClientSession) -> RawSentiment:
        url = self.settings.llm_base_url.rstrip("/")
        if not url.endswith("/chat/completions"):
            url += "/chat/completions"
        prompt = (
            "Оцени тональность упоминания организации АВО в тексте. "
            "Оценивай отношение именно к АВО, а не к рынку или другим лицам. "
            "Верни строго JSON: {\"relevant\": true|false, \"sentiment\": "
            "\"positive\"|\"neutral\"|\"negative\", \"confidence\": 0..1, "
            "\"probabilities\": {\"positive\": 0..1, \"neutral\": 0..1, "
            "\"negative\": 0..1}, \"evidence\": \"краткая цитата\"}. "
            "neutral — если явной оценки АВО нет или оценки сбалансированы."
        )
        payload = {
            "model": self.settings.llm_model,
            "temperature": self.settings.llm_temperature,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": prompt},
                {
                    "role": "user",
                    "content": json.dumps(state, ensure_ascii=False),
                },
            ],
        }
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.settings.llm_api_key:
            headers["Authorization"] = f"Bearer {self.settings.llm_api_key}"
        timeout = aiohttp.ClientTimeout(total=self.settings.llm_timeout_sec)
        async with session.post(url, json=payload, headers=headers, timeout=timeout) as response:
            body = await response.text()
            if response.status >= 400:
                raise SentimentProviderError(f"LLM HTTP {response.status}: {body[:200]}")
        try:
            data = json.loads(body)
            content = data["choices"][0]["message"]["content"]
        except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
            raise SentimentProviderError(f"LLM: неожиданный ответ: {body[:200]!r}") from exc
        raw = parse_llm_content(str(content))
        usage = data.get("usage") if isinstance(data, dict) else None
        if isinstance(usage, dict) and raw.cost_rub is None:
            raw.cost_rub = None  # стоимость не документирована — не выдумываем
        return raw


class RuleProvider(BaseProvider):
    name = "rule"

    def __init__(self, settings: AppSettings) -> None:
        super().__init__(settings)
        try:
            visible = settings.rule_positive_words.strip() or r"(?!)"
            negative = settings.rule_negative_words.strip() or r"(?!)"
            self._positive = re.compile(visible, re.IGNORECASE)
            self._negative = re.compile(negative, re.IGNORECASE)
        except re.error as exc:
            raise SentimentProviderError(
                f"Rule: некорректное регулярное выражение: {exc}"
            ) from exc

    @property
    def model(self) -> str:
        return "rule-v1"

    def ready(self) -> bool:
        return True

    async def classify(self, state: dict[str, Any], session: aiohttp.ClientSession) -> RawSentiment:
        text = " ".join(
            str(state.get(key) or "") for key in ("title", "text")
        )
        positive = bool(self._positive.search(text))
        negative = bool(self._negative.search(text))
        if negative and not positive:
            probabilities = {"positive": 0.1, "neutral": 0.2, "negative": 0.7}
            confidence = 0.7
            evidence = "негативные маркеры"
        elif positive and not negative:
            probabilities = {"positive": 0.7, "neutral": 0.2, "negative": 0.1}
            confidence = 0.7
            evidence = "позитивные маркеры"
        else:
            probabilities = {"positive": 0.2, "neutral": 0.6, "negative": 0.2}
            confidence = 0.6
            evidence = "нейтрально/смешанно"
        return RawSentiment(
            probabilities=probabilities,
            confidence=confidence,
            relevant=1.0,
            raw=json.dumps(
                {"probabilities": probabilities, "evidence": evidence}, ensure_ascii=False
            ),
            evidence=evidence,
        )


class FinRuBertProvider(BaseProvider):
    """Локальная модель apkonsta/finrubert (Apache-2.0): тональность финтекста."""

    name = "finrubert"

    def __init__(self, settings: AppSettings) -> None:
        super().__init__(settings)
        self._tokenizer = None
        self._model = None
        self._device = "cpu"
        self._load_lock = threading.Lock()
        self._infer_lock = threading.Lock()

    @property
    def model(self) -> str:
        return self.settings.hf_model

    def ready(self) -> bool:
        return provider_ready("finrubert", self.settings)

    def retries(self) -> int:
        return 0

    def _load(self) -> None:
        with self._load_lock:
            if self._model is not None and self._tokenizer is not None:
                return
            reference, is_local = resolve_hf_model(self.settings)
            if not reference:
                raise SentimentProviderError("FinRuBERT: HF_MODEL не задан")
            if not is_local:
                # Никакого скачивания из Hugging Face: разрешена только
                # существующая локальная папка с файлами модели.
                raise SentimentProviderError(
                    "Локальная модель не найдена: "
                    f"{self.settings.resolve_path(self.settings.hf_model)}. "
                    "Скачивание из Hugging Face отключено."
                )
            # Жёстко отключаем сетевые обращения к Hugging Face.
            os.environ["HF_HUB_OFFLINE"] = "1"
            os.environ["TRANSFORMERS_OFFLINE"] = "1"
            os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
            try:
                from transformers import AutoModelForSequenceClassification, AutoTokenizer
            except Exception as exc:  # pragma: no cover - зависит от окружения
                raise SentimentProviderError(
                    "FinRuBERT недоступна: установите torch и transformers "
                    "(pip install -r materials/requirements-ml.txt)"
                ) from exc
            kwargs: dict[str, Any] = {"local_files_only": True}
            try:
                logger.info(
                    "Загружаю локальную модель %s (device=%s, offline=True)…",
                    reference,
                    self.settings.hf_device,
                )
                tokenizer = AutoTokenizer.from_pretrained(reference, **kwargs)
                model = AutoModelForSequenceClassification.from_pretrained(
                    reference, **kwargs
                )
                device = str(self.settings.hf_device or "cpu")
                model.to(device)
                model.eval()
                self._tokenizer = tokenizer
                self._model = model
                self._device = device
                logger.info("FinRuBERT загружена (device=%s)", device)
            except Exception as exc:
                raise SentimentProviderError(
                    f"FinRuBERT не загружена: {type(exc).__name__}: {exc}"
                ) from exc

    def _classify_sync(self, text: str) -> RawSentiment:
        self._load()
        import torch

        tokenizer = self._tokenizer
        model = self._model
        with self._infer_lock:
            try:
                inputs = tokenizer(
                    text,
                    return_tensors="pt",
                    truncation=True,
                    max_length=self.settings.hf_max_length,
                )
                if self._device != "cpu":
                    inputs = {
                        key: value.to(self._device) for key, value in inputs.items()
                    }
                with torch.no_grad():
                    logits = model(**inputs).logits[0]
                probabilities = torch.softmax(logits, dim=-1).tolist()
            except Exception as exc:
                raise SentimentProviderError(
                    f"Ошибка инференса FinRuBERT: {type(exc).__name__}: {exc}"
                ) from exc
        ids = getattr(model.config, "id2label", {}) or {}
        mapped = map_label_probabilities(ids, probabilities)
        confidence = max(mapped.values())
        best = max(mapped, key=mapped.get)
        return RawSentiment(
            probabilities=mapped,
            confidence=confidence,
            relevant=1.0,
            cost_rub=0.0,
            raw=json.dumps({"probabilities": mapped, "labels": ids}, ensure_ascii=False)[
                :30000
            ],
            evidence=f"finrubert:{best}",
        )

    async def classify(
        self, state: dict[str, Any], session: aiohttp.ClientSession
    ) -> RawSentiment:
        text = " ".join(
            str(state.get(key) or "") for key in ("title", "text")
        ).strip()
        if not text:
            raise SentimentProviderError("FinRuBERT: пустой текст")
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._classify_sync, text),
                timeout=float(self.settings.hf_timeout_sec),
            )
        except TimeoutError as exc:
            raise SentimentProviderError(
                f"FinRuBERT: превышен таймаут {self.settings.hf_timeout_sec} с"
            ) from exc


PROVIDER_CLASSES: dict[str, type[BaseProvider]] = {
    "jev": JevProvider,
    "llm": LlmProvider,
    "rule": RuleProvider,
    "finrubert": FinRuBertProvider,
}


def _row_to_item(row: dict[str, Any]) -> NewsItem:
    published = row.get("published_at") or row.get("found_at")
    parsed = None
    if published:
        try:
            parsed = datetime.fromisoformat(str(published))
        except ValueError:
            parsed = None
    return NewsItem(
        source_id=str(row["source_id"]),
        source_title=str(row.get("source_title") or row["source_id"]),
        source_kind=str(row.get("source_kind") or ""),
        uid=str(row["uid"]),
        title=str(row.get("title") or ""),
        text=str(row.get("text") or ""),
        author=str(row.get("author") or ""),
        url=row.get("url"),
        published_at=parsed,
        matched=list(row.get("matched") or []),
    )


def build_state(item: NewsItem, matched: list[str], settings: AppSettings) -> dict[str, Any]:
    haystack = "\n".join(part for part in (item.title, item.text) if part)
    needle = matched[0] if matched else ""
    index = haystack.casefold().find(needle.casefold()) if needle else -1
    max_chars = max(100, settings.sentiment_max_chars)
    if index < 0:
        fragment = haystack[:max_chars]
    else:
        start = max(0, index - 500)
        fragment = haystack[start : start + max_chars]
    return {
        "source": item.source_title,
        "author": item.author,
        "title": item.title,
        "text": fragment,
        "target": TARGET,
    }


SENTIMENT_OVERRIDE_KEYS = (
    "sentiment_enabled",
    "sentiment_mode",
    "sentiment_provider",
    "sentiment_fallback_chain",
    "sentiment_min_relevance",
    "sentiment_neg_threshold",
    "sentiment_pos_threshold",
    "sentiment_review_zone",
    "sentiment_max_chars",
    "sentiment_breaker_fails",
    "sentiment_breaker_pause_sec",
    # Параметры Jev (AITUNNEL).
    "jev_base_url",
    "jev_api_key",
    "jev_model",
    "jev_timeout_sec",
    "jev_max_retries",
    # Параметры OpenAI-совместимого LLM.
    "llm_base_url",
    "llm_api_key",
    "llm_model",
    "llm_temperature",
    "llm_timeout_sec",
    "llm_max_retries",
    # Параметры локальной FinRuBERT.
    "hf_model",
    "hf_device",
    "hf_max_length",
    "hf_timeout_sec",
    # Параметры словарного rule.
    "rule_positive_words",
    "rule_negative_words",
)


def parse_user_overrides(raw: dict[str, str]) -> dict[str, Any]:
    """Декодирует JSON-значения личных настроек из таблицы user_settings."""
    overrides: dict[str, Any] = {}
    for key in SENTIMENT_OVERRIDE_KEYS:
        if key not in raw:
            continue
        try:
            overrides[key] = json.loads(raw[key])
        except (TypeError, json.JSONDecodeError):
            logger.warning("Некорректное значение личной настройки %s: %r", key, raw[key])
    return overrides


async def user_effective_settings(
    base: AppSettings, storage: Storage, user_id: int
) -> AppSettings:
    """Настройки приложения с учётом личных переопределений пользователя."""
    overrides = parse_user_overrides(await storage.get_user_settings(user_id))
    if not overrides:
        return base
    try:
        return AppSettings.model_validate({**base.model_dump(), **overrides})
    except Exception:
        logger.exception(
            "Некорректные личные настройки тональности пользователя %s", user_id
        )
        return base


def _rule_regexes_valid(settings: AppSettings) -> bool:
    try:
        re.compile(settings.rule_positive_words or r"(?!)")
        re.compile(settings.rule_negative_words or r"(?!)")
        return True
    except re.error:
        return False


def resolve_hf_model(settings: AppSettings) -> tuple[str, bool]:
    """Возвращает (источник модели, является ли он локальной папкой)."""
    reference = (settings.hf_model or "").strip()
    if not reference:
        return "", False
    path = settings.resolve_path(reference)
    if path.is_dir():
        return str(path), True
    return reference, False


def provider_ready(name: str, settings: AppSettings) -> bool:
    if name == "finrubert":
        if (
            importlib.util.find_spec("torch") is None
            or importlib.util.find_spec("transformers") is None
        ):
            return False
        reference, is_local = resolve_hf_model(settings)
        return bool(reference and is_local)
    if name == "jev":
        return bool(settings.jev_base_url and settings.jev_api_key)
    if name == "llm":
        return bool(settings.llm_base_url and settings.llm_model)
    if name == "rule":
        return _rule_regexes_valid(settings)
    return name in {"manual", "none"}


def provider_availability(settings: AppSettings) -> dict[str, dict[str, Any]]:
    """Доступность провайдеров/моделей для выбора в веб-кабинете."""
    ml_installed = (
        importlib.util.find_spec("torch") is not None
        and importlib.util.find_spec("transformers") is not None
    )
    jev_ready = provider_ready("jev", settings)
    llm_ready = provider_ready("llm", settings)
    rule_ready = provider_ready("rule", settings)
    hf_reference, hf_local = resolve_hf_model(settings)
    if not hf_reference:
        hf_reason = "HF_MODEL не задан"
    elif not ml_installed:
        hf_reason = "нужны torch/transformers (materials/requirements-ml.txt)"
    elif not hf_local:
        hf_reason = (
            "локальная модель не найдена: "
            f"{settings.resolve_path(settings.hf_model)}; скачивание отключено"
        )
    else:
        hf_reason = "локальная папка модели найдена"
    return {
        "finrubert": {
            "label": f"FinRuBERT (локальная модель {settings.hf_model})",
            "ready": provider_ready("finrubert", settings),
            "reason": hf_reason,
        },
        "rule": {
            "label": "Rule (словарная эвристика)",
            "ready": rule_ready,
            "reason": (
                "работает без внешних сервисов"
                if rule_ready
                else "некорректное регулярное выражение в шаблонах"
            ),
        },
        "jev": {
            "label": f"Jev (AITUNNEL, {settings.jev_model})",
            "ready": jev_ready,
            "reason": (
                "JEV_BASE_URL и JEV_API_KEY заданы"
                if jev_ready
                else "нужны JEV_BASE_URL и JEV_API_KEY"
            ),
        },
        "llm": {
            "label": f"LLM (OpenAI-совместимый, {settings.llm_model or 'модель не задана'})",
            "ready": llm_ready,
            "reason": (
                "LLM_BASE_URL и LLM_MODEL заданы"
                if llm_ready
                else "нужны LLM_BASE_URL и LLM_MODEL"
            ),
        },
        "manual": {
            "label": "Manual (только ручная разметка)",
            "ready": True,
            "reason": "автоматической классификации нет",
        },
        "none": {
            "label": "None (тональность выключена)",
            "ready": True,
            "reason": "слой отключён",
        },
    }


class SentimentService:
    """Классификация и запись тональности с цепочкой провайдеров и предохранителем."""

    def __init__(
        self,
        settings: AppSettings,
        storage: Storage,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self._session = session
        self._own_session = False
        self._provider_cache: dict[tuple[Any, ...], BaseProvider] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._breaker: dict[tuple[Any, ...], dict[str, float]] = {}

    def _provider_key(self, name: str, settings: AppSettings) -> tuple[Any, ...]:
        if name == "jev":
            return (
                name,
                settings.jev_base_url,
                settings.jev_api_key,
                settings.jev_model,
                settings.jev_timeout_sec,
                settings.jev_max_retries,
            )
        if name == "llm":
            return (
                name,
                settings.llm_base_url,
                settings.llm_api_key,
                settings.llm_model,
                settings.llm_temperature,
                settings.llm_timeout_sec,
                settings.llm_max_retries,
            )
        if name == "finrubert":
            return (
                name,
                settings.hf_model,
                settings.hf_device,
                settings.hf_max_length,
                settings.hf_timeout_sec,
            )
        if name == "rule":
            return (
                name,
                settings.rule_positive_words,
                settings.rule_negative_words,
            )
        return (name,)

    def _provider_for(self, name: str, settings: AppSettings) -> BaseProvider:
        key = self._provider_key(name, settings)
        provider = self._provider_cache.get(key)
        if provider is None:
            provider = PROVIDER_CLASSES[name](settings)
            self._provider_cache[key] = provider
        return provider

    @property
    def enabled(self) -> bool:
        """Глобальный признак (настройки из .env), без личных переопределений."""
        return (
            self.settings.sentiment_enabled
            and self.settings.sentiment_mode != "off"
            and self.settings.sentiment_provider not in {"none", "manual"}
        )

    @property
    def show_in_tables(self) -> bool:
        return self.enabled and self.settings.sentiment_mode == "active"

    async def settings_for(self, user_id: int | None) -> AppSettings:
        if user_id is None:
            return self.settings
        return await user_effective_settings(self.settings, self.storage, user_id)

    async def enabled_for(self, user_id: int) -> bool:
        effective = await self.settings_for(user_id)
        return (
            effective.sentiment_enabled
            and effective.sentiment_mode != "off"
            and effective.sentiment_provider not in {"none", "manual"}
        )

    async def start(self) -> None:
        if self._session is None:
            self._own_session = True
            self._session = aiohttp.ClientSession(
                headers={"User-Agent": self.settings.user_agent},
                connector=aiohttp.TCPConnector(ssl=build_ssl_context()),
            )

    async def close(self) -> None:
        if self._own_session and self._session is not None:
            await self._session.close()
            self._session = None
            self._own_session = False

    # --- предохранитель ------------------------------------------------

    def _breaker_open(self, provider: tuple[Any, ...]) -> bool:
        state = self._breaker.get(provider)
        if not state:
            return False
        if time.monotonic() < state.get("until", 0.0):
            return True
        self._breaker.pop(provider, None)
        return False

    def _breaker_success(self, provider: tuple[Any, ...]) -> None:
        self._breaker.pop(provider, None)

    def _breaker_fail(
        self, provider: tuple[Any, ...], settings: AppSettings | None = None
    ) -> None:
        current = settings or self.settings
        state = self._breaker.setdefault(provider, {"fails": 0.0, "until": 0.0})
        state["fails"] += 1.0
        if state["fails"] >= max(1, current.sentiment_breaker_fails):
            state["until"] = time.monotonic() + current.sentiment_breaker_pause_sec
            state["fails"] = 0.0
            logger.warning(
                "Провайдер тональности %s поставлен на паузу на %s с",
                provider,
                current.sentiment_breaker_pause_sec,
            )

    # --- цепочка -------------------------------------------------------

    def _chain(self, settings: AppSettings | None = None) -> list[str]:
        current = settings or self.settings
        primary = current.sentiment_provider
        chain: list[str] = []
        if primary not in {"manual", "none"}:
            chain.append(primary)
        for part in current.sentiment_fallback_chain.split(","):
            name = part.strip()
            if name and name not in chain:
                chain.append(name)
        result: list[str] = []
        for name in chain:
            if name in {"manual", "none"}:
                continue
            if name in PROVIDER_CLASSES and provider_ready(name, current):
                result.append(name)
        return result

    async def _classify_raw(
        self, state: dict[str, Any], settings: AppSettings | None = None
    ) -> tuple[RawSentiment | None, str | None]:
        current = settings or self.settings
        session = self._session
        if session is None:
            await self.start()
            session = self._session
        assert session is not None
        for name in self._chain(current):
            key = self._provider_key(name, current)
            if self._breaker_open(key):
                logger.info("Провайдер тональности %s на паузе (предохранитель)", name)
                continue
            try:
                provider = self._provider_for(name, current)
            except Exception as exc:
                self._breaker_fail(key, current)
                logger.warning("Провайдер тональности %s не инициализирован: %s", name, exc)
                continue
            attempts = provider.retries() + 1
            for attempt in range(attempts):
                try:
                    raw = await provider.classify(state, session)
                    self._breaker_success(key)
                    return raw, name
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._breaker_fail(key, current)
                    if attempt + 1 < attempts:
                        await asyncio.sleep(min(2 * (attempt + 1), 10))
                    else:
                        logger.warning("Провайдер тональности %s недоступен: %s", name, exc)
        return None, None

    def _provider_model(self, provider: str, settings: AppSettings | None = None) -> str:
        current = settings or self.settings
        return {
            "jev": current.jev_model,
            "llm": current.llm_model,
            "finrubert": current.hf_model,
            "rule": "rule-v1",
        }.get(provider, "")

    def _fields_from_existing(self, existing: dict[str, Any]) -> dict[str, Any]:
        return {
            "sentiment": existing.get("sentiment"),
            "sentiment_p_positive": existing.get("sentiment_p_positive"),
            "sentiment_p_neutral": existing.get("sentiment_p_neutral"),
            "sentiment_p_negative": existing.get("sentiment_p_negative"),
            "sentiment_confidence": existing.get("sentiment_confidence"),
            "sentiment_relevant_p": existing.get("sentiment_relevant_p"),
            "sentiment_source": existing.get("sentiment_source"),
            "sentiment_provider": existing.get("sentiment_provider"),
            "sentiment_model": existing.get("sentiment_model"),
            "sentiment_prompt_version": existing.get("sentiment_prompt_version"),
            "sentiment_raw": existing.get("sentiment_raw"),
            "sentiment_cost_rub": existing.get("sentiment_cost_rub"),
            "sentiment_at": existing.get("sentiment_at"),
            "sentiment_needs_review": 1 if existing.get("sentiment_needs_review") else 0,
        }

    async def classify(
        self,
        item: NewsItem,
        matched: list[str] | None = None,
        *,
        user_id: int | None = None,
        force: bool = False,
        settings_override: AppSettings | None = None,
    ) -> dict[str, Any]:
        matched = matched if matched is not None else item.matched
        if settings_override is not None:
            effective = settings_override
        elif user_id is not None:
            effective = await self.settings_for(user_id)
        else:
            effective = self.settings
        if (
            not effective.sentiment_enabled
            or effective.sentiment_mode == "off"
            or effective.sentiment_provider in {"none", "manual"}
        ):
            existing = await self.storage.sentiment_for(
                item.source_id, item.uid, user_id
            )
            return existing or {}

        lock_key = f"{user_id}:{item.source_id}:{item.uid}"
        lock = self._locks.setdefault(lock_key, asyncio.Lock())
        async with lock:
            existing = await self.storage.sentiment_for(
                item.source_id, item.uid, user_id
            )
            if existing and existing.get("sentiment_source") == "manual":
                return existing
            if existing and not force and existing.get("sentiment_source"):
                return existing

            state = build_state(item, matched, effective)
            raw, used = await self._classify_raw(state, effective)
            now = iso(utcnow())
            if raw is None:
                provider = effective.sentiment_provider
                fields: dict[str, Any] = {
                    "sentiment": "unknown",
                    "sentiment_p_positive": None,
                    "sentiment_p_neutral": None,
                    "sentiment_p_negative": None,
                    "sentiment_confidence": None,
                    "sentiment_relevant_p": None,
                    "sentiment_source": provider,
                    "sentiment_provider": provider,
                    "sentiment_model": self._provider_model(provider, effective),
                    "sentiment_prompt_version": effective.sentiment_prompt_version,
                    "sentiment_raw": json.dumps(
                        {"error": "все провайдеры недоступны"}, ensure_ascii=False
                    ),
                    "sentiment_cost_rub": None,
                    "sentiment_at": now,
                    "sentiment_needs_review": 0,
                }
            else:
                decision = decide_sentiment(raw, effective)
                probabilities = decision["probabilities"]
                provider = used or effective.sentiment_provider
                fields = {
                    "sentiment": decision["sentiment"],
                    "sentiment_p_positive": probabilities.get("positive"),
                    "sentiment_p_neutral": probabilities.get("neutral"),
                    "sentiment_p_negative": probabilities.get("negative"),
                    "sentiment_confidence": decision["confidence"],
                    "sentiment_relevant_p": decision["relevant"],
                    "sentiment_source": provider,
                    "sentiment_provider": provider,
                    "sentiment_model": self._provider_model(provider, effective),
                    "sentiment_prompt_version": effective.sentiment_prompt_version,
                    "sentiment_raw": raw.raw,
                    "sentiment_cost_rub": raw.cost_rub,
                    "sentiment_at": now,
                    "sentiment_needs_review": 1 if decision["needs_review"] else 0,
                }
            if user_id is not None:
                await self.storage.update_sentiment_for_user(
                    user_id, item.source_id, item.uid, fields
                )
            else:
                await self.storage.update_sentiment(item.source_id, item.uid, fields)
            return fields

    async def process_pending(self, limit: int = 50) -> int:
        rows = await self.storage.sentiment_pending(limit)
        processed = 0
        for row in rows:
            user_id = int(row["user_id"])
            if not await self.enabled_for(user_id):
                continue
            try:
                await self.classify(
                    _row_to_item(row), row.get("matched"), user_id=user_id
                )
                processed += 1
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover
                logger.exception(
                    "Ошибка тональности для %s:%s (user %s)",
                    row["source_id"],
                    row["uid"],
                    user_id,
                )
        return processed

    async def pending_loop(self, interval: float = 60.0, limit: int = 50) -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                await self.process_pending(limit)
            except asyncio.CancelledError:  # pragma: no cover
                raise
            except Exception:  # pragma: no cover
                logger.exception("Ошибка фоновой обработки тональности")


# ---------------------------------------------------------------------------
# CLI


async def _run_reclassify(args: argparse.Namespace) -> int:
    try:
        settings = load_settings(require_token=False)
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 2
    requested = (args.provider or "").strip().lower()
    if requested and requested not in PROVIDER_CLASSES:
        print(
            "Провайдер должен быть одним из: jev, llm, rule, finrubert",
            file=sys.stderr,
        )
        return 2
    try:
        since = parse_since(args.since)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    since_dt = since or datetime(1970, 1, 1, tzinfo=timezone.utc)
    storage = Storage(settings.database_file)
    await storage.connect()
    service = SentimentService(settings, storage)
    if requested:
        if not provider_ready(requested, settings):
            print(
                f"Провайдер {requested} не настроен: проверьте ключи/URL в .env "
                "(для rule настройки не нужны)",
                file=sys.stderr,
            )
            await storage.close()
            return 2
    await service.start()
    try:
        rows = await storage.sentiment_reclassify_rows(since_dt, limit=args.limit)
        counts: dict[str, int] = {}
        processed = 0
        for row in rows:
            user_id = int(row["user_id"])
            effective = await service.settings_for(user_id)
            effective = effective.model_copy(update={"sentiment_enabled": True})
            if effective.sentiment_mode == "off":
                effective = effective.model_copy(update={"sentiment_mode": "shadow"})
            if requested:
                effective = effective.model_copy(
                    update={"sentiment_provider": requested}
                )
            if effective.sentiment_provider in {"none", "manual"}:
                continue
            provider_name = effective.sentiment_provider
            model = service._provider_model(provider_name, effective)
            prompt_version = effective.sentiment_prompt_version
            if (
                not args.force
                and row.get("sentiment_source")
                and row.get("sentiment") not in {None, "unknown"}
                and row.get("sentiment_provider") == provider_name
                and row.get("sentiment_model") == model
                and row.get("sentiment_prompt_version") == prompt_version
            ):
                continue
            item = _row_to_item(row)
            result = await service.classify(
                item,
                row.get("matched"),
                user_id=user_id,
                force=True,
                settings_override=effective,
            )
            processed += 1
            label = str(result.get("sentiment") or "unknown")
            counts[label] = counts.get(label, 0) + 1
        provider_label = requested or "настройки пользователей"
        print(f"Обработано: {processed}; провайдер: {provider_label}")
        print("Итог: " + ", ".join(f"{key}={value}" for key, value in sorted(counts.items())))
    finally:
        await service.close()
        await storage.close()
    return 0


def _confusion_matrix(pairs: list[tuple[str, str]]) -> dict[str, dict[str, int]]:
    matrix: dict[str, dict[str, int]] = {}
    for true, predicted in pairs:
        matrix.setdefault(true, {})
        matrix[true][predicted] = matrix[true].get(predicted, 0) + 1
    return matrix


def _metrics(pairs: list[tuple[str, str]]) -> dict[str, Any]:
    classes = sorted({true for true, _ in pairs} | {pred for _, pred in pairs})
    total = len(pairs)
    correct = sum(1 for true, pred in pairs if true == pred)
    per_class: dict[str, dict[str, float | int]] = {}
    for cls in classes:
        tp = sum(1 for true, pred in pairs if true == cls and pred == cls)
        fp = sum(1 for true, pred in pairs if true != cls and pred == cls)
        fn = sum(1 for true, pred in pairs if true == cls and pred != cls)
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
        per_class[cls] = {
            "precision": round(precision, 3),
            "recall": round(recall, 3),
            "f1": round(f1, 3),
            "support": sum(1 for true, _ in pairs if true == cls),
        }
    macro_f1 = sum(float(v["f1"]) for v in per_class.values()) / len(per_class) if per_class else 0.0
    return {
        "total": total,
        "accuracy": round(correct / total, 4) if total else 0.0,
        "macro_f1": round(macro_f1, 4),
        "per_class": per_class,
        "confusion": _confusion_matrix(pairs),
    }


def _read_labels(path: str) -> list[tuple[str, str]]:
    source = Path(path)
    text = source.read_text(encoding="utf-8-sig")
    rows: list[tuple[str, str]] = []
    if source.suffix.lower() in {".json", ".jsonl"}:
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            uid = str(data.get("uid") or "").strip()
            label = str(data.get("label") or data.get("sentiment") or "").strip().lower()
            if uid and label:
                rows.append((uid, label))
        return rows
    reader = csv.DictReader(text.splitlines(), delimiter=";")
    if reader.fieldnames and len(reader.fieldnames) == 1:
        reader = csv.DictReader(text.splitlines(), delimiter=",")
    for data in reader:
        uid = str(data.get("uid") or "").strip()
        label = str(data.get("label") or data.get("sentiment") or "").strip().lower()
        if uid and label:
            rows.append((uid, label))
    return rows


async def _run_evaluate(args: argparse.Namespace) -> int:
    try:
        settings = load_settings(require_token=False)
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 2
    labels = _read_labels(args.evaluate)
    if not labels:
        print("Не найдено пар uid,label в файле", file=sys.stderr)
        return 2
    storage = Storage(settings.database_file)
    await storage.connect()
    pairs: list[tuple[str, str]] = []
    missing = 0
    try:
        for uid, truth in labels:
            cursor = await storage.db.execute(
                "SELECT sentiment FROM posts WHERE uid = ? AND is_match = 1 "
                "ORDER BY (CASE WHEN sentiment_source = 'manual' THEN 0 ELSE 1 END), id LIMIT 1",
                (uid,),
            )
            row = await cursor.fetchone()
            if row is None or not row["sentiment"]:
                missing += 1
                continue
            pairs.append((truth, str(row["sentiment"])))
    finally:
        await storage.close()
    metrics = _metrics(pairs)
    print(f"Оценено: {len(pairs)}; без метки/пропущено: {missing}")
    print(f"Accuracy: {metrics['accuracy']}; macro F1: {metrics['macro_f1']}")
    for cls, values in metrics["per_class"].items():
        print(
            f"  {cls}: precision={values['precision']} recall={values['recall']} "
            f"f1={values['f1']} support={values['support']}"
        )
    print("Матрица ошибок (true → predicted):")
    for true, cells in metrics["confusion"].items():
        print(f"  {true}: " + ", ".join(f"{pred}={count}" for pred, count in sorted(cells.items())))
    if args.json_output:
        Path(args.json_output).write_text(
            json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Тональность упоминаний")
    parser.add_argument("--reclassify", action="store_true", help="переклассифицировать посты")
    parser.add_argument("--since", default="30d", help="период для --reclassify (30d, 24h, дата, all)")
    parser.add_argument("--provider", help="jev | llm | rule (перекрывает настройку)")
    parser.add_argument("--force", action="store_true", help="обработать даже уже обработанные тем же провайдером")
    parser.add_argument("--limit", type=int, help="максимум постов за запуск")
    parser.add_argument("--evaluate", help="CSV/JSONL с uid,label для оценки качества")
    parser.add_argument("--json-output", help="сохранить метрики оценки в JSON")
    args = parser.parse_args(argv)
    if args.reclassify:
        return asyncio.run(_run_reclassify(args))
    if args.evaluate:
        return asyncio.run(_run_evaluate(args))
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
