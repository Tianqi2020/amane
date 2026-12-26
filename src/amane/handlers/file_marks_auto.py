"""FILE_MARKS: 更新模式的自动「更新文件标记」.

扫描发现一个已整理视频的中字生效值变了 (见 ``RefreshHandler``), 排来本任务: 就地校正 NFO 里和文件相关的标签,
并用 Resource 里的无水印原图重做 poster / thumb 的角标. 做法与手动「更新文件标记」共用 ``update_file_marks``,
不改文件名与 Metadata, 写盘走 fsops 与 ``FILE_MARKS`` 回收批次, 测试模式下可一键还原.

执行时重新检测字幕, 以当时的字幕为准 (触发时记下的旧值 → 新值只用于说明原因); 执行前再核对一次设置与「已整理、有 NFO」.
"""

from __future__ import annotations

from contextlib import AsyncExitStack
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..db.holds import HELD_LABEL
from ..media.nfo_marks import FileMarksNfoOutcome
from ._common import LibraryTaskLocks, judge_external_subtitle
from .file_marks import FileMarksItem, auto_marks_ineligible_reason, update_file_marks
from .hot_source import HotSource
from .models import FileMarksImageOutcome, FileMarksPayload, FileMarksTaskResult
from .protocol import TaskHandler, TaskResult
from .refresh import chinese_file_read_failed, chinese_subtitle_files, subtitle_detection_disabled

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ..config import HotSettings
    from ..db.repository import Repository
    from ..media import ResourceStore
    from ..net.http import WebClient

logger = structlog.get_logger()

__all__ = ["FileMarksHandler"]


class FileMarksHandler(TaskHandler[FileMarksPayload, FileMarksTaskResult]):
    def __init__(
        self,
        repo: Repository,
        hot: HotSettings,
        resource_store: ResourceStore,
        web_client: WebClient,
        *,
        safe_dirs: Sequence[Path] | None = (),
        watermark_dir: Path | None = None,
        library_locks: LibraryTaskLocks | None = None,
        hot_source: HotSource | None = None,
    ) -> None:
        super().__init__(payload_t=FileMarksPayload, result_t=FileMarksTaskResult)
        self._repo = repo
        self._hot_fixed = hot
        self._store = resource_store
        self._client = web_client
        self._safe_dirs = safe_dirs
        self._watermark_dir = watermark_dir
        self._locks = library_locks if library_locks is not None else LibraryTaskLocks()
        self._hot_source = hot_source

    def _hot(self) -> HotSettings:
        return self._hot_source.hot() if self._hot_source is not None else self._hot_fixed

    def _web_client(self) -> WebClient:
        client = self._hot_source.web_client() if self._hot_source is not None else None
        return client if client is not None else self._client

    @staticmethod
    def _skipped(payload: FileMarksPayload, reason: str, *, path: str | None = None) -> TaskResult[FileMarksTaskResult]:
        logger.info("auto file marks skipped", media_file_id=payload.media_file_id, path=path, reason=reason)
        return TaskResult(
            success=True,
            result=FileMarksTaskResult(
                media_file_id=payload.media_file_id, path=path, skipped=reason, trigger=payload.reason
            ),
        )

    def _held(self, payload: FileMarksPayload, path: str) -> TaskResult[FileMarksTaskResult]:
        result = self._skipped(payload, HELD_LABEL, path=path)
        assert isinstance(result.result, FileMarksTaskResult)
        result.result.held = 1
        return result

    async def handle(self, payload: FileMarksPayload) -> TaskResult[FileMarksTaskResult]:
        hot = self._hot()
        media = await self._repo.get_media_file(payload.media_file_id)
        if media is None:
            return self._skipped(payload, "视频已不在库里")
        if not hot.file_marks.auto_update:
            return self._skipped(payload, "自动更新文件标记已关闭", path=media.path)
        library = await self._repo.get_library(media.library_id)
        if library is None:
            return self._skipped(payload, "所属媒体库不存在", path=media.path)
        if await self._repo.held_media_ids([media.id]):  # (fork)
            return self._held(payload, media.path)

        async with AsyncExitStack() as stack:
            # 与整理 / 删除 / 手动更新文件标记同一把库锁; 任务里等锁, 不像手动接口那样直接 409.
            assert library.id is not None
            await stack.enter_async_context(await self._locks.get(library.id))
            # 等锁期间文件可能被整理挪走或删掉: 拿到锁后重读.
            # 库设置 (整理去向、链接模板、字幕扩展名) 也可能在等锁期间改过, 一并重读.
            media = await self._repo.get_media_file(payload.media_file_id)
            if media is None:
                return self._skipped(payload, "视频已不在库里")
            library = await self._repo.get_library(library.id)
            if library is None:
                return self._skipped(payload, "所属媒体库不存在", path=media.path)
            if await self._repo.held_media_ids([media.id]):  # (fork) 等锁期间才加的标记
                return self._held(payload, media.path)
            reason = await auto_marks_ineligible_reason(self._repo, media, library)
            if reason is not None:
                return self._skipped(payload, f"不满足自动更新条件: {reason}", path=media.path)
            # 以执行时的字幕为准: 库关了字幕发现, 或有→无时上次判成中文的那份偶发读不出, 生效值为假只是没读到,
            # 不能据此去掉 NAS 上的标记 (口径同扫描: 空文件 / 二进制等确定结论照常采用).
            try:
                state = await judge_external_subtitle(
                    Path(media.path), library.subtitle_extensions or [], previous=media.subtitle_judgement
                )
            except OSError:  # (fork)
                return self._skipped(payload, "字幕目录读不出, 不改 NFO 与图片", path=media.path)
            disabled = subtitle_detection_disabled(state.judgement)
            if disabled or (
                not state.has_subtitle
                and chinese_file_read_failed(
                    state.judgement, payload.subtitle_files or chinese_subtitle_files(media.subtitle_judgement)
                )
            ):
                why = "库已关闭字幕发现" if disabled else "原先判为中文的字幕读不出"
                return self._skipped(payload, f"{why}, 不改 NFO 与图片", path=media.path)
            if changes := state.changes_for(media):
                await self._repo.update_media_file(payload.media_file_id, **changes)
                media = await self._repo.get_media_file(payload.media_file_id)
                if media is None:
                    return self._skipped(payload, "视频已不在库里")
            logger.info(
                "auto file marks started",
                media_file_id=media.id,
                path=media.path,
                trigger=payload.reason,
                previous=payload.previous,
                current=payload.current,
                subtitle_files=payload.subtitle_files,
            )
            items = await update_file_marks(
                self._repo,
                [media],
                config=hot,
                resource_store=self._store,
                web_client=self._web_client(),
                safe_dirs=self._safe_dirs,
                watermark_dir=self._watermark_dir,
            )
        if not items:  # (fork) 更新途中才加的暂停处理标记
            return self._held(payload, media.path)
        item = items[0]
        result = self._result(payload, item)
        failed = item.nfo is FileMarksNfoOutcome.FAILED or item.images is FileMarksImageOutcome.FAILED
        logger.info(
            "auto file marks finished",
            media_file_id=item.id,
            path=item.path,
            has_subtitle=item.has_subtitle,
            nfo=item.nfo.value,
            nfo_added=item.nfo_added,
            nfo_removed=item.nfo_removed,
            images=item.images.value,
            poster=result.poster.value if result.poster else None,
            thumb=result.thumb.value if result.thumb else None,
            notes=item.notes,
        )
        if failed:
            # 失败的任务可在任务页重试 (按同样的载荷重新排, 重新检测字幕).
            return TaskResult(success=False, result=result, error="；".join(item.notes) or "更新文件标记失败")
        return TaskResult(success=True, result=result)

    @staticmethod
    def _result(payload: FileMarksPayload, item: FileMarksItem) -> FileMarksTaskResult:
        return FileMarksTaskResult(
            media_file_id=payload.media_file_id,
            path=item.path,
            trigger=payload.reason,
            has_subtitle=item.has_subtitle,
            nfo=item.nfo,
            nfo_added=item.nfo_added,
            nfo_removed=item.nfo_removed,
            images=item.images,
            poster=item.poster,
            thumb=item.thumb,
            notes=item.notes,
        )
