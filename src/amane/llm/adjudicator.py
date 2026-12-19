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
from ..aggregate.review_suggest import (
    SuggestQuestion,
    SuggestRuling,
)
from ..aggregate.review_suggest import build_user_prompt as build_review_prompt
from ..aggregate.review_suggest import parse_rulings as parse_review_rulings
from ..aggregate.review_suggest import system_prompt as review_system_prompt
from ..aggregate.unmask_llm import (
    SYSTEM_PROMPT as UNMASK_SYSTEM_PROMPT,
)
from ..aggregate.unmask_llm import (
    UnmaskQuestion,
    UnmaskRuling,
)
from ..aggregate.unmask_llm import build_user_prompt as build_unmask_prompt
from ..aggregate.unmask_llm import parse_rulings as parse_unmask_rulings
from ..build_info import code_version
from ..config import NfoImportConfig, NfoLlmProvider
from ..db.models import ReviewSuggestionKind
from ..enums import FAILURE_REASON_PREFIX, MetadataField
from . import offline
from .claude_cli import ClaudeCliClient, build_cli_client
from .failures import TranslationFailureKind, classify_exception
from .model import build_model
from .rulings import CallSignature, RulingRecord, RulingStore, current_scope, current_task_id, redact_url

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

_JUDGE_VERBS = r"(?!\s+(?:determine|judge|assess|evaluate|tell)\b)"
"""「cannot determine / unable to tell」是正常的无法判断, 不算拒答."""
_REFUSAL = re.compile(
    r"^\s*(?:抱歉\s*[，,]\s*)?"
    r"(?:I(?:\s+(?:won['’]t|will\s+not|(?:can['’]t|cannot|am\s+unable\s+to|am\s+not\s+able\s+to)" + _JUDGE_VERBS + ")"
    r"|['’]m\s+(?:unable|not\s+able)\s+to" + _JUDGE_VERBS + ")"
    r"|(?:I['’]m\s+sorry|Sorry),?\s+(?:but\s+)?I\s+(?:won['’]t|(?:can['’]t|cannot|am\s+unable(?:\s+to)?)"
    + _JUDGE_VERBS
    + ")"
    + r"|I['’]m\s+sorry,?\s+but"
    r"|我(?:不能|不会)(?:协助|评估|处理|帮助|帮你|回答这)|我无法(?:协助|处理|帮助|帮你|回答这)|无法协助|拒绝(?:评估|回答|处理))"
)
"""只匹配明确拒答的开头短语 (区分大小写, 开头可带「抱歉，」); 「我无法判断 / 评估 / 确定…」
「I cannot determine…」「Sorry, it is unclear」是正常的无法判断, 不算."""


def is_refusal(text: str | None) -> bool:
    """正文 (或一条理由) 开头是明确拒绝: 「无法判断」「证据不足」这类正常的 undecided 理由不算."""
    return bool(text) and _REFUSAL.match(_THINK.sub("", text or "")) is not None


def plot_rule_ruling() -> Ruling:
    return Ruling(choice=Choice.NFO, confidence=1.0, reason=PLOT_REFUSAL_REASON, rule=True)


class SameFilm(StrEnum):
    YES = "yes"
    NO = "no"
    UNDECIDED = "undecided"


class IdentityRuling(BaseModel):
    """「视频是不是这部片」的判断."""

    same_film: SameFilm
    confidence: float = Field(ge=0, le=1)
    reason: str = ""
    failed: bool = False
    """请求失败或答复无法解析 (``same_film`` 为 undecided, ``reason`` 写失败类别): 身份审核记为 ``UNAVAILABLE``, 不是「模型判不了」."""


UNDECIDED_IDENTITY = IdentityRuling(same_film=SameFilm.UNDECIDED, confidence=0, reason="")


def failed_identity(category: str = "") -> IdentityRuling:
    """请求失败的身份结论; ``category`` 是身份请求自己的失败类别, 空表示请求成功但答复无法解析."""
    reason = FAILURE_REASON_PREFIX + (category or "答复无法解析")
    return IdentityRuling(same_film=SameFilm.UNDECIDED, confidence=0, reason=reason, failed=True)


@dataclass(frozen=True)
class IdentityQuestion:
    """附在裁决请求里的身份问题: 文件实际时长与两边在身份上有参考价值的字段."""

    file_duration_minutes: float | None
    comparisons: Sequence[FieldComparison]
    editions: Sequence[str] = ()
    """DMM 各版本 (普通版 / 特典版 / 分割版) 的商品编号与片长, 每行一个; 视频时长与哪一版吻合是身份的关键证据."""
    same_number: Sequence[str] = ()
    """同一番号下别的片商 / 年代的候选 (来源挑不出是哪一部时登记的), 每行一个."""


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

IDENTITY_SYSTEM_PROMPT = """

另外, 这次旧 NFO 与网上数据差别很大, 请先判断: 用户的视频文件, 是不是网上刮削到的这部片 (而不是别的片被错认成了这个番号).
依据: 视频文件的实际时长、演员名单、发行日期、时长、片商与发行商是否对得上; 标题只作参考 (nfo 常是译文).
若给出「DMM 各版本」, 视频时长与某一版片长吻合就是那一版 (同一部片的特典版 / 分割版不算别的片); 若给出「同一番号下的其它候选」, 先判断视频更像哪一部.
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


def _field(obj: object, name: str) -> object:
    return obj.get(name) if isinstance(obj, Mapping) else getattr(obj, name, None)


def edition_lines(snapshots: Mapping[str, object]) -> list[str]:
    """各来源快照里的版本信息 (选中的商品与同号候选: 版次、商品编号、品番、标称片长), 每个商品一行; 没有就空."""
    rows: list[str] = []
    seen: set[tuple[str, str]] = set()
    for site, snap in snapshots.items():
        refs: list[object] = []
        for key in ("edition", "edition_candidates"):
            value = _field(snap, key)
            refs.extend(value if isinstance(value, list) else [value] if value else [])
        for ref in refs:
            product = _field(ref, "product_id")
            if not product or (site, str(product)) in seen:
                continue
            seen.add((site, str(product)))
            kind = _field(ref, "kind")
            runtime = _field(ref, "runtime")
            dvd_id = _field(ref, "dvd_id")
            rows.append(
                f"{site}: {getattr(kind, 'value', kind)} {product}"
                + (f" ({dvd_id})" if dvd_id else "")
                + (f" 片长 {runtime} 分" if runtime else " 片长未知")
            )
    return rows[:12]


def same_number_lines(differences: Sequence[Mapping[str, object]]) -> list[str]:
    """身份待审差异里「同号多部未定」登记的候选 (带 site 的标题行): ``站点: 候选摘要``."""
    return [
        f"{d['site']}: {d.get('online')}"
        for d in differences
        if d.get("site") and d.get("field") == "title" and d.get("online")
    ][:8]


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
    if question.editions:
        lines.append("DMM 各版本 (视频时长与哪一版的片长吻合, 就说明是哪一版):")
        lines.extend(f"  {row}" for row in question.editions)
    if question.same_number:
        lines.append("同一番号下的其它候选 (不同片商 / 年代的另一部片):")
        lines.extend(f"  {row}" for row in question.same_number)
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


PROMPT_VERSION = hashlib.sha256((SYSTEM_PROMPT + "\x00" + IDENTITY_SYSTEM_PROMPT).encode("utf-8")).hexdigest()[:12]
"""提示词模板版本 (两段 system 提示词的摘要). 只记进留存; 复用与否看包含完整提示词的键."""


@functools.cache
def _code_version() -> str:
    """git 提交号 (打包版取构建时写入的), 取不到时退回包版本."""
    try:
        return code_version()
    except Exception:
        return "unknown"


@dataclass(frozen=True)
class LlmAnswer:
    text: str | None
    model: str | None = None
    """实际作答的模型 (Claude CLI 从结果的 modelUsage 读); 读不到为 None."""
    failure: str = ""
    """没拿到正文时的失败类别 (短词, 不含原始报错)."""


def _field_names(group: Sequence[FieldComparison]) -> list[str]:
    return [str(c.field) for c in group]


def _fields_ok(text: str, group: Sequence[FieldComparison]) -> bool:
    """字段组答复可留存: 能严格解析且不含拒答 (拒答可能只是这一次被拦, 下次重问)."""
    parsed = parse_rulings_strict(text, group)
    return parsed is not None and not _refused(parsed)


class _BaseAdjudicator:
    """提示词与解析共用; 子类只实现 ``_ask``.

    配了留存 (``keep_rulings``) 时, 每次请求先按「模型标识 + 调用参数 + 完整提示词」查留存, 有就直接用, 不调用模型;
    当前裁决上下文要求强制重问 (``RulingScope.force``) 时照常调用, 能用的新答复追加留存并取代同键旧答复 (见 ``rulings``).

    默认一部片的全部冲突字段 (含简介) 合成一次请求; 只有答复为空 / 无法解析 / 含拒答时, 才拆成「简介」与「其余」两组重问,
    一组失败不连累另一组 (失败组的裁决带 ``failed``).
    """

    _store: RulingStore | None = None
    _signature: CallSignature | None = None

    def keep_rulings(self, store: RulingStore | None, signature: CallSignature) -> None:
        """启用答复留存; ``store`` 为 None 时不留存也不复用."""
        self._store = store
        self._signature = signature

    async def _ask(self, number: str, system: str, user: str) -> str | None:
        """发一次请求取正文; 失败返回 None."""
        raise NotImplementedError

    async def _ask_answer(self, number: str, system: str, user: str) -> LlmAnswer:
        """发一次请求; 子类能读出实际作答的模型时覆盖它."""
        return LlmAnswer(await self._ask(number, system, user))

    @staticmethod
    def _offline_blocked(fields: Sequence[str]) -> bool:
        """离线重算 (模型闸门不放行) 时记下「需要模型」并告诉调用方这次不发请求; 其它路径恒为假."""
        try:
            offline.check(f"adjudicate:{','.join(fields)}")
        except offline.ModelCallSkipped:
            _last_failure.set(OFFLINE_FAILURE)
            return True
        return False

    async def _ask_plain(self, number: str, system: str, user: str, fields: Sequence[str] = ()) -> str | None:
        if self._offline_blocked(fields):
            return None
        answer = await self._ask_answer(number, system, user)
        if answer.text is None:
            _last_failure.set(answer.failure)
        return answer.text

    async def _ask_kept(
        self,
        number: str,
        system: str,
        user: str,
        *,
        fields: Sequence[str],
        kind: str,
        accept: Callable[[str], bool],
    ) -> str | None:
        """带留存的请求: 同键已有答复且不强制重问时直接返回它; 否则调用模型, ``accept`` 认可的答复追加留存."""
        store, signature = self._store, self._signature
        _last_failure.set("")
        if store is None or signature is None:
            return await self._ask_plain(number, system, user, fields)
        scope = current_scope()
        key = signature.key(system, user)
        if scope is None or not scope.force:
            try:
                kept = await store.get_current(key)
            except Exception:
                logger.warning("llm ruling lookup failed", number=number, exc_info=True)
                kept = None
            if kept is not None:
                logger.info("adjudicator reused kept ruling", number=number, kind=kind, ruling_id=kept.id)
                return kept.response
        if self._offline_blocked(fields):
            return None  # 留存里没有: 离线重算不问模型 (已记「需要模型」)
        answer = await self._ask_answer(number, system, user)
        text = answer.text
        if text is None:
            _last_failure.set(answer.failure)
        if text is None or not text.strip() or not accept(text):
            return text
        record = RulingRecord(
            key=key,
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
            response=text,
        )
        try:
            new_id = await store.append(record)
        except Exception:
            logger.warning("llm ruling keep failed", number=number, exc_info=True)
            return text
        if scope is not None:
            scope.store = store
            scope.recorded.append(new_id)
        return text

    async def _split(
        self, number: str, conflicts: Sequence[FieldComparison], first_text: str | None
    ) -> dict[MetadataField, Ruling] | None:
        """合并请求不可用时按组重问. ``first_text`` 是合并请求的正文 (只有一组时直接复用它, 不重复提问); 每组都失败返回 None."""
        groups = split_groups(conflicts)
        out: dict[MetadataField, Ruling] = {}
        for group in groups:
            text = first_text if len(groups) == 1 and first_text is not None else None
            if text is None:
                text = await self._ask_kept(
                    number,
                    SYSTEM_PROMPT,
                    build_user_prompt(number, group),
                    fields=_field_names(group),
                    kind="fields",
                    accept=lambda t, g=group: _fields_ok(t, g),
                )
            out.update(_group_rulings(text, group))
        return None if out and all(r.failed for r in out.values()) else out

    async def try_adjudicate(
        self, number: str, conflicts: Sequence[FieldComparison]
    ) -> dict[MetadataField, Ruling] | None:
        if not conflicts:
            return {}
        text = await self._ask_kept(
            number,
            SYSTEM_PROMPT,
            build_user_prompt(number, conflicts),
            fields=_field_names(conflicts),
            kind="fields",
            accept=lambda t: _fields_ok(t, conflicts),
        )
        if text is None:
            return None
        parsed = parse_rulings_strict(text, conflicts)
        if parsed is not None and not _refused(parsed):
            return parsed
        return await self._split(number, conflicts, text)

    async def adjudicate(self, number: str, conflicts: Sequence[FieldComparison]) -> dict[MetadataField, Ruling]:
        rulings = await self.try_adjudicate(number, conflicts)
        return rulings if rulings is not None else _failed(conflicts)

    async def adjudicate_unmask(
        self, number: str, title: str, questions: Sequence[UnmaskQuestion]
    ) -> dict[int, UnmaskRuling] | None:
        """打码还原的裁决 (``aggregate/unmask_llm.py``): 每题在候选里选一个; 请求失败或答复不是约定的 JSON 返回 None."""
        if not questions:
            return {}
        text = await self._ask_kept(
            number,
            UNMASK_SYSTEM_PROMPT,
            build_unmask_prompt(number, title, questions),
            fields=["unmask"],
            kind="unmask",
            accept=lambda t: parse_unmask_rulings(t, questions) is not None,
        )
        return parse_unmask_rulings(text, questions)

    async def suggest_reviews(
        self, kind: ReviewSuggestionKind, questions: Sequence[SuggestQuestion]
    ) -> dict[int, SuggestRuling] | None:
        """(fork) 共演 / 演员资料来源待审的建议 (``aggregate/review_suggest.py``): 每题在两个结论里选一个并给把握度; 请求失败或答复不是约定的 JSON 返回 None."""
        if not questions:
            return {}
        text = await self._ask_kept(
            f"review:{kind}",
            review_system_prompt(kind),
            build_review_prompt(kind, questions),
            fields=["review_suggest"],
            kind="review_suggest",
            accept=lambda t: parse_review_rulings(t, kind, questions) is not None,
        )
        return parse_review_rulings(text, kind, questions)

    async def _ask_identity(
        self, number: str, conflicts: Sequence[FieldComparison], question: IdentityQuestion
    ) -> str | None:
        head = build_user_prompt(number, conflicts) if conflicts else f"番号: {number}\n"
        user = f"{head}\n{build_identity_block(number, question)}\n"
        return await self._ask_kept(
            number,
            SYSTEM_PROMPT + IDENTITY_SYSTEM_PROMPT,
            user,
            fields=[*_field_names(conflicts), "identity"],
            kind="identity",
            accept=lambda t: parse_identity_strict(t) is not None,
        )

    async def _identity_rulings(
        self, number: str, conflicts: Sequence[FieldComparison], text: str | None
    ) -> dict[MetadataField, Ruling] | None:
        """身份请求的字段裁决: 合并请求答得好就用它; 无法解析或含拒答时, 字段另按组重问 (不带身份问题)."""
        if not conflicts:
            return {}
        parsed = parse_rulings_strict(text, conflicts)
        if text is not None and (parsed is None or _refused(parsed)):
            return await self._split(number, conflicts, None)
        return parsed

    async def _identity_answer(
        self, number: str, conflicts: Sequence[FieldComparison], question: IdentityQuestion
    ) -> tuple[dict[MetadataField, Ruling] | None, IdentityRuling | None, str]:
        """合并的身份请求; 拿不到身份结论而冲突里有简介时, 去掉简介重问一次 (简介常是拒答的原因), 简介另按组处理.

        请求被内容审核拦截 (没有正文) 同样去掉简介重问一次, 重问拿到的身份结论在理由里记一笔.
        返回 (字段裁决, 身份结论, 身份请求的失败类别); 字段全部失败时裁决为 None, 身份拿不到时为 None.
        失败类别在身份请求返回时立刻取出, 不被后面的字段请求覆盖; 请求成功但解析不了时为空.
        """
        text = await self._ask_identity(number, conflicts, question)
        failure = _last_failure.get() if text is None else ""
        identity = parse_identity_strict(text)
        plot = [c for c in conflicts if c.field in PLOT_GROUP]
        blocked = text is None and failure == BLOCKED_CATEGORY
        if identity is not None or not plot or (text is None and not blocked):
            return await self._identity_rulings(number, conflicts, text), identity, failure
        rest = [c for c in conflicts if c.field not in PLOT_GROUP]
        retry_text = await self._ask_identity(number, rest, question)
        failure = _last_failure.get() if retry_text is None else ""
        identity = parse_identity_strict(retry_text)
        if blocked and identity is not None:
            identity = identity.model_copy(
                update={"reason": f"{identity.reason} (首次请求被内容审核拦截, 去掉简介重问)".strip()}
            )
        rest_rulings = await self._identity_rulings(number, rest, retry_text)
        if blocked:
            plot_rulings: dict[MetadataField, Ruling] | None = None  # 带简介的请求被拦, 简介不再单独问
        elif is_refusal(text):
            plot_rulings = {c.field: plot_rule_ruling() for c in plot}
        else:
            plot_rulings = await self._split(number, plot, None)
        if rest_rulings is None and plot_rulings is None:
            return None, identity, failure
        merged = {**(rest_rulings if rest_rulings is not None else _failed(rest))}
        merged.update(plot_rulings if plot_rulings is not None else _failed(plot, BLOCKED_CATEGORY if blocked else ""))
        return merged, identity, failure

    async def try_adjudicate_identity(
        self, number: str, conflicts: Sequence[FieldComparison], question: IdentityQuestion
    ) -> Adjudication | None:
        rulings, identity, _ = await self._identity_answer(number, conflicts, question)
        if identity is None or rulings is None:
            return None
        return Adjudication(rulings=rulings, identity=identity)

    async def adjudicate_identity(
        self, number: str, conflicts: Sequence[FieldComparison], question: IdentityQuestion
    ) -> Adjudication:
        # 刮削路径: 字段裁决与身份判断各算各的, 一边漏答不拖累另一边.
        rulings, identity, failure = await self._identity_answer(number, conflicts, question)
        return Adjudication(
            rulings=rulings if rulings is not None else _failed(conflicts),
            identity=identity or failed_identity(failure),
        )


def _api_failure(exc: BaseException) -> str:
    """接口异常归成短类别 (不带原始报错, 可能含凭据)."""
    kind, status = classify_exception(exc)
    if kind is TranslationFailureKind.TIMEOUT:
        return "超时"
    if kind is TranslationFailureKind.UNREACHABLE:
        return "连不上接口"
    if status is not None:
        return BLOCKED_CATEGORY if status == 400 and "safeguard" in str(exc).lower() else f"接口返回 {status}"
    return "接口异常"


class LLMAdjudicator(_BaseAdjudicator):
    def __init__(self, model: Model, *, rate_limit: float = 2.0) -> None:
        self._model = model
        # 与翻译相同: LLM 端点独立限速, 桶容量 1.
        self._limiter = AsyncLimiter(1, 1 / rate_limit)

    async def _ask(self, number: str, system: str, user: str) -> str | None:
        return (await self._ask_answer(number, system, user)).text

    async def _ask_answer(self, number: str, system: str, user: str) -> LlmAnswer:
        messages: list[ModelMessage] = [
            ModelRequest(parts=[SystemPromptPart(content=system), UserPromptPart(content=user)])
        ]
        offline.check("adjudicate")
        async with self._limiter:
            try:
                response = await model_request(self._model, messages)
            except Exception as e:
                logger.warning("adjudicator request failed", number=number, error=str(e))
                return LlmAnswer(None, failure=_api_failure(e))
        return LlmAnswer(response.text or None, failure="" if response.text else "空结果")


class ClaudeCliAdjudicator(_BaseAdjudicator):
    """经本机 Claude Code (订阅登录) 裁决, 不需要 API 密钥."""

    def __init__(self, client: ClaudeCliClient) -> None:
        self._client = client

    @property
    def client(self) -> ClaudeCliClient:
        return self._client

    async def _ask(self, number: str, system: str, user: str) -> str | None:
        offline.check("adjudicate")
        return await self._client.ask(number, system, user)

    async def _ask_answer(self, number: str, system: str, user: str) -> LlmAnswer:
        offline.check("adjudicate")
        answer = await self._client.ask_answer(number, system, user)
        return LlmAnswer(answer.text, answer.model, answer.failure)


def call_signature(config: NfoImportConfig) -> CallSignature:
    """留存键里的调用身份: 方式与设置里的模型名 (CLI 的别名如 opus 原样记; 实际作答的具体模型另记 ``model_resolved``).

    两种方式都没有设温度、种子、思考开关等参数 (用服务端默认), 参数里只记会换掉作答方的接口地址.
    接口地址可能带凭据 (``user:pass@``、``?key=``): 落库的只留去掉这些后的地址, 原值只以摘要进键; 不含 api_key.
    设置里的模型名若是别名 (如 ``opus``), 别名改指新模型后仍复用旧答复 (``model_resolved`` 记了实际作答的模型);
    换模型后要重判, 用审核页「重试」或刮削载荷 ``readjudicate``.
    """
    if config.provider is NfoLlmProvider.CLAUDE_CLI:
        return CallSignature(model=f"claude_cli/{config.model or 'default'}")
    base_url = config.base_url or ""
    return CallSignature(
        model=f"{config.api_type}/{config.model}", params={"base_url": redact_url(base_url)}, key_extra=base_url
    )


def build_adjudicator(
    config: NfoImportConfig,
    *,
    proxy: str | None = None,
    cli_client: ClaudeCliClient | None = None,
    store: RulingStore | None = None,
) -> LLMAdjudicator | ClaudeCliAdjudicator | None:
    """未启用或 (api 方式) 缺密钥时返回 ``None``: 调用方把冲突全部转人工. 给了 ``store`` 时答复按输入留存与复用."""
    if not config.llm_enabled:
        return None
    if config.provider is NfoLlmProvider.CLAUDE_CLI:
        adjudicator: LLMAdjudicator | ClaudeCliAdjudicator = ClaudeCliAdjudicator(
            cli_client or build_cli_client(config)
        )
        adjudicator.keep_rulings(store, call_signature(config))
        return adjudicator
    if not config.api_key:
        return None
    http_client = AsyncClient(proxy=proxy, timeout=Timeout(_TIMEOUT), follow_redirects=True)
    model = build_model(
        config.api_type, base_url=config.base_url, api_key=config.api_key, model=config.model, http_client=http_client
    )
    adjudicator = LLMAdjudicator(model, rate_limit=config.rate_limit)
    adjudicator.keep_rulings(store, call_signature(config))
    return adjudicator
