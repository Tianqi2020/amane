"""(fork, 12-21 审计 O3) 自动重跑做完后自动排一次 NFO 过期检查.

数据按新规则重算之后, 已经写出的 NFO (成果清单里的整理记录) 就可能过期; 原先 ``OUTPUTS_STALE_CHECK`` 只能手动提交
(``POST /api/outputs/stale-check``), 没人点就一直不标「需要重写」. 现在下面四种自动重跑做完后, 若成果清单里有 NFO 整理记录, 自动排一次全部 NFO 的
过期检查 (只读清单 / 第二层 / 主库, 不读 NAS, 不改文件, 不排整理):

- 影片: 规则重跑 (``handlers/rule_rerun.py``) 与模型补算 (``scheduler/auto_model_rerun.py``), 含它们采用出来的离线刮削;
- 演员与分类的规则重跑 (``handlers/facet_rule_rerun.py``): 演员改名、系列 / 片商合并同样会让 NFO 里的名字过期.

几种重跑是一个接一个的 (影片 → 演员 → 分类): 还有没做完的就先等, 整串做完只查一次. 做过检查的分组在参数里记 ``stale_check_queued``;
哪些分组还没查全从库里看, 不看通知里是哪一组, 通知没到就重启的由启动时那次 (``on_groups([])``) 补上.

**图片不在检查里**: 成果清单只给 NFO 行记依据 (``basis_*`` 列: 字段值、来源摘要、渲染设置), 图片行没有写出时的来源 / 定位记录, 没有东西可比;
要让图片也能查过期, 得先在写图片的地方把来源定位记进清单 (另起一件事).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING

import structlog

from ..db.models import TaskGroupKind
from ..handlers.facet_rule_rerun import ACTOR_RERUN_SOURCE, FACET_RERUN_SOURCE
from ..library.outputs import OutputQuery, get_outputs
from .auto_model_rerun import SOURCE as MODEL_RERUN_SOURCE

if TYPE_CHECKING:
    from ..db.repository import Repository

logger = structlog.get_logger()

__all__ = ["STALE_CHECK_FLAG", "OutputsStaleAuto"]

STALE_CHECK_FLAG = "stale_check_queued"
RULE_RERUN_SOURCE = "rule_rerun"
SOURCES: dict[TaskGroupKind, tuple[str, ...]] = {
    TaskGroupKind.RECOMPUTE: (RULE_RERUN_SOURCE, MODEL_RERUN_SOURCE),
    TaskGroupKind.SYSTEM: (ACTOR_RERUN_SOURCE, FACET_RERUN_SOURCE),
}


class OutputsStaleAuto:
    def __init__(self, repo: Repository, underway: Callable[[], Awaitable[bool]] | None = None) -> None:
        self._repo = repo
        self._underway = underway
        """规则重跑整串走完没有 (``FacetRuleRerun.underway``)."""

    @staticmethod
    async def _has_nfo_records() -> bool:
        store = get_outputs()
        if not store.enabled:
            return False
        query = OutputQuery(kind="nfo", present_only=True)
        return (await asyncio.to_thread(store.list_rows, query, limit=1))[1] > 0

    async def on_groups(self, group_ids: Sequence[int]) -> None:
        unchecked = [
            group_id
            for kind, sources in SOURCES.items()
            for group_id in await self._repo.rerun_groups_without_flag(kind, sources, STALE_CHECK_FLAG)
        ]
        if not unchecked or await self._repo.rerun_active([s for sources in SOURCES.values() for s in sources]):
            return
        if self._underway is not None and await self._underway():
            return
        if not await self._has_nfo_records():
            return  # 没有整理记录 (落盘前): 没有可过期的; 不写标记, 之后落盘了仍会触发
        # 先排再写标记: 两步之间崩溃顶多多查一次 (还在排队的会并成一条), 不会漏
        task = await self._repo.queue_outputs_stale_check()
        for group_id in unchecked:
            await self._repo.claim_group_flag(group_id, STALE_CHECK_FLAG)
        logger.info("auto outputs stale check queued", group_ids=unchecked, task_id=task.id if task else None)
