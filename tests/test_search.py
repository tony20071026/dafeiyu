from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, patch

from config import Settings
from utils.search import (
    SearchClient,
    SearchError,
    SearchResult,
    parse_results,
    render_results,
)


class FakeResponse:
    def __init__(self, status: int, payload=None, text: str = "") -> None:
        self.status = status
        self._payload = payload if payload is not None else {}
        self._text = text

    async def json(self, content_type=None):
        return self._payload

    async def text(self) -> str:
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info) -> bool:
        return False


class FakeSession:
    def __init__(self, responses: list[FakeResponse]) -> None:
        self.responses = responses
        self.calls: list[dict] = []

    def post(self, url: str, **kwargs) -> FakeResponse:
        self.calls.append({"url": url, **kwargs})
        return self.responses.pop(0)


def _settings(**overrides) -> Settings:
    values = {
        "app_id": "app",
        "app_secret": "secret",
        "search_enabled": True,
        "search_api_key": "test-key",
        "search_base_url": "https://api.deepseek.com",
        "search_count": 3,
        "search_timeout": 30.0,
    }
    values.update(overrides)
    return Settings(**values)


class ParseResultsTests(unittest.TestCase):
    def test_parses_typical_payload(self) -> None:
        results = parse_results(
            {
                "results": [
                    {
                        "title": "标题",
                        "url": "https://example.com/a",
                        "summary": "长摘要",
                        "snippet": "短摘要",
                        "site_name": "示例站",
                        "date": "2026-12-14T00:00:00+00:00",
                        "authority": 3,
                    }
                ]
            }
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].title, "标题")
        self.assertEqual(results[0].url, "https://example.com/a")
        self.assertEqual(results[0].summary, "长摘要")
        self.assertEqual(results[0].site_name, "示例站")
        self.assertEqual(results[0].authority, 3)

    def test_ignores_invalid_items(self) -> None:
        results = parse_results(
            {
                "results": [
                    None,
                    {"title": "", "url": ""},
                    {"url": "https://example.com/b"},
                    {"title": "只有标题"},
                ]
            }
        )
        self.assertEqual(
            [item.url for item in results if item.url],
            ["https://example.com/b"],
        )
        self.assertEqual(results[1].title, "只有标题")

    def test_non_dict_payload_is_empty(self) -> None:
        self.assertEqual(parse_results(None), [])
        self.assertEqual(parse_results({"results": "nope"}), [])


class RenderResultsTests(unittest.TestCase):
    def test_renders_title_link_and_summary(self) -> None:
        block = render_results(
            [
                SearchResult(
                    title="今天的新闻",
                    url="https://example.com/news",
                    summary="发生了一件大事。",
                    site_name="示例站",
                    date="2026-12-14T08:00:00+00:00",
                )
            ]
        )
        self.assertIn("[1] 今天的新闻", block)
        self.assertIn("链接：https://example.com/news", block)
        self.assertIn("摘要：发生了一件大事。", block)
        self.assertIn("2026-12-14", block)

    def test_truncates_to_limit(self) -> None:
        block = render_results(
            [
                SearchResult(
                    title="长文",
                    url="https://example.com/long",
                    summary="字" * 200,
                )
            ],
            max_chars=60,
        )
        self.assertLessEqual(len(block), 80)
        self.assertIn("已截断", block)

    def test_empty_results_render_empty(self) -> None:
        self.assertEqual(render_results([]), "")


class SearchClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_posts_query_and_parses_results(self) -> None:
        session = FakeSession(
            [
                FakeResponse(
                    200,
                    {
                        "results": [
                            {
                                "title": "结果",
                                "url": "https://example.com/1",
                                "summary": "摘要",
                            }
                        ]
                    },
                )
            ]
        )
        client = SearchClient(_settings(), session)  # type: ignore[arg-type]
        results = await client.search("今天的新闻", original_question="帮我搜新闻")

        self.assertEqual(len(results), 1)
        call = session.calls[0]
        self.assertEqual(call["url"], "https://api.deepseek.com/v1/tools/search")
        self.assertEqual(call["headers"]["Authorization"], "Bearer test-key")
        self.assertEqual(call["json"]["query"], "今天的新闻")
        self.assertEqual(call["json"]["count"], 3)
        self.assertFalse(call["json"]["need_content"])
        self.assertEqual(call["json"]["ori_question"], "帮我搜新闻")

    async def test_empty_query_is_rejected(self) -> None:
        client = SearchClient(_settings(), FakeSession([]))  # type: ignore[arg-type]
        with self.assertRaises(SearchError):
            await client.search("   ")

    async def test_missing_key_is_rejected(self) -> None:
        client = SearchClient(
            _settings(search_api_key=""), FakeSession([])  # type: ignore[arg-type]
        )
        with self.assertRaises(SearchError):
            await client.search("新闻")

    async def test_retries_on_server_error_then_succeeds(self) -> None:
        session = FakeSession(
            [
                FakeResponse(500, text="boom"),
                FakeResponse(200, {"results": [{"title": "好", "url": "u"}]}),
            ]
        )
        client = SearchClient(_settings(), session)  # type: ignore[arg-type]
        with patch("utils.search.asyncio.sleep", new=AsyncMock()):
            results = await client.search("新闻")
        self.assertEqual(len(results), 1)
        self.assertEqual(len(session.calls), 2)

    async def test_does_not_retry_on_auth_error(self) -> None:
        session = FakeSession([FakeResponse(401, text="bad key")])
        client = SearchClient(_settings(), session)  # type: ignore[arg-type]
        with self.assertRaises(SearchError):
            await client.search("新闻")
        self.assertEqual(len(session.calls), 1)

    async def test_gives_up_after_three_attempts(self) -> None:
        session = FakeSession(
            [FakeResponse(429, text="slow down") for _ in range(3)]
        )
        client = SearchClient(_settings(), session)  # type: ignore[arg-type]
        with patch("utils.search.asyncio.sleep", new=AsyncMock()):
            with self.assertRaises(SearchError):
                await client.search("新闻")
        self.assertEqual(len(session.calls), 3)


if __name__ == "__main__":
    unittest.main()
