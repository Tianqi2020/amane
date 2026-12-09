"""旧 NFO 与网上数据冲突时由大模型裁决.

只允许在候选里选 (NFO 值 / 网上值 / 列表字段两边合并) 或判「无法判断」, 不允许编写新值:
写进库的值必须有出处. 一部片的全部冲突字段合成一次请求. 输出约定为 JSON 正文而非工具调用,
中转站与国内厂商对工具调用的支持参差不齐.
请求失败、正文不是约定的 JSON、或某字段缺答时, 该字段一律判「无法判断」, 由调用方转人工; 不抛异常.
"""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, runtime_checkable

import structlog
from aiolimiter import AsyncLimiter
from httpx2 import AsyncClient, Timeout
from pydantic import BaseModel, Field, ValidationError
from pydantic_ai.direct import model_request
from pydantic_ai.messages import ModelMessage, ModelRequest, SystemPromptPart, UserPromptPart
from pydantic_ai.models import Model

from ..aggregate.reconcile import LIST_FIELDS, FieldComparison, FieldValue
from ..config import NfoImportConfig, NfoLlmProvider
from ..enums import MetadataField
from .claude_cli import ClaudeCliClient
from .model import build_model

logger = structlog.get_logger()

_TIMEOUT = 120.0
"""一次请求含一部片的全部冲突字段, 比单字段翻译长; 重试由 SDK 承担."""

_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)
_JSON_BLOCK = re.compile(r"\{.*\}", re.DOTALL)


class Choice(StrEnum):
    NFO = "nfo"
    ONLINE = "online"
    UNION = "union"
    """仅列表字段: 两边合并去重."""
    UNDECIDED = "undecided"


class Ruling(BaseModel):
    choice: Choice
    confidence: float = Field(ge=0, le=1)
    reason: str = ""


UNDECIDED = Ruling(choice=Choice.UNDECIDED, confidence=0, reason="")


class SameFilm(StrEnum):
    YES = "yes"
    NO = "no"
    UNDECIDED = "undecided"


class IdentityRuling(BaseModel):
    """「视频是不是这部片」的判断."""

    same_film: SameFilm
    confidence: float = Field(ge=0, le=1)
    reason: str = ""


UNDECIDED_IDENTITY = IdentityRuling(same_film=SameFilm.UNDECIDED, confidence=0, reason="")


@dataclass(frozen=True)
class IdentityQuestion:
    """附在裁决请求里的身份问题: 文件实际时长与两边在身份上有参考价值的字段."""

    file_duration_minutes: float | None
    comparisons: Sequence[FieldComparison]


@dataclass(frozen=True)
class Adjudication:
    rulings: dict[MetadataField, Ruling]
    identity: IdentityRuling


class _FieldAnswer(BaseModel):
    field: MetadataField
    choice: Choice
    confidence: float = Field(ge=0, le=1)
    reason: str = ""


class _Answer(BaseModel):
    rulings: list[_FieldAnswer]


class ConflictAdjudicator(Protocol):
    async def adjudicate(self, number: str, conflicts: Sequence[FieldComparison]) -> dict[MetadataField, Ruling]:
        """每个传入字段都有一条裁决; 无法判断的为 ``Choice.UNDECIDED``."""
        ...


@runtime_checkable
class IdentityAdjudicator(ConflictAdjudicator, Protocol):
    async def adjudicate_identity(
        self, number: str, conflicts: Sequence[FieldComparison], question: IdentityQuestion
    ) -> Adjudication:
        """同一次请求里除逐字段裁决外再判断「视频是不是这部片」; 冲突可以为空."""
        ...


@runtime_checkable
class CheckedAdjudicator(IdentityAdjudicator, Protocol):
    """能区分「请求失败」与「大模型没把握」的裁决器: 请求失败 (冷却、找不到命令、接口报错) 或答复不是约定的 JSON 返回 None.

    刮削路径不区分, 沿用把失败当作无法判断的 ``adjudicate`` / ``adjudicate_identity``;
    手动重试要区分: 失败时不改任何记录.
    """

    async def try_adjudicate(
        self, number: str, conflicts: Sequence[FieldComparison]
    ) -> dict[MetadataField, Ruling] | None: ...

    async def try_adjudicate_identity(
        self, number: str, conflicts: Sequence[FieldComparison], question: IdentityQuestion
    ) -> Adjudication | None: ...


_FIELD_LABEL: dict[MetadataField, str] = {
    MetadataField.TITLE: "标题",
    MetadataField.ACTORS: "演员",
    MetadataField.TAGS: "标签",
    MetadataField.RELEASE: "发行日期",
    MetadataField.RUNTIME: "时长 (分钟)",
    MetadataField.DIRECTORS: "导演",
    MetadataField.SERIES: "系列",
    MetadataField.STUDIO: "片商",
    MetadataField.PUBLISHER: "发行商",
    MetadataField.PLOT: "简介",
}

SYSTEM_PROMPT = """你在核对日本成人影片的元数据. 同一番号有两份数据:
- nfo: 用户旧媒体库里的 NFO, 经过人工筛选与修改, 标题与简介常是中文译文, 但也可能有错漏;
- online: 现在从各网站刮削的结果, 附有每个网站各自的原值 (evidence); 多个网站一致是可靠的证据.

对每个冲突字段, 在下列选项中选一个:
- "nfo": 采用 nfo 的值;
- "online": 采用 online 的值;
- "union": 两边合并去重 (只允许用于演员、标签、导演这类列表字段);
- "undecided": 证据不足, 无法判断.

判断要点:
- nfo 是 online 的合理中文译文或更完整的写法时, 选 "nfo";
- nfo 明显属于另一部片、日期或时长与多个网站一致的值矛盾、或有明显错字时, 选 "online";
- 不能编写新值, 只能在选项里选.
confidence 是 0 到 1 的把握程度, 拿不准时如实给低分.

只输出一个 JSON 对象, 不要任何其它文字:
{"rulings": [{"field": "<字段名>", "choice": "nfo|online|union|undecided", "confidence": 0.0, "reason": "<一句话理由>"}]}
"""

IDENTITY_SYSTEM_PROMPT = """

另外, 这次旧 NFO 与网上数据差别很大, 请先判断: 用户的视频文件, 是不是网上刮削到的这部片 (而不是别的片被错认成了这个番号).
依据: 视频文件的实际时长、演员名单、发行日期、时长、片商与发行商是否对得上; 标题只作参考 (nfo 常是译文).
- "yes": 视频就是这部片;
- "no": 视频明显不是网上这部片 (例如 nfo 与视频文件时长相符、而与网上数据矛盾, 或演员完全不同);
- "undecided": 证据不足.
confidence 是 0 到 1 的把握程度, 拿不准时如实给低分. 在 JSON 里加一个 identity 对象:
{"rulings": [...], "identity": {"same_film": "yes|no|undecided", "confidence": 0.0, "reason": "<一句话理由>"}}
没有冲突字段时 rulings 给空数组.
"""

_IDENTITY_FIELDS: tuple[MetadataField, ...] = (
    MetadataField.TITLE,
    MetadataField.ACTORS,
    MetadataField.RELEASE,
    MetadataField.RUNTIME,
    MetadataField.STUDIO,
    MetadataField.PUBLISHER,
)


def _render(value: FieldValue | None) -> str:
    if value is None:
        return "(空)"
    if isinstance(value, list):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def build_user_prompt(number: str, conflicts: Sequence[FieldComparison]) -> str:
    lines = [f"番号: {number}", ""]
    for c in conflicts:
        label = _FIELD_LABEL.get(c.field, str(c.field))
        kind = "列表" if c.field in LIST_FIELDS else "单值"
        lines.append(f"字段 {c.field} ({label}, {kind})")
        lines.append(f"  nfo: {_render(c.nfo)}")
        lines.append(f"  online: {_render(c.online)}")
        for site, value in c.evidence.items():
            lines.append(f"    evidence {site}: {_render(value)}")
        lines.append("")
    return "\n".join(lines)


def build_identity_block(number: str, question: IdentityQuestion) -> str:
    lines = ["身份核对", f"番号: {number}"]
    if question.file_duration_minutes is not None:
        lines.append(f"视频文件实际时长: {question.file_duration_minutes:.0f} 分钟")
    else:
        lines.append("视频文件实际时长: (未知)")
    by_field = {c.field: c for c in question.comparisons}
    for name in _IDENTITY_FIELDS:
        c = by_field.get(name)
        if c is None:
            continue
        label = _FIELD_LABEL.get(name, str(name))
        lines.append(f"{label}: nfo = {_render(c.nfo)}; online = {_render(c.online)}")
    return "\n".join(lines)


class _IdentityAnswer(BaseModel):
    same_film: SameFilm
    confidence: float = Field(ge=0, le=1)
    reason: str = ""


def parse_identity_strict(text: str | None) -> IdentityRuling | None:
    """解析正文里的 ``identity`` 段; 没有正文、不是约定的 JSON 或缺该段返回 None."""
    if not text:
        return None
    match = _JSON_BLOCK.search(_THINK.sub("", text))
    if match is None:
        return None
    try:
        raw = json.loads(match.group())
        part = _IdentityAnswer.model_validate(raw["identity"])
    except (ValueError, KeyError, TypeError, ValidationError) as e:
        logger.warning("adjudicator identity invalid", error=str(e)[:300])
        return None
    return IdentityRuling(same_film=part.same_film, confidence=part.confidence, reason=part.reason)


def parse_identity(text: str | None) -> IdentityRuling:
    """解析正文里的 ``identity`` 段. 缺答、格式不对、请求失败一律判「无法判断」."""
    return parse_identity_strict(text) or UNDECIDED_IDENTITY


def parse_rulings_strict(text: str | None, conflicts: Sequence[FieldComparison]) -> dict[MetadataField, Ruling] | None:
    """解析模型正文. 没有正文、不是约定的 JSON 返回 None; 缺答、未请求的字段、对单值字段给 union 按「无法判断」."""
    if not text:
        return None
    cleaned = _THINK.sub("", text)
    match = _JSON_BLOCK.search(cleaned)
    if match is None:
        logger.warning("adjudicator answer has no json", answer=cleaned[:200])
        return None
    try:
        answer = _Answer.model_validate_json(match.group())
    except ValidationError as e:
        logger.warning("adjudicator answer invalid", error=str(e)[:300])
        return None
    out: dict[MetadataField, Ruling] = {c.field: UNDECIDED for c in conflicts}
    for item in answer.rulings:
        if item.field not in out:
            continue
        if item.choice is Choice.UNION and item.field not in LIST_FIELDS:
            continue
        out[item.field] = Ruling(choice=item.choice, confidence=item.confidence, reason=item.reason)
    return out


def parse_rulings(text: str | None, conflicts: Sequence[FieldComparison]) -> dict[MetadataField, Ruling]:
    """解析模型正文. 缺答、未请求的字段、对单值字段给 union 都按「无法判断」处理."""
    parsed = parse_rulings_strict(text, conflicts)
    return parsed if parsed is not None else {c.field: UNDECIDED for c in conflicts}


class _BaseAdjudicator:
    """提示词与解析共用; 子类只实现 ``_ask``."""

    async def _ask(self, number: str, system: str, user: str) -> str | None:
        """发一次请求取正文; 失败返回 None."""
        raise NotImplementedError

    async def try_adjudicate(
        self, number: str, conflicts: Sequence[FieldComparison]
    ) -> dict[MetadataField, Ruling] | None:
        if not conflicts:
            return {}
        text = await self._ask(number, SYSTEM_PROMPT, build_user_prompt(number, conflicts))
        return parse_rulings_strict(text, conflicts)

    async def adjudicate(self, number: str, conflicts: Sequence[FieldComparison]) -> dict[MetadataField, Ruling]:
        rulings = await self.try_adjudicate(number, conflicts)
        return rulings if rulings is not None else parse_rulings(None, conflicts)

    async def _ask_identity(
        self, number: str, conflicts: Sequence[FieldComparison], question: IdentityQuestion
    ) -> str | None:
        head = build_user_prompt(number, conflicts) if conflicts else f"番号: {number}\n"
        user = f"{head}\n{build_identity_block(number, question)}\n"
        return await self._ask(number, SYSTEM_PROMPT + IDENTITY_SYSTEM_PROMPT, user)

    async def try_adjudicate_identity(
        self, number: str, conflicts: Sequence[FieldComparison], question: IdentityQuestion
    ) -> Adjudication | None:
        text = await self._ask_identity(number, conflicts, question)
        identity = parse_identity_strict(text)
        rulings = parse_rulings_strict(text, conflicts) if conflicts else {}
        if identity is None or rulings is None:
            return None
        return Adjudication(rulings=rulings, identity=identity)

    async def adjudicate_identity(
        self, number: str, conflicts: Sequence[FieldComparison], question: IdentityQuestion
    ) -> Adjudication:
        # 刮削路径: 字段裁决与身份判断各算各的, 一边漏答不拖累另一边.
        text = await self._ask_identity(number, conflicts, question)
        return Adjudication(rulings=parse_rulings(text, conflicts), identity=parse_identity(text))


class LLMAdjudicator(_BaseAdjudicator):
    def __init__(self, model: Model, *, rate_limit: float = 2.0) -> None:
        self._model = model
        # 与翻译相同: LLM 端点独立限速, 桶容量 1.
        self._limiter = AsyncLimiter(1, 1 / rate_limit)

    async def _ask(self, number: str, system: str, user: str) -> str | None:
        messages: list[ModelMessage] = [
            ModelRequest(parts=[SystemPromptPart(content=system), UserPromptPart(content=user)])
        ]
        async with self._limiter:
            try:
                response = await model_request(self._model, messages)
            except Exception as e:
                logger.warning("adjudicator request failed", number=number, error=str(e))
                return None
        return response.text


class ClaudeCliAdjudicator(_BaseAdjudicator):
    """经本机 Claude Code (订阅登录) 裁决, 不需要 API 密钥."""

    def __init__(self, client: ClaudeCliClient) -> None:
        self._client = client

    async def _ask(self, number: str, system: str, user: str) -> str | None:
        return await self._client.ask(number, system, user)


def build_adjudicator(
    config: NfoImportConfig, *, proxy: str | None = None
) -> LLMAdjudicator | ClaudeCliAdjudicator | None:
    """未启用或 (api 方式) 缺密钥时返回 ``None``: 调用方把冲突全部转人工."""
    if not config.llm_enabled:
        return None
    if config.provider is NfoLlmProvider.CLAUDE_CLI:
        return ClaudeCliAdjudicator(
            ClaudeCliClient(
                model=config.model,
                path=config.cli_path,
                max_concurrency=config.cli_max_concurrency,
                timeout=config.cli_timeout,
                workdir=config.cli_workdir,
            )
        )
    if not config.api_key:
        return None
    http_client = AsyncClient(proxy=proxy, timeout=Timeout(_TIMEOUT), follow_redirects=True)
    model = build_model(
        config.api_type, base_url=config.base_url, api_key=config.api_key, model=config.model, http_client=http_client
    )
    return LLMAdjudicator(model, rate_limit=config.rate_limit)
