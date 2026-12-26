"""批量刮削结束后自动排查重任务 (fork, 台账 Q210): 判断「一个请求分组是不是刚做完一批刮削」并一次性排队.

判断与排队在同一个 ``BEGIN IMMEDIATE`` 事务里, 靠分组参数里的 ``post_dedup`` 标记保证每个分组只触发一次
(进程重启、多个 worker 同时收到分组通知都不会重复排). 触发的任务进「零散任务」组, 不回到被触发的分组:
否则它们结束时分组又「刚做完」, 会无限循环. 触发条件与排哪些任务由 ``scheduler/post_batch_dedup.py`` 决定.
"""

from collections.abc import Collection, Sequence
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

from sqlalchemy import and_, case, func, or_, update
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel.sql.expression import SelectOfScalar

from ..models import Director, Publisher, Series, Studio, Tag, Task, TaskGroup, TaskGroupKind, TaskStatus, TaskType
from .base import RepositoryMixinBase, acquire_write_lock, no_index
from .tasks import _ACTIVE_STATUSES, _insert_tasks, _loose_group_id, _payload_dict, _PendingTask

POST_DEDUP_KEY = "post_dedup"
"""分组参数里的标记: 已为这个分组排过 (或判定无需排) 自动查重."""

POST_DEDUP_PENDING_KEY = "post_dedup_pending"
"""分组参数里的标记: 分组本身已满足条件、只因全局还有刮削在跑而推迟了自动查重 (台账 PR 226 遗留). 写在库里, 重启 / 重建 worker 都不丢:
启动时扫一遍带这个标记、还没排过的分组补触发 (``scheduler/post_batch_dedup.py``); 排上 (``post_dedup``) 时一并去掉."""

PENDING_SCAN_LIMIT = 200
"""一次启动 / 通知最多补查多少个带「待查重」标记的分组 (最新的优先)."""

BATCH_TASK_TYPES = (TaskType.SCRAPE, TaskType.REFRESH)
"""算「批量刮削」的任务类型 (演员刮削不算: 一部影片的刮削会连带排好几个演员刮削, 单部影片不该触发)."""

BUSY_TYPES = (TaskType.SCRAPE, TaskType.ACTOR_SCRAPE)
"""全局还有这些类型排队 / 运行中时先不查重: 它们还会新建导演、演员实体, 这时查一遍等于白查."""

# (fork, 12-21 审计 P1) RECOMPUTE 组不再整体跳过: 启动自动重算 (PR 352) 采用出来的离线刮削沿用重算的组, 它们做完同样是「一批刮削」,
# 新写法分叉 (MUDR-141) 要自动并掉. 重算任务本身不是 SCRAPE / REFRESH, 不会被数进批量; 没有采用后继的重算组做完的刮削为 0, 不触发.
_SKIP_KINDS = (
    TaskGroupKind.LOOSE,
    TaskGroupKind.SYSTEM,
    TaskGroupKind.HISTORY,
    TaskGroupKind.RETRANSLATE,
)


def _any_active_query(task_types: Collection[TaskType]) -> SelectOfScalar[int | None]:
    """这些类型的一个排队 / 运行中任务. 类型条件不走索引: 按状态找只看没做完的行, 按类型找要读同类型的全部历史."""
    return (
        select(col(Task.id))
        .where(no_index(col(Task.type)).in_(list(task_types)), col(Task.status).in_(_ACTIVE_STATUSES))
        .limit(1)
    )


def _utc(value: datetime) -> datetime:
    """库里的时刻按 UTC 存、读出来不带时区."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


class PostBatchOutcome(NamedTuple):
    created: list[Task]
    deferred: bool = False
    """分组本身已满足条件, 但全局还有刮削在排队 / 运行: 没写标记, 等下一次通知再看."""


class _Verdict(NamedTuple):
    ready: bool
    deferred: bool = False


async def _verdict(
    session: AsyncSession, group_id: int, min_tasks: int, ignore_types: Collection[TaskType]
) -> tuple[_Verdict, TaskGroup | None]:
    """只读判断: 分组存在、该处理、没排过、做完了、做完的刮削够多; 最后看全局有没有还在跑的刮削."""
    group = await session.get(TaskGroup, group_id)
    if group is None or group.kind in _SKIP_KINDS or (group.params or {}).get(POST_DEDUP_KEY):
        return _Verdict(False), group
    # 搁置类型 (held_types, 如开着自动整理时的 ORGANIZE) 的任务不会被认领, 不能拿它们判「还没做完」.
    active_where = [col(Task.group_id) == group_id, col(Task.status).in_(_ACTIVE_STATUSES)]
    if ignore_types:
        active_where.append(col(Task.type).not_in(list(ignore_types)))
    if (await session.exec(select(col(Task.id)).where(*active_where).limit(1))).first() is not None:
        return _Verdict(False), group
    finished = (
        await session.exec(
            select(func.count())
            .select_from(Task)
            .where(
                col(Task.group_id) == group_id,
                col(Task.type).in_(BATCH_TASK_TYPES),
                col(Task.status) == TaskStatus.DONE,
            )
        )
    ).one()
    if finished < min_tasks:
        return _Verdict(False), group
    busy = (
        await session.exec(
            select(col(Task.id))
            .where(
                col(Task.type).in_([t for t in BUSY_TYPES if t not in ignore_types]),
                col(Task.status).in_(_ACTIVE_STATUSES),
            )
            .limit(1)
        )
    ).first()
    return (_Verdict(False, True) if busy is not None else _Verdict(True)), group


async def _already_checked(session: AsyncSession, group_id: int) -> set[tuple[TaskType, str | None]]:
    """(fork) 这个分组的任务都做完之后才开始 (或还在排队) 的查重: (类型, 分类). 规则重跑的分类步骤常常刚查过同样几类, 不必再查一遍.
    失败的不算; ``ACTOR_DUP_MERGE`` 只试跑的不算."""
    since = (await session.exec(select(func.max(col(Task.finished_at))).where(col(Task.group_id) == group_id))).one()
    if since is None:
        return set()
    rows = await session.exec(
        select(col(Task.type), func.json_extract(col(Task.payload), "$.kind")).where(
            col(Task.type).in_((TaskType.FACET_DEDUP, TaskType.ACTOR_DUP_MERGE)),
            or_(
                col(Task.status) == TaskStatus.QUEUED,
                and_(col(Task.status).in_((TaskStatus.RUNNING, TaskStatus.DONE)), col(Task.started_at) >= since),
            ),
            func.coalesce(func.json_extract(col(Task.payload), "$.dry_run"), 0) == 0,
        )
    )
    return {(task_type, None if kind is None else str(kind)) for task_type, kind in rows.all()}


class PostBatchDedupRepoMixin(RepositoryMixinBase):
    async def _mark_post_dedup_pending(self, group_id: int, *, session: AsyncSession | None = None) -> None:
        """给推迟的分组写「待查重」标记 (已排过 / 已有标记的不动); 传入 ``session`` 时在它的写事务里写 (调用方负责持锁)."""

        async def write(sess: AsyncSession, *, commit: bool) -> None:
            group = await sess.get(TaskGroup, group_id)
            params = dict(group.params or {}) if group is not None else {}
            if group is None or params.get(POST_DEDUP_KEY) or params.get(POST_DEDUP_PENDING_KEY):
                return
            await sess.exec(
                update(TaskGroup)
                .where(col(TaskGroup.id) == group_id)
                .values(params={**params, POST_DEDUP_PENDING_KEY: True})
            )
            if commit:
                await sess.commit()

        if session is not None:
            await write(session, commit=True)
            return
        async with self._write_session() as own:
            await acquire_write_lock(own)
            await write(own, commit=True)

    async def _clear_post_dedup_pending(self, group_id: int) -> None:
        """分组既不满足条件、也不是「只差全局刮削结束」(例如又有任务排进来了 / 做完的刮削不够了): 去掉旧的「待查重」标记,
        免得它一直留在启动补触发的清单里. 之后分组再满足条件时, 下一次通知会重新判断并重新写标记."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            group = await session.get(TaskGroup, group_id)
            params = dict(group.params or {}) if group is not None else {}
            if group is None or POST_DEDUP_PENDING_KEY not in params:
                return
            params.pop(POST_DEDUP_PENDING_KEY)
            await session.exec(update(TaskGroup).where(col(TaskGroup.id) == group_id).values(params=params))
            await session.commit()

    async def pending_post_dedup_groups(self, limit: int = PENDING_SCAN_LIMIT) -> list[int]:
        """带「待查重」标记、还没排过自动查重的分组 (启动时补触发用); 最多 ``limit`` 个 (新的优先), 其余等后续通知再来."""
        async with self._session() as session:
            rows = await session.exec(
                select(col(TaskGroup.id), col(TaskGroup.params))
                .where(func.json_extract(col(TaskGroup.params), f"$.{POST_DEDUP_PENDING_KEY}").is_not(None))
                .order_by(col(TaskGroup.id).desc())
                .limit(limit)
            )
            return [gid for gid, params in rows.all() if gid is not None and not (params or {}).get(POST_DEDUP_KEY)]

    async def queue_post_batch_dedup(
        self,
        group_id: int,
        min_tasks: int,
        wanted: Sequence[tuple[TaskType, dict[str, object]]],
        ignore_types: Collection[TaskType] = (),
        *,
        hold: bool = False,
    ) -> PostBatchOutcome:
        """分组 ``group_id`` 已没有排队 / 运行中的任务 (``ignore_types`` 里的不算)、做完的刮削类任务不少于 ``min_tasks``、
        全局没有在跑的刮削、还没排过自动查重时, 排 ``wanted``.

        ``hold``: 满足条件也先推迟 (规则重跑还没走完, 它的分类步骤会查同样几类). 先只读判断 (不拿写锁), 满足了再拿写锁复核并写.
        这批做完之后已经有同类查重的那几类不再排 (``_already_checked``).
        满足前几条才写标记: 分组还没做完时不动它; 全局还有刮削在跑时 ``deferred`` 为真, 调用方等下一次通知再来.
        """
        async with self._session() as session:
            verdict, _group = await _verdict(session, group_id, min_tasks, ignore_types)
        if hold and verdict.ready:
            verdict = _Verdict(False, True)
        if not verdict.ready:
            if verdict.deferred:
                await self._mark_post_dedup_pending(group_id)
            elif _group is not None and (_group.params or {}).get(POST_DEDUP_PENDING_KEY):
                await self._clear_post_dedup_pending(group_id)
            return PostBatchOutcome([], verdict.deferred)
        async with self._write_session() as session:
            await acquire_write_lock(session)
            verdict, group = await _verdict(session, group_id, min_tasks, ignore_types)
            if not verdict.ready or group is None:
                if verdict.deferred:
                    await self._mark_post_dedup_pending(group_id, session=session)
                return PostBatchOutcome([], verdict.deferred)
            # 整体替换 params (JSON 列), 不用 json_set: 与其它写 params 的路径同一种写法.
            await session.exec(
                update(TaskGroup)
                .where(col(TaskGroup.id) == group_id)
                .values(
                    params={
                        **{k: v for k, v in (group.params or {}).items() if k != POST_DEDUP_PENDING_KEY},
                        POST_DEDUP_KEY: True,
                    }
                )
            )
            checked = await _already_checked(session, group_id)
            target_group = await _loose_group_id(session, system=True)
            pending = [
                _PendingTask(task_type, _payload_dict(payload), 0, None, target_group)
                for task_type, payload in wanted
                if (task_type, payload.get("kind")) not in checked
            ]
            created = await _insert_tasks(session, pending)
            await session.commit()
        if created:
            self._notify_groups([target_group])
        return PostBatchOutcome(created)

    async def kinds_awaiting_dedup(self, *, now: datetime, cooldown: timedelta) -> list[str]:
        """(fork, 12-21 审计 P3) 五类分类里, 上一次查重开始之后又新建了实体的. ``cooldown`` 内排过查重的先不算.

        比建立时间, 不比最大 id: 合并会删掉实体, SQLite 把删掉的最大 id 再发给下一个新建的. 做完或在跑的查重才算查过, 失败 / 被重启打断的不算."""
        out: list[str] = []
        async with self._session() as session:
            kind_of = func.json_extract(col(Task.payload), "$.kind")
            covered = case(
                (col(Task.status).in_((TaskStatus.DONE, TaskStatus.RUNNING)), col(Task.started_at)),
                (col(Task.status) == TaskStatus.QUEUED, now),  # 还没开始的会查到现在为止的全部
                else_=None,
            )
            rows = await session.exec(
                select(kind_of, func.max(col(Task.created_at)), func.max(covered))
                .where(col(Task.type) == TaskType.FACET_DEDUP)
                .group_by(kind_of)
            )
            runs = {str(kind): (created, started) for kind, created, started in rows.all()}
            for kind, model in (
                ("director", Director),
                ("tag", Tag),
                ("studio", Studio),
                ("publisher", Publisher),
                ("series", Series),
            ):
                newest = (await session.exec(select(func.max(col(model.created_at))))).one()
                created, started = runs.get(kind, (None, None))
                if newest is None or (started is not None and _utc(newest) <= _utc(started)):
                    continue
                if created is not None and now - _utc(created) < cooldown:
                    continue
                out.append(kind)
        return out

    async def any_active_task(self, task_types: Collection[TaskType]) -> bool:
        """这些类型有没有排队 / 运行中的任务."""
        if not task_types:
            return False
        async with self._session() as session:
            row = (await session.exec(_any_active_query(task_types))).first()
        return row is not None

    async def queue_unique_system_tasks(self, wanted: Sequence[tuple[TaskType, dict[str, object]]]) -> list[Task]:
        """把 ``wanted`` 排进「系统任务」组; 同类型同载荷已有排队 / 运行中的不重复排."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            target_group = await _loose_group_id(session, system=True)
            pending: list[_PendingTask] = []
            for task_type, payload in wanted:
                body = _payload_dict(payload)
                running = (
                    await session.exec(
                        select(col(Task.payload)).where(
                            col(Task.type) == task_type, col(Task.status).in_(_ACTIVE_STATUSES)
                        )
                    )
                ).all()
                if any(existing == body for existing in running):
                    continue
                pending.append(_PendingTask(task_type, body, 0, None, target_group))
            created = await _insert_tasks(session, pending)
            await session.commit()
        if created:
            self._notify_groups([target_group])
        return created

    async def claim_group_flag(self, group_id: int, key: str) -> bool:
        """(fork, 12-21 审计 O3) 给分组参数写一个一次性标记; 第一次写成功返回 ``True``, 已有标记或分组不存在返回 ``False`` (写在同一个写事务里, 并发只会有一个赢)."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            group = await session.get(TaskGroup, group_id)
            params = dict(group.params or {}) if group is not None else {}
            if group is None or params.get(key):
                return False
            await session.exec(
                update(TaskGroup).where(col(TaskGroup.id) == group_id).values(params={**params, key: True})
            )
            await session.commit()
            return True
