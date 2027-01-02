"""排队与执行: 用户点的取回在前, 弃置包上传在后, 都比后台重新打包先用传输名额. 只和 115 说几句话的 (云下载、搬云下载的文件夹) 另算.

- 一直开着, 有事就做; 用户可以暂停, 开关存库, 重启后照旧. 做了一半的接着做.
- 盘点、整理与撤销期间经 ``ConnectionHub.quiet`` 停下.
- 登录失效、被 115 风控、硬盘满等自己停下并在告警栏提醒, 用户点继续才再来. 连不上时过一会自己再试.
"""

from __future__ import annotations

import asyncio
import errno
import shutil
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ...db.cloud115_models import Cloud115Job, Cloud115JobKind, Cloud115JobProblem, Cloud115JobStatus
from ...net.mihomo_line import LineError
from ...transcode.records import turn_of
from ...transient import network_reason
from ..api import Cloud115Error, LoginLost, Rejected, Unreachable, stop_reason
from ..backoff import Backoff, pause
from ..classify import Classifier, match_key
from ..cloud_download.board import CloudTaskBoard
from ..connection import NotLoggedIn, connection_settings
from ..rar_headers import read_rar
from ..repack.table import FilmFolders
from ..rules import ensure_current_rules
from ..scope import Scope
from ..session_store import clear_session
from ..stops import TRANSFER_FOLDER, Cloud115PauseReason, NotReady, check_rar, local_limit, work_folder
from ..transfer.slots import Lane
from .cloud import cloud_download, drop_canceled, fetch_job, replaceable_unasked
from .cloud_move import cloud_move
from .fetch import fetch_copies
from .pack_upload import upload_packs
from .records import CloudProgress, JobContext, JobDropped, JobPlan, JobTrouble, JobWaits, blocked_token, plan_of
from .relocate import relocate
from .transcoded_upload import drop_unsent_packs, upload_transcoded
from .undiscard import fetch_packs

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    from ...app.alerts import AlertBoard
    from ...config import HotSettings
    from ...db.repos.cloud115_jobs import UnsentFilm
    from ...db.repository import Repository
    from ...transcode.turn import CompanionLocator
    from ..connection import ConnectionHub, Lease
    from ..rar_headers import HeaderReader
    from ..transfer.courier import Courier
    from .records import JobWorker

logger = structlog.get_logger()

_POLL_S = 60.0
_LOOK_EVERY_S = 5.0
_OFFLINE_WAIT_S = 600.0
_FILE_AGAIN_MIN = 10  # (fork) 本机文件被占用时多久再试
_FILE_GIVE_UP = timedelta(hours=24)  # (fork) 一直动不了 (多半真没有权限) 就停下这一件, 同云下载没进展的时限
_FILE_TRIES = 3  # (fork) 放弃前这次运行里至少真试过几次: 程序停了一天多再开, 不能头一次就放弃
_GB = 1024**3
_QUICK = (Cloud115JobKind.CLOUD, Cloud115JobKind.CLOUD_MOVE)
_HEAVY = (
    Cloud115JobKind.UNDISCARD,
    Cloud115JobKind.FETCH,
    Cloud115JobKind.RELOCATE,
    Cloud115JobKind.UPLOAD,
    Cloud115JobKind.TRANSCODED,
)
_GROUPS = ((_QUICK, 2), (_HEAVY, 5))
"""各组靠前的先做, 同时做几件. 真正同时传几个文件由传输名额管."""
_LANES = {Cloud115JobKind.UPLOAD: Lane.PACKS, Cloud115JobKind.TRANSCODED: Lane.PACKS}
"""没列出的是用户点的, 最先."""
_ALERT = "cloud115_transfer_stopped"
"""告警的类别与键, 参数同 ``cloud115_repack_stopped``."""

WORKERS: Mapping[Cloud115JobKind, JobWorker] = {
    Cloud115JobKind.UNDISCARD: fetch_packs,
    Cloud115JobKind.FETCH: fetch_copies,
    Cloud115JobKind.RELOCATE: relocate,
    Cloud115JobKind.UPLOAD: upload_packs,
    Cloud115JobKind.TRANSCODED: upload_transcoded,
    Cloud115JobKind.CLOUD: cloud_download,
    Cloud115JobKind.CLOUD_MOVE: cloud_move,
}


class Cloud115JobsPhase(StrEnum):
    """传输现在在做什么."""

    PAUSED = "paused"
    BUSY = "busy"
    """正在盘点、整理或撤销, 等它做完."""
    NEEDS_SCAN = "needs_scan"
    """盘点还没做完."""
    OFFLINE = "offline"
    """连不上 115, 过一会自己再试."""
    WORKING = "working"
    IDLE = "idle"


@dataclass(frozen=True, slots=True)
class LiveJob:
    """正在做的一件."""

    moved: int
    """这一次已经传了多少字节."""
    download_rate: float
    upload_rate: float


@dataclass(frozen=True, slots=True)
class _Running:
    task: asyncio.Task[None]
    courier: Courier
    kind: Cloud115JobKind


def _skipping(cloud: CloudProgress | None) -> dict[str, object]:
    """不要现在这组链接的云下载."""
    changed = (cloud or CloudProgress()).model_copy(
        update={"skip": True, "accepted": False, "uncanceled": "", "confirmed_at": None, "prefer": None}
    )
    return JobPlan(cloud=changed).model_dump(mode="json")


class JobService:
    def __init__(
        self,
        repo: Repository,
        hot: Callable[[], HotSettings],
        data_dir: Path,
        hub: ConnectionHub,
        *,
        companion_targets: CompanionLocator,
        alerts: AlertBoard | None = None,
        workers: Mapping[Cloud115JobKind, JobWorker] = WORKERS,
        read_headers: HeaderReader = read_rar,
        poll: float = _POLL_S,
        look_every: float = _LOOK_EVERY_S,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._repo = repo
        self._hot = hot
        self._data_dir = data_dir
        self._hub = hub
        self._companion_targets = companion_targets
        self._alerts = alerts
        self._workers = workers
        self._read_headers = read_headers
        self._poll = poll
        self._look_every = look_every
        self._sleep = sleep
        hub.join(self._halt, self.wake)
        self._loop_task: asyncio.Task[None] | None = None
        self._round: asyncio.Task[None] | None = None
        self._running: dict[int, _Running] = {}
        self._board = CloudTaskBoard()
        self._wake = asyncio.Event()
        self._backoff = Backoff()  # (fork)
        self._offline_until = 0.0
        self._file_tries: dict[int, int] = {}  # (fork) 这次运行里各件被本机文件挡住过几次
        self._queueing = asyncio.Lock()
        """(Q556) 取消做到一半、件上还没记原因时不排自动上传."""

    # --- 生命周期 ---

    def start(self) -> None:
        if self._loop_task is None:
            self._loop_task = asyncio.create_task(self._loop())

    async def aclose(self) -> None:
        task, self._loop_task = self._loop_task, None
        if task is not None:
            task.cancel()
            await asyncio.wait({task})

    def wake(self) -> None:
        self._wake.set()

    async def _halt(self) -> None:
        if self._round is not None:
            self._round.cancel()
            await asyncio.wait({self._round})

    @property
    def live(self) -> dict[int, LiveJob]:
        return {
            job_id: LiveJob(sum(running.courier.moved), *running.courier.rates)
            for job_id, running in self._running.items()
        }

    @property
    def offline(self) -> bool:
        """连不上 115, 在等."""
        return time.monotonic() < self._offline_until

    async def phase(self) -> Cloud115JobsPhase:
        if (await self._repo.cloud115_job_state()).paused:
            return Cloud115JobsPhase.PAUSED
        if self._hub.quieted:
            return Cloud115JobsPhase.BUSY
        if not await self._scanned():
            return Cloud115JobsPhase.NEEDS_SCAN
        if self.offline:
            return Cloud115JobsPhase.OFFLINE
        return Cloud115JobsPhase.WORKING if self._running else Cloud115JobsPhase.IDLE

    async def _scanned(self) -> bool:
        latest = await self._repo.cloud115_latest_scan()
        return latest is not None and latest.completed

    # --- 用户的操作 ---

    async def add(self, job: Cloud115Job) -> Cloud115Job:
        row = await self._repo.cloud115_add_job(job)
        self.wake()
        return row

    async def add_upload(self, film: UnsentFilm) -> Cloud115Job:
        """一部弃置片的包排队上传."""
        return await self.add(
            Cloud115Job(
                kind=Cloud115JobKind.UPLOAD,
                number=film.number,
                variant=film.variant,
                match_key=match_key(film.number),
                metadata_id=film.metadata_id,
            )
        )

    async def add_download(self, number: str, metadata_id: int | None) -> Cloud115Job:
        """论坛找到的链接交给 115. 已经在做的不动它的进度, 有问题停着的再试."""
        key = match_key(number)
        live = (await self._repo.cloud115_live_jobs([key])).get(key, [])
        running = next((job for job in live if job.kind == Cloud115JobKind.CLOUD), None)
        if running is None or running.id is None:
            return await self.add(
                Cloud115Job(kind=Cloud115JobKind.CLOUD, number=number, match_key=key, metadata_id=metadata_id)
            )
        if running.status == Cloud115JobStatus.PROBLEM:
            await self.retry(running.id)
        return running

    async def pause(self) -> None:
        await self._repo.cloud115_set_job_state(paused=True)
        self._clear_alert()
        await self._halt()
        logger.info("cloud115 transfers paused")

    async def resume(self) -> None:
        await self._repo.cloud115_set_job_state(paused=False)
        self._clear_alert()
        self._offline_until = 0.0
        self.wake()
        logger.info("cloud115 transfers resumed")

    async def cancel(self, job_id: int) -> bool:
        """不做了. 已经传完的文件留着. 已经结束的返回假. 交给 115 的云下载由下一轮去取消."""
        row = await self._repo.cloud115_job(job_id)
        if row is None or row.status in (Cloud115JobStatus.DONE, Cloud115JobStatus.CANCELED):
            return False
        on_cloud = row.kind == Cloud115JobKind.CLOUD
        async with self._queueing:
            if not await self._leave(job_id):
                return False
            await self._repo.cloud115_change_job(
                job_id,
                status=Cloud115JobStatus.CANCELED,
                problem=Cloud115JobProblem.CLOUD_RUNNING if on_cloud else None,
                detail=None,
                finished_at=datetime.now(UTC),
            )
            await self._drop_files(job_id)
            await self._tell_turns(row, "115 传输已取消, 点「接着做」重新传")
        if on_cloud:
            self.wake()
        return True

    async def _leave(self, job_id: int) -> bool:
        """正在做的放下, 不会再被挑中; 刚好做完了的返回假. 状态由调用方接着改."""
        await self._repo.cloud115_change_job(
            job_id, status=Cloud115JobStatus.CANCELED, problem=None, detail=None, wait_until=None
        )
        if (running := self._running.get(job_id)) is not None:
            running.task.cancel()
            await asyncio.wait({running.task})
        row = await self._repo.cloud115_job(job_id)
        return row is not None and row.status != Cloud115JobStatus.DONE

    async def retry(self, job_id: int) -> bool:
        """停着的、不做了的重新做. 正在做的与做完的返回假."""
        row = await self._repo.cloud115_job(job_id)
        if row is None or row.status not in (
            Cloud115JobStatus.PROBLEM,
            Cloud115JobStatus.WAITING,
            Cloud115JobStatus.CANCELED,
        ):
            return False
        await self._unblock(row)  # (fork) 用户点的重试, 时限从头算
        await self._repo.cloud115_change_job(
            job_id, status=Cloud115JobStatus.PENDING, problem=None, detail=None, wait_until=None, finished_at=None
        )
        logger.info(
            "cloud115 job retry requested",
            job=job_id,
            number=row.number,
            previous_status=row.status,
            previous_problem=row.problem,
            previous_detail=row.detail,
        )
        self.wake()
        return True

    async def accept(self, job_id: int) -> bool:
        """云下载的番号对不上, 用户看过说照样要. 不是停在这里的返回假."""
        row = await self._repo.cloud115_job(job_id)
        if row is None or (row.status, row.problem) != (
            Cloud115JobStatus.PROBLEM,
            Cloud115JobProblem.NUMBER_MISMATCH,
        ):
            return False
        plan = plan_of(row)
        if plan.cloud is None:
            return False
        plan.cloud.accepted = True
        await self._repo.cloud115_change_job(job_id, plan=plan.model_dump(mode="json"))
        return await self.retry(job_id)

    async def replace_old_task(self, job_id: int, token: str) -> bool:
        """(fork) 用户确认撤掉挡路的旧离线任务并重下. 只记下, 传输那一轮去撤.

        不是停在这里、或 ``token`` (当时给用户看的那几条) 对不上的返回假.
        """
        row = await self._repo.cloud115_job(job_id)
        if row is None or (row.status, row.problem) != (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.OLD_TASK):
            return False
        plan = plan_of(row)
        if plan.cloud is None or not plan.cloud.blocked or token != blocked_token(plan.cloud.blocked):
            return False
        plan.cloud.confirmed_at = datetime.now(UTC)
        await self._repo.cloud115_change_job(job_id, plan=plan.model_dump(mode="json"))
        return await self.retry(job_id)

    async def another_post(self, job_id: int) -> Cloud115Job | None:
        """云下载换一个帖子的链接, 从云下载到取回没做完时都可以. 已经下到 115 上的留着. 换不了的返回空."""
        row = await self._repo.cloud115_job(job_id)
        if row is None or row.status in (Cloud115JobStatus.DONE, Cloud115JobStatus.CANCELED):
            return None
        if row.kind == Cloud115JobKind.CLOUD:
            if not await self._leave(job_id) or (row := await self._repo.cloud115_job(job_id)) is None:
                return None
            row = await self._repo.cloud115_change_job(
                job_id, status=Cloud115JobStatus.PENDING, problem=None, detail=None, plan=_skipping(plan_of(row).cloud)
            )
            self.wake()
            return row
        if (cloud := plan_of(row).cloud) is None or not await self.cancel(job_id):
            return None
        return await self.add(
            Cloud115Job(
                kind=Cloud115JobKind.CLOUD,
                number=row.number,
                variant=row.variant,
                match_key=row.match_key,
                metadata_id=row.metadata_id,
                plan=_skipping(cloud.model_copy(update={"cancelling": None})),  # 账由旧的那一件补
            )
        )

    async def fetch_cloud(self, job_id: int) -> Cloud115Job | None:
        """云下载好、留在 115 上的那一份取回本机. 还没下好的返回空."""
        row = await self._repo.cloud115_job(job_id)
        if row is None or row.kind != Cloud115JobKind.CLOUD or row.status != Cloud115JobStatus.DONE:
            return None
        plan = plan_of(row)
        return await self.add(fetch_job(row, plan)) if plan.cloud_files else None

    # --- 运行 ---

    async def _loop(self) -> None:
        state = await self._repo.cloud115_job_state()
        if state.stopped is not None:  # 重启前自己停下的, 告警栏还要接着提醒
            self._raise_alert(Cloud115PauseReason(state.stopped), state.error)
        try:  # 程序升级改了分集规则时, 启动后在后台把索引按新规则写回
            await ensure_current_rules(self._repo, self._hot().cloud115)
        except Exception:
            logger.exception("cloud115 index rules not applied at startup")
        while True:
            try:
                await self._step()
                self._backoff.reset()  # (fork)
            except NotReady as exc:
                await self._stop(exc.reason, str(exc))
            except Exception as exc:
                if (wait := self._backoff.next_wait(exc)) is not None:  # (fork) 暂时错误先退避几次再停
                    logger.warning("cloud115 transfers failed, retrying", wait_s=wait, error=str(exc))
                    await pause(self._wake, wait)
                    continue
                self._backoff.reset()
                logger.exception("cloud115 transfers failed")
                full = isinstance(exc, OSError) and exc.errno == errno.ENOSPC
                await self._stop(
                    Cloud115PauseReason.DISK_FULL if full else Cloud115PauseReason.FAILED,
                    f"{type(exc).__name__}: {exc}",
                )
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self._poll)
            self._wake.clear()

    async def _queue_discards(self) -> None:
        """设置里开着时, 弃置以后打好的包自动排队. 同一次弃置只排一次: 用户取消了、有问题停着的不再自己排."""
        if not self._hot().cloud115.upload_discards:
            return
        asked = await self._repo.cloud115_jobs_asked(Cloud115JobKind.UPLOAD)
        for film in await self._repo.unsent_discards():
            last = asked.get((match_key(film.number), film.variant))
            if last is None or last < film.discarded_at:
                await self.add_upload(film)

    async def _queue_transcoded(self) -> None:
        """设置里开着时, 要传的转码成品与换下的旧文件自动排队, 每到该传的一步只排一次."""
        if not self._hot().transcode.upload_replaced:
            return
        async with self._queueing:
            await self._queue_transcoded_locked()

    async def _queue_transcoded_locked(self) -> None:
        asked = await self._repo.cloud115_jobs_asked(Cloud115JobKind.TRANSCODED)
        for row in await self._repo.transcodes_to_send():
            turn = turn_of(row)
            if row.number is None or turn.back or turn.problem:
                continue
            if turn.stage is None:  # 点「替换」以前换进片库的
                last = asked.get((row.match_key, row.variant))
                if row.replaced_at is None or (last is not None and _utc(last) >= _utc(row.replaced_at)):
                    continue
            elif turn.asked_at is not None and turn.moved_at is not None and turn.asked_at >= turn.moved_at:
                continue
            kind = Cloud115JobKind.TRANSCODED
            job = await self.add(
                Cloud115Job(kind=kind, number=row.number, variant=row.variant, match_key=row.match_key)
            )
            # 并到正在做的那一件时不记: 它可能已经看过这一行了, 下一轮再排
            if turn.stage is not None and row.id is not None and job.status != Cloud115JobStatus.WORKING:
                await self._repo.change_transcode_turn(row.id, frm=(turn.stage,), asked_at=datetime.now(UTC))

    async def _queue_unblocked(self) -> None:
        """(fork) 停着等确认旧离线任务、而设置已经打开的, 放回去做; 撤之前照样重读列表核对."""
        config = self._hot().cloud115
        if not config.replace_blocking_tasks:
            return
        jobs, _ = await self._repo.cloud115_query_jobs((Cloud115JobStatus.PROBLEM,), offset=0, limit=100_000)
        for job in jobs:
            if job.problem != Cloud115JobProblem.OLD_TASK or job.id is None:
                continue
            if (cloud := plan_of(job).cloud) is not None and replaceable_unasked(config, cloud):
                await self.retry(job.id)

    async def _tell_turns(self, job: Cloud115Job, reason: str) -> None:
        """传输做不下去或被取消: 记到这部片等着传的件上, 不再自动排, 用户点「接着做」重来."""
        if job.kind != Cloud115JobKind.TRANSCODED:
            return
        for row in await self._repo.transcodes_to_send(job.match_key):
            if row.variant == job.variant and row.id is not None and (stage := turn_of(row).stage) is not None:
                await self._repo.change_transcode_turn(row.id, frm=(stage,), problem=reason)

    async def _next(self, kinds: Sequence[Cloud115JobKind] = (*_QUICK, *_HEAVY)) -> Cloud115Job | None:
        order = [kind for kind in kinds if kind in self._workers]
        return await self._repo.cloud115_next_job(datetime.now(UTC), order=order, skip=self._running)

    async def _next_in_turn(self) -> Cloud115Job | None:
        """还有空位的那一组里接下来做哪一件."""
        for kinds, limit in _GROUPS:
            if sum(running.kind in kinds for running in self._running.values()) < limit and (
                job := await self._next(kinds)
            ):
                return job
        return None

    async def _step(self) -> None:
        if self._hub.quieted or self.offline or (await self._repo.cloud115_job_state()).paused:
            return
        await self._queue_discards()
        await self._queue_transcoded()
        await self._queue_unblocked()
        latest = await self._repo.cloud115_latest_scan()
        if latest is None or latest.id is None or not latest.completed:
            return
        if await self._next() is None and not await self._repo.cloud115_unfinished_cancels():
            return
        check_rar(self._hot())
        work = await work_folder(self._repo, self._hot(), self._data_dir, TRANSFER_FOLDER)
        if self._hub.quieted:
            return
        self._round = asyncio.create_task(self._run_round(latest.id, work))
        try:
            await asyncio.wait({self._round})
        except asyncio.CancelledError:
            await self._halt()
            raise
        finally:
            done, self._round = self._round, None
        if not done.cancelled():
            done.result()

    async def _run_round(self, scan_id: int, work: Path) -> None:
        try:
            async with self._hub.lease() as lease:
                await self._run_on(lease, scan_id, work)
        except LineError as exc:
            raise NotReady(Cloud115PauseReason.NO_LINE, str(exc)) from None
        except NotLoggedIn as exc:
            raise NotReady(Cloud115PauseReason.NOT_LOGGED_IN, str(exc)) from None
        except Unreachable as exc:
            self._offline_until = time.monotonic() + _OFFLINE_WAIT_S
            logger.warning("cloud115 transfers offline, waiting", error=str(exc))
        except LoginLost as exc:
            clear_session(self._data_dir)
            raise NotReady(Cloud115PauseReason.LOGIN_LOST, str(exc)) from None
        except Cloud115Error as exc:
            raise NotReady(Cloud115PauseReason(stop_reason(exc).value), str(exc)) from None

    async def _run_on(self, lease: Lease, scan_id: int, work: Path) -> None:
        """一直做到没有可做的. 设置变了、线路断了就先还掉连接, 马上重新开始."""
        hot = self._hot()
        fixed = (hot.cloud115, connection_settings(hot))
        folders = FilmFolders(self._repo, hot.cloud115, lambda: self._hot().compilation.folder_kinds)
        space, disk = lease.connection.space, asyncio.Lock()
        space.limit = await asyncio.to_thread(local_limit, work, hot.cloud115.repack_max_gb * _GB)

        def changed() -> bool:
            now = self._hot()
            return (now.cloud115, connection_settings(now)) != fixed or lease.outdated()

        try:
            while True:
                if changed():
                    self.wake()
                    return
                await self._hub.adjust_slots(lease.connection, self._repo)
                await drop_canceled(self._repo, self._hot().forum, lease.connection, self._board)
                await self._queue_transcoded()  # 换进片库的不用等整队做完
                while (job := await self._next_in_turn()) is not None:
                    assert job.id is not None
                    if changed():  # 挑的时候变的: 这一件要按新设置做
                        self.wake()
                        return
                    now = self._hot()
                    courier = lease.connection.courier(_LANES.get(job.kind, Lane.USER))
                    ctx = JobContext(
                        repo=self._repo,
                        connection=lease.connection,
                        courier=courier,
                        hot=now,
                        scope=Scope.from_config(now.cloud115),
                        classifier=Classifier.from_config(now.cloud115),
                        folders=folders,
                        scan_id=scan_id,
                        work=work / str(job.id),
                        space=space,
                        disk=disk,
                        board=self._board,
                        read_headers=self._read_headers,
                        companion_targets=self._companion_targets,
                        sleep=self._sleep,
                    )
                    self._running[job.id] = _Running(asyncio.create_task(self._run_job(job, ctx)), courier, job.kind)
                if not self._running:
                    return
                tasks = {running.task: job_id for job_id, running in self._running.items()}
                finished, _ = await asyncio.wait(tasks, timeout=self._look_every, return_when=asyncio.FIRST_COMPLETED)
                for task in finished:
                    del self._running[tasks[task]]
                    if not task.cancelled():  # 用户点了取消的
                        task.result()
        finally:
            left = [running.task for running in self._running.values()]
            self._running.clear()
            for task in left:
                task.cancel()
            await asyncio.gather(*left, return_exceptions=True)

    async def _run_job(self, job: Cloud115Job, ctx: JobContext) -> None:
        """做一件并记下结果. 登录、风控、断网与程序错误原样抛出, 全部停下; 这一件下次接着做."""
        assert job.id is not None
        job = await self._repo.cloud115_change_job(
            job.id, status=Cloud115JobStatus.WORKING, problem=None, detail=None, wait_until=None
        )
        assert job.id is not None
        try:
            await self._work(job, ctx)
        except Unreachable as exc:
            # (Q556) 115 回 5xx: 还是整组停下等一会儿, 但这一件不能一直显示「进行中」
            if isinstance(exc.code, int) and exc.code >= 500:
                await self._repo.cloud115_change_job(
                    job.id,
                    status=Cloud115JobStatus.WAITING,
                    detail=str(exc),
                    wait_until=datetime.now(UTC) + timedelta(seconds=_OFFLINE_WAIT_S),
                )
            raise
        except OSError as exc:  # (fork, Q253) 一个文件读写不成只耽误这一件, 不停整个传输
            # 磁盘满和连不上是整组的事, 交给上层停下或退避
            if not isinstance(exc, PermissionError) and (exc.errno == errno.ENOSPC or network_reason(exc)):
                raise
            await self._file_busy(job.id, ctx, exc)
        except JobWaits as exc:
            await self._unblock(job)
            await self._repo.cloud115_change_job(
                job.id,
                status=Cloud115JobStatus.WAITING,
                problem=exc.problem,
                detail=exc.detail,
                wait_until=exc.until,
            )
        except (JobTrouble, Rejected) as caught:
            exc = JobTrouble(Cloud115JobProblem.REJECTED, str(caught)) if isinstance(caught, Rejected) else caught
            await self._unblock(job)
            # 先记到件上再标作业: 看到 PROBLEM 时件上已经写好, 和 JobDropped、_file_busy 一致
            await self._tell_turns(job, f"传到 115 没成: {exc.detail or exc.problem.value}")
            await self._repo.cloud115_change_job(
                job.id, status=Cloud115JobStatus.PROBLEM, problem=exc.problem, detail=exc.detail
            )
            logger.warning("cloud115 transfer has a problem", job=job.id, problem=exc.problem.value)
        except JobDropped as exc:
            await self._tell_turns(job, f"传到 115 没成: {exc.detail or '这件传输取消了'}")
            await self._repo.cloud115_change_job(
                job.id,
                status=Cloud115JobStatus.CANCELED,
                problem=exc.problem,
                detail=exc.detail,
                finished_at=datetime.now(UTC),
            )
        else:
            await self._repo.cloud115_change_job(job.id, status=Cloud115JobStatus.DONE, finished_at=datetime.now(UTC))
            logger.info("cloud115 transfer done", job=job.id, kind=job.kind)

    async def _unblock(self, job: Cloud115Job) -> None:
        """(fork) 走到了别处或用户要重试: 占用的时限与次数从头算."""
        assert job.id is not None
        self._file_tries.pop(job.id, None)
        if job.plan.get("blocked_since"):
            await self._set_blocked(job.id, None)

    async def _set_blocked(self, job_id: int, since: datetime | None) -> None:
        """(fork) 记下从什么时候起被本机文件挡住. 做事途中 ``plan`` 改过, 要读现在的."""
        row = await self._repo.cloud115_job(job_id)
        assert row is not None
        plan = plan_of(row)
        plan.blocked_since = since
        await self._repo.cloud115_change_job(job_id, plan=plan.model_dump(mode="json"))

    async def _file_busy(self, job_id: int, ctx: JobContext, exc: OSError) -> None:
        """(fork) 本机文件被占用或没权限: 过一会再试, 临时文件留着不用重新下; 太久了算这一件有问题."""
        row = await self._repo.cloud115_job(job_id)
        assert row is not None
        now = datetime.now(UTC)
        since = plan_of(row).blocked_since or now
        names = " → ".join(f"「{name}」" for name in (exc.filename, exc.filename2) if name) or "本机文件"
        why = "被别的程序占用, 或没有权限" if isinstance(exc, PermissionError) else "读写没成"
        detail = f"{names}{why} ({exc.strerror or exc})"
        tries = self._file_tries[job_id] = self._file_tries.get(job_id, 0) + 1
        give_up = now - since >= _FILE_GIVE_UP and tries >= _FILE_TRIES
        if give_up:
            del self._file_tries[job_id]
        await self._set_blocked(job_id, None if give_up else since)
        logger.warning("cloud115 transfer blocked by a file", job=job_id, gave_up=give_up, error=str(exc))
        if give_up:
            await self._remove_work(ctx.work)
            if (row := await self._repo.cloud115_job(job_id)) is not None:
                await self._tell_turns(row, f"传到 115 没成: {detail}")
            await self._repo.cloud115_change_job(
                job_id, status=Cloud115JobStatus.PROBLEM, problem=Cloud115JobProblem.NO_FOLDER, detail=detail
            )
        else:
            await self._repo.cloud115_change_job(
                job_id,
                status=Cloud115JobStatus.WAITING,
                problem=Cloud115JobProblem.NO_FOLDER,
                detail=detail,
                wait_until=now + timedelta(minutes=_FILE_AGAIN_MIN),
            )

    async def _work(self, job: Cloud115Job, ctx: JobContext) -> None:
        """有了结果先删临时文件, 再由调用方记下: 反过来的话, 两步之间程序退出, 文件会一直占着硬盘."""
        try:
            await self._workers[job.kind](job, ctx)
        except JobWaits, JobTrouble, JobDropped, Rejected:
            await self._remove_work(ctx.work)
            raise
        await self._remove_work(ctx.work)

    async def _remove_work(self, folder: Path) -> None:
        await drop_unsent_packs(self._repo, folder)
        await asyncio.to_thread(shutil.rmtree, folder, ignore_errors=True)

    async def _drop_files(self, job_id: int) -> None:
        with suppress(NotReady):  # 临时文件夹已经不在
            work = await work_folder(self._repo, self._hot(), self._data_dir, TRANSFER_FOLDER)
            await self._remove_work(work / str(job_id))

    # --- 停下 ---

    async def _stop(self, reason: Cloud115PauseReason, detail: str | None) -> None:
        if (await self._repo.cloud115_job_state()).paused:  # 用户已经停下了
            return
        await self._repo.cloud115_set_job_state(paused=True, stopped=reason.value, error=detail)
        logger.warning("cloud115 transfers stopped", reason=reason.value, detail=detail)  # (fork)
        self._raise_alert(reason, detail)

    def _raise_alert(self, reason: Cloud115PauseReason, detail: str | None) -> None:
        if self._alerts is not None:
            self._alerts.raise_alert(_ALERT, _ALERT, "warning", reason=reason.value, detail=detail or "")

    def _clear_alert(self) -> None:
        if self._alerts is not None:
            self._alerts.clear(_ALERT)


def _utc(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)
