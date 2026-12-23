"""后台重新打包的常驻服务: 开关存在库里, 重启后照旧; 有新的原档就接着做.

盘点、整理与撤销也改 115 和文件索引, 不能同时进行: 它们经 ``quiet`` 请后台先停下, 做完后台自己接着来.
"""

from __future__ import annotations

import asyncio
import errno
import shutil
import time
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from curl_cffi.requests import AsyncSession

from ...config.manager import DiscardPackKind
from ...db.cloud115_models import Cloud115OriginalProblem, Cloud115OriginalStatus
from ...db.models import TaskStatus
from ...enums import TaskType
from ...library.rar import RarError, locate_rar
from ...net.mihomo_line import LineError, MihomoLine, mihomo_line
from ...net.mihomo_program import ensure_mihomo
from ...net.surfshark import NodeCatalog
from ...net.surfshark_city import surfshark_city
from ...utils.path import path_is_under, resolved_path
from ..api import Cloud115Error, StopReason, stop_reason
from ..classify import Classifier
from ..holds import HoldsUnavailable, film_holds
from ..password_login import has_credentials, relogin
from ..scope import Scope
from ..session_store import clear_session, load_session
from ..transfer.api import TransferApi
from ..transfer.check import CheckStep, TransferCheck
from ..transfer.oss import OssClient
from ..web_api import RETRY_WAITS, WebApi
from .budget import SpaceBudget
from .courier import TransferSlots, WebCourier
from .inspect import DurationRule
from .pipeline import Repacker, RepackSetup
from .runner import EXTRA_IN_FLIGHT, RepackReport, RepackRunner, RunnerLimits
from .table import FilmFolders, refresh_originals

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    from ...app.alerts import AlertBoard
    from ...config import HotSettings
    from ...config.manager import Cloud115Config
    from ...db.repository import Repository
    from ..api import Cloud115Api, Session
    from .courier import Courier

logger = structlog.get_logger()

_POLL_S = 60.0
_UPLOAD_SITE = "https://oss-cn-shenzhen.aliyuncs.com/"
"""115 的上传服务器所在的存储服务, 用来判断专用线路通不通."""
_LOOK_AGAIN_S = 1800.0
"""没有新动静时多久重新挑一遍 (片库、标注的改动不通知这里); 一份都没做成时也隔这么久再试."""
_GB = 1024**3
_KEEP_FREE = 5 * _GB
"""本机硬盘至少留这么多."""
_REMOTE_FREE = 50 * _GB
"""115 剩余空间少于这个就停: 旧文件要等新包传完才删, 回收站里的也占空间."""
_SPEED_SIZE = 50 * 1024**2
_CHECK_FOLDER = "check"
WORK_FOLDER = "amane-repack"
_ALERT = "cloud115_repack_stopped"
"""告警的类别与键: ``params = {"reason": Cloud115PauseReason, "detail": 说明}``."""

BUSY_TASKS = (
    TaskType.DISCARD,
    TaskType.DISCARD_RESTORE,
    TaskType.DISCARD_DATA_PACK,
    TaskType.ORGANIZE,
    TaskType.UPSCALE,
    TaskType.POSTER_UPSCALE,
)
"""这些任务在跑时给它们让硬盘与网络."""


class Cloud115PauseReason(StrEnum):
    """后台自己停下的原因."""

    TRIAL_DONE = "trial_done"
    """试做的几份做完了, 等用户看过."""
    NOT_LOGGED_IN = "not_logged_in"
    LOGIN_LOST = "login_lost"
    THROTTLED = "throttled"
    UNREACHABLE = "unreachable"
    TOO_MANY_REJECTED = "too_many_rejected"
    NO_PASSWORD = "no_password"
    KEY_NOT_EXPORTED = "key_not_exported"
    NO_RAR = "no_rar"
    NO_LINE = "no_line"
    """专用线路起不来."""
    BAD_FOLDER = "bad_folder"
    HOLDS_UNKNOWN = "holds_unknown"
    CLOUD_FULL = "cloud_full"
    DISK_FULL = "disk_full"
    FAILED = "failed"
    """程序出错, 详见日志."""


class Cloud115RepackPhase(StrEnum):
    OFF = "off"
    WORKING = "working"
    YIELDING = "yielding"
    """在跑, 但给别的任务让出了大部分名额."""
    WAITING = "waiting"
    """开着, 在等盘点、整理做完, 或等第一次盘点做完."""
    IDLE = "idle"
    """开着, 没有可做的了."""
    CAPPED = "capped"
    """开着, 24 小时的上传额度用完了."""
    OFFLINE = "offline"
    """开着, 连不上 115, 过一会再试."""


_TUNABLE = {"repack_downloads", "repack_uploads", "repack_daily_gb"}
"""做的途中直接生效的设置; 改了其他的要重新开始一轮."""


def _fixed(hot: HotSettings) -> tuple[object, ...]:
    video = hot.video_info
    account = hot.network.surfshark
    return (
        hot.cloud115.model_dump(exclude=_TUNABLE),
        (account.private_key, account.address),
        video.duration_tolerance_percent,
        video.duration_tolerance_minutes,
    )


class _StartOver(Exception):
    """这一轮用的设置过时了, 或专用线路断了: 重新开始一轮."""


class NotReady(Exception):
    """现在不能开始."""

    def __init__(self, reason: Cloud115PauseReason, text: str) -> None:
        self.reason = reason
        super().__init__(text)


@dataclass(slots=True)
class Live:
    """界面显示的当前状态."""

    phase: Cloud115RepackPhase = Cloud115RepackPhase.OFF
    download_rate: float = 0.0
    upload_rate: float = 0.0
    """字节每秒."""


@dataclass(slots=True)
class Connection:
    """一次运行用的连接."""

    api: Cloud115Api
    courier: Courier
    slots: TransferSlots
    rates: Callable[[], tuple[float, float]]
    """(下载, 上传) 字节每秒."""
    closers: list[AsyncSession[Any]] = field(default_factory=list)

    async def close(self) -> None:
        for http in self.closers:
            await http.close()
        await self.api.close()


type Connect = Callable[[Session, Cloud115Config, Path, str | None], Connection]
"""最后一个是专用线路的代理地址, 没有为空."""


@dataclass(slots=True)
class CheckProgress:
    """用户点的试传, 界面边做边看."""

    started_at: datetime
    running: bool = True
    steps: list[CheckStep] = field(default_factory=list)
    error: str | None = None


def _open(
    session: Session, cfg: Cloud115Config, data_dir: Path, line: str | None
) -> tuple[WebApi, AsyncSession[Any], AsyncSession[Any]]:
    """(接口, 下载, 上传)."""
    proxy = cfg.repack_proxy or cfg.proxy or None

    async def again() -> Session:
        return await relogin(cfg, data_dir, session)

    web = WebApi(
        session,
        list_api=cfg.list_api,
        gap=(cfg.request_gap_min_s, cfg.request_gap_max_s),
        proxy=proxy,
        relogin=again if has_credentials(cfg) else None,
        retry_waits=RETRY_WAITS,
    )
    transfer = line or proxy
    return web, AsyncSession(proxy=None if cfg.repack_download_direct else transfer), AsyncSession(proxy=transfer)


def connect_web(session: Session, cfg: Cloud115Config, data_dir: Path, line: str | None = None) -> Connection:
    web, downloads, uploads = _open(session, cfg, data_dir, line)
    slots = TransferSlots(cfg.repack_downloads, cfg.repack_uploads)
    courier = WebCourier(TransferApi(web), downloads, uploads, slots, workers=cfg.repack_downloads)
    return Connection(
        web, courier, slots, lambda: (courier.downloaded.rate, courier.uploaded.rate), [downloads, uploads]
    )


async def check_web(
    session: Session,
    cfg: Cloud115Config,
    data_dir: Path,
    workdir: Path,
    line: str | None,
    on_step: Callable[[CheckStep], None],
) -> None:
    """用自己生成的小文件试传、测速 (``transfer.check``), 走重新打包用的线路 ``line``."""
    web, downloads, uploads = _open(session, cfg, data_dir, line)
    try:
        await TransferCheck(
            web,
            TransferApi(web),
            downloads,
            oss=OssClient(uploads),
            root=cfg.archive_root,
            workdir=workdir,
            speed_size=_SPEED_SIZE,
            on_step=on_step,
        ).run()
    finally:
        await downloads.close()
        await uploads.close()
        await web.close()


@asynccontextmanager
async def _line(hot: HotSettings, data_dir: Path, catalog: NodeCatalog) -> AsyncGenerator[MihomoLine | None]:
    """设置里选了城市才有; 第一次用时先下载 mihomo."""
    if not hot.cloud115.repack_line_city:
        yield None
        return
    node = await surfshark_city(hot.cloud115.repack_line_city, hot.network.surfshark, catalog)
    program = await ensure_mihomo(data_dir, hot.network.proxy)
    async with mihomo_line(program, node, data_dir / "cloud115" / "line", _UPLOAD_SITE) as line:
        yield line


class RepackService:
    def __init__(
        self,
        repo: Repository,
        hot: Callable[[], HotSettings],
        data_dir: Path,
        *,
        alerts: AlertBoard | None = None,
        catalog: NodeCatalog | None = None,
        connect: Connect = connect_web,
        make_repacker: Callable[..., Repacker] = Repacker,
        check: Callable[..., Awaitable[None]] = check_web,
        poll: float = _POLL_S,
    ) -> None:
        self._repo = repo
        self._hot = hot
        self._data_dir = data_dir
        self._alerts = alerts
        self._catalog = catalog or NodeCatalog(data_dir / "surfshark" / "servers.json")
        self._connect = connect
        self._make_repacker = make_repacker
        self._check = check
        self._check_task: asyncio.Task[None] | None = None
        self.check: CheckProgress | None = None
        """最近一次试传."""
        self._poll = poll
        self._loop_task: asyncio.Task[None] | None = None
        self._run: asyncio.Task[RepackReport] | None = None
        self._wake = asyncio.Event()
        self._quiet = 0
        self._refresh_at = 0.0
        """什么时候重新挑一遍 (``time.monotonic``)."""
        self._chosen_by: tuple[object, ...] = ()
        """上次挑选时的设置."""
        self._rest_until = 0.0
        self._round = 0
        """每按一次开始、暂停加一: 正要开跑的那一轮据此作废."""
        self._counted = 0
        self.live = Live()

    # --- 生命周期 ---

    def start(self) -> None:
        if self._loop_task is None:
            self._loop_task = asyncio.create_task(self._loop())

    async def aclose(self) -> None:
        tasks = {task for task in (self._loop_task, self._check_task) if task is not None}
        self._loop_task = self._check_task = None
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks)

    async def _loop(self) -> None:
        state = await self._repo.cloud115_repack_state()
        if state.stopped is not None:  # 重启前自己停下的, 告警栏还要接着提醒
            self._raise_alert(Cloud115PauseReason(state.stopped), state.error)
        while True:
            try:
                await self._step()
            except NotReady as exc:
                await self._stop(exc.reason, str(exc))
            except Exception as exc:
                logger.exception("cloud115 repack failed")
                full = isinstance(exc, OSError) and exc.errno == errno.ENOSPC
                await self._stop(
                    Cloud115PauseReason.DISK_FULL if full else Cloud115PauseReason.FAILED,
                    f"{type(exc).__name__}: {exc}",
                )
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self._poll)
            self._wake.clear()

    @asynccontextmanager
    async def quiet(self) -> AsyncGenerator[None]:
        """盘点、整理、撤销期间后台停下; 做了一半的留着进度."""
        self._quiet += 1
        try:
            await self._halt()
            yield
        finally:
            self._quiet -= 1
            self.touch()

    def touch(self) -> None:
        """文件索引或标注变了: 重新挑一遍. 设置的改变自己会发现."""
        self._refresh_at = self._rest_until = 0.0
        self._wake.set()

    async def refresh(self) -> None:
        """按现在的索引、标注与设置更新核实表. 不知道哪些影片暂停处理时抛 ``HoldsUnavailable``."""
        await refresh_originals(self._repo, self._hot().cloud115)

    async def _halt(self) -> None:
        if self._run is not None:
            self._run.cancel()
            await asyncio.wait({self._run})

    # --- 用户的操作 ---

    async def begin(self, *, trial: int | None = None) -> None:
        """开始或继续; ``trial`` 只做这么多份. 不具备条件时抛 ``NotReady``."""
        await self.check_ready()
        await self._repo.cloud115_set_repack_state(running=True, trial_left=trial)
        await self._repo.cloud115_retry_originals(problem=Cloud115OriginalProblem.KEY_NOT_EXPORTED)
        self._clear_alert()
        self._round += 1
        self.touch()
        logger.info("cloud115 repack started", trial=trial)

    async def pause(self) -> None:
        """停下, 做了一半的下次接着做."""
        self._round += 1
        await self._repo.cloud115_set_repack_state(running=False)
        self._clear_alert()
        await self._halt()
        logger.info("cloud115 repack paused")

    async def abort(self) -> None:
        """停下并删掉本机的临时文件; 做了一半的退回待处理. 新包已经传到 115 的那几份不退, 下次接着换."""
        await self.pause()
        await self._repo.cloud115_reset_originals(only=[Cloud115OriginalStatus.WORKING])
        await self._drop_files()
        logger.info("cloud115 repack aborted")

    async def start_check(self) -> CheckProgress:
        """在 115 上试传一次并测速; 期间后台让开. 正在试传时返回那一次."""
        if self.check is not None and self.check.running:
            return self.check
        session = load_session(self._data_dir)
        if session is None:
            raise NotReady(Cloud115PauseReason.NOT_LOGGED_IN, "还没登录 115")
        work = await self._work_folder()
        self.check = progress = CheckProgress(datetime.now(UTC))
        self._check_task = asyncio.create_task(self._run_check(progress, session, work / _CHECK_FOLDER))
        return progress

    async def _run_check(self, progress: CheckProgress, session: Session, workdir: Path) -> None:
        try:
            async with self.quiet():
                hot = self._hot()
                async with _line(hot, self._data_dir, self._catalog) as line:
                    url = line.url if line is not None else None
                    await self._check(session, hot.cloud115, self._data_dir, workdir, url, progress.steps.append)
        except (Cloud115Error, LineError) as exc:
            progress.error = str(exc)
        except Exception as exc:
            logger.exception("cloud115 transfer check failed")
            progress.error = f"{type(exc).__name__}: {exc}"
        finally:
            progress.running = False
            await asyncio.to_thread(shutil.rmtree, workdir, ignore_errors=True)

    # --- 能不能开始 ---

    async def check_ready(self) -> None:
        hot = self._hot()
        if load_session(self._data_dir) is None:
            raise NotReady(Cloud115PauseReason.NOT_LOGGED_IN, "还没登录 115")
        try:
            locate_rar(hot.discard.rar_path)
        except RarError as exc:
            raise NotReady(Cloud115PauseReason.NO_RAR, str(exc)) from None
        password = hot.discard.password_for(DiscardPackKind.ARCHIVE)
        key_id = hot.discard.key_id_for(password)
        if key_id is None:
            raise NotReady(Cloud115PauseReason.NO_PASSWORD, "还没设置压缩包的密码: 先在「设置 → 弃置」里填好默认密码")
        if key_id not in await self._repo.exported_keys():
            raise NotReady(
                Cloud115PauseReason.KEY_NOT_EXPORTED, "现在用的钥匙还没导出过: 先在「设置 → 弃置」里导出一份钥匙表收好"
            )
        try:
            await film_holds(self._repo)
        except HoldsUnavailable as exc:
            raise NotReady(Cloud115PauseReason.HOLDS_UNKNOWN, str(exc)) from None
        await self._work_folder()

    async def _work_folder(self) -> Path:
        chosen = self._hot().cloud115.repack_folder
        root = Path(chosen) if chosen else self._data_dir
        roots = [Path(item) for library in await self._repo.list_libraries() for item in library.roots]

        def problem() -> str | None:
            if chosen and not root.is_absolute():
                return f"临时文件夹必须写完整路径: {chosen}"
            if chosen and not root.is_dir():
                return f"临时文件夹不存在: {chosen}"
            work = resolved_path(root / WORK_FOLDER)
            if inside := next((item for item in roots if path_is_under(work, resolved_path(item))), None):
                return f"临时文件夹不能在媒体库里: {inside}"
            return None

        text = await asyncio.to_thread(problem)
        if text is not None:
            raise NotReady(Cloud115PauseReason.BAD_FOLDER, text)
        return root / WORK_FOLDER

    async def _drop_files(self, keep: Path | None = None) -> None:
        """删掉中间文件; 打好没传的包不再占着钥匙. ``keep``: 设置里现在的位置, 还放在那里就不删."""
        folder = (await self._repo.cloud115_repack_state()).folder
        if folder is None or (work := Path(folder)) == keep:
            return
        for path in await asyncio.to_thread(lambda: list(work.glob("*/new/*.rar"))):
            pack = await self._repo.cloud115_registered_pack(str(path))
            if pack is not None and pack.id is not None and pack.remote_id is None:
                await self._repo.retire_discard_packs([pack.id])
        await asyncio.to_thread(shutil.rmtree, work, ignore_errors=True)
        await self._repo.cloud115_set_repack_folder(None)

    # --- 运行 ---

    async def _look(self) -> None:
        """设置变了、``touch`` 过或隔得够久了就重新挑一遍. 不知道哪些影片暂停处理时抛 ``NotReady``."""
        now, chosen_by = time.monotonic(), _fixed(self._hot())
        if now < self._refresh_at and chosen_by == self._chosen_by:
            return
        self._refresh_at, self._chosen_by = now + _LOOK_AGAIN_S, chosen_by
        self._rest_until = 0.0
        try:
            await self.refresh()
        except HoldsUnavailable as exc:
            self._refresh_at = 0.0
            raise NotReady(Cloud115PauseReason.HOLDS_UNKNOWN, str(exc)) from None

    async def _step(self) -> None:
        current = self._round
        state = await self._repo.cloud115_repack_state()
        latest = await self._repo.cloud115_latest_scan()
        if self._quiet or latest is None or latest.id is None or not latest.completed:
            self.live = Live(Cloud115RepackPhase.WAITING if state.running else Cloud115RepackPhase.OFF)
            return
        try:
            await self._look()
        except NotReady:
            if state.running:
                raise
            return
        if not state.running:
            self.live = Live()
            return
        if time.monotonic() < self._rest_until or not await self._repo.cloud115_next_originals(1):
            self.live = Live(Cloud115RepackPhase.IDLE)
            return
        await self.check_ready()
        if self._quiet or self._round != current:
            self._wake.set()
            return
        self._counted = 0
        self._run = asyncio.create_task(self._run_once(latest.id, state.trial_left))
        try:
            await asyncio.wait({self._run})
        except asyncio.CancelledError:
            await self._halt()
            raise
        finally:
            run, self._run = self._run, None
            self.live = Live(Cloud115RepackPhase.WAITING if self._quiet else Cloud115RepackPhase.OFF)
        if not run.cancelled():
            await self._finish(run.result())

    async def _finish(self, report: RepackReport) -> None:
        await self._count(report)
        state = await self._repo.cloud115_repack_state()
        logger.info(
            "cloud115 repack run ended",
            done={status.value: count for status, count in report.done.items()},
            held=report.held,
            stopped=report.stopped.value if report.stopped is not None else None,
        )
        if report.stopped is not None:
            if report.stopped is StopReason.LOGIN_LOST:
                clear_session(self._data_dir)
            await self._stop(Cloud115PauseReason(report.stopped.value), report.error)
        elif state.trial_left == 0:
            await self._stop(Cloud115PauseReason.TRIAL_DONE, None)
        elif report.done or self._wake.is_set():  # 途中有人叫过: 有新动静, 不歇
            self._wake.set()
        else:  # 剩下的都是暂停处理的影片: 别每分钟连一次 115
            self._rest_until = time.monotonic() + _LOOK_AGAIN_S
            self.live = Live(Cloud115RepackPhase.IDLE)

    async def _count(self, report: RepackReport) -> None:
        """试做做完一份就记一份: 中途让给盘点或重启, 不会从头数起."""
        if (finished := report.done.total() - self._counted) > 0:
            self._counted += finished
            await self._repo.cloud115_count_trial(finished)

    async def _stop(self, reason: Cloud115PauseReason, detail: str | None) -> None:
        self.live = Live()
        if not (await self._repo.cloud115_repack_state()).running:  # 用户已经停下了
            return
        await self._repo.cloud115_set_repack_state(running=False, stopped=reason.value, error=detail)
        self._raise_alert(reason, detail)

    def _raise_alert(self, reason: Cloud115PauseReason, detail: str | None) -> None:
        if self._alerts is not None:
            self._alerts.raise_alert(_ALERT, _ALERT, "warning", reason=reason.value, detail=detail or "")

    def _clear_alert(self) -> None:
        if self._alerts is not None:
            self._alerts.clear(_ALERT)

    async def _run_once(self, scan_id: int, trial: int | None) -> RepackReport:
        hot = self._hot()
        session = load_session(self._data_dir)
        work = await self._work_folder()
        if session is None:
            raise NotReady(Cloud115PauseReason.NOT_LOGGED_IN, "还没登录 115")
        await self._drop_files(keep=work)
        await self._repo.cloud115_set_repack_folder(str(work))
        try:
            async with _line(hot, self._data_dir, self._catalog) as line:
                return await self._run_on(line, hot, session, work, scan_id, trial)
        except LineError as exc:
            raise NotReady(Cloud115PauseReason.NO_LINE, str(exc)) from None

    async def _run_on(
        self, line: MihomoLine | None, hot: HotSettings, session: Session, work: Path, scan_id: int, trial: int | None
    ) -> RepackReport:
        cfg, fixed = hot.cloud115, _fixed(hot)
        budget = SpaceBudget(await asyncio.to_thread(_local_limit, work, cfg.repack_max_gb * _GB))
        connection = self._connect(session, cfg, self._data_dir, line.url if line is not None else None)
        try:
            if trouble := await self._cloud_trouble(connection.api):
                return trouble
            repacker = self._make_repacker(
                self._repo,
                connection.api,
                connection.courier,
                RepackSetup(
                    scope=Scope.from_config(cfg),
                    classifier=Classifier.from_config(cfg),
                    video_extensions=frozenset(item.lower() for item in cfg.video_extensions),
                    duration=DurationRule(
                        hot.video_info.duration_tolerance_percent, hot.video_info.duration_tolerance_minutes
                    ),
                    page_size=cfg.page_size,
                    scan_id=scan_id,
                    work=work,
                ),
                budget=budget,
                discard=lambda: self._hot().discard,
                film_folders=FilmFolders(self._repo, cfg),
            )

            limits = RunnerLimits(parallel=1, count=trial)
            yielding = False

            async def tune() -> None:
                nonlocal yielding
                if _fixed(self._hot()) != fixed or (line is not None and not line.alive):
                    raise _StartOver
                await self._look()
                yielding = await self._tune(connection, limits)

            async def progress(report: RepackReport, busy: int) -> None:
                await self._count(report)
                self.live = Live(_phase(runner, busy, yielding=yielding), *connection.rates())

            runner = RepackRunner(self._repo, repacker, limits, tune=tune, progress=progress)
            try:
                return await runner.run()
            except _StartOver:
                logger.info("cloud115 repack settings changed or line died")
                self.touch()
                return runner.report
        finally:
            await connection.close()

    async def _cloud_trouble(self, api: Cloud115Api) -> RepackReport | None:
        """开始之前先看登录好不好、115 还有没有空间."""
        try:
            account = await api.account()
        except Cloud115Error as exc:
            return RepackReport(stopped=stop_reason(exc), error=str(exc))
        if account.space_total is not None and account.space_used is not None:
            free = account.space_total - account.space_used
            if free < _REMOTE_FREE:
                raise NotReady(Cloud115PauseReason.CLOUD_FULL, f"115 只剩 {free / _GB:.0f} GB, 先清理回收站或扩容")
        return None

    async def _tune(self, connection: Connection, limits: RunnerLimits) -> bool:
        """按现在的设置与别的任务忙不忙调名额; 返回要不要让路."""
        cfg = self._hot().cloud115
        limits.parallel = cfg.repack_uploads + EXTRA_IN_FLIGHT
        limits.daily_bytes = cfg.repack_daily_gb * _GB
        busy = await self._repo.find_tasks(statuses=[TaskStatus.RUNNING], task_types=BUSY_TASKS)
        connection.slots.resize(cfg.repack_downloads, cfg.repack_uploads, yielding=bool(busy))
        return bool(busy)

    async def uploaded_today(self) -> int:
        return await self._repo.cloud115_uploaded_since(datetime.now(UTC) - timedelta(days=1))


def _phase(runner: RepackRunner, busy: int, *, yielding: bool) -> Cloud115RepackPhase:
    if not busy and runner.offline:
        return Cloud115RepackPhase.OFFLINE
    if not busy and runner.capped:
        return Cloud115RepackPhase.CAPPED
    return Cloud115RepackPhase.YIELDING if yielding else Cloud115RepackPhase.WORKING


def _local_limit(work: Path, limit: int) -> int:
    """(同步) 临时文件夹最多能占多少: 设置里的上限, 且给硬盘留出一些."""
    work.mkdir(parents=True, exist_ok=True)
    used = sum(path.stat().st_size for path in work.rglob("*") if path.is_file())
    room = shutil.disk_usage(work).free + used - _KEEP_FREE
    if room <= 0:
        raise NotReady(
            Cloud115PauseReason.DISK_FULL, f"放临时文件的硬盘快满了, 至少要空出 {_KEEP_FREE // _GB} GB: {work}"
        )
    return min(limit, room)
