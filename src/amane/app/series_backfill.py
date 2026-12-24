"""(fork, 12-21 系列门槛) 启动时补算存量系列的激活状态.

升级前的库没有 ``Series.activated_at``: 没弃置的影片 >= 2 部的系列补写激活时间 (只升不降, 已激活的不动). 补写出新激活的系列时,
已写出的 NFO 可能要变 (系列从「不写」变「写」, 或存量里 1 部系列的 NFO 还带着系列), 排一次全量 NFO 过期检查 (只读, 不读 NAS, 不排整理).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from .. import failures  # (fork)
from ..db.models import TaskType
from ..handlers.models import OutputsStaleCheckPayload

if TYPE_CHECKING:
    from ..db.repository import Repository
    from ..db.series_state import BackfillResult

logger = structlog.get_logger()

__all__ = ["backfill_series_state"]


async def backfill_series_state(repo: Repository) -> BackfillResult | None:
    """补算并记日志; 出错只记日志 (不拦启动). 返回补算结果."""
    try:
        with failures.startup("series_state", "启动时系列激活补算没做成"):
            result = await repo.backfill_series_activation()
            if result.newly_activated:
                await repo.create_task_if_none_active(
                    TaskType.OUTPUTS_STALE_CHECK, OutputsStaleCheckPayload(), priority=-1
                )
    except Exception:
        logger.warning("series activation backfill failed", exc_info=True)
        return None
    logger.info(
        "series activation backfilled",
        newly_activated=result.newly_activated,
        activated=result.total_activated,
        inactive=result.total_inactive,
    )
    return result
