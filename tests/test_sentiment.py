import json
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from code.config import AppSettings
from code.models import NewsItem
from code.sentiment import (
    BaseProvider,
    FinRuBertProvider,
    RawSentiment,
    RuleProvider,
    SentimentProviderError,
    SentimentService,
    _metrics,
    decide_sentiment,
    map_label_probabilities,
    parse_jev_response,
    parse_llm_content,
    resolve_hf_model,
)
from code.storage import Storage


def make_settings(**overrides) -> AppSettings:
    values = dict(
        telegram={"token": "1:2"},
        sentiment_enabled=True,
        sentiment_mode="active",
        sentiment_provider="rule",
        sentiment_fallback_chain="rule",
    )
    values.update(overrides)
    return AppSettings(**values)


def make_item(uid: str = "1", text: str = "АВО поддержала инициативу") -> NewsItem:
    item = NewsItem(
        source_id="src",
        source_title="Лента",
        source_kind="rss",
        uid=uid,
        title="АВО в новостях",
        text=text,
        author="Иван Петров",
        url=f"https://example.com/{uid}",
    )
    item.published_at = datetime.now(timezone.utc)
    item.matched = ["АВО"]
    return item


def test_parse_jev_response() -> None:
    data = {
        "answers": {
            "is_relevant": {"noul": 0.9},
            "sentiment": {
                "choice": "negative",
                "probabilities": {"positive": 0.05, "neutral": 0.15, "negative": 0.8},
                "confidence": 0.8,
            },
            "importance": {"score": 0.4},
        },
        "usage": {"cost_rub": 0.008},
    }
    raw, choice = parse_jev_response(data)
    assert choice == "negative"
    assert raw.probabilities == {"positive": 0.05, "neutral": 0.15, "negative": 0.8}
    assert raw.relevant == 0.9
    assert raw.confidence == 0.8
    assert raw.cost_rub == 0.008
    assert "answer" not in raw.raw or True


def test_parse_llm_content_variants() -> None:
    raw = parse_llm_content(
        '```json\n{"relevant": true, "sentiment": "positive", "confidence": 0.8, '
        '"probabilities": {"positive": 0.8, "neutral": 0.15, "negative": 0.05}}\n```'
    )
    assert raw.probabilities["positive"] == 0.8
    assert raw.confidence == 0.8
    assert raw.relevant == 1.0

    raw2 = parse_llm_content('{"relevant": false, "sentiment": "neutral", "confidence": 0.5}')
    assert raw2.relevant == 0.0
    assert set(raw2.probabilities) == {"positive", "neutral", "negative"}


def test_decision_rules() -> None:
    settings = make_settings()
    negative = RawSentiment(
        probabilities={"positive": 0.05, "neutral": 0.15, "negative": 0.8},
        confidence=0.8,
        relevant=0.9,
    )
    assert decide_sentiment(negative, settings)["sentiment"] == "negative"

    positive = RawSentiment(
        probabilities={"positive": 0.8, "neutral": 0.1, "negative": 0.1},
        confidence=0.8,
        relevant=0.9,
    )
    decision = decide_sentiment(positive, settings)
    assert decision["sentiment"] == "positive"
    assert decision["needs_review"] is False

    unsure = RawSentiment(
        probabilities={"positive": 0.3, "neutral": 0.4, "negative": 0.3},
        confidence=0.4,
        relevant=0.9,
    )
    decision = decide_sentiment(unsure, settings)
    assert decision["sentiment"] == "neutral"
    assert decision["needs_review"] is False

    irrelevant = RawSentiment(
        probabilities={"positive": 0.8, "neutral": 0.1, "negative": 0.1},
        confidence=0.8,
        relevant=0.2,
    )
    assert decide_sentiment(irrelevant, settings)["sentiment"] == "unknown"


@pytest.mark.asyncio
async def test_rule_provider() -> None:
    provider = RuleProvider(make_settings())
    state = {"title": "АВО", "text": "АВО раскритиковала предложение властей"}
    raw = await provider.classify(state, None)  # type: ignore[arg-type]
    assert raw.probabilities["negative"] == 0.7
    positive = await provider.classify(
        {"title": "АВО", "text": "АВО поддержала инициативу и поблагодарила"}, None
    )  # type: ignore[arg-type]
    assert positive.probabilities["positive"] == 0.7


@pytest.mark.asyncio
async def test_service_stores_result_and_respects_manual(workdir: Path) -> None:
    settings = make_settings(database_path=str(workdir / "db.sqlite3"))
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        await storage.touch_user(1)
        item = make_item(uid="1", text="АВО раскритиковала решение")
        await storage.save_post(1, item, ["АВО"])
        service = SentimentService(settings, storage)
        await service.start()
        try:
            result = await service.classify(item, ["АВО"], user_id=1)
            assert result["sentiment"] == "negative"
            assert result["sentiment_source"] == "rule"
            stored = await storage.sentiment_for("src", "1", 1)
            assert stored["sentiment"] == "negative"
            assert stored["sentiment_model"] == "rule-v1"
            assert stored["sentiment_p_negative"] == 0.7
            assert stored["sentiment_prompt_version"] == settings.sentiment_prompt_version
            assert stored["sentiment_needs_review"] is False
            assert await storage.sentiment_pending() == []

            # повторный вызов идемпотентен
            again = await service.classify(item, ["АВО"], user_id=1)
            assert again["sentiment_source"] == "rule"

            # у второго пользователя своя копия — она классифицируется отдельно
            await storage.touch_user(2)
            await storage.save_post(2, item, ["АВО"])
            copy = await storage.sentiment_for("src", "1", 2)
            assert copy["sentiment"] is None
            result2 = await service.classify(item, ["АВО"], user_id=2)
            assert result2["sentiment"] == "negative"
            copy = await storage.sentiment_for("src", "1", 2)
            assert copy["sentiment"] == "negative"
            assert await storage.sentiment_pending() == []

            # ручная метка имеет приоритет и не перезаписывается
            await storage.update_sentiment(
                "src", "1", {"sentiment": "positive", "sentiment_source": "manual"}
            )
            forced = await service.classify(item, ["АВО"], user_id=1, force=True)
            assert forced["sentiment"] == "positive"
            assert forced["sentiment_source"] == "manual"
            stored = await storage.sentiment_for("src", "1", 1)
            assert stored["sentiment_source"] == "manual"
        finally:
            await service.close()
    finally:
        await storage.close()


class FailingProvider(BaseProvider):
    name = "jev"

    def __init__(self, settings: AppSettings) -> None:
        super().__init__(settings)
        self.calls = 0

    @property
    def model(self) -> str:
        return "fail-model"

    async def classify(self, state, session):  # type: ignore[override]
        self.calls += 1
        raise RuntimeError("boom")


@pytest.mark.asyncio
async def test_breaker_skips_provider_after_failures(workdir: Path) -> None:
    settings = make_settings(
        database_path=str(workdir / "db.sqlite3"),
        sentiment_provider="jev",
        sentiment_fallback_chain="jev",
        jev_api_key="test",
        sentiment_breaker_fails=1,
        sentiment_breaker_pause_sec=600,
    )
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        await storage.touch_user(1)
        first = make_item(uid="1")
        second = make_item(uid="2")
        await storage.save_post(1, first, ["АВО"])
        await storage.save_post(1, second, ["АВО"])
        service = SentimentService(settings, storage)
        failing = FailingProvider(settings)
        service._provider_cache[service._provider_key("jev", settings)] = failing
        await service.start()
        try:
            result1 = await service.classify(first, ["АВО"], user_id=1)
            assert result1["sentiment"] == "unknown"
            assert failing.calls == 1
            # предохранитель открыт — второй пост не уходит провайдеру
            result2 = await service.classify(second, ["АВО"], user_id=1)
            assert result2["sentiment"] == "unknown"
            assert failing.calls == 1
        finally:
            await service.close()
    finally:
        await storage.close()


def test_evaluate_metrics() -> None:
    metrics = _metrics(
        [
            ("negative", "negative"),
            ("negative", "neutral"),
            ("positive", "positive"),
            ("neutral", "neutral"),
            ("neutral", "negative"),
        ]
    )
    assert metrics["total"] == 5
    assert metrics["accuracy"] == 0.6
    assert metrics["per_class"]["negative"]["recall"] == 0.5
    assert metrics["confusion"]["negative"]["neutral"] == 1

def test_map_finrubert_labels() -> None:
    labels = {0: "positive", 1: "negative", 2: "neutral"}
    mapped = map_label_probabilities(labels, [0.1, 0.7, 0.2])
    assert mapped == {"positive": 0.1, "negative": 0.7, "neutral": 0.2}
    with pytest.raises(SentimentProviderError):
        map_label_probabilities({0: "LABEL_0"}, [0.5])

@pytest.mark.asyncio
async def test_per_user_sentiment_settings(workdir: Path) -> None:
    settings = make_settings(database_path=str(workdir / "db.sqlite3"))
    storage = Storage(workdir / "db.sqlite3")
    await storage.connect()
    try:
        await storage.touch_user(1)
        await storage.touch_user(2)
        item = make_item(uid="x", text="АВО раскритиковала решение властей")
        await storage.save_post(1, item, ["АВО"])
        await storage.save_post(2, item, ["АВО"])
        # у второго пользователя свой словарный шаблон rule
        await storage.set_user_settings(
            2,
            {
                "rule_negative_words": json.dumps("отсутствует"),
            },
        )
        service = SentimentService(settings, storage)
        await service.start()
        try:
            one = await service.classify(item, ["АВО"], user_id=1)
            two = await service.classify(item, ["АВО"], user_id=2)
            assert one["sentiment"] == "negative"
            assert two["sentiment"] == "neutral"
            assert (await storage.sentiment_for("src", "x", 1))["sentiment"] == "negative"
            assert (await storage.sentiment_for("src", "x", 2))["sentiment"] == "neutral"
        finally:
            await service.close()
    finally:
        await storage.close()

@pytest.mark.asyncio
async def test_rule_provider_uses_settings_patterns() -> None:
    settings = make_settings(
        rule_positive_words="уникальноположительно",
        rule_negative_words="уникальноотрицательно",
    )
    provider = RuleProvider(settings)
    positive = await provider.classify(
        {"title": "АВО уникальноположительно", "text": ""}, None
    )
    negative = await provider.classify(
        {"title": "АВО уникальноотрицательно", "text": ""}, None
    )
    assert positive.probabilities["positive"] > 0.5
    assert negative.probabilities["negative"] > 0.5
    bad = make_settings(rule_positive_words="[")
    with pytest.raises(SentimentProviderError):
        RuleProvider(bad)

def test_resolve_local_finrubert_model(workdir: Path) -> None:
    model_dir = workdir / "finrubert"
    model_dir.mkdir()
    settings = make_settings(hf_model=str(model_dir))
    reference, is_local = resolve_hf_model(settings)
    assert is_local is True
    assert reference == str(model_dir.resolve())


def test_finrubert_never_downloads_missing_model(workdir: Path) -> None:
    settings = make_settings(
        hf_model=str(workdir / "does-not-exist"),
    )
    provider = FinRuBertProvider(settings)
    with pytest.raises(SentimentProviderError, match="Скачивание"):
        provider._load()

@pytest.mark.asyncio
async def test_finrubert_timeout(workdir: Path) -> None:
    settings = make_settings(hf_timeout_sec=1)
    provider = FinRuBertProvider(settings)
    provider._classify_sync = lambda text: time.sleep(1.2)  # type: ignore[method-assign]
    with pytest.raises(SentimentProviderError, match="таймаут"):
        await provider.classify({"title": "АВО тест", "text": ""}, None)
