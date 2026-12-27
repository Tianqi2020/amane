"""TRANSCODE_REPLACE (fork): 用转好的文件换掉片库里的旧文件, 或换回去. 只经 ``/api/transcode/replace`` 与 ``/restore`` 提交, 逻辑在 ``amane.transcode.replace``."""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from ..cloud115.holds import HoldsUnavailable
from ..concurrency.detached import Stalled
from ..db.transcode_models import ReplaceRule
from ..transcode.folders import BadFolder, outside_libraries
from ..transcode.records import TranscodeWaits
from ..transcode.replace import CannotReplace, Replacer
from ._common import LibraryTaskLocks
from .models import TranscodeReplacePayload, TranscodeReplaceResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ..config import HotSettings
    from ..db.repository import Repository
    from ..db.transcode_models import TranscodeJob
    from .hot_source import HotSource

logger = structlog.get_logger()

__all__ = ["TranscodeReplaceHandler", "TranscodeReplacePayload", "TranscodeReplaceResult"]


class TranscodeReplaceHandler(TaskHandler[TranscodeReplacePayload, TranscodeReplaceResult]):
    def __init__(
        self,
        repo: Repository,
        hot: HotSettings,
        *,
        library_locks: LibraryTaskLocks | None = None,
        hot_source: HotSource | None = None,
    ) -> None:
        super().__init__(payload_t=TranscodeReplacePayload, result_t=TranscodeReplaceResult)
        self._repo = repo
        self._hot = hot
        self._hot_source = hot_source
        self._locks = library_locks if library_locks is not None else LibraryTaskLocks()
        self._result = TranscodeReplaceResult()

    async def handle(self, payload: TranscodeReplacePayload) -> TaskResult[TranscodeReplaceResult]:
        job_ids = list(dict.fromkeys(payload.job_ids))
        self._result = result = TranscodeReplaceResult(total=len(job_ids), restore=payload.restore)
        hot = self._hot_source.hot() if self._hot_source is not None else self._hot
        try:
            keep = await outside_libraries(self._repo, hot.transcode.replaced_folder, "放换下来的旧文件")
            replacer = Replacer(self._repo, self._locks, keep, ReplaceRule.of(hot.transcode))
            for index, job_id in enumerate(job_ids):
                await self._one(replacer.restore if payload.restore else replacer.replace, job_id, index)
        except (BadFolder, HoldsUnavailable, Stalled) as exc:
            return TaskResult(False, result=result, error=str(exc))
        await self.report_progress(result.total, result.total)
        error = "都没换成, 原因见结果" if result.problems and not result.replaced else None
        return TaskResult(error is None, result=result, error=error)

    async def _one(self, change: Callable[[TranscodeJob], Awaitable[TranscodeJob]], job_id: int, index: int) -> None:
        result = self._result
        job = await self._repo.transcode_job(job_id)
        if job is None:
            result.problems.append(f"没有第 {job_id} 件转码")
            return
        name = job.number or job.source
        await self.report_progress(index, result.total, name)
        try:
            await change(job)
        except TranscodeWaits:
            result.held += 1
        except CannotReplace as exc:
            result.problems.append(f"{name}: {exc}")
        else:
            result.replaced += 1

    def failure_result(self, payload: TranscodeReplacePayload) -> TranscodeReplaceResult:
        """取消或崩溃时留下已换的部分."""
        return self._result
