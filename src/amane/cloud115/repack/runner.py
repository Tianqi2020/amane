"""后台重新打包: 几份同时进行, 一份接一份做到没有了为止.

- 下载、上传、解压各有名额, 同时在做的份数比上传名额多两份: 一份在下载、一份在解压, 上传不用等.
- 别的任务在用硬盘时下载降到一半, 上传照旧.
- 登录失效、风控立即全部停下. 连不上时等一会再来, 连等几次都不行才停. 停下时做了一半的留着进度.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import structlog

from ...db.cloud115_models import Cloud115OriginalProblem, Cloud115OriginalStatus, Cloud115OriginalStep
from ..api import Cloud115Error, LoginLost, StopReason, Unreachable, stop_reason

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from ...db.cloud115_models import Cloud115Original
    from ...db.repository import Repository
    from .pipeline import Repacker

logger = structlog.get_logger()

EXTRA_IN_FLIGHT = 2
MAX_REFUSED = 5
"""连续几份都被 115 拒绝就停: 多半是接口或登录出了问题, 不是文件的问题."""
OFFLINE_WAIT_S = 600.0
OFFLINE_TRIES = 6
_LOOK_EVERY_S = 15.0
_CAP_CHECK_S = 600.0
_REFUSALS = frozenset({Cloud115OriginalProblem.BAD_DOWNLOAD, Cloud115OriginalProblem.BAD_UPLOAD})


_DONE_STATUSES = (Cloud115OriginalStatus.VERIFIED, Cloud115OriginalStatus.PACKED)


@dataclass
class RepackReport:
    done: Counter[Cloud115OriginalStatus] = field(default_factory=Counter)
    """这一次做完的份数, 按结果分."""
    recounted: int = 0
    """(fork) 其中以前算过「做完」的 (停在等钥匙、这次接着删): 试做的份数不重复扣."""
    problems: Counter[Cloud115OriginalProblem] = field(default_factory=Counter)
    uploaded: int = 0
    """这一次传上去的字节数."""
    in_use: int = 0
    """(fork, Q253) 文件或文件夹正被别的程序占用 (拒绝访问), 这次跳过的份数; 下次再做."""
    stopped: StopReason | None = None
    error: str | None = None


@dataclass(slots=True)
class RunnerLimits:
    """途中可以改 (在 ``tune`` 里), 下一份起按新的来."""

    parallel: int
    """同时进行几份."""
    daily_bytes: int = 0
    """24 小时内最多上传多少; 0 = 不限."""
    count: int | None = None
    """做完几份就停 (试运行); 有问题的也算."""
    levels: Mapping[str, int] = field(default_factory=dict)
    """来源名 → 级别 (``Versions.levels``), 小的先做."""


class RepackRunner:
    def __init__(
        self,
        repo: Repository,
        repacker: Repacker,
        limits: RunnerLimits,
        *,
        tune: Callable[[], Awaitable[None]],
        progress: Callable[[RepackReport, int], Awaitable[None]],
        blocked: Callable[[], Awaitable[bool]] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """``tune``: 每隔几秒调一次, 按别的任务忙不忙改传输名额. ``progress(报告, 正在做的份数)``.
        ``blocked``: 留给转码的占满了, 先不开始新的."""
        self._repo = repo
        self._repacker = repacker
        self._limits = limits
        self._tune = tune
        self._progress = progress
        self._blocked = blocked
        self.blocked = False
        self._sleep = sleep
        self._started = 0
        self._waited: set[int] = set()  # (fork)
        self._in_use: set[int] = set()  # (fork, Q253) 这次跳过的 (文件被占用)
        self._refused = 0
        self._offline = 0
        self._resume_at = 0.0
        self._capped: tuple[int, float] | None = None
        """(到了的上限, 下次再查的时间)."""
        self.report = RepackReport()

    @property
    def offline(self) -> bool:
        """连不上 115, 在等."""
        return time.monotonic() < self._resume_at

    @property
    def capped(self) -> bool:
        """24 小时的上传额度用完了, 在等."""
        return self._capped is not None

    async def run(self) -> RepackReport:
        running: dict[asyncio.Task[Cloud115Original], int] = {}
        try:
            while True:
                await self._tune()
                exhausted = await self._fill(running)
                await self._progress(self.report, len(running))
                if not running:
                    if exhausted:
                        return self.report
                    left = self._resume_at - time.monotonic()
                    await self._sleep(min(_LOOK_EVERY_S, left) if left > 0 else _LOOK_EVERY_S)
                    continue
                finished, _ = await asyncio.wait(running, timeout=_LOOK_EVERY_S, return_when=asyncio.FIRST_COMPLETED)
                for task in finished:
                    self._settle(task, running.pop(task))
                if self.report.stopped is not None:
                    return self.report
        finally:
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)

    async def _fill(self, running: dict[asyncio.Task[Cloud115Original], int]) -> bool:
        """补到够数. 返回真表示没有可做的了 (或试运行的份数已满); 等网络、等上传额度、等转码时返回假."""
        while len(running) < self._limits.parallel:
            if self._limits.count is not None and self._started >= self._limits.count:
                return True
            self.blocked = self._blocked is not None and await self._blocked()
            if self.blocked or self.offline or await self._over_daily():
                return False
            rows = await self._repo.cloud115_next_originals(
                1, skip=[*running.values(), *self._in_use], levels=self._limits.levels
            )
            if not rows or rows[0].id is None:
                return True
            self._started += 1
            if rows[0].step == Cloud115OriginalStep.PLACED and rows[0].status in _DONE_STATUSES:  # (fork)
                self._waited.add(rows[0].id)
            running[asyncio.create_task(self._repacker.process(rows[0].id))] = rows[0].id
        return False

    async def _over_daily(self) -> bool:
        cap = self._limits.daily_bytes
        if self._capped is not None and self._capped[0] == cap and time.monotonic() < self._capped[1]:
            return True
        since = datetime.now(UTC) - timedelta(days=1)
        over = cap > 0 and await self._repo.cloud115_uploaded_since(since) >= cap
        self._capped = (cap, time.monotonic() + _CAP_CHECK_S) if over else None
        return over

    def _settle(self, task: asyncio.Task[Cloud115Original], original_id: int) -> None:
        """记下一份的结果. 不是 115 的问题也不是这一份的问题 (磁盘满、读不了数据库等) 原样抛出, 整个停下."""
        report = self.report
        try:
            row = task.result()
        except Unreachable as exc:
            self._started -= 1  # 没做完, 等一会接着做的还是它
            if not self.offline:  # 同时断的几份只算一次
                self._offline += 1
                self._resume_at = time.monotonic() + OFFLINE_WAIT_S
                logger.warning("cloud115 repack offline, waiting", error=str(exc), times=self._offline)
            if self._offline > OFFLINE_TRIES:
                report.stopped, report.error = StopReason.UNREACHABLE, str(exc)
            return
        except PermissionError as exc:  # (fork, Q253) 只是这一份的文件被占用: 这次跳过, 别的照做, 不整个停
            self._started -= 1
            self._in_use.add(original_id)
            report.in_use += 1
            logger.warning("cloud115 repack file in use, skipped this run", original_id=original_id, error=str(exc))
            return
        except Cloud115Error as exc:
            if report.stopped is not StopReason.LOGIN_LOST:
                report.stopped = StopReason.LOGIN_LOST if isinstance(exc, LoginLost) else stop_reason(exc)
                report.error = str(exc)
            return
        self._offline = 0
        status = Cloud115OriginalStatus(row.status)
        report.done[status] += 1
        if original_id in self._waited:  # (fork)
            self._waited.discard(original_id)
            report.recounted += 1
        if status is not Cloud115OriginalStatus.PROBLEM:
            report.uploaded += row.pack_size or 0
        problem = Cloud115OriginalProblem(row.problem) if row.problem is not None else None
        if problem is not None:
            report.problems[problem] += 1
        self._refused = self._refused + 1 if problem in _REFUSALS else 0
        if self._refused >= MAX_REFUSED:
            report.stopped, report.error = StopReason.TOO_MANY_REJECTED, row.detail
