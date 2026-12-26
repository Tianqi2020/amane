"""(fork) 离线刮削的单独通道: ``payload.offline`` 为真的 SCRAPE (整库重算写回等) 不联网, 不该按联网任务错开启动.

它不受 ``worker.start_interval`` 限制, 认领它也不推迟下一次联网任务; 同时运行的个数另受 ``worker.offline_scrape_concurrency`` 限制.
暂停、``held_types``、互斥组、``type_concurrency`` (联网与离线合计) 与公平分配照旧.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..db.models import TaskType

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping


def is_offline_scrape(task_type: TaskType, payload: Mapping[str, object] | None) -> bool:
    return task_type is TaskType.SCRAPE and bool((payload or {}).get("offline"))


class OfflineLane:
    """本 worker 在跑的离线刮削; 退役中的旧 worker 不计入 (同类型上限)."""

    def __init__(self) -> None:
        self._running: set[int] = set()

    @property
    def running(self) -> int:
        return len(self._running)

    def started(self, task_id: int) -> None:
        self._running.add(task_id)

    def finished(self, task_id: int) -> None:
        self._running.discard(task_id)

    def claim_filters(
        self,
        exclude: Collection[TaskType],
        *,
        cap: int | None,
        waiting: bool,
        exempt: Collection[TaskType],
    ) -> tuple[set[TaskType], dict[str, bool]]:
        """本轮认领要排除的类型与按载荷筛选的参数 (``claim_next_task``). ``waiting`` = 启动间隔未满: 只领免限类型与离线刮削.
        ``cap`` 为 ``None`` 时不限离线个数."""
        excluded = set(exclude)
        full = cap is not None and self.running >= cap
        offline_only = False
        if waiting:
            excluded |= {t for t in TaskType if t is not TaskType.SCRAPE and t not in exempt}
            offline_only = TaskType.SCRAPE not in exempt
        if full and offline_only:  # 联网的要等间隔、离线的满了: 整个类型不参与
            return excluded | {TaskType.SCRAPE}, {}
        filters: dict[str, bool] = {}
        if offline_only:
            filters["skip_online_scrapes"] = True
        if full:
            filters["skip_offline_scrapes"] = True
        return excluded, filters
