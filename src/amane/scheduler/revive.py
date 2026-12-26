"""(fork) 启动时补做以前因一时资源不够记了失败的任务. 整理只由用户本人发起: 整理任务不放回队列, 只进告警栏.

115 整理与撤销 (``CLOUD115_APPLY``) 也不放回: 以前失败的那些不能在升级后第一次启动时自己动用户的网盘.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .. import failures
from ..db.models import TaskStatus, TaskType
from ..db.repos.task_transient import RESULT_KEY, RESULT_RETRIED_BY_KEY
from ..transient import MARKERS

if TYPE_CHECKING:
    from collections.abc import Iterable

    from ..db.repository import Repository

_LOOK_BACK = 1000


async def revive_transient_failed(repo: Repository, task_types: Iterable[TaskType]) -> int:
    """放回队列的条数; 整理任务不放, 只告诉用户有几个. 115 整理也不放."""
    manual = (TaskType.ORGANIZE, TaskType.CLOUD115_APPLY)
    revived = await repo.requeue_transient_failed(t for t in task_types if t not in manual)
    failed = await repo.list_tasks(statuses=(TaskStatus.FAILED,), task_types=(TaskType.ORGANIZE,), limit=_LOOK_BACK)
    stuck = [
        t
        for t in failed
        if any(marker in (t.error or "") for marker, _ in MARKERS)
        and not {RESULT_KEY, RESULT_RETRIED_BY_KEY} & set(t.result or {})
    ]
    if stuck:
        failures.note(
            "organize_transient_failed",
            f"有 {len(stuck)} 个整理任务以前因一时故障失败, 没有自动重做",
            stuck[0].error or "",
            threshold=1,
            hint="软件不会自己整理; 要做请到「任务」页对这些任务点「重试」",
        )
    return revived
