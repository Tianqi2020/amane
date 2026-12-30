"""TRANSCODE_REPLACE (fork): 用转好的文件换掉片库里的旧文件, 或换回去. 只经 ``/api/transcode/replace`` 与 ``/restore`` 提交, 逻辑在 ``amane.transcode.replace``."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import structlog

from ..concurrency.detached import Stalled
from ..db.transcode_models import ReplaceRule
from ..observability.recorder import get_task_id
from ..transcode.folders import BadFolder, outside_libraries
from ..transcode.records import plan_of, turn_of
from ..transcode.replace import CannotReplace, NotYet, ReplaceBoard, Replacer
from ..transcode.turn import Turner
from . import file as companions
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


@dataclass
class _Run:
    """一次任务的结果与等着重试的件. 同一个处理器可能同时跑几件任务 (用户调大了并发), 不能放在实例上."""

    result: TranscodeReplaceResult
    later: list[tuple[int, int, str, NotYet]] = field(default_factory=list)


class TranscodeReplaceHandler(TaskHandler[TranscodeReplacePayload, TranscodeReplaceResult]):
    def __init__(
        self,
        repo: Repository,
        hot: HotSettings,
        *,
        library_locks: LibraryTaskLocks | None = None,
        replace_board: ReplaceBoard | None = None,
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
        self._board = replace_board if replace_board is not None else ReplaceBoard()
        self._runs: dict[int, _Run] = {}
        """``id(payload)`` → 在跑的那一次: ``failure_result`` 收到的是同一个载荷对象."""

    async def handle(self, payload: TranscodeReplacePayload) -> TaskResult[TranscodeReplaceResult]:
        job_ids = list(dict.fromkeys(payload.job_ids))
        result = TranscodeReplaceResult(total=len(job_ids), restore=payload.restore)
        self._runs[id(payload)] = run = _Run(result)
        hot = self._hot_source.hot() if self._hot_source is not None else self._hot
        try:
            keep = await outside_libraries(self._repo, hot.transcode.replaced_folder, "放换下来的旧文件")
            rule = ReplaceRule.of(hot.transcode)
            replacer = Replacer(self._repo, self._locks, keep, rule, board=self._board)
            turner = Turner(
                self._repo,
                self._locks,
                replacer,
                hot=hot,
                replaced=keep,
                rule=rule,
                write_companions=companions.write_companions,
                companion_targets=companions.companion_targets,
                resource_store=self._store,
                web_client=self._hot_source.web_client() if self._hot_source is not None else self._web,
                safe_dirs=self._safe_dirs,
                watermark_dir=self._watermarks,
            )
            await self._claim(job_ids)
            for index, job_id in enumerate(job_ids):
                await self._one(run, replacer, turner, job_id, index)
            while later := run.later:  # 要等别的碟先换回的: 别的做完再试, 一轮都没换成就停
                run.later = []
                for job_id, index, _, _ in later:
                    await self._one(run, replacer, turner, job_id, index)
                if len(run.later) == len(later):
                    for job_id, _, name, blocked in run.later:
                        result.problems.append(f"{name}: {blocked}")
                        await turner.hold(job_id, blocked)
                    break
        except (BadFolder, Stalled) as exc:
            self._runs.pop(id(payload), None)
            return TaskResult(False, result=result, error=str(exc))
        await self.report_progress(result.total, result.total)
        self._runs.pop(id(payload), None)
        done = result.replaced or result.saved
        error = "都没换成, 原因见结果" if result.problems and not done else None
        return TaskResult(error is None, result=result, error=error)

    async def _claim(self, job_ids: list[int]) -> None:
        """点过替换的都记上这件任务 (还没轮到的也算): 免得常驻服务另排一件."""
        for job_id in job_ids:
            job = await self._repo.transcode_job(job_id)
            if job is not None and turn_of(job).stage is not None:
                await self._repo.change_transcode_turn(job_id, frm=None, task_id=get_task_id())

    async def _change(self, run: _Run, replacer: Replacer, turner: Turner, job: TranscodeJob) -> str:
        """返回停在哪: ``saved`` 旧的存好了等传, 否则 ``replaced``. 附带的说明记进结果."""
        turn = turn_of(job)
        # 点「替换」以前换进片库的 (没有 turn) 照原样换回
        earlier = turn.stage is None and (job.replaced_at is not None or plan_of(job).swap is not None)
        if run.result.restore:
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
            run.result.notes.append(f"{job.number or job.source}: {note}")
        return stopped

    async def _one(self, run: _Run, replacer: Replacer, turner: Turner, job_id: int, index: int) -> None:
        result = run.result
        job = await self._repo.transcode_job(job_id)
        if job is None:
            result.problems.append(f"没有第 {job_id} 件转码")
            return
        name = job.number or job.source
        await self.report_progress(index, result.total, name)
        try:
            stopped = await self._change(run, replacer, turner, job)
        except NotYet as exc:
            run.later.append((job_id, index, name, exc))
        except CannotReplace as exc:
            result.problems.append(f"{name}: {exc}")
        else:
            if stopped == "saved":
                result.saved += 1
            else:
                result.replaced += 1

    def failure_result(self, payload: TranscodeReplacePayload) -> TranscodeReplaceResult:
        """取消或崩溃时留下已换的部分."""
        run = self._runs.pop(id(payload), None)
        return run.result if run is not None else TranscodeReplaceResult(restore=payload.restore)
