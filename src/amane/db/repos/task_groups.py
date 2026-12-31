"""请求分组 (task_groups): 一次请求一行的任务页数据层.

归属只认 ``tasks.group_id``. 计数 / 阶段 / 预计剩余都在这里一次批量算出, 接口层只做形状转换.
"""

from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum

from sqlalchemy import Select, and_, case, exists, func, not_, or_, update
from sqlalchemy import delete as sqla_delete
from sqlalchemy.orm import Mapped, aliased
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.functions import count
from sqlalchemy.sql.selectable import Exists
from sqlmodel import col, select

from ...undo import new_batch, staged  # (fork)
from ..models import (
    RESULT_RETRIED_BY_KEY,
    RETAINED_TASK_TYPES,
    DuplicateReview,
    DuplicateReviewStatus,
    IdentityReview,
    IdentityReviewStatus,
    SeriesFolderReview,
    SeriesFolderReviewStatus,
    Task,
    TaskGroup,
    TaskGroupKind,
    TaskGroupStatus,
    TaskLink,
    TaskStatus,
    TaskType,
)
from ..repo_types import _utcnow
from .base import RepositoryMixinBase, acquire_write_lock, chunks
from .rescue_failures import rescue_failed_clause  # (fork)
from .task_cancelled import cancel_error_clause, not_cancelled_clause  # (fork)
from .tasks import (
    _ids_with_external_descendants,
    has_warnings_clause,  # (fork)
    last_backfill_started_at,
    retained_scrapes,
    translation_failed_clause,
)

_ACTIVE = (TaskStatus.QUEUED, TaskStatus.RUNNING)
_TERMINAL = (TaskStatus.DONE, TaskStatus.FAILED)

# 预计剩余的估算窗口: 只看该组最近这段时间内完成的任务, 并取其中最近的这么多条.
CLEAR_BATCH = 1500
"""按组清除每批删多少行 (每批一个写事务)."""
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
    TaskType.ACTOR_OVERVIEW_TRANSLATE: TaskPhase.ACTOR,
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
    cancelled: int = 0
    """用户取消的任务 (FAILED + ``TASK_CANCEL_ERROR``): 单独计, 不算失败."""
    retried: int = 0
    """(fork) 已被新任务重试的失败任务 (``result`` 里有 ``_retried_by``): 单独计, 不算失败."""

    @property
    def total(self) -> int:
        return self.queued + self.running + self.done + self.failed + self.cancelled + self.retried

    @property
    def remaining(self) -> int:
        return self.queued + self.running

    def add(self, status: TaskStatus, n: int, *, cancelled: bool = False, retried: bool = False) -> None:
        if retried and status is TaskStatus.FAILED:
            self.retried += n
            return
        if cancelled and status is TaskStatus.FAILED:
            self.cancelled += n
            return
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
    by_type: dict[TaskType, StatusCounts] = field(default_factory=dict)  # (fork)
    """按任务类型的计数, 不含已取消与已重试的 (任务页按请求取消时按类型勾选, 只用排队 / 运行中)."""

    @property
    def percent(self) -> int:
        """已结束 (完成 + 失败 + 已取消 + 已重试) 占比, 向下取整, 只有全部结束才到 100."""
        n = self.total.total
        return (
            0
            if n == 0
            else (self.total.done + self.total.failed + self.total.cancelled + self.total.retried) * 100 // n
        )


@dataclass
class GroupClearOutcome:
    """按组清除一个组的结果 (任务数, 不是组数)."""

    group_id: int
    kind: TaskGroupKind | None = None
    deleted: int = 0
    deleted_ids: list[int] = field(default_factory=list)
    protected_ids: list[int] = field(default_factory=list)
    kept_status: int = 0
    """状态不可清而留下的任务: 排队 / 运行中, 以及 (未勾含失败时) 失败的."""
    kept_retained: int = 0
    """本可清除、但属于来源库启用前的刮削类记录 (``RETAINED_TASK_TYPES``, 见 ``retained_scrapes``) 且补全来源库还没成功做过而留下的任务."""
    kept_translation_failed: int = 0
    """(fork) 本可清除、但简介 / 标签译文失败 (影片仍是原文, ``translation_failed_clause``) 而留下的刮削任务: 失败记录只在任务结果里,
    清掉后补译入口 (任务页「翻译失败」筛选) 就看不见了. 同一影片之后补译成功 / 重刮后它就不再算失败, 下次清除照常清掉.
    已按刮削类记录保留 (``kept_retained``) 的不重复计."""
    remaining: int = 0
    """清完后组里还剩的任务数; 0 才删组行."""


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

    async def delete_task_group_if_empty(self, group_id: int) -> bool:
        """组里没有任何任务时删掉它 (批量入队没有产生新任务 / 入队失败时收尾); 有任务则不动, 返回是否删除."""
        async with self._write_session() as session:
            has_tasks = (
                await session.exec(select(col(Task.id)).where(col(Task.group_id) == group_id).limit(1))
            ).first()
            if has_tasks is not None:
                return False
            await session.exec(sqla_delete(TaskGroup).where(col(TaskGroup.id) == group_id))
            await session.commit()
            return True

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
        include_archived: bool = False,  # (fork)
    ) -> tuple[list[TaskGroup], int]:
        """只列有任务的组. 进行中的排前面, 其后按创建时间倒序.

        状态筛选与排序都按组内实际任务判定 (有排队 / 运行中的任务即进行中), 不读缓存的 ``status`` 列.
        已归档的组默认不列 (``include_archived`` 时列); 归档后组里又有排队 / 运行中或新增了任务的照常列出.
        """
        active = _has_task(col(TaskGroup.id), col(Task.status).in_(_ACTIVE))
        stmt: Select = select(TaskGroup).where(_has_task(col(TaskGroup.id)))
        if not include_archived:  # (fork)
            stmt = stmt.where(
                or_(
                    col(TaskGroup.archived_at).is_(None),
                    active,
                    _has_task(col(TaskGroup.id), col(Task.created_at) > col(TaskGroup.archived_at)),
                )
            )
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
            # (fork) 已被新任务重试的失败任务另查一遍, 先于取消从失败里拆出来单独计.
            retried_marker = func.json_extract(col(Task.result), f"$.{RESULT_RETRIED_BY_KEY}")
            retried_rows = (
                await session.exec(
                    select(col(Task.group_id), col(Task.type), count())
                    .where(
                        col(Task.group_id).in_(ids), col(Task.status) == TaskStatus.FAILED, retried_marker.is_not(None)
                    )
                    .group_by(col(Task.group_id), col(Task.type))
                )
            ).all()
            retried: dict[tuple[int, TaskType], int] = {}
            for gid, task_type, n in retried_rows:
                if gid is not None:
                    retried[(int(gid), task_type if isinstance(task_type, TaskType) else TaskType(task_type))] = int(n)
            # 用户取消的任务 (FAILED + TASK_CANCEL_ERROR) 另查一遍, 从失败里拆出来单独计.
            cancelled_rows = (
                await session.exec(
                    select(col(Task.group_id), col(Task.type), count())
                    .where(
                        col(Task.group_id).in_(ids),
                        cancel_error_clause(),  # (fork)
                        or_(retried_marker.is_(None), col(Task.status) != TaskStatus.FAILED),
                    )
                    .group_by(col(Task.group_id), col(Task.type))
                )
            ).all()
            cancelled: dict[tuple[int, TaskType], int] = {}
            for gid, task_type, n in cancelled_rows:
                if gid is not None:
                    cancelled[(int(gid), task_type if isinstance(task_type, TaskType) else TaskType(task_type))] = int(
                        n
                    )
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
                was_retried = min(int(n), retried.get((int(gid), tt), 0)) if st is TaskStatus.FAILED else 0
                if was_retried:
                    retried[(int(gid), tt)] -= was_retried
                    stats.total.add(TaskStatus.FAILED, was_retried, retried=True)
                    stats.phases[phase_of(tt)].add(TaskStatus.FAILED, was_retried, retried=True)
                moved = min(int(n) - was_retried, cancelled.get((int(gid), tt), 0)) if st is TaskStatus.FAILED else 0
                if moved:
                    cancelled[(int(gid), tt)] -= moved
                    stats.total.add(TaskStatus.FAILED, moved, cancelled=True)
                    stats.phases[phase_of(tt)].add(TaskStatus.FAILED, moved, cancelled=True)
                rest = int(n) - was_retried - moved
                if rest:
                    stats.total.add(st, rest)
                    stats.phases[phase_of(tt)].add(st, rest)
                    stats.by_type.setdefault(tt, StatusCounts()).add(st, rest)  # (fork)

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
            # 上面是读会话看到的; 写的时候按组里现在有没有排队 / 运行中的任务再挡一次.
            busy = exists(
                select(col(Task.id)).where(col(Task.group_id) == col(TaskGroup.id), col(Task.status).in_(_ACTIVE))
            )
            for target, group_ids, still in (
                (TaskGroupStatus.ACTIVE, to_active, busy),
                (TaskGroupStatus.FINISHED, to_finished, not_(busy)),
            ):
                for part in chunks(group_ids):
                    await session.exec(
                        update(TaskGroup).where(col(TaskGroup.id).in_(part), still).values(status=target)
                    )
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

    async def pending_task_types(
        self, group_ids: Iterable[int], ignore_types: Collection[TaskType] = ()
    ) -> dict[int, list[str]]:
        """(fork) 各组里运行中、排队 (含等自动再试) 的任务有哪些类型; 做完的组给空列表.
        ``ignore_types`` 里的排队任务不算."""
        ids = list(dict.fromkeys(group_ids))
        if not ids:
            return {}
        waiting = col(Task.status) == TaskStatus.QUEUED
        if ignore_types:
            waiting = and_(waiting, col(Task.type).not_in(list(ignore_types)))
        out: dict[int, list[str]] = {gid: [] for gid in ids}
        async with self._session() as session:
            rows = await session.exec(
                select(col(Task.group_id), col(Task.type))
                .where(col(Task.group_id).in_(ids), or_(col(Task.status) == TaskStatus.RUNNING, waiting))
                .distinct()
            )
            for gid, task_type in rows.all():
                if gid is not None:
                    out[int(gid)].append(str(task_type))
        return {gid: sorted(types) for gid, types in out.items()}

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
        translation_failed: bool = False,
        rescue_failed: bool = False,  # (fork)
        has_warnings: bool = False,  # (fork)
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[Task], int]:
        """组内任务分页. ``films_only`` 时隐藏刮削派生的后继 (整理等): 它们已折进刮削行的后继计数, 一部片一行.

        进行中的排前面 (运行中, 失败, 排队), 完成的在后, 同状态按任务号升序.
        """
        conditions = [col(Task.group_id) == group_id]
        if statuses:
            conditions.append(col(Task.status).in_(list(statuses)))
            conditions.append(not_cancelled_clause())  # (fork) 按「失败」筛时不含已取消
        if phase is not None:
            conditions.append(col(Task.type).in_(phase_types(phase)))
        if translation_failed:
            conditions.append(translation_failed_clause())
        if rescue_failed:  # (fork) 记过未解决的兜底站失败
            conditions.append(rescue_failed_clause())
        if has_warnings:  # (fork)
            conditions.append(has_warnings_clause())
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

    async def pending_review_counts_by_group(self, group_ids: Sequence[int]) -> dict[int, int]:
        """按组聚合仍待处理的审核数 (身份 / 查重 / 系列文件夹): 整理被它们拦下时在审核行记了组号."""
        ids = list(dict.fromkeys(group_ids))
        out: dict[int, int] = {}
        if not ids:
            return out
        async with self._session() as session:
            for model, pending in (
                (IdentityReview, IdentityReviewStatus.PENDING),
                (DuplicateReview, DuplicateReviewStatus.PENDING),
                (SeriesFolderReview, SeriesFolderReviewStatus.PENDING),
            ):
                rows = await session.exec(
                    select(col(model.group_id), count())
                    .where(col(model.group_id).in_(ids), col(model.status) == pending)
                    .group_by(col(model.group_id))
                )
                for gid, n in rows.all():
                    if gid is not None:
                        out[int(gid)] = out.get(int(gid), 0) + int(n)
        return out

    async def translation_failed_counts_by_group(self, group_ids: Sequence[int]) -> dict[int, int]:
        """按组数结果里记了翻译失败的刮削任务 (影片) 数; 没有的组不出现."""
        ids = list(dict.fromkeys(group_ids))
        out: dict[int, int] = {}
        if not ids:
            return out
        async with self._session() as session:
            rows = await session.exec(
                select(col(Task.group_id), count())
                .where(col(Task.group_id).in_(ids), translation_failed_clause())
                .group_by(col(Task.group_id))
            )
            for gid, n in rows.all():
                if gid is not None:
                    out[int(gid)] = int(n)
        return out

    async def groups_with_tasks(self, group_ids: Sequence[int] | None = None) -> list[int]:
        """有任务的组 id (升序); ``group_ids`` 给定时只在其中找."""
        async with self._session() as session:
            stmt = select(col(TaskGroup.id)).where(_has_task(col(TaskGroup.id))).order_by(col(TaskGroup.id))
            parts = [stmt]
            if group_ids is not None:
                parts = [stmt.where(col(TaskGroup.id).in_(part)) for part in chunks(sorted(set(group_ids)))]
            found: list[int | None] = []
            for part in parts:
                found.extend((await session.exec(part)).all())
            return [int(i) for i in found if i is not None]

    async def clear_group_tasks(
        self, group_id: int, *, include_failed: bool = False, live_since: datetime | None = None
    ) -> GroupClearOutcome:
        """清掉组内已完成的任务, 绝不删排队 / 运行中的任务.

        可清: DONE, 用户取消的 (FAILED + ``TASK_CANCEL_ERROR``), 以及已重试且克隆任务已 DONE 的失败任务 (fork); ``include_failed`` 时加其余 FAILED.
        有集合外后裔的行 (Q38 的后裔保护) 跳过并留下. 组里剩下的任务原样保留, 组空了由调用方删组行.
        ``live_since`` 是来源库开始实时记录刮削的时刻, 判断哪些刮削记录还要留给回填 (``retained_scrapes``).

        大组分两步: 先在一个写事务里算出可删集合与受保护集合 (只读, 不删), 再按 ``CLEAR_BATCH`` 条一批删,
        每批各自一个写事务并重新核对状态 (删除语句仍带状态条件), 长时间的清除不会一直占着写锁.
        """
        outcome = GroupClearOutcome(group_id=group_id)
        clearable = col(Task.status) == TaskStatus.DONE
        failed_clause = col(Task.status) == TaskStatus.FAILED
        if include_failed:
            status_where = or_(clearable, failed_clause)
        else:
            # (fork) 失败但已被重试、且重试出的克隆任务已 DONE 的行也可清 (保守口径: 克隆没做完前原失败行留着当线索).
            clone = aliased(Task)
            retried_done = exists().where(
                col(clone.id) == func.json_extract(col(Task.result), f"$.{RESULT_RETRIED_BY_KEY}"),
                col(clone.status) == TaskStatus.DONE,
            )
            status_where = or_(clearable, and_(failed_clause, or_(cancel_error_clause(), retried_done)))
        async with self._write_session() as session:
            await acquire_write_lock(session)
            # 来源库启用前、还没补进来源库的刮削类任务记录保留 (补全要用各站 outcomes 补抓取时间); 判定在本事务里做.
            retained_types = list(RETAINED_TASK_TYPES)
            retained_where = (
                retained_scrapes(retained_types, await last_backfill_started_at(session), live_since)
                if retained_types
                else None
            )
            candidates_where = and_(status_where, not_(translation_failed_clause()))  # (fork)
            if retained_where is not None:
                candidates_where = and_(candidates_where, not_(retained_where))
            group = await session.get(TaskGroup, group_id)
            if group is not None:
                outcome.kind = group.kind
            cand_ids = [
                int(i)
                for i in (
                    await session.exec(select(col(Task.id)).where(col(Task.group_id) == group_id, candidates_where))
                ).all()
                if i is not None
            ]
            total = (await session.exec(select(count()).select_from(Task).where(col(Task.group_id) == group_id))).one()
            if retained_where is not None:
                outcome.kept_retained = int(
                    (
                        await session.exec(
                            select(count())
                            .select_from(Task)
                            .where(
                                col(Task.group_id) == group_id,
                                status_where,
                                retained_where,
                            )
                        )
                    ).one()
                    or 0
                )
            # (fork) 翻译失败的任务只数没被「保留刮削记录」算过的
            translation_where = [col(Task.group_id) == group_id, status_where, translation_failed_clause()]
            if retained_where is not None:
                translation_where.append(not_(retained_where))
            outcome.kept_translation_failed = int(
                (await session.exec(select(count()).select_from(Task).where(*translation_where))).one() or 0
            )
            outcome.kept_status = (
                int(total or 0) - len(cand_ids) - outcome.kept_retained - outcome.kept_translation_failed
            )
            protected = await _ids_with_external_descendants(session, cand_ids)
            deletable = [i for i in cand_ids if i not in protected]
            await session.rollback()  # 只读: 释放写锁, 删除交给下面逐批的事务
        outcome.protected_ids = sorted(protected)
        undo_batch = new_batch() if len(deletable) > CLEAR_BATCH else None  # (fork)
        for start in range(0, len(deletable), CLEAR_BATCH):
            batch = deletable[start : start + CLEAR_BATCH]
            async with self._write_session() as session, staged(session) as records:
                await acquire_write_lock(session)
                still: list[int] = []
                for chunk in chunks(batch):
                    rows = await session.exec(select(col(Task.id)).where(col(Task.id).in_(chunk), candidates_where))
                    still.extend(int(i) for i in rows.all() if i is not None)
                entry = records.new(
                    kind="task_delete",
                    title=f"清除任务组 #{group_id} 的任务 {len(still)} 条",
                    action="delete",
                    entity="tasks",
                    batch=undo_batch,
                )
                await entry.capture("tasks", still)
                for chunk in chunks(still):
                    await session.exec(
                        sqla_delete(TaskLink).where(
                            (col(TaskLink.parent_task_id).in_(chunk)) | (col(TaskLink.child_task_id).in_(chunk))
                        )
                    )
                for chunk in chunks(still):
                    result = await session.exec(sqla_delete(Task).where(col(Task.id).in_(chunk), candidates_where))
                    outcome.deleted += result.rowcount or 0
                await entry.stage()
                await records.commit()
            outcome.deleted_ids.extend(still)
        outcome.remaining = int(total or 0) - outcome.deleted
        return outcome

    async def archive_task_groups(self, group_ids: Iterable[int]) -> int:  # (fork)
        """把这些组标成已归档 (任务与组行都保留, 只是默认列表不再显示); 已归档的不动, 返回标记数."""
        marked = 0
        now = _utcnow()
        async with self._write_session() as session:
            for chunk in chunks(list(dict.fromkeys(group_ids))):
                result = await session.exec(
                    update(TaskGroup)
                    .where(
                        col(TaskGroup.id).in_(chunk),
                        col(TaskGroup.archived_at).is_(None),
                    )
                    .values(archived_at=now)
                )
                marked += result.rowcount or 0
            await session.commit()
        return marked

    async def prune_empty_task_groups(self, group_ids: Iterable[int] | None = None) -> int:
        """删掉已没有任务的组 (零散 / 系统任务组按天分组, 空了同样删, 当天再有任务时会重建); ``None`` 扫全部; 返回删除数."""
        removed = 0
        async with self._write_session() as session:
            base = sqla_delete(TaskGroup).where(not_(_has_task(col(TaskGroup.id))))
            if group_ids is None:
                removed = (await session.exec(base)).rowcount or 0
            else:
                for chunk in chunks(list(dict.fromkeys(group_ids))):
                    removed += (await session.exec(base.where(col(TaskGroup.id).in_(chunk)))).rowcount or 0
            await session.commit()
        return removed
