"""(fork, 12-21 审计 P2) 分类规则登记的自动重跑: 规则合入之后存量不会自己按新规则重判, 这里让开发版启动后自动补上 (不调模型).

与影片的自动重跑 (``handlers/rule_rerun.py``) 同一套记录 (``lineage/rule_reruns.py``) 与互斥, 区别在任务: 登记 (``lineage/rule_changes_facet.py``)
指明要重跑哪些「方案」, 每个方案是几条不调模型的任务 (``plan_tasks``).

- 启动时 (``app/bootstrap.py``, worker 启动前) ``queue``: 没有方案的登记 (历史规则, 已核对) 直接记成已重跑; 有方案、还没记录的合成一组 (系统分组,
  方案并集、同一方案只排一次, 与手动任务一样受 worker 的互斥与串行规则管).
- **跑完才记**: 分组里的任务全部做完 (``on_groups``, 挂在 worker 的分组通知上) 才记已重跑; 有任务失败 / 被取消就不记, 下次启动再排.
- **互斥**: 影片的离线重算 (含它采用出来的刮削) 在排队 / 运行时这次不排 (它会改系列 / 片商等写法, 要等采用做完再查重), 分组通知到来时补排;
  上一组还没做完 (含重启后仍在队列里) 不重排.
- 库里没有影片 (新装) 时直接记成已重跑; 第二层没建时什么都不做.

**三类登记的先后** (规则变更自动重跑, 通用调度): 影片 (``rule_rerun.queue_rule_rerun``, 全库离线重算 + 采用) → 演员 (``subject=actor`` 且没记录的:
全部演员各排一条离线演员刮削, 与 ``POST /actors/recompute`` 同一入口 ``queue_actor_refresh``, 不联网) → 分类 (上面的方案). 前一类还没跑完不排后一类:
影片登记没记完 (含重算与它采用的刮削还在队列) 时演员与分类都等; 演员登记没记完 (含上一组还在跑) 时分类等. 等待的在分组通知到来时重试.
每一类都是「跑完才记已重跑」: 分组里的任务全部做完才记, 失败 / 取消的不记, 下次启动再排 (失败的不在同一次运行里反复重排).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import structlog

from ..db.models import FacetKind, TaskGroupKind, TaskGroupStatus, TaskStatus, TaskType
from ..lineage.rule_changes import RULE_CHANGES, RuleChange
from ..lineage.rule_reruns import mark_rerun, rerun_rule_ids
from .actor_refresh import ActorRefreshPayload, queue_actor_refresh
from .models import FacetDedupPayload, FacetNamesSyncPayload, GenreCanonicalizePayload, SeriesRefreshPayload
from .rule_rerun import pending_movie_rules

if TYPE_CHECKING:
    from ..db.repository import Repository
    from ..lineage.store import LineageStore

logger = structlog.get_logger()

__all__ = ["ACTOR_RERUN_SOURCE", "FACET_RERUN_SOURCE", "FacetRuleRerun", "PlannedTask", "plan_tasks"]

FACET_RERUN_SOURCE = "facet_rule_rerun"
"""分组参数 ``source`` 的取值: 认出分类重跑分组."""
ACTOR_RERUN_SOURCE = "actor_rule_rerun"
"""演员登记的自动重跑分组."""
_SOURCES = (FACET_RERUN_SOURCE, ACTOR_RERUN_SOURCE)

_ACTIVE = (TaskStatus.QUEUED, TaskStatus.RUNNING)
_DETERMINISTIC = (FacetKind.SERIES, FacetKind.STUDIO, FacetKind.PUBLISHER, FacetKind.TAG)
_BY_KEY = (FacetKind.DIRECTOR, FacetKind.ACTOR)


class PlannedTask(NamedTuple):
    type: TaskType
    payload: dict[str, object]


def plan_tasks(plan: str) -> list[PlannedTask]:
    """一个方案对应的任务; 全部不调大模型."""
    if plan == "dedup":
        return [
            *(
                PlannedTask(
                    TaskType.FACET_DEDUP,
                    FacetDedupPayload(kind=kind, deterministic_only=True).model_dump(mode="json"),
                )
                for kind in _DETERMINISTIC
            ),
            *(
                PlannedTask(
                    TaskType.FACET_DEDUP,
                    FacetDedupPayload(kind=kind, name_check=False, auto_only_key=True).model_dump(mode="json"),
                )
                for kind in _BY_KEY
            ),
        ]
    if plan == "names_sync":
        return [PlannedTask(TaskType.FACET_NAMES_SYNC, FacetNamesSyncPayload().model_dump(mode="json"))]
    if plan == "genre":
        return [
            PlannedTask(TaskType.GENRE_CANONICALIZE, GenreCanonicalizePayload(use_llm=False).model_dump(mode="json"))
        ]
    if plan == "series_reclassify":
        return [
            PlannedTask(
                TaskType.SERIES_REFRESH, SeriesRefreshPayload(reclassify=True, use_llm=False).model_dump(mode="json")
            )
        ]
    raise ValueError(f"没有这个分类重跑方案: {plan}")


class FacetRuleRerun:
    def __init__(
        self,
        repo: Repository,
        get_store: Callable[[], LineageStore | None],
        changes: Sequence[RuleChange] = RULE_CHANGES,
    ) -> None:
        self._repo = repo
        self._get_store = get_store
        self._all = tuple(changes)
        self._changes = tuple(c for c in changes if c.subject == "facet")
        self._actor_changes = tuple(c for c in changes if c.subject == "actor")
        self._deferred = False
        """上一次 ``queue`` 因影片重算在跑而推迟: 分组通知时再试 (失败 / 取消的分类重跑不在这里重排, 等下次启动, 免得持续失败时反复排)."""
        self._waiting = True
        """还有登记没记完: 分组通知时才值得看一眼分类重跑分组 (全记完后不再读库)."""

    async def _has_active_task(self, group_id: int) -> bool:
        """按组内任务的实际状态判断 (分组的缓存状态可能还没刷新)."""
        return bool(await self._repo.find_tasks(group_id=group_id, statuses=_ACTIVE))

    async def _recompute_active(self) -> bool:
        if await self._repo.count_tasks(statuses=_ACTIVE, task_types=[TaskType.RECOMPUTE]):
            return True
        groups, _ = await self._repo.list_task_groups(
            statuses=[TaskGroupStatus.ACTIVE], kinds=[TaskGroupKind.RECOMPUTE], limit=50
        )
        return any([g.id is not None and await self._has_active_task(g.id) for g in groups])

    async def _active_group(self, source: str = FACET_RERUN_SOURCE) -> int | None:
        """上一次排的、还有任务没做完的这类重跑分组."""
        groups, _ = await self._repo.list_task_groups(kinds=[TaskGroupKind.SYSTEM], limit=200)
        for group in groups:
            if (
                (group.params or {}).get("source") == source
                and group.id is not None
                and await self._has_active_task(group.id)
            ):
                return group.id
        return None

    async def queue(self) -> int | None:
        """按「影片 → 演员 → 分类」的先后排还没重跑过的登记, 返回新排的分组 id; 没排返回 ``None``."""
        store = self._get_store()
        if store is None:
            return None
        done = await rerun_rule_ids(store)
        if pending_movie_rules(done, self._all) or await self._recompute_active():
            self._deferred = True  # 影片先: 它没记完 (含重算与采用还在队列) 时演员与分类都等
            return None
        actor_pending = [c for c in self._actor_changes if c.id not in done]
        if actor_pending:
            queued = await self._queue_actors(store, actor_pending)
            if queued is not None or await self._active_group(ACTOR_RERUN_SOURCE) is not None:
                return queued  # 演员先: 它做完 (记已重跑) 之后分类才排
            done = await rerun_rule_ids(store)
            if any(c.id not in done for c in self._actor_changes):
                return None  # 没排成也没记上 (失败的分组等下次启动): 分类也等
        return await self._queue_facets(store, done)

    async def _queue_actors(self, store: LineageStore, pending: Sequence[RuleChange]) -> int | None:
        if await self._active_group(ACTOR_RERUN_SOURCE) is not None:
            return None
        ids = [c.id for c in pending]
        group = await self._repo.create_task_group(
            TaskGroupKind.SYSTEM, "", {"source": ACTOR_RERUN_SOURCE, "rule_change_ids": ids}
        )
        queued = await queue_actor_refresh(
            self._repo, ActorRefreshPayload(only_with_works=False), group_id=group.id, offline=True
        )
        if not queued:  # 库里没有演员: 记成已重跑
            if group.id is not None:
                await self._repo.delete_task_group_if_empty(group.id)
            if Path(store.path).exists():
                await mark_rerun(store, ids, run_id="", task_id=None)
            return None
        self._deferred = False
        logger.info("actor rule rerun queued", group_id=group.id, rule_changes=ids, actors=queued)
        return group.id

    async def _queue_facets(self, store: LineageStore, done: set[str]) -> int | None:
        """有还没重跑过的分类登记时排一组任务."""
        if not self._changes:
            return None
        verified = [c.id for c in self._changes if not c.plans and c.id not in done]
        if verified and Path(store.path).exists():
            await mark_rerun(store, verified, run_id="verified", task_id=None)
        pending = [c for c in self._changes if c.plans and c.id not in done]
        if not pending:
            self._waiting = False
            return None
        if not await self._repo.live_metadata_ids():
            if Path(store.path).exists():
                await mark_rerun(store, [c.id for c in pending], run_id="", task_id=None)
            self._waiting = False
            return None
        if await self._active_group() is not None:
            return None
        self._deferred = False
        plans = list(dict.fromkeys(plan for c in pending for plan in c.plans))
        ids = [c.id for c in pending]
        group = await self._repo.create_task_group(
            TaskGroupKind.SYSTEM, "", {"source": FACET_RERUN_SOURCE, "rule_change_ids": ids}
        )
        for plan in plans:
            for task in plan_tasks(plan):
                await self._repo.create_tasks(task.type, [task.payload], group_id=group.id)
        logger.info("facet rule rerun queued", group_id=group.id, rule_changes=ids, plans=plans)
        return group.id

    async def on_groups(self, group_ids: Sequence[int]) -> None:
        """分组通知: 分类重跑分组全部做完就记已重跑; 影片重算结束后补排被推迟的."""
        store = self._get_store()
        if store is None:
            return
        progressed = self._deferred  # 失败 / 取消的分组不触发重排 (持续失败时会反复排); 只有推迟的与刚记完的才接着排
        for group_id in dict.fromkeys(group_ids):
            group = await self._repo.get_task_group(group_id)
            params = (group.params or {}) if group is not None else {}
            if params.get("source") not in _SOURCES:
                continue
            tasks = await self._repo.find_tasks(group_id=group_id)
            if tasks and all(t.status is TaskStatus.DONE for t in tasks):
                ids = [str(i) for i in params.get("rule_change_ids") or []]
                await mark_rerun(store, ids, run_id=f"group:{group_id}", task_id=None)
                progressed = True
                logger.info("rule rerun finished", source=params.get("source"), group_id=group_id, rule_changes=ids)
        # 一类记完后接着排下一类 (演员做完才排分类); 推迟的 (影片还在重算) 也在这里重试
        if progressed:
            await self.queue()
