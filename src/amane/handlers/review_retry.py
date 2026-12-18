"""审核页的「重试」: 不重刮, 直接把待审条目再交给大模型判定一次.

字段冲突用判定记录里存的 NFO 值 / 网上值 / 各站原值重建 ``FieldComparison``, 一部片一次请求, 结果交给
``apply_import`` 按刮削时同一套规则定状态 (把握度不低于门槛才采用, 否则仍待审); 取值与状态在同一个写事务里落库
(``Repository.settle_nfo_review``). 身份审核用存下的完整比对重建 ``IdentityQuestion`` 直接重问, 结果经 ``judge_identity``
判定后在写锁内核对快照再落库; 存的数据不足以重建时 (老记录) 改为对该文件提交带旧 NFO 的刮削, 由刮削路径重新裁决.

请求失败 (冷却、找不到命令、接口报错) 与「大模型没把握」要分开: 失败时不改任何记录, 计入失败.
只处理仍待审的条目; 人工处理过的与已被重刮替换的不动. 同一条目已在重试中时不重复提交.
采用了新取值或清除了身份待审后, 所在库开启自动整理的, 为受影响的文件入队整理以重写 NFO (按文件去重).

约定 (接口见 ``api/routes/nfo_reviews.py``):
- 裁决器取自当前 worker 的刮削处理器 (``AppRuntime.current_adjudicator``), 每个单元开始前重取, 变为不可用即停止剩余单元;
- 选定的网上值 / 合并值落库前按刮削同一条路径翻译 (``AppRuntime.translate_value``, 只翻 ``llm.translate_fields`` 里的字段),
  翻译器不可用或没拿到译文记失败, 不落库;
- 字段落库是一个写事务 (``settle_nfo_review``): 确认仍待审 -> 写值 (用户锁着的字段不写; 其余绕过字段锁, 锁定状态不变) -> ``field_sources`` 只改该键 -> 记录状态;
- 身份审核存的比对完整 (``context`` 标记的项带上其余身份字段) 才直接重问, 否则 (老记录) 转重刮, 结果标 rescrape;
- 单元 (一部片的字段冲突 / 一条身份审核) 不超过 1 个同步执行, 更多放后台协程, 进度按条目计数, 可取消.
"""

import asyncio
import dataclasses
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any

import structlog

from ..aggregate.actor_merge import independent_count, live_official_lists
from ..aggregate.models import AggregatedMetadata
from ..aggregate.reconcile import (
    CONSISTENT_MIN_SITES,
    NFO_NEVER_FIELDS,
    RELEASE_GAP_REVIEW_NOTE,
    DifferenceAssessment,
    DifferenceReason,
    FieldComparison,
    FieldValue,
    OrderRule,
    Verdict,
    majority_site,
    release_gap_note,
    rule_by_order,
    snapshot_actor_names,
    split_sites_by_nfo,
    values_agree,
)
from ..aggregate.rescue import evidence_raw, is_rescue_snapshot, written_raw
from ..aggregate.stale import current_sources, vote_sources
from ..crawlers.models import FileDuration
from ..db.models import (
    LOCKED_FIELD_NOTE,
    RULE_REASON_PREFIX,
    IdentityReview,
    IdentityVerdict,
    NfoFieldReview,
    NfoReviewChoice,
    NfoReviewStatus,
    TaskGroupKind,
)
from ..enums import (
    Language,
    MetadataField,
    NfoRetryItemKind,
    NfoRetryOutcome,
    is_quota_failure_reason,
    swap_quota_failure_reason,
)
from ..llm.adjudicator import (
    AUTO_RULE_PREFIX,
    Adjudication,
    CheckedAdjudicator,
    Choice,
    ConflictAdjudicator,
    IdentityAdjudicator,
    IdentityQuestion,
    Ruling,
    edition_lines,
    failure_reason,
    same_number_lines,
)
from ..llm.protocol import Translator
from ..llm.rulings import ruling_scope
from ..parsing import ContentType
from ..parsing.generated_tags import NfoTagRules
from .actor_final import (
    adopted_in_list,
    clear_tidy_evidence,
    merge_tidy,
    record_adopted,
    record_adopted_male,
    record_online_only,
    record_screen_evidence,
    record_tidy_evidence,
)
from .actor_online import OnlineOnly, apply_online_only, online_only_decision
from .conflict_rules import (
    ActorTidy,
    LegacyActorScreen,
    RuleContext,
    adopted_extras,
    apply_conflict_rules,
    apply_fallback_rules,
    genders_from_raw,
    load_actor_identity,
    male_actor_names,
    pending_ruling,
    screen_legacy_actors,
    tidy_actor_decision,
)
from .genre_canon import DEFAULT_TAG_TARGET
from .identity import merge_identity_findings, site_part_of
from .legacy_nfo import (
    IDENTITY_QUESTION_FIELDS,
    NARROWED_NOTE_PREFIX,
    NFO_SOURCE,
    apply_import,
    chosen_value,
    clean_chosen_tags,
    import_untouched,
    judge_identity,
    metadata_update,
    site_evidence,
)
from .models import CacheKind, OrganizePayload, ScrapePart, ScrapePayload
from .untouched_context import build_untouched_context, user_locked

if TYPE_CHECKING:
    from ..db.models import MediaFile, Metadata
    from ..db.repository import Repository

logger = structlog.get_logger()

DEFAULT_CONCURRENCY = 4
"""后台同时在问的单元数上限; 裁决器自身还有限速与并发上限 (API 方式限速, Claude Code 方式限并发)."""


class AdjudicatorUnavailable(Exception):
    """大模型裁决未启用, 或缺少可用的密钥 / 命令."""


@dataclass(frozen=True)
class RetryItemResult:
    kind: NfoRetryItemKind
    id: int
    outcome: NfoRetryOutcome


@dataclass
class RetryProgress:
    """后台批量的累计进度, 按条目计数 (字段冲突与身份审核各算一条)."""

    total: int = 0
    done: int = 0
    decided: int = 0
    pending: int = 0
    rescrape: int = 0
    skipped: int = 0
    failed: int = 0
    organize_queued: int = 0
    running: bool = False


@dataclass(frozen=True)
class RetrySubmission:
    accepted_fields: int
    accepted_identities: int
    skipped_not_pending: int
    """给出了 id 但已不是待审 (人工处理过、已被重刮替换或不存在)."""
    skipped_in_flight: int
    """已在重试中, 不重复提交."""
    background: bool
    results: list[RetryItemResult]
    """同步执行时的逐条结果; 后台执行时为空, 进度见 ``ReviewRetryService.progress``."""
    rescrape_task_ids: list[int]
    organize_task_ids: list[int]


@dataclass
class _Sink:
    """一次提交里各单元产生的后继任务."""

    rescrape: list[int] = field(default_factory=list)
    organize: list[int] = field(default_factory=list)
    organized_media: set[int] = field(default_factory=set)
    group_id: int | None = None
    """本次提交的请求分组 (首次需要入队后继时才建, 没有后继不留空组)."""
    group_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    counted_organize: int = 0
    """已计入批量进度的整理任务数."""
    automatic: bool = False
    """True = 冷却结束后的自动重裁 (``cooldown_retry``): 决定不排整理 (整理只由用户本人发起); 仍请求失败时把旧的失败理由换成新的."""


class _RefreshedFailure:
    """``settle_identity_review`` 用的判定内容: 与待审行现状相同, 只换理由 (自动重裁仍失败时)."""

    def __init__(self, review: IdentityReview, reason: str) -> None:
        assert review.verdict is not None
        self.verdict = review.verdict
        self.confidence = review.confidence
        self.reason = reason
        self.file_duration = review.file_duration
        self.difference_reasons = list(review.difference_reasons)
        self.differences = list(review.differences)


@dataclass
class _Unit:
    kind: NfoRetryItemKind
    ids: list[int]
    run: Callable[[ConflictAdjudicator | None, list[RetryItemResult]], Awaitable[list[RetryItemResult]]]
    done: list[RetryItemResult] = field(default_factory=list)
    """已经落库 (或已有定论) 的条目; 取消时据此区分「已做完」与「没做」."""

    def results(self, outcome: NfoRetryOutcome) -> list[RetryItemResult]:
        return [RetryItemResult(self.kind, i, outcome) for i in self.ids]

    def unfinished(self, outcome: NfoRetryOutcome) -> list[RetryItemResult]:
        finished = {r.id for r in self.done}
        return [*self.done, *(RetryItemResult(self.kind, i, outcome) for i in self.ids if i not in finished)]


def release_gap_comparison(
    review: NfoFieldReview, file: FileDuration | None, online_runtime: int | None
) -> FieldComparison | None:
    """「只因旧 NFO 与网上日期相差一年以上才转人工」的发行日期待审行, 按现行规则 (``compare_release``) 重建成规则定值的比对:
    有文件片长与网上片长可比就不转人工 (说明见 ``release_gap_note``), 否则仍转人工. 不是这类行返回 ``None``."""
    if (
        review.field is not MetadataField.RELEASE
        or RELEASE_GAP_REVIEW_NOTE not in review.reason
        or review.nfo_value is None
        or review.online_value is None
    ):
        return None
    base = review.reason.removeprefix(RULE_REASON_PREFIX).split(";")[0].strip()
    note = release_gap_note(file, online_runtime)
    return FieldComparison(
        field=review.field,
        verdict=Verdict.RULED,
        nfo=review.nfo_value,
        online=review.online_value,
        evidence=site_evidence(review.evidence),
        decided=review.online_value,
        rule=f"{base}; {note}" if note else base,
        needs_review=note is None,
    )


def comparison_from_review(review: NfoFieldReview) -> FieldComparison:
    """用存下的两边取值与各站原值重建刮削时交给大模型的冲突比对."""
    return FieldComparison(
        field=review.field,
        verdict=Verdict.CONFLICT,
        nfo=review.nfo_value,
        online=review.online_value,
        evidence=site_evidence(review.evidence),
    )


_NOT_RETRYABLE_REASONS = frozenset({DifferenceReason.SOURCE_CONFLICT, DifferenceReason.NARROWED})
"""不是「旧 NFO 与网上差别」本身的原因: 重建身份问题时滤掉."""

NARROWED_HELD_NOTE = "已按与 NFO 一致的站点重新聚合过, 仍无法确认, 不再自动重刮, 留待人工确认"
NARROW_REQUESTED_NOTE = "已提交按与 NFO 一致的站点重刮"
NARROW_UNFINISHED_HELD_NOTE = (
    "已提交过按与 NFO 一致的站点重刮, 但没见重新聚合完成 (重刮失败或未重做), 不再自动重刮, 留待人工确认"
)


def _narrowed_reason(model_reason: str, previous: str) -> str:
    """带 NARROWED 的身份待审重判后的理由: 保留上次「已改用… 丢弃…」那一行, 并按是否真的重新聚合过写明为何不再重刮."""
    carried = [line for line in previous.splitlines() if line.startswith(NARROWED_NOTE_PREFIX)]
    done = bool(carried) or NARROWED_HELD_NOTE in previous
    note = NARROWED_HELD_NOTE if done else NARROW_UNFINISHED_HELD_NOTE
    return "\n".join(part for part in (model_reason, *carried, note) if part)


def identity_inputs(review: IdentityReview) -> tuple[DifferenceAssessment, list[FieldComparison]] | None:
    """从身份审核存下的比对重建判定输入; 没有完整比对 (老记录) 或没有差别规则时返回 None.

    完整 = 身份问题涉及的六个字段都在里面: 新记录把没进差异摘要的字段带 ``context`` 标记一并存下.
    """
    try:
        # 站级存疑的部分 (带 site 的行与 source_conflict 原因) 不是大模型能重判的问题: 滤掉, 按旧 NFO 部分重建.
        reasons = tuple(DifferenceReason(r) for r in review.difference_reasons if r not in _NOT_RETRYABLE_REASONS)
        comparisons = [
            FieldComparison(
                field=MetadataField(item["field"]),
                verdict=Verdict.AGREE if item.get("context") else Verdict.CONFLICT,
                nfo=item.get("nfo"),
                online=item.get("online"),
            )
            for item in review.differences
            if "site" not in item
        ]
    except ValueError, KeyError, TypeError:
        return None
    if not reasons or not set(IDENTITY_QUESTION_FIELDS) <= {c.field for c in comparisons}:
        return None
    return DifferenceAssessment(reasons=reasons), comparisons


async def _nfo_consistent_sites(repo: Repository, raw: Mapping[str, Any], file_duration: float | None) -> bool:
    """条目的站点快照里, 是否有至少 ``CONSISTENT_MIN_SITES`` 个站点与旧 NFO 快照一致且另有不一致的站点."""
    raw = vote_sources(raw)  # 带 _stale 的旧快照不计票; 被身份核对排除 / 定不下的站照常计票
    nfo = raw.get(NFO_SOURCE)
    if not isinstance(nfo, dict):
        return False
    # 兜底来源 (第三段) 不计票: 否则它们能凑够「几个站与 NFO 一致」而触发窄化重刮.
    online = {
        key: value
        for key, value in raw.items()
        if key != NFO_SOURCE and isinstance(value, dict) and not is_rescue_snapshot(key, value)
    }
    names = snapshot_actor_names(nfo).union(*(snapshot_actor_names(v) for v in online.values()))
    ids = await repo.actor_ids_by_name(names)
    consistent, others = split_sites_by_nfo(nfo, online, actor_ids=ids, file_duration=file_duration)
    return independent_count(consistent) >= CONSISTENT_MIN_SITES and bool(others)


def _online_source(review: NfoFieldReview, raw: Mapping[str, Any], order: OrderRule | None = None) -> str | None:
    """选网上值时记的来源站点: 原值与网上值相同的站点里排位最靠前的 (没有来源顺序时取证据里第一个);
    没有证据时取提供过数据的第一个站点."""
    evidence = site_evidence(review.evidence)
    same = [site for site, value in evidence.items() if value == review.online_value]
    if same:
        return min(same, key=order.online_rank) if order is not None else same[0]
    for site in evidence:
        return site
    return next((site for site in raw if site != NFO_SOURCE), None)


@dataclass
class RulePass:
    """``plan_rule_pass`` 的结果: 旧 NFO 字段冲突在「问大模型之前」的全部判定 (不写库)."""

    meta: Metadata
    raw: Mapping[str, Any]
    order: OrderRule | None
    ctx: RuleContext
    usable: list[NfoFieldReview]
    """真要判的行 (去掉了缺值的、用户锁着的、值已被用户改过的)."""
    unusable: list[NfoFieldReview]
    user_held: list[NfoFieldReview]
    touched: list[NfoFieldReview]
    comparisons: list[FieldComparison]
    rule_rulings: dict[MetadataField, Ruling]
    asked: list[FieldComparison]
    """规则定不下、要问大模型的字段."""
    ruled_fields: set[MetadataField]
    screens: dict[MetadataField, LegacyActorScreen]
    male_removed: dict[MetadataField, list[str]]
    adopted: Any
    written_lists: dict[str, list[str]]
    official_lists: Any
    online_only: dict[MetadataField, OnlineOnly] = field(default_factory=dict)
    """(fork) 演员按网上名单定的字段 (``actor_online.online_only_decision``)."""


async def _file_duration(repo: Repository, meta: Metadata, percent: float, minutes: float) -> FileDuration | None:
    """这部片文件的实际总时长 (一份副本多段相加) 与片长核对容差; 没有文件或时长读不出来返回 ``None``."""
    assert meta.id is not None
    for media in await repo.get_media_by_metadata_id(meta.id):
        if media.id is None:
            continue
        seconds = await repo.copy_duration(media.id)
        if seconds:
            return FileDuration(seconds, percent, minutes)
    return None


async def plan_rule_pass(  # (fork) 自 ``ReviewRetryService._retry_fields`` 抽出, 重试与重审共用
    repo: Repository,
    meta: Metadata,
    reviews: Sequence[NfoFieldReview],
    *,
    order: OrderRule | None,
    tag_rules: Sequence[NfoTagRules],
    tag_target: Language,
    translator: Translator | None,
    duration_percent: float = 10.0,
    duration_minutes: float = 5.0,
) -> RulePass:
    """规则层判定 (不写库、不问大模型): 过滤用户锁着 / 改过的字段, 按来源顺序、别名归一、旧 NFO 演员筛选与冲突规则定值.

    ``reviews`` 是同一部片的待审字段行 (调用方已保证 ``meta`` 存在). 返回里 ``asked`` 非空表示还有字段要问大模型.
    """
    assert meta.id is not None
    metadata_id = meta.id
    # (fork) 系列不取旧 NFO (``NFO_NEVER_FIELDS``): 这类待审行不再按旧 NFO 的值重定, 当作值不全留着
    usable = [
        r for r in reviews if r.nfo_value is not None and r.online_value is not None and r.field not in NFO_NEVER_FIELDS
    ]
    unusable = [r for r in reviews if r not in usable]
    # 用户锁着的字段 (界面设锁 / 手改 / 人工判定; 不论在不在 order_fields 里): 不改值也不解锁, 留待人工.
    all_rows, _ = await repo.list_nfo_reviews(metadata_id=metadata_id, limit=1000)
    mine = user_locked(meta, [row.review for row in all_rows])
    user_held = [r for r in usable if str(r.field) in mine]
    usable = [r for r in usable if str(r.field) not in mine]
    # 兜底站没被采用的字段不当证据 (借性别也一样).
    raw: Mapping[str, Any] = evidence_raw(
        current_sources(meta.raw), meta.field_sources or {}, final_actors=meta.actors or []
    )
    touched: list[NfoFieldReview] = []
    # 与刮削同口径: order_fields 里的字段按该片类型当前来源顺序定值 (规则行), 不再问大模型.
    if order is not None and usable:
        # 值或来源已不是导入写下的样子 (用户手改过): 不按规则重定也不解锁, 留待人工.
        uctx = await build_untouched_context(repo, meta, usable, tag_rules, tag_target, translator)
        touched = [r for r in usable if r.field in order.fields and not import_untouched(meta, r, uctx)]
        touched_ids = {id(r) for r in touched}
        usable = [r for r in usable if id(r) not in touched_ids]
    ctx = RuleContext(
        repo.actor_ids_by_name,
        repo.get_actor_genders,
        genders_from_raw(raw),
        actor_identity=partial(load_actor_identity, repo),
        actor_key_ids=repo.actor_ids_by_match_key,
        actor_males=repo.actor_male_names,
        actor_links=repo.actor_strong_links,
    )
    plan = RulePass(
        meta=meta,
        raw=raw,
        order=order,
        ctx=ctx,
        usable=usable,
        unusable=unusable,
        user_held=user_held,
        touched=touched,
        comparisons=[],
        rule_rulings={},
        asked=[],
        ruled_fields=set(),
        screens={},
        male_removed={},
        adopted=None,
        written_lists={},
        official_lists=None,
    )
    if not usable:
        return plan
    gap_file = (
        await _file_duration(repo, meta, duration_percent, duration_minutes)
        if any(RELEASE_GAP_REVIEW_NOTE in r.reason and r.field is MetadataField.RELEASE for r in usable)
        else None
    )
    comparisons = [
        gap
        if (gap := release_gap_comparison(r, gap_file, meta.runtime)) is not None
        else rule_by_order(comparison_from_review(r), order, _online_source(r, raw, order))
        if order is not None and r.field in order.fields
        else comparison_from_review(r)
        for r in usable
    ]
    plan.ruled_fields = {c.field for c in comparisons if c.verdict is Verdict.RULED}
    # 与刮削同一套: 规则 1 (演员别名归一后相同) 先定, 余下的问大模型, 大模型没定下的演员再套兜底规则.
    written = written_raw(current_sources(meta.raw))
    plan.written_lists = {
        key: [a.get("name", "") if isinstance(a, dict) else str(a) for a in snap.get("actors") or []]
        for key, snap in written.items()
    }
    plan.official_lists = live_official_lists(written)
    # 用户在共演待审里采纳过的人: 筛选不转待审 / 不去掉, 收口不去重, 取值之后补进名单 (与刮削同一套).
    plan.adopted = await repo.approved_costar_names(metadata_id)
    # 旧 NFO 独有的演员先筛 (与刮削同一套, Q178): 判定行存的是完整名单, 比对用筛过的.
    screened: dict[MetadataField, Ruling] = {}
    for i, (r, comparison) in enumerate(zip(usable, comparisons, strict=True)):
        if r.field is not MetadataField.ACTORS or comparison.verdict is not Verdict.CONFLICT:
            continue
        if not (isinstance(r.nfo_value, list) and isinstance(r.online_value, list)):
            continue
        site_lists = {
            key: [a.get("name", "") if isinstance(a, dict) else str(a) for a in snap.get("actors") or []]
            for key, snap in raw.items()
            if key != NFO_SOURCE and isinstance(snap, dict)
        }
        # 只收女演员: 有男性证据的先去掉 (判定行存的仍是完整名单).
        males = await male_actor_names(r.nfo_value, ctx)
        nfo_names = [n for n in r.nfo_value if n not in males]
        plan.male_removed[r.field] = males
        if males:
            comparison = dataclasses.replace(comparison, nfo=nfo_names)
            comparisons[i] = comparison
            if values_agree(MetadataField.ACTORS, nfo_names, r.online_value):
                screened[r.field] = Ruling(
                    choice=Choice.ONLINE,
                    confidence=1.0,
                    rule=True,
                    reason=f"{AUTO_RULE_PREFIX} 旧 NFO 的男演员 {'、'.join(males)} 不收",
                )
                continue
        screen = await screen_legacy_actors(
            nfo_names,
            r.online_value,
            site_lists,
            ctx,
            written_lists=plan.written_lists,
            adopted=plan.adopted,
            official_lists=plan.official_lists,
        )
        if males:
            screen = dataclasses.replace(screen, original=list(r.nfo_value))
        plan.screens[r.field] = screen
        # (fork) 演员只看网上来源: 网上有名单就按网上定 (与刮削同一个函数), 旧 NFO 独有的人已由筛选去掉并留记录.
        decision = await online_only_decision(
            comparison,
            ctx,
            site_lists,
            written_lists=plan.written_lists,
            dropped=list(screen.unsupported) if screen.dropped else (),
            snapshots=written,
        )
        if decision is not None:
            comparisons[i] = apply_online_only(
                dataclasses.replace(comparison, nfo=screen.kept) if screen.dropped else comparison, decision
            )
            screened[r.field] = decision.ruling
            plan.online_only[r.field] = decision
            continue
        if screen.pending:
            screened[r.field] = pending_ruling(screen)
        elif screen.dropped:
            comparisons[i] = dataclasses.replace(comparison, nfo=screen.kept)
            if screen.covered or values_agree(MetadataField.ACTORS, screen.kept, r.online_value):
                screened[r.field] = Ruling(
                    choice=Choice.ONLINE, confidence=1.0, rule=True, reason=f"{AUTO_RULE_PREFIX} {screen.reason}"
                )
    rule_rulings, asked = await apply_conflict_rules(
        [c for c in comparisons if c.verdict is Verdict.CONFLICT and c.field not in screened], ctx
    )
    plan.rule_rulings = {**rule_rulings, **screened}
    plan.asked = list(asked)
    plan.comparisons = comparisons
    return plan


@dataclass
class RuleOutcome:
    """``finish_rule_pass`` 的结果: 规则与大模型答复合起来的最终判定 (仍不写库)."""

    reviews: list[NfoFieldReview]
    comparisons: list[FieldComparison]
    decided: list[Any]
    """与 ``reviews`` 一一对应的 ``apply_import`` 结果行."""
    failed: list[NfoFieldReview]
    tidies: dict[MetadataField, ActorTidy]
    screens: dict[MetadataField, LegacyActorScreen]


async def finish_rule_pass(  # (fork)
    plan: RulePass,
    asked_rulings: Mapping[MetadataField, Ruling],
    *,
    min_confidence: float,
) -> RuleOutcome:
    """把规则层结果与 (可能为空的) 大模型答复合成最终判定: 兜底规则 -> 演员名单收口 -> ``apply_import``. 不写库,
    疑似重复的旧 NFO 演员只留在 ``tidies[...].suspects`` / 裁决证据里 (旧 NFO 不是可靠来源, 不记共演待审)."""
    ctx, raw = plan.ctx, plan.raw
    usable, comparisons = list(plan.usable), list(plan.comparisons)
    screens = dict(plan.screens)
    rulings = {
        **plan.rule_rulings,
        **await apply_fallback_rules(plan.asked, dict(asked_rulings), ctx, min_confidence=min_confidence),
    }
    # 最终名单收口 (与刮削同一套): 女演员、同一人去重、并进来的人过「写过」筛选; 用户采纳过的共演直接并进名单.
    tidies: dict[MetadataField, ActorTidy] = {}
    for i, comparison in enumerate(comparisons):
        if comparison.field is not MetadataField.ACTORS or comparison.verdict is not Verdict.CONFLICT:
            continue
        tidy = await tidy_actor_decision(
            comparison,
            rulings.get(MetadataField.ACTORS),
            ctx,
            {
                key: [a.get("name", "") if isinstance(a, dict) else str(a) for a in snap.get("actors") or []]
                for key, snap in raw.items()
                if key != NFO_SOURCE and isinstance(snap, dict)
            },
            min_confidence=min_confidence,
            written_lists=plan.written_lists,
            adopted=plan.adopted,
            official_lists=plan.official_lists,
        )
        if tidy.ruling is not None:
            rulings[MetadataField.ACTORS] = tidy.ruling
        if tidy.screen is not None and not (screens.get(comparison.field) or LegacyActorScreen([])).unsupported:
            screens[comparison.field] = tidy.screen
        tidies[comparison.field] = tidy
        if tidy.removed and isinstance(comparison.nfo, list):
            comparisons[i] = dataclasses.replace(comparison, nfo=[n for n in comparison.nfo if n not in tidy.removed])
    # 失败组 (请求失败 / 答复无法解析) 的字段不动记录, 计入失败.
    failed_fields = {f for f, r in rulings.items() if r.failed}
    failed = [r for r in usable if r.field in failed_fields]
    keep = [i for i, r in enumerate(usable) if r.field not in failed_fields]
    usable = [usable[i] for i in keep]
    comparisons = [comparisons[i] for i in keep]
    # 与刮削同一套规则: apply_import 按把握度门槛定状态与选择, 值再按选择取.
    outcome = apply_import(
        AggregatedMetadata(number=plan.meta.number), comparisons, rulings, min_confidence=min_confidence
    )
    return RuleOutcome(
        reviews=usable,
        comparisons=comparisons,
        decided=list(outcome.reviews),
        failed=failed,
        tidies=tidies,
        screens=screens,
    )


class ReviewRetryService:
    def __init__(
        self,
        repo: Repository,
        get_adjudicator: Callable[[], ConflictAdjudicator | None],
        get_min_confidence: Callable[[], float],
        translate: Callable[[MetadataField, FieldValue, str], Awaitable[tuple[FieldValue, bool]]] | None = None,
        *,
        get_tag_rules: Callable[[], Sequence[NfoTagRules]] = lambda: (),
        get_order_rule: Callable[[ContentType], OrderRule | None] = lambda content_type: None,
        get_tag_target: Callable[[], Language] = lambda: DEFAULT_TAG_TARGET,
        get_translator: Callable[[], Translator | None] = lambda: None,
        concurrency: int = DEFAULT_CONCURRENCY,
    ) -> None:
        self._repo = repo
        self._translate = translate
        self._get_tag_rules = get_tag_rules
        self._get_order_rule = get_order_rule
        self._get_tag_target = get_tag_target
        self._get_translator = get_translator
        self._get_adjudicator = get_adjudicator
        self._get_min_confidence = get_min_confidence
        self._semaphore = asyncio.Semaphore(concurrency)
        self._busy_fields: set[int] = set()
        self._busy_identities: set[int] = set()
        self._tasks: set[asyncio.Task[None]] = set()
        self._progress = RetryProgress()
        self._stopped = False
        """批量进行中发现裁决器不可用后置位, 剩余单元不再发请求."""

    @property
    def progress(self) -> RetryProgress:
        self._progress.running = bool(self._tasks)
        return self._progress

    @property
    def busy_field_ids(self) -> list[int]:
        return sorted(self._busy_fields)

    @property
    def busy_identity_ids(self) -> list[int]:
        return sorted(self._busy_identities)

    async def wait_idle(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def cancel(self) -> None:
        """停止后台批量: 已完成的保留, 没做完的不再继续 (其条目记为跳过)."""
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def aclose(self) -> None:
        await self.cancel()

    async def submit(
        self,
        *,
        field_review_ids: Collection[int] = (),
        identity_review_ids: Collection[int] = (),
        all_pending: bool = False,
        kind: NfoRetryItemKind | None = None,
        automatic: bool = False,
    ) -> RetrySubmission:
        """挑出仍待审且不在重试中的条目并执行; 单元不超过 1 个时同步执行, 否则放后台."""
        want_fields = set(field_review_ids)
        want_identities = set(identity_review_ids)
        fields: list[NfoFieldReview] = []
        identities: list[IdentityReview] = []
        if all_pending:
            # kind 限定只取其中一类 (审核页两个标签各自的「重试全部待审」).
            if kind is not NfoRetryItemKind.IDENTITY:
                fields = await self._repo.list_pending_nfo_reviews()
            if kind is not NfoRetryItemKind.FIELD:
                identities = await self._repo.list_pending_identity_reviews()
            not_pending = 0
        else:
            if want_fields:
                fields = await self._repo.list_pending_nfo_reviews(want_fields)
            if want_identities:
                identities = await self._repo.list_pending_identity_reviews(want_identities)
            not_pending = len(want_fields) - len(fields) + len(want_identities) - len(identities)

        # 没有裁决器时只能重试全部由来源顺序定值的字段冲突; 要问模型的条目 (含身份审核) 照旧报不可用.
        if self._get_adjudicator() is None and (identities or await self._needs_model(fields)):
            raise AdjudicatorUnavailable("大模型裁决未启用或不可用")

        # 认领与排重之间不跨 await, 并发提交同一条目只会有一方认领到.
        in_flight = 0
        claimed_fields: list[NfoFieldReview] = []
        for review in fields:
            assert review.id is not None
            if review.id in self._busy_fields:
                in_flight += 1
            else:
                self._busy_fields.add(review.id)
                claimed_fields.append(review)
        claimed_identities: list[IdentityReview] = []
        for ireview in identities:
            assert ireview.id is not None
            if ireview.id in self._busy_identities:
                in_flight += 1
            else:
                self._busy_identities.add(ireview.id)
                claimed_identities.append(ireview)

        by_metadata: dict[int, list[NfoFieldReview]] = {}
        for review in claimed_fields:
            by_metadata.setdefault(review.metadata_id, []).append(review)

        sink = _Sink(automatic=automatic)
        units: list[_Unit] = [self._field_unit(metadata_id, group, sink) for metadata_id, group in by_metadata.items()]
        units.extend(self._identity_unit(ireview, sink) for ireview in claimed_identities)

        def submission(*, background: bool, results: list[RetryItemResult]) -> RetrySubmission:
            return RetrySubmission(
                accepted_fields=len(claimed_fields),
                accepted_identities=len(claimed_identities),
                skipped_not_pending=not_pending,
                skipped_in_flight=in_flight,
                background=background,
                results=results,
                rescrape_task_ids=sink.rescrape,
                organize_task_ids=sink.organize,
            )

        if len(units) <= 1:
            results: list[RetryItemResult] = []
            for unit in units:
                results.extend(await self._execute(unit, sink, limited=False))
            return submission(background=False, results=results)

        if not self._tasks:
            self._progress = RetryProgress()
            self._stopped = False
        self._progress.total += sum(len(unit.ids) for unit in units)
        # 还没开始执行的单元: 批量在它们开始前就被取消时, 协程不会运行, finally 释放不了忙碌标记.
        unstarted = {id(unit): unit for unit in units}
        task = asyncio.create_task(self._run_batch(units, sink, unstarted))
        self._tasks.add(task)
        # 先结算没开始的单元, 再移出任务集合: cancel() / 状态查询看到的总是结算后的进度.
        task.add_done_callback(lambda _: self._settle_unstarted(unstarted))
        task.add_done_callback(self._tasks.discard)
        return submission(background=True, results=[])

    async def _needs_model(self, reviews: Sequence[NfoFieldReview]) -> bool:
        """这些待审字段里有没有要问模型的 (不在该片类型 ``order_fields`` 里的)."""
        orders: dict[int, OrderRule | None] = {}
        for review in reviews:
            if review.metadata_id not in orders:
                meta = await self._repo.get_metadata(review.metadata_id)
                orders[review.metadata_id] = self._get_order_rule(meta.content_type) if meta is not None else None
            order = orders[review.metadata_id]
            if order is None or review.field not in order.fields:
                return True
        return False

    async def _run_batch(self, units: Sequence[_Unit], sink: _Sink, unstarted: dict[int, _Unit]) -> None:
        # return_exceptions=True: 批量被取消时 gather 要等所有单元都收尾. 缺省 (False) 下第一个被取消的单元一结束,
        # gather 就立刻抛出 CancelledError, 批量任务随之结束 (running=False), 其余单元的 finally 还没跑,
        # 忙碌标记会短暂残留 (Q96 复发). 单元的异常已在 _execute / _run_unit 里转成结果, 不会丢.
        await asyncio.gather(
            *(self._execute(unit, sink, limited=True, unstarted=unstarted) for unit in units),
            return_exceptions=True,
        )

    def _settle_unstarted(self, unstarted: dict[int, _Unit]) -> None:
        """批量结束时仍没开始的单元 (开始前就被取消): 释放忙碌标记, 条目记为跳过."""
        for unit in unstarted.values():
            self._release(unit)
            self._account(unit, unit.results(NfoRetryOutcome.SKIPPED))
        unstarted.clear()

    def _release(self, unit: _Unit) -> None:
        busy = self._busy_fields if unit.kind is NfoRetryItemKind.FIELD else self._busy_identities
        busy.difference_update(unit.ids)

    def _account(self, unit: _Unit, results: Sequence[RetryItemResult]) -> None:
        p = self._progress
        for item in results:
            match item.outcome:
                case NfoRetryOutcome.DECIDED:
                    p.decided += 1
                case NfoRetryOutcome.PENDING:
                    p.pending += 1
                case NfoRetryOutcome.RESCRAPE:
                    p.rescrape += 1
                case NfoRetryOutcome.SKIPPED:
                    p.skipped += 1
                case NfoRetryOutcome.FAILED:
                    p.failed += 1
        p.done += len(unit.ids)

    async def _execute(
        self, unit: _Unit, sink: _Sink, *, limited: bool, unstarted: dict[int, _Unit] | None = None
    ) -> list[RetryItemResult]:
        """执行一个单元: 开始前重新取裁决器 (配置变更后可能已不可用), 异常转成失败结果, 总是释放忙碌标记."""
        if unstarted is not None:
            unstarted.pop(id(unit), None)
        results = unit.results(NfoRetryOutcome.SKIPPED)
        try:
            if limited:
                async with self._semaphore:
                    results = await self._run_unit(unit)
            else:
                results = await self._run_unit(unit)
        except asyncio.CancelledError:
            if limited:
                # 取消时已落库的条目照实计入, 没做的才算跳过.
                self._account(unit, unit.unfinished(NfoRetryOutcome.SKIPPED))
                self._count_organize(sink)
            raise
        finally:
            self._release(unit)
        if limited:
            self._account(unit, results)
            self._count_organize(sink)
        return results

    def _count_organize(self, sink: _Sink) -> None:
        self._progress.organize_queued += len(sink.organize) - sink.counted_organize
        sink.counted_organize = len(sink.organize)

    async def _run_unit(self, unit: _Unit) -> list[RetryItemResult]:
        if self._stopped:
            return unit.results(NfoRetryOutcome.SKIPPED)
        adjudicator = self._get_adjudicator()
        if adjudicator is None and unit.kind is not NfoRetryItemKind.FIELD:
            self._stopped = True
            logger.warning("review retry stopped: adjudicator unavailable")
            return unit.results(NfoRetryOutcome.SKIPPED)
        try:
            return await unit.run(adjudicator, unit.done)
        except Exception:
            logger.exception("review retry unit failed", kind=str(unit.kind), ids=unit.ids)
            return unit.results(NfoRetryOutcome.FAILED)

    def _field_unit(self, metadata_id: int, reviews: list[NfoFieldReview], sink: _Sink) -> _Unit:
        ids = [r.id for r in reviews if r.id is not None]

        async def run(adjudicator: ConflictAdjudicator | None, done: list[RetryItemResult]) -> list[RetryItemResult]:
            # 手动重试是要模型再判一次: 不复用留存的答复, 新答复追加留存 (旧的保留, 标为被取代).
            with ruling_scope(metadata_id=metadata_id, force=True):
                return await self._retry_fields(adjudicator, metadata_id, reviews, sink, done)

        return _Unit(NfoRetryItemKind.FIELD, ids, run)

    def _identity_unit(self, review: IdentityReview, sink: _Sink) -> _Unit:
        assert review.id is not None
        review_id = review.id

        async def run(adjudicator: ConflictAdjudicator | None, done: list[RetryItemResult]) -> list[RetryItemResult]:
            if adjudicator is None:
                return [RetryItemResult(NfoRetryItemKind.IDENTITY, review_id, NfoRetryOutcome.SKIPPED)]
            with ruling_scope(media_file_id=review.media_file_id, metadata_id=review.metadata_id, force=True):
                return [await self._retry_identity(adjudicator, review, sink, done)]

        return _Unit(NfoRetryItemKind.IDENTITY, [review.id], run)

    async def _retry_fields(
        self,
        adjudicator: ConflictAdjudicator | None,
        metadata_id: int,
        reviews: list[NfoFieldReview],
        sink: _Sink,
        results: list[RetryItemResult],
    ) -> list[RetryItemResult]:
        def items(rows: Sequence[NfoFieldReview], outcome: NfoRetryOutcome) -> list[RetryItemResult]:
            return [RetryItemResult(NfoRetryItemKind.FIELD, r.id, outcome) for r in rows if r.id is not None]

        meta = await self._repo.get_metadata(metadata_id)
        if meta is None or not any(r.nfo_value is not None and r.online_value is not None for r in reviews):
            return items(reviews, NfoRetryOutcome.SKIPPED)
        # 规则层判定 (不写库) 抽在 ``plan_rule_pass`` / ``finish_rule_pass``, 重试与「重审」共用.
        plan = await plan_rule_pass(
            self._repo,
            meta,
            reviews,
            order=self._get_order_rule(meta.content_type),
            tag_rules=self._get_tag_rules(),
            tag_target=self._get_tag_target(),
            translator=self._get_translator(),
        )
        results.extend(items(plan.unusable, NfoRetryOutcome.SKIPPED))
        for r in [*plan.user_held, *plan.touched]:
            # 用户锁着 / 值已被改过的字段: 不改值也不解锁, 只记理由留待人工.
            assert r.id is not None
            await self._repo.settle_nfo_review(
                r.id,
                metadata_id=metadata_id,
                status=r.status,
                choice=r.choice,
                confidence=r.confidence,
                reason=LOCKED_FIELD_NOTE,
            )
        results.extend(items([*plan.user_held, *plan.touched], NfoRetryOutcome.SKIPPED))
        usable = plan.usable
        if not usable:
            return results
        raw, order, adopted, male_removed, ruled_fields = (
            plan.raw,
            plan.order,
            plan.adopted,
            plan.male_removed,
            plan.ruled_fields,
        )
        asked_rulings: dict[MetadataField, Ruling] | None = {}
        if plan.asked:
            if adjudicator is None:
                results.extend(items(usable, NfoRetryOutcome.SKIPPED))
                return results
            if isinstance(adjudicator, CheckedAdjudicator):
                asked_rulings = await adjudicator.try_adjudicate(meta.number, plan.asked)
            else:
                asked_rulings = await adjudicator.adjudicate(meta.number, plan.asked)
        if asked_rulings is None:
            # 请求失败不是「没把握」: 不动记录 (自动重裁例外: 旧理由是额度失败的, 换成这次的失败原因).
            if sink.automatic:
                for r in usable:
                    if r.id is not None and is_quota_failure_reason(r.reason):
                        await self._repo.settle_nfo_review(
                            r.id,
                            metadata_id=metadata_id,
                            status=r.status,
                            choice=r.choice,
                            confidence=r.confidence,
                            reason=swap_quota_failure_reason(r.reason, failure_reason()),
                        )
            results.extend(items(usable, NfoRetryOutcome.FAILED))
            return results
        done = await finish_rule_pass(plan, asked_rulings, min_confidence=self._get_min_confidence())
        screens, tidies = done.screens, done.tidies
        # (fork) 疑似同一人的旧 NFO 演员不再记共演待审 (旧 NFO 不是可靠来源, 用户 12-16 定)
        results.extend(items(done.failed, NfoRetryOutcome.FAILED))
        usable, comparisons = done.reviews, done.comparisons
        genders = genders_from_raw(raw)
        changed_value = False
        for review, comparison, new in zip(usable, comparisons, done.decided, strict=True):
            assert review.id is not None
            updates = None
            source = None
            final_actors: list[str] = []
            value_changes = new.status is NfoReviewStatus.LLM and new.choice not in (None, NfoReviewChoice.NFO)
            if value_changes:
                assert new.choice is not None
                assert review.nfo_value is not None and review.online_value is not None
                nfo_side = comparison.nfo if comparison.nfo is not None else review.nfo_value
                online_side = (
                    comparison.online
                    if review.field is MetadataField.ACTORS and isinstance(comparison.online, list)
                    else review.online_value
                )
                value: FieldValue = chosen_value(new.choice, nfo_side, online_side, comparison.majority)
                value = clean_chosen_tags(review.field, value, self._get_tag_rules(), meta.number)
                if (
                    review.field is MetadataField.ACTORS
                    and isinstance(value, list)
                    and isinstance(review.nfo_value, list)
                ):
                    # 用户采纳过的人在任何裁决下都进名单 (与刮削同一个函数).
                    added, _ = adopted_extras(adopted, review.nfo_value, male_removed.get(review.field, []), value)
                    value = [*value, *added]
                    final_actors = [str(n) for n in value]
                if self._translate is not None:
                    # 刮削路径在写库前翻译; 重试写的是存下的原文, 同样要翻. 没翻成不落库.
                    value, translation_failed = await self._translate(review.field, value, meta.number)
                    if translation_failed:
                        results.append(RetryItemResult(NfoRetryItemKind.FIELD, review.id, NfoRetryOutcome.FAILED))
                        continue
                updates = metadata_update(review.field, value)
                if new.choice is NfoReviewChoice.UNION:
                    site: str | None = NFO_SOURCE
                elif new.choice is NfoReviewChoice.CUSTOM:
                    site = majority_site(site_evidence(review.evidence), value) or _online_source(review, raw, order)
                else:
                    site = _online_source(review, raw, order)
                source = (str(review.field), site)
            evidence = None
            if review.field is MetadataField.ACTORS and review.field in screens | tidies:
                # 与刮削写同一套留痕 (同一个函数): 筛选 / 收口去掉或疑似的人、写过情况与理由.
                new.evidence = clear_tidy_evidence(dict(review.evidence))
                new.nfo_value = list(review.nfo_value) if isinstance(review.nfo_value, list) else new.nfo_value
                if (screen := screens.get(review.field)) is not None:
                    record_screen_evidence(new, screen)
                record_online_only(new, plan.online_only.get(review.field))
                tidy_ = merge_tidy(tidies.get(review.field, ActorTidy()), male_removed.get(review.field, []))
                if tidy_.removed and isinstance(review.nfo_value, list):
                    record_tidy_evidence(new, tidy_, review.nfo_value)
                if isinstance(review.nfo_value, list) and isinstance(review.online_value, list):
                    blocked = adopted_extras(
                        adopted, review.nfo_value, male_removed.get(review.field, []), review.online_value
                    )[1]
                    record_adopted_male(new, blocked)
                if isinstance(review.nfo_value, list) and isinstance(review.online_value, list):
                    kept = adopted_in_list(
                        adopted, review.nfo_value, male_removed.get(review.field, []), review.online_value, final_actors
                    )
                    record_adopted(new, None, kept)
                evidence = new.evidence
            settled = await self._repo.settle_nfo_review(
                review.id,
                metadata_id=metadata_id,
                status=new.status,
                choice=new.choice,
                confidence=new.confidence,
                reason=new.reason,
                updates=updates,
                source=source,
                actor_genders=genders,
                unlock=review.field in ruled_fields,
                evidence=evidence,
            )
            if settled is None:
                results.append(RetryItemResult(NfoRetryItemKind.FIELD, review.id, NfoRetryOutcome.SKIPPED))
                continue
            changed_value = changed_value or value_changes
            kind = NfoRetryOutcome.DECIDED if new.status is NfoReviewStatus.LLM else NfoRetryOutcome.PENDING
            results.append(RetryItemResult(NfoRetryItemKind.FIELD, review.id, kind))
        if changed_value:
            await self._enqueue_organize(await self._repo.get_media_by_metadata_id(metadata_id), sink)
        logger.info(
            "nfo review retry fields",
            metadata_id=metadata_id,
            asked=len(usable),
            decided=sum(1 for r in results if r.outcome is NfoRetryOutcome.DECIDED),
        )
        return results

    async def _retry_identity(
        self, adjudicator: ConflictAdjudicator, review: IdentityReview, sink: _Sink, done: list[RetryItemResult]
    ) -> RetryItemResult:
        assert review.id is not None
        review_id = review.id

        def result(outcome: NfoRetryOutcome) -> RetryItemResult:
            return RetryItemResult(NfoRetryItemKind.IDENTITY, review_id, outcome)

        meta = await self._repo.get_metadata(review.metadata_id)
        media = await self._repo.get_media_file(review.media_file_id)
        if meta is None or media is None or media.id is None:
            return result(NfoRetryOutcome.SKIPPED)
        inputs = identity_inputs(review)
        if inputs is None or not isinstance(adjudicator, IdentityAdjudicator):
            task_id = await self._submit_rescrape(meta.number, meta.content_type, media.id, sink)
            if task_id is not None:
                sink.rescrape.append(task_id)
            return result(NfoRetryOutcome.RESCRAPE)
        assessment, comparisons = inputs
        question = IdentityQuestion(
            file_duration_minutes=review.file_duration / 60 if review.file_duration is not None else None,
            comparisons=comparisons,
            editions=edition_lines(meta.raw),
            same_number=same_number_lines(review.differences),
        )
        answer: Adjudication | None
        if isinstance(adjudicator, CheckedAdjudicator):
            answer = await adjudicator.try_adjudicate_identity(meta.number, [], question)
        else:
            answer = await adjudicator.adjudicate_identity(meta.number, [], question)
        if answer is None:
            if sink.automatic and is_quota_failure_reason(review.reason):
                # 自动重裁仍请求失败: 旧的额度理由换成这次的失败原因 (快照校验照旧; 其余内容不动).
                await self._repo.settle_identity_review(
                    review_id,
                    snapshot_updated_at=review.updated_at,
                    snapshot_metadata_id=review.metadata_id,
                    finding=_RefreshedFailure(review, swap_quota_failure_reason(review.reason, failure_reason())),
                )
            return result(NfoRetryOutcome.FAILED)
        nfo_finding = judge_identity(
            assessment,
            comparisons,
            answer.identity,
            file_duration=review.file_duration,
            min_confidence=self._get_min_confidence(),
        )
        narrowed = DifferenceReason.NARROWED in review.difference_reasons
        if narrowed and nfo_finding is not None:
            # 已经按一致站点重新聚合过: 标记随结论保留, 不再重刮, 理由写明原因.
            nfo_finding = dataclasses.replace(
                nfo_finding,
                reason=_narrowed_reason(nfo_finding.reason, review.reason),
                difference_reasons=[*nfo_finding.difference_reasons, str(DifferenceReason.NARROWED)],
            )
        # 站级存疑的部分原样保留: 大模型只重判旧 NFO 那部分, 结算时与它合并.
        finding = merge_identity_findings(nfo_finding, site_part_of(review))
        if (
            not narrowed
            and finding is not None
            and finding.verdict is IdentityVerdict.NO
            and (finding.confidence or 0) >= self._get_min_confidence()
            and await _nfo_consistent_sites(self._repo, meta.raw or {}, review.file_duration)
        ):
            # 判「不是这部」且把握够高, 而网上有多个站点仍与 NFO 一致: 记录不动 (仍待审), 提交带旧 NFO 的重刮,
            # 刮削会只用与 NFO 一致的站点重新聚合并再比对 (``ScrapeHandler._import_legacy_nfo``).
            # 提交前先在这条待审上记 NARROWED: 不管那次重刮成不成, 再点重试都不会重复重刮.
            marked = await self._repo.settle_identity_review(
                review_id,
                snapshot_updated_at=review.updated_at,
                snapshot_metadata_id=review.metadata_id,
                finding=dataclasses.replace(
                    finding,
                    reason="\n".join(part for part in (finding.reason, NARROW_REQUESTED_NOTE) if part),
                    difference_reasons=[*finding.difference_reasons, str(DifferenceReason.NARROWED)],
                ),
            )
            if marked is None:
                return result(NfoRetryOutcome.SKIPPED)
            task_id = await self._submit_rescrape(meta.number, meta.content_type, media.id, sink)
            if task_id is not None:
                sink.rescrape.append(task_id)
            return result(NfoRetryOutcome.RESCRAPE)
        settled = await self._repo.settle_identity_review(
            review_id,
            snapshot_updated_at=review.updated_at,
            snapshot_metadata_id=review.metadata_id,
            finding=finding,
        )
        if settled is None:
            return result(NfoRetryOutcome.SKIPPED)
        outcome = NfoRetryOutcome.PENDING if finding is not None else NfoRetryOutcome.DECIDED
        done.append(result(outcome))
        if finding is None:
            await self._enqueue_organize([media], sink)
        return result(outcome)

    async def _enqueue_organize(self, media_files: Sequence[MediaFile], sink: _Sink) -> None:
        """为所在库开启自动整理的文件入队整理 (重写 NFO); 按文件去重, 同库的合成一个任务."""
        if sink.automatic:
            return
        by_library: dict[int, list[int]] = {}
        for media in media_files:
            if media.id is None or media.id in sink.organized_media:
                continue
            by_library.setdefault(media.library_id, []).append(media.id)
        for library_id, media_ids in by_library.items():
            library = await self._repo.get_library(library_id)
            if library is None or not library.auto_organize:
                continue
            tasks = await self._repo.enqueue_organize(
                OrganizePayload(library_id=library_id, media_file_ids=media_ids),
                group_id=await self._group_for(sink),
            )
            sink.organized_media.update(media_ids)
            sink.organize.extend(t.id for t, _reused in tasks if t.id is not None and t.id not in sink.organize)

    async def _group_for(self, sink: _Sink) -> int | None:
        """一次重试提交 = 一个 READJUDICATE 分组 (重试派生的重刮 / 整理都归它), 首次用到时才建."""
        async with sink.group_lock:
            if sink.group_id is None:
                group = await self._repo.create_task_group(TaskGroupKind.READJUDICATE, "", {"source": "review_retry"})
                sink.group_id = group.id
            return sink.group_id

    async def _submit_rescrape(
        self, number: str, content_type: ContentType, media_file_id: int, sink: _Sink
    ) -> int | None:
        created = await self._repo.submit_scrape_tasks(
            [
                ScrapePayload(
                    number=number,
                    content_type=content_type,
                    media_file_id=media_file_id,
                    use_cache={CacheKind.metadata, CacheKind.trans},
                    legacy_nfo=True,
                    no_organize=sink.automatic,  # 自动重裁的重刮刮完也不链整理; 手动重试维持原样 (PR 249)
                    parts={
                        ScrapePart.metadata,
                        ScrapePart.images,
                    },  # (fork) 重试按快照重判文本并重选图片, 不为它请求来源站
                )
            ],
            group_id=await self._group_for(sink),
        )
        return created[0][0].id if created else None
