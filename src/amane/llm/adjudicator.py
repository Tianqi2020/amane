"""旧 NFO 与网上数据冲突时由大模型裁决.

只允许在候选里选 (NFO 值 / 网上值 / 列表字段两边合并) 或判「无法判断」, 不允许编写新值:
写进库的值必须有出处. 一部片的全部冲突字段合成一次请求. 输出约定为 JSON 正文而非工具调用,
中转站与国内厂商对工具调用的支持参差不齐.
请求失败、正文不是约定的 JSON、或某字段缺答时, 该字段一律判「无法判断」, 由调用方转人工; 不抛异常.
"""

import json
import re
from collections.abc import Sequence
from enum import StrEnum
from typing import Protocol

import structlog
from aiolimiter import AsyncLimiter
from httpx2 import AsyncClient, Timeout
from pydantic import BaseModel, Field, ValidationError
from pydantic_ai.direct import model_request
from pydantic_ai.messages import ModelMessage, ModelRequest, SystemPromptPart, UserPromptPart
from pydantic_ai.models import Model

from ..aggregate.reconcile import LIST_FIELDS, FieldComparison, FieldValue
from ..config import NfoImportConfig
from ..enums import MetadataField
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


def parse_rulings(text: str | None, conflicts: Sequence[FieldComparison]) -> dict[MetadataField, Ruling]:
    """解析模型正文. 缺答、未请求的字段、对单值字段给 union 都按「无法判断」处理."""
    out: dict[MetadataField, Ruling] = {c.field: UNDECIDED for c in conflicts}
    if not text:
        return out
    cleaned = _THINK.sub("", text)
    match = _JSON_BLOCK.search(cleaned)
    if match is None:
        logger.warning("adjudicator answer has no json", answer=cleaned[:200])
        return out
    try:
        answer = _Answer.model_validate_json(match.group())
    except ValidationError as e:
        logger.warning("adjudicator answer invalid", error=str(e)[:300])
        return out
    for item in answer.rulings:
        if item.field not in out:
            continue
        if item.choice is Choice.UNION and item.field not in LIST_FIELDS:
            continue
        out[item.field] = Ruling(choice=item.choice, confidence=item.confidence, reason=item.reason)
    return out


class LLMAdjudicator:
    def __init__(self, model: Model, *, rate_limit: float = 2.0) -> None:
        self._model = model
        # 与翻译相同: LLM 端点独立限速, 桶容量 1.
        self._limiter = AsyncLimiter(1, 1 / rate_limit)

    async def adjudicate(self, number: str, conflicts: Sequence[FieldComparison]) -> dict[MetadataField, Ruling]:
        if not conflicts:
            return {}
        messages: list[ModelMessage] = [
            ModelRequest(
                parts=[
                    SystemPromptPart(content=SYSTEM_PROMPT),
                    UserPromptPart(content=build_user_prompt(number, conflicts)),
                ]
            )
        ]
        async with self._limiter:
            try:
                response = await model_request(self._model, messages)
            except Exception as e:
                logger.warning("adjudicator request failed", number=number, error=str(e))
                return parse_rulings(None, conflicts)
        return parse_rulings(response.text, conflicts)


def build_adjudicator(config: NfoImportConfig, *, proxy: str | None = None) -> LLMAdjudicator | None:
    """未启用或缺密钥时返回 ``None``: 调用方把冲突全部转人工."""
    if not config.llm_enabled or not config.api_key:
        return None
    http_client = AsyncClient(proxy=proxy, timeout=Timeout(_TIMEOUT), follow_redirects=True)
    model = build_model(
        config.api_type, base_url=config.base_url, api_key=config.api_key, model=config.model, http_client=http_client
    )
    return LLMAdjudicator(model, rate_limit=config.rate_limit)
