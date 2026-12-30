"""「加入下载」的 JavLibrary「我想要」单部写入 (``JAVLIBRARY_WANT`` 任务): 加入下载时标想要, 取消 / 入库后撤.

约束 (设计依据: docs/dev/downloads.md):

- 每部片在同账号独占段 (``film_segment``) 里做完: 开详情页 (已知站内编号直接开, 否则按番号检索) -> 核对页面番号 (``is_same_number``, 对不上记
  ``number_mismatch`` 不写) -> 页面已是目标状态就不写 -> 否则 POST 写入 (``type=3``, 与同步共用 ``HttpGateway.write``). 每次运行的第一次写入后重开详情页核对按钮真的变了, 变不了就停 (写接口或应答判定有问题).
- 请求状态机 (``DownloadRow.jl_state``): ``pending_add`` -> ``writing`` -> ``added`` (我们写的) / ``preexisting`` (页面上本来就想要, 不写, 取消时也不撤) / ``not_on_site``;
  ``pending_remove`` -> ``writing`` -> ``removed``. ``writing`` 是租约: 写入前先条件更新成它, 写完用「状态还是 writing」条件落终态, 中途被取消 / 重新加入则按请求当时的状态改判
  (请求已取消 -> 刚写的想要要撤 ``pending_remove``; 撤想要时又被重新加入 -> 回 ``pending_add``). 进入 ``writing`` 时记下写入意图 (``jl_intent``: 加 / 撤), 写请求发出前再记 ``add_sent``;
  进程挂掉 / 任务被取消遗留的 ``writing`` 按意图恢复 (见 ``download_jl_reset_writing``): 撤 -> ``pending_remove``; 加且写请求已发出 -> ``pending_add`` 并标 ``add_resume``,
  重写时页面已是想要算我们写的 (``added``, 取消下载时要撤), 没发出过的当普通待加 (页面已是想要仍记 ``preexisting``, 取消时不撤).
- 站点级停止 (被拦 / 过盾不可用 / 预算用完 / 登录失效 / 账号停用 / 写被拒) 不计这一部的失败, 整个任务停在当前位置并让这部等一会儿再来 (``STOP_BACKOFF``);
  单部失败按 1 小时 -> 6 小时 -> 24 小时退避, 连续 ``MAX_ATTEMPTS`` 次记 ``failed`` (界面「再找一次」/ 重新加入可重置).
- 不受 JavLibrary 同步总开关限制 (用户 12-18); 每部之间随机间隔 ``javlibrary_sync.interval_min_s``..``interval_max_s``; 日志只写番号与类别, 不写页面原文与 cookie.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any

import structlog

from ..crawlers.parsing import is_same_number
from ..db.repos.downloads import (
    INTENT_ADD,
    INTENT_ADD_RESUME,
    INTENT_ADD_SENT,
    INTENT_REMOVE,
    JL_ADDED,
    JL_FAILED,
    JL_NOT_ON_SITE,
    JL_PENDING_ADD,
    JL_PENDING_REMOVE,
    JL_PREEXISTING,
    JL_REMOVED,
    JL_WRITING,
    STATUS_ACTIVE,
    STATUS_CANCELED,
    STATUS_DONE,
    DownloadRow,
)
from .errors import ItemFailed, StopReason, SyncStopped
from .plan import StateKind

_ENDED = frozenset({STATUS_CANCELED, STATUS_DONE})

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ..config import JavlibrarySyncConfig
    from ..db.repository import Repository
    from .gateway import SyncGateway
    from .parse import DetailState

logger = structlog.get_logger()

MAX_ATTEMPTS = 5
ITEM_BACKOFF = (timedelta(hours=1), timedelta(hours=6), timedelta(hours=24))
STOP_BACKOFF = timedelta(minutes=30)
NOT_ON_SITE_RETRY = timedelta(days=7)
WRITE_GAP_S = 3.0
NOT_FOUND = "not_found"
NUMBER_MISMATCH = "number_mismatch"
UNCHANGED = "write_unverified"

WORK_STATES = frozenset({JL_PENDING_ADD, JL_PENDING_REMOVE})

type Sleep = Callable[[float], Awaitable[None]]
type Progress = Callable[[int, int, str], Awaitable[None]]


@dataclass(slots=True)
class WantReport:
    due: int = 0
    added: int = 0
    preexisting: int = 0
    removed: int = 0
    not_on_site: int = 0
    failed: int = 0
    deferred: int = 0
    failures: dict[str, int] = field(default_factory=dict)
    stopped: StopReason | None = None

    def fail(self, category: str) -> None:
        self.failed += 1
        self.failures[category] = self.failures.get(category, 0) + 1


class WantExecutor:
    def __init__(
        self,
        repo: Repository,
        gateway: SyncGateway,
        cfg: JavlibrarySyncConfig,
        *,
        is_ready: Callable[[], bool] | None = None,
        progress: Progress | None = None,
        sleep: Sleep = asyncio.sleep,
        uniform: Callable[[float, float], float] = random.uniform,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._repo = repo
        self._gateway = gateway
        self._cfg = cfg
        self._is_ready = is_ready
        self._progress = progress
        self._sleep = sleep
        self._uniform = uniform
        self._now = now
        self.report = WantReport()
        self._verified = False
        self._started = False

    async def run(self) -> WantReport:
        try:
            await self._run()
        except SyncStopped as stop:
            self.report.stopped = stop.reason
            logger.warning("javlibrary want stopped", reason=stop.reason.value)
        return self.report

    async def _run(self) -> None:
        recovered = await self._repo.download_jl_reset_writing(self._now())
        if recovered:
            logger.info("javlibrary want recovered writing", count=recovered)
        due = await self._repo.download_jl_due(WORK_STATES, self._now())
        self.report.due = len(due)
        codes = await self._repo.javlibrary_known_video_codes([r.number for r in due])
        consecutive = 0
        for done, row in enumerate(due):
            if self._is_ready is not None and not self._is_ready():
                raise SyncStopped(StopReason.DISABLED)
            if self._progress is not None:
                await self._progress(done, len(due), row.number)
            if self._started:
                await self._sleep(self._uniform(self._cfg.interval_min_s, self._cfg.interval_max_s))
            self._started = True
            ok = await self._one(row, codes.get(row.number))
            consecutive = 0 if ok else consecutive + 1
            if consecutive >= MAX_ATTEMPTS:
                raise SyncStopped(StopReason.TOO_MANY_FAILURES)

    # --- 单部 ---

    async def _one(self, row: DownloadRow, known_code: str | None) -> bool:
        """处理一部; 返回是否成功 (软失败 / 站上没有不算失败). 站点级中断向上抛 (这部先回到原状态并等一会儿)."""
        adding = row.jl_state in {JL_PENDING_ADD, JL_NOT_ON_SITE}  # 站上没有的到复查时间当待加
        now = self._now()
        attempt = _Attempt(resumed=adding and row.jl_intent == INTENT_ADD_RESUME)
        intent = INTENT_ADD_RESUME if attempt.resumed else (INTENT_ADD if adding else INTENT_REMOVE)
        claimed = await self._repo.download_update(
            row.number, now, expect_jl={row.jl_state}, jl_state=JL_WRITING, jl_intent=intent
        )
        if claimed is None:
            return True  # 被取消 / 重新加入抢先改了状态: 这轮不碰
        try:
            async with self._gateway.film_segment():
                outcome = await self._write(claimed, adding=adding, known_code=known_code, attempt=attempt)
        except SyncStopped as stop:
            await self._back_off(claimed, adding, stop.reason.value, STOP_BACKOFF, count=False, resume=attempt.ours)
            raise
        except ItemFailed as failure:
            self.report.fail(failure.category)
            await self._item_failed(claimed, adding, failure.category, resume=attempt.ours)
            logger.warning("javlibrary want failed", number=row.number, add=adding, result=failure.category)
            return failure.category in {NOT_FOUND, NUMBER_MISMATCH}
        except BaseException:
            # 被取消 / 关停 / 别的异常: 不能把行丢在 writing, 按意图退回待办 (写请求可能已发出的加, 标 add_resume); 本轮的计数不动.
            with contextlib.suppress(Exception):
                await asyncio.shield(
                    self._back_off(claimed, adding, "interrupted", timedelta(0), count=False, resume=attempt.ours)
                )
            raise
        if outcome.dropped:  # 写请求发出前请求变了 (取消 / 重新加入): 什么都没写
            await self._repo.download_jl_release(
                claimed.number, self._now(), adding=adding, ours=attempt.resumed, jl_next_at=None, jl_error=None
            )
            return True
        await self._settle(claimed, adding, outcome)
        return True

    async def _still_wanted(self, number: str, adding: bool) -> bool:
        """写请求发出前再看一次: 请求的状态仍和这次写的方向一致."""
        current = await self._repo.download_get(number)
        return current is not None and current.jl_state == JL_WRITING and (current.status == STATUS_ACTIVE) is adding

    async def _write(self, row: DownloadRow, *, adding: bool, known_code: str | None, attempt: _Attempt) -> _Outcome:
        number = row.number
        code = row.jl_video_code or known_code
        detail: DetailState | None = None
        if code is not None:
            detail = await self._gateway.fetch_detail(code)
            if not _matches(detail, number):
                detail, code = None, None  # 编号对不上当它错了, 改走检索
                await self._sleep(WRITE_GAP_S)
        if detail is None:
            hit = await self._gateway.search(number)
            if hit.detail is not None:
                detail = hit.detail
            elif hit.video_code is not None:
                code = hit.video_code
                await self._sleep(WRITE_GAP_S)
                detail = await self._gateway.fetch_detail(code)
            else:
                return _Outcome(missing=True)
            if not _matches(detail, number):
                raise ItemFailed(NUMBER_MISMATCH)
        code = detail.video_code or code
        if detail.ajax_id is None:
            raise ItemFailed("no_ajax_id")
        if detail.subscribed == adding:
            # 页面已是目标状态: 不写. 恢复出来的待加 (上次写请求可能已发出) 页面已想要, 算我们写的
            return _Outcome(code=code, wrote=False, was_wanted=detail.subscribed, ours=adding and attempt.resumed)
        await self._sleep(WRITE_GAP_S)
        if adding:
            attempt.sent = True  # 写请求发出前先记下: 这之后任何中断, 恢复时页面已想要都算我们写的
            await self._repo.download_update(
                row.number,
                self._now(),
                expect_jl={JL_WRITING},
                jl_intent=INTENT_ADD_RESUME if attempt.resumed else INTENT_ADD_SENT,
            )
        sent = await self._gateway.write(
            StateKind.WANTED,
            detail.ajax_id,
            add=adding,
            video_code=code,
            confirm=partial(self._still_wanted, number, adding),
        )
        if not sent:
            return _Outcome(code=code, dropped=True)
        if not self._verified:
            await self._verify(code, number, adding)
            self._verified = True
        return _Outcome(code=code, wrote=True, was_wanted=detail.subscribed)

    async def _verify(self, code: str | None, number: str, adding: bool) -> None:
        """本次运行第一次写完后重开详情页, 想要按钮必须真的变了; 否则停 (写接口参数或应答判定有问题)."""
        await self._sleep(WRITE_GAP_S)
        try:
            if code is not None:
                detail = await self._gateway.fetch_detail(code)
            else:
                detail = (await self._gateway.search(number)).detail
        except ItemFailed as failure:
            raise SyncStopped(StopReason.WRITE_UNVERIFIED) from failure
        if detail is None or not _matches(detail, number) or detail.subscribed != adding:
            logger.warning("javlibrary want verify failed", number=number, add=adding)
            raise SyncStopped(StopReason.WRITE_UNVERIFIED)

    # --- 落状态 ---

    async def _settle(self, row: DownloadRow, adding: bool, outcome: _Outcome) -> None:
        """写完 (或页面本来就是目标状态) 落终态. 用「仍是 writing、请求状态仍是刚读到的」条件更新, 按这时请求的状态改判
        (中途被取消 / 重新加入); 读和写之间请求又变了就重读再判."""
        now = self._now()
        common: dict[str, Any] = {"jl_error": None, "jl_attempts": 0, "jl_next_at": None, "jl_intent": None}
        if outcome.code:
            common["jl_video_code"] = outcome.code
        if outcome.missing and adding:
            common["jl_next_at"] = now + NOT_ON_SITE_RETRY
        while True:
            current = await self._repo.download_get(row.number)
            if current is None or current.jl_state != JL_WRITING:
                updated, target = None, _target(adding, outcome, active=False)
                break
            target = _target(adding, outcome, active=current.status == STATUS_ACTIVE)
            updated = await self._repo.download_update(
                row.number, now, expect_jl={JL_WRITING}, expect_status={current.status}, jl_state=target, **common
            )
            if updated is not None:
                break
        self._count(adding, outcome)
        if not outcome.missing:  # 账号快照跟着这次看到 / 写成的状态走 (差异比对用)
            await self._repo.javlibrary_remote_set(row.number, video_code=outcome.code, wanted=adding)
        logger.info("javlibrary want settled", number=row.number, add=adding, state=target, written=outcome.wrote)
        if updated is not None and target == JL_REMOVED:
            await self._repo.javlibrary_wanted_drop([row.number])

    def _count(self, adding: bool, outcome: _Outcome) -> None:
        if not adding:
            if outcome.wrote:  # 页面本来就没标 / 站上找不到: 没有撤任何东西, 不计
                self.report.removed += 1
        elif outcome.missing:
            self.report.not_on_site += 1
        elif outcome.wrote or outcome.ours:
            self.report.added += 1
        else:
            self.report.preexisting += 1

    async def _item_failed(self, row: DownloadRow, adding: bool, category: str, *, resume: bool = False) -> None:
        attempts = row.jl_attempts + 1
        delay = ITEM_BACKOFF[min(attempts - 1, len(ITEM_BACKOFF) - 1)]
        # 请求方向已经变了 (取消 / 重新加入) 的不记 failed, 走下面按现状退回
        if attempts >= MAX_ATTEMPTS and await self._repo.download_update(
            row.number,
            self._now(),
            expect_jl={JL_WRITING},
            expect_status={STATUS_ACTIVE} if adding else _ENDED,
            jl_state=JL_FAILED,
            jl_error=category,
            jl_attempts=attempts,
            jl_intent=None,
        ):
            return
        await self._back_off(row, adding, category, delay, count=True, resume=resume)

    async def _back_off(
        self, row: DownloadRow, adding: bool, category: str, delay: timedelta, *, count: bool, resume: bool = False
    ) -> None:
        """按请求现在的状态回到待办 (``download_jl_release``), 等一会儿再来. ``count`` 假 (站点级停止) 不计这一部的失败次数. ``resume``: 加的写请求可能已发出, 下次页面已想要算我们写的."""
        now = self._now()
        await self._repo.download_jl_release(
            row.number,
            now,
            adding=adding,
            ours=resume,
            jl_error=category,
            jl_next_at=now + delay,
            jl_attempts=row.jl_attempts + 1 if count else row.jl_attempts,
        )


@dataclass(slots=True)
class _Attempt:
    """一部这次写入的进展 (只在内存里; 持久的意图在 ``jl_intent``)."""

    resumed: bool = False
    """这次是中断后恢复出来的待加."""
    sent: bool = False
    """加的写请求已经 (或正在) 发出."""

    @property
    def ours(self) -> bool:
        """页面上的想要可能是我们写的."""
        return self.resumed or self.sent


@dataclass(frozen=True, slots=True)
class _Outcome:
    code: str | None = None
    wrote: bool = False
    was_wanted: bool = False
    missing: bool = False
    ours: bool = False
    """没写 (页面已是想要), 但这是恢复出来的待加: 算我们写的."""
    dropped: bool = False
    """写请求发出前发现请求状态变了: 没写."""


def _target(adding: bool, outcome: _Outcome, *, active: bool) -> str:
    if not adding:
        return JL_PENDING_ADD if active else JL_REMOVED  # 撤的过程中被重新加入: 想要没了, 重新写
    if outcome.missing:
        return JL_NOT_ON_SITE
    if outcome.wrote or outcome.ours:
        return JL_ADDED if active else JL_PENDING_REMOVE  # 写的过程中被取消: 刚写的想要要撤
    return JL_PREEXISTING  # 页面本来就想要: 不写; 请求已结束的话下一次对账 / 入库时再按状态处理


def _matches(detail: DetailState, number: str) -> bool:
    return bool(detail.number) and is_same_number(detail.number or "", number)
