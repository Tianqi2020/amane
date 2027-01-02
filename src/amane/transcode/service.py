"""转码的常驻服务: 排队, 一次转一个文件, 该让的时候让.

- 一直开着, 有事就做; 用户可以暂停, 开关存库, 重启后照旧. 做了一半的接着做.
- 翻译要用显卡、不在允许的时段、内存不够时先停下, 条件恢复后自动接着做; 停下时正在编的那一段作废, 已编好的留着.
- 输出文件夹不在、硬盘满、显卡不能编码等影响全部的问题使它自己停下并在告警栏提醒, 用户点继续才再来.
"""

from __future__ import annotations

import asyncio
import errno
import shutil
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..concurrency.detached import Stalled, within
from ..db.models import TaskStatus
from ..db.transcode_models import TranscodeProblem, TranscodeStatus, TranscodeStep, TurnStage
from ..dependencies.fetch import FetchError, WebFetch
from ..dependencies.programs import ProgramError
from ..library.journal import get_journal
from .compare import compare, library_score
from .folders import BadFolder, outside_libraries
from .follow import Follower
from .gpu import GpuTurn
from .intake import Intake
from .memory import free_memory
from .process import ToolFailed
from .program import ensure_ffmpeg
from .records import TranscodeTrouble, plan_of, turn_of
from .runner import Hung, Progress, Transcoder
from .sources import fetched_jobs
from .trial import try_out

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ..app.alerts import AlertBoard
    from ..config import HotSettings
    from ..db.repository import Repository
    from ..db.transcode_models import TranscodeJob
    from .encoder import Tools

logger = structlog.get_logger()

WORK_FOLDER = "amane-transcode"
_POLL_S = 15.0
_LOOK_EVERY_S = 3.0
_GB = 1024**3
_AGAIN = timedelta(minutes=30)
"""盘没有响应的一件过多久再做."""
_MAX_HANGS = 3
"""程序连续卡死这么多次 (盘有回应) 就记为有问题, 不再自己重来."""
_CANCELABLE = tuple(s for s in TranscodeStatus if s not in (TranscodeStatus.DONE, TranscodeStatus.CANCELED))
_ALERT = "transcode_stopped"
"""告警的类别与键: ``params = {"reason": TranscodeStop, "detail": 说明}``."""


class TranscodePhase(StrEnum):
    """转码现在在做什么."""

    PAUSED = "paused"
    NO_FOLDER = "no_folder"
    """还没设输出文件夹."""
    IDLE = "idle"
    OFF_HOURS = "off_hours"
    LOW_MEMORY = "low_memory"
    GPU_BUSY = "gpu_busy"
    """翻译或超分在用显卡."""
    NO_RESPONSE = "no_response"
    """输出文件夹或媒体库所在的盘没有响应."""
    PREPARING = "preparing"
    """在下载 ffmpeg."""
    WORKING = "working"


class TranscodeStop(StrEnum):
    """自己停下的原因."""

    BAD_FOLDER = "bad_folder"
    DISK_FULL = "disk_full"
    NO_FFMPEG = "no_ffmpeg"
    NO_ENCODER = "no_encoder"
    """显卡不能编码, 或 ffmpeg 不完整."""
    FAILED = "failed"


class _Stop(Exception):
    def __init__(self, reason: TranscodeStop, detail: str) -> None:
        self.reason = reason
        super().__init__(detail)


def in_hours(now: datetime, start: int, end: int) -> bool:
    """``now`` 是不是在允许的时段里; 起止相同是全天, 起大于止时跨过午夜."""
    if start == end:
        return True
    return start <= now.hour < end if start < end else now.hour >= start or now.hour < end


def _stat(path: Path) -> tuple[int, int] | None:
    """(同步)"""
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_size, stat.st_mtime_ns


def _numbered_folders(root: Path) -> list[str]:
    """(同步)"""
    return [path.name for path in root.iterdir() if path.name.isdecimal() and path.is_dir()]


async def _look(path: Path) -> tuple[int, int] | None:
    """大小与修改时间, 不在返回 ``None``; 盘没有响应抛 ``Stalled``."""
    return await within(partial(_stat, path), path=path)


class _Why(StrEnum):
    """删转好的那一份的原因, 记进日志 (Q488)."""

    USER_DROP = "user_drop_output"
    """用户点「删掉输出文件夹里的那一份」."""
    TIDY = "uploaded_to_115"
    """换进片库的已传上 115, 自动整理."""
    REDO = "retry_from_scratch"
    """转好还没换进片库的从头重转."""


def _drop_same(path: Path, size: int | None, job_id: int | None, why: _Why) -> bool:
    """(同步) 删掉 ``path`` 与因此空了的文件夹. 大小不同时不删, 返回假; 已经不在了算删掉."""
    now = _stat(path)
    return now is None or (now[0] == size and _drop(path, job_id, why))


def _drop(copy: Path, job_id: int | None, why: _Why) -> bool:
    """(同步) 删掉转好的一份; 真删掉了的记一行 (Q488: 删的是整部影片, 事后要查得到)."""
    found = _stat(copy)
    try:
        copy.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("transcoded copy not removed", job=job_id, path=str(copy), reason=why.value, error=str(exc))
        return False
    if found is not None:
        logger.info("transcoded copy removed", job=job_id, path=str(copy), bytes=found[0], reason=why.value)
    with suppress(OSError):
        copy.parent.rmdir()
    return True


def _clear_work(work: Path) -> None:
    """(同步) 删掉一件的临时文件夹 (做了一半的分段、比较用的样片)."""
    try:
        files = [p.stat().st_size for p in work.rglob("*") if p.is_file()]
    except OSError:
        files = []
    existed = work.is_dir()
    shutil.rmtree(work, ignore_errors=True)
    if existed:
        logger.info("transcode work folder removed", path=str(work), files=len(files), bytes=sum(files))


class TranscodeService:
    def __init__(
        self,
        repo: Repository,
        hot: Callable[[], HotSettings],
        data_dir: Path,
        *,
        alerts: AlertBoard | None = None,
        gpu: GpuTurn | None = None,
        find_tools: Callable[[], Awaitable[Tools]] | None = None,
        make_transcoder: Callable[..., Transcoder] = Transcoder,
        memory: Callable[[], int] = free_memory,
        clock: Callable[[], datetime] = lambda: datetime.now().astimezone(),
        poll: float = _POLL_S,
        look_every: float = _LOOK_EVERY_S,
    ) -> None:
        self._repo = repo
        self._hot = hot
        self._alerts = alerts
        self.gpu = gpu or GpuTurn(repo, hot)
        fetch = WebFetch(lambda: hot().network.proxy)
        self._find_tools = find_tools or (lambda: ensure_ffmpeg(data_dir, fetch))
        self._make_transcoder = make_transcoder
        self._memory = memory
        self._clock = clock
        self._poll = poll
        self._look_every = look_every
        self._loop_task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._job_id: int | None = None
        self._progress = Progress()
        self.phase = TranscodePhase.IDLE
        self.intake = Intake(repo, hot, data_dir)
        self.follower = Follower(repo, hot, alerts=alerts)

    # --- 生命周期 ---

    def start(self) -> None:
        if self._loop_task is None:
            self._loop_task = asyncio.create_task(self._loop())
            self.follower.start()

    async def aclose(self) -> None:
        await self.follower.aclose()
        task, self._loop_task = self._loop_task, None
        if task is not None:
            task.cancel()
            await asyncio.wait({task})

    def wake(self) -> None:
        self._wake.set()

    @property
    def busy(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def live(self) -> tuple[int, Progress] | None:
        """正在做的一件与它的进度."""
        return (self._job_id, self._progress) if self._job_id is not None else None

    # --- 用户的操作 ---

    async def pause(self) -> None:
        await self._repo.set_transcode_state(paused=True)
        self._clear_alert()
        await self._halt()
        self.phase = TranscodePhase.PAUSED
        logger.info("transcoding paused")

    async def resume(self) -> None:
        await self._repo.set_transcode_state(paused=False)
        self._clear_alert()
        self.wake()
        logger.info("transcoding resumed")

    async def add(self, jobs: list[TranscodeJob]) -> list[TranscodeJob]:
        added = await self._repo.add_transcode_jobs(jobs)
        self.wake()
        return added

    async def cancel(self, job_id: int) -> bool:
        """不做了, 删掉做了一半的临时文件. 已经结束的返回假."""
        row = await self._repo.transcode_job(job_id)
        if row is None or row.status not in _CANCELABLE:
            return False
        canceled = await self._repo.move_transcode_job(
            job_id,
            frm=_CANCELABLE,
            status=TranscodeStatus.CANCELED,
            problem=None,
            detail=None,
            wait_until=None,
            finished_at=datetime.now(UTC),
        )
        if canceled is None:  # 读出状态以后刚好做完了
            return False
        if self._job_id == job_id:
            await self._halt()
        await self._drop_files(job_id)
        await self.intake.release(await self._repo.change_transcode_job(job_id))
        return True

    async def recompare(self, job_id: int) -> bool:
        """转好了还没换的, 再与片库里现有的比一次. 原档不在了或变过的比不了, 返回假; 盘没有响应抛 ``Stalled``."""
        row = await self._repo.transcode_job(job_id)
        if row is None or row.status != TranscodeStatus.DONE or row.replaced_at is not None:
            return False
        if plan_of(row).swap is not None or await self._turn_running(row):
            return False
        if await _look(Path(row.source)) != (row.source_size, row.source_mtime_ns):
            return False
        await self._drop_turn(job_id)
        await self._repo.change_transcode_job(job_id, status=TranscodeStatus.PENDING, verdict=None, finished_at=None)
        logger.info(
            "transcode recompare requested",
            job=job_id,
            previous_verdict=row.verdict,
            previous_finished_at=str(row.finished_at),
        )
        self.wake()
        return True

    async def _turn_running(self, row: TranscodeJob) -> bool:
        """替换任务还排着或在跑: 这时不能重做."""
        task_id = turn_of(row).task_id
        task = await self._repo.get_task(task_id) if task_id is not None else None
        return task is not None and task.status in (TaskStatus.QUEUED, TaskStatus.RUNNING)

    async def _drop_turn(self, job_id: int) -> None:
        """重新做的一件: 还没换进片库的替换不算数了, 以后要再点「替换」."""
        await self._repo.change_transcode_turn(
            job_id,
            frm=(TurnStage.SAVING, TurnStage.SAVED, TurnStage.ARCHIVED),
            stage=None,
            back=False,
            task_id=None,
        )

    async def drop_output(self, job_id: int) -> bool:
        """换进片库以后不传 115, 删掉输出文件夹里的那一份. 没删的返回假."""
        row = await self._repo.transcode_job(job_id)
        return row is not None and await self._drop_output(row, _Why.USER_DROP)

    async def retry(self, job_id: int, *, restart: bool = False) -> bool:
        """停着的、取消的重新做. ``restart``: 扔掉做了一半的, 从选参数开始.

        转好了还没换进片库的只能从头转, 转好的那一份删掉. 原档不在了或变过时不动它, 返回假; 盘没有响应抛 ``Stalled``.
        """
        row = await self._repo.transcode_job(job_id)
        if row is None or row.status in (TranscodeStatus.WORKING, TranscodeStatus.PENDING):
            return False
        if await self._turn_running(row):
            return False
        placed = row.status == TranscodeStatus.DONE or row.output is not None
        if row.status == TranscodeStatus.DONE and not restart:
            return False
        if placed and restart and not await self._drop_result(row):
            return False
        await self._drop_turn(job_id)
        plan = plan_of(row)
        was = (row.source_size, row.source_mtime_ns)
        if row.problem == TranscodeProblem.GONE and (now := await _look(Path(row.source))) and now != was:
            size, mtime_ns = now
            await self._repo.change_transcode_job(
                job_id, source_size=size, source_mtime_ns=mtime_ns, source_sha1=None, version=None
            )
            restart = True
        again = restart or row.step in (TranscodeStep.ENCODED, TranscodeStep.NEW)
        if again:
            plan = plan.model_copy(
                update={"chunks": [], "whole": False} | ({"trials": [], "library": None} if restart else {})
            )
            plan = plan.model_copy(update={"scores": [], "compare": None})
            await self._drop_files(job_id)
            await self._repo.change_transcode_job(
                job_id, output=None, output_size=None, output_sha1=None, verdict=None, media_file_id=None
            )
        await self._repo.change_transcode_job(
            job_id,
            status=TranscodeStatus.PENDING,
            step=TranscodeStep.NEW if again else row.step,
            plan=plan.model_copy(update={"hangs": 0}).model_dump(mode="json"),
            problem=None,
            detail=None,
            wait_until=None,
            finished_at=None,
        )
        self.wake()
        return True

    async def _halt(self) -> None:
        if (task := self._task) is not None:
            task.cancel()
            await asyncio.wait({task})

    # --- 运行 ---

    async def _loop(self) -> None:
        state = await self._repo.transcode_state()
        if state.stopped is not None:  # 重启前自己停下的, 告警栏还要接着提醒
            self._raise_alert(TranscodeStop(state.stopped), state.error)
        await self.intake.tidy()
        await self._sweep_work()
        while True:
            again = False
            try:
                again = await self._step()
            except _Stop as exc:
                await self._stop(exc.reason, str(exc))
            except Exception as exc:
                logger.exception("transcoding failed")
                full = isinstance(exc, OSError) and exc.errno == errno.ENOSPC
                text = exc.strerror if full and isinstance(exc, OSError) else f"{type(exc).__name__}: {exc}"
                await self._stop(TranscodeStop.DISK_FULL if full else TranscodeStop.FAILED, text)
            if again:
                continue
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self._poll)
            self._wake.clear()

    async def _step(self) -> bool:
        """做一件. 返回真 = 马上再来一次."""
        await self._tidy()
        if (await self._repo.transcode_state()).paused:
            self.phase = TranscodePhase.PAUSED
            return False
        config = self._hot().transcode
        if not config.output_folder:
            self.phase = TranscodePhase.NO_FOLDER
            return False
        await self._repo.add_transcode_jobs(await fetched_jobs(self._repo, self._hot()))
        job = await self._repo.next_transcode_job(datetime.now(UTC))
        if job is None:
            self.phase = TranscodePhase.IDLE
            return False
        try:
            output = await outside_libraries(self._repo, config.output_folder, "放转好的文件")
        except BadFolder as exc:
            raise _Stop(TranscodeStop.BAD_FOLDER, str(exc)) from None
        except Stalled:
            self.phase = TranscodePhase.NO_RESPONSE
            return False
        reason = await self._obstacle(starting=True)
        if reason is not None:
            self.phase = reason
            return False
        self.phase = TranscodePhase.PREPARING
        try:
            tools = await self._find_tools()
        except (ProgramError, FetchError) as exc:
            raise _Stop(TranscodeStop.NO_FFMPEG, str(exc)) from None
        if not await self.gpu.claim():
            self.phase = TranscodePhase.GPU_BUSY
            return False
        # 找程序和腾显卡可能花几十秒, 其间按的暂停、取消这里才看得到
        assert job.id is not None
        start_it = False
        try:
            current = await self._repo.transcode_job(job.id)
            paused = (await self._repo.transcode_state()).paused
            start_it = not paused and current is not None and current.status == job.status
        finally:
            if not start_it:
                self.gpu.release()
        if paused:
            self.phase = TranscodePhase.PAUSED
            return False
        if not start_it:
            return True
        self.phase = TranscodePhase.WORKING
        return await self._watch(job, tools, output)

    async def _tidy(self) -> None:
        for job in await self._repo.transcodes_sent():
            await self._drop_output(job, _Why.TIDY)

    async def _drop_output(self, job: TranscodeJob, why: _Why) -> bool:
        """换进片库的, 删掉输出文件夹里留着的那一份. 片库里的不在时不删; 测试模式里可能要撤回, 也不删."""
        if get_journal().active or job.replaced_at is None or job.output is None or job.media_file_id is None:
            return False
        if plan_of(job).swap is not None:  # 正在换回去
            return False
        media = await self._repo.get_media_file(job.media_file_id)
        if job.id is None or media is None:
            return False
        output, kept = Path(job.output), Path(media.path)
        try:
            now = await _look(kept)
        except Stalled:
            return False
        if now is None or now[0] != job.output_size or output == kept:
            return False
        if not await asyncio.to_thread(_drop, output, job.id, why):
            return False
        await self._repo.change_transcode_job(job.id, output=None)
        return True

    async def _drop_result(self, job: TranscodeJob) -> bool:
        """删掉转好、还没换进片库的一份, 以便从头转. 原档不能再读, 或文件已不是转好时的大小时不删, 返回假."""
        original = await _look(Path(job.source))
        if job.replaced_at is not None or plan_of(job).swap is not None or job.output is None:
            return False
        if original != (job.source_size, job.source_mtime_ns):
            return False
        return await asyncio.to_thread(_drop_same, Path(job.output), job.output_size, job.id, _Why.REDO)

    async def _obstacle(self, *, starting: bool = False) -> TranscodePhase | None:
        """现在不能转码的原因. 内存在开始时按设定的检查, 做的途中少到一半才停, 免得反复."""
        config = self._hot().transcode
        if not in_hours(self._clock(), config.hours_start, config.hours_end):
            return TranscodePhase.OFF_HOURS
        least = config.min_free_memory_gb * _GB
        if least and await asyncio.to_thread(self._memory) < (least if starting else least // 2):
            return TranscodePhase.LOW_MEMORY
        return TranscodePhase.GPU_BUSY if await self.gpu.taken() else None

    async def _watch(self, job: TranscodeJob, tools: Tools, output: Path) -> bool:
        """做这一件, 其间定时看要不要让. 返回真 = 做完了 (不论结果), 接着做下一件."""
        assert job.id is not None
        self._job_id, self._progress = job.id, Progress()
        self._task = task = asyncio.create_task(self._run(job, tools, output))
        reason: TranscodePhase | None = None
        try:
            while not (await asyncio.wait({task}, timeout=self._look_every))[0]:
                if (reason := await self._obstacle()) is not None:
                    logger.info("transcoding yields", job=job.id, reason=reason.value)
                    break
        finally:
            try:
                await self._halt()
                self._task, self._job_id = None, None
            finally:
                self.gpu.release()
        if task.cancelled():
            if reason is not None:
                self.phase = reason
            return reason is None  # 用户取消了这一件, 或按了暂停
        task.result()
        return True

    async def _run(self, job: TranscodeJob, tools: Tools, output: Path) -> None:
        """做一件并记下结果. 影响全部的问题原样抛出, 这一件下次接着做.

        改状态只在状态没被别处改过时写: 挑中以后、做的途中点了取消的, 不开始, 也不改回去.
        """
        assert job.id is not None
        job_id = job.id
        started = await self._repo.move_transcode_job(
            job_id, frm=(job.status,), status=TranscodeStatus.WORKING, problem=None, detail=None, wait_until=None
        )
        if started is None:
            return
        job = started
        move = partial(self._repo.move_transcode_job, job_id, frm=(TranscodeStatus.WORKING,))
        ended: TranscodeJob | None
        work = output / WORK_FOLDER / str(job_id)
        transcoder = self._make_transcoder(
            repo=self._repo,
            tools=tools,
            config=self._hot().transcode,
            output=output,
            work=work,
            progress=self._progress,
            library_score=library_score,
        )
        try:
            job = await transcoder.run(job)
            outcome = await compare(job, transcoder)
        except Hung as exc:
            ended = await self._hung(job_id, tools, work, exc)
        except Stalled as exc:  # 编好的各段与原档都留着
            ended = await self._later(job_id, exc)
        except TranscodeTrouble as exc:
            if exc.problem is TranscodeProblem.ENCODE_FAILED:
                await self._encoder_works(tools)
            await self._clear(work)
            ended = await move(status=TranscodeStatus.PROBLEM, problem=exc.problem, detail=exc.detail)
            logger.warning("transcode has a problem", job=job_id, problem=exc.problem.value)
        else:
            await self._clear(work)
            plan = plan_of(job).model_copy(update={"compare": outcome.compared})
            ended = await move(
                status=TranscodeStatus.DONE,
                step=TranscodeStep.FINISHED,
                plan=plan.model_dump(mode="json"),
                verdict=outcome.verdict,
                media_file_id=outcome.media_file_id,
                finished_at=datetime.now(UTC),
            )
            logger.info("transcode done", job=job_id, verdict=outcome.verdict.value)
        if ended is not None:  # 空 = 已经取消, ``cancel`` 那边收拾
            await self.intake.release(ended)

    async def _later(self, job_id: int, exc: Stalled) -> TranscodeJob | None:
        logger.warning("transcode waits for an unresponsive drive or program", job=job_id, reason=str(exc))
        return await self._repo.move_transcode_job(
            job_id,
            frm=(TranscodeStatus.WORKING,),
            status=TranscodeStatus.WAITING,
            problem=TranscodeProblem.NO_RESPONSE,
            detail=str(exc),
            wait_until=datetime.now(UTC) + _AGAIN,
        )

    async def _hung(self, job_id: int, tools: Tools, work: Path, exc: Hung) -> TranscodeJob | None:
        """程序卡死: 过一会再做; 连续几次以后记为有问题, 免得一直重来、每次多留一个进程."""
        row = await self._repo.transcode_job(job_id)
        assert row is not None
        plan = plan_of(row)
        hangs = plan.hangs + 1
        counted = plan.model_copy(update={"hangs": hangs}).model_dump(mode="json")
        await self._repo.change_transcode_job(job_id, plan=counted)
        if hangs < _MAX_HANGS:
            return await self._later(job_id, exc)
        await self._encoder_works(tools)  # 显卡整个不能用时全部停下, 不算这一件的问题
        if row.step != TranscodeStep.PLACED:
            await self._clear(work)
        return await self._repo.move_transcode_job(
            job_id,
            frm=(TranscodeStatus.WORKING,),
            status=TranscodeStatus.PROBLEM,
            problem=TranscodeProblem.ENCODE_FAILED,
            detail=str(exc),
        )

    async def _sweep_work(self) -> None:
        """启动时删掉取消了、做完了的各件还留着的临时文件夹. 认不出的编号不动."""
        if not (chosen := self._hot().transcode.output_folder):
            return
        root = Path(chosen) / WORK_FOLDER
        try:
            names = await within(partial(_numbered_folders, root), path=root)
        except Stalled, OSError:
            return
        over = (TranscodeStatus.DONE, TranscodeStatus.CANCELED)
        for name in names:
            row = await self._repo.transcode_job(int(name))
            if row is not None and row.status in over:
                await self._clear(root / name)

    async def _encoder_works(self, tools: Tools) -> None:
        """编码失败时先看是不是显卡本身不能用: 是的话全部停下, 不把排着的一个个标成有问题."""
        try:
            await try_out(tools.ffmpeg)
        except ToolFailed as exc:
            raise _Stop(TranscodeStop.NO_ENCODER, str(exc)[-500:]) from None

    async def _clear(self, work: Path) -> None:
        await asyncio.to_thread(_clear_work, work)

    async def _drop_files(self, job_id: int) -> None:
        if chosen := self._hot().transcode.output_folder:
            await self._clear(Path(chosen) / WORK_FOLDER / str(job_id))

    # --- 停下 ---

    async def _stop(self, reason: TranscodeStop, detail: str | None) -> None:
        self.phase = TranscodePhase.PAUSED
        if (await self._repo.transcode_state()).paused:  # 用户已经停下了
            return
        await self._repo.set_transcode_state(paused=True, stopped=reason.value, error=detail)
        self._raise_alert(reason, detail)

    def _raise_alert(self, reason: TranscodeStop, detail: str | None) -> None:
        if self._alerts is not None:
            self._alerts.raise_alert(_ALERT, _ALERT, "warning", reason=reason.value, detail=detail or "")

    def _clear_alert(self) -> None:
        if self._alerts is not None:
            self._alerts.clear(_ALERT)
