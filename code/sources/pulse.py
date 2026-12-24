"""Пульс Т-Инвестиций (best-effort, публичный JSON API без входа).

Официального API у Пульса нет; используются публичные JSON-запросы веб-версии:
  /api/invest-gw/social/v1/post/instrument/{тикер}  — лента тикера;
  /api/invest-gw/social/v1/profile/nickname/{ник}   — профиль,
  /api/invest-gw/social/v1/profile/{uuid}/post      — посты профиля.
Поля могут меняться без предупреждения: при любой проблеме источник отдаёт
штатную ошибку, остальные источники продолжают работать.
"""

from __future__ import annotations

import json
import re
import urllib.parse
from datetime import datetime, timezone
from typing import Any

import aiohttp

from ..config import AppSettings
from ..models import NewsItem
from .base import BaseSource, SourceError

PULSE_BASE = "https://www.tbank.ru/api/invest-gw/social/v1/"
PULSE_SITE = "https://www.tbank.ru"
PULSE_PARAMS = {"appName": "invest", "origin": "web", "platform": "web"}
_MD_RE = re.compile(r"\*\*|__")
_STATE_RE = re.compile(
    r'<script id="__TRAMVAI_CHILD_STATE__" type="application/json">(.*?)</script>',
    re.DOTALL,
)


def _find_key(data: Any, key: str) -> Any:
    if isinstance(data, dict):
        if key in data:
            return data[key]
        for value in data.values():
            found = _find_key(value, key)
            if found is not None:
                return found
    elif isinstance(data, list):
        for value in data:
            found = _find_key(value, key)
            if found is not None:
                return found
    return None


def parse_pulse_hashtag_id(html_text: str, title: str) -> str | None:
    """Достаёт UUID хэштега из __TRAMVAI_CHILD_STATE__ страницы Пульса."""
    match = _STATE_RE.search(html_text or "")
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    hashtags = _find_key(data, "investSocialHashtags")
    if not isinstance(hashtags, dict) or not hashtags:
        return None
    wanted = title.strip().lstrip("#").casefold()
    first_id: str | None = None
    for key, value in hashtags.items():
        if not isinstance(value, dict):
            continue
        candidate_id = value.get("id")
        if not candidate_id:
            continue
        if first_id is None:
            first_id = str(candidate_id)
        variants = {
            str(value.get("title") or "").casefold(),
            urllib.parse.unquote(str(key)).casefold(),
        }
        if wanted in variants:
            return str(candidate_id)
    return first_id


def _parse_datetime(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class PulseSource(BaseSource):
    type = "pulse"
    kind = "pulse"

    async def fetch(self, session: aiohttp.ClientSession) -> list[NewsItem]:
        limit = min(self.max_items, 30)
        hashtag_title: str | None = None
        if self.cfg.username:
            nickname = str(self.cfg.username).lstrip("@")
            profile = await self._get(
                session, f"profile/nickname/{urllib.parse.quote(nickname, safe='')}"
            )
            if not profile:
                raise SourceError(f"Пульс: профиль @{nickname} не найден или недоступен")
            if profile.get("isVisible") is False or str(profile.get("status", "")).lower() in {
                "hidden",
                "blocked",
                "deleted",
            }:
                raise SourceError(f"Пульс: профиль @{nickname} скрыт автором")
            profile_id = profile.get("id")
            if not profile_id:
                raise SourceError(f"Пульс: профиль @{nickname} без id")
            payload = await self._get(
                session,
                f"profile/{urllib.parse.quote(str(profile_id), safe='')}/post",
                {"limit": limit},
            )
            default_nickname = nickname
        elif self.cfg.query:
            raw_query = str(self.cfg.query).strip()
            if raw_query.startswith("#"):
                hashtag_title = raw_query.lstrip("#").strip()
                if not hashtag_title:
                    raise SourceError(f"источник {self.id}: пустой хэштег")
                hashtag_id = await self._resolve_hashtag(session, hashtag_title)
                payload = await self._get(
                    session,
                    f"post/hashtag/{urllib.parse.quote(hashtag_id, safe='')}",
                    {"limit": limit},
                )
                default_nickname = ""
            else:
                ticker = raw_query.lstrip("$").upper()
                payload = await self._get(
                    session,
                    f"post/instrument/{urllib.parse.quote(ticker, safe='')}",
                    {"limit": limit},
                )
                default_nickname = ""
        else:
            raise SourceError(
                f"источник {self.id}: укажите username профиля, query-тикер или query-хэштег (#АВО)"
            )
        if payload is None:
            raise SourceError(f"Пульс: пустой ответ для источника {self.id}")
        items = self._parse_posts(payload.get("items") or [], default_nickname)[: self.max_items]
        if hashtag_title:
            # Пост из ленты хэштега считаем упоминанием АВО, даже если в тексте
            # самого слова нет — хэштег является частью публикации.
            tag = "#" + hashtag_title
            for item in items:
                item.text = (item.text + "\n" + tag)[:8000]
        return items

    async def _resolve_hashtag(
        self, session: aiohttp.ClientSession, title: str
    ) -> str:
        url = (
            f"{PULSE_SITE}/invest/social/hashtag/"
            f"{urllib.parse.quote(title, safe='')}/"
        )
        try:
            async with session.get(
                url,
                headers={"Accept": "text/html,application/xhtml+xml"},
                timeout=aiohttp.ClientTimeout(total=self.settings.http_timeout),
            ) as response:
                if response.status >= 400:
                    raise SourceError(f"Пульс: HTTP {response.status} для хэштега #{title}")
                html_text = await response.text(errors="replace")
        except SourceError:
            raise
        except Exception as exc:
            raise SourceError(
                f"Пульс: не удалось открыть хэштег #{title}: {type(exc).__name__}: {exc}"
            ) from exc
        hashtag_id = parse_pulse_hashtag_id(html_text, title)
        if not hashtag_id:
            raise SourceError(f"Пульс: хэштег #{title} не найден")
        return hashtag_id

    async def _get(
        self,
        session: aiohttp.ClientSession,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        url = PULSE_BASE + path
        query = dict(PULSE_PARAMS)
        if params:
            query.update({key: str(value) for key, value in params.items()})
        try:
            async with session.get(
                url,
                params=query,
                headers={"Accept": "application/json"},
                timeout=aiohttp.ClientTimeout(total=self.settings.http_timeout),
            ) as response:
                if response.status >= 400:
                    raise SourceError(f"Пульс: HTTP {response.status} для {path}")
                data = await response.json(content_type=None)
        except SourceError:
            raise
        except Exception as exc:
            raise SourceError(f"Пульс недоступен: {type(exc).__name__}: {exc}") from exc
        if not isinstance(data, dict) or data.get("status") != "Ok":
            message = ""
            if isinstance(data, dict):
                payload = data.get("payload")
                if isinstance(payload, dict):
                    message = str(payload.get("message") or "")
            raise SourceError(f"Пульс: ошибка API {message or 'status != Ok'}")
        payload = data.get("payload")
        return payload if isinstance(payload, dict) else None

    def _parse_posts(
        self, items: list[Any], default_nickname: str = ""
    ) -> list[NewsItem]:
        result: list[NewsItem] = []
        for raw in items:
            if not isinstance(raw, dict):
                continue
            post_id = raw.get("id")
            if not post_id:
                continue
            owner = raw.get("owner") if isinstance(raw.get("owner"), dict) else {}
            nickname = str(
                raw.get("nickname") or owner.get("nickname") or default_nickname or ""
            ).strip()
            content = raw.get("content")
            text = ""
            if isinstance(content, dict):
                text = str(content.get("text") or "")
            if not text:
                text = str(raw.get("text") or "")
            text = _MD_RE.sub("", text).strip()
            if not text:
                continue
            author = nickname or (f"id:{raw.get('profileId')}" if raw.get("profileId") else "")
            source_title = self.cfg.title or (f"Пульс · @{nickname}" if nickname else "Пульс")
            url = None
            if nickname:
                url = (
                    "https://www.tbank.ru/invest/social/profile/"
                    f"{urllib.parse.quote(nickname, safe='')}/{post_id}/"
                )
            result.append(
                NewsItem(
                    source_id=self.id,
                    source_title=source_title,
                    source_kind=self.kind,
                    uid=str(post_id),
                    title="",
                    text=text[:8000],
                    author=author[:300],
                    url=url,
                    published_at=_parse_datetime(raw.get("inserted")),
                )
            )
        return result
