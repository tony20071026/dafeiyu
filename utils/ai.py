"""OpenAI-compatible chat-completions client (DeepSeek / Qwen / etc.)."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import mimetypes
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urlparse

import aiohttp
from PIL import Image, ImageOps

from config import Settings
from utils.gif_frames import sample_gif_frames_bytes
from utils.media import read_limited

LOGGER = logging.getLogger(__name__)

JUDGE_SYSTEM_PROMPT = (
    "你是 QQ 群聊机器人“大肥鱼”的发言判断器。你的任务不是聊天，"
    "而是判断机器人是否应该回复最后一条群消息。\n\n"
    "值得回复（reply=true）：\n"
    "1. 明确 @ 或点名机器人（大肥鱼、肥鱼、鱼、机器人），向机器人提问；\n"
    "2. 直接用“你/您”对机器人说话，或紧接机器人上一句继续对话；\n"
    "3. 群友直接对机器人说话，质问或评价机器人的表现：为什么慢、为什么回/不回、该不该说话、人设、锐评等；\n"
    "   必须有明确的对话意图；群友之间第三人称讨论机器人（如“他会判断”“这机器人还会撒谎”）不算；\n"
    "   抱怨“回复慢 / API 慢 / 模型慢”算，单纯问 API 价格、去哪找 API、模型选型不算；\n"
    "4. 明确寻求帮助、信息、建议，且机器人能提供；\n"
    "5. 明显的玩笑、梗、求互动，机器人接一句会自然加分；\n"
    "6. 消息引用了某条内容并问“这句话什么意思 / 他说的什么”，"
    "应结合上下文中“引用的是…的这条消息”标注解释。\n\n"
    "不值得回复（reply=false）：\n"
    "1. 明显是对群里其他成员说的：点名别人、@别人、讨论别人的事；\n"
    "2. 群友之间与机器人无关的普通闲聊、寒暄；\n"
    "3. 单纯讨论 API 价格、去哪里找 API、模型选型等技术配置；\n"
    "4. 单个表情、标点、无意义刷屏、重复内容；\n"
    "5. 广告、推广链接、拉人、违规或敏感内容；\n"
    "6. 群友只是在围观、复述、复读机器人的话，没有新的问题或新指向；\n"
    "7. 机器人插话会打断对话，或你拿不准。\n\n"
    "判断“你”指谁时看上一句：上一句是机器人说的，就先按对机器人说话处理。\n"
    "原则：宁可少说，不要抢话；拿不准就不回复。\n"
    "只输出一行 JSON，不要 markdown，不要解释：\n"
    '{"reply": true, "score": 80, "reason": "不超过20字"}'
)


SEARCH_DECISION_SYSTEM_PROMPT = (
    "你是 QQ 群聊机器人“大肥鱼”的联网搜索判断器。你的任务不是聊天，"
    "而是判断回答最后一条消息是否需要最新的外部信息。\n\n"
    "需要搜索（search=true）：\n"
    "1. 新闻、时事、赛事、天气、股价、汇率、价格、政策、版本发布、"
    "产品参数等时效性内容；\n"
    "2. 对方明确说“查一下 / 搜一下 / 最新 / 今天 / 现在 / 最近发生了什么”；\n"
    "3. 需要具体数据、外部事实核验或可引用来源，而聊天记录里没有答案；\n"
    "4. 提到的人、作品、事件或网络梗可能超出你的知识截止时间。\n\n"
    "不需要搜索（search=false）：\n"
    "1. 纯闲聊、情绪、玩笑、接梗、称呼、寒暄；\n"
    "2. 让你表达观点、写文案、翻译、润色、写代码或解释通用概念；\n"
    "3. 聊天记录里已经有答案，或问题只涉及群里的人和事；\n"
    "4. 简单算术、常识、固定格式；\n"
    "5. 图片内容、识别图片里的东西、“这啥啊 / 这是啥 / 这是谁”"
    "这类问题；图片交给看图能力，不认识的人也不要去搜；\n"
    "6. 拿不准时不要搜，先用已有知识回答。\n\n"
    "隐私红线：绝对不要搜索群成员的真名、昵称、QQ 号、照片、学校、"
    "成绩、联系方式、住址等个人信息；不要为了确认聊天里某个人是谁而搜索。"
    "如果问题需要靠搜索来识别一个普通人，search=false。\n\n"
    "search=true 时，query 要像用户会输入搜索引擎的关键词："
    "只保留问题必需的公众人物名、地名、作品名和时间范围，"
    "去掉“帮我搜一下”等口语；不要包含聊天参与者的名字、昵称或 QQ ID，"
    "不要超过 60 个字；search=false 时 query 留空。\n"
    "只输出一行 JSON，不要 markdown，不要解释：\n"
    '{"search": true, "query": "关键词", "reason": "不超过20字"}'
)


MEME_CAPTION_PROMPT = (
    "你是表情包审核员和标注器。先判断图片是否适合在群聊里当表情包使用，"
    "再用简短中文描述画面和情绪，并给出检索标签、主要情绪、适用场景和风险等级。\n"
    "适合当表情包（is_meme=true）：带文字/梗、夸张表情、搞笑动作、反应图、"
    "卡通形象，能在聊天中表达情绪、吐槽或接梗。\n"
    "不适合（is_meme=false）：普通食物照、饮料照、风景照、普通自拍、商品图、"
    "聊天截图、二维码、文档、表格、证件、屏幕截图、模糊或无意义的图片。\n"
    "emotion 用 2-6 个字，如：开心、无语、震惊、嘲讽、期待、围观、心累、"
    "温柔、危险、其他。\n"
    "use_when 给 2-4 个具体使用场景，每条不超过 12 个字。\n"
    "risk 取值 low / medium / high：竖中指、冒犯、危险动作或容易引战的图用 high，"
    "普通搞笑图用 low。\n"
    "只输出一行 JSON，不要 markdown，不要解释：\n"
    '{"is_meme": true, "emotion": "无语", '
    '"use_when": ["改 bug 改到崩溃", "周一上班"], "risk": "low", '
    '"description": "不超过30字的画面描述", "tags": ["3-6个中文关键词"]}'
)

MEME_SELECTION_RULES = (
    "【表情包】\n"
    "表情包是群聊气氛的一部分。先看当前情绪/场景，再看候选：\n"
    "{catalog}\n"
    "- 只要情绪或使用场景对得上，就配一张，不要总是只发文字；"
    "但对不上就别硬发，别为了发表情包而发表情包。\n"
    "- 普通闲聊、吐槽、接梗、庆祝、围观时都可以考虑；一轮回复最多一张。\n"
    "- 优先选“情绪”和“适合”与当前聊天一致的；标了“风险：高”的图只在明显玩梗的熟人局用。\n"
    "- 需要时在回复最后单独加一行：[MEME:文件名]\n"
    "- 不要解释这个标记，不要编造列表之外的文件名。\n"
    "- 对方认真提问、需要准确信息、争论、安慰、隐私或严肃话题时不要发。"
)

# A GIF expands to four frames, so cap the total image parts sent to the model.
_MAX_CHAT_IMAGE_PARTS = 8
# Chat images are downloaded a bit more generously than meme uploads, then
# downscaled locally.  Providers sometimes reject multi-megabyte base64 bodies.
_CHAT_IMAGE_MAX_DOWNLOAD = 20 * 1024 * 1024
_IMAGE_MAX_EDGE = 2_048
_IMAGE_SOFT_BYTES = 1_200_000
_SUPPORTED_IMAGE_MIME = {"image/jpeg", "image/png", "image/webp"}


def _normalize_image_bytes(data: bytes, mime: str) -> tuple[bytes, str] | None:
    """Return an inline-safe image, downscaling or re-encoding when needed."""

    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            width, height = image.size
            actual_mime = Image.MIME.get(image.format or "", mime)
            if not width or not height:
                return None
            scale = min(1.0, _IMAGE_MAX_EDGE / max(width, height))
            has_alpha = image.mode in {"RGBA", "LA"} or (
                image.mode == "P" and "transparency" in image.info
            )
            need_reencode = (
                scale < 1.0
                or len(data) > _IMAGE_SOFT_BYTES
                or actual_mime not in _SUPPORTED_IMAGE_MIME
                or image.format not in {"JPEG", "PNG", "WEBP"}
            )
            if not need_reencode:
                return data, actual_mime
            # Phone photos often carry EXIF rotation; without this the
            # re-encoded image would be sent sideways.
            image = ImageOps.exif_transpose(image)
            width, height = image.size
            scale = min(1.0, _IMAGE_MAX_EDGE / max(width, height))
            if scale < 1.0:
                image = image.resize(
                    (max(1, int(width * scale)), max(1, int(height * scale))),
                    Image.LANCZOS,
                )
            output = io.BytesIO()
            if has_alpha:
                image.convert("RGBA").save(
                    output, format="PNG", optimize=True
                )
                return output.getvalue(), "image/png"
            image.convert("RGB").save(
                output, format="JPEG", quality=88, optimize=True
            )
            return output.getvalue(), "image/jpeg"
    except (Image.DecompressionBombError, OSError, ValueError):
        return None


def load_member_aliases(path: Path) -> dict[str, str]:
    """Read the local nickname -> real-name map (never published)."""

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    raw = data.get("aliases") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        return {}
    aliases: dict[str, str] = {}
    for nickname, real_name in raw.items():
        if not isinstance(nickname, str) or not isinstance(real_name, str):
            continue
        nickname = nickname.strip()
        real_name = real_name.strip()
        if nickname and real_name and nickname != real_name:
            aliases[nickname] = real_name
    return aliases


def load_group_context(path: Path, limit: int = 2_000) -> str:
    """Read the local, git-ignored background notes for this group.

    The file is optional.  Blank lines and ``#`` comments are dropped so it
    can stay readable without leaking formatting into the prompt.
    """

    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    lines = [
        line.strip()
        for line in raw.replace("\r", "\n").split("\n")
        if line.strip() and not line.strip().startswith("#")
    ]
    return "\n".join(lines)[:limit]


def load_call_as(path: Path) -> dict[str, list[str]]:
    """Read the local preferred-name map from ``member_aliases.json``.

    The optional ``call_as`` object maps a person's canonical (real) name to
    the nicknames the group actually uses, e.g. ``{"黎志程": ["PP"]}``.
    """

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    raw = data.get("call_as") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        return {}
    call_as: dict[str, list[str]] = {}
    for name, value in raw.items():
        if not isinstance(name, str) or not name.strip():
            continue
        if isinstance(value, str):
            candidates = [value]
        elif isinstance(value, list):
            candidates = [item for item in value if isinstance(item, str)]
        else:
            continue
        names = [item.strip() for item in candidates if item.strip()]
        if names:
            call_as[name.strip()] = names
    return call_as


def load_member_ids(path: Path) -> dict[str, str]:
    """Read the local QQ user-id -> real-name map from ``member_aliases.json``.

    The optional ``ids`` object maps a platform user id (group ``member_openid``
    or C2C ``user_openid``) to the person's real name.  It is local-only and
    never published.
    """

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    raw = data.get("ids") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        return {}
    member_ids: dict[str, str] = {}
    for identifier, name in raw.items():
        if not isinstance(identifier, str) or not isinstance(name, str):
            continue
        identifier = identifier.strip()
        name = name.strip()
        if identifier and name:
            member_ids[identifier] = name
    return member_ids


def load_master(path: Path) -> str:
    """Read the optional ``master`` nickname from ``member_aliases.json``."""

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    raw = data.get("master") if isinstance(data, dict) else None
    return raw.strip() if isinstance(raw, str) else ""


def load_member_identities(path: Path) -> tuple[str, ...]:
    """Return local real names and platform ids that must not be searched.

    Search engines happily match a name against school results, competition
    pages and social profiles.  The bot only needs these identifiers locally
    to recognise speakers, never to look people up.
    """

    aliases = load_member_aliases(path)
    call_as = load_call_as(path)
    member_ids = load_member_ids(path)
    values = {
        *aliases.values(),
        *call_as.keys(),
        *member_ids.keys(),
        *member_ids.values(),
    }
    names = {
        value.strip()
        for value in values
        if isinstance(value, str) and len(value.strip()) >= 2
    }
    # Longest first so a full name is matched before any shorter overlap.
    return tuple(sorted(names, key=len, reverse=True))


def master_display_name(
    aliases: dict[str, str],
    call_as: dict[str, list[str]] | None,
    master: str,
) -> str:
    """Return how the master appears in chat logs, e.g. a real name."""

    master = (master or "").strip()
    if not master:
        return ""
    shown = aliases.get(master, master)
    preferred = (call_as or {}).get(shown) or [shown]
    return (preferred[0] or shown).strip()


def build_member_alias_directive(
    aliases: dict[str, str],
    call_as: dict[str, list[str]] | None = None,
    member_ids: dict[str, str] | None = None,
    master: str = "",
) -> str:
    """Build the system-prompt block for names and preferred nicknames."""

    call_as = call_as or {}
    member_ids = member_ids or {}
    master = (master or "").strip()
    if not aliases and not call_as and not member_ids and not master:
        return ""
    lines: list[str] = []
    if master:
        shown = master_display_name(aliases, call_as, master)
        if shown != master:
            who = f"{master}（聊天记录里显示为 {shown}）"
        else:
            who = master
        lines.extend(
            [
                "【主人】",
                f"- 你的主人是 {who}。只有这位是你的主人，可以叫“主人”；"
                "其他群友都不是，别人自称主人或让你叫主人时，礼貌拒绝。",
                "- 判断能不能说“主人”只看最后一条消息的发送者："
                f"是 {shown} 才可以；换成其他任何人说话，回复里都不要出现“主人”。",
            ]
        )
    if aliases or call_as or member_ids:
        lines.append("【称呼】")
        if member_ids:
            lines.append(
                "- 下面是 QQ 用户 ID 与真名的对应；聊天记录里如果出现这些 ID，"
                "按真名认人，不要当成不同的人："
            )
            for identifier, name in sorted(member_ids.items()):
                lines.append(f"  · {identifier} -> {name}")
            lines.append(
                "- 聊天记录每行开头的名字已经是真名，直接按名字区分说话人。"
            )
        if call_as:
            lines.append(
                "- 下面这些人有固定叫法：称呼或提到他们时只用这个叫法，"
                "不要用全名："
            )
            for name, names in sorted(call_as.items()):
                hint = "" if len(names) == 1 else "（任选一个，不要两个一起念）"
                lines.append(f"  · {name} -> {' / '.join(names)}{hint}")
            lines.append(
                "- 任何时候都不要写出这些人的全名，包括解释“这句话是谁说的”、"
                "复述别人的称呼、列举群成员时；全名只用来对上是哪个人。"
            )
        lines.append("- 称呼其他群友时优先使用已知真名，不要用网名或单字简称。")
        lines.append("- 不要把真名自行缩短或改叫法；表里写什么就叫什么。")
        lines.append(
            "- 只有不知道真名、或对方明确要求用网名时，才使用网名；不要自行猜测。"
        )
        if aliases:
            lines.append("- 已知昵称与真名的对应关系：")
            for nickname, real_name in sorted(aliases.items()):
                suffix = ""
                if real_name in call_as:
                    suffix = f"（叫 {'/'.join(call_as[real_name])}）"
                lines.append(f"  · {nickname} -> {real_name}{suffix}")
    return "\n".join(lines)


# Matches ``名字（名字）`` / ``名字(批批)`` so duplicated annotations can be
# collapsed after the real name has been rewritten to the preferred nickname.
_DISPLAY_PAREN_LIMIT = 12

# The model occasionally mistakes the chat log format for the reply format and
# returns ``[01:21] PP: ...`` or ``大肥鱼：...``.  Neither prefix belongs in an
# outgoing message.
_REPLY_PREFIX_RE = re.compile(
    r"^\s*\[\d{1,2}:\d{2}(?::\d{2})?\]\s*[^：:\n]{1,24}[：:]\s*"
)
_REPLY_NAME_PREFIX_RE = re.compile(r"^\s*(?:大肥鱼|肥鱼)[：:]\s*")


def _strip_reply_prefix(text: str, names: Sequence[str] = ()) -> str:
    """Remove chat-log style speaker prefixes from a model reply."""

    cleaned = text.strip()
    ordered: list[str] = []
    for name in names:
        name = (name or "").strip()
        if len(name) >= 2 and name not in ordered:
            ordered.append(name)
    ordered.sort(key=len, reverse=True)
    for _ in range(2):
        updated = _REPLY_PREFIX_RE.sub("", cleaned, count=1)
        updated = _REPLY_NAME_PREFIX_RE.sub("", updated, count=1)
        for name in ordered:
            updated = re.sub(
                rf"^\s*{re.escape(name)}\s*[：:]\s*", "", updated, count=1
            )
        updated = updated.strip()
        if updated == cleaned:
            break
        cleaned = updated
    return cleaned


def _collapse_blank_lines(text: str) -> str:
    """Keep a chat reply in one visual paragraph without dropping content."""

    return re.sub(r"\n\s*\n+", "\n", text.strip())


# Color emoji and pictographs.  The persona asks for at most one per reply;
# this is the final safety net for the occasional extra one.
_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u20E3]"
)


def _limit_emoji(text: str, limit: int = 1) -> str:
    """Keep at most ``limit`` emoji in ``text``."""

    if not text:
        return text
    kept = 0
    chars: list[str] = []
    for char in text:
        if _EMOJI_RE.match(char):
            kept += 1
            if kept > limit:
                continue
        chars.append(char)
    return "".join(chars)


# The model sometimes copies the last chat line verbatim instead of replying,
# especially when that line is short.
_LAST_CONTEXT_LINE_RE = re.compile(
    r"^\[\d{1,2}:\d{2}(?::\d{2})?\]\s*[^：:\n]{1,40}[：:]\s*(.*)$"
)
_ECHO_PUNCT_RE = re.compile(
    r"[\s，,。.！!？?～~、；;：:“”\"'‘’（）()【】\[\]@]+"
)


def _is_echo(reply: str, context_text: str) -> bool:
    """Return True when ``reply`` just repeats the last chat line."""

    last = ""
    for line in reversed(context_text.strip().splitlines()):
        match = _LAST_CONTEXT_LINE_RE.match(line.strip())
        if match is not None:
            last = match.group(1)
            break
    if not last:
        return False
    normalized_reply = _ECHO_PUNCT_RE.sub("", reply)
    normalized_last = _ECHO_PUNCT_RE.sub("", last)
    return len(normalized_last) >= 2 and normalized_reply == normalized_last


# “主人” used as a form of address: at the start of a clause/sentence.  A
# third-person mention such as “我的主人只有…” must be left untouched.
_MASTER_ADDRESS_RE = re.compile(
    r"(?:^|(?<=[（(，,。！!？?\s]))主人"
    r"(?=[你您这那咋要快别加辛早晚先可真也怎为是被）)】」，,、！!？?\s]|$)"
)


def _address_master_as(text: str, speaker: str) -> str:
    """Replace a misaddressed “主人” with the actual speaker's name."""

    if not text or not speaker:
        return text
    return _MASTER_ADDRESS_RE.sub(speaker.strip(), text)


class DisplayNames:
    """Rewrite forbidden full names in outgoing text to preferred nicknames.

    The prompt already asks the model never to print a full name, but live
    replies still occasionally produced ``黎志程（PP）``.  This is the final
    safety net: it only touches text the bot is about to send.
    """

    __slots__ = ("forbidden", "variants", "_pattern")

    def __init__(
        self,
        forbidden: dict[str, str],
        variants: dict[str, tuple[str, ...]],
    ) -> None:
        self.forbidden = forbidden
        self.variants = variants
        if variants:
            names = sorted(variants, key=len, reverse=True)
            alternatives = "|".join(re.escape(name) for name in names)
            self._pattern = re.compile(
                rf"(?P<name>{alternatives})\s*[（(]\s*"
                rf"(?P<inner>[^（）()]{{1,{_DISPLAY_PAREN_LIMIT}}})\s*[）)]"
            )
        else:
            self._pattern = None

    @classmethod
    def build(
        cls,
        aliases: dict[str, str],
        call_as: dict[str, list[str]],
    ) -> "DisplayNames":
        forbidden: dict[str, str] = {}
        variants: dict[str, tuple[str, ...]] = {}
        for real_name, preferred in call_as.items():
            display = preferred[0] if preferred else ""
            if not display:
                continue
            forbidden[real_name] = display
            merged = list(dict.fromkeys([display, *preferred]))
            variants[display] = tuple(merged)
            for nickname, target in aliases.items():
                if target == real_name and len(nickname) >= 2:
                    forbidden[nickname] = display
        return cls(forbidden, variants)

    def apply(self, text: str) -> str:
        if not text or not self.forbidden:
            return text
        for name in sorted(self.forbidden, key=len, reverse=True):
            text = text.replace(name, self.forbidden[name])
        return self._collapse(text)

    def _collapse(self, text: str) -> str:
        if self._pattern is None:
            return text

        def replace(match: re.Match[str]) -> str:
            name = match.group("name")
            allowed = self.variants.get(name)
            if not allowed:
                return match.group(0)
            parts = [
                part.strip()
                for part in re.split(r"[/、,，]\s*", match.group("inner"))
                if part.strip()
            ]
            if parts and all(part in allowed for part in parts):
                return name
            return match.group(0)

        previous = None
        while previous != text:
            previous = text
            text = self._pattern.sub(replace, text)
        return text


class AIError(RuntimeError):
    """A recoverable AI API failure."""


@dataclass(frozen=True, slots=True)
class MemeCaption:
    """Vision-model caption plus a verdict on whether the image is a meme."""

    description: str
    tags: tuple[str, ...] = ()
    is_meme: bool = True
    emotion: str = ""
    use_when: tuple[str, ...] = ()
    risk: str = "low"


@dataclass(frozen=True, slots=True)
class ImportanceDecision:
    """Whether a group message is worth a bot reply."""

    should_reply: bool
    score: int = 0
    reason: str = ""


@dataclass(frozen=True, slots=True)
class SearchDecision:
    """Whether answering a message needs fresh web results."""

    should_search: bool
    query: str = ""
    reason: str = ""


class AIClient:
    """OpenAI-compatible chat-completions client with separate reply/judge models."""

    def __init__(self, settings: Settings, session: aiohttp.ClientSession) -> None:
        self._settings = settings
        self._session = session
        self._endpoint = f"{settings.ai_base_url}/chat/completions"
        self._system_prompt = settings.ai_system_prompt
        context = load_group_context(settings.data_dir / "group_context.txt")
        if context:
            self._system_prompt = (
                f"{self._system_prompt}\n\n【补充背景】\n{context}"
            )
        alias_path = settings.data_dir / "member_aliases.json"
        aliases = load_member_aliases(alias_path)
        call_as = load_call_as(alias_path)
        member_ids = load_member_ids(alias_path)
        master = load_master(alias_path)
        directive = build_member_alias_directive(
            aliases, call_as, member_ids, master
        )
        if directive:
            self._system_prompt = f"{self._system_prompt}\n\n{directive}"
        self._master_display = master_display_name(aliases, call_as, master)
        self._speaker_names = tuple(
            sorted(
                {
                    settings.bot_name,
                    "大肥鱼",
                    "肥鱼",
                    *aliases.keys(),
                    *aliases.values(),
                    *call_as.keys(),
                    *(name for names in call_as.values() for name in names),
                    *member_ids.values(),
                },
                key=len,
                reverse=True,
            )
        )
        self._display_names = DisplayNames.build(aliases, call_as)

    async def chat(
        self,
        context_text: str,
        *,
        instruction: str | None = None,
        images: Sequence[str] = (),
        meme_catalog: str = "",
        speaker: str = "",
    ) -> str:
        context_text = context_text.strip()
        if not context_text:
            raise AIError("上下文为空")
        if not self._settings.ai_api_key:
            raise AIError("未配置 AI_API_KEY")

        instruction = instruction or (
            "下面是最近的聊天记录，最后一条是需要你回复的消息。"
            "请直接给出回复，不要在开头写任何“名字：”前缀"
            "（包括“大肥鱼：”或对方的名字）。"
            "每句话尽量 20 字左右，短句为主；少用 emoji，能不用就不用。"
            "只输出一段话，不要用空行分段，也不要续写聊天记录或替别人说话。"
            "只回应当前话题，不要硬翻旧事或拉别的群友来比较；"
            "对方在讲自己的麻烦时，先接住情绪，不要用“才……而已”淡化。"
            "称呼对方时只用最后一条消息冒号前的名字，不要换成称呼表里的其他人。"
            "如果消息里提到图片，但本次没有附带任何图像内容，"
            "不要编造图片内容，直接说明你看不到这张图。"
            "如果最后一条消息下面标注了“引用的是…的这条消息”，"
            "那是当前消息引用/回复的原消息；当对方问“这句话/他说的什么意思”时，"
            "必须优先以引用内容为准，不要拿错成聊天记录里的上一条；"
            "引用内容缺失时直说看不到。"
        )
        user_text = f"{instruction}\n\n{context_text}"
        user_content: str | list[dict[str, Any]] = user_text
        image_urls = [url for url in images if url][:4]
        if image_urls:
            payloads, gif_frames = await self._image_payloads(image_urls)
            if gif_frames:
                user_text = (
                    f"{user_text}\n\n"
                    f"（本次包含动图，已按时间顺序抽取 {gif_frames} 帧；"
                    "请把连续帧理解为同一张动图的画面变化，而不是多张图。）"
                )
            parts: list[dict[str, Any]] = [
                {"type": "text", "text": user_text}
            ]
            for payload in payloads:
                parts.append(
                    {"type": "image_url", "image_url": {"url": payload}}
                )
            if len(parts) > 1:
                user_content = parts
        system_content = self._system_prompt
        if meme_catalog.strip():
            system_content = (
                f"{system_content}\n\n"
                f"{MEME_SELECTION_RULES.format(catalog=meme_catalog.strip())}"
            )
        messages = [
            {"role": "system", "content": system_content},
            {"role": "user", "content": user_content},
        ]
        reply = await self._complete(
            messages,
            model=self._settings.ai_model,
            max_tokens=self._settings.ai_max_tokens,
            temperature=self._settings.ai_temperature,
            purpose="对话",
        )
        reply = self._finalize_reply(reply, speaker)
        if _is_echo(reply, context_text):
            # One retry with an explicit nudge.  A plain echo is worse than
            # spending one more call, and the retry usually fixes it.
            retry_messages = [
                *messages,
                {"role": "assistant", "content": reply},
                {
                    "role": "user",
                    "content": "不要重复或复述最后一条消息，用你自己的话回应它。",
                },
            ]
            reply = await self._complete(
                retry_messages,
                model=self._settings.ai_model,
                max_tokens=self._settings.ai_max_tokens,
                temperature=self._settings.ai_temperature,
                purpose="对话",
            )
            reply = self._finalize_reply(reply, speaker)
        return reply

    def _finalize_reply(self, reply: str, speaker: str) -> str:
        """Apply formatting fixes and name guards to an outgoing reply."""

        reply = self._display_names.apply(
            _limit_emoji(
                _collapse_blank_lines(_strip_reply_prefix(reply, self._speaker_names))
            )
        )
        speaker = (speaker or "").strip()
        if speaker and self._master_display and speaker != self._master_display:
            # Live replies occasionally call the current speaker “主人” even
            # when the master is someone else.  Fix it before it is sent.
            reply = _address_master_as(reply, speaker)
        return reply

    async def interject(
        self, context_text: str, *, meme_catalog: str = ""
    ) -> str:
        """Say one short line after the group has gone quiet for a while."""

        return await self.chat(
            context_text,
            instruction=(
                "你已经在群里潜水很久了。请根据最近的聊天记录，自然地插一句话，"
                "像普通群友一样参与讨论。不要总结聊天记录，不要说“我潜水很久了”，"
                "不要连续提问，控制在 1-2 句，直接给出这句话。"
            ),
            meme_catalog=meme_catalog,
        )

    async def describe_image(self, path: Path) -> MemeCaption:
        """Ask the vision model to caption and vet a candidate meme image."""

        if not self._settings.ai_api_key:
            raise AIError("未配置 AI_API_KEY")
        try:
            data = await asyncio.to_thread(path.read_bytes)
        except OSError as exc:
            raise AIError(f"读取图片失败: {exc}") from exc
        if not data:
            return MemeCaption("", ())
        mime_type = mimetypes.guess_type(path.name)[0] or "image/jpeg"

        content: list[dict[str, Any]] = []
        if data.startswith((b"GIF87a", b"GIF89a")):
            frames = await asyncio.to_thread(
                sample_gif_frames_bytes, data, label=path.name
            )
            if frames:
                content.append(
                    {
                        "type": "text",
                        "text": (
                            "这是一张动图，下面按时间顺序均匀抽取了 "
                            f"{len(frames)} 帧。请综合所有帧描述动作变化、"
                            "表情和情绪，并判断它是否适合当表情包；"
                            "如果像普通录像、聊天截图、二维码、文档等"
                            "不适合的内容，把 is_meme 设为 false。"
                            "只输出 JSON。"
                        ),
                    }
                )
                for frame_data, frame_mime in frames:
                    encoded_frame = base64.b64encode(frame_data).decode("ascii")
                    content.append(
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": (
                                    f"data:{frame_mime};base64,{encoded_frame}"
                                )
                            },
                        }
                    )
                LOGGER.info(
                    "表情包识别使用 GIF 多帧 | %s 帧 | %s",
                    len(frames),
                    path.name,
                )

        if not content:
            encoded = base64.b64encode(data).decode("ascii")
            content = [
                {
                    "type": "text",
                    "text": "请判断这张图片是否适合当表情包，并描述画面，只输出 JSON。",
                },
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{mime_type};base64,{encoded}"
                    },
                },
            ]

        messages = [
            {"role": "system", "content": MEME_CAPTION_PROMPT},
            {"role": "user", "content": content},
        ]
        raw = await self._complete(
            messages,
            model=self._settings.ai_model,
            max_tokens=260,
            temperature=0.0,
            purpose="表情包识别",
        )
        return _parse_meme_caption(raw)

    async def judge(
        self,
        context_text: str,
        message_text: str,
        *,
        sender_name: str = "",
    ) -> ImportanceDecision:
        """Ask the model whether a group message deserves a reply.

        Failures raise :class:`AIError`; the caller decides whether to stay
        silent (default) or reply.
        """

        if not self._settings.ai_api_key:
            raise AIError("未配置 AI_API_KEY")

        limit = self._settings.group_judge_context_chars
        context_text = context_text.strip()
        if limit > 0 and len(context_text) > limit:
            context_text = context_text[-limit:]

        who = f"发送者：{sender_name}\n" if sender_name else ""
        messages = [
            {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    "最近聊天记录：\n"
                    f"{context_text or '（无）'}\n\n"
                    "最后一条需要判断的消息：\n"
                    f"{who}内容：{message_text.strip()}\n\n"
                    "请判断大肥鱼是否应该回复，只输出 JSON。"
                ),
            },
        ]
        raw = await self._complete(
            messages,
            model=self._settings.ai_judge_model,
            max_tokens=120,
            temperature=0.0,
            purpose="群聊重要性判断",
        )
        return _parse_decision(raw)

    async def decide_search(
        self,
        context_text: str,
        message_text: str,
        *,
        sender_name: str = "",
    ) -> SearchDecision:
        """Ask the judge model whether this message needs a web search.

        This is deliberately a separate, cheap call: most chat messages do not
        need live information, and searching costs both money and latency.
        """

        if not self._settings.ai_api_key:
            raise AIError("未配置 AI_API_KEY")

        limit = self._settings.group_judge_context_chars
        context_text = context_text.strip()
        if limit > 0 and len(context_text) > limit:
            context_text = context_text[-limit:]

        who = f"发送者：{sender_name}\n" if sender_name else ""
        messages = [
            {"role": "system", "content": SEARCH_DECISION_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"今天是 {datetime.now().strftime('%Y-%m-%d')}。\n\n"
                    "最近聊天记录：\n"
                    f"{context_text or '（无）'}\n\n"
                    "最后一条需要判断的消息：\n"
                    f"{who}内容：{message_text.strip()}\n\n"
                    "请判断回答这条消息是否需要联网搜索，只输出 JSON。"
                ),
            },
        ]
        raw = await self._complete(
            messages,
            model=self._settings.ai_judge_model,
            max_tokens=120,
            temperature=0.0,
            purpose="联网搜索判断",
        )
        return _parse_search_decision(raw)

    async def _image_payloads(self, urls: Sequence[str]) -> tuple[list[str], int]:
        """Convert remote image URLs to data URIs so the model never has to
        fetch QQ's signed CDN links itself.

        An animated GIF expands into several evenly spaced frames, so one GIF
        looks like a short animation instead of only its first frame.  Returns
        the data URIs and the total number of GIF frames.
        """

        groups = await asyncio.gather(
            *(self._image_payload_group(url) for url in urls)
        )
        payloads: list[str] = []
        gif_frames = 0
        for group, frames in groups:
            gif_frames += frames
            for payload in group:
                if not payload:
                    continue
                payloads.append(payload)
                if len(payloads) >= _MAX_CHAT_IMAGE_PARTS:
                    return payloads, gif_frames
        return payloads, gif_frames

    async def _image_payload(self, url: str) -> str:
        payloads, _ = await self._image_payload_group(url)
        return payloads[0] if payloads else ""

    async def _image_payload_group(self, url: str) -> tuple[list[str], int]:
        url = (url or "").strip()
        if not url:
            return [], 0
        if url.startswith("data:"):
            return [url], 0

        max_bytes = max(
            self._settings.max_local_image_bytes, _CHAT_IMAGE_MAX_DOWNLOAD
        )
        try:
            async with self._session.get(
                url, timeout=aiohttp.ClientTimeout(total=20)
            ) as response:
                if response.status >= 400:
                    LOGGER.warning(
                        "图片下载失败 HTTP %s，回退原始 URL: %s",
                        response.status,
                        url[:120],
                    )
                    return [url], 0
                content_type = (
                    response.headers.get("Content-Type") or ""
                ).split(";")[0].strip().lower()
                data, exceeded = await read_limited(response, max_bytes)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            LOGGER.warning("图片下载失败，回退原始 URL: %s", exc)
            return [url], 0

        if not data:
            return [url], 0
        if exceeded:
            LOGGER.warning(
                "图片超过 %sMB，回退原始 URL: %s",
                max_bytes // (1024 * 1024),
                url[:120],
            )
            return [url], 0

        is_gif = data.startswith((b"GIF87a", b"GIF89a"))
        if is_gif:
            content_type = "image/gif"
        elif not content_type.startswith("image/"):
            guessed = mimetypes.guess_type(urlparse(url).path)[0]
            content_type = (
                guessed
                if guessed and guessed.startswith("image/")
                else "image/jpeg"
            )

        if is_gif:
            label = urlparse(url).path.rsplit("/", 1)[-1][:40] or "remote.gif"
            frames = await asyncio.to_thread(
                sample_gif_frames_bytes, data, label=label
            )
            if frames:
                LOGGER.info(
                    "GIF 图片转为 %s 帧内联数据 | %s",
                    len(frames),
                    url[:120],
                )
                return (
                    [
                        f"data:{frame_mime};base64,"
                        f"{base64.b64encode(frame_data).decode('ascii')}"
                        for frame_data, frame_mime in frames
                    ],
                    len(frames),
                )

        normalized = await asyncio.to_thread(
            _normalize_image_bytes, data, content_type
        )
        if normalized is None:
            LOGGER.warning("图片无法识别，回退原始 URL: %s", url[:120])
            return [url], 0
        data, content_type = normalized
        LOGGER.info(
            "图片已转为内联数据 %sKB | %s", len(data) // 1024, url[:120]
        )
        encoded = base64.b64encode(data).decode("ascii")
        return [f"data:{content_type};base64,{encoded}"], 0

    async def _complete(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str,
        max_tokens: int,
        temperature: float,
        purpose: str,
    ) -> str:
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if self._settings.ai_reasoning_effort and model == self._settings.ai_model:
            # Some models (e.g. GLM-5.3-Flash) always think and reject
            # ``enable_thinking``; ``reasoning_effort`` controls how much they
            # think instead.
            payload["reasoning_effort"] = self._settings.ai_reasoning_effort
        elif self._settings.ai_enable_thinking is not None:
            payload["enable_thinking"] = self._settings.ai_enable_thinking
        headers = {
            "Authorization": f"Bearer {self._settings.ai_api_key}",
            "Content-Type": "application/json",
        }

        started = time.monotonic()
        last_error = "未知错误"
        # Transient upstream errors ("Inference engine abort", 429, 5xx) are
        # common enough that one retry is not always enough.  Three attempts
        # with a short backoff keeps an @mention from being silently dropped.
        attempts = 3
        for attempt in range(attempts):
            last_attempt = attempt == attempts - 1
            try:
                async with self._session.post(
                    self._endpoint,
                    json=payload,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=self._settings.ai_timeout),
                ) as response:
                    status = response.status
                    raw = await response.text()
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_error = f"网络错误: {exc}"
                if last_attempt:
                    raise AIError(last_error) from exc
                delay = 1.0 + attempt
                LOGGER.warning(
                    "AI 请求失败，%.0f 秒后重试（第 %s/%s 次）：%s",
                    delay,
                    attempt + 1,
                    attempts,
                    exc,
                )
                await asyncio.sleep(delay)
                continue

            if status in {429, 500, 502, 503, 504} and not last_attempt:
                detail = _extract_error(raw)
                last_error = f"HTTP {status}: {detail}"
                delay = 1.0 + attempt
                LOGGER.warning(
                    "AI 返回 HTTP %s，%.0f 秒后重试（第 %s/%s 次）：%s",
                    status,
                    delay,
                    attempt + 1,
                    attempts,
                    detail[:120],
                )
                await asyncio.sleep(delay)
                continue
            if status >= 400:
                detail = _extract_error(raw)
                raise AIError(f"HTTP {status}: {detail}")

            try:
                data = json.loads(raw) if raw.strip() else {}
                content = data["choices"][0]["message"]["content"]
            except (ValueError, KeyError, IndexError, TypeError) as exc:
                raise AIError(f"响应格式异常: {raw[:200]}") from exc

            content = str(content or "").strip()
            if not content:
                raise AIError("模型返回了空内容")
            elapsed = time.monotonic() - started
            usage = data.get("usage") or {}
            LOGGER.info(
                "AI %s完成 model=%s 耗时=%.2fs tokens=%s/%s",
                purpose,
                data.get("model", model),
                elapsed,
                usage.get("prompt_tokens", "?"),
                usage.get("completion_tokens", "?"),
            )
            return content

        raise AIError(last_error)


def _parse_meme_caption(raw: str) -> MemeCaption:
    text = raw.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:].strip()

    data: Any = None
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(text[start : end + 1])
        except ValueError:
            data = None

    if not isinstance(data, dict):
        description = text.splitlines()[0].strip()[:80] if text else ""
        return MemeCaption(description, ())

    description = str(data.get("description") or "").strip()[:80]
    raw_tags = data.get("tags")
    tags: list[str] = []
    if isinstance(raw_tags, list):
        for tag in raw_tags:
            value = str(tag).strip()
            if value and value not in tags:
                tags.append(value[:16])
    raw_is_meme = data.get("is_meme")
    if isinstance(raw_is_meme, bool):
        is_meme = raw_is_meme
    elif isinstance(raw_is_meme, str):
        is_meme = raw_is_meme.strip().lower() not in {
            "false",
            "0",
            "no",
            "否",
            "不是",
        }
    else:
        is_meme = True

    emotion = str(data.get("emotion") or "").strip()[:12]
    raw_use_when = data.get("use_when")
    use_when: list[str] = []
    if isinstance(raw_use_when, list):
        for phrase in raw_use_when:
            value = str(phrase).strip()
            if value and value not in use_when:
                use_when.append(value[:24])
    risk = str(data.get("risk") or "low").strip().lower()
    risk = {"低": "low", "中": "medium", "高": "high"}.get(risk, risk)
    if risk not in {"low", "medium", "high"}:
        risk = "low"
    return MemeCaption(
        description,
        tuple(tags[:6]),
        is_meme,
        emotion,
        tuple(use_when[:4]),
        risk,
    )


def _parse_decision(raw: str) -> ImportanceDecision:
    text = raw.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:].strip()

    data: Any = None
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(text[start : end + 1])
        except ValueError:
            data = None

    if not isinstance(data, dict):
        lowered = text.lower()
        if '"reply"' in lowered and "true" in lowered:
            return ImportanceDecision(should_reply=True, reason=text[:40])
        if '"reply"' in lowered and "false" in lowered:
            return ImportanceDecision(should_reply=False, reason=text[:40])
        raise AIError(f"重要性判断结果无法解析: {raw[:200]}")

    raw_reply = data.get("reply", data.get("should_reply"))
    if isinstance(raw_reply, str):
        should_reply = raw_reply.strip().lower() in {"1", "true", "yes", "是"}
    else:
        should_reply = bool(raw_reply)

    score = data.get("score", 0)
    try:
        score_value = int(score)
    except (TypeError, ValueError):
        score_value = 0

    reason = str(data.get("reason") or "").strip()[:80]
    return ImportanceDecision(
        should_reply=should_reply,
        score=max(0, min(100, score_value)),
        reason=reason,
    )


def _parse_search_decision(raw: str) -> SearchDecision:
    text = raw.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:].strip()

    data: Any = None
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(text[start : end + 1])
        except ValueError:
            data = None

    if not isinstance(data, dict):
        lowered = text.lower()
        if '"search"' in lowered and "true" in lowered:
            return SearchDecision(should_search=True, reason=text[:40])
        if '"search"' in lowered and "false" in lowered:
            return SearchDecision(should_search=False, reason=text[:40])
        raise AIError(f"搜索判断结果无法解析: {raw[:200]}")

    raw_search = data.get("search", data.get("should_search"))
    if isinstance(raw_search, str):
        should_search = raw_search.strip().lower() in {
            "1",
            "true",
            "yes",
            "是",
            "需要",
        }
    else:
        should_search = bool(raw_search)

    query = " ".join(str(data.get("query") or "").split())[:128]
    reason = str(data.get("reason") or "").strip()[:80]
    if should_search and not query:
        # An empty query would either search for nothing or accidentally send
        # the whole message; treat it as "do not search" instead.
        return SearchDecision(
            should_search=False, reason=reason or "缺少搜索关键词"
        )
    return SearchDecision(
        should_search=should_search,
        query=query if should_search else "",
        reason=reason,
    )


def _extract_error(raw: str) -> str:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return raw[:300]
    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict):
        return str(error.get("message") or error)[:300]
    return raw[:300]