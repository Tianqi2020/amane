"""(fork) 启动时补做以前因一时资源不够记了失败的任务. 整理只由用户本人发起: 整理任务不放回队列, 只进告警栏.

115 整理与撤销 (``CLOUD115_APPLY``) 也不放回: 以前失败的那些不能在升级后第一次启动时自己动用户的网盘.

会改媒体库 (片库盘) 文件的任务同样不放回 (Q386, 用户 12-30 定), 只在告警栏说有几个没重做 (``writes_library``).

写 JavLibrary 账号 / Emby 的任务只放回上次运行里失败的 (用户定; ``swap_start_stamp`` 记启动时刻).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import structlog

from .. import failures
from ..db.models import TaskStatus, TaskType
from ..db.repos.task_transient import RESULT_KEY, RESULT_RETRIED_BY_KEY
from ..transient import MARKERS

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from ..config import HotSettings
    from ..db.models import Task
    from ..db.repository import Repository

logger = structlog.get_logger("amane.scheduler")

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


WRITES_ACCOUNT = frozenset({TaskType.JAVLIBRARY_SYNC, TaskType.JAVLIBRARY_WANT, TaskType.ACTOR_PUSH})
"""写 JavLibrary 账号 / Emby: 只放回上次运行里失败的 (用户定: 「只重试上次运行的」)."""
START_FILE = "last-start.json"
HELD_KEY = "_revive_held"
"""写账号 / Emby 的任务结果里的记号: 某次启动判为不放回的, 以后启动一律不放回 (时钟走快时只按时间比, 会在以后的启动放回)."""


def swap_start_stamp(data_dir: Path, now: datetime) -> datetime | None:
    """记下这次启动的时刻 (连同上一笔), 返回上一笔; 没有、读不出或看得出时钟倒退过返回 ``None``.

    时钟倒退: 上一笔早于再上一笔, 或晚于这次. 这时失败时刻和启动时刻比不出先后, 按没有记录处理 (不放回, 只告警)."""
    path = data_dir / START_FILE
    previous: datetime | None = None
    earlier: datetime | None = None
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        previous = datetime.fromisoformat(saved["started_at"])
        if saved.get("previous"):
            earlier = datetime.fromisoformat(saved["previous"])
    except OSError, ValueError, KeyError, TypeError:
        pass
    try:
        partial = path.with_name(path.name + ".tmp")
        stamp = {"started_at": now.isoformat(), "previous": previous.isoformat() if previous else None}
        partial.write_text(json.dumps(stamp), encoding="utf-8")
        partial.replace(path)
    except OSError:  # 记不下: 下次按更早的那笔或没有处理
        logger.warning("start time not recorded", exc_info=True)
    if previous is not None and (
        previous > now or (earlier is not None and previous.timestamp() < earlier.timestamp())
    ):
        logger.warning("system clock went backwards since the last start", previous=previous.isoformat())
        return None
    return previous


def _failed_since(task: Task, since: datetime | None, until: datetime) -> bool:
    if since is None or task.finished_at is None:
        return False
    finished = task.finished_at
    if finished.tzinfo is None:
        finished = finished.replace(tzinfo=UTC)
    return since <= finished <= until  # 晚于这次启动的: 当时系统时钟走快了


def writes_library(task: Task, hot: HotSettings) -> bool:
    """重跑这个任务会不会改媒体库里的文件 (自己写, 或引出会写的后继)."""
    if task.type in ALWAYS_WRITES:
        return True
    if task.type in SYNCS_NFO:
        return hot.facet_dedup.sync_nfo and bool((task.payload or {}).get("sync_nfo"))
    # 扫描本身只读; 开着自动更新文件标记时, 它引出的 FILE_MARKS 改 NFO 与海报
    return task.type is TaskType.REFRESH and hot.file_marks.auto_update


async def revive_transient_failed(
    repo: Repository,
    task_types: Iterable[TaskType],
    hot: HotSettings,
    previous_start: datetime | None = None,
    this_start: datetime | None = None,
) -> int:
    """放回队列的条数; 整理任务与会改媒体库的任务不放, 只告诉用户有几个. 115 整理也不放.

    写账号 / Emby 的只放回 ``previous_start`` (上一次启动) 到 ``this_start`` (这次启动, 空 = 现在) 之间失败的; 前者空 = 一个都不放."""
    until = this_start or datetime.now(UTC)
    manual = (TaskType.ORGANIZE, TaskType.CLOUD115_APPLY)
    left: list[Task] = []

    older: list[Task] = []

    def leave(task: Task) -> bool:
        if writes_library(task, hot):
            left.append(task)
        elif task.type in WRITES_ACCOUNT and (
            HELD_KEY in (task.result or {}) or not _failed_since(task, previous_start, until)
        ):
            task.result = {**(task.result or {}), HELD_KEY: True}  # 随放回那次写事务一起落库
            older.append(task)
        else:
            return False
        return True

    revived = await repo.requeue_transient_failed((t for t in task_types if t not in manual), leave=leave)
    if left:
        failures.notice("revive_skipped_writes", value=str(len(left)))
    if older:
        failures.notice("revive_skipped_account", value=str(len(older)))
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
