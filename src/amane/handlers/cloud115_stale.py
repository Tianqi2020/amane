"""(fork, R-94) 升级前就排着的 115 整理任务: 载荷里没记提交时看到的清单, 由系统取消, 也不许重试.

只按载荷里的确定字段认: 执行整理 (不是撤销) 却没有 ``seen``. 现在的提交入口一定带 ``seen``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal, Protocol

import structlog

from ..db.models import TaskStatus, TaskType, system_cancel_error
from ..db.repository import Repository

logger = structlog.get_logger()

STALE_APPLY_ALERT = "cloud115_apply_stale"
STALE_APPLY_MESSAGE = "这个 115 整理任务没记你看过的清单: 到 115 网盘 › 整理看当前清单后再点执行"


class _AlertSink(Protocol):
    def raise_alert(self, key: str, code: str, severity: Literal["error", "warning"], **params: str) -> bool: ...


def is_unreviewed_apply(task_type: TaskType, payload: Mapping[str, object] | None) -> bool:
    if task_type != TaskType.CLOUD115_APPLY:
        return False
    data = payload or {}
    return data.get("undo_batch") is None and data.get("seen") is None


async def cancel_unreviewed_applies(repo: Repository, alerts: _AlertSink) -> int:
    """启动时、worker 认领之前调用: 取消排着队的老任务并告警. 返回取消了几个."""
    queued = await repo.find_tasks(statuses=[TaskStatus.QUEUED], task_types=[TaskType.CLOUD115_APPLY])
    ids = [t.id for t in queued if t.id is not None and is_unreviewed_apply(t.type, t.payload)]
    if not ids:
        return 0
    cancelled = await repo.fail_queued_tasks(error=system_cancel_error(STALE_APPLY_MESSAGE), task_ids=ids)
    if cancelled:
        logger.warning("unreviewed cloud115 apply tasks cancelled", count=cancelled)
        alerts.raise_alert(STALE_APPLY_ALERT, STALE_APPLY_ALERT, "warning", count=str(cancelled))
    return cancelled
