"""Пульс Т-Инвестиций (best-effort, публичный JSON API без входа).

Официального API у Пульса нет; используются публичные JSON-запросы веб-версии:
  /api/invest-gw/social/v1/post/instrument/{тикер}  — лента тикера;
  /api/invest-gw/social/v1/profile/nickname/{ник}   — профиль,
  /api/invest-gw/social/v1/profile/{uuid}/post      — посты профиля.
Поля могут меняться без предупреждения: при любой проблеме источник отдаёт
штатную ошибку, остальные источники продолжают работать.
"""

from __future__ import annotations

import re
import urllib.parse
from datetime import datetime, timezone
from typing import Any

import aiohttp

from ..config import SourceConfig
from ..config import AppSettings
from ..models import NewsItem
from .base import BaseSource, SourceError

PULSE_BASE = "https://www.tbank.ru/api/invest-gw/social/v1/"
PULSE_WEB_BASE = "https://www.tbank.ru/api/invest-gw/social/v1/"
PARAMS = {"appName": "invest", "origin": "web", "platform": "web"}
_MD_RE = re.compile(r"\*\*|__")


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
            ticker = str(self.cfg.query).strip().lstrip("$").upper()
            payload = await self._get(
                session,
                f"post/instrument/{urllib.parse.quote(ticker, safe='')}",
                {"limit": limit},
            )
            default_nickname = ""
        else:
            raise SourceError(f"источник {self.id}: укажите username профиля или query (тикер)")
        if payload is None:
            raise SourceError(f"Пульс: пустой ответ для источника {self.id}")
        return self._parse_posts(payload.get("items") or [], default_nickname)[: self.max_items]

    async def _get(
        self,
        session: aiohttp.ClientSession,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        url = PULSE_BASE + path
        query = dict(PARAMS)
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
