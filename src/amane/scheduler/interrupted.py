"""(fork) 被停机 / 强杀打断、不会自动续做的任务: 启动时在告警栏说明是什么、怎么重试; 顺带清掉强杀留下的 NFO 临时文件."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from .. import failures
from ..db.models import TaskStatus, TaskType
from ..db.repos.task_transient import announce_organize_dropped
from ..handlers.cloud115_stale import STALE_APPLY_MESSAGE, is_unreviewed_apply
from ..media.stale_tmp import STALE_AFTER_S, remove_stale_nfo_tmps

if TYPE_CHECKING:
    from ..db.repository import Repository

ALERT_GROUP = "interrupted_tasks"
RECENT = timedelta(days=7)
INTERRUPTED_MARKERS = (
    "应用关闭, 任务被中断",
    "上次运行异常退出, 任务被中断",
    "Task marked as failed due to application restart",
)

TASK_NAMES: dict[TaskType, str] = {
    TaskType.SCRAPE: "刮削",
    TaskType.ORGANIZE: "整理",
    TaskType.REFRESH: "扫描",
    TaskType.CLEANUP: "清理",
    TaskType.UPSCALE: "超分",
    TaskType.R18_IMPORT: "R18 导入",
    TaskType.R18_ROLLBACK: "R18 退回上一版",  # (fork)
    TaskType.ACTOR_SCRAPE: "演员刮削",
    TaskType.RESCRAPE: "重新刮削",
    TaskType.SCAN_INVALID: "扫描无效文件",
    TaskType.DELETE: "删除",
    TaskType.SEMANTIC_INDEX: "语义索引",
    TaskType.SEMANTIC_BENCHMARK: "性能测试",
    TaskType.ACTOR_PUSH: "推送演员",
    TaskType.TEST_MODE_UNDO: "撤回测试模式",
    TaskType.SERIES_REFRESH: "系列作品",
    TaskType.DISCARD: "弃置影片",
    TaskType.DISCARD_RESTORE: "撤销弃置",
    TaskType.FACET_DEDUP: "查找重复",
    TaskType.NFO_FIELD_SYNC: "同步 NFO 名称",
    TaskType.VIDEO_INFO_BACKFILL: "补读视频信息",
    TaskType.POSTER_UPSCALE: "补做海报超分",
    TaskType.TAG_TRANSLATION_REPAIR: "修复标签译名",
    TaskType.NFO_TAG_REPAIR: "清理旧 NFO 标签",
    TaskType.GENRE_CANONICALIZE: "按类别表收敛标签",
    TaskType.TAG_TRANSLATE_LEFTOVER: "翻译残留标签",
    TaskType.ACTOR_OVERVIEW_TRANSLATE: "翻译演员简介",
    TaskType.LEGACY_CLEANUP: "清除旧文件",
    TaskType.DISCARD_MOVIE_NFO: "补写 movie.nfo",
    TaskType.DISCARD_DATA_PACK: "补写 .data 包",
    TaskType.SOURCES_BACKFILL: "补全来源库",
    TaskType.SOURCES_PAGES_CHECK: "核对页面原文",
    TaskType.LINEAGE_BACKFILL: "补记第二层",
    TaskType.SOURCE_GAP_SCAN: "盘点暂时找不到的资料",  # (fork)
    TaskType.FACET_NAMES_SYNC: "同步片商 / 厂牌名",
    TaskType.OUTPUTS_CHECK: "核对成果清单",
    TaskType.PERFORMER_FLAG_SYNC: "同步变性/伪娘类演员名单",
    TaskType.PERFORMER_FLAG_RECOMPUTE: "重算变性/伪娘类演员标记",
    TaskType.JAVLIBRARY_SYNC: "同步 JavLibrary 账号",
    TaskType.COMPILATION_SYNC: "识别合集",
    TaskType.JAVLIBRARY_WANT: "写 JavLibrary「我想要」",
    TaskType.FORUM_SEARCH: "论坛搜索与下载",
    TaskType.FILE_MARKS: "更新文件标记",
    TaskType.ACTOR_DUP_MERGE: "合并重复演员",
    TaskType.REVIEW_REJUDGE: "冲突审核重审",
    TaskType.OUTPUTS_STALE_CHECK: "检查 NFO 是否过期",
    TaskType.RECOMPUTE: "离线重算",
    TaskType.NAME_LOCALIZE: "生成名称中文版",
    TaskType.CLOUD115_SCAN: "盘点 115 网盘",
    TaskType.TRANSCODE_REPLACE: "把转好的换进片库",
    TaskType.CLOUD115_APPLY: "整理 115 网盘",
}

_NFO_WRITERS = (TaskType.NFO_FIELD_SYNC, TaskType.FILE_MARKS, TaskType.ORGANIZE)
"""被打断时可能在媒体目录留下 NFO 临时文件、且载荷里写明了影片或文件的类型."""


async def alert_interrupted(repo: Repository) -> int:
    """最近几天被打断、还没重试过、之后也没有同样的任务做完过的合成一条告警; 返回条数."""
    since = datetime.now(UTC) - RECENT
    # (fork) 库里筛, 不限条数
    interrupted = await repo.list_interrupted_tasks(INTERRUPTED_MARKERS, since)
    cut = [task for task in interrupted if (task.result or {}).get("_retried_by") is None]
    settled = await repo.done_again_later(cut)
    found = 0
    for task in cut:
        if task.id in settled:
            continue
        found += 1
        error = task.error or ""
        name = TASK_NAMES[task.type]
        note = " (落盘只由你本人发起; 已挪过去的文件由整理记录对账接上)" if task.type is TaskType.ORGANIZE else ""
        if is_unreviewed_apply(task.type, task.payload):  # (fork, R-94) 点「重试」会回 409
            failures.item(
                f"{ALERT_GROUP}_unreviewed",
                task.id,
                "有 {n} 个升级前的 115 整理任务被中断, 不能重试",
                f"{name}任务 #{task.id}: {error}",
                hint=STALE_APPLY_MESSAGE,
            )
            continue
        failures.item(
            ALERT_GROUP,
            task.id,
            "有 {n} 个任务被中断, 没做完",
            f"{name}任务 #{task.id}{note}: {error}",
            hint="不会自动重跑; 到任务页打开这个任务看做到哪一步, 确认后点「重试」",
        )
    return found


async def alert_organize_dropped(repo: Repository, *, now: datetime | None = None) -> int:
    """(fork) 放回时去掉过整理的改名同步 (多半是上次关停时放回的, 那时的告警随进程没了); 返回条数."""
    tasks = await repo.organize_dropped_tasks((now or datetime.now(UTC)) - RECENT)
    for task in tasks:
        announce_organize_dropped(task.id or 0, task.payload or {})
    return len(tasks)


async def _media_directories(repo: Repository) -> list[Path]:
    """正停在 RUNNING (上次没收尾) 的 NFO 写入任务涉及的影片目录. 须在清扫 RUNNING 之前调."""
    directories: dict[Path, None] = {}
    for task in await repo.list_tasks(statuses=[TaskStatus.RUNNING], task_types=list(_NFO_WRITERS), limit=1000):
        payload = task.payload or {}
        files = []
        if ids := payload.get("metadata_ids"):
            files = await repo.list_media_files(metadata_ids=sorted(ids), limit=None)
        for file_id in payload.get("media_file_ids") or []:
            if (media := await repo.get_media_file(file_id)) is not None:
                files.append(media)
        directories.update(dict.fromkeys(Path(media.path).parent for media in files))
    return list(directories)


_cleanups: set[asyncio.Task[None]] = set()


async def schedule_tmp_cleanup(repo: Repository, *, delay: float = STALE_AFTER_S) -> None:
    """记下要看的目录, 过了「放了一阵」的时限再删 (刚强杀完, 留下的文件还很新)."""
    directories = await _media_directories(repo)
    if not directories:
        return

    async def run() -> None:
        await asyncio.sleep(delay)
        await asyncio.to_thread(remove_stale_nfo_tmps, directories)

    task = asyncio.create_task(run())
    _cleanups.add(task)
    task.add_done_callback(_cleanups.discard)
