"""点过替换的件接着往下走 (常驻): 传完了提交任务换进片库 / 写内容, 两份都核对过了删本机的.

只看 ``plan.turn`` 在走的件; 那是处理用户提交的任务时才记下的, 没点过替换的从不动.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import TYPE_CHECKING

import structlog

from .. import failures  # (fork)
from ..concurrency.detached import Stalled
from ..db.models import TaskStatus, TaskType, is_cancel_error
from ..db.transcode_models import TurnStage
from ..handlers.models import TranscodeReplacePayload
from ..scheduler.interactive import interactive_priority
from .records import plan_of, turn_of
from .turn import ABANDONABLE, RESTORABLE, clear_local

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..app.alerts import AlertBoard
    from ..config import HotSettings
    from ..db.repository import Repository
    from ..db.transcode_models import TranscodeJob, Turn

logger = structlog.get_logger()

_EVERY_S = 15.0
_MAX_TRIES = 5
_ALERT = "transcode_turn"
_ROUND_FAILURE = "transcode_follow"  # (fork)
_UNFINISHED_BACK = "点了「换回」还没换完 (任务被中断、取消或没轮到): "


def _unfinished_back(job: TranscodeJob, turn: Turn) -> str:
    """换回没做成时的提示: 只提界面上这一件现在有的按钮."""
    if turn.stage in RESTORABLE:
        how = "要换回就再点「换回」, 要接着替换就点「接着做」"
    elif turn.stage not in ABANDONABLE:
        how = "点「接着做」做完剩下的"
    elif job.replaced_at is None and plan_of(job).swap is None:
        how = "要换回就点「不换了」, 要接着替换就点「接着做」"
    else:  # 已经换进片库或换到一半: 这时没有「换回」
        how = "先点「接着做」, 要换回等它做完再点「换回」"
    return _UNFINISHED_BACK + how


class Follower:
    def __init__(self, repo: Repository, hot: Callable[[], HotSettings], *, alerts: AlertBoard | None = None) -> None:
        self._repo = repo
        self._hot = hot
        self._alerts = alerts
        self._task: asyncio.Task[None] | None = None
        self._failed: dict[int, int] = {}  # (fork) 各件连续出错了几轮

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                with failures.watch(_ROUND_FAILURE, "自动接着做点过替换的件"):  # (fork)
                    await self.step()
            except Exception:
                logger.exception("following replacements failed")
            await asyncio.sleep(_EVERY_S)

    async def step(self) -> None:
        for job in await self._repo.transcodes_turning():
            try:
                await self._follow(job)
            except Stalled:
                continue  # 过后再看
            except Exception as exc:
                logger.exception("following a replacement failed", job=job.id)
                await self._count_failure(job, exc)
            else:
                if job.id is not None:
                    self._failed.pop(job.id, None)
        await self._remind()

    async def _count_failure(self, job: TranscodeJob, exc: Exception) -> None:
        """(fork) 这一件连续出错满次数就记到它的问题上 (告警栏随之提示), 用户点「接着做」再来."""
        assert job.id is not None
        count = self._failed[job.id] = self._failed.get(job.id, 0) + 1
        if count < failures.THRESHOLD:
            return
        del self._failed[job.id]
        problem = f"连续 {count} 次自动接着做都出错: {failures.reason_of(exc)}. 处理好后点「接着做」"
        await self._repo.change_transcode_turn(job.id, frm=None, problem=problem)

    async def _follow(self, job: TranscodeJob) -> None:
        turn = turn_of(job)
        if turn.problem:
            return
        if await self._asked_back(job, turn):
            return
        upload = self._hot().transcode.upload_replaced
        if not turn.back and turn.stage in (TurnStage.CONFIRMED, TurnStage.CLEARING):
            await clear_local(self._repo, job, self._hot())
        elif (
            turn.back
            or turn.stage in (TurnStage.SAVING, TurnStage.ARCHIVED)
            or (turn.stage == TurnStage.SWAPPED and not (turn.owed and upload))
            or (turn.stage == TurnStage.SAVED and not upload)
        ):
            await self._submit(job)

    async def _asked_back(self, job: TranscodeJob, turn: Turn) -> bool:
        """最近一次任务是用户点的换回、还没做完时, 这一轮跳过这件: 不替他往前做, 不删本机."""
        task = await self._repo.get_task(turn.task_id) if turn.task_id is not None else None
        if task is None or task.type != TaskType.TRANSCODE_REPLACE or not (task.payload or {}).get("restore"):
            return False
        if task.status in (TaskStatus.QUEUED, TaskStatus.RUNNING):
            return True  # 用户点的换回还排着或在做: 不删本机、不自动往前
        if turn.back:
            return False  # 换回到一半: 照旧由 _submit 接着排换回
        assert job.id is not None
        await self._repo.change_transcode_turn(job.id, frm=(turn.stage,), problem=_unfinished_back(job, turn))
        return True

    async def _submit(self, job: TranscodeJob) -> None:
        assert job.id is not None
        turn = turn_of(job)
        task = await self._repo.get_task(turn.task_id) if turn.task_id is not None else None
        if task is not None and task.status in (TaskStatus.QUEUED, TaskStatus.RUNNING):
            return
        if task is not None and task.status == TaskStatus.FAILED and is_cancel_error(task.error):
            await self._repo.change_transcode_turn(job.id, frm=(turn.stage,), problem="已停下, 点「接着做」继续")
            return
        if turn.tries >= _MAX_TRIES:
            await self._repo.change_transcode_turn(
                job.id, frm=(turn.stage,), problem="做了几次都没做成, 看任务结果, 处理好后点「接着做」"
            )
            return
        payload = TranscodeReplacePayload(job_ids=[job.id], restore=turn.back)
        priority = interactive_priority(self._hot(), TaskType.TRANSCODE_REPLACE)
        queued = await self._repo.create_task(TaskType.TRANSCODE_REPLACE, payload, priority=priority)
        await self._repo.change_transcode_turn(job.id, frm=None, task_id=queued.id, tries=turn.tries + 1)

    async def _remind(self) -> None:
        if self._alerts is None:
            return
        stuck = [turn_of(job) for job in await self._repo.transcodes_turning()]
        problems = [turn.problem for turn in stuck if turn.problem]
        if problems:
            self._alerts.raise_alert(_ALERT, _ALERT, "warning", count=str(len(problems)), error=problems[0])
        else:
            self._alerts.clear(_ALERT)
