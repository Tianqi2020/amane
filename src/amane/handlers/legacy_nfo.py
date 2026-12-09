"""旧 NFO 导入: 把规则比对与大模型裁决落到聚合结果上, 并产出判定记录与需锁定的字段.

取值来自 NFO 的字段 (网上缺值、裁决选 NFO / 合并、待人工审核暂用 NFO) 与大模型裁决过的字段都加锁:
否则下一次普通刮削会用网上值覆盖, 判定白做. 人工审核经 ``update_metadata(MANUAL)`` 写入, 不受锁影响.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..aggregate.models import AggregatedMetadata
from ..aggregate.reconcile import (
    DifferenceAssessment,
    FieldComparison,
    FieldValue,
    Verdict,
    majority_site,
    majority_value,
)
from ..crawlers.models import FilmActor
from ..db.models import RULE_REASON_PREFIX, IdentityVerdict, Metadata, NfoFieldReview, NfoReviewChoice, NfoReviewStatus
from ..db.repo_types import MetadataFields
from ..enums import MetadataField, SiteName
from ..llm.adjudicator import Choice, IdentityRuling, Ruling, SameFilm
from ..parsing.generated_tags import NfoTagRules, clean_imported_tags
from ..utils.name_key import is_placeholder_name

NFO_SOURCE = str(SiteName.LOCAL_NFO)

NARROWED_NOTE_PREFIX = "已改用 "
"""按与 NFO 一致的站点重新聚合后, 写进审核理由的那一行的开头 (``narrowed_note``); 重试据此认出「真的重新聚合过」."""


def narrowed_note(kept: Iterable[str], dropped: Iterable[str]) -> str:
    return f"{NARROWED_NOTE_PREFIX}{'、'.join(sorted(kept))} 的数据, 丢弃 {'、'.join(sorted(dropped))}"


@dataclass
class ImportOutcome:
    reviews: list[NfoFieldReview] = field(default_factory=list)
    locked: set[MetadataField] = field(default_factory=set)
    identity: IdentityFinding | None = None
    """差别很大且没能确认是同一部片时有值; 其余为 None."""

    @property
    def pending(self) -> int:
        return sum(1 for r in self.reviews if r.status is NfoReviewStatus.PENDING)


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
            meta.series = value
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


_FIELD_COLUMN = {"extrafanart": "extrafanart_urls", "score": "scores"}
"""锁字段名与 ``Metadata`` 列名不同的两个; 其余同名."""


def import_untouched(meta: Metadata, review: NfoFieldReview) -> bool:
    """字段值与来源还是旧 NFO 导入写下的样子 (没被人手改过): 此时该字段的锁来自导入, 重新导入前可以解开.

    人工写入不记 ``field_sources``, 无法直接认出; 改用「值仍等于导入写入的值」判定:
    沿用旧 NFO (待审 / 选 NFO) 要求来源仍是旧 NFO 且值等于 ``nfo_value``; 选网上的值要求值等于 ``online_value``;
    取并集要求来源仍是旧 NFO 且值等于两边并集. 对不上或拿不准一律算动过, 保持锁定.
    """
    field = str(review.field)
    current = getattr(meta, _FIELD_COLUMN.get(field, field), None)
    from_nfo = (meta.field_sources or {}).get(field) == NFO_SOURCE
    match review.choice:
        case NfoReviewChoice.ONLINE:
            return current == review.online_value
        case NfoReviewChoice.UNION:
            nfo, online = review.nfo_value, review.online_value
            if not (isinstance(nfo, list) and isinstance(online, list)):
                return False
            return from_nfo and current == chosen_value(NfoReviewChoice.UNION, nfo, online)
        case NfoReviewChoice.NFO | None:
            return from_nfo and current == review.nfo_value
        case NfoReviewChoice.CUSTOM:
            # 只认大模型选「多数站的值」留下的行: 值等于用证据重算的多数站值, 来源仍是给出它的站点. 人工另填的 (MANUAL) 不算.
            if review.status is not NfoReviewStatus.LLM or review.nfo_value is None or review.online_value is None:
                return False
            majority = majority_value(review.field, review.nfo_value, review.online_value, review.evidence)
            if majority is None:
                return False
            return current == majority and (meta.field_sources or {}).get(field) == majority_site(
                review.evidence, majority
            )
        case _:
            return False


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
            case Verdict.EMPTY | Verdict.AGREE | Verdict.ONLINE_ONLY:
                continue
            case Verdict.NFO_ONLY:
                assert c.nfo is not None
                set_field(meta, c.field, c.nfo)
                meta.field_sources[str(c.field)] = NFO_SOURCE
                outcome.locked.add(c.field)
            case Verdict.RULED:
                assert c.nfo is not None and c.decided is not None
                set_field(meta, c.field, c.decided)
                # 取网上实体日时来源仍是该站; 沿用旧 NFO 时来源改记旧 NFO. 不加锁: 规则每次带旧 NFO 的刮削都会重算.
                if c.decided == c.nfo:
                    meta.field_sources[str(c.field)] = NFO_SOURCE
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
                elif choice is not NfoReviewChoice.ONLINE:
                    meta.field_sources[str(c.field)] = NFO_SOURCE
                outcome.locked.add(c.field)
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
            return {"series": value}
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
    if identity is None:
        verdict, confidence, reason = IdentityVerdict.UNAVAILABLE, None, ""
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
