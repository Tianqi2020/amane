"""旧 NFO 与网上数据冲突时由大模型裁决.

只允许在候选里选 (NFO 值 / 网上值 / 列表字段两边合并 / 单值字段的「多数站的值」) 或判「无法判断」, 不允许编写新值:
写进库的值必须有出处. 一部片的冲突字段默认合成一次请求; 答复为空 / 无法解析 / 含拒答时,
再拆成简介 (``PLOT_GROUP``) 与其余字段两组重问 (简介常带模型会拒答的内容), 一组失败不连累另一组. 输出约定为 JSON 正文而非工具调用,
中转站与国内厂商对工具调用的支持参差不齐.
请求失败、正文不是约定的 JSON、或某字段缺答时, 该字段一律判「无法判断」, 由调用方转人工; 不抛异常.
简介组被模型明确拒答 (正文或「无法判断」的理由开头是拒绝) 时, 按固定规则保留 NFO 简介 (``PLOT_REFUSAL_REASON``), 不转人工.
"""

import functools
import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable

import structlog
from aiolimiter import AsyncLimiter
from pydantic import BaseModel, Field, ValidationError
from pydantic_ai.models import Model

from .. import failures  # (fork)
from ..aggregate.reconcile import LIST_FIELDS, FieldComparison, FieldValue
from ..aggregate.review_suggest import (
    SuggestQuestion,
    SuggestRuling,
)
from ..aggregate.review_suggest import build_user_prompt as build_review_prompt
from ..aggregate.review_suggest import parse_rulings as parse_review_rulings
from ..aggregate.review_suggest import system_prompt as review_system_prompt
from ..aggregate.unmask_llm import (
    DEFAULT_MIN_CONFIDENCE,
    DEFAULT_MIN_FILL,
    UnmaskQuestion,
    UnmaskRuling,
)
from ..aggregate.unmask_llm import (
    SYSTEM_PROMPT as UNMASK_SYSTEM_PROMPT,
)
from ..aggregate.unmask_llm import build_user_prompt as build_unmask_prompt
from ..aggregate.unmask_llm import parse_rulings as parse_unmask_rulings
from ..aggregate.unmask_llm import (
    system_prompt as unmask_system_prompt,
)
from ..build_info import code_version
from ..config import NfoImportConfig, NfoLlmProvider
from ..config.manager import LlmTask
from ..db.models import ReviewSuggestionKind
from ..enums import FAILURE_REASON_PREFIX, MetadataField
from ..utils.refusal import is_ruling_refusal
from . import offline
from .claude_cli import ClaudeCliClient
from .fallback import AnswerCheck, Attempt, Failure, FailureCause, classify_error
from .router import (
    CliSide,
    HttpSide,
    ModelRouter,
    Routed,
    Side,
    TaskRoute,
    call_identity,
    task_settings,
    usable,
    with_unmask_fallback,
)
from .rulings import (
    CallSignature,
    KeptRuling,
    RulingRecord,
    RulingStore,
    current_scope,
    current_task_id,
    declined_answer,
    declined_ids,
)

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
    MAJORITY = "majority"
    """仅单值文本字段且各站快照里有「多数站的值」时: 采用多数站一致给出的写法 (``FieldComparison.majority``)."""
    UNDECIDED = "undecided"


class Ruling(BaseModel):
    choice: Choice
    confidence: float = Field(ge=0, le=1)
    reason: str = ""
    rule: bool = False
    """按固定规则定的 (拒答保留 NFO 简介、演员别名一致、演员兜底规则): 不看把握度, 落库时不记把握度."""
    failed: bool = False
    """该字段所在的一组请求失败或答复无法解析 (只在 ``choice`` 为 undecided 时): 手动重试不动记录, 刮削路径当作无法判断.
    ``reason`` 此时以 ``FAILURE_REASON_PREFIX`` 开头, 写明失败类别."""


BLOCKED_CATEGORY = "内容审核拦截"
"""失败类别: 请求被内容审核拦截 (CLI 的 safeguards 报错, 接口 400 带 safeguard)."""
OFFLINE_FAILURE = "离线重算不调用模型"
"""失败类别: 离线重算的模型闸门没放行 (答复按失败处理, 不记成接口故障)."""

_last_failure: ContextVar[str] = ContextVar("adjudicator_last_failure", default="")


def failure_reason() -> str:
    """最近一次请求的失败理由 (同一任务内); 请求成功但答复解析不了时写「答复无法解析」."""
    return FAILURE_REASON_PREFIX + (_last_failure.get() or "答复无法解析")


def is_failure_reason(reason: str) -> bool:
    return reason.startswith(FAILURE_REASON_PREFIX)


UNDECIDED = Ruling(choice=Choice.UNDECIDED, confidence=0, reason="")

PLOT_GROUP: frozenset[MetadataField] = frozenset({MetadataField.PLOT})
"""单独发一次请求的字段 (简介常带模型会拒答的内容)."""

AUTO_RULE_PREFIX = "兜底规则:"
"""规则裁决的理由前缀. 与 ``RULE_REASON_PREFIX`` ("规则:", 规则层定值且不加锁的行) 故意不同: 这类行加锁、清行时要解锁."""

PLOT_REFUSAL_REASON = f"{AUTO_RULE_PREFIX} 模型拒答, 按规则保留 NFO 简介"
"""简介组被拒答或答复无法解析时的固定规则: 旧 NFO 的简介是用户整理过的, 优先保留. 记入判定记录的理由."""


def is_refusal(text: str | None) -> bool:
    """正文 (或一条理由) 开头是明确拒绝: 「无法判断」「证据不足」这类正常的 undecided 理由不算 (见 ``utils/refusal``)."""
    return is_ruling_refusal(text)


def plot_rule_ruling() -> Ruling:
    return Ruling(choice=Choice.NFO, confidence=1.0, reason=PLOT_REFUSAL_REASON, rule=True)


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
class CheckedAdjudicator(ConflictAdjudicator, Protocol):
    """能区分「请求失败」与「大模型没把握」的裁决器: 请求失败 (冷却、找不到命令、接口报错) 或答复不是约定的 JSON 返回 None.

    刮削路径不区分, 沿用把失败当作无法判断的 ``adjudicate``; 手动重试要区分: 失败时不改任何记录.

    (fork, 2026-12-19) 身份不再问大模型 (身份只看文件片长与站和站之间), 原来的 ``adjudicate_identity`` /
    ``try_adjudicate_identity``、``IdentityQuestion`` / ``IdentityRuling`` / ``Adjudication`` 已删除.
    """

    async def try_adjudicate(
        self, number: str, conflicts: Sequence[FieldComparison]
    ) -> dict[MetadataField, Ruling] | None: ...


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
- "majority": 采用 majority 行的值 (只有题目给出 majority 行时才能选; 它是多数网站一致给出的写法,
  nfo 与 online 都不对而 majority 对时选它);
- "undecided": 证据不足, 无法判断.

判断要点:
- nfo 是 online 的合理中文译文或更完整的写法时, 选 "nfo";
- nfo 明显属于另一部片、日期或时长与多个网站一致的值矛盾、或有明显错字时, 选 "online";
- 不能编写新值, 只能在选项里选.
confidence 是 0 到 1 的把握程度, 拿不准时如实给低分.

只输出一个 JSON 对象, 不要任何其它文字:
{"rulings": [{"field": "<字段名>", "choice": "nfo|online|union|majority|undecided", "confidence": 0.0, "reason": "<一句话理由>"}]}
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
        if c.majority is not None:
            lines.append(f"  majority: {_render(c.majority)}")
        for site, value in c.evidence.items():
            lines.append(f"    evidence {site}: {_render(value)}")
        lines.append("")
    return "\n".join(lines)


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
    majority = {c.field: c.majority for c in conflicts}
    for item in answer.rulings:
        if item.field not in out:
            continue
        if item.choice is Choice.UNION and item.field not in LIST_FIELDS:
            continue
        if item.choice is Choice.MAJORITY and majority.get(item.field) is None:
            continue
        out[item.field] = Ruling(choice=item.choice, confidence=item.confidence, reason=item.reason)
    return out


def parse_rulings(text: str | None, conflicts: Sequence[FieldComparison]) -> dict[MetadataField, Ruling]:
    """解析模型正文. 缺答、未请求的字段、对单值字段给 union 都按「无法判断」处理."""
    parsed = parse_rulings_strict(text, conflicts)
    return parsed if parsed is not None else {c.field: UNDECIDED for c in conflicts}


def _refused(rulings: Mapping[MetadataField, Ruling]) -> bool:
    """有字段「无法判断」的理由是明确拒答 (选了 nfo / online 等的理由里出现类似措辞不算)."""
    return any(r.choice is Choice.UNDECIDED and is_refusal(r.reason) for r in rulings.values())


def _failed(group: Sequence[FieldComparison], category: str = "") -> dict[MetadataField, Ruling]:
    """请求失败或答复无法解析的一组: 判无法判断并标 ``failed``, 重试路径据此不动记录.

    ``category`` 给出时理由写它 (该组自己的失败类别, 如被拦截后不再单独问的简介); 否则取最近一次请求的失败类别."""
    reason = FAILURE_REASON_PREFIX + category if category else failure_reason()
    return {c.field: Ruling(choice=Choice.UNDECIDED, confidence=0, reason=reason, failed=True) for c in group}


def _group_rulings(text: str | None, group: Sequence[FieldComparison]) -> dict[MetadataField, Ruling]:
    """一组字段的答复 (``text`` 为 None = 请求失败) 解析成裁决.

    简介组: 明确拒答 (正文开头拒绝、或判无法判断而理由是拒答) 按固定规则保留 NFO 简介; 其余无法解析的算失败.
    """
    if text is None or not text.strip():
        return _failed(group)  # 空正文多半是输出被截断, 不当拒答
    plot = group[0].field in PLOT_GROUP
    parsed = parse_rulings_strict(text, group)
    if parsed is None:
        if plot and is_refusal(text):
            logger.info("adjudicator plot group refused, keep nfo plot by rule")
            return {c.field: plot_rule_ruling() for c in group}
        return _failed(group)
    if plot and _refused(parsed):
        logger.info("adjudicator plot group refused, keep nfo plot by rule")
        return {c.field: plot_rule_ruling() for c in group}
    return parsed


def split_groups(conflicts: Sequence[FieldComparison]) -> list[list[FieldComparison]]:
    """冲突字段分组: 简介单独一组, 其余一组; 空组不返回."""
    plot = [c for c in conflicts if c.field in PLOT_GROUP]
    rest = [c for c in conflicts if c.field not in PLOT_GROUP]
    return [g for g in (rest, plot) if g]


PROMPT_VERSION = hashlib.sha256(SYSTEM_PROMPT.encode("utf-8")).hexdigest()[:12]
"""提示词模板版本 (system 提示词的摘要). 只记进留存; 复用与否看包含完整提示词的键."""


@functools.cache
def _code_version() -> str:
    """git 提交号 (打包版取构建时写入的), 取不到时退回包版本."""
    try:
        return code_version()
    except Exception:
        return "unknown"


def _field_names(group: Sequence[FieldComparison]) -> list[str]:
    return [str(c.field) for c in group]


@dataclass(frozen=True)
class _Asked:
    """``_ask_kept`` 的结果."""

    text: str | None
    failure: Failure | None = None
    model: str = ""
    """``text`` 由哪个型号作答."""
    primary: tuple[str, str] | None = None
    """问过备用时主用那次的 (正文, 型号); 主用没有正文时为 None."""
    failed: tuple[tuple[str, str, FailureCause, str | None], ...] = ()
    """(fork) 没通过的各次: (主用 / 备用, 型号, 原因, 正文)."""


class _BaseAdjudicator:
    """提示词与解析共用; 子类只决定怎么发请求 (``_side``).

    每项任务 (字段裁决、打码还原、待审建议) 一条 ``TaskRoute``: 主用型号拒答或出错时用同样的提示词问备用型号
    (``router`` / ``fallback``). 直接构造的裁决器只有主用.

    配了留存 (``keep_rulings``) 时, 每次请求先按「模型标识 + 调用参数 + 完整提示词」查留存, 有就直接用, 不调用模型;
    主用的查不到再查备用型号留下的. 当前裁决上下文要求强制重问 (``RulingScope.force``) 时照常调用 (先问主用),
    能用的新答复追加留存并取代同键旧答复 (见 ``rulings``).

    默认一部片的全部冲突字段 (含简介) 合成一次请求; 只有答复为空 / 无法解析 / 含拒答时, 才拆成「简介」与「其余」两组重问,
    一组失败不连累另一组 (失败组的裁决带 ``failed``).
    """

    unmask_system: str = UNMASK_SYSTEM_PROMPT
    """(fork) 打码还原的提示词; 下限设置改过时由 ``build_adjudicator`` 换上."""
    unmask_min_confidence: float = DEFAULT_MIN_CONFIDENCE
    """(fork) ``unmask.min_confidence``: 理由明确拒答的题, 赢家要达到它才算作答."""
    unmask_min_fill: float = DEFAULT_MIN_FILL
    """(fork) ``unmask.min_fill_confidence``: 认没作答时用."""
    _store: RulingStore | None = None
    _signature: CallSignature | None = None
    _routes: Mapping[LlmTask, TaskRoute]
    _cli_client: ClaudeCliClient | None = None

    def keep_rulings(self, store: RulingStore | None, signature: CallSignature) -> None:
        """启用答复留存; ``store`` 为 None 时不留存也不复用."""
        self._store = store
        self._signature = signature

    def use_routes(self, routes: Mapping[LlmTask, TaskRoute], cli_client: ClaudeCliClient | None) -> None:
        self._routes = routes
        self._cli_client = cli_client

    @property
    def cooldown_until(self) -> datetime | None:
        """本机 CLI 的额度冷却结束时刻; 没有任务走 CLI 或没在冷却时为 None."""
        return self._cli_client.cooldown_until if self._cli_client is not None else None

    def _single_route(self, side: Side) -> None:
        self._routes = dict.fromkeys(_ADJUDICATION_TASKS, TaskRoute(LlmTask.FIELDS, side))

    @staticmethod
    def _offline_blocked(fields: Sequence[str]) -> bool:
        """离线重算 (模型闸门不放行) 时记下「需要模型」并告诉调用方这次不发请求; 其它路径恒为假."""
        try:
            offline.check(f"adjudicate:{','.join(fields)}")
        except offline.ModelCallSkipped:
            _last_failure.set(OFFLINE_FAILURE)
            return True
        return False

    async def _kept(
        self, route: TaskRoute, system: str, user: str, number: str, kind: str, check: AnswerCheck
    ) -> KeptRuling | None:
        """留存里现成的答复: 主用的优先, 没有再找备用型号的. 这次的 ``check`` 通不过的不沿用; 其中判为没作答的删掉,
        解析不了、少答的留着 (重问后的新答复照常标取代)."""
        store, signature = self._store, route.primary.signature or self._signature
        if store is None or signature is None:
            return None
        try:
            for wanted in (signature, await route.lookup_signatures()):
                if wanted is None:
                    continue
                kept = await store.get_current(wanted.key(system, user))
                kept = kept or await store.get_same_line(wanted, system, user)
                if kept is not None and check(kept.response) is not None:
                    if declined_answer(kind, kept.response):
                        await store.discard(kept.id)
                        logger.info("adjudicator dropped declined ruling", number=number, kind=kind, ruling_id=kept.id)
                    continue
                if kept is not None:
                    logger.info("adjudicator reused kept ruling", number=number, kind=kind, ruling_id=kept.id)
                    return kept
        except Exception:
            logger.warning("llm ruling lookup failed", number=number, exc_info=True)
        return None

    async def _ask_kept(
        self,
        number: str,
        system: str,
        user: str,
        *,
        task: LlmTask,
        fields: Sequence[str],
        kind: str,
        check: AnswerCheck,
        switch: Callable[[FailureCause], bool] | None = None,
    ) -> _Asked:
        """带留存的请求: 同键已有 ``check`` 认可的答复且不强制重问时直接返回它; 否则调用模型, ``check`` 认可的答复追加留存."""
        route = self._routes[task]
        scope = current_scope()
        _last_failure.set("")
        if scope is None or not scope.force:
            kept = await self._kept(route, system, user, number, kind, check)
            if kept is not None:
                return _Asked(kept.response, model=kept.model)
        if self._offline_blocked(fields):
            return _Asked(None, Failure.of(FailureCause.OFFLINE))  # 留存里没有: 离线重算不问模型 (已记「需要模型」)
        routed = await route.ask(number, system, user, check, switch=switch)
        answer = routed.answer
        if answer.text is None and answer.failure is not None:
            _last_failure.set(answer.failure.label)
        new_id = None
        if answer.failure is None and answer.text is not None:
            new_id = await self._keep(route, routed, system, user, number=number, fields=fields, kind=kind)
        await route.log(routed, number, ruling_id=new_id)
        signature = route.primary.signature or self._signature
        answered = _answered_by(answer, routed.signature if routed.backup is not None else signature)
        primary = None
        if routed.backup is not None and routed.primary.text is not None:
            primary = (routed.primary.text, _answered_by(routed.primary, signature))
        failed = []
        if routed.primary.failure is not None:
            failed.append(
                ("主用", _answered_by(routed.primary, signature), routed.primary.failure.cause, routed.primary.text)
            )
        if routed.backup is not None and routed.backup.failure is not None:
            model = _answered_by(routed.backup, routed.signature)
            failed.append(("备用", model, routed.backup.failure.cause, routed.backup.text))
        return _Asked(answer.text, answer.failure, answered, primary, tuple(failed))

    async def _keep(
        self,
        route: TaskRoute,
        routed: Routed,
        system: str,
        user: str,
        *,
        number: str,
        fields: Sequence[str],
        kind: str,
    ) -> int | None:
        store, primary = self._store, route.primary.signature or self._signature
        signature = routed.signature if routed.backup is not None else primary
        answer = routed.answer
        if store is None or signature is None or answer.text is None:
            return None
        switched = routed.backup is not None
        scope = current_scope()
        record = RulingRecord(
            key=signature.key(system, user),
            signature=signature,
            model_resolved=answer.model,
            system=system,
            user=user,
            prompt_version=PROMPT_VERSION,
            code_version=_code_version(),
            kind=kind,
            fields=fields,
            number=number,
            media_file_id=scope.media_file_id if scope is not None else None,
            metadata_id=scope.metadata_id if scope is not None else None,
            task_id=current_task_id(),
            response=answer.text,
            fallback_from=primary.model if switched and primary is not None else None,
            primary_failure=routed.primary.failure.label if switched and routed.primary.failure else None,
        )
        try:
            with failures.watch("ruling_keep", "模型答复没留存"):
                new_id = await store.append(record)
        except Exception:
            logger.warning("llm ruling keep failed", number=number, exc_info=True)
            return None
        if scope is not None:
            scope.store = store
            scope.recorded.append(new_id)
        return new_id

    async def _ask_fields(
        self,
        number: str,
        group: Sequence[FieldComparison],
        switch: Callable[[FailureCause], bool] | None = None,
    ) -> tuple[str | None, Failure | None]:
        asked = await self._ask_kept(
            number,
            SYSTEM_PROMPT,
            build_user_prompt(number, group),
            task=LlmTask.FIELDS,
            fields=_field_names(group),
            kind="fields",
            check=lambda t: _fields_check(t, group),
            switch=switch,
        )
        return asked.text, asked.failure

    async def _split(
        self,
        number: str,
        conflicts: Sequence[FieldComparison],
        first: tuple[str | None, Failure | None],
    ) -> dict[MetadataField, Ruling] | None:
        """合并请求不可用时按组重问. ``first`` 是合并请求的结果 (只有一组时直接用它, 不重复提问); 每组都失败返回 None."""
        groups = split_groups(conflicts)
        out: dict[MetadataField, Ruling] = {}
        for group in groups:
            reuse = len(groups) == 1 and (first[0] is not None or _refused_by_classifier(first[1]))
            text, failure = first if reuse else await self._ask_fields(number, group)
            if _refused_by_classifier(failure) and group[0].field in PLOT_GROUP:
                logger.info("adjudicator plot group refused, keep nfo plot by rule")
                out.update({c.field: plot_rule_ruling() for c in group})
                continue
            out.update(_group_rulings(text, group))
        return None if out and all(r.failed for r in out.values()) else out

    async def try_adjudicate(
        self, number: str, conflicts: Sequence[FieldComparison]
    ) -> dict[MetadataField, Ruling] | None:
        if not conflicts:
            return {}
        # 能拆组时, 合并题只是解析不了 / 为空先拆组问主用; 拒答、拦截、超时这类直接换备用问同一道合并题.
        splittable = len(split_groups(conflicts)) > 1
        first = await self._ask_fields(number, conflicts, _not_about_format if splittable else None)
        text, failure = first
        if text is None and not _refused_by_classifier(failure):
            return None
        if text is not None:
            parsed = parse_rulings_strict(text, conflicts)
            if parsed is not None and not _refused(parsed):
                return parsed
        return await self._split(number, conflicts, first)

    async def adjudicate(self, number: str, conflicts: Sequence[FieldComparison]) -> dict[MetadataField, Ruling]:
        rulings = await self.try_adjudicate(number, conflicts)
        return rulings if rulings is not None else _failed(conflicts)

    async def adjudicate_unmask(
        self, number: str, title: str, questions: Sequence[UnmaskQuestion]
    ) -> dict[int, UnmaskRuling] | None:
        """打码还原的裁决 (``aggregate/unmask_llm.py``): 每题给各候选打分; 请求失败或答复不是约定的 JSON 返回 None.

        有题没打分时同一批原样问备用型号; 主用答过的题一律用主用的, 只有主用没答的题用备用答出的.
        每条 ruling 的 ``model`` 是实际答这一题的型号.
        """
        if not questions:
            return {}

        def check(text: str) -> FailureCause | None:
            parsed = parse_unmask_rulings(text, questions, self.unmask_min_fill, self.unmask_min_confidence)
            if parsed is None:
                return _unusable(text)
            return None if len(parsed) == len(questions) else FailureCause.INCOMPLETE

        asked = await self._ask_kept(
            number,
            self.unmask_system,
            build_unmask_prompt(number, title, questions),
            task=LlmTask.UNMASK,
            fields=["unmask"],
            kind="unmask",
            check=check,  # (fork) 有题没答全的答复不留存, 下次重问
        )
        for role, model, cause, text in asked.failed:  # (fork, Q540) 只记短类别与题号, 不记提示词与答复原文
            parsed = parse_unmask_rulings(text, questions, self.unmask_min_fill, self.unmask_min_confidence) or {}
            missing = [q.id for q in questions if q.id not in parsed]
            logger.warning(
                "打码还原裁决答复没通过检查",
                number=number,
                role=role,
                model=model,
                cause=f"少答 {len(missing)} 题" if cause is FailureCause.INCOMPLETE else str(cause),
                questions=missing,
            )
        answered = _unmask_by(asked.text, questions, asked.model, self.unmask_min_fill, self.unmask_min_confidence)
        if asked.primary is None:
            return answered
        first = _unmask_by(
            asked.primary[0], questions, asked.primary[1], self.unmask_min_fill, self.unmask_min_confidence
        )
        if first is None:
            return answered
        return {**(answered or {}), **first}

    async def suggest_reviews(
        self, kind: ReviewSuggestionKind, questions: Sequence[SuggestQuestion]
    ) -> dict[int, SuggestRuling] | None:
        """(fork) 共演 / 演员资料来源待审的建议 (``aggregate/review_suggest.py``): 每题在两个结论里选一个并给把握度; 请求失败或答复不是约定的 JSON 返回 None."""
        if not questions:
            return {}

        def check(text: str) -> FailureCause | None:
            if parse_review_rulings(text, kind, questions) is None:
                return _unusable(text)
            # 有题没作答: 交备用、不留存 (与首次清理同一判法)
            return FailureCause.REFUSAL if declined_answer("review_suggest", text) else None

        asked = await self._ask_kept(
            f"review:{kind}",
            review_system_prompt(kind),
            build_review_prompt(kind, questions),
            task=LlmTask.REVIEW_SUGGEST,
            fields=["review_suggest"],
            kind="review_suggest",
            check=check,
        )

        def answered(text: str) -> dict[int, SuggestRuling] | None:
            """没作答的题不算 (``declined_ids``, 与检查、首次清理同一认法: 没给结论、理由像拒答); 给了结论的照用."""
            parsed = parse_review_rulings(text, kind, questions)
            if parsed is None:
                return None
            dropped = declined_ids("review_suggest", text)
            return {i: ruling for i, ruling in parsed.items() if i not in dropped}

        got = None if asked.text is None else answered(asked.text)
        if asked.primary is None:
            return got
        first = answered(asked.primary[0])
        if first is None:
            return got
        return {**(got or {}), **first}  # 主用答过的题用主用的


def _answered_by(attempt: Attempt, signature: CallSignature | None) -> str:
    """(fork) 实际作答的型号; 读不到时记请求时的型号名."""
    return attempt.model or (signature.model.partition("/")[2] if signature is not None else "")


def _unmask_by(
    text: str | None, questions: Sequence[UnmaskQuestion], model: str, min_fill: float, min_confidence: float
) -> dict[int, UnmaskRuling] | None:
    """解析打码答复, 各条记上作答的型号."""
    rulings = parse_unmask_rulings(text, questions, min_fill, min_confidence)
    if rulings is None:
        return None
    return {i: ruling.model_copy(update={"model": model}) for i, ruling in rulings.items()}


def _unusable(text: str) -> FailureCause:
    return FailureCause.REFUSAL if is_refusal(text) else FailureCause.UNPARSABLE


def _fields_check(text: str, group: Sequence[FieldComparison]) -> FailureCause | None:
    """字段组答复能不能用: 能严格解析且不含拒答 (拒答可能只是这一次被拦, 下次重问)."""
    parsed = parse_rulings_strict(text, group)
    if parsed is None:
        return _unusable(text)
    return FailureCause.REFUSAL if _refused(parsed) else None


def _not_about_format(cause: FailureCause) -> bool:
    return cause not in (FailureCause.UNPARSABLE, FailureCause.EMPTY, FailureCause.TRUNCATED)


def _refused_by_classifier(failure: Failure | None) -> bool:
    """接口分类器拒答 (正文多半是空的)."""
    return failure is not None and failure.cause is FailureCause.REFUSAL


def _api_failure(exc: BaseException) -> str:
    """接口异常归成短类别 (不带原始报错, 可能含凭据)."""
    return classify_error(exc).label


class LLMAdjudicator(_BaseAdjudicator):
    def __init__(self, model: Model, *, rate_limit: float = 2.0) -> None:
        # 与翻译相同: LLM 端点独立限速, 桶容量 1.
        self._single_route(HttpSide(model, AsyncLimiter(1, 1 / rate_limit), stage="adjudicate"))

    @classmethod
    def routed(cls) -> LLMAdjudicator:
        """空壳: 各任务的路由由 ``use_routes`` 给."""
        return cls.__new__(cls)


class ClaudeCliAdjudicator(_BaseAdjudicator):
    """经本机 Claude Code (订阅登录) 裁决, 不需要 API 密钥."""

    def __init__(self, client: ClaudeCliClient) -> None:
        self._client = client
        self._cli_client = client
        self._single_route(CliSide(client, stage="adjudicate"))

    @property
    def client(self) -> ClaudeCliClient:
        return self._client


def call_signature(config: NfoImportConfig) -> CallSignature:
    """留存键里的调用身份: 方式与设置里的模型名 (CLI 的别名如 opus 原样记; 实际作答的具体模型另记 ``model_resolved``).

    两种方式都没有设温度、种子、思考开关等参数 (用服务端默认), 参数里只记会换掉作答方的接口地址.
    接口地址可能带凭据 (``user:pass@``、``?key=``): 落库的只留去掉这些后的地址, 原值只以摘要进键; 不含 api_key.
    设置里的模型名是别名 (``opus``、``claude-opus-latest``) 时, 别名改指新型号后仍复用旧答复 (``model_resolved`` 记了实际作答的模型),
    同一档换型号也一样 (``RulingStore.get_same_line``); 要重判, 用审核页「重试」或刮削载荷 ``readjudicate``.
    按任务覆盖过方式或型号时, 那项任务用自己的身份 (``router.call_identity``).
    """
    return call_identity(config, config.provider, config.model)


_ADJUDICATION_TASKS = (LlmTask.FIELDS, LlmTask.UNMASK, LlmTask.REVIEW_SUGGEST)


def build_adjudicator(
    config: NfoImportConfig,
    *,
    proxy: str | None = None,
    cli_client: ClaudeCliClient | None = None,
    store: RulingStore | None = None,
    router: ModelRouter | None = None,
    unmask_fallback: str | None = None,
    unmask_min_fill: float | None = None,
    unmask_min_confidence: float | None = None,
) -> LLMAdjudicator | ClaudeCliAdjudicator | None:
    """三项裁决任务都用不了 (未启用, 或走接口而缺密钥) 时返回 ``None``: 调用方把冲突全部转人工.
    给了 ``store`` 时答复按输入留存与复用.
    """
    if unmask_fallback is not None:  # (fork) 打码还原有自己的备用型号设置
        config = with_unmask_fallback(config, unmask_fallback)
    ready = [task for task in _ADJUDICATION_TASKS if usable(config, task)]
    if not ready:
        return None
    router = router or ModelRouter(store=store, cli_client=cli_client)
    limiter = AsyncLimiter(1, 1 / config.rate_limit)
    routes = {
        task: router.route(config, task, stage="adjudicate", proxy=proxy, timeout=_TIMEOUT, limiter=limiter)
        for task in _ADJUDICATION_TASKS
    }
    adjudicator: LLMAdjudicator | ClaudeCliAdjudicator
    if task_settings(config, ready[0]).provider is NfoLlmProvider.CLAUDE_CLI:
        adjudicator = ClaudeCliAdjudicator(router.client(config))
    else:
        adjudicator = LLMAdjudicator.routed()
    adjudicator.use_routes(routes, router.cli_client)
    if unmask_min_fill is not None:  # (fork) 提示词里写的下限跟着设置走
        adjudicator.unmask_system = unmask_system_prompt(unmask_min_fill)
        adjudicator.unmask_min_fill = unmask_min_fill
    if unmask_min_confidence is not None:
        adjudicator.unmask_min_confidence = unmask_min_confidence
    adjudicator.keep_rulings(store, call_signature(config))
    return adjudicator
