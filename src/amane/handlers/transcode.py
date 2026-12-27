"""TRANSCODE_REPLACE (fork): 用转好的文件换掉片库里的旧文件, 或换回去. 只经 ``/api/transcode/replace`` 与 ``/restore`` 提交, 逻辑在 ``amane.transcode.replace``."""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from ..concurrency.detached import Stalled
from ..db.transcode_models import ReplaceRule
from ..observability.recorder import get_task_id
from ..transcode.folders import BadFolder, outside_libraries
from ..transcode.records import plan_of, turn_of
from ..transcode.replace import CannotReplace, NotYet, Replacer
from ..transcode.turn import Turner
from ._common import LibraryTaskLocks
from .models import TranscodeReplacePayload, TranscodeReplaceResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from pathlib import Path

    from ..config import HotSettings
    from ..db.repository import Repository
    from ..db.transcode_models import TranscodeJob
    from ..media import ResourceStore
    from ..net.http import WebClient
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
        resource_store: ResourceStore | None = None,
        web_client: WebClient | None = None,
        safe_dirs: list[Path] | None = None,
        watermark_dir: Path | None = None,
    ) -> None:
        super().__init__(payload_t=TranscodeReplacePayload, result_t=TranscodeReplaceResult)
        self._repo = repo
        self._hot = hot
        self._hot_source = hot_source
        self._store = resource_store
        self._web = web_client
        self._safe_dirs = safe_dirs
        self._watermarks = watermark_dir
        self._locks = library_locks if library_locks is not None else LibraryTaskLocks()
        self._result = TranscodeReplaceResult()
        self._later: list[tuple[int, int, str]] = []

    async def handle(self, payload: TranscodeReplacePayload) -> TaskResult[TranscodeReplaceResult]:
        job_ids = list(dict.fromkeys(payload.job_ids))
        self._result = result = TranscodeReplaceResult(total=len(job_ids), restore=payload.restore)
        hot = self._hot_source.hot() if self._hot_source is not None else self._hot
        try:
            keep = await outside_libraries(self._repo, hot.transcode.replaced_folder, "放换下来的旧文件")
            rule = ReplaceRule.of(hot.transcode)
            replacer = Replacer(self._repo, self._locks, keep, rule)
            turner = Turner(
                self._repo,
                self._locks,
                replacer,
                hot=hot,
                replaced=keep,
                rule=rule,
                resource_store=self._store,
                web_client=self._hot_source.web_client() if self._hot_source is not None else self._web,
                safe_dirs=self._safe_dirs,
                watermark_dir=self._watermarks,
            )
            self._later = []
            await self._claim(job_ids)
            for index, job_id in enumerate(job_ids):
                await self._one(replacer, turner, job_id, index)
            while later := self._later:  # 要等别的碟先换回的: 别的做完再试, 一轮都没换成就停
                self._later = []
                for job_id, index, _ in later:
                    await self._one(replacer, turner, job_id, index)
                if len(self._later) == len(later):
                    result.problems.extend(text for _, _, text in self._later)
                    break
        except (BadFolder, Stalled) as exc:
            return TaskResult(False, result=result, error=str(exc))
        await self.report_progress(result.total, result.total)
        done = result.replaced or result.saved
        error = "都没换成, 原因见结果" if result.problems and not done else None
        return TaskResult(error is None, result=result, error=error)

    async def _claim(self, job_ids: list[int]) -> None:
        """点过替换的都记上这件任务 (还没轮到的也算): 免得常驻服务另排一件."""
        for job_id in job_ids:
            job = await self._repo.transcode_job(job_id)
            if job is not None and turn_of(job).stage is not None:
                await self._repo.change_transcode_turn(job_id, frm=None, task_id=get_task_id())

    async def _change(self, replacer: Replacer, turner: Turner, job: TranscodeJob) -> str:
        """返回停在哪: ``saved`` 旧的存好了等传, 否则 ``replaced``. 附带的说明记进结果."""
        turn = turn_of(job)
        # 点「替换」以前换进片库的 (没有 turn) 照原样换回
        earlier = turn.stage is None and (job.replaced_at is not None or plan_of(job).swap is not None)
        if self._result.restore:
            if turn.stage is None:
                await replacer.restore(job)
            else:
                await turner.restore(job)
            return "replaced"
        if earlier:
            await replacer.replace(job)
            return "replaced"
        stopped, note = await turner.replace(job)
        if note:
            self._result.notes.append(f"{job.number or job.source}: {note}")
        return stopped

    async def _one(self, replacer: Replacer, turner: Turner, job_id: int, index: int) -> None:
        result = self._result
        job = await self._repo.transcode_job(job_id)
        if job is None:
            result.problems.append(f"没有第 {job_id} 件转码")
            return
        name = job.number or job.source
        await self.report_progress(index, result.total, name)
        try:
            stopped = await self._change(replacer, turner, job)
        except NotYet as exc:
            self._later.append((job_id, index, f"{name}: {exc}"))
        except CannotReplace as exc:
            result.problems.append(f"{name}: {exc}")
        else:
            if stopped == "saved":
                result.saved += 1
            else:
                result.replaced += 1

    def failure_result(self, payload: TranscodeReplacePayload) -> TranscodeReplaceResult:
        """取消或崩溃时留下已换的部分."""
        return self._result
