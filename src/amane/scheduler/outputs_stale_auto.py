"""(fork, 12-21 审计 O3) 重算采用做完后自动排一次 NFO 过期检查.

数据按新规则重算并采用之后, 已经写出的 NFO (成果清单里的整理记录) 就可能过期; 原先 ``OUTPUTS_STALE_CHECK`` 只能手动提交
(``POST /api/outputs/stale-check``), 没人点就一直不标「需要重写」. 现在启动自动重算 (``handlers/rule_rerun.py``) 的分组 (一次重算加它采用出来的离线刮削)
全部做完后, 若成果清单里有 NFO 整理记录, 自动排一次过期检查 (只读清单 / 第二层 / 主库, 不读 NAS, 不改文件, 不排整理); 每个分组只排一次 (分组参数标记).

**图片不在检查里**: 成果清单只给 NFO 行记依据 (``basis_*`` 列: 字段值、来源摘要、渲染设置), 图片行没有写出时的来源 / 定位记录, 没有东西可比;
要让图片也能查过期, 得先在写图片的地方把来源定位记进清单 (另起一件事).
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import TYPE_CHECKING

import structlog

from ..db.models import TaskGroupKind, TaskStatus, TaskType
from ..handlers.models import OutputsStaleCheckPayload
from ..library.outputs import OutputQuery, get_outputs

if TYPE_CHECKING:
    from ..db.repository import Repository

logger = structlog.get_logger()

__all__ = ["STALE_CHECK_FLAG", "OutputsStaleAuto"]

STALE_CHECK_FLAG = "stale_check_queued"
RULE_RERUN_SOURCE = "rule_rerun"
_ACTIVE = (TaskStatus.QUEUED, TaskStatus.RUNNING)


class OutputsStaleAuto:
    def __init__(self, repo: Repository) -> None:
        self._repo = repo

    @staticmethod
    async def _has_nfo_records() -> bool:
        store = get_outputs()
        if not store.enabled:
            return False
        query = OutputQuery(kind="nfo", present_only=True)
        return (await asyncio.to_thread(store.list_rows, query, limit=1))[1] > 0

    async def on_groups(self, group_ids: Sequence[int]) -> None:
        for group_id in dict.fromkeys(group_ids):
            group = await self._repo.get_task_group(group_id)
            if group is None or group.kind is not TaskGroupKind.RECOMPUTE:
                continue
            params = group.params or {}
            if params.get("source") != RULE_RERUN_SOURCE or params.get(STALE_CHECK_FLAG):
                continue
            if await self._repo.find_tasks(group_id=group_id, statuses=_ACTIVE):
                continue  # 重算与采用还没做完
            if not await self._has_nfo_records():
                continue  # 没有整理记录 (落盘前): 没有可过期的; 不写标记, 之后落盘再重算时仍会触发
            if not await self._repo.claim_group_flag(group_id, STALE_CHECK_FLAG):
                continue
            task = await self._repo.create_task_if_none_active(
                TaskType.OUTPUTS_STALE_CHECK, OutputsStaleCheckPayload(), priority=-1
            )
            logger.info("auto outputs stale check queued", group_id=group_id, task_id=task.id if task else None)
