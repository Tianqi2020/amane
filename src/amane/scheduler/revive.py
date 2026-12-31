"""(fork) 启动时补做以前因一时资源不够记了失败的任务. 整理只由用户本人发起: 整理任务不放回队列, 只进告警栏.

115 整理与撤销 (``CLOUD115_APPLY``) 也不放回: 以前失败的那些不能在升级后第一次启动时自己动用户的网盘.

会改媒体库 (片库盘) 文件的任务同样不放回 (Q386, 用户 12-30 定), 只在告警栏说有几个没重做 (``writes_library``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .. import failures
from ..db.models import TaskStatus, TaskType
from ..db.repos.task_transient import RESULT_KEY, RESULT_RETRIED_BY_KEY
from ..transient import MARKERS

if TYPE_CHECKING:
    from collections.abc import Iterable

    from ..config import HotSettings
    from ..db.models import Task
    from ..db.repository import Repository

_LOOK_BACK = 1000

ALWAYS_WRITES = frozenset(
    {
        TaskType.TRANSCODE_REPLACE,  # 换掉片库里的视频
        TaskType.NFO_FIELD_SYNC,  # 就地改 NFO
        TaskType.NFO_TAG_REPAIR,  # 排 NFO_FIELD_SYNC
        TaskType.DISCARD_MOVIE_NFO,  # 在弃置文件夹里写 movie.nfo
        TaskType.DISCARD_DATA_PACK,  # 在压缩包旁写 .data 包
        TaskType.FILE_MARKS,  # 就地改片库的 NFO 与带角标的海报
        TaskType.POSTER_UPSCALE,  # 换掉库内海报
    }
)
SYNCS_NFO = frozenset({TaskType.ACTOR_SCRAPE, TaskType.FACET_DEDUP, TaskType.ACTOR_DUP_MERGE, TaskType.REVIEW_REJUDGE})
"""载荷带 ``sync_nfo`` (用户发起的) 且设置 ``facet_dedup.sync_nfo`` 开着时, 改名 / 合并后会排 ``NFO_FIELD_SYNC``."""


def writes_library(task: Task, hot: HotSettings) -> bool:
    """重跑这个任务会不会改媒体库里的文件 (自己写, 或引出会写的后继)."""
    if task.type in ALWAYS_WRITES:
        return True
    if task.type in SYNCS_NFO:
        return hot.facet_dedup.sync_nfo and bool((task.payload or {}).get("sync_nfo"))
    # 扫描本身只读; 开着自动更新文件标记时, 它引出的 FILE_MARKS 改 NFO 与海报
    return task.type is TaskType.REFRESH and hot.file_marks.auto_update


async def revive_transient_failed(repo: Repository, task_types: Iterable[TaskType], hot: HotSettings) -> int:
    """放回队列的条数; 整理任务与会改媒体库的任务不放, 只告诉用户有几个. 115 整理也不放."""
    manual = (TaskType.ORGANIZE, TaskType.CLOUD115_APPLY)
    left: list[Task] = []

    def leave(task: Task) -> bool:
        if not writes_library(task, hot):
            return False
        left.append(task)
        return True

    revived = await repo.requeue_transient_failed((t for t in task_types if t not in manual), leave=leave)
    if left:
        failures.notice("revive_skipped_writes", value=str(len(left)))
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
