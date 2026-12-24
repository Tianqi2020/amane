"""VIDEO_INFO_BACKFILL: 给还没有实际片长的文件补读视频信息 (画面大小、帧率、片长), 读完做片长核对.

只读容器头; 同时读取的文件数由 ``video_info.probe_concurrency`` 限制 (默认 2), 不压 NAS 网络盘.
已有片长的跳过, 每读完一个就写库, 因此任务中断或取消后再提交即从没读过的接着做.

(fork) ``subtitles_only``: 不读视频, 把旧规则版本 (``SUBTITLE_RULE_VERSION``) 给的中字结论按现行规则重判. 平时存量字幕只有扫描媒体库 (``REFRESH``)
才会重判, 而扫描只由用户发起; 规则升版后启动时由 ``queue_subtitle_rejudge`` 自动排一次. 只读字幕文件、写库: 不改 NFO / 图片, 也不排「更新文件标记」.
"""

from __future__ import annotations

import asyncio
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..config import HotSettings
from ..db.models import TaskType
from ..library.rules import POINTER_EXTENSIONS
from ..library.subtitle_judgement import is_read_error
from ..media.video_probe import UNTRUSTED_DURATION_SUFFIXES, probe_video_size
from ..parsing.subtitle_language import SUBTITLE_RULE_VERSION
from ._common import judge_external_subtitle
from .duration_review import check_durations
from .models import VideoInfoBackfillPayload, VideoInfoBackfillResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..db.models import Task
    from ..db.repository import Repository

logger = structlog.get_logger()

__all__ = ["VideoInfoBackfillHandler", "queue_subtitle_rejudge"]


async def queue_subtitle_rejudge(repo: Repository) -> Task | None:
    """(fork) 启动时: 有旧规则版本判的字幕就排一次只读重判; 没有, 或已有这类任务在排队 / 运行时不排."""
    if not await repo.media_with_outdated_subtitles(SUBTITLE_RULE_VERSION, limit=1):
        return None
    task = await repo.create_task_if_none_active(
        TaskType.VIDEO_INFO_BACKFILL, VideoInfoBackfillPayload(subtitles_only=True), priority=-1
    )
    if task is not None:
        logger.info("subtitle rejudge queued", task_id=task.id, rule_version=SUBTITLE_RULE_VERSION)
    return task


class VideoInfoBackfillHandler(TaskHandler[VideoInfoBackfillPayload, VideoInfoBackfillResult]):
    def __init__(self, repo: Repository, hot: HotSettings) -> None:
        super().__init__(payload_t=VideoInfoBackfillPayload, result_t=VideoInfoBackfillResult)
        self._repo = repo
        self._hot = hot

    async def _rejudge_subtitles(self, library_id: int | None) -> TaskResult[VideoInfoBackfillResult]:
        rows = await self._repo.media_with_outdated_subtitles(SUBTITLE_RULE_VERSION, library_id=library_id)
        extensions = {lib.id: lib.subtitle_extensions or [] for lib in await self._repo.list_libraries()}
        result = VideoInfoBackfillResult(total=len(rows))
        held = await self._repo.held_media_ids([media.id for media in rows])  # (fork) 暂停处理
        result.held = len(held)
        rows = [media for media in rows if media.id not in held]
        for index, media in enumerate(rows, 1):
            await self.report_progress(index, len(rows), Path(media.path).name)
            assert media.id is not None
            try:
                state = await judge_external_subtitle(
                    Path(media.path), extensions.get(media.library_id, []), previous=media.subtitle_judgement
                )
            except OSError as exc:
                logger.warning("subtitle rejudge failed", media_file_id=media.id, error=str(exc))
                result.unreadable += 1
                continue
            # 原来就记没有字幕的: 这次仍没找到也写下来 (记上关联规则版本), 下次不再查.
            if (media.has_external_subtitle and not state.has_external_subtitle) or any(
                is_read_error(f) for f in state.judgement.get("files", [])
            ):
                result.unreadable += 1  # 网络盘没连上 / 字幕已不在: 不改库里的结论, 真删了的由扫描媒体库更新
                continue
            await self._repo.update_media_file(media.id, **state.changes_for(media))
            result.subtitles_judged += state.has_external_subtitle
            result.subtitles_changed += media.has_subtitle != state.has_subtitle
        logger.info(
            "subtitle rejudge completed",
            total=result.total,
            judged=result.subtitles_judged,
            changed=result.subtitles_changed,
            unreadable=result.unreadable,
        )
        return TaskResult(True, result=result)

    async def handle(self, payload: VideoInfoBackfillPayload) -> TaskResult[VideoInfoBackfillResult]:
        if payload.subtitles_only:
            return await self._rejudge_subtitles(payload.library_id)
        scope = await self._repo.list_duration_scope(payload.library_id)
        result = VideoInfoBackfillResult(total=len(scope))
        todo: deque[tuple[int, str]] = deque()
        held = await self._repo.held_media_ids([media_id for media_id, *_ in scope])  # (fork) 暂停处理
        for media_id, path, duration, metadata_id in scope:
            if media_id in held:
                result.held += 1
            elif duration is not None:
                result.skipped += 1
            elif Path(path).suffix.lower() in POINTER_EXTENSIONS:
                result.unreadable += 1
            elif Path(path).suffix.lower() in UNTRUSTED_DURATION_SUFFIXES:
                result.untrusted += 1
            else:
                todo.append((media_id, path))

        config = self._hot.video_info
        done = 0
        pending = len(todo)

        async def worker() -> None:
            nonlocal done
            while todo:
                media_id, path = todo.popleft()
                size = await probe_video_size(Path(path))
                if size is None or size.duration is None:
                    result.unreadable += 1
                else:
                    updated = await self._repo.update_media_file(
                        media_id,
                        video_width=size.width,
                        video_height=size.height,
                        video_frame_rate=size.frame_rate,
                        duration=size.duration,
                    )
                    if updated is None:  # 读的当口文件行已被删
                        result.unreadable += 1
                    else:
                        result.probed += 1
                done += 1
                await self.report_progress(done, pending, Path(path).name)

        await self.report_progress(0, pending, "probe")
        async with asyncio.TaskGroup() as group:
            for _ in range(min(config.probe_concurrency, max(pending, 1))):
                group.create_task(worker())

        # 范围内所有已绑定影片都核对 (含此前已读好的): 上一轮中断时没来得及核对的也在这里补上.
        scoped = sorted({metadata_id for _, _, _, metadata_id in scope if metadata_id is not None})
        if scoped:
            summary = await check_durations(self._repo, config, scoped)
            result.duration_checked = summary.checked
            result.duration_flagged = summary.created
        logger.info(
            "video info backfill completed",
            total=result.total,
            skipped=result.skipped,
            untrusted=result.untrusted,
            probed=result.probed,
            unreadable=result.unreadable,
            flagged=result.duration_flagged,
        )
        return TaskResult(True, result=result)
