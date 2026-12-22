"""VIDEO_INFO_BACKFILL: 给还没有实际片长的文件补读视频信息 (画面大小、帧率、片长), 读完做片长核对.

只读容器头; 同时读取的文件数由 ``video_info.probe_concurrency`` 限制 (默认 2), 不压 NAS 网络盘.
已有片长的跳过, 每读完一个就写库, 因此任务中断或取消后再提交即从没读过的接着做.
"""

from __future__ import annotations

import asyncio
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..config import HotSettings
from ..library.rules import POINTER_EXTENSIONS
from ..media.video_probe import UNTRUSTED_DURATION_SUFFIXES, probe_video_size
from .duration_review import check_durations
from .models import VideoInfoBackfillPayload, VideoInfoBackfillResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..db.repository import Repository

logger = structlog.get_logger()

__all__ = ["VideoInfoBackfillHandler"]


class VideoInfoBackfillHandler(TaskHandler[VideoInfoBackfillPayload, VideoInfoBackfillResult]):
    def __init__(self, repo: Repository, hot: HotSettings) -> None:
        super().__init__(payload_t=VideoInfoBackfillPayload, result_t=VideoInfoBackfillResult)
        self._repo = repo
        self._hot = hot

    async def handle(self, payload: VideoInfoBackfillPayload) -> TaskResult[VideoInfoBackfillResult]:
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
