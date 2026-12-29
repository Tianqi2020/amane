"""(fork) 几个名字的使用时间重叠的演员提待审 (清单 B-07, 用户 12-27): 不改名, 由人看是不是把几个人并成了一个.

时间段的算法见 ``aggregate/latest_stage_name.py`` 第 0 条; 输入与 ``StageNameUpdater.latest_name`` 同一口径.
"""

from __future__ import annotations

from ..aggregate.actor_second_evidence import trusted_snapshots
from ..aggregate.latest_stage_name import NamePeriod, lone_overlap_work, name_usage, overlapping_periods
from ..crawlers.actor import ActorMetadata
from ..db.actor_person import locked_fields_of
from ..db.models import ActorFieldReviewKind
from ..db.repos.actor_field_reviews import NAME_OVERLAP_FIELD, ActorFieldReviewDraft
from ..db.repository import Repository
from ..enums import ActorField, SiteName
from .actor_work_index import names_unjudgeable, work_index

__all__ = ["overlap_draft", "record_name_overlap"]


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


async def record_name_overlap(repo: Repository, actor_id: int, sougouwiki: ActorMetadata | None) -> None:
    """按库里现状记 / 撤这位演员的重叠待审. 别名被锁 (用户定过名字) 的不提. 作品索引读不到时原样不动."""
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
    await repo.save_actor_name_overlap_review(actor_id, draft)
