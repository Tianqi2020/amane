"""第一层回填的只读查询: 逐页读 ``metadata.raw`` 与保留下来的 SCRAPE 任务记录. 不写库."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlmodel import col, select

from ..models import Metadata, Task, TaskStatus, TaskType
from .base import RepositoryMixinBase


@dataclass(frozen=True, slots=True)
class BackfillMetadataRow:
    id: int
    number: str
    updated_at: datetime
    raw: dict[str, dict[str, Any]]


@dataclass(frozen=True, slots=True)
class BackfillTaskRow:
    id: int
    created_at: datetime
    started_at: datetime | None
    payload: dict[str, Any]
    result: dict[str, Any] | None


class SourcesBackfillRepoMixin(RepositoryMixinBase):
    async def count_metadata_rows(self) -> int:
        async with self._session() as session:
            from sqlalchemy import func

            return int((await session.exec(select(func.count()).select_from(Metadata))).one())

    async def list_backfill_metadata(self, after_id: int, limit: int) -> list[BackfillMetadataRow]:
        """``id`` 大于 ``after_id`` 的影片, 按 id 升序一页; 只取回填要用的列."""
        async with self._session() as session:
            stmt = (
                select(Metadata.id, Metadata.number, Metadata.updated_at, Metadata.raw)
                .where(col(Metadata.id) > after_id)
                .order_by(col(Metadata.id))
                .limit(limit)
            )
            rows = (await session.exec(stmt)).all()
        return [BackfillMetadataRow(int(r[0]), r[1], r[2], dict(r[3] or {})) for r in rows if r[0] is not None]

    async def list_done_scrape_tasks(self, after_id: int, limit: int) -> list[BackfillTaskRow]:
        """状态为 DONE 的 SCRAPE 任务, ``id`` 大于 ``after_id``, 按 id 升序一页."""
        async with self._session() as session:
            stmt = (
                select(Task)
                .where(col(Task.type) == TaskType.SCRAPE, col(Task.status) == TaskStatus.DONE, col(Task.id) > after_id)
                .order_by(col(Task.id))
                .limit(limit)
            )
            rows = (await session.exec(stmt)).all()
        return [
            BackfillTaskRow(int(t.id), t.created_at, t.started_at, dict(t.payload or {}), t.result)
            for t in rows
            if t.id is not None
        ]
