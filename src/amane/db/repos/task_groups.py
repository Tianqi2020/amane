"""请求分组 (task_groups): 一次请求一行的任务页数据层.

归属只认 ``tasks.group_id``. 计数 / 阶段 / 预计剩余都在这里一次批量算出, 接口层只做形状转换.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum

from sqlalchemy import Select, case, exists, func, not_, update
from sqlalchemy import delete as sqla_delete
from sqlalchemy.orm import Mapped, aliased
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.functions import count
from sqlalchemy.sql.selectable import Exists
from sqlmodel import col, select

from ..models import Task, TaskGroup, TaskGroupKind, TaskGroupStatus, TaskLink, TaskStatus, TaskType
from ..repo_types import _utcnow
from .base import RepositoryMixinBase, chunks

_ACTIVE = (TaskStatus.QUEUED, TaskStatus.RUNNING)
_TERMINAL = (TaskStatus.DONE, TaskStatus.FAILED)

# 预计剩余的估算窗口: 只看该组最近这段时间内完成的任务, 并取其中最近的这么多条.
ETA_WINDOW = timedelta(minutes=10)
ETA_SAMPLES = 50
# 少于该样本数, 或最近一条完成已过去太久 (暂停 / 卡住), 都不给估算.
ETA_MIN_SAMPLES = 3
ETA_STALE_SECONDS = 120.0


class TaskPhase(StrEnum):
    """分阶段计数的阶段; 同一影片的刮削 → 整理 → 演员资料各算一个阶段."""

    SCRAPE = "scrape"
    ORGANIZE = "organize"
    ACTOR = "actor"
    OTHER = "other"


PHASE_OF_TYPE: dict[TaskType, TaskPhase] = {
    TaskType.SCRAPE: TaskPhase.SCRAPE,
    TaskType.RESCRAPE: TaskPhase.SCRAPE,
    TaskType.ORGANIZE: TaskPhase.ORGANIZE,
    TaskType.ACTOR_SCRAPE: TaskPhase.ACTOR,
    TaskType.ACTOR_PUSH: TaskPhase.ACTOR,
}


def phase_of(task_type: TaskType) -> TaskPhase:
    return PHASE_OF_TYPE.get(task_type, TaskPhase.OTHER)


def phase_types(phase: TaskPhase) -> list[TaskType]:
    """该阶段包含的任务类型; ``OTHER`` 是其余全部."""
    if phase is TaskPhase.OTHER:
        return [t for t in TaskType if t not in PHASE_OF_TYPE]
    return [t for t, p in PHASE_OF_TYPE.items() if p is phase]


@dataclass
class StatusCounts:
    queued: int = 0
    running: int = 0
    done: int = 0
    failed: int = 0

    @property
    def total(self) -> int:
        return self.queued + self.running + self.done + self.failed

    @property
    def remaining(self) -> int:
        return self.queued + self.running

    def add(self, status: TaskStatus, n: int) -> None:
        match status:
            case TaskStatus.QUEUED:
                self.queued += n
            case TaskStatus.RUNNING:
                self.running += n
            case TaskStatus.DONE:
                self.done += n
            case TaskStatus.FAILED:
                self.failed += n


@dataclass
class TaskGroupStats:
    """一个组的实时统计: 总计与分阶段计数、预计剩余秒数."""

    total: StatusCounts = field(default_factory=StatusCounts)
    phases: dict[TaskPhase, StatusCounts] = field(default_factory=lambda: {p: StatusCounts() for p in TaskPhase})
    eta_seconds: int | None = None

    @property
    def percent(self) -> int:
        """已结束 (完成 + 失败) 占比, 向下取整, 只有全部结束才到 100."""
        n = self.total.total
        return 0 if n == 0 else (self.total.done + self.total.failed) * 100 // n


@dataclass
class TaskOverview:
    """全局还剩多少: 各阶段的排队 + 运行中任务数."""

    scrape: int = 0
    organize: int = 0
    actor: int = 0
    active_groups: int = 0


def _eta(samples: list[datetime], remaining: int, now: datetime) -> int | None:
    """按最近完成的速率估算: 样本须足够且足够新, 速率 = 区间内完成数 / 区间长度."""
    if remaining <= 0 or len(samples) < ETA_MIN_SAMPLES:
        return None
    newest, oldest = max(samples), min(samples)
    span = (newest - oldest).total_seconds()
    if span <= 0:
        return None
    interval = span / (len(samples) - 1)
    if (now - newest).total_seconds() > max(ETA_STALE_SECONDS, 3 * interval):
        return None
    return round(remaining * interval)


def _has_task(group_id_col: Mapped[int | None], *conditions: ColumnElement[bool]) -> Exists:
    return exists().where(col(Task.group_id) == group_id_col, *conditions)


class TaskGroupsRepoMixin(RepositoryMixinBase):
    async def create_task_group(
        self, kind: TaskGroupKind, title: str = "", params: dict[str, object] | None = None
    ) -> TaskGroup:
        async with self._write_session() as session:
            group = TaskGroup(kind=kind, title=title, params=params or {})
            session.add(group)
            await session.commit()
            await session.refresh(group)
            return group

    async def get_task_group(self, group_id: int) -> TaskGroup | None:
        async with self._session() as session:
            return await session.get(TaskGroup, group_id)

    async def list_task_groups(
        self,
        *,
        statuses: Iterable[TaskGroupStatus] | None = None,
        kinds: Iterable[TaskGroupKind] | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[TaskGroup], int]:
        """只列有任务的组. 进行中的排前面, 其后按创建时间倒序.

        状态筛选与排序都按组内实际任务判定 (有排队 / 运行中的任务即进行中), 不读缓存的 ``status`` 列.
        """
        active = _has_task(col(TaskGroup.id), col(Task.status).in_(_ACTIVE))
        stmt: Select = select(TaskGroup).where(_has_task(col(TaskGroup.id)))
        wanted = set(statuses or ())
        if wanted == {TaskGroupStatus.ACTIVE}:
            stmt = stmt.where(active)
        elif wanted == {TaskGroupStatus.FINISHED}:
            stmt = stmt.where(not_(active))
        if kinds:
            stmt = stmt.where(col(TaskGroup.kind).in_(list(kinds)))
        async with self._session() as session:
            total = (await session.exec(select(count()).select_from(stmt.subquery()))).one()
            active_first = case((active, 0), else_=1)
            rows = await session.exec(
                stmt.order_by(active_first, col(TaskGroup.created_at).desc(), col(TaskGroup.id).desc())
                .offset(offset)
                .limit(limit)
            )
            return list(rows.all()), int(total or 0)

    async def task_group_stats(self, group_ids: Sequence[int]) -> dict[int, TaskGroupStats]:
        """批量统计; 同时把缓存的 ``status`` 校正到与实际一致 (取消 / 中断等路径不经过 worker 通知)."""
        ids = list(dict.fromkeys(group_ids))
        out = {gid: TaskGroupStats() for gid in ids}
        if not ids:
            return out
        now = _utcnow()
        async with self._session() as session:
            rows = await session.exec(
                select(col(Task.group_id), col(Task.type), col(Task.status), count())
                .where(col(Task.group_id).in_(ids))
                .group_by(col(Task.group_id), col(Task.type), col(Task.status))
            )
            for gid, task_type, status, n in rows.all():
                if gid is None:
                    continue
                stats = out[int(gid)]
                st = status if isinstance(status, TaskStatus) else TaskStatus(status)
                tt = task_type if isinstance(task_type, TaskType) else TaskType(task_type)
                stats.total.add(st, int(n))
                stats.phases[phase_of(tt)].add(st, int(n))

            ranked = (
                select(
                    col(Task.group_id).label("gid"),
                    col(Task.finished_at).label("at"),
                    func.row_number()
                    .over(partition_by=col(Task.group_id), order_by=col(Task.finished_at).desc())
                    .label("rn"),
                )
                .where(
                    col(Task.group_id).in_(ids),
                    col(Task.status).in_(_TERMINAL),
                    col(Task.finished_at) >= now - ETA_WINDOW,
                )
                .subquery()
            )
            samples: dict[int, list[datetime]] = {}
            for gid, at in (
                await session.exec(select(ranked.c.gid, ranked.c.at).where(ranked.c.rn <= ETA_SAMPLES))
            ).all():
                if at is not None:
                    samples.setdefault(int(gid), []).append(at)
        for gid, stats in out.items():
            stats.eta_seconds = _eta(samples.get(gid, []), stats.total.remaining, now)
        await self._heal_group_status({gid: stats.total.remaining > 0 for gid, stats in out.items()})
        return out

    async def _heal_group_status(self, active_by_group: dict[int, bool]) -> None:
        """缓存状态与实际不符的组改正过来 (多数情况下没有要改的, 先只读比对)."""
        ids = list(active_by_group)
        if not ids:
            return
        async with self._session() as session:
            rows = (
                await session.exec(select(col(TaskGroup.id), col(TaskGroup.status)).where(col(TaskGroup.id).in_(ids)))
            ).all()
        to_active = [
            int(g) for g, st in rows if g is not None and st != TaskGroupStatus.ACTIVE and active_by_group[int(g)]
        ]
        to_finished = [
            int(g) for g, st in rows if g is not None and st == TaskGroupStatus.ACTIVE and not active_by_group[int(g)]
        ]
        if not (to_active or to_finished):
            return
        async with self._write_session() as session:
            for target, group_ids in ((TaskGroupStatus.ACTIVE, to_active), (TaskGroupStatus.FINISHED, to_finished)):
                if group_ids:
                    await session.exec(update(TaskGroup).where(col(TaskGroup.id).in_(group_ids)).values(status=target))
            await session.commit()

    async def refresh_task_group_status(self, group_ids: Iterable[int]) -> None:
        """按组内实际任务重算缓存状态; worker 的节流通知落地时调用."""
        ids = list(dict.fromkeys(group_ids))
        if not ids:
            return
        async with self._session() as session:
            active = {
                int(gid)
                for gid in (
                    await session.exec(
                        select(col(Task.group_id))
                        .where(col(Task.group_id).in_(ids), col(Task.status).in_(_ACTIVE))
                        .distinct()
                    )
                ).all()
                if gid is not None
            }
        await self._heal_group_status({gid: gid in active for gid in ids})

    async def task_overview(self) -> TaskOverview:
        """全局各阶段排队 + 运行中的任务数, 以及进行中的组数."""
        out = TaskOverview()
        async with self._session() as session:
            rows = await session.exec(
                select(col(Task.type), count()).where(col(Task.status).in_(_ACTIVE)).group_by(col(Task.type))
            )
            for task_type, n in rows.all():
                phase = phase_of(task_type if isinstance(task_type, TaskType) else TaskType(task_type))
                if phase is TaskPhase.SCRAPE:
                    out.scrape += int(n)
                elif phase is TaskPhase.ORGANIZE:
                    out.organize += int(n)
                elif phase is TaskPhase.ACTOR:
                    out.actor += int(n)
            out.active_groups = int(
                (
                    await session.exec(
                        select(count())
                        .select_from(TaskGroup)
                        .where(_has_task(col(TaskGroup.id), col(Task.status).in_(_ACTIVE)))
                    )
                ).one()
                or 0
            )
        return out

    async def list_group_tasks(
        self,
        group_id: int,
        *,
        statuses: Iterable[TaskStatus] | None = None,
        phase: TaskPhase | None = None,
        films_only: bool = True,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[Task], int]:
        """组内任务分页. ``films_only`` 时隐藏刮削派生的后继 (整理等): 它们已折进刮削行的后继计数, 一部片一行.

        进行中的排前面 (运行中, 失败, 排队), 完成的在后, 同状态按任务号升序.
        """
        conditions = [col(Task.group_id) == group_id]
        if statuses:
            conditions.append(col(Task.status).in_(list(statuses)))
        if phase is not None:
            conditions.append(col(Task.type).in_(phase_types(phase)))
        if films_only:
            scrape_parent = aliased(Task)
            parent = exists().where(
                col(TaskLink.child_task_id) == col(Task.id),
                col(TaskLink.parent_task_id) == scrape_parent.id,
                col(scrape_parent.type) == TaskType.SCRAPE,
            )
            conditions.append(not_(parent))
        rank = case(
            (col(Task.status) == TaskStatus.RUNNING, 0),
            (col(Task.status) == TaskStatus.FAILED, 1),
            (col(Task.status) == TaskStatus.QUEUED, 2),
            else_=3,
        )
        async with self._session() as session:
            total = (await session.exec(select(count()).select_from(Task).where(*conditions))).one()
            rows = await session.exec(
                select(Task).where(*conditions).order_by(rank, col(Task.id).asc()).offset(offset).limit(limit)
            )
            return list(rows.all()), int(total or 0)

    async def cleared_candidate_groups(
        self, group_ids: Sequence[int] | None = None, *, include_failed: bool = False
    ) -> tuple[list[int], list[int]]:
        """(整组都完成的组, 因仍有未完成 / 失败任务而跳过的组); 只看有任务的组.

        整组完成 = 没有排队 / 运行中的任务, 且 (``include_failed`` 或没有失败的任务).
        """
        async with self._session() as session:
            stmt = select(col(TaskGroup.id)).where(_has_task(col(TaskGroup.id)))
            if group_ids is not None:
                stmt = stmt.where(col(TaskGroup.id).in_(list(group_ids)))
            all_ids = [int(i) for i in (await session.exec(stmt)).all() if i is not None]
            blocked_statuses = _ACTIVE if include_failed else (*_ACTIVE, TaskStatus.FAILED)
            blocked: set[int] = set()
            for chunk in chunks(all_ids):
                rows = await session.exec(
                    select(col(Task.group_id))
                    .where(col(Task.group_id).in_(chunk), col(Task.status).in_(blocked_statuses))
                    .distinct()
                )
                blocked.update(int(g) for g in rows.all() if g is not None)
        return [g for g in all_ids if g not in blocked], [g for g in all_ids if g in blocked]

    async def group_task_ids(self, group_id: int) -> list[int]:
        async with self._session() as session:
            rows = await session.exec(select(col(Task.id)).where(col(Task.group_id) == group_id).order_by(col(Task.id)))
            return [int(i) for i in rows.all() if i is not None]

    async def prune_empty_task_groups(self, group_ids: Iterable[int]) -> int:
        """删掉已没有任务的组 (常驻的零散任务组保留); 返回删除数."""
        ids = list(dict.fromkeys(group_ids))
        if not ids:
            return 0
        removed = 0
        async with self._write_session() as session:
            for chunk in chunks(ids):
                result = await session.exec(
                    sqla_delete(TaskGroup).where(
                        col(TaskGroup.id).in_(chunk),
                        col(TaskGroup.kind) != TaskGroupKind.LOOSE,
                        not_(_has_task(col(TaskGroup.id))),
                    )
                )
                removed += result.rowcount or 0
            await session.commit()
        return removed
