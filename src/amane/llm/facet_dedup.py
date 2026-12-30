"""分类重名查重: 请大模型把「写法不同的同一个实体」分成组.

只允许在输入的名字里分组, 不允许编写新名字: 组内每个名字都必须在输入里, ``canonical`` 必须是组内名字之一.
请求方式沿用 ``nfo_import.provider`` (api 或本机 claude_cli). 输出约定为 JSON 正文 (与旧 NFO 裁决同理, 不用工具调用). 请求失败或正文格式不对时整批作废, 记日志, 不抛异常.
"""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import structlog
from aiolimiter import AsyncLimiter
from pydantic import BaseModel, Field, ValidationError
from pydantic_ai.direct import model_request
from pydantic_ai.messages import ModelMessage, ModelRequest, SystemPromptPart, UserPromptPart
from pydantic_ai.models import Model

from ..config import NfoImportConfig, NfoLlmProvider
from ..db.models import FacetKind
from ..enums import MetadataField
from . import offline
from .claude_cli import CLI_CANNOT_RUN, CLI_TIMEOUT, ClaudeCliClient, build_cli_client
from .failures import TranslationFailureKind, classify_exception, record_failure
from .model import build_model
from .transport import llm_http_client

logger = structlog.get_logger()

_TIMEOUT = 180.0
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)
_JSON_BLOCK = re.compile(r"\{.*\}", re.DOTALL)

_KIND_LABEL: dict[FacetKind, str] = {
    FacetKind.STUDIO: "片商",
    FacetKind.PUBLISHER: "发行商",
    FacetKind.SERIES: "系列",
    FacetKind.TAG: "影片类型标签",
    FacetKind.DIRECTOR: "导演",
}

SYSTEM_PROMPT = """你在整理日本成人影片库里的{label}名单. 名单里有些名字其实是同一个{label}的不同写法
(全半角、大小写、空格、括号、简称与全称、旧名与新名、中日文译写等).

任务: 找出名单里「同一个{label}」的分组. 要求:
- 只能使用名单里出现的名字, 不得编写新名字; names 里每个名字都必须原样出自名单;
- 每组至少 2 个名字; 一个名字只能出现在一组里;
- 没有把握的不要分组: 名字相近但可能是不同{label}的 (例如编号不同的子品牌、同一厂牌下的不同系列) 不要合并;
- canonical 是组内最适合作为标准名的那个名字 (必须是 names 之一), 拿不准就留空串;
- confidence 是 0 到 1 的把握程度, 如实给分; reason 一句话说明依据.
名单每行格式: 名字 | 影片数 | 常见番号前缀 [| 证据: 片商 / 厂牌分布、DMM 系列编号、作品年份范围] [| 片名: 几部影片的片名]
(番号前缀只作参考, 同一实体的前缀通常有重叠; 片商、厂牌、DMM 系列编号、年份都是库里已有的事实, 请充分使用:
两个名字的 DMM 系列编号相同多半是同一个, 编号都有却互不相同多半是不同的; 片商 / 厂牌分布完全不同的也多半不是同一个;
导演名单里「合作的片商」重合说明可能是同一人; 片名帮你判断候选是不是同一个).
"请特别判断"部分给出了几组候选, 对它们也要明确判断是否同一个: 是就成组 (放进 groups); 明确不是同一个{label}的
(多出来的整段字让它们成了不同的{label}, 如「A」与「A的续作」「B篇」) 放进 different (names 照原样给出那一组候选, 不要拆开或合并);
证据不足、确实拿不准的放进 undecided (names 照原样给出那一组候选, reason 写清楚缺什么证据、倾向哪边), 不要硬猜, 也不要不回答.

只输出一个 JSON 对象, 不要任何其它文字:
{{"groups": [{{"names": ["名字甲", "名字乙"], "canonical": "名字甲", "confidence": 0.0, "reason": "<一句话理由>"}}],
"different": [{{"names": ["名字丙", "名字丁"], "confidence": 0.0, "reason": "<一句话理由>"}}],
"undecided": [{{"names": ["名字戊", "名字己"], "confidence": 0.0, "reason": "<拿不准的原因与倾向>"}}]}}
没有任何同名组时 groups 给空数组, 没有判不同的候选时 different 给空数组, 没有拿不准的候选时 undecided 给空数组.
"""


@dataclass(frozen=True, slots=True)
class DedupItem:
    """送给大模型的一个名字: 影片数与前几个番号前缀."""

    name: str
    count: int
    prefixes: tuple[str, ...] = ()
    profile: str = ""
    """手头证据 (片商 / 厂牌分布、DMM 系列编号、年份范围; 导演是合作的片商), 空则不写."""
    titles: tuple[str, ...] = ()
    """(fork) 几部影片的片名 (补送候选组时附上, 帮大模型逐组作答); 空则不写."""


class FacetGroup(BaseModel):
    """大模型认为是同一个实体的一组名字."""

    names: list[str] = Field(min_length=2)
    canonical: str | None = None
    confidence: float = Field(default=0, ge=0, le=1)
    reason: str = ""
    undecided: bool = False
    """为真: 大模型对这组候选明确表示拿不准 (``reason`` 写了原因); 进待审并显示这个理由, 不自动合并也不判不同."""
    different: bool = False
    """为真: 这是对「请特别判断」里一组候选的回答: 明确不是同一个 (``names`` 是那组候选, 不是要合并的组)."""


class _RawGroup(BaseModel):
    names: list[str]
    canonical: str | None = None
    confidence: float = Field(default=0, ge=0, le=1)
    reason: str = ""


class _RawAnswer(BaseModel):
    groups: list[_RawGroup]
    different: list[Any] | None = None
    undecided: list[Any] | None = None
    """逐项宽松解析: null / 缺省按空数组, 单项不合规只丢该项, 不让整批答复作废."""


class FacetGrouper(Protocol):
    async def group(
        self, kind: FacetKind, items: Sequence[DedupItem], hints: Sequence[Sequence[str]]
    ) -> list[FacetGroup] | None:
        """返回分组; 请求失败或答复格式不对返回 ``None`` (整批作废)."""
        ...


def build_user_prompt(items: Sequence[DedupItem], hints: Sequence[Sequence[str]]) -> str:
    lines = ["名单:"]
    lines.extend(
        f"{item.name} | {item.count} | {','.join(item.prefixes)}"
        + (f" | 证据: {item.profile}" if item.profile else "")
        + (f" | 片名: {' / '.join(item.titles)}" if item.titles else "")
        for item in items
    )
    if hints:
        lines.append("")
        lines.append("请特别判断这些候选 (每行是一组, 名字用 | 隔开):")
        lines.extend(" | ".join(group) for group in hints)
    return "\n".join(lines)


def parse_groups(text: str | None, allowed: Sequence[str]) -> list[FacetGroup] | None:
    """解析正文. 格式不对返回 ``None``; 单组不合规 (名字不在输入里、不足 2 个、与前面的组重叠) 只丢该组."""
    if not text:
        return None
    match = _JSON_BLOCK.search(_THINK.sub("", text))
    if match is None:
        logger.warning("facet dedup answer has no json", answer=text[:200])
        return None
    try:
        answer = _RawAnswer.model_validate(json.loads(match.group()))
    except (ValueError, ValidationError) as e:
        logger.warning("facet dedup answer invalid", error=str(e)[:300])
        return None
    known = set(allowed)
    used: set[str] = set()
    groups: list[FacetGroup] = []
    for raw in answer.groups:
        names = list(dict.fromkeys(raw.names))
        if len(names) < 2 or any(name not in known for name in names) or used.intersection(names):
            logger.warning("facet dedup group dropped", names=raw.names[:6])
            continue
        used.update(names)
        canonical = raw.canonical if raw.canonical in names else None
        groups.append(FacetGroup(names=names, canonical=canonical, confidence=raw.confidence, reason=raw.reason))
    for item in answer.different or []:  # 候选组可以共用名字 (甲乙、乙丙), 不做「一个名字只在一组」的检查
        try:
            raw = _RawGroup.model_validate(item)
        except ValidationError:
            logger.warning("facet dedup different item invalid", item=str(item)[:100])
            continue
        names = list(dict.fromkeys(raw.names))
        if len(names) < 2 or any(name not in known for name in names):
            logger.warning("facet dedup different dropped", names=raw.names[:6])
            continue
        groups.append(FacetGroup(names=names, confidence=raw.confidence, reason=raw.reason, different=True))
    for item in answer.undecided or []:
        try:
            raw = _RawGroup.model_validate(item)
        except ValidationError:
            logger.warning("facet dedup undecided item invalid", item=str(item)[:100])
            continue
        names = list(dict.fromkeys(raw.names))
        if len(names) < 2 or any(name not in known for name in names):
            logger.warning("facet dedup undecided dropped", names=raw.names[:6])
            continue
        groups.append(FacetGroup(names=names, confidence=raw.confidence, reason=raw.reason, undecided=True))
    return groups


def _system_prompt(kind: FacetKind) -> str:
    label = _KIND_LABEL.get(kind)
    if label is None:
        raise ValueError(f"facet kind {kind} 不支持大模型查重")
    return SYSTEM_PROMPT.format(label=label)


class LLMFacetGrouper:
    def __init__(self, model: Model, *, rate_limit: float = 2.0) -> None:
        self._model = model
        self._limiter = AsyncLimiter(1, 1 / rate_limit)

    async def group(
        self, kind: FacetKind, items: Sequence[DedupItem], hints: Sequence[Sequence[str]]
    ) -> list[FacetGroup] | None:
        messages: list[ModelMessage] = [
            ModelRequest(
                parts=[
                    SystemPromptPart(content=_system_prompt(kind)),
                    UserPromptPart(content=build_user_prompt(items, hints)),
                ]
            )
        ]
        offline.check("facet_dedup")
        async with (
            offline.shared_slot("llm", "facet_dedup", self._limiter.time_period),
            self._limiter,
        ):  # (fork) shared_slot: 重算子进程共用名额与发起间隔
            try:
                response = await model_request(self._model, messages)
            except Exception as e:
                logger.warning("facet dedup request failed", kind=str(kind), error=str(e))
                record_failure(MetadataField.TAGS, *classify_exception(e))  # (fork) 连不上时任务结束后自动再试
                return None
        return parse_groups(response.text, [item.name for item in items])


_CLI_FAILURES = {
    CLI_TIMEOUT: TranslationFailureKind.TIMEOUT,
    CLI_CANNOT_RUN: TranslationFailureKind.UNREACHABLE,
}  # (fork)


class ClaudeCliFacetGrouper:
    """经本机 Claude Code (订阅登录) 分组; 并发上限与冷却由 ``ClaudeCliClient`` 负责, 失败或冷却中返回 ``None``."""

    def __init__(self, client: ClaudeCliClient) -> None:
        self._client = client

    async def group(
        self, kind: FacetKind, items: Sequence[DedupItem], hints: Sequence[Sequence[str]]
    ) -> list[FacetGroup] | None:
        offline.check("facet_dedup")
        answer = await self._client.ask_answer(f"facet:{kind}", _system_prompt(kind), build_user_prompt(items, hints))
        if answer.text is None:  # (fork) 和接口方式一样记下失败; 超时与起不来的任务结束后自动再试
            record_failure(MetadataField.TAGS, _CLI_FAILURES.get(answer.failure, TranslationFailureKind.OTHER))
        return parse_groups(answer.text, [item.name for item in items])


def build_facet_grouper(
    config: NfoImportConfig, *, proxy: str | None = None, cli_client: ClaudeCliClient | None = None
) -> LLMFacetGrouper | ClaudeCliFacetGrouper | None:
    """未启用或 (api 方式) 缺密钥时返回 ``None``: 调用方只做确定性合并. 请求方式沿用 ``nfo_import.provider``."""
    if not config.llm_enabled:
        return None
    if config.provider is NfoLlmProvider.CLAUDE_CLI:
        return ClaudeCliFacetGrouper(cli_client or build_cli_client(config))
    if not config.api_key:
        return None
    http_client = llm_http_client(config.base_url, proxy=proxy, timeout=_TIMEOUT)  # (fork) 本机模型不走代理
    model = build_model(
        config.api_type, base_url=config.base_url, api_key=config.api_key, model=config.model, http_client=http_client
    )
    return LLMFacetGrouper(model, rate_limit=config.rate_limit)
