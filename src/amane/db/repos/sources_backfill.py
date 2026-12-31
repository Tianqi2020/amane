"""第一层回填的只读查询: 逐页读 ``metadata.raw`` 与保留下来的 SCRAPE 任务记录. 不写库."""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func
from sqlmodel import col, select

from ..models import Actor, Metadata, Resource, ScrapeProvenance, Task, TaskStatus, TaskType
from .base import RepositoryMixinBase, chunks


@dataclass(frozen=True, slots=True)
class BackfillMetadataRow:
    id: int
    number: str
    updated_at: datetime
    raw: dict[str, dict[str, Any]]


@dataclass(frozen=True, slots=True)
class TranslationCandidateRow:
    id: int
    number: str
    variant: str
    title: str | None
    plot: str | None
    tags: list[str]
    model: str | None = None
    """刮削来历里翻译阶段记的模型名 (只读 ``$.translate.\"llm.model\"`` 这一个键); 没有来历为空."""


@dataclass(frozen=True, slots=True)
class BackfillTaskRow:
    id: int
    created_at: datetime
    started_at: datetime | None
    payload: dict[str, Any]
    result: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class BackfillResourceRow:
    id: int
    url: str
    content_hash: str | None
    size: int | None
    mime_type: str | None
    meta: dict[str, Any]
    downloaded_at: datetime


@dataclass(frozen=True, slots=True)
class BackfillWindowRow:
    id: int
    type: str
    started_at: datetime | None
    finished_at: datetime | None
    result: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class BackfillActorRow:
    id: int
    raw: dict[str, Any]


@dataclass(frozen=True, slots=True)
class RecheckContext:
    """重查 r18dev 时按刮削的方式构造查询用的线索: 版本、发行日期, 以及条目已有的片商 / 发行商 / 演员 / 标题 (日常刮削没有旧 NFO 时的提示就取这些)."""

    variant: str = ""
    release: str | None = None
    studio: str | None = None
    publisher: str | None = None
    actors: tuple[str, ...] = ()
    title: str | None = None


class SourcesBackfillRepoMixin(RepositoryMixinBase):
    async def count_metadata_rows(self) -> int:
        async with self._session() as session:
            return int((await session.exec(select(func.count()).select_from(Metadata))).one())

    async def list_backfill_metadata(
        self, after_id: int, limit: int, ids: Collection[int] | None = None
    ) -> list[BackfillMetadataRow]:
        """``id`` 大于 ``after_id`` 的影片, 按 id 升序一页; 只取回填要用的列. ``ids`` 非空时只取这些影片."""
        async with self._session() as session:
            stmt = select(Metadata.id, Metadata.number, Metadata.updated_at, Metadata.raw).where(
                col(Metadata.id) > after_id
            )
            stmt = stmt.order_by(col(Metadata.id))
            if ids:
                rows: list[Any] = []
                for part in chunks(sorted(i for i in set(ids) if i > after_id)):  # 批按 id 升序, 凑够一页就停
                    rows.extend((await session.exec(stmt.where(col(Metadata.id).in_(part)).limit(limit))).all())
                    if len(rows) >= limit:
                        break
                rows = rows[:limit]
            else:
                rows = list((await session.exec(stmt.limit(limit))).all())
        return [BackfillMetadataRow(int(r[0]), r[1], r[2], dict(r[3] or {})) for r in rows if r[0] is not None]

    async def recheck_context(self, ids: Collection[int]) -> dict[int, RecheckContext]:
        """影片 id -> 重查 r18dev 用的线索 (版本、发行日期、片商、发行商、演员、标题), 与日常刮削的提示取值一致."""
        wanted = list(ids)
        if not wanted:
            return {}
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(Metadata.id, Metadata.variant, Metadata.release, Metadata.studio).where(
                        col(Metadata.id).in_(wanted)
                    )
                )
            ).all()
            extra = {
                int(r[0]): r
                for r in (
                    await session.exec(
                        select(Metadata.id, Metadata.publisher, Metadata.actors, Metadata.title).where(
                            col(Metadata.id).in_(wanted)
                        )
                    )
                ).all()
                if r[0] is not None
            }
        out: dict[int, RecheckContext] = {}
        for r in rows:
            if r[0] is None:
                continue
            more = extra.get(int(r[0]))
            out[int(r[0])] = RecheckContext(
                variant=r[1] or "",
                release=r[2],
                studio=r[3],
                publisher=more[1] if more else None,
                actors=tuple(more[2] or ()) if more else (),
                title=more[3] if more else None,
            )
        return out

    async def list_translation_candidates(self, after_id: int, limit: int) -> list[TranslationCandidateRow]:
        """``id`` 大于 ``after_id`` 的影片的标题 / 简介 / 标签 (第二层译文补记用), 按 id 升序一页."""
        async with self._session() as session:
            head = (
                await session.exec(
                    select(Metadata.id, Metadata.number, Metadata.variant, Metadata.title)
                    .where(col(Metadata.id) > after_id)
                    .order_by(col(Metadata.id))
                    .limit(limit)
                )
            ).all()  # sqlmodel 的 select 最多 4 列: 其余两列按 id 另取
            ids = [int(r[0]) for r in head if r[0] is not None]
            models: dict[int, str] = {
                int(r[0]): str(r[1])
                for r in (
                    await session.exec(
                        select(
                            ScrapeProvenance.metadata_id,
                            func.json_extract(col(ScrapeProvenance.values), '$.translate."llm.model"'),
                        ).where(col(ScrapeProvenance.metadata_id).in_(ids))
                    )
                ).all()
                if r[1]
            }
            rest = (
                {
                    int(r[0]): (r[1], r[2])
                    for r in (
                        await session.exec(
                            select(Metadata.id, Metadata.plot, Metadata.tags).where(col(Metadata.id).in_(ids))
                        )
                    ).all()
                    if r[0] is not None
                }
                if ids
                else {}
            )
        return [
            TranslationCandidateRow(
                int(r[0]),
                r[1],
                r[2] or "",
                r[3],
                rest.get(int(r[0]), (None, None))[0],
                list(rest.get(int(r[0]), (None, None))[1] or []),
                models.get(int(r[0])),
            )
            for r in head
            if r[0] is not None
        ]

    async def legacy_nfo_stages(self, metadata_ids: Collection[int]) -> dict[int, tuple[datetime, int | None]]:
        """这些影片的刮削来历里 ``legacy_nfo`` 阶段的 (时间, 任务号); 没有该阶段的不在结果里. 只读 ``stages``, 不碰 ``values``."""
        if not metadata_ids:
            return {}
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(ScrapeProvenance.metadata_id, ScrapeProvenance.stages).where(
                        col(ScrapeProvenance.metadata_id).in_(list(metadata_ids))
                    )
                )
            ).all()
        out: dict[int, tuple[datetime, int | None]] = {}
        for metadata_id, stages in rows:
            entry = (stages or {}).get("legacy_nfo")
            if not isinstance(entry, dict) or not isinstance(entry.get("at"), str):
                continue
            try:
                at = datetime.fromisoformat(entry["at"])
            except ValueError:
                continue
            task_id = entry.get("task_id")
            out[int(metadata_id)] = (
                at if at.tzinfo else at.replace(tzinfo=UTC),
                task_id if isinstance(task_id, int) else None,
            )
        return out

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

    async def count_resource_rows(self) -> int:
        async with self._session() as session:
            return int((await session.exec(select(func.count()).select_from(Resource))).one())

    async def list_backfill_resources(self, after_id: int, limit: int) -> list[BackfillResourceRow]:
        """``id`` 大于 ``after_id`` 的资源行 (``derived:`` 与非 http(s) 网址除外), 按 id 升序一页; 只取回填要用的列."""
        async with self._session() as session:
            stmt = select(Resource).where(col(Resource.id) > after_id).order_by(col(Resource.id)).limit(limit)
            rows = (await session.exec(stmt)).all()
        return [
            BackfillResourceRow(r.id, r.url, r.content_hash, r.size, r.mime_type, dict(r.meta or {}), r.downloaded_at)
            for r in rows
            if r.id is not None and r.url.startswith(("http://", "https://"))
        ]

    async def list_backfill_actors(self, after_id: int, limit: int) -> list[BackfillActorRow]:
        """``id`` 大于 ``after_id`` 的演员 (只用 id 与 ``raw``), 按 id 升序一页."""
        async with self._session() as session:
            stmt = select(Actor).where(col(Actor.id) > after_id).order_by(col(Actor.id)).limit(limit)
            rows = (await session.exec(stmt)).all()
        return [BackfillActorRow(a.id, dict(a.raw or {})) for a in rows if a.id is not None]

    async def list_done_task_windows(
        self, after_id: int, limit: int, types: tuple[str, ...]
    ) -> list[BackfillWindowRow]:
        """状态为 DONE、类型在 ``types`` 里的任务的时间窗口与结果 (``id`` 大于 ``after_id``, 按 id 升序一页)."""
        async with self._session() as session:
            stmt = (
                select(Task)
                .where(
                    col(Task.type).in_([TaskType(t) for t in types]),
                    col(Task.status) == TaskStatus.DONE,
                    col(Task.id) > after_id,
                )
                .order_by(col(Task.id))
                .limit(limit)
            )
            rows = (await session.exec(stmt)).all()
        return [
            BackfillWindowRow(int(t.id), str(t.type), t.started_at, t.finished_at, t.result)
            for t in rows
            if t.id is not None
        ]
