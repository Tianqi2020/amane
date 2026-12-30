"""兜底失败的按退避自动重试 (fork 自有, 台账 Q214; 站点恢复后的补抓见 ``handlers/rescue_failures.py``).

只有「站点被判故障后恢复」才补抓会漏掉两类失败: 站点没被判成故障的零星失败, 以及没发出请求的几类 (cooldown / rate_limited /
archive_budget, javlibrary 的 fetch_timeout; 它们本来就不计入站点健康). 这里挂在定时检查上补这个洞:

- 对象: 未解决、当时想补的字段 (``wanted``) 现在仍为空的失败行 (只因共演缺口请求的缺的是名单, 不看字段), 影片没被弃置;
- 退避: 距上次失败 / 上次补抓满 ``BACKOFF`` (1 小时、6 小时、24 小时) 才到期, 次数上限沿用 ``scraping.rescue_retry_max``
  (默认 2 次, 即只用前两档), 与站点恢复补抓共用 ``retries`` 计数; 原因是一时的 (``TRANSIENT_REASONS``: 被挡、超时、网络等)
  用完后再每天排一次, 最多 ``EXTRA_DAILY`` 次, 仍不行留在失败清单里手动重试; (fork) 最近一次失败是没发出请求 / 被限流的行
  (``NO_REQUEST_REASONS`` / ``NO_REQUEST_SITE_REASONS``) 不受次数上限, 按最后一档每天重试: 这类失败不说明这个站没有这部片;
  (fork) 过盾类失败 (``budget_retry.CHALLENGE_REASONS``) 的行同样没有永久上限: 过不了盾也不说明没有这部片;
  其中用完原有次数、上次补抓又没写回新失败的放慢到每 7 天一次 (多半没真去问, 见 ``row_due_at``);
- (fork) 固定失败的行 (``status == permanent``, 见 ``rescue_permanent``) 不排: 重试也不会变好, 界面标「固定失败 (原因)」, 要重试手动点;
- 想补的字段已经有值的行直接结案 (``resolved_by=nothing_to_fill``), 影片按到期的行批量读取 (B12);
- 站点此刻被判故障的不排 (等它恢复, 走恢复补抓), 避免对着挂掉的站空转; (fork) 例外: 过盾类失败的行在过盾通道可用时, 每站每轮放行 1 部
  (照样要到自己的退避时间), 用来试站点是否恢复 (两个补抓入口都停着时, 没有别的请求能让它恢复);
- (fork) 过盾类失败 (``budget_retry.CHALLENGE_REASONS``) 的行, 站此刻过不去 (浏览器通道暂停) 时不排、不计次数; 兜底站的过盾失败只由这里补抓
  (``budget_retry`` 不排兜底行);
- (fork) 队列里已有会问到这个站的同号刮削任务 (排队或在跑; 整片刮削或限定的站里有它) 时这一轮不排、不计次数;
- (fork) 每轮排之前先把现行规则下不会再问的共演失败行结案 (``rescue_failures.resolve_never_asked``);
- 不挤占正常队列: 任务优先级 ``-2`` (低于普通刮削与维护任务的 ``-1``), 队列里排队的刮削已多于 ``BUSY_QUEUED`` 时这一轮不排,
  每轮最多 ``BATCH`` 部; 任务队列暂停时不排;
- 只补抓这个站 (``only_sites``) 且一律不整理 (``no_organize``).

同一个定时检查每 ``CHECK_SECONDS`` 另跑一次缺项影片与演员的低优先级补问 (``handlers/online_check.py`` / ``actor_site_backfill.py``);
缺项补问开关开着时, 每一轮还做一次演员资料的空闲补抓 (``actor_site_backfill.queue_actor_idle_backfill``, 只看有没有正常优先级的刮削, 不看下面的排队上限).
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import structlog

from .. import failures  # (fork)
from ..db.models import TaskStatus
from ..db.repos.rescue_failures import NAMED_ASK, NO_REQUEST_REASONS, NO_REQUEST_SITE_REASONS
from ..db.task_group_context import as_system_origin
from ..enums import TaskType
from ..parsing import ContentType
from ..rescue_permanent import is_permanent_row
from ..sources import runtime as sources_runtime
from .actor_site_backfill import queue_actor_gap_backfill, queue_actor_idle_backfill
from .budget_retry import CHALLENGE_REASONS  # (fork)
from .models import ScrapePayload
from .online_check import queue_online_checks
from .rescue_failures import empty_wanted_fields, resolve_never_asked, scrape_numbers_in_queue, site_queued
from .retry_steps import BACKOFF  # (fork) 距上次补抓, 没补抓过则距上次失败; 超过档数沿用最后一档
from .source_gaps import ensure_scan_for_version, queue_source_gap_retries  # (fork)

if TYPE_CHECKING:
    from ..config.manager import HotSettings
    from ..db.repository import Repository
    from ..db.rescue_failure_models import RescueFailure
    from ..net.site_session import SessionStore

logger = structlog.get_logger(__name__)

POLL_SECONDS = 600.0
CHECK_SECONDS = 3600.0
BATCH = 20
"""每轮最多排多少部 (一部一个站一个任务)."""
BUSY_QUEUED = 20
"""队列里排队的刮削任务多于这个数时这一轮不排."""
PRIORITY = -2
QUIET_RETRY = timedelta(days=7)
"""(fork) 过盾类的行用完原上限、上次补抓又没写回新失败时的间隔 (见 ``row_due_at``)."""
EXTRA_DAILY = 5
"""一时原因的失败, ``rescue_retry_max`` 用完后再按天补抓的次数."""
TRANSIENT_REASONS = frozenset(
    {
        "network",
        "timeout",
        "fetch_timeout",
        "queue_timeout",
        "cooldown",
        # (fork) 过盾服务的角落小窗超时 / 冷却: 原来靠预算补抓重试, 现在归这里
        "corner_timeout",
        "corner_cooldown",
        "rate_limited",
        "server_error",
        "empty_response",
        "cloudflare_challenge",
        "cloudflare_blocked",
        "ip_banned",
        # 年龄确认页实为商品下架, 现在能认出来: 再抓一次就按「该站没有」结案; 真的年龄墙是站点故障, 次数照样有上限
        "age_verification",
    }
)
NOTHING_TO_FILL = "nothing_to_fill"
"""失败行结案原因: 想补的字段已经有值 (B12)."""


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def due_at(last_failed_at: datetime, last_retry_at: datetime | None, retries: int) -> datetime:
    """这一行下一次自动补抓的时刻."""
    base = _aware(last_retry_at or last_failed_at)
    return base + BACKOFF[min(retries, len(BACKOFF) - 1)]


def _attempt_limit(row: RescueFailure, retry_max: int) -> int:
    return retry_max + (EXTRA_DAILY if row.reason in TRANSIENT_REASONS else 0)


def row_due_at(row: RescueFailure, retry_max: int) -> datetime:
    """(fork) 这一行下一次自动补抓的时刻. 过盾类的行补抓次数已达原上限、而上次补抓后没有写回新的失败时放慢到 ``QUIET_RETRY``:
    多半是引擎没问这个站 (没有触发原因等), 每天排一次只是空跑; 但任务也可能是被取消或中途失败, 所以只放慢, 不停也不结案."""
    if (
        row.reason in CHALLENGE_REASONS
        and row.retries >= _attempt_limit(row, retry_max)
        and row.last_retry_at is not None
        and _aware(row.last_retry_at) >= _aware(row.last_failed_at)
    ):
        return _aware(row.last_retry_at) + QUIET_RETRY
    return due_at(row.last_failed_at, row.last_retry_at, row.retries)


def capped(row: RescueFailure, retry_max: int) -> bool:
    """次数已用完; 最近一次失败是没发出请求 / 被限流 / (fork) 过盾类的行不算 (见模块说明)."""
    if row.reason in CHALLENGE_REASONS:
        return False
    no_request = row.reason in NO_REQUEST_REASONS or (row.site, row.reason) in NO_REQUEST_SITE_REASONS
    return row.retries >= _attempt_limit(row, retry_max) and not no_request


def next_auto_retry_at(row: RescueFailure, *, auto_retry: bool, retry_max: int) -> datetime | None:
    """(fork) 暂时失败的行下一次自动补抓的时刻 (界面「下次自动重试」); 固定失败 / 已用完次数 / 关了自动补抓的行没有."""
    if not auto_retry or retry_max <= 0 or capped(row, retry_max) or is_permanent_row(row.status):
        return None
    return row_due_at(row, retry_max)


async def schedule_backoff_retries(
    repo: Repository,
    hot: HotSettings,
    *,
    now: datetime | None = None,
    limit: int = BATCH,
    challenge_ready: Callable[[str], bool] = lambda site: True,  # (fork)
) -> int:
    """为到期的失败行排只补抓这个站的刮削 (不整理, 低优先级); 返回排了几个任务."""
    scraping = hot.scraping
    if not scraping.rescue_auto_retry or scraping.rescue_retry_max <= 0:
        return 0
    stamp = now or datetime.now(UTC)
    faulty = {row.site for row in await repo.rescue_site_health() if row.faulty_since is not None}
    payloads: list[ScrapePayload] = []
    picked: list[int] = []
    due_rows: list[RescueFailure] = []
    for row in await repo.unresolved_rescue_failures():
        if row.id is None or capped(row, scraping.rescue_retry_max):
            continue
        if row.site in faulty and row.reason not in CHALLENGE_REASONS:
            continue
        if is_permanent_row(row.status):
            continue
        if stamp < row_due_at(row, scraping.rescue_retry_max):
            continue
        due_rows.append(row)
    # (B12) 到期的行一次批量读影片 (原来逐行 get_metadata, 失败行多时是 N+1)
    films = {m.id: m for m in await repo.get_metadata_by_ids([row.metadata_id for row in due_rows])}
    nothing_to_fill: list[int] = []
    in_queue = await scrape_numbers_in_queue(repo) if due_rows else {}  # (fork)
    probed: set[str] = set()  # (fork) 故障站这一轮已放行过试探
    for row in due_rows:
        assert row.id is not None
        meta = films.get(row.metadata_id)
        if meta is None or meta.discarded_at is not None:
            continue
        if not row.costar_only and not empty_wanted_fields(meta, row.wanted):
            # (B12) 想补的字段已经有值了: 这行失败记录没有用了, 直接结案 (不然每一轮都要再读一遍影片、再判一遍)
            nothing_to_fill.append(row.id)
            continue
        if len(payloads) >= limit:
            continue
        if row.reason in CHALLENGE_REASONS and not challenge_ready(row.site):
            continue  # (fork) 过盾暂时过不去: 不排、不计次数
        if site_queued(in_queue, meta.number, row.site):
            continue  # (fork) 队列里已有会问这个站的同号任务: 这一轮不排、不计次数
        if row.site in faulty:  # (fork) 故障站: 每轮只试 1 部
            if row.site in probed:
                continue
            probed.add(row.site)
        payloads.append(
            ScrapePayload(
                number=meta.number,
                content_type=ContentType(meta.content_type),
                variant=meta.variant or "",
                fresh_sites=[row.site],
                only_sites=[row.site],
                no_organize=True,
                own_retry=True,  # (fork)
                ask_named=NAMED_ASK in row.wanted,  # (fork) 点名问的行: 重试照样点名, 否则又按「用不着问」跳过
            )
        )
        picked.append(row.id)
    if nothing_to_fill:
        await repo.resolve_rescue_failures(nothing_to_fill, NOTHING_TO_FILL, now=stamp)
    if not payloads:
        return 0
    with as_system_origin():
        await repo.create_tasks(TaskType.SCRAPE, payloads, priority=PRIORITY)
    await repo.mark_rescue_retried(picked, now=stamp)
    return len(payloads)


class RescueBackoffScheduler:
    def __init__(
        self,
        repo: Repository,
        get_hot: Callable[[], HotSettings],
        worker_paused: Callable[[], bool] = lambda: False,
        *,
        poll_seconds: float = POLL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        get_sessions: Callable[[], SessionStore | None] = lambda: None,
        challenge_ready: Callable[[str], bool] = lambda site: True,  # (fork)
    ) -> None:
        self._repo = repo
        self._get_hot = get_hot
        self._worker_paused = worker_paused
        self._poll = poll_seconds
        self._clock = clock
        self._get_sessions = get_sessions
        self._challenge_ready = challenge_ready  # (fork)
        self._next_check = clock()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="rescue-backoff-retry")

    async def aclose(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _loop(self) -> None:
        await asyncio.sleep(self._poll)  # 启动后先让正常队列跑起来
        while True:
            try:
                await self.tick()
                failures.ok("rescue_backoff")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures.note("rescue_backoff", "兜底失败的退避重试一直失败", exc)
                logger.warning("rescue backoff retry tick failed", exc_info=True)
            await asyncio.sleep(self._poll)

    async def tick(self) -> int:
        """查一次: 队列暂停 / 正忙时不排, 否则排到期的补抓; 返回排了几个."""
        if self._worker_paused():
            return 0
        try:  # (fork) 出错不挡后面的兜底重试、缺项补查与补抓
            await queue_actor_idle_backfill(  # 不受下面的排队上限约束: 低优先级的影片批次排着也算空闲
                self._repo, self._get_hot(), store=sources_runtime.get_store(), sessions=self._get_sessions()
            )
        except Exception:
            logger.warning("actor idle backfill failed", exc_info=True)
        if await self._repo.count_tasks([TaskStatus.QUEUED], [TaskType.SCRAPE]) > BUSY_QUEUED:
            return 0
        await resolve_never_asked(self._repo, self._get_hot())  # (fork) 设置中途改了也能跟上
        queued = await schedule_backoff_retries(self._repo, self._get_hot(), challenge_ready=self._challenge_ready)
        if queued:
            logger.info("rescue backoff retries queued", count=queued)
        if self._clock() >= self._next_check:
            self._next_check = self._clock() + CHECK_SECONDS
            hot, sessions = self._get_hot(), self._get_sessions()
            queued += await queue_online_checks(self._repo, hot, sessions=sessions)
            await ensure_scan_for_version(self._repo)  # (fork) 装上新版本后盘点一次「暂时找不到」
            queued += await queue_source_gap_retries(self._repo, hot, sessions=sessions)  # (fork)
            store = sources_runtime.get_store()
            queued += await queue_actor_gap_backfill(self._repo, hot, store=store, sessions=sessions)
        return queued
