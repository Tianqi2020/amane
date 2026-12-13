"""ACTOR_DUP_MERGE (台账 Q185): 演员库里同一个人的两条实体, 按资料站 id 核对.

判定在 ``aggregate/actor_dup.py`` (强证据 = 至少两个独立站点组的 id 一致且无矛盾; 其余是弱证据, 只记待审).
记录用现有的重名查重审核行 (``facet_dedup_reviews``, ``source=site_id``): 强证据合并后记一条 ``auto_merged`` (审核页可撤销),
弱证据记一条 ``pending`` (审核页人工确认或驳回; 驳回 / 撤销过的名字集合之后不再提). 合并走现有的演员合并路径
(``Repository.merge_facet_group`` -> ``merge_link_facets``): 保留双方别名、影片关联改指主实体、人物字段填空、源标签与收藏并入.
被并掉的一方在合并前整行存档 (``raw_archive``, ``merge_discarded``); 同站内容不同的快照由合并路径自己存档.

只手动提交, 不挂定时. 预演 (``dry_run``) 不写库、不存档、不排任何任务.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from ..aggregate.actor_dup import ActorDupInput, DupGroup, Verdict, judge_actor_duplicates
from ..db.models import FacetDedupSource, FacetDedupStatus, FacetKind, TaskType
from ..db.raw_archive import REASON_MERGE_DISCARDED, archive_snapshot
from ..db.repo_types import FacetGroupDraft
from ..observability.recorder import get_task_id
from .models import ActorDupGroupItem, ActorDupMember, ActorDupMergePayload, ActorDupMergeResult
from .nfo_field_sync import nfo_sync_payload
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from collections.abc import Mapping

    from ..config import HotSettings
    from ..db.repository import Repository

logger = structlog.get_logger()

__all__ = ["ActorDupMergeHandler"]

_RESULT_GROUP_LIMIT = 500
"""任务结果里最多带多少组明细 (计数照实统计)."""


class ActorDupMergeHandler(TaskHandler[ActorDupMergePayload, ActorDupMergeResult]):
    def __init__(self, repo: Repository, hot: HotSettings) -> None:
        super().__init__(payload_t=ActorDupMergePayload, result_t=ActorDupMergeResult)
        self._repo = repo
        self._hot = hot

    async def handle(self, payload: ActorDupMergePayload) -> TaskResult[ActorDupMergeResult]:
        inputs = await self._repo.list_actor_dup_inputs()
        by_id = {a.id: a for a in inputs}
        groups = judge_actor_duplicates(inputs)
        declined = await self._repo.list_facet_dedup_declined(FacetKind.ACTOR)
        result = ActorDupMergeResult(dry_run=payload.dry_run, actors_checked=len(inputs))
        total = len(groups)
        for index, group in enumerate(groups):
            await self.report_progress(index, total, "actor_dup_merge")
            group = self._demote_if_locked(group, by_id)
            if group.verdict is Verdict.STRONG:
                result.strong += 1
            else:
                result.weak += 1
            names = [by_id[m].name for m in group.members]
            item = self._item(group, by_id)
            if any(frozenset(names) <= known for known in declined):
                item.action = "none"
                item.outcome = None if payload.dry_run else "declined"
                result.declined += 0 if payload.dry_run else 1
            elif not payload.dry_run:
                await self._execute(group, by_id, names, item, result)
            if len(result.groups) < _RESULT_GROUP_LIMIT:
                result.groups.append(item)
        await self.report_progress(total, total, "actor_dup_merge")
        logger.info(
            "actor dup merge done",
            dry_run=payload.dry_run,
            strong=result.strong,
            weak=result.weak,
            merged_actors=result.merged_actors,
            pending_added=result.pending_added,
        )
        return TaskResult(success=True, result=result)

    @staticmethod
    def _demote_if_locked(group: DupGroup, by_id: Mapping[int, ActorDupInput]) -> DupGroup:
        """主实体的别名被锁时合并改不了别名 (要并入对方的名字): 不自动合并, 转待审."""
        if group.verdict is Verdict.STRONG and by_id[group.primary].aliases_locked:
            return DupGroup(
                Verdict.WEAK,
                group.members,
                group.primary,
                evidence=group.evidence,
                weak_reasons=["强证据, 但主实体的别名已锁定, 不自动合并"],
                agree_groups=group.agree_groups,
            )
        return group

    @staticmethod
    def _item(group: DupGroup, by_id: Mapping[int, ActorDupInput]) -> ActorDupGroupItem:
        def member(i: int) -> ActorDupMember:
            return ActorDupMember(id=i, name=by_id[i].name, films=len(by_id[i].films))

        strong = group.verdict is Verdict.STRONG
        return ActorDupGroupItem(
            verdict="strong" if strong else "weak",
            action="merge" if strong else "pending",
            primary=member(group.primary),
            sources=[member(i) for i in group.sources],
            evidence=list(group.evidence),
            reasons=list(group.weak_reasons),
        )

    @staticmethod
    def _draft(group: DupGroup, by_id: Mapping[int, ActorDupInput], names: list[str]) -> FacetGroupDraft:
        primary = by_id[group.primary]
        if group.verdict is Verdict.STRONG:
            why = (
                f"站点 id 核对 (Q185): 强证据 (独立站点组 {', '.join(group.agree_groups)} 一致, 无矛盾); "
                f"主实体 {primary.name} (id {primary.id}, 影片数多者, 打平取 id 小者). "
            )
        else:
            why = f"站点 id 核对 (Q185): 弱证据, 待人工确认 ({'; '.join(group.weak_reasons)}). "
        reason = why + "依据: " + "; ".join(group.evidence)
        return FacetGroupDraft(
            kind=FacetKind.ACTOR,
            names=names,
            suggested_canonical=primary.name,
            reason=reason,
            source=FacetDedupSource.SITE_ID,
        )

    async def _execute(
        self,
        group: DupGroup,
        by_id: Mapping[int, ActorDupInput],
        names: list[str],
        item: ActorDupGroupItem,
        result: ActorDupMergeResult,
    ) -> None:
        draft = self._draft(group, by_id, names)
        if group.verdict is not Verdict.STRONG:
            added = await self._repo.add_pending_facet_dedup(draft)
            if added is not None:
                item.outcome = "pending_added"
                result.pending_added += 1
            else:
                item.outcome = "pending_exists"
            return
        primary = by_id[group.primary]
        # 被并掉的一方整行存档 (合并后这行就没了); 同站内容不同的快照由合并路径自己存档.
        for source_id in group.sources:
            await self._archive_source(source_id, primary)
        merged = await self._repo.merge_facet_group(
            FacetKind.ACTOR, names, primary.name, review=(draft, FacetDedupStatus.AUTO_MERGED)
        )
        if merged is None:
            item.outcome = "stale"
            result.stale += 1
            return
        item.outcome = "merged"
        result.merged_groups += 1
        result.merged_actors += len(group.sources)
        if self._hot.facet_dedup.sync_nfo:
            sync = nfo_sync_payload(merged.change.renames, merged.change.metadata_ids)
            if sync is not None:
                await self._repo.create_task(TaskType.NFO_FIELD_SYNC, sync, priority=-1)
                result.nfo_sync_tasks += 1

    async def _archive_source(self, source_id: int, target: ActorDupInput) -> None:
        actor = await self._repo.get_actor(source_id)
        if actor is None:
            return
        aliases = await self._repo.get_actor_aliases(source_id)
        archive_snapshot(
            kind="actor",
            subject_id=actor.id,
            subject=actor.name,
            site="actor_row",
            reason=REASON_MERGE_DISCARDED,
            payload={**actor.model_dump(mode="json"), "aliases": aliases},
            task_id=get_task_id(),
            extra={"target_id": target.id, "target_name": target.name, "by": "actor_dup_merge"},
        )
