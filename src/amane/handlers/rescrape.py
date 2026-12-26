"""按 updated_at 选取目标并扇出刮削. Metadata / Actor 各自判定."""

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from ..db import ActorSortField, TaskType
from ..db.models import MetadataSortField, SortOrder
from .models import (
    ActorScrapePayload,
    CacheKind,
    RescrapePayload,
    RescrapeResult,
    RescrapeTarget,
    ScrapePayload,
)
from .protocol import FollowupTask, TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..db.repository import Repository

_USE_CACHE = {CacheKind.metadata, CacheKind.trans}


class RescrapeHandler(TaskHandler[RescrapePayload, RescrapeResult]):
    def __init__(self, repo: Repository) -> None:
        super().__init__(payload_t=RescrapePayload, result_t=RescrapeResult)
        self._repo = repo

    async def handle(self, payload: RescrapePayload) -> TaskResult[RescrapeResult]:
        updated_before = (
            datetime.now(UTC) - timedelta(days=payload.min_age_days) if payload.min_age_days is not None else None
        )
        followups: list[FollowupTask] = []
        metadata_count = 0
        actor_count = 0

        held = 0
        if RescrapeTarget.metadata in payload.targets:
            meta_followups, held = await self._metadata_followups(payload.limit, updated_before)
            metadata_count = len(meta_followups)
            followups.extend(meta_followups)

        if RescrapeTarget.actor in payload.targets:
            actor_followups = await self._actor_followups(payload.limit, updated_before)
            actor_count = len(actor_followups)
            followups.extend(actor_followups)

        return TaskResult(
            success=True,
            result=RescrapeResult(
                submitted=metadata_count + actor_count, metadata=metadata_count, actors=actor_count, held=held
            ),
            followups=followups,
        )

    async def _metadata_followups(self, limit: int, updated_before: datetime | None) -> tuple[list[FollowupTask], int]:
        items, _ = await self._repo.list_metadata(
            sort_by=MetadataSortField.UPDATED_AT,
            order=SortOrder.ASC,
            limit=limit,
            updated_before=updated_before,
        )
        identified = [(m, m.id) for m in items if m.id is not None]
        held = await self._repo.held_numbers([m.number for m, _ in identified])  # (fork) 暂停处理的不排
        total = len(identified)
        identified = [(m, i) for m, i in identified if m.number not in held]
        skipped = total - len(identified)
        if not identified:
            return [], skipped

        return [
            FollowupTask(
                key=f"scrape:{meta_id}",
                task_type=TaskType.SCRAPE,
                payload=ScrapePayload(
                    number=meta.number,
                    content_type=meta.content_type,
                    use_cache=_USE_CACHE,
                    variant=meta.variant,
                    no_organize=True,  # (fork) 自动排的不带整理
                ).model_dump(mode="json"),
                priority=-1,
            )
            for meta, meta_id in identified
        ], skipped

    async def _actor_followups(self, limit: int, updated_before: datetime | None) -> list[FollowupTask]:
        actors = await self._repo.list_actors(
            sort_by=ActorSortField.UPDATED_AT,
            limit=limit,
            updated_before=updated_before,
        )
        return [
            FollowupTask(
                key=f"actor-scrape:{actor_id}",
                task_type=TaskType.ACTOR_SCRAPE,
                payload=ActorScrapePayload(actor_id=actor_id, use_cache=_USE_CACHE, no_organize=True).model_dump(
                    mode="json"
                ),
                priority=-1,
            )
            for actor_id in (actor.id for actor in actors)
            if actor_id is not None
        ]
