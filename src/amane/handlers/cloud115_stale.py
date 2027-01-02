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
    """启动时、worker 认领之前调用: 取消排着队的老任务并告警. 返回这次取消了几个.

    告警只在内存里: 取消之后还没提交过新的整理, 每次启动重新挂上.
    """
    queued = await repo.find_tasks(statuses=[TaskStatus.QUEUED], task_types=[TaskType.CLOUD115_APPLY])
    ids = [t.id for t in queued if t.id is not None and is_unreviewed_apply(t.type, t.payload)]
    cancelled = 0
    if ids:
        cancelled = await repo.fail_queued_tasks(error=system_cancel_error(STALE_APPLY_MESSAGE), task_ids=ids)
    if cancelled:
        logger.warning("unreviewed cloud115 apply tasks cancelled", count=cancelled)
    if unhandled := cancelled or await _cancelled_since_last_apply(repo):
        alerts.raise_alert(STALE_APPLY_ALERT, STALE_APPLY_ALERT, "warning", count=str(unhandled))
    return cancelled


_PAGE = 20


async def _cancelled_since_last_apply(repo: Repository) -> int:
    """最近一次提交的整理之后没有别的整理时, 被取消的老任务个数; 撤销不算提交整理.

    载荷里有整份清单指纹, 可能很大: 从新到旧分页读, 碰到第一条不是被取消的整理就停."""
    count = 0
    offset = 0
    while True:
        tasks = await repo.list_tasks(task_types=[TaskType.CLOUD115_APPLY], limit=_PAGE, offset=offset)
        for task in tasks:
            if (task.payload or {}).get("undo_batch") is not None:
                continue
            if STALE_APPLY_MESSAGE not in (task.error or ""):
                return count
            count += 1
        if len(tasks) < _PAGE:
            return count
        offset += _PAGE
