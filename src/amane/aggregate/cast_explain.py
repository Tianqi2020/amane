"""(fork) 演员表改动的原因 (Q336): 把聚合结果上已有的信号对成原因码与中文一句话, 只描述程序的理由, 不改名单、不加标记.

信号 (``CastSignals``) 有两种来法, 解释器只认这一个结构:

- 实时 (刮削 / 离线重算预览): ``signals_from_result(AggregateResult, ...)``, 刮削处 (S3) 另把反证缺口 (``costar_coverage_gaps``) 交进来;
- 补记 (S4): 按当时的任务结果、重算 detail、共演记录、快照重建出同一结构, 再调 ``annotate_all``.

规则 (按这个顺序判, 依据写进 ``signal`` / ``listings`` / ``pages`` / ``counter``):

- 加人: 用户采纳过 (``adopted``) → ``costar_adopted``; 共演条目 ``ADOPTED`` → 按 ``COSTAR_ADD_REASONS``; 合并警告 ``official_cast_added`` → ``official_cast``;
  在 ``agreed_cast`` 里 → ``agreed_cast``; 来源写法与名单写法不同、靠别名对上 → ``alias_mapped``; 两个以上独立组 → ``multi_source``;
  一个组 → ``single_source``.
- 删人: 用户撤回 (``revoked``) → ``costar_revoked``; ``field_notes['actors']`` 里男优去掉 → ``male_removed``; 合并警告 ``short_name_held`` /
  ``official_count_held`` / ``short_name_duplicate`` / ``javlibrary_simplified`` → 对应原因码 (后两个归 ``merged_duplicate``); ``official_cast_removed`` → ``single_source_screened``; 共演条目 ``PENDING`` / ``WITHDRAWN``
  → 按 ``COSTAR_REMOVE_REASONS``; 有反证缺口 → ``page_counter``; 列她的来源都被判成另一部片 → ``identity_excluded_source``;
  没有任何来源再列她 → ``no_source_lists``.
- 改名 / 改连接: 由写入路径给 (``ORIGIN_REASONS`` 与 ``annotate_cast``), 刮削路径里出现时按加人 / 删人的信号解释.
- 对不上任何一条 → ``unexplained`` (``signal`` 写看过哪些信号); 不用于「依据未留存」(那是补记的 ``evidence_lost``).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from ..enums import MetadataField
from ..lineage.cast_changes import CastChange, CastEvidence, ChangeKind, CoverageGap, Reason, render_reason_text
from ..utils.name_key import match_key
from .actor_merge import costar_pieces
from .cast_evidence import lookup
from .cast_ruling import writing_key

if TYPE_CHECKING:
    from .models import AggregateResult

_MALE_REMOVED: Final = "male_removed:"
"""``engine.MALE_REMOVED_NOTE`` (不从引擎导入, 免得成环; 测试核对两者一致)."""


COSTAR_ADD_REASONS: Final[Mapping[str, Reason]] = {
    "actor_pages": Reason.PROFILE_BACKED,
    "identity_confirmed": Reason.PROFILE_BACKED,
    "page_unmatched_listed": Reason.PROFILE_BACKED,
    "approved": Reason.COSTAR_ADOPTED,
    "profile_backed": Reason.SINGLE_SOURCE,
    "single_source_no_conflict": Reason.SINGLE_SOURCE,
    "title_named": Reason.SINGLE_SOURCE,
    "wiki_listed": Reason.SINGLE_SOURCE,
    "list_backed": Reason.SINGLE_SOURCE,
    "unverified_credit": Reason.SINGLE_SOURCE,
    "identity_ambiguous": Reason.MULTI_SOURCE,
}
"""共演条目 ``reason`` (``aggregate.rescue.CostarReason``) → 加人原因码; 原值照抄进 ``signal``. 没有 reason 的 ``ADOPTED`` 是两个以上独立组
(``multi_source``). ``single_source`` 在实际有两个以上站点组列她时升为 ``multi_source``. 按 ``CostarReason`` 的说明核过:

- ``profile_backed`` 不是「她的资料页列了本片」, 是只有一个站点组列了、演员库里她不是占位、没有冲突, 所以归单一来源;
- ``list_backed`` 的说明明说她自己的作品表没列本片, ``unverified_credit`` (``ADOPTED``) 是官方署名查无其人、换上别的来源写的真人,
  都不是别名对上, 按列她的组数归单一 / 多个来源;
- ``page_unmatched_listed`` 是待审行; 改版 (Q517) 前的记录里人按 ``actor_pages`` 留在名单里."""

COSTAR_REMOVE_REASONS: Final[Mapping[str, Reason]] = {
    "single_source": Reason.SINGLE_SOURCE_SCREENED,
    "era_mismatch": Reason.SINGLE_SOURCE_SCREENED,
    "same_seat": Reason.SINGLE_SOURCE_SCREENED,
    "count_mismatch": Reason.SINGLE_SOURCE_SCREENED,
    "reference_only": Reason.SINGLE_SOURCE_SCREENED,
    "ts_signal": Reason.SINGLE_SOURCE_SCREENED,
    "possible_rename": Reason.SINGLE_SOURCE_SCREENED,
    "identity_suspect": Reason.SINGLE_SOURCE_SCREENED,
    "identity_ambiguous": Reason.SINGLE_SOURCE_SCREENED,
    "previously_listed": Reason.SINGLE_SOURCE_SCREENED,
    "male_protected": Reason.SINGLE_SOURCE_SCREENED,
    "short_name": Reason.SHORT_NAME_HELD,
    "official_count_matched": Reason.OFFICIAL_COUNT_HELD,
    "official_complete": Reason.OFFICIAL_COUNT_HELD,
    "page_counter": Reason.PAGE_COUNTER,
    "before_debut": Reason.PAGE_COUNTER,
    "page_unverified": Reason.SINGLE_SOURCE_SCREENED,
    "page_unmatched": Reason.SINGLE_SOURCE_SCREENED,
    "duplicate_suspect": Reason.MERGED_DUPLICATE,
    "same_person": Reason.MERGED_DUPLICATE,
    "replaced_by_full_name": Reason.MERGED_DUPLICATE,
    "mirror_only": Reason.SINGLE_SOURCE_SCREENED,
    "mirror_unchecked": Reason.SINGLE_SOURCE_SCREENED,
    "other_film": Reason.IDENTITY_EXCLUDED_SOURCE,
    "unverified_credit": Reason.COSTAR_WITHDRAWN,
    "no_longer_conflict": Reason.COSTAR_WITHDRAWN,
    "superseded": Reason.COSTAR_WITHDRAWN,
    "unrevoked": Reason.COSTAR_WITHDRAWN,
}
"""共演条目 ``PENDING`` / ``WITHDRAWN`` 的 ``reason`` → 删人原因码 (人原来在名单、这次因这条没进); 原值照抄进 ``signal``. 按说明核过:

- ``male_protected`` 是「不当男优去掉、转待审」, 不能记成 ``male_removed``;
- ``unverified_credit`` (``WITHDRAWN``) 是被换掉的官方署名, 记为规则撤回;
- 有些原因不是「单一来源」(变性信号、身份存疑、两组以上) 或是结案而非待审, 原因码没有更贴的, 说明文字按 ``_REMOVE_TEXT`` 另写."""

_REMOVE_TEXT: Final[Mapping[str, str]] = {
    "official_complete": "官方名单完整且人数与片名一致，里面没有{person}，结案不收",
    "mirror_only": "只有 javbus 在官方之外列了{person}，素人百科有这部片而没列她，结案不收（{detail}）",
    "male_protected": "别的影片里有男优证据但带变性者标记，{person}没有当男优去掉，没写入名单、转共演待审",
    "unverified_credit": "官方署名{person}查无其人（化名 / 角色名），名单换成别的来源写的真人（{detail}）",
    "duplicate_suspect": "{person}与名单里的某人疑似同一人，名单只写网上的写法，转共演待审",
}
"""原因码的模板说不准的几条共演原因, 另写说明 (占位符同 ``REASON_TEXT``)."""

_HELD_NOT_SINGLE: Final = "{sites} 列了{person}，按筛查规则没有写入名单（{detail}），转共演待审"
"""``single_source_screened`` 但其实不是只有一组列她 (变性信号、身份存疑、两组以上...) 时的说明."""
_HELD_ANY_GROUPS: Final = frozenset({"ts_signal", "identity_suspect", "previously_listed"})


@dataclass(frozen=True, slots=True, kw_only=True)
class CastSignals:
    """解释器的全部输入 (纯数据; 实时与补记两种来法都填成这个结构)."""

    evidence: Mapping[str, CastEvidence] = field(default_factory=dict)
    """名字 → 来源 (``AggregateResult.cast_evidence`` 或补记重建的)."""
    costars: Sequence[Mapping[str, Any]] = ()
    """共演条目 (``AggregateResult.costars`` 的格式: ``name`` / ``status`` / ``reason`` / ``sources`` / ``groups`` / ``written`` / ``basis``)."""
    merge_warnings: Sequence[str] = ()
    """演员合并警告 (``AggregateResult.warnings`` 里 ``前缀:名字`` 形式的: ``official_cast_added`` / ``official_count_held`` / ``short_name_held`` ...)."""
    field_notes: Sequence[str] = ()
    """``field_notes['actors']`` (清洗、男优去掉等)."""
    rescue_notes: Sequence[Mapping[str, Any]] = ()
    agreed_cast: Sequence[Sequence[str]] = ()
    counter: Mapping[str, Sequence[CoverageGap]] = field(default_factory=dict)
    """名字 → 反证缺口 (刮削处由 ``costar_coverage_gaps`` 取; 补记按当时有效的资料页快照算)."""
    excluded_sources: Sequence[str] = ()
    """被判成另一部片的来源键 (``AggregateResult.excluded_sources`` 的 ``site``)."""
    adopted: Sequence[str] = ()
    """用户在共演待审里采纳过的名字."""
    revoked: Sequence[str] = ()
    """用户撤回的名字."""
    same_person: Callable[[str, str], bool] | None = None
    """同一人判断 (实时取引擎的 ``_Matcher``, 补记取演员别名表); 缺省按 ``match_key`` 相同."""
    evidence_from: Sequence[str] = ()
    """这批信号的出处 (补记用: ``task_result:<号>@<出处>`` / ``recompute:<run_id>`` ...), 原样进每行的 ``evidence_from``."""


class Explanation(NamedTuple):
    """解释器的结论. 比方案的 ``(reason_code, reason_text)`` 多一个 ``signal`` (原始信号照抄), 供审核对照原因码是怎么来的."""

    reason: Reason
    text: str
    signal: str | None = None


def _same_by_match_key(a: str, b: str) -> bool:
    left = {match_key(p) for p in costar_pieces(a)} - {""}
    return bool(left & {match_key(p) for p in costar_pieces(b)})


def _same_from_evidence(evidence: Mapping[str, CastEvidence]) -> Callable[[str, str], bool]:
    """聚合结果里没有引擎的 ``_Matcher``: 按 ``match_key``, 或两个写法出现在同一个人的来源里认同一人."""
    people = [{match_key(n) for n in (e.person, *(i.written for i in e.listings))} for e in evidence.values()]

    def same(a: str, b: str) -> bool:
        if _same_by_match_key(a, b):
            return True
        left, right = match_key(a), match_key(b)
        return any(left in names and right in names for names in people)

    return same


def signals_from_result(
    result: AggregateResult,
    *,
    counter: Mapping[str, Sequence[CoverageGap]] | None = None,
    adopted: Sequence[str] = (),
    revoked: Sequence[str] = (),
    same_person: Callable[[str, str], bool] | None = None,
) -> CastSignals:
    """从聚合结果取信号. 纯函数. ``adopted`` 缺省取 ``result.adopted_costars``."""
    return CastSignals(
        evidence=result.cast_evidence,
        costars=result.costars,
        merge_warnings=result.warnings,
        field_notes=result.field_notes.get(str(MetadataField.ACTORS), []),
        rescue_notes=result.rescue_notes,
        agreed_cast=result.agreed_cast,
        counter=counter or {},
        excluded_sources=[str(item["site"]) for item in result.excluded_sources],
        adopted=adopted or result.adopted_costars,
        revoked=revoked,
        same_person=same_person or _same_from_evidence(result.cast_evidence),
    )


class _Person:
    """一条变动里这个人能查到的全部信号."""

    def __init__(self, change: CastChange, signals: CastSignals) -> None:
        self.change = change
        self.signals = signals
        self.same = signals.same_person or _same_by_match_key
        self.names = tuple(n for n in (change.person, change.person_before) if n)
        self.evidence: CastEvidence | None = None
        for name in self.names:
            self.evidence = lookup(signals.evidence, name, actor_id=change.actor_id, same_person=self.same)
            if self.evidence is not None:
                break
        by_name = [e for e in signals.costars if self.is_her(str(e["name"]))]
        self.entries = by_name or [
            e for e in signals.costars if any(self.is_her(w) for w in (e.get("written") or {}).values())
        ]
        self.gaps: tuple[CoverageGap, ...] = next(
            (tuple(gaps) for name, gaps in signals.counter.items() if self.is_her(name)), ()
        )

    def is_her(self, name: str) -> bool:
        return any(self.same(name, mine) for mine in self.names)

    def among(self, names: Sequence[str]) -> bool:
        return any(self.is_her(n) for n in names)

    def warned(self, prefix: str) -> tuple[str, str] | None:
        """合并警告 ``prefix:名字[:全名]`` 点到她的那条: (原文, 第二段)."""
        for text in self.signals.merge_warnings:
            head, _, rest = text.partition(":")
            if head != prefix:
                continue
            name, _, other = rest.partition(":")
            if self.is_her(name):
                return text, other
        return None

    def sites(self, entry: Mapping[str, Any] | None = None) -> list[str]:
        if self.evidence is not None and self.evidence.listings:
            return list(self.evidence.supporters)
        return list((entry or {}).get("sources") or ())

    def groups(self, entry: Mapping[str, Any] | None = None) -> list[str]:
        if self.evidence is not None and self.evidence.listings:
            return list(self.evidence.groups)
        return list((entry or {}).get("groups") or ())

    def counter_text(self) -> str:
        return "；".join(
            f"{g.site} 资料页覆盖本片发行日（{g.low or '?'} 至 {g.high or '?'}）而没有本片" for g in self.gaps
        )

    def explanation(
        self,
        reason: Reason,
        signal: str | None,
        *,
        entry: Mapping[str, Any] | None = None,
        template: str | None = None,
        detail: str = "",
    ) -> Explanation:
        sites = self.sites(entry)
        pages = [p.site for p in self.evidence.pages] if self.evidence is not None else []
        if not pages and entry is not None and reason is Reason.PROFILE_BACKED:
            pages = list(entry.get("sources") or ())
        written = ""
        if self.evidence is not None and self.evidence.listings:
            written = self.evidence.listings[0].written
        costar = self.change.costar
        values: dict[str, Any] = {
            "person": self.change.person,
            "person_before": self.change.person_before,
            "n": len(self.groups(entry)),
            "sites": "、".join(sites),
            "pages": "、".join(dict.fromkeys(pages)),
            "written": written,
            "counter": self.counter_text() or (entry or {}).get("basis") or "",
            "detail": detail or (entry or {}).get("basis") or (signal or ""),
            "decided_by": self.change.decided_by,
            "status_before": costar.status_before if costar else None,
            "status_after": costar.status_after if costar else None,
        }
        if template is None:
            return Explanation(reason, render_reason_text(reason, **values), signal)
        return Explanation(reason, template.format_map({k: v or "" for k, v in values.items()}), signal)

    def unexplained(self) -> Explanation:
        seen = (
            f"sites={','.join(self.sites())};"
            f"costars={','.join(f'{e.get("status")}/{e.get("reason")}' for e in self.entries)}"
        )
        return self.explanation(Reason.UNEXPLAINED, seen)


def _explain_costar_status(her: _Person) -> Explanation:
    decided = her.among(her.signals.adopted) or her.among(her.signals.revoked)
    reason = Reason.COSTAR_DECIDED if decided else Reason.COSTAR_RECOMPUTED
    costar = her.change.costar
    after = costar.reason_after if costar else None
    detail = (costar.basis or after or "") if costar else ""
    return her.explanation(reason, after, detail=detail)


def _explain_added(her: _Person) -> Explanation:
    if her.change.change is ChangeKind.RENAMED:
        for text in her.signals.merge_warnings:
            head, _, rest = text.partition(":")
            if head == "official_cast_renamed" and her.is_her(rest.partition("->")[2]):
                return her.explanation(Reason.OFFICIAL_CAST, text)
    if her.among(her.signals.adopted):
        return her.explanation(Reason.COSTAR_ADOPTED, "adopted")
    for entry in her.entries:
        code = entry.get("reason")
        status = str(entry.get("status"))
        if status != "adopted" and not (status == "pending" and code == "page_unmatched_listed"):
            continue
        if code is None:
            return her.explanation(Reason.MULTI_SOURCE, "adopted", entry=entry)
        reason = COSTAR_ADD_REASONS.get(str(code))
        if reason is None:
            return her.unexplained()
        if reason is Reason.SINGLE_SOURCE and len(her.groups(entry)) > 1:
            reason = Reason.MULTI_SOURCE
        return her.explanation(reason, str(code), entry=entry)
    if warned := her.warned("official_cast_added"):
        return her.explanation(Reason.OFFICIAL_CAST, warned[0])
    if any(her.among(names) for names in her.signals.agreed_cast):
        return her.explanation(Reason.AGREED_CAST, "agreed_cast")
    listings = her.evidence.listings if her.evidence is not None else ()
    if not listings:
        return her.unexplained()
    mine = {writing_key(p) for p in costar_pieces(her.change.person)}
    if not any(mine & {writing_key(p) for p in costar_pieces(item.written)} for item in listings):
        return her.explanation(Reason.ALIAS_MAPPED, f"written:{listings[0].written}")
    if len(her.groups()) > 1:
        return her.explanation(Reason.MULTI_SOURCE, "groups")
    template = (
        "只有 {sites} 列了{person}，按单一来源采用；有资料页覆盖本片发行日而没有本片（{counter}）" if her.gaps else None
    )
    return her.explanation(Reason.SINGLE_SOURCE, "groups", template=template)


def _explain_removed(her: _Person) -> Explanation:
    signals = her.signals
    if her.among(signals.revoked):
        return her.explanation(Reason.COSTAR_REVOKED, "revoked")
    for note in signals.field_notes:
        if note.startswith(_MALE_REMOVED) and her.among(note.removeprefix(_MALE_REMOVED).split("、")):
            return her.explanation(Reason.MALE_REMOVED, note)
    if warned := her.warned("short_name_held"):
        return her.explanation(Reason.SHORT_NAME_HELD, warned[0])
    if warned := her.warned("official_count_held"):
        return her.explanation(Reason.OFFICIAL_COUNT_HELD, warned[0])
    if warned := her.warned("short_name_duplicate"):
        return her.explanation(Reason.MERGED_DUPLICATE, warned[0], detail=warned[1])
    if warned := her.warned("javlibrary_simplified"):
        template = "「{person}」是 javlibrary 的简体写法，没有别的来源和演员库作证，没有进名单"
        return her.explanation(Reason.MERGED_DUPLICATE, warned[0], template=template)
    if warned := her.warned("official_cast_removed"):
        template = "官方出演者栏没列{person}，非官方的独立来源不够，从名单去掉"
        return her.explanation(Reason.SINGLE_SOURCE_SCREENED, warned[0], template=template)
    for text in signals.merge_warnings:
        head, _, rest = text.partition(":")
        old, _, new = rest.partition("->")
        if head == "official_cast_renamed" and her.is_her(old):
            return her.explanation(Reason.MERGED_DUPLICATE, text, detail=new)
    for entry in her.entries:
        code = str(entry.get("reason"))
        if str(entry.get("status")) not in ("pending", "withdrawn"):
            continue
        reason = COSTAR_REMOVE_REASONS.get(code)
        if reason is None:
            continue
        template = _REMOVE_TEXT.get(code)
        screened = template is None and reason is Reason.SINGLE_SOURCE_SCREENED
        if screened and (code in _HELD_ANY_GROUPS or len(her.groups(entry)) != 1):
            template = _HELD_NOT_SINGLE
        return her.explanation(reason, code, entry=entry, template=template)
    if her.gaps:
        return her.explanation(Reason.PAGE_COUNTER, "coverage_gap")
    listings = her.evidence.listings if her.evidence is not None else ()
    excluded = set(signals.excluded_sources)
    if listings and all(item.site.split(":", 1)[0] in excluded for item in listings):
        return her.explanation(Reason.IDENTITY_EXCLUDED_SOURCE, "excluded_sources")
    if not listings and (signals.evidence or signals.costars):
        return her.explanation(Reason.NO_SOURCE_LISTS, "no_listing")
    return her.unexplained()


def explain(change: CastChange, signals: CastSignals) -> Explanation:
    """一条变动的原因码与中文一句话. 纯函数, 不改名单."""
    return _explain(_Person(change, signals))


def _explain(her: _Person) -> Explanation:
    match her.change.change:
        case ChangeKind.COSTAR_STATUS:
            return _explain_costar_status(her)
        case ChangeKind.REMOVED:
            return _explain_removed(her)
        case _:
            return _explain_added(her)


def annotate_all(changes: Sequence[CastChange], signals: CastSignals) -> list[CastChange]:
    """给每条变动补 ``reason`` / ``reason_text`` / ``signal`` / ``listings`` / ``pages`` / ``counter`` / ``evidence_from``
    (``dataclasses.replace``), 其余字段不动. 补记 (S4) 直接用."""
    out: list[CastChange] = []
    for change in changes:
        her = _Person(change, signals)
        reason, text, signal = _explain(her)
        out.append(
            replace(
                change,
                reason=reason,
                reason_text=text,
                signal=signal,
                listings=her.evidence.listings if her.evidence is not None else change.listings,
                pages=her.evidence.pages if her.evidence is not None else change.pages,
                counter=her.gaps or change.counter,
                evidence_from=tuple(dict.fromkeys((*change.evidence_from, *signals.evidence_from))),
            )
        )
    return out


def annotate_from_result(
    changes: Sequence[CastChange],
    *,
    result: AggregateResult,
    counter: Mapping[str, Sequence[CoverageGap]] | None = None,
    adopted: Sequence[str] = (),
    revoked: Sequence[str] = (),
    same_person: Callable[[str, str], bool] | None = None,
) -> list[CastChange]:
    """``signals_from_result`` + ``annotate_all``. 刮削处用 ``functools.partial(annotate_from_result, result=..., counter=...)``
    当 ``CastWrite.annotate``, 只在 store 真要写时才调, 信号一批只建一次."""
    signals = signals_from_result(result, counter=counter, adopted=adopted, revoked=revoked, same_person=same_person)
    return annotate_all(changes, signals)


__all__ = [
    "COSTAR_ADD_REASONS",
    "COSTAR_REMOVE_REASONS",
    "CastSignals",
    "Explanation",
    "annotate_all",
    "annotate_from_result",
    "explain",
    "signals_from_result",
]
