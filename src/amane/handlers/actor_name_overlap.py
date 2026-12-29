"""(fork) 现名拿不准的演员提待审 (清单 B-07, 用户 12-27): 不改名, 由人看.

两种: 几个名字的使用时间重叠 (是不是把几个人并成了一个); 本来要改名但被保护拦下或按新名再算出现重叠 (``CurrentName.doubt``).
两种共用一行待审 (``NAME_OVERLAP_FIELD``).

时间段的算法见 ``aggregate/latest_stage_name.py`` 第 0 条; 输入与 ``StageNameUpdater.latest_name`` 同一口径.
"""

from __future__ import annotations

from ..aggregate.actor_second_evidence import trusted_snapshots
from ..aggregate.latest_stage_name import (
    CurrentName,
    NamePeriod,
    lone_overlap_work,
    name_usage,
    overlapping_periods,
)
from ..config.manager import HotSettings
from ..crawlers.actor import ActorMetadata
from ..db.actor_person import locked_fields_of
from ..db.models import Actor, ActorFieldReviewKind, FacetKind
from ..db.repos.actor_field_reviews import NAME_OVERLAP_FIELD, ActorFieldReviewDraft
from ..db.repository import Repository
from ..enums import ActorField, SiteName
from .actor_stage_name import StageNameUpdater
from .actor_work_index import names_unjudgeable, work_index

__all__ = ["doubt_draft", "overlap_draft", "record_name_overlap"]


def overlap_draft(periods: list[NamePeriod], display: str) -> ActorFieldReviewDraft | None:
    """有重叠时的待审行; 没有时 ``None``."""
    pairs = overlapping_periods(periods)
    if not pairs:
        return None
    named = dict.fromkeys(p.name for pair in pairs for p in pair)
    why = "; ".join(f"{a.describe()} 与 {b.describe()} 重叠" for a, b in pairs)
    return ActorFieldReviewDraft(
        field=NAME_OVERLAP_FIELD,
        kind=ActorFieldReviewKind.CONFLICT,
        candidates={name: [] for name in named},
        kept_value=display,
        reason=f"单人作品上几个名字的使用时间重叠, 没有改名, 可能把几个人合并成了一个: {why}",
    )


def doubt_draft(decided: CurrentName, display: str) -> ActorFieldReviewDraft:
    return ActorFieldReviewDraft(
        field=NAME_OVERLAP_FIELD,
        kind=ActorFieldReviewKind.CONFLICT,
        candidates={display: [], decided.other: []},
        kept_value=display,
        reason=decided.doubt,
    )


async def _held_draft(repo: Repository, actor: Actor, sougouwiki: ActorMetadata | None) -> ActorFieldReviewDraft | None:
    """与改名同一口径算一遍; 拿不准 (保持现名) 时的待审行. 用户钉住现名、或判过这两个名字不是同一人的不提."""
    decided = await StageNameUpdater(repo, HotSettings()).latest_name(actor, sougouwiki)
    if decided is None or not decided.doubt:
        return None
    if await repo.facet_name_pinned(FacetKind.ACTOR, actor.name):
        return None
    wanted = frozenset({actor.name, decided.other})
    if any(wanted <= known for known in await repo.list_facet_dedup_declined(FacetKind.ACTOR)):
        return None
    return doubt_draft(decided, actor.name)


async def record_name_overlap(repo: Repository, actor_id: int, sougouwiki: ActorMetadata | None) -> None:
    """按库里现状记 / 撤这位演员的现名待审. 别名被锁 (用户定过名字) 的不提. 作品索引读不到时原样不动."""
    if await names_unjudgeable(actor_id=actor_id):
        return
    actor = await repo.get_actor(actor_id)
    if actor is None:
        return
    draft = None
    if ActorField.ALIASES not in locked_fields_of(actor):
        records = await repo.list_actor_identity_records(actor_id)
        snapshots = trusted_snapshots(actor.raw, {r.site: r.status for r in records})
        meta = sougouwiki if sougouwiki is not None else ActorMetadata()
        snapshots.pop(str(SiteName.SOUGOUWIKI), None)
        credits = await repo.get_actor_name_credits(actor_id)
        index = await work_index(repo)
        if lone_overlap_work(snapshots, meta, actor.name, credits, index) is None:  # 只由一部片造成的重叠放过
            draft = overlap_draft(name_usage(snapshots, meta, actor.name, credits, index, presales=True), actor.name)
        if draft is None:
            draft = await _held_draft(repo, actor, sougouwiki)
    await repo.save_actor_name_overlap_review(actor_id, draft)
