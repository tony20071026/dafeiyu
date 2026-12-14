"""Search the live web through the DeepSeek Search API.

The bot only needs a handful of titles, summaries and links to ground an
answer.  Page bodies are intentionally not requested: the summaries are much
cheaper and already enough for the chat model to cite a source.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

import aiohttp

from config import Settings

LOGGER = logging.getLogger(__name__)

_RETRY_STATUS = {408, 429, 500, 502, 503, 504}
_MAX_ATTEMPTS = 3
_MAX_QUERY_CHARS = 128


class SearchError(RuntimeError):
    """A recoverable Search API failure."""


@dataclass(frozen=True, slots=True)
class SearchResult:
    """One web result returned by the Search API."""

    title: str
    url: str
    summary: str = ""
    snippet: str = ""
    site_name: str = ""
    date: str = ""
    authority: int = -1


def parse_results(payload: Any) -> list[SearchResult]:
    """Turn a Search API response into ``SearchResult`` objects."""

    raw = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(raw, list):
        return []
    results: list[SearchResult] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        title = str(item.get("title") or "").strip() or url
        if not url and not title:
            continue
        try:
            authority = int(item.get("authority", -1))
        except (TypeError, ValueError):
            authority = -1
        results.append(
            SearchResult(
                title=title,
                url=url,
                summary=str(item.get("summary") or "").strip(),
                snippet=str(item.get("snippet") or "").strip(),
                site_name=str(item.get("site_name") or "").strip(),
                date=str(item.get("date") or "").strip(),
                authority=authority,
            )
        )
    return results


def render_results(
    results: list[SearchResult], *, max_chars: int = 4_000
) -> str:
    """Render results as a compact block for the chat model."""

    if not results:
        return ""
    lines: list[str] = []
    for index, item in enumerate(results, 1):
        lines.append(f"[{index}] {item.title}")
        meta = " · ".join(
            part
            for part in (item.site_name, item.date[:10] if item.date else "")
            if part
        )
        if meta:
            lines.append(f"    {meta}")
        if item.url:
            lines.append(f"    链接：{item.url}")
        body = item.summary or item.snippet
        if body:
            lines.append(f"    摘要：{body}")
        lines.append("")
    text = "\n".join(lines).strip()
    if max_chars > 0 and len(text) > max_chars:
        text = text[:max_chars].rstrip() + "\n…（结果过长已截断）"
    return text


class SearchClient:
    """Minimal async client for ``POST /v1/tools/search``."""

    def __init__(self, settings: Settings, session: aiohttp.ClientSession) -> None:
        self._settings = settings
        self._session = session

    async def search(
        self,
        query: str,
        *,
        original_question: str = "",
        count: int | None = None,
    ) -> list[SearchResult]:
        query = (query or "").strip()
        if not query:
            raise SearchError("搜索词为空")
        if len(query) > _MAX_QUERY_CHARS:
            query = query[:_MAX_QUERY_CHARS]
        if not self._settings.search_api_key:
            raise SearchError("未配置 SEARCH_API_KEY")

        payload: dict[str, Any] = {
            "query": query,
            "count": count or self._settings.search_count,
            "need_content": False,
        }
        original_question = (original_question or "").strip()
        if original_question:
            payload["ori_question"] = original_question[:_MAX_QUERY_CHARS]

        url = f"{self._settings.search_base_url}/v1/tools/search"
        headers = {
            "Authorization": f"Bearer {self._settings.search_api_key}",
            "Content-Type": "application/json",
        }
        timeout = aiohttp.ClientTimeout(total=self._settings.search_timeout)

        last_error: SearchError | None = None
        for attempt in range(_MAX_ATTEMPTS):
            try:
                async with self._session.post(
                    url, json=payload, headers=headers, timeout=timeout
                ) as response:
                    if response.status == 200:
                        data = await response.json(content_type=None)
                        return parse_results(data)
                    body = (await response.text())[:300]
                    if response.status not in _RETRY_STATUS:
                        raise SearchError(
                            f"搜索接口 HTTP {response.status}: {body}"
                        )
                    last_error = SearchError(
                        f"搜索接口 HTTP {response.status}: {body}"
                    )
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_error = SearchError(
                    f"搜索请求失败: {type(exc).__name__}: {exc}"
                )
            except SearchError:
                raise
            except Exception as exc:  # malformed JSON, unexpected payload
                last_error = SearchError(
                    f"搜索响应解析失败: {type(exc).__name__}: {exc}"
                )

            if attempt + 1 < _MAX_ATTEMPTS:
                delay = 1.0 + attempt
                LOGGER.info(
                    "搜索请求重试 %s/%s | %s | %s",
                    attempt + 1,
                    _MAX_ATTEMPTS - 1,
                    delay,
                    query[:60],
                )
                await asyncio.sleep(delay)

        raise last_error or SearchError("搜索失败")
