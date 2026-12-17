"""旧 NFO 导入: 把规则比对与大模型裁决落到聚合结果上, 并产出判定记录.

旧 NFO 只是排在最后的第一层来源; 导入不加锁, 大模型 / 规则的裁决是第二层记录 (``NfoFieldReview``), 每次按当前规则重算:
网上没有值的字段取 NFO, 冲突字段按来源顺序规则或大模型定值. 只有用户加的锁才锁住字段 (人工审核经 ``update_metadata(MANUAL)`` 写入并加锁).
没读旧 NFO 文件的普通刮削用库里存的 NFO 快照走同一套流程, 已有判定行的冲突沿用原判定 (``memo_from_reviews``).
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..aggregate.models import AggregatedMetadata
from ..aggregate.reconcile import (
    ALIAS_SAME_REASON,
    DifferenceAssessment,
    FieldComparison,
    FieldValue,
    Verdict,
    majority_site,
    majority_value,
    norm_text,
    rule_same_film,
)
from ..crawlers.models import FilmActor
from ..db.models import (
    LOCKED_FIELD_NOTE,
    RULE_REASON_PREFIX,
    RULE_REVIEW_MALE,
    IdentityVerdict,
    Metadata,
    NfoFieldReview,
    NfoReviewChoice,
    NfoReviewStatus,
)
from ..db.repo_types import MANUAL_FIELD_SOURCE, MetadataFields
from ..enums import MetadataField, SiteName
from ..llm.adjudicator import Choice, IdentityRuling, Ruling, SameFilm, is_failure_reason
from ..parsing.generated_tags import NfoTagRules, clean_imported_tags
from ..utils.name_key import is_placeholder_name, strip_custom_marker

NFO_SOURCE = str(SiteName.LOCAL_NFO)

NARROWED_NOTE_PREFIX = "已改用 "
"""按与 NFO 一致的站点重新聚合后, 写进审核理由的那一行的开头 (``narrowed_note``); 重试据此认出「真的重新聚合过」."""


def narrowed_note(kept: Iterable[str], dropped: Iterable[str]) -> str:
    return f"{NARROWED_NOTE_PREFIX}{'、'.join(sorted(kept))} 的数据, 丢弃 {'、'.join(sorted(dropped))}"


DROPPED_ACTORS_KEY = "_legacy_actors_dropped"
"""判定行 ``evidence`` 里记旧 NFO 独有、已被筛掉的演员 (Q178). ``nfo_value`` 存旧 NFO 的完整名单, 用户选「保留 NFO」时整份恢复;
下划线开头的键不是站点, 不算站点证据 (``site_evidence``)."""


WRITTEN_BY_KEY = "_legacy_actors_written"
"""判定行 ``evidence`` 里记进筛选的旧 NFO 演员各自的写过情况 (每人一条「名字: 文案」): 「只有一个站点组写过 (站名)」或「没有任何站写过」,
审核时一眼分得出. 与 ``DROPPED_ACTORS_KEY`` 一样不算站点证据."""


MERGED_ACTORS_KEY = "_legacy_actors_merged"
"""判定行 ``evidence`` 里记 UNION 时因为与网上某人是同一人 (强证据) 而没并进名单的旧 NFO 演员 (每人一条「旧写法 = 网上写法 (依据)」);
疑似同一人 (只有别名表) 的写 ``SUSPECT_ACTORS_KEY``. 不算站点证据."""
SUSPECT_ACTORS_KEY = "_legacy_actors_duplicate_suspect"
ADOPTED_KEY = "_legacy_actors_adopted"
"""判定行 ``evidence`` 里记因为用户在共演待审里采纳过才在最终名单里的旧 NFO 演员 (采纳 = 他是另一个人; 并集时没被去重或筛掉, 或取值之后补进来). 不算站点证据."""
ADOPTED_MALE_KEY = "_legacy_actors_adopted_male"
"""判定行 ``evidence`` 里记用户采纳过、但有男性证据而不补进名单的旧 NFO 演员 (「NFO 只收女演员」仍然生效). 不算站点证据."""


def site_evidence(evidence: Mapping[str, FieldValue]) -> dict[str, FieldValue]:
    """判定行的站点证据 (去掉下划线开头的内部记录)."""
    return {key: value for key, value in evidence.items() if not key.startswith("_")}


def effective_nfo_value(review: NfoFieldReview) -> FieldValue | None:
    """判定行里旧 NFO 一侧**实际进入比对**的值: 完整名单去掉被筛掉的演员. 与重算时的比对值一致, 沿用判定 / 认「没被手改」都按它."""
    value = review.nfo_value
    dropped = review.evidence.get(DROPPED_ACTORS_KEY)
    if review.field is MetadataField.ACTORS and isinstance(value, list) and isinstance(dropped, list):
        return [name for name in value if name not in dropped]
    return value


@dataclass
class JudgeMemo:
    """一次旧 NFO 比对里大模型给过的答复, 供同一次刮削里的第二次比对复用 (不再问身份, 字段裁决能复用的不再问)."""

    identity: IdentityRuling | None = None
    """「是不是这部片」的答复; 没问 (差别不大) 或没有能回答的裁决器时 None."""
    finding: IdentityFinding | None = None
    """那次比对得出的身份结论 (``ImportOutcome.identity``)."""
    rulings: dict[MetadataField, tuple[FieldValue | None, FieldValue | None, Ruling]] = field(default_factory=dict)
    """字段 → (旧 NFO 值, 网上值, 大模型的裁决): 两边的值都没变才复用."""


_CHOICE_BACK: dict[NfoReviewChoice, Choice] = {
    NfoReviewChoice.NFO: Choice.NFO,
    NfoReviewChoice.ONLINE: Choice.ONLINE,
    NfoReviewChoice.UNION: Choice.UNION,
    NfoReviewChoice.CUSTOM: Choice.MAJORITY,
}


def ruling_from_review(review: NfoFieldReview) -> Ruling | None:
    """判定行还原成当时的裁决, 供同样的两边值再来时沿用; 其余返回 ``None`` (当新冲突, 按当前规则重算).

    - 大模型 / 兜底规则的行: 选择照旧, 把握度照旧 (规则行没有把握度, 还原成 ``rule``).
    - 待审行: 大模型真答了「拿不准」的还原成「无法判断」, 仍待人工; 理由为空的 (没有大模型、请求失败) 和只盖了
      「字段被手改」说明的 (锁着时补的, 解锁后已不成立) 不沿用: 带文件导入遇到它也是重新裁决 (没有大模型就照旧待审,
      不套兜底规则), 两条路径才一致.
    - 规则层定值的行 (每次重算) 不沿用. 人工行也不沿用: 用户锁着的字段不进比对 (值就是人工选的), 解锁后的字段交还给程序,
      按当前规则取值; 人工行只作历史留着.
    """
    if (
        review.reason.startswith(RULE_REASON_PREFIX)
        and review.status is NfoReviewStatus.LLM
        and review.confidence is None
    ):
        return None
    if review.status is NfoReviewStatus.MANUAL:
        return None
    if review.status is NfoReviewStatus.PENDING:
        if (
            review.reason.startswith(LEGACY_ONLY_ACTORS_REASON)
            or f"{RULE_REASON_PREFIX} {RULE_REVIEW_MALE}" in review.reason
        ):
            # 旧 NFO 独有演员已去掉、转待审的行: 名单取值已定 (网上), 不是「无法判断」, 重算时不沿用 (沿用会改成采用旧 NFO).
            return None
        if not review.reason or review.reason == LOCKED_FIELD_NOTE or is_failure_reason(review.reason):
            return None
        return Ruling(choice=Choice.UNDECIDED, confidence=review.confidence or 0, reason=review.reason)
    if review.choice is None:
        return None
    return Ruling(
        choice=_CHOICE_BACK[review.choice],
        confidence=review.confidence if review.confidence is not None else 1.0,
        reason=review.reason,
        rule=review.confidence is None,
    )


def memo_from_reviews(reviews: Iterable[NfoFieldReview]) -> JudgeMemo:
    """库里已有的判定行 → 比对答复备忘: 两边的值都没变的冲突沿用原判定, 不再问大模型 (身份不问)."""
    memo = JudgeMemo()
    for review in reviews:
        ruling = ruling_from_review(review)
        nfo_value = effective_nfo_value(review)
        if ruling is not None and nfo_value is not None and review.online_value is not None:
            memo.rulings[review.field] = (nfo_value, review.online_value, ruling)
    return memo


@dataclass
class ImportOutcome:
    reviews: list[NfoFieldReview] = field(default_factory=list)
    identity: IdentityFinding | None = None
    """差别很大且没能确认是同一部片时有值; 其余为 None."""
    identity_confirmed: bool = False
    """差别很大、大模型明确答了「是同一部」且把握够 (不是因为差别不大没问). 解除 held 只认这一种."""
    memo: JudgeMemo | None = None
    """这次比对里大模型的答复 (见 ``JudgeMemo``)."""
    field_notes: dict[str, list[str]] = field(default_factory=dict)
    """字段 -> 取值过程的说明 (并入 ``AggregateResult.field_notes``, 进第二层 ``steps``): 旧 NFO 独有的演员被去掉 / 转待审 / 没有站给名单."""

    @property
    def pending(self) -> int:
        return sum(1 for r in self.reviews if r.status is NfoReviewStatus.PENDING)


@dataclass
class SnapshotImport:
    """没读旧 NFO 文件的刮削用库里的快照做的导入: ``outcome`` 为 ``None`` 表示比对没成, 只补上了旧 NFO 独有的字段 (没有判定可写)."""

    outcome: ImportOutcome | None
    old_rows: dict[MetadataField, NfoFieldReview] = field(default_factory=dict)
    """比对前库里原有的判定行 (按字段)."""


def union_values(online: list[str], nfo: list[str]) -> list[str]:
    """网上值在前 (写法已归一), 再接 NFO 独有的项."""
    seen = set(online)
    return [*online, *(item for item in nfo if item not in seen)]


def _real_directors(names: Iterable[object], own: Iterable[str | None] = ()) -> list[str]:
    """旧 NFO 里的导演去掉占位值 (空、纯符号、「監督不明」、与片商 / 发行商 / 系列同名), 与聚合路径同一口径."""
    own = tuple(own)
    return [n for n in names if isinstance(n, str) and not is_placeholder_name(n, same_as=own)]


def set_field(meta: AggregatedMetadata, name: MetadataField, value: FieldValue) -> None:
    """把一个比对字段的值写回聚合结果. 演员沿用网上同名项的性别."""
    match name, value:
        case MetadataField.TITLE, str():
            meta.title = value
        case MetadataField.PLOT, str():
            meta.plot = value
        case MetadataField.RELEASE, str():
            meta.release = value
        case MetadataField.SERIES, str():
            meta.series = strip_custom_marker(value)  # (fork)
        case MetadataField.STUDIO, str():
            meta.studio = value
        case MetadataField.PUBLISHER, str():
            meta.publisher = value
        case MetadataField.RUNTIME, int():
            meta.runtime = value
        case MetadataField.TAGS, list():
            meta.tags = list(value)
        case MetadataField.DIRECTORS, list():
            meta.directors = _real_directors(value, (meta.studio, meta.publisher, meta.series))
        case MetadataField.ACTORS, list():
            genders = {actor.name: actor.gender for actor in meta.actors}
            meta.actors = [
                FilmActor(name=name_) if name_ not in genders else FilmActor(name=name_, gender=genders[name_])
                for name_ in value
            ]
        case _:
            raise ValueError(f"value of type {type(value).__name__} does not fit field {name}")


_CHOICE: dict[Choice, NfoReviewChoice] = {
    Choice.NFO: NfoReviewChoice.NFO,
    Choice.ONLINE: NfoReviewChoice.ONLINE,
    Choice.UNION: NfoReviewChoice.UNION,
    # 多数站的值既不是 NFO 值也不是聚合的网上值, 库里没有对应的候选类别: 记为 CUSTOM, 值由 ``FieldComparison.majority`` 重算.
    Choice.MAJORITY: NfoReviewChoice.CUSTOM,
}


def chosen_value(
    choice: NfoReviewChoice, nfo: FieldValue, online: FieldValue, majority: FieldValue | None = None
) -> FieldValue:
    """``majority`` 是多数站的值 (``FieldComparison.majority``); 有它时 ``CUSTOM`` 取它."""
    match choice:
        case NfoReviewChoice.NFO:
            return nfo
        case NfoReviewChoice.ONLINE:
            return online
        case NfoReviewChoice.UNION:
            if not isinstance(nfo, list) or not isinstance(online, list):
                raise ValueError("union applies to list fields only")
            return union_values(online, nfo)
        case NfoReviewChoice.CUSTOM:
            if majority is None:
                raise ValueError("custom value has no candidate")
            return majority


def clean_chosen_tags(
    field: MetadataField, value: FieldValue, rule_sets: Iterable[NfoTagRules], number: str
) -> FieldValue:
    """选定的候选值写库前再洗一遍标签: 旧记录里存的可能是还没清洗的生成型 / 拼坏标签; 其它字段与非列表值原样."""
    if field is MetadataField.TAGS and isinstance(value, list):
        return clean_imported_tags(value, rule_sets, number)
    return value


FIELD_COLUMN = {"extrafanart": "extrafanart_urls", "score": "scores"}
"""锁字段名与 ``Metadata`` 列名不同的两个; 其余同名."""


@dataclass(frozen=True)
class UntouchedContext:
    """``import_untouched`` 比值时要按导入流程口径看的两样东西 (由 ``handlers/untouched_context.py`` 取库后备好)."""

    tag_sets: Mapping[tuple[str, ...], frozenset[str]] = field(default_factory=dict)
    """标签列表 -> 经标签收敛 (类别映射、清洗) 后的集合: 导入会把旧 NFO 的标签改写成类别显示名, 库里与判定行存的写法不同."""
    restored: Mapping[MetadataField, tuple[str, str]] = field(default_factory=dict)
    """字段 -> 当前打码还原记录的 (还原前, 还原后): 库里的标题 / 简介可能是还原后的写法."""
    translated: frozenset[MetadataField] = frozenset()
    """库里的值是程序翻译缓存里某条译文、且来源是站点或旧 NFO 的标题 / 简介: 判定行存的是翻译前的值, 值对不上也不算手改."""


def _norm_items(value: object) -> frozenset[str]:
    if isinstance(value, list):
        return frozenset(norm_text(str(item)) for item in value)
    return frozenset({norm_text(value)}) if isinstance(value, str) else frozenset()


def _same_value(name: MetadataField, current: object, expected: object, ctx: UntouchedContext | None) -> bool:
    """库里的值是不是导入按 ``expected`` 写下的 (允许导入流程自己做的改写; 拿不准算不同).

    字符串与列表按归一后的内容比 (全半角、大小写、标点、列表顺序不算不同); 标签再按收敛后的集合比;
    标题 / 简介再认打码还原记录里的还原结果.
    """
    if current == expected:
        return True
    if isinstance(current, list) and isinstance(expected, list):
        if name is MetadataField.TAGS and ctx is not None:
            canon = ctx.tag_sets
            if canon.get(tuple(current), frozenset(current)) == canon.get(tuple(expected), frozenset(expected)):
                return True
        return _norm_items(current) == _norm_items(expected)
    if isinstance(current, str) and isinstance(expected, str):
        if norm_text(current) == norm_text(expected):
            return True
        record = ctx.restored.get(name) if ctx is not None else None
        return (
            record is not None
            and norm_text(record[0]) == norm_text(expected)
            and norm_text(record[1]) == norm_text(current)
        )
    return False


def import_untouched(meta: Metadata, review: NfoFieldReview, ctx: UntouchedContext | None = None) -> bool:
    """字段值与来源还是旧 NFO 导入写下的样子 (没被人手改过); 重试大模型判定时据此跳过用户动过的字段 (锁的去留不看它, 见 ``user_locked``).

    手动写入会在 ``field_sources`` 里记 ``MANUAL_FIELD_SOURCE``, 见到一律为假. 标题 / 简介的当前值是翻译缓存里的译文
    (``ctx.translated``) 时为真: 译文是程序写下的, 判定行存的却是翻译前的值. 旧数据没有这个标记, 改用「值仍是导入写入的值」判定
    (``_same_value``, 认导入自己做的标签收敛与打码还原):
    来源仍是旧 NFO 且值等于 ``nfo_value`` 的, 不论判定选了什么都算没动过 (旧数据里人手改的写入不改来源, 改回旧 NFO 原值时来源仍是网上的站点, 不会落进这一条);
    选网上的值要求值等于 ``online_value``; 取并集要求来源仍是旧 NFO 且值等于两边并集. 对不上或拿不准一律算动过.
    """
    field = str(review.field)
    sources = meta.field_sources or {}
    if sources.get(field) == MANUAL_FIELD_SOURCE:
        return False
    if ctx is not None and review.field in ctx.translated:
        return True
    current = getattr(meta, FIELD_COLUMN.get(field, field), None)
    from_nfo = sources.get(field) == NFO_SOURCE
    nfo_value = effective_nfo_value(review)
    if from_nfo and _same_value(review.field, current, nfo_value, ctx):
        return True
    if (
        review.field is MetadataField.ACTORS
        and review.choice is NfoReviewChoice.NFO
        and ALIAS_SAME_REASON in review.reason
        and _same_value(review.field, current, nfo_value, ctx)
    ):
        return True  # 别名归一后同一批人: 来源记网上的站, 值仍是导入写下的旧 NFO 写法
    match review.choice:
        case NfoReviewChoice.ONLINE:
            return _same_value(review.field, current, review.online_value, ctx)
        case NfoReviewChoice.UNION:
            nfo, online = nfo_value, review.online_value
            if not (isinstance(nfo, list) and isinstance(online, list)):
                return False
            return from_nfo and _same_value(
                review.field, current, chosen_value(NfoReviewChoice.UNION, nfo, online), ctx
            )
        case NfoReviewChoice.NFO | None:
            return False  # 沿用旧 NFO 的已在上面按来源与 ``nfo_value`` 判过
        case NfoReviewChoice.CUSTOM:
            # 只认大模型选「多数站的值」留下的行: 值等于用证据重算的多数站值, 来源仍是给出它的站点. 人工另填的 (MANUAL) 不算.
            if review.status is not NfoReviewStatus.LLM or review.nfo_value is None or review.online_value is None:
                return False
            majority = majority_value(review.field, review.nfo_value, review.online_value, review.evidence)
            if majority is None:
                return False
            return _same_value(review.field, current, majority, ctx) and sources.get(field) == majority_site(
                review.evidence, majority
            )
        case _:
            return False


def fill_from_nfo(meta: AggregatedMetadata, c: FieldComparison) -> None:
    """网上没有值、只有旧 NFO 有值的字段: 取旧 NFO 的值, 来源记旧 NFO. 不需要裁决, 比对失败时也靠它补上这类字段."""
    assert c.verdict is Verdict.NFO_ONLY and c.nfo is not None
    if c.field is MetadataField.ACTORS:
        return  # 演员: 网上没有名单时旧 NFO 的人不直接写进名单 (旧 NFO 不是可靠来源), 由 apply_import 转待审
    set_field(meta, c.field, c.nfo)
    if _written_empty(meta, c.field):
        return  # 写下的值为空 (导演全是占位值被滤掉): 没有值就不记来源
    meta.field_sources[str(c.field)] = NFO_SOURCE


def _written_empty(meta: AggregatedMetadata, name: MetadataField) -> bool:
    value = getattr(meta, str(name), None)
    return value is None or value == "" or value == []


def apply_import(
    meta: AggregatedMetadata,
    comparisons: Sequence[FieldComparison],
    rulings: Mapping[MetadataField, Ruling],
    *,
    min_confidence: float,
) -> ImportOutcome:
    """就地改写 ``meta`` 与其 ``field_sources``; ``rulings`` 缺项按无法判断处理."""
    outcome = ImportOutcome()
    for c in comparisons:
        match c.verdict:
            case Verdict.ONLINE_ONLY:
                # 聚合结果里没有、证据里某个身份通过的站有值: 取该站的值, 不用旧 NFO (旧 NFO 不是可靠来源).
                if c.online_source is not None and c.online is not None and _written_empty(meta, c.field):
                    set_field(meta, c.field, c.online)
                    meta.field_sources[str(c.field)] = c.online_source
                continue
            case Verdict.EMPTY | Verdict.AGREE:
                continue
            case Verdict.NFO_ONLY:
                if c.field is MetadataField.ACTORS and isinstance(c.nfo, list):
                    # 网上完全没有演员: 旧 NFO 的人不采用, 转待审 (用户规则「旧 NFO 不是可靠的信息源」).
                    outcome.reviews.append(
                        NfoFieldReview(
                            metadata_id=0,
                            field=c.field,
                            status=NfoReviewStatus.PENDING,
                            choice=None,
                            nfo_value=c.nfo,
                            online_value=None,
                            evidence=dict(c.evidence),
                            confidence=None,
                            reason=f"{LEGACY_ONLY_ACTORS_REASON}: 网上没有演员, 只有旧 NFO 有 {'、'.join(map(str, c.nfo))}, 没有采用",
                        )
                    )
                    continue
                fill_from_nfo(meta, c)
            case Verdict.RULED:
                assert c.nfo is not None and c.decided is not None
                set_field(meta, c.field, c.decided)
                # 取值来源仍是给出该值的网上站 (不加锁: 规则每次带旧 NFO 的刮削都会重算); 值等于旧 NFO 时来源改记旧 NFO.
                if c.decided == c.nfo:
                    meta.field_sources[str(c.field)] = NFO_SOURCE
                if c.needs_review:
                    # 与旧 NFO 相差太大: 值照网上取, 另留一条待人工审的行 (旧 NFO 不参与定值).
                    outcome.reviews.append(
                        NfoFieldReview(
                            metadata_id=0,
                            field=c.field,
                            status=NfoReviewStatus.PENDING,
                            choice=None,
                            nfo_value=c.nfo,
                            online_value=c.online,
                            evidence=dict(c.evidence),
                            confidence=None,
                            reason=f"{RULE_REASON_PREFIX} {c.rule}; 旧 NFO 与网上相差一年以上, 转人工审",
                        )
                    )
                    continue
                outcome.reviews.append(
                    NfoFieldReview(
                        metadata_id=0,
                        field=c.field,
                        # 规则定值借用「自动裁决」状态 (confidence 为空, reason 写规则), 不留待审.
                        status=NfoReviewStatus.LLM,
                        choice=NfoReviewChoice.NFO if c.decided == c.nfo else NfoReviewChoice.ONLINE,
                        nfo_value=c.nfo,
                        online_value=c.online,
                        evidence=dict(c.evidence),
                        confidence=None,
                        reason=f"{RULE_REASON_PREFIX} {c.rule}",
                    )
                )
            case Verdict.CONFLICT:
                assert c.nfo is not None and c.online is not None
                ruling = rulings.get(c.field)
                decided = (
                    ruling is not None
                    and ruling.choice is not Choice.UNDECIDED
                    and (ruling.rule or ruling.confidence >= min_confidence)
                )
                if decided:
                    assert ruling is not None
                    choice: NfoReviewChoice | None = _CHOICE[ruling.choice]
                    value = chosen_value(_CHOICE[ruling.choice], c.nfo, c.online, c.majority)
                    status = NfoReviewStatus.LLM
                else:
                    # 待人工期间沿用旧 NFO: 媒体服务器里看到的与导入前一致.
                    choice = None
                    value = c.nfo
                    status = NfoReviewStatus.PENDING
                set_field(meta, c.field, value)
                if choice is NfoReviewChoice.CUSTOM:
                    site = majority_site(c.evidence, value)
                    if site is not None:
                        meta.field_sources[str(c.field)] = site
                elif choice is not NfoReviewChoice.ONLINE and not _alias_same_ruling(c, ruling):
                    meta.field_sources[str(c.field)] = NFO_SOURCE
                outcome.reviews.append(
                    NfoFieldReview(
                        metadata_id=0,
                        field=c.field,
                        status=status,
                        choice=choice,
                        nfo_value=c.nfo,
                        online_value=c.online,
                        evidence=dict(c.evidence),
                        confidence=ruling.confidence
                        if ruling is not None and ruling.choice is not Choice.UNDECIDED and not ruling.rule
                        else None,
                        reason=_reason(ruling, value, choice),
                    )
                )
    return outcome


LEGACY_ONLY_ACTORS_REASON = "旧 NFO 演员待审"


def flag_legacy_only_pending(
    outcome: ImportOutcome,
    dropped: Mapping[str, Sequence[str]],
    original: Sequence[str],
    online: FieldValue | None,
) -> None:
    """网上有名单、旧 NFO 另有网上没有的人 (已按 ``LEGACY_ONLY_ACTOR_POLICY`` 去掉, 名单取值不变) 转人工待审: 让用户在界面上看到并逐个决定.

    (影片, 字段) 只有一行审核, 所以不是另插一行: 把演员判定行改成待审 (没有就补一行), 取值仍是网上名单, 证据与旧 NFO 完整名单照旧,
    理由列出只在旧 NFO 里出现的名字. 用户选「保留 NFO」「并集」或自定义时由审核页写回; 人工处理过的行由仓库层保留, 不会被这里的行替换.
    """
    if not dropped:
        return
    names = "、".join(dropped)
    reason = f"{LEGACY_ONLY_ACTORS_REASON}: 网上有名单, 旧 NFO 另有 {names} 网上没有, 没有采用"
    review = next((r for r in outcome.reviews if r.field is MetadataField.ACTORS), None)
    if review is None:
        review = NfoFieldReview(
            metadata_id=0,
            field=MetadataField.ACTORS,
            status=NfoReviewStatus.PENDING,
            choice=None,
            nfo_value=list(original),
            online_value=online,
            evidence={DROPPED_ACTORS_KEY: list(dropped)},
            confidence=None,
            reason=reason,
        )
        outcome.reviews.append(review)
        return
    review.status = NfoReviewStatus.PENDING
    review.choice = None
    review.confidence = None
    review.reason = reason


"""旧 NFO 有、网上没有的演员 (网上整份没有演员的片) 的待审行理由开头."""


def _alias_same_ruling(c: FieldComparison, ruling: Ruling | None) -> bool:
    """演员名单按别名归一后与网上相同 (规则 1): 值是同一批人, 来源仍记网上的站 (聚合已写下), 不记旧 NFO."""
    return c.field is MetadataField.ACTORS and ruling is not None and ruling.rule and ALIAS_SAME_REASON in ruling.reason


def _reason(ruling: Ruling | None, value: FieldValue, choice: NfoReviewChoice | None) -> str:
    """判定记录的理由; 选了「多数站的值」时附上该值, 界面上能看到它的来历."""
    if ruling is None:
        return ""
    if choice is NfoReviewChoice.CUSTOM:
        return f"{ruling.reason} [多数站的值: {value}]".strip()
    return ruling.reason


def metadata_update(name: MetadataField, value: FieldValue) -> MetadataFields:
    """人工审核选定的值转成 ``update_metadata`` 的入参; 类型与字段不符时抛 ``ValueError``."""
    match name, value:
        case MetadataField.TITLE, str():
            return {"title": value}
        case MetadataField.PLOT, str():
            return {"plot": value}
        case MetadataField.RELEASE, str():
            return {"release": value}
        case MetadataField.SERIES, str():
            return {"series": strip_custom_marker(value)}  # (fork)
        case MetadataField.STUDIO, str():
            return {"studio": value}
        case MetadataField.PUBLISHER, str():
            return {"publisher": value}
        case MetadataField.RUNTIME, int():
            return {"runtime": value}
        case MetadataField.TAGS, list():
            return {"tags": list(value)}
        case MetadataField.DIRECTORS, list():
            return {"directors": _real_directors(value)}
        case MetadataField.ACTORS, list():
            return {"actors": list(value)}
        case _:
            raise ValueError(f"字段 {name} 不接受 {type(value).__name__} 类型的值")


# --- 身份核对: 旧 NFO 与网上差别很大时, 视频是不是刮到的这部片 ---

_IDENTITY_SHOWN: tuple[MetadataField, ...] = (
    MetadataField.ACTORS,
    MetadataField.RELEASE,
    MetadataField.RUNTIME,
    MetadataField.STUDIO,
    MetadataField.PUBLISHER,
)


@dataclass(frozen=True)
class IdentityFinding:
    """差别很大且没能确认是同一部片: 记身份待审所需的全部内容."""

    verdict: IdentityVerdict
    confidence: float | None
    reason: str
    file_duration: float | None
    difference_reasons: list[str]
    differences: list[dict[str, Any]]


def difference_summary(comparisons: Sequence[FieldComparison]) -> list[dict[str, Any]]:
    """差异摘要: 标题 (两边都有时, 仅供参考) 与身份相关字段里两边不一致的项."""
    by_field = {c.field: c for c in comparisons}
    out: list[dict[str, Any]] = []
    title = by_field.get(MetadataField.TITLE)
    if title is not None and title.nfo is not None and title.online is not None:
        out.append({"field": str(MetadataField.TITLE), "nfo": title.nfo, "online": title.online})
    for name in _IDENTITY_SHOWN:
        c = by_field.get(name)
        if c is not None and c.verdict in (Verdict.CONFLICT, Verdict.RULED):
            out.append({"field": str(name), "nfo": c.nfo, "online": c.online})
    return out


IDENTITY_QUESTION_FIELDS: tuple[MetadataField, ...] = (MetadataField.TITLE, *_IDENTITY_SHOWN)
"""交给大模型的身份问题涉及的字段 (``adjudicator.build_identity_block`` 取同一组)."""


def identity_context(comparisons: Sequence[FieldComparison], shown: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """身份问题涉及、却没进差异摘要的字段 (两边一致或只有一边有值) 的两边取值, 带 ``context`` 标记.

    与差异摘要存在同一列里, 让手动重试能原样重建当时的身份问题; 界面只显示没有标记的项.
    """
    listed = {str(item["field"]) for item in shown}
    by_field = {c.field: c for c in comparisons}
    return [
        {"field": str(name), "nfo": c.nfo, "online": c.online, "context": True}
        for name in IDENTITY_QUESTION_FIELDS
        if str(name) not in listed and (c := by_field.get(name)) is not None
    ]


RULE_SAME_FILM_NOTE = "identity_rule_same_film"
"""写进 ``field_notes["title"]`` (第二层 ``steps``) 的前缀, 后接规则依据: 大模型答不了、按规则认定同一部而没留待审时, 依据留在这里."""


def rule_identity_note(
    assessment: DifferenceAssessment,
    comparisons: Sequence[FieldComparison],
    identity: IdentityRuling | None,
    *,
    file_duration: float | None,
) -> str | None:
    """``judge_identity`` 因大模型答不了、规则判同一部而返回 ``None`` 时, 返回要留痕的说明 (否则 ``None``); 条件与 ``judge_identity`` 一致."""
    if not assessment.large or not (identity is None or identity.failed):
        return None
    basis = rule_same_film(comparisons, file_duration)
    return f"{RULE_SAME_FILM_NOTE}:{basis}" if basis is not None else None


def judge_identity(
    assessment: DifferenceAssessment,
    comparisons: Sequence[FieldComparison],
    identity: IdentityRuling | None,
    *,
    file_duration: float | None,
    min_confidence: float,
) -> IdentityFinding | None:
    """``None`` 表示可以照常: 差别不大, 或大模型判定是同一部且把握够高.

    ``identity`` 为 None 表示没有能回答身份问题的裁决器.
    """
    if not assessment.large:
        return None
    if (identity is None or identity.failed) and rule_same_film(comparisons, file_duration) is not None:
        # 大模型答不了 (没配 / 请求失败 / 内容审核拦截 / 答复无法解析): 标题、发行日、时长都对得上的, 按规则认定是同一部, 不留待审
        # (用户 2026-12-16 第六批; 规则判不了的才记「不可用」待审). 大模型明确答了的 (是 / 不是 / 判不了) 不动.
        return None
    if identity is None:
        verdict, confidence, reason = IdentityVerdict.UNAVAILABLE, None, ""
    elif identity.failed:
        # 请求失败 (超时、CLI 报错、内容审核拦截) 不是「模型判不了」: 记为不可用, 重试与重刮会重新裁决.
        verdict, confidence, reason = IdentityVerdict.UNAVAILABLE, None, identity.reason
    elif identity.same_film is SameFilm.UNDECIDED:
        verdict, confidence, reason = IdentityVerdict.UNDECIDED, None, identity.reason
    elif identity.same_film is SameFilm.NO:
        verdict, confidence, reason = IdentityVerdict.NO, identity.confidence, identity.reason
    elif identity.confidence >= min_confidence:
        return None
    else:
        verdict, confidence, reason = IdentityVerdict.LOW_CONFIDENCE, identity.confidence, identity.reason
    shown = difference_summary(comparisons)
    return IdentityFinding(
        verdict=verdict,
        confidence=confidence,
        reason=reason,
        file_duration=file_duration,
        difference_reasons=[str(r) for r in assessment.reasons],
        differences=[*shown, *identity_context(comparisons, shown)],
    )
