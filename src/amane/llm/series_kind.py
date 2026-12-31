"""系列清单作品种类: 请大模型判规则定不下的作品是正片、分割版、合集、重发还是版本. (fork)

规则见 ``crawlers/series_kinds.py``; 只有规则拿不准的作品才来这里 (只有标签或只有关键词的合集候选, 同标题但不合连号分割规则的候选).
请求方式沿用 ``nfo_import.provider`` (api 或本机 claude_cli). 输出约定为 JSON 正文; 请求失败或正文格式不对时整批作废, 记日志, 不抛异常.
采用与否由调用方按把握度门槛定 (``handlers/series_classify.py``), 这里只负责问与解析.
"""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import structlog
from aiolimiter import AsyncLimiter
from pydantic import BaseModel, Field, ValidationError, field_validator
from pydantic_ai.models import Model

from ..config import NfoImportConfig, NfoLlmProvider
from ..config.manager import LlmTask
from ..db.models import SeriesWorkKind
from ..enums import MetadataField
from . import offline
from .adjudicator import is_refusal
from .claude_cli import ClaudeCliClient
from .failures import classify_exception, record_failure
from .fallback import FailureCause
from .router import CliSide, HttpSide, ModelRouter, TaskRoute, task_settings, usable

logger = structlog.get_logger()

_TIMEOUT = 180.0
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)
_JSON_BLOCK = re.compile(r"\{.*\}", re.DOTALL)
_TITLE_CHARS = 120
"""一部作品的标题最多送这么多字: 判断靠开头与标记, 全文只会撑大请求."""

MAX_ITEMS = 40
MAX_CHARS = 12000
"""一批最多的作品数与总字数 (按送出的行计); 一部作品超过上限也单独成批."""

SYSTEM_PROMPT = """你在整理日本成人影片的 DMM 系列作品清单. 同一个系列的清单里混着正片与「内容重复的另一种发行」, 要把它们分开.

种类 (kind):
- original 正片: 独立的一部作品, 包括同系列的续集 (标题开头相同但内容是新拍的、出演者不同、编号处分叉);
- split 分割版: 把一部更早的原片拆成几部另发, 内容与原片相同, 标题通常去掉了系列名前缀、末尾加出演者名, 每部片长比原片短;
- compilation 合集: 总集编 / 精选 / BEST / N 枚组 / 4 小时以上的多片合辑, 内容取自多部旧作;
- reissue 重发: 同一内容换新番号再发 (AI 重制、低价版、重新发售), 片长与原片相近;
- edition 版本: 同一作品的限定版、租赁版、蓝光版、特典版 (番号加前缀 / 后缀或另开商品), 内容相同.

注意: 「AIリマスター」重制的单片、「完全ノーカット版」不是合集; 标题里的「ベスト32」(比赛名次)、「24時間」(时间长度) 不说明是合集;
同系列同标题但出演者、片长都不同的, 多半是续作 (original). 证据不足、确实判断不了就答 undecided (不要硬猜成 original), reason 写清缺什么证据、倾向哪边.

名单每行格式: 番号 | 标题 | 发售日 | 片长 | 分类 | 为什么问你 | 出演者 [| 疑似原片: 番号 / 标题 / 发售日 / 片长 / 出演者] (同一内容的分割版与原片出演者通常相同, 续作多半换人).
对名单里每一部作品都要作答. original 字段只能填「疑似原片」里给出的番号, 没有或不适用就给 null.
confidence 是 0 到 1 的把握程度, 如实给分; reason 一句话说明依据.

只输出一个 JSON 对象, 不要任何其它文字:
{"results": [{"number": "番号", "kind": "original|split|compilation|reissue|edition|undecided", "confidence": 0.0, "original": null, "reason": "<一句话理由>"}]}
"""


@dataclass(frozen=True, slots=True)
class KindQuestion:
    """送给大模型的一部作品."""

    number: str
    title: str
    series: str
    why: str
    release: str | None = None
    runtime_mins: int | None = None
    labels: tuple[str, ...] = ()
    """r18dev 分类里与合集有关的 (「ベスト・総集編」「4 小时以上」), 没有就空."""
    origin: str | None = None
    origin_title: str | None = None
    origin_release: str | None = None
    origin_runtime_mins: int | None = None
    actors: tuple[str, ...] = ()
    origin_actors: tuple[str, ...] = ()


class KindRuling(BaseModel):
    number: str
    kind: SeriesWorkKind | None
    """``None``: 大模型明确写了 "undecided" (拿不准), 理由在 ``reason``; 漏写 kind 不算, 整项丢弃 (按答漏处理)."""
    confidence: float = Field(default=0, ge=0, le=1)
    original: str | None = None
    reason: str = ""

    @field_validator("kind", mode="before")
    @classmethod
    def _undecided(cls, value: object) -> object:
        return None if isinstance(value, str) and value.strip().lower() == "undecided" else value


class SeriesKindJudge(Protocol):
    async def judge(self, questions: Sequence[KindQuestion]) -> list[KindRuling] | None:
        """返回每部作品的判定 (答漏的不在结果里); 请求失败或答复格式不对返回 ``None`` (整批作废)."""
        ...


def _fmt(value: object | None) -> str:
    return "-" if value is None or value == "" else str(value)


def question_line(question: KindQuestion) -> str:
    line = " | ".join(
        [
            question.number,
            question.title[:_TITLE_CHARS],
            _fmt(question.release),
            f"{question.runtime_mins} 分" if question.runtime_mins else "-",
            "、".join(question.labels) or "-",
            question.why,
            "、".join(question.actors[:6]) or "-",
        ]
    )
    if question.origin:
        origin = " / ".join(
            [
                question.origin,
                (question.origin_title or "-")[:_TITLE_CHARS],
                _fmt(question.origin_release),
                f"{question.origin_runtime_mins} 分" if question.origin_runtime_mins else "-",
                "、".join(question.origin_actors[:6]) or "-",
            ]
        )
        line += f" | 疑似原片: {origin}"
    return line


def build_user_prompt(questions: Sequence[KindQuestion]) -> str:
    """名单按系列分段 (同一系列的作品连着给, 换系列时写一行系列名)."""
    lines: list[str] = []
    series: str | None = None
    for question in questions:
        if question.series != series:
            series = question.series
            lines.append(f"系列: {series}")
        lines.append(question_line(question))
    return "\n".join(lines)


def batch_questions(
    questions: Sequence[KindQuestion], *, max_items: int = MAX_ITEMS, max_chars: int = MAX_CHARS
) -> list[list[KindQuestion]]:
    """按顺序装批: 一批不超过 ``max_items`` 部且总字数不超过 ``max_chars``; 单部超限也独占一批. 一批里番号不重复 (答复按番号对回作品)."""
    batches: list[list[KindQuestion]] = []
    current: list[KindQuestion] = []
    numbers: set[str] = set()
    chars = 0
    for question in questions:
        cost = len(question_line(question))
        if current and (len(current) >= max_items or chars + cost > max_chars or question.number in numbers):
            batches.append(current)
            current, numbers, chars = [], set(), 0
        current.append(question)
        numbers.add(question.number)
        chars += cost
    if current:
        batches.append(current)
    return batches


def parse_rulings(text: str | None, questions: Sequence[KindQuestion]) -> list[KindRuling] | None:
    """解析正文. 格式不对返回 ``None``; 单项不合规 (番号不在这一批里、种类不认识、重复) 只丢该项."""
    if not text:
        return None
    match = _JSON_BLOCK.search(_THINK.sub("", text))
    if match is None:
        logger.warning("series kind answer has no json", answer=text[:200])
        return None
    try:
        raw: Any = json.loads(match.group())
    except ValueError as e:
        logger.warning("series kind answer invalid", error=str(e)[:300])
        return None
    items = raw.get("results") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        logger.warning("series kind answer has no results")
        return None
    asked = {q.number: q for q in questions}
    seen: set[str] = set()
    out: list[KindRuling] = []
    for item in items:
        try:
            ruling = KindRuling.model_validate(item)
        except ValidationError:
            logger.warning("series kind ruling dropped", item=str(item)[:100])
            continue
        question = asked.get(ruling.number)
        if question is None or ruling.number in seen:
            logger.warning("series kind ruling dropped", number=ruling.number)
            continue
        seen.add(ruling.number)
        original = ruling.original if ruling.original and ruling.original == question.origin else None
        out.append(ruling.model_copy(update={"original": original}))
    return out


class _RoutedSeriesKindJudge:
    """按任务路由判定: 主用拒答或出错时用同样的提示词问备用型号; 每次调用都记型号."""

    _route: TaskRoute

    async def judge(self, questions: Sequence[KindQuestion]) -> list[KindRuling] | None:
        user = build_user_prompt(questions)

        def check(text: str) -> FailureCause | None:
            if parse_rulings(text, questions) is not None:
                return None
            return FailureCause.REFUSAL if is_refusal(text) else FailureCause.UNPARSABLE

        offline.check("series_kind")
        routed = await self._route.ask("series_kind", SYSTEM_PROMPT, user, check)
        await self._route.log(routed, ", ".join(q.number for q in questions), always=True)
        if routed.error is not None:
            record_failure(MetadataField.SERIES, *classify_exception(routed.error))  # (fork) 连不上时任务结束后自动再试
            return None
        return parse_rulings(routed.answer.text, questions)


class LLMSeriesKindJudge(_RoutedSeriesKindJudge):
    def __init__(self, model: Model, *, rate_limit: float = 2.0, route: TaskRoute | None = None) -> None:
        self._route = route or TaskRoute(
            LlmTask.SERIES_KIND, HttpSide(model, AsyncLimiter(1, 1 / rate_limit), stage="series_kind")
        )

    @classmethod
    def of_route(cls, route: TaskRoute) -> LLMSeriesKindJudge:
        judge = cls.__new__(cls)
        judge._route = route
        return judge


class ClaudeCliSeriesKindJudge(_RoutedSeriesKindJudge):
    """经本机 Claude Code (订阅登录) 判定; 并发上限与冷却由 ``ClaudeCliClient`` 负责, 失败或冷却中返回 ``None``."""

    def __init__(self, client: ClaudeCliClient, *, route: TaskRoute | None = None) -> None:
        self._client = client
        self._route = route or TaskRoute(LlmTask.SERIES_KIND, CliSide(client, stage="series_kind"))


def build_series_kind_judge(
    config: NfoImportConfig,
    *,
    proxy: str | None = None,
    cli_client: ClaudeCliClient | None = None,
    router: ModelRouter | None = None,
) -> LLMSeriesKindJudge | ClaudeCliSeriesKindJudge | None:
    """未启用或 (api 方式) 缺密钥时返回 ``None``: 调用方把拿不准的作品一律按正片. 方式与型号按 ``series_kind`` 这项任务取."""
    if not usable(config, LlmTask.SERIES_KIND):
        return None
    router = router or ModelRouter(cli_client=cli_client)
    route = router.route(config, LlmTask.SERIES_KIND, stage="series_kind", proxy=proxy, timeout=_TIMEOUT)
    if task_settings(config, LlmTask.SERIES_KIND).provider is NfoLlmProvider.CLAUDE_CLI:
        return ClaudeCliSeriesKindJudge(router.client(config), route=route)
    return LLMSeriesKindJudge.of_route(route)
