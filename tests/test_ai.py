from __future__ import annotations

import asyncio
import base64
import io
import tempfile
import unittest
from pathlib import Path

import aiohttp
from aiohttp import web
from PIL import Image

from config import Settings
from utils.ai import (
    AIClient,
    AIError,
    _collapse_blank_lines,
    _address_master_as,
    _is_echo,
    _limit_emoji,
    _normalize_image_bytes,
    _parse_meme_caption,
    _parse_search_decision,
    _strip_reply_prefix,
    build_member_alias_directive,
    load_master,
    load_member_identities,
    master_display_name,
)


class AIClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_chat_completion_request_and_response(self) -> None:
        captured: dict = {}

        async def handler(request: web.Request) -> web.Response:
            captured["auth"] = request.headers.get("Authorization")
            captured["body"] = await request.json()
            return web.json_response(
                {
                    "model": "chat-model",
                    "choices": [
                        {"message": {"role": "assistant", "content": "你好呀"}}
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 3},
                }
            )

        app = web.Application()
        app.router.add_post("/chat/completions", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        try:
            settings = Settings(
                app_id="app",
                app_secret="secret",
                ai_api_key="test-key",
                ai_base_url=f"http://127.0.0.1:{port}",
                ai_model="chat-model",
                ai_judge_model="judge-model",
                ai_enabled=True,
                ai_timeout=5,
                ai_enable_thinking=False,
            )
            async with aiohttp.ClientSession() as session:
                client = AIClient(settings, session)
                reply = await client.chat("用户: 你好")
        finally:
            await runner.cleanup()

        self.assertEqual(reply, "你好呀")
        self.assertEqual(captured["auth"], "Bearer test-key")
        self.assertEqual(captured["body"]["model"], "chat-model")
        self.assertFalse(captured["body"]["stream"])
        self.assertIs(captured["body"]["enable_thinking"], False)
        self.assertEqual(captured["body"]["messages"][0]["role"], "system")
        self.assertIn("大白饭", captured["body"]["messages"][0]["content"])
        self.assertIn("tony1026", captured["body"]["messages"][0]["content"])
        self.assertIn("括号", captured["body"]["messages"][0]["content"])
        self.assertIn("用户: 你好", captured["body"]["messages"][1]["content"])

    async def test_reasoning_effort_replaces_enable_thinking(self) -> None:
        captured: dict = {}

        async def handler(request: web.Request) -> web.Response:
            captured["body"] = await request.json()
            return web.json_response(
                {
                    "model": "ZHIPU/GLM-5.3-Flash",
                    "choices": [
                        {"message": {"role": "assistant", "content": "收到"}}
                    ],
                }
            )

        app = web.Application()
        app.router.add_post("/chat/completions", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        try:
            settings = Settings(
                app_id="app",
                app_secret="secret",
                ai_api_key="test-key",
                ai_base_url=f"http://127.0.0.1:{port}",
                ai_model="ZHIPU/GLM-5.3-Flash",
                ai_judge_model="judge-model",
                ai_enabled=True,
                ai_timeout=5,
                ai_enable_thinking=False,
                ai_reasoning_effort="low",
            )
            async with aiohttp.ClientSession() as session:
                client = AIClient(settings, session)
                await client.chat("用户: 你好")
        finally:
            await runner.cleanup()

        self.assertEqual(captured["body"]["reasoning_effort"], "low")
        self.assertNotIn("enable_thinking", captured["body"])

    async def test_judge_keeps_enable_thinking_with_effort_set(self) -> None:
        captured: dict = {}

        async def handler(request: web.Request) -> web.Response:
            captured["body"] = await request.json()
            return web.json_response(
                {
                    "model": "judge-model",
                    "choices": [
                        {
                            "message": {
                                "content": (
                                    '{"reply": true, "score": 80, '
                                    '"reason": "点名机器人"}'
                                )
                            }
                        }
                    ],
                }
            )

        app = web.Application()
        app.router.add_post("/chat/completions", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        try:
            settings = Settings(
                app_id="app",
                app_secret="secret",
                ai_api_key="test-key",
                ai_base_url=f"http://127.0.0.1:{port}",
                ai_model="ZHIPU/GLM-5.3-Flash",
                ai_judge_model="judge-model",
                ai_enabled=True,
                ai_timeout=5,
                ai_enable_thinking=False,
                ai_reasoning_effort="low",
            )
            async with aiohttp.ClientSession() as session:
                client = AIClient(settings, session)
                await client.judge("小明: 你好", "@大肥鱼 你好", sender_name="小明")
        finally:
            await runner.cleanup()

        self.assertIs(captured["body"]["enable_thinking"], False)
        self.assertNotIn("reasoning_effort", captured["body"])

    async def test_search_decision_uses_judge_model_and_parses_query(self) -> None:
        captured: dict = {}

        async def handler(request: web.Request) -> web.Response:
            captured["body"] = await request.json()
            return web.json_response(
                {
                    "model": "judge-model",
                    "choices": [
                        {
                            "message": {
                                "content": (
                                    '{"search": true, "query": "今天的科技新闻", '
                                    '"reason": "时效性"}'
                                )
                            }
                        }
                    ],
                }
            )

        app = web.Application()
        app.router.add_post("/chat/completions", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        try:
            settings = Settings(
                app_id="app",
                app_secret="secret",
                ai_api_key="test-key",
                ai_base_url=f"http://127.0.0.1:{port}",
                ai_model="chat-model",
                ai_judge_model="judge-model",
                ai_enabled=True,
                ai_timeout=5,
                ai_enable_thinking=False,
                ai_reasoning_effort="low",
            )
            async with aiohttp.ClientSession() as session:
                client = AIClient(settings, session)
                decision = await client.decide_search(
                    "小明: 最近有什么新闻", "今天有什么科技新闻", sender_name="小明"
                )
        finally:
            await runner.cleanup()

        self.assertTrue(decision.should_search)
        self.assertEqual(decision.query, "今天的科技新闻")
        self.assertEqual(decision.reason, "时效性")
        body = captured["body"]
        self.assertEqual(body["model"], "judge-model")
        self.assertEqual(body["temperature"], 0.0)
        self.assertEqual(body["max_tokens"], 120)
        self.assertIs(body["enable_thinking"], False)
        self.assertNotIn("reasoning_effort", body)
        self.assertIn("不需要搜索", body["messages"][0]["content"])
        self.assertIn("隐私红线", body["messages"][0]["content"])
        self.assertIn("发送者：小明", body["messages"][1]["content"])

    async def test_chat_with_images_sends_multimodal_content(self) -> None:
        captured: dict = {}

        async def handler(request: web.Request) -> web.Response:
            captured["body"] = await request.json()
            return web.json_response(
                {
                    "model": "chat-model",
                    "choices": [
                        {"message": {"role": "assistant", "content": "我看到了"}}
                    ],
                }
            )

        app = web.Application()
        app.router.add_post("/chat/completions", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        try:
            settings = Settings(
                app_id="app",
                app_secret="secret",
                ai_api_key="test-key",
                ai_base_url=f"http://127.0.0.1:{port}",
                ai_model="chat-model",
                ai_enabled=True,
                ai_timeout=5,
            )
            async with aiohttp.ClientSession() as session:
                client = AIClient(settings, session)
                reply = await client.chat(
                    "用户: [图片]",
                    images=("data:image/png;base64,AAAA",),
                )
        finally:
            await runner.cleanup()

        self.assertEqual(reply, "我看到了")
        content = captured["body"]["messages"][1]["content"]
        self.assertIsInstance(content, list)
        self.assertEqual(content[0]["type"], "text")
        self.assertEqual(content[1]["type"], "image_url")
        self.assertEqual(
            content[1]["image_url"]["url"], "data:image/png;base64,AAAA"
        )

    async def test_image_payload_reads_all_streamed_chunks(self) -> None:
        buffer = io.BytesIO()
        Image.effect_noise((512, 512), 100).convert("RGB").save(
            buffer, format="JPEG", quality=95
        )
        image = buffer.getvalue()
        self.assertGreater(len(image), 40_000)

        async def handler(request: web.Request) -> web.StreamResponse:
            response = web.StreamResponse(
                headers={
                    "Content-Type": "image/jpeg",
                    "Content-Length": str(len(image)),
                }
            )
            await response.prepare(request)
            for index in range(0, len(image), 16384):
                await response.write(image[index:index + 16384])
                await asyncio.sleep(0.02)
            await response.write_eof()
            return response

        app = web.Application()
        app.router.add_get("/image.jpg", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        try:
            settings = Settings(
                app_id="app",
                app_secret="secret",
                ai_api_key="test-key",
                ai_enabled=True,
            )
            async with aiohttp.ClientSession() as session:
                client = AIClient(settings, session)
                payload = await client._image_payload(
                    f"http://127.0.0.1:{port}/image.jpg"
                )
        finally:
            await runner.cleanup()

        prefix = "data:image/jpeg;base64,"
        self.assertTrue(payload.startswith(prefix))
        self.assertEqual(
            base64.b64decode(payload[len(prefix):]), image
        )

    async def test_describe_gif_sends_four_sampled_frames(self) -> None:
        captured: dict = {}

        async def handler(request: web.Request) -> web.Response:
            captured["body"] = await request.json()
            return web.json_response(
                {
                    "model": "chat-model",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": (
                                    '{"description": "多帧动作", '
                                    '"tags": ["动图", "测试"]}'
                                ),
                            }
                        }
                    ],
                }
            )

        app = web.Application()
        app.router.add_post("/chat/completions", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        try:
            settings = Settings(
                app_id="app",
                app_secret="secret",
                ai_api_key="test-key",
                ai_base_url=f"http://127.0.0.1:{port}",
                ai_model="chat-model",
                ai_enabled=True,
                ai_timeout=5,
            )
            with tempfile.TemporaryDirectory() as temp:
                gif_path = Path(temp) / "motion.gif"
                frames = [
                    Image.new("RGB", (32, 32), (index * 30, 0, 0))
                    for index in range(8)
                ]
                frames[0].save(
                    gif_path,
                    save_all=True,
                    append_images=frames[1:],
                    duration=50,
                    loop=0,
                )
                async with aiohttp.ClientSession() as session:
                    client = AIClient(settings, session)
                    caption = await client.describe_image(gif_path)
        finally:
            await runner.cleanup()

        self.assertEqual(caption.description, "多帧动作")
        self.assertEqual(caption.tags, ("动图", "测试"))
        self.assertTrue(caption.is_meme)
        content = captured["body"]["messages"][1]["content"]
        image_parts = [
            part for part in content if part.get("type") == "image_url"
        ]
        self.assertEqual(len(image_parts), 4)
        for part in image_parts:
            self.assertTrue(
                part["image_url"]["url"].startswith(
                    "data:image/jpeg;base64,"
                )
            )

    async def test_gif_image_payload_expands_to_sampled_frames(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            gif_path = Path(temp) / "motion.gif"
            frames = [
                Image.new("RGB", (64, 64), (index * 30, 0, 0))
                for index in range(8)
            ]
            frames[0].save(
                gif_path,
                save_all=True,
                append_images=frames[1:],
                duration=50,
                loop=0,
            )
            gif_bytes = gif_path.read_bytes()

        async def handler(request: web.Request) -> web.Response:
            return web.Response(body=gif_bytes, content_type="image/gif")

        app = web.Application()
        app.router.add_get("/motion.gif", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        try:
            settings = Settings(
                app_id="app",
                app_secret="secret",
                ai_api_key="test-key",
                ai_enabled=True,
            )
            async with aiohttp.ClientSession() as session:
                client = AIClient(settings, session)
                payloads, gif_frames = await client._image_payloads(
                    [f"http://127.0.0.1:{port}/motion.gif"]
                )
        finally:
            await runner.cleanup()

        self.assertEqual(gif_frames, 4)
        self.assertEqual(len(payloads), 4)
        for payload in payloads:
            self.assertTrue(
                payload.startswith("data:image/jpeg;base64,")
            )

    async def test_chat_gif_mentions_sampled_frames(self) -> None:
        captured: dict = {}
        with tempfile.TemporaryDirectory() as temp:
            gif_path = Path(temp) / "motion.gif"
            frames = [
                Image.new("RGB", (48, 48), (index * 30, 0, 0))
                for index in range(8)
            ]
            frames[0].save(
                gif_path,
                save_all=True,
                append_images=frames[1:],
                duration=50,
                loop=0,
            )
            gif_bytes = gif_path.read_bytes()

        async def gif_handler(request: web.Request) -> web.Response:
            return web.Response(body=gif_bytes, content_type="image/gif")

        async def ai_handler(request: web.Request) -> web.Response:
            captured["body"] = await request.json()
            return web.json_response(
                {
                    "model": "chat-model",
                    "choices": [
                        {"message": {"role": "assistant", "content": "看到了"}}
                    ],
                }
            )

        app = web.Application()
        app.router.add_get("/motion.gif", gif_handler)
        app.router.add_post("/chat/completions", ai_handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        try:
            settings = Settings(
                app_id="app",
                app_secret="secret",
                ai_api_key="test-key",
                ai_base_url=f"http://127.0.0.1:{port}",
                ai_model="chat-model",
                ai_enabled=True,
                ai_timeout=5,
            )
            async with aiohttp.ClientSession() as session:
                client = AIClient(settings, session)
                reply = await client.chat(
                    "用户: [图片]",
                    images=(f"http://127.0.0.1:{port}/motion.gif",),
                )
        finally:
            await runner.cleanup()

        self.assertEqual(reply, "看到了")
        content = captured["body"]["messages"][1]["content"]
        self.assertIn("按时间顺序抽取 4 帧", content[0]["text"])
        image_parts = [
            part for part in content if part.get("type") == "image_url"
        ]
        self.assertEqual(len(image_parts), 4)

    async def test_judge_parses_json_decision(self) -> None:
        captured: dict = {}

        async def handler(request: web.Request) -> web.Response:
            captured["body"] = await request.json()
            return web.json_response(
                {
                    "model": "chat-model",
                    "choices": [
                        {
                            "message": {
                                "content": (
                                    "```json\n"
                                    '{"reply": false, "score": 12, '
                                    '"reason": "群友闲聊"}\n'
                                    "```"
                                )
                            }
                        }
                    ],
                }
            )

        app = web.Application()
        app.router.add_post("/chat/completions", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        try:
            settings = Settings(
                app_id="app",
                app_secret="secret",
                ai_api_key="test-key",
                ai_base_url=f"http://127.0.0.1:{port}",
                ai_model="chat-model",
                ai_judge_model="judge-model",
                ai_enabled=True,
                ai_timeout=5,
                group_judge_context_chars=500,
            )
            async with aiohttp.ClientSession() as session:
                client = AIClient(settings, session)
                decision = await client.judge(
                    "小明: 今天中午吃什么\n小红: 随便",
                    "今天中午吃什么",
                    sender_name="小明",
                )
        finally:
            await runner.cleanup()

        self.assertFalse(decision.should_reply)
        self.assertEqual(decision.score, 12)
        self.assertEqual(decision.reason, "群友闲聊")
        body = captured["body"]
        self.assertEqual(body["model"], "judge-model")
        self.assertEqual(body["temperature"], 0.0)
        self.assertEqual(body["max_tokens"], 120)
        self.assertNotIn("enable_thinking", body)
        self.assertIn("宁可少说", body["messages"][0]["content"])
        self.assertIn("发送者：小明", body["messages"][1]["content"])


class ImageNormalizeTests(unittest.TestCase):
    def test_keeps_small_png_unchanged(self) -> None:
        buffer = io.BytesIO()
        Image.new("RGB", (20, 10), "red").save(buffer, format="PNG")
        original = buffer.getvalue()
        data, mime = _normalize_image_bytes(original, "image/png")
        self.assertEqual(data, original)
        self.assertEqual(mime, "image/png")

    def test_downscales_large_image(self) -> None:
        buffer = io.BytesIO()
        Image.new("RGB", (4_000, 1_000), "blue").save(
            buffer, format="JPEG"
        )
        data, mime = _normalize_image_bytes(
            buffer.getvalue(), "image/jpeg"
        )
        self.assertEqual(mime, "image/jpeg")
        with Image.open(io.BytesIO(data)) as image:
            self.assertLessEqual(max(image.size), 2_048)

    def test_rejects_non_image(self) -> None:
        self.assertIsNone(_normalize_image_bytes(b"not an image", "image/png"))


class ReplyPrefixTests(unittest.TestCase):
    def test_strips_chat_log_prefix(self) -> None:
        self.assertEqual(
            _strip_reply_prefix("[01:21] PP: 出去玩？先写作业吧"),
            "出去玩？先写作业吧",
        )

    def test_strips_bot_name_prefix(self) -> None:
        self.assertEqual(
            _strip_reply_prefix("大肥鱼：今天好冷"), "今天好冷"
        )

    def test_strips_known_speaker_prefix(self) -> None:
        self.assertEqual(
            _strip_reply_prefix("梁苡嘉：没改呀", ("梁苡嘉",)),
            "没改呀",
        )

    def test_strips_preferred_name_with_halfwidth_colon(self) -> None:
        self.assertEqual(_strip_reply_prefix("PP: 在呢", ("PP",)), "在呢")

    def test_keeps_non_speaker_label(self) -> None:
        self.assertEqual(
            _strip_reply_prefix("来源：https://example.com", ("梁苡嘉",)),
            "来源：https://example.com",
        )

    def test_keeps_normal_reply(self) -> None:
        self.assertEqual(_strip_reply_prefix("今天好冷～"), "今天好冷～")

    def test_collapses_blank_lines(self) -> None:
        self.assertEqual(
            _collapse_blank_lines("主人加油\n\n主人才六科而已"),
            "主人加油\n主人才六科而已",
        )

    def test_collapse_keeps_single_newline(self) -> None:
        self.assertEqual(_collapse_blank_lines("第一行\n第二行"), "第一行\n第二行")

    def test_collapse_strips_whitespace_only_lines(self) -> None:
        self.assertEqual(_collapse_blank_lines("a\n  \n\nb"), "a\nb")

    def test_limit_emoji_keeps_one(self) -> None:
        self.assertEqual(_limit_emoji("好耶🐋😂🥲"), "好耶🐋")

    def test_limit_emoji_keeps_text_only(self) -> None:
        self.assertEqual(_limit_emoji("今天好冷～"), "今天好冷～")

    def test_limit_emoji_can_drop_all(self) -> None:
        self.assertEqual(_limit_emoji("😀😀", 0), "")

    def test_detects_echo_of_last_message(self) -> None:
        self.assertTrue(
            _is_echo(
                "我要顺便试试我的新键盘！",
                "[12:50] 李雨颂: 我要顺便试试我的新键盘",
            )
        )

    def test_normal_reply_is_not_echo(self) -> None:
        self.assertFalse(
            _is_echo(
                "新键盘手感咋样？",
                "[12:50] 李雨颂: 我要顺便试试我的新键盘",
            )
        )


class ReplyFormatTests(unittest.IsolatedAsyncioTestCase):
    async def test_chat_collapses_paragraph_breaks(self) -> None:
        captured: dict = {}

        async def handler(request: web.Request) -> web.Response:
            captured["body"] = await request.json()
            return web.json_response(
                {
                    "model": "chat-model",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "主人加油\n\n主人才六科而已（拍拍）",
                            }
                        }
                    ],
                }
            )

        app = web.Application()
        app.router.add_post("/chat/completions", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        try:
            settings = Settings(
                app_id="app",
                app_secret="secret",
                ai_api_key="test-key",
                ai_base_url=f"http://127.0.0.1:{port}",
                ai_model="chat-model",
                ai_enabled=True,
                ai_timeout=5,
                ai_enable_thinking=False,
            )
            async with aiohttp.ClientSession() as session:
                client = AIClient(settings, session)
                reply = await client.chat("[10:48] 梁苡嘉: 6")
        finally:
            await runner.cleanup()
        self.assertEqual(reply, "主人加油\n主人才六科而已（拍拍）")
        self.assertIn("只输出一段话", captured["body"]["messages"][1]["content"])
        self.assertIn("20 字左右", captured["body"]["messages"][1]["content"])
        self.assertIn("少用 emoji", captured["body"]["messages"][1]["content"])
        self.assertIn(
            "称呼对方时只用最后一条消息冒号前的名字",
            captured["body"]["messages"][1]["content"],
        )
        self.assertNotIn("\n\n", reply)

    async def test_chat_retries_when_model_echoes(self) -> None:
        bodies: list[dict] = []

        async def handler(request: web.Request) -> web.Response:
            body = await request.json()
            bodies.append(body)
            content = (
                "我要顺便试试我的新键盘"
                if len(bodies) == 1
                else "新键盘手感咋样？"
            )
            return web.json_response(
                {
                    "model": "chat-model",
                    "choices": [
                        {"message": {"role": "assistant", "content": content}}
                    ],
                }
            )

        app = web.Application()
        app.router.add_post("/chat/completions", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        try:
            settings = Settings(
                app_id="app",
                app_secret="secret",
                ai_api_key="test-key",
                ai_base_url=f"http://127.0.0.1:{port}",
                ai_model="chat-model",
                ai_enabled=True,
                ai_timeout=5,
                ai_enable_thinking=False,
            )
            async with aiohttp.ClientSession() as session:
                client = AIClient(settings, session)
                reply = await client.chat(
                    "[12:50] 李雨颂: 我要顺便试试我的新键盘", speaker="李雨颂"
                )
        finally:
            await runner.cleanup()
        self.assertEqual(reply, "新键盘手感咋样？")
        self.assertEqual(len(bodies), 2)
        self.assertIn("不要重复或复述最后一条消息", bodies[1]["messages"][-1]["content"])

    async def test_chat_limits_extra_emoji(self) -> None:
        async def handler(request: web.Request) -> web.Response:
            return web.json_response(
                {
                    "model": "chat-model",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "好耶🐋😂🥲",
                            }
                        }
                    ],
                }
            )

        app = web.Application()
        app.router.add_post("/chat/completions", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        try:
            settings = Settings(
                app_id="app",
                app_secret="secret",
                ai_api_key="test-key",
                ai_base_url=f"http://127.0.0.1:{port}",
                ai_model="chat-model",
                ai_enabled=True,
                ai_timeout=5,
                ai_enable_thinking=False,
            )
            async with aiohttp.ClientSession() as session:
                client = AIClient(settings, session)
                reply = await client.chat("[10:48] 梁苡嘉: 6")
        finally:
            await runner.cleanup()
        self.assertEqual(reply, "好耶🐋")

    async def test_chat_strips_known_speaker_prefix(self) -> None:
        async def handler(request: web.Request) -> web.Response:
            return web.json_response(
                {
                    "model": "chat-model",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "梁苡嘉：没改呀，一直是这版",
                            }
                        }
                    ],
                }
            )

        app = web.Application()
        app.router.add_post("/chat/completions", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        try:
            with tempfile.TemporaryDirectory() as temp:
                data_dir = Path(temp)
                (data_dir / "member_aliases.json").write_text(
                    '{"aliases": {"Tony1026": "梁苡嘉"}}',
                    encoding="utf-8",
                )
                settings = Settings(
                    app_id="app",
                    app_secret="secret",
                    data_dir=data_dir,
                    ai_api_key="test-key",
                    ai_base_url=f"http://127.0.0.1:{port}",
                    ai_model="chat-model",
                    ai_enabled=True,
                    ai_timeout=5,
                    ai_enable_thinking=False,
                )
                async with aiohttp.ClientSession() as session:
                    client = AIClient(settings, session)
                    reply = await client.chat(
                        "[12:42] 黎志程: 这鱼改了吗", speaker="PP"
                    )
        finally:
            await runner.cleanup()
        self.assertEqual(reply, "没改呀，一直是这版")

    async def test_non_master_is_not_called_master(self) -> None:
        async def handler(request: web.Request) -> web.Response:
            return web.json_response(
                {
                    "model": "chat-model",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "主人被轰醒也太惨了，多喝热水",
                            }
                        }
                    ],
                }
            )

        app = web.Application()
        app.router.add_post("/chat/completions", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        try:
            with tempfile.TemporaryDirectory() as temp:
                data_dir = Path(temp)
                (data_dir / "member_aliases.json").write_text(
                    '{"master": "Boss", "aliases": {"Boss": "梁苡嘉"}}',
                    encoding="utf-8",
                )
                settings = Settings(
                    app_id="app",
                    app_secret="secret",
                    data_dir=data_dir,
                    ai_api_key="test-key",
                    ai_base_url=f"http://127.0.0.1:{port}",
                    ai_model="chat-model",
                    ai_enabled=True,
                    ai_timeout=5,
                    ai_enable_thinking=False,
                )
                async with aiohttp.ClientSession() as session:
                    client = AIClient(settings, session)
                    other = await client.chat(
                        "[10:51] 陈茂盛: 我感冒了", speaker="陈茂盛"
                    )
                    master = await client.chat(
                        "[10:51] 梁苡嘉: 我感冒了", speaker="梁苡嘉"
                    )
        finally:
            await runner.cleanup()
        self.assertEqual(other, "陈茂盛被轰醒也太惨了，多喝热水")
        self.assertEqual(master, "主人被轰醒也太惨了，多喝热水")

    def test_master_address_helper_keeps_third_person(self) -> None:
        self.assertEqual(
            _address_master_as("主人被轰醒也太惨了", "陈茂盛"),
            "陈茂盛被轰醒也太惨了",
        )
        self.assertEqual(
            _address_master_as("（主人）快去休息", "陈茂盛"),
            "（陈茂盛）快去休息",
        )
        self.assertEqual(
            _address_master_as("我的主人只有梁苡嘉", "陈茂盛"),
            "我的主人只有梁苡嘉",
        )

    def test_master_display_prefers_call_as(self) -> None:
        self.assertEqual(
            master_display_name(
                {"Boss": "张三"}, {"张三": ["老大"]}, "Boss"
            ),
            "老大",
        )
        self.assertEqual(master_display_name({}, None, ""), "")


class MemberIdentityTests(unittest.TestCase):
    def test_collects_real_names_and_platform_ids(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "member_aliases.json"
            path.write_text(
                '{"aliases": {"小明": "李小明"}, '
                '"call_as": {"王五": ["小五"]}, '
                '"ids": {"OPENID1": "赵六"}}',
                encoding="utf-8",
            )
            identities = load_member_identities(path)
        self.assertEqual(
            set(identities), {"李小明", "王五", "赵六", "OPENID1"}
        )

    def test_missing_file_is_empty(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            self.assertEqual(
                load_member_identities(Path(temp) / "nope.json"), ()
            )


class SearchDecisionParserTests(unittest.TestCase):
    def test_parses_search_query(self) -> None:
        decision = _parse_search_decision(
            '{"search": true, "query": "今天的科技新闻", "reason": "时效性"}'
        )
        self.assertTrue(decision.should_search)
        self.assertEqual(decision.query, "今天的科技新闻")
        self.assertEqual(decision.reason, "时效性")

    def test_parses_fenced_json(self) -> None:
        decision = _parse_search_decision(
            "```json\n"
            '{"search": false, "query": "", "reason": "群友闲聊"}\n'
            "```"
        )
        self.assertFalse(decision.should_search)
        self.assertEqual(decision.query, "")
        self.assertEqual(decision.reason, "群友闲聊")

    def test_missing_query_means_no_search(self) -> None:
        decision = _parse_search_decision('{"search": true, "query": ""}')
        self.assertFalse(decision.should_search)
        self.assertEqual(decision.reason, "缺少搜索关键词")

    def test_accepts_chinese_boolean(self) -> None:
        decision = _parse_search_decision(
            '{"search": "是", "query": "今天的天气"}'
        )
        self.assertTrue(decision.should_search)
        self.assertEqual(decision.query, "今天的天气")

    def test_invalid_output_raises(self) -> None:
        with self.assertRaises(AIError):
            _parse_search_decision("我觉得可以搜一下")


class MemeCaptionParserTests(unittest.TestCase):
    def test_parses_non_meme_verdict(self) -> None:
        caption = _parse_meme_caption(
            '{"is_meme": false, "description": "一盘三文鱼刺身", '
            '"tags": ["食物", "三文鱼"]}'
        )
        self.assertFalse(caption.is_meme)
        self.assertEqual(caption.description, "一盘三文鱼刺身")
        self.assertEqual(caption.tags, ("食物", "三文鱼"))

    def test_parses_emotion_scene_and_risk(self) -> None:
        caption = _parse_meme_caption(
            '{"is_meme": true, "emotion": "无语", '
            '"use_when": ["改 bug 改到崩溃", "周一上班"], '
            '"risk": "high", "description": "湿发呆滞男生", '
            '"tags": ["无语", "心累"]}'
        )
        self.assertTrue(caption.is_meme)
        self.assertEqual(caption.emotion, "无语")
        self.assertEqual(caption.use_when, ("改 bug 改到崩溃", "周一上班"))
        self.assertEqual(caption.risk, "high")

    def test_missing_verdict_defaults_to_meme(self) -> None:
        caption = _parse_meme_caption(
            '{"description": "夸张的搞笑表情", "tags": ["搞笑"]}'
        )
        self.assertTrue(caption.is_meme)
        self.assertEqual(caption.emotion, "")
        self.assertEqual(caption.use_when, ())
        self.assertEqual(caption.risk, "low")

    def test_member_alias_directive_prefers_real_names(self) -> None:
        directive = build_member_alias_directive({"李": "李小明"})
        self.assertIn("优先使用已知真名", directive)
        self.assertIn("李 -> 李小明", directive)
        self.assertEqual(build_member_alias_directive({}), "")

    def test_master_directive_maps_nickname_to_display_name(self) -> None:
        directive = build_member_alias_directive(
            {"Boss": "张三", "张三": "张三"},
            {"张三": ["老大"]},
            master="Boss",
        )
        self.assertIn("【主人】", directive)
        self.assertIn("Boss（聊天记录里显示为 老大）", directive)
        self.assertIn("只有这位是你的主人", directive)

    def test_master_only_directive_has_no_alias_section(self) -> None:
        directive = build_member_alias_directive({}, master="Tony1026")
        self.assertIn("【主人】", directive)
        self.assertNotIn("【称呼】", directive)

    def test_load_master_reads_optional_field(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "member_aliases.json"
            path.write_text('{"master": " Tony1026 "}', encoding="utf-8")
            self.assertEqual(load_master(path), "Tony1026")
            self.assertEqual(load_master(Path(temp) / "missing.json"), "")

    def test_master_is_added_to_system_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            data_dir = Path(temp)
            (data_dir / "member_aliases.json").write_text(
                '{"master": "Tony1026", "aliases": {"Tony1026": "李小明"}}',
                encoding="utf-8",
            )
            settings = Settings(
                app_id="app", app_secret="secret", data_dir=data_dir
            )
            client = AIClient(settings, None)  # type: ignore[arg-type]
            self.assertIn(
                "Tony1026（聊天记录里显示为 李小明）", client._system_prompt
            )
            self.assertIn("只有这位是你的主人", client._system_prompt)


class MemberAliasPromptTests(unittest.TestCase):
    def test_alias_file_is_added_to_system_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            data_dir = Path(temp)
            (data_dir / "member_aliases.json").write_text(
                '{"aliases": {"李": "李小明"}}', encoding="utf-8"
            )
            settings = Settings(
                app_id="app", app_secret="secret", data_dir=data_dir
            )
            client = AIClient(settings, None)  # type: ignore[arg-type]
            self.assertIn("李 -> 李小明", client._system_prompt)
            self.assertIn("优先使用已知真名", client._system_prompt)

    def test_call_as_overrides_real_name(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            data_dir = Path(temp)
            (data_dir / "member_aliases.json").write_text(
                '{"aliases": {"某憨不憨": "某甲"},'
                ' "call_as": {"某甲": ["小甲", "甲甲"]}}',
                encoding="utf-8",
            )
            settings = Settings(
                app_id="app", app_secret="secret", data_dir=data_dir
            )
            client = AIClient(settings, None)  # type: ignore[arg-type]
            self.assertIn("某甲 -> 小甲 / 甲甲", client._system_prompt)
            self.assertIn("某憨不憨 -> 某甲（叫 小甲/甲甲）", client._system_prompt)
            self.assertIn("不要用全名", client._system_prompt)
            self.assertIn("任何时候都不要写出这些人的全名", client._system_prompt)

    def test_call_as_accepts_a_single_string(self) -> None:
        from utils.ai import load_call_as

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "member_aliases.json"
            path.write_text(
                '{"call_as": {"某甲": "小甲", "某乙": "  ", "某丙": 1}}',
                encoding="utf-8",
            )
            self.assertEqual(load_call_as(path), {"某甲": ["小甲"]})

    def test_missing_call_as_is_fine(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            data_dir = Path(temp)
            (data_dir / "member_aliases.json").write_text(
                '{"aliases": {"某憨不憨": "某甲"}}', encoding="utf-8"
            )
            settings = Settings(
                app_id="app", app_secret="secret", data_dir=data_dir
            )
            client = AIClient(settings, None)  # type: ignore[arg-type]
            self.assertIn("某憨不憨 -> 某甲", client._system_prompt)
            self.assertNotIn("固定叫法", client._system_prompt)

    def test_member_ids_are_added_to_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            data_dir = Path(temp)
            (data_dir / "member_aliases.json").write_text(
                '{"ids": {"OPENID1": "某甲", "OPENID2": "某乙"}}',
                encoding="utf-8",
            )
            settings = Settings(
                app_id="app", app_secret="secret", data_dir=data_dir
            )
            client = AIClient(settings, None)  # type: ignore[arg-type]
            self.assertIn("QQ 用户 ID 与真名", client._system_prompt)
            self.assertIn("OPENID1 -> 某甲", client._system_prompt)
            self.assertIn("OPENID2 -> 某乙", client._system_prompt)

    def test_load_member_ids_ignores_invalid_entries(self) -> None:
        from utils.ai import load_member_ids

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "member_aliases.json"
            path.write_text(
                '{"ids": {"A1": "某甲", "": "某乙", "A2": "  ", "A3": 3}}',
                encoding="utf-8",
            )
            self.assertEqual(load_member_ids(path), {"A1": "某甲"})

    def test_missing_member_ids_is_fine(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            settings = Settings(
                app_id="app", app_secret="secret", data_dir=Path(temp)
            )
            client = AIClient(settings, None)  # type: ignore[arg-type]
            self.assertNotIn("QQ 用户 ID 与真名", client._system_prompt)


class DisplayNamesTests(unittest.TestCase):
    def setUp(self) -> None:
        from utils.ai import DisplayNames

        self.display = DisplayNames.build(
            {"某憨不憨": "某甲", "甲": "某甲"},
            {"某甲": ["小甲", "甲甲"]},
        )

    def test_full_name_becomes_preferred_nickname(self) -> None:
        self.assertEqual(
            self.display.apply("刚才是某甲说的"), "刚才是小甲说的"
        )

    def test_alias_becomes_preferred_nickname(self) -> None:
        self.assertEqual(self.display.apply("某憨不憨笑了"), "小甲笑了")

    def test_duplicate_parenthetical_is_collapsed(self) -> None:
        self.assertEqual(
            self.display.apply("某甲（小甲）刚才说的"), "小甲刚才说的"
        )

    def test_alternate_nickname_parenthetical_is_collapsed(self) -> None:
        self.assertEqual(
            self.display.apply("小甲（甲甲）来了"), "小甲来了"
        )

    def test_single_character_alias_is_not_rewritten(self) -> None:
        self.assertEqual(self.display.apply("甲"), "甲")

    def test_unrelated_parenthetical_is_kept(self) -> None:
        self.assertEqual(
            self.display.apply("小甲（甩尾巴）"), "小甲（甩尾巴）"
        )

    def test_no_call_as_is_a_noop(self) -> None:
        from utils.ai import DisplayNames

        empty = DisplayNames.build({"某憨不憨": "某甲"}, {})
        text = "某甲（某甲）说某甲"
        self.assertEqual(empty.apply(text), text)


class GroupContextPromptTests(unittest.TestCase):
    def test_group_context_file_is_appended(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            data_dir = Path(temp)
            (data_dir / "group_context.txt").write_text(
                "# 注释不会进入提示词\n\n这个群是一个乐队群。\n",
                encoding="utf-8",
            )
            settings = Settings(
                app_id="app", app_secret="secret", data_dir=data_dir
            )
            client = AIClient(settings, None)  # type: ignore[arg-type]
            self.assertIn("【补充背景】", client._system_prompt)
            self.assertIn("这个群是一个乐队群。", client._system_prompt)
            self.assertNotIn("注释不会进入提示词", client._system_prompt)

    def test_missing_group_context_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            settings = Settings(
                app_id="app", app_secret="secret", data_dir=Path(temp)
            )
            client = AIClient(settings, None)  # type: ignore[arg-type]
            self.assertNotIn("【补充背景】", client._system_prompt)

    def test_prompt_forbids_repeating_context(self) -> None:
        settings = Settings(app_id="app", app_secret="secret")
        client = AIClient(settings, None)  # type: ignore[arg-type]
        self.assertIn("不要复述", client._system_prompt)
        self.assertIn("小萝莉", client._system_prompt)
        self.assertIn("只写一段", client._system_prompt)
        self.assertIn("才……而已", client._system_prompt)
        self.assertIn("比较、比惨", client._system_prompt)
        self.assertIn("只使用聊天记录里实际出现过的名字", client._system_prompt)
        self.assertIn("20 字左右", client._system_prompt)
        self.assertIn("少用 emoji", client._system_prompt)
        self.assertIn("不要把名字和“主人”叠在一起", client._system_prompt)


class AIRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_transient_500_is_retried_three_times(self) -> None:
        from unittest.mock import AsyncMock, patch

        calls = 0

        async def handler(request: web.Request) -> web.Response:
            nonlocal calls
            calls += 1
            if calls < 3:
                return web.Response(
                    status=500,
                    text='{"error": {"message": "engine abort"}}',
                    content_type="application/json",
                )
            return web.json_response(
                {
                    "model": "chat-model",
                    "choices": [{"message": {"content": "好了"}}],
                    "usage": {},
                }
            )

        app = web.Application()
        app.router.add_post("/chat/completions", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        try:
            settings = Settings(
                app_id="app",
                app_secret="secret",
                ai_api_key="test-key",
                ai_base_url=f"http://127.0.0.1:{port}",
                ai_model="chat-model",
                ai_enabled=True,
                ai_timeout=5,
            )
            async with aiohttp.ClientSession() as session:
                client = AIClient(settings, session)
                with patch("utils.ai.asyncio.sleep", new=AsyncMock()):
                    reply = await client.chat("你好")
        finally:
            await runner.cleanup()

        self.assertEqual(reply, "好了")
        self.assertEqual(calls, 3)


class AIChatDisplayNameTests(unittest.IsolatedAsyncioTestCase):
    async def test_chat_output_never_contains_the_full_name(self) -> None:
        async def handler(request: web.Request) -> web.Response:
            return web.json_response(
                {
                    "model": "chat-model",
                    "choices": [
                        {"message": {"content": "某甲（小甲）刚才说的"}}
                    ],
                    "usage": {},
                }
            )

        app = web.Application()
        app.router.add_post("/chat/completions", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        try:
            with tempfile.TemporaryDirectory() as temp:
                data_dir = Path(temp)
                (data_dir / "member_aliases.json").write_text(
                    '{"aliases": {"某憨不憨": "某甲"},'
                    ' "call_as": {"某甲": ["小甲"]}}',
                    encoding="utf-8",
                )
                settings = Settings(
                    app_id="app",
                    app_secret="secret",
                    ai_api_key="test-key",
                    ai_base_url=f"http://127.0.0.1:{port}",
                    ai_model="chat-model",
                    ai_enabled=True,
                    ai_timeout=5,
                    data_dir=data_dir,
                )
                async with aiohttp.ClientSession() as session:
                    client = AIClient(settings, session)
                    reply = await client.chat("你好")
        finally:
            await runner.cleanup()

        self.assertEqual(reply, "小甲刚才说的")
        self.assertNotIn("某甲", reply)


if __name__ == "__main__":
    unittest.main()
