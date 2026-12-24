"""(fork) 被停机 / 强杀打断的整理任务: 不自动重排 (落盘只由用户本人发起), 启动时在告警栏说明."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from .. import failures
from ..db.models import TaskStatus, TaskType

if TYPE_CHECKING:
    from ..db.repository import Repository

ALERT_GROUP = "interrupted_organize"
RECENT = timedelta(days=7)
INTERRUPTED_MARKERS = ("应用关闭, 任务被中断", "上次运行异常退出, 任务被中断")


async def alert_interrupted_organize(repo: Repository) -> int:
    """最近几天被打断、还没重试过的整理任务合成一条告警; 返回条数."""
    since = datetime.now(UTC) - RECENT
    rows = await repo.list_tasks(statuses=[TaskStatus.FAILED], task_types=[TaskType.ORGANIZE], limit=200)
    found = 0
    for task in rows:
        finished = task.finished_at
        if finished is not None and finished.tzinfo is None:
            finished = finished.replace(tzinfo=UTC)
        error = task.error or ""
        if not error.startswith(INTERRUPTED_MARKERS) or (finished is not None and finished < since):
            continue
        if (task.result or {}).get("_retried_by") is not None:
            continue
        found += 1
        failures.item(
            ALERT_GROUP,
            task.id,
            "有 {n} 个整理任务被中断, 没做完",
            f"任务 #{task.id}: {error}",
            hint="不会自动重跑; 到任务页查看, 确认后自己重试 (已挪过去的文件由整理记录对账接上)",
        )
    return found
