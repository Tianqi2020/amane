"""(fork) 下架片剧照存档兜底: DMM 剧照下架后, 取它在网页存档 (Wayback Machine) 里的原图副本.

背景 (2026-12-15 审计, 见问题台账 Q46): 下架片的剧照地址仍是 ``pics.dmm.co.jp`` (及 aws 高清副本), 下架后 302 到占位图或 404;
存档里常还留着当年的 ``jp-N`` 大图 (原始字节, 长边 800). ``ResourceStore.acquire_extrafanart`` 在所有站都没下到剧照时调这里.

做法:

* 候选: 各站地址里的 DMM 剧照大图 (``extrafanart_kind`` 为 ``fanart``, 即 ``jp-N``; 小样图不要), 统一转成存档里实际存在的
  ``pics.dmm.co.jp`` 原址形态 (aws 副本按 ``dmm_cdn`` 的规则反推), 去重后全部要 (站点列了几张就取几张, ``ARCHIVE_STILL_MAX`` 只防异常长的列表).
* 逐张: 先查缓存 (资源键见 ``archive_key``, 下过就不再发请求); 没有则用本模块的 ``find_snapshot_200`` (CDX 接口按状态码过滤, 见其说明) 查该地址有没有 HTTP 200 的快照
  (没有就跳过, 连续 ``ARCHIVE_STILL_MAX_MISSES`` 张都没有就整体放弃), 有则经 ``ResourceStore.acquire`` 下载快照的原始字节
  (``<时间戳>id_/<原址>``), 写盘、占位图判定、长边与大小校验都沿用 ``acquire``.
* 限速: 查询与下载都走 ``crawlers.archive`` 的存档门 (同一出站通道串行、间隔不小于 ``ARCHIVE_MIN_INTERVAL``、429 按 ``Retry-After`` 退避、
  二次 429 冷却); 门在冷却中、排队超限或存档不可达时, 放弃这次兜底 (已下到的保留). 整个兜底另有总时限 (``budget_for``: 每
  ``ARCHIVE_STILL_BUDGET_STILLS`` 张候选 ``ARCHIVE_STILL_BUDGET`` 秒).
* 按部放行: 门是串行的, 多部片同时兜底时请求交错进门, 每部都在排别人的队, 总时限按墙钟算会全部耗在排队上. 所以同一出站通道上同时只放
  ``_admission_capacity`` 部片发存档请求 (要发第一个请求时才排, 全部命中缓存 / 负缓存的不排), 一部做完或停下再放下一部; 等放行时让出工作位.
  总时限从放行起算, 且不含在存档门前排队、等出口恢复的时间 (记在本次兜底自己的 ``QueueClock`` 里, 累计排队另由 ``archive.QUEUE_TOTAL_LIMIT`` 封顶).
* 记录: 资源行的键是合成地址 ``https://web.archive.org/web/id_/<DMM 原址>`` (不带时间戳, 同一张图稳定命中缓存; 它不能直接取),
  行的 ``meta["archive"]`` 记存档服务、原址、快照时间与快照页地址. 日志 ``extrafanart restored from web archive``.
  ``handlers.file.collect_live_resource_refs`` 把这些键算作仍被引用 (按影片的 DMM 剧照地址推出), 不被孤儿清理当成无主资源.
* 负缓存: 存档明确答复「没有 HTTP 200 快照」(``find_snapshot_200`` 返回 ``None``, 即 CDX 答 ``[]``) 的原址, 在第一层 ``resource_fetches`` 记一条
  ``archive_missing`` (网址是资源键); 之后在核对间隔内 (``recheck_hours``, 缺省同占位行的 ``PLACEHOLDER_RETRY_HOURS``, 0 为不节流) 不再查,
  按「没有快照」计数. 查询失败、429、门冷却都不记 (下次照常查). 没启用来源库时没有负缓存.
"""

from __future__ import annotations

import asyncio
import re
import time
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlencode
from weakref import WeakKeyDictionary

import structlog

from .. import task_issues  # (fork)
from ..concurrency.net_activity import net_waiting
from ..crawlers import archive as archive_gate
from ..crawlers.archive import SNAPSHOT_ROOT, Snapshot, _gated, recovery_wait
from ..crawlers.archive_pool import pooled_plan
from ..crawlers.http import HttpClient
from ..crawlers.queue_clock import QueueClock, bind_queue_clock, queue_wait
from ..live_setting import live
from ..net.errors import FailureKind, FailureReason, RequestError, RequestFailure, SourceError
from ..sources import resource_context as rc
from ..utils.dmm_images import is_sample_name
from ..utils.maker_images import is_maker_image

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable
    from pathlib import Path

    from ..net.http import WebClient
    from .placeholders import SizePolicy
    from .resource_store import ResourceStore
    from .stills_round import ExtrafanartReport

logger = structlog.get_logger()

ARCHIVE_STILL_MAX = 60
"""每部片最多从存档取几张剧照: 只是防异常长列表的安全上限, 远大于站点实际列出的张数 (开发库最多 40), 正常是列了几张就取几张."""
ARCHIVE_STILL_MAX_MISSES = 2
"""连续这么多张都没有快照就整体放弃 (同一部片的 jp-N 要么都被存过、要么都没有)."""
ARCHIVE_STILL_BUDGET = 300.0
"""每 ``ARCHIVE_STILL_BUDGET_STILLS`` 张候选给的存档兜底时限 (秒); 一部片的总时限见 ``budget_for``."""
ARCHIVE_STILL_BUDGET_STILLS = 10
"""时限按候选张数分档的档宽: 每张两次存档请求 (各间隔不小于 4 秒), 一档 10 张实测远用不满 300 秒."""

_FAIL_FAST_429 = frozenset({429})

ARCHIVE_SERVICE = "wayback"
META_ARCHIVE = "archive"
"""资源行 ``meta["archive"]``: ``{"service", "original_url", "snapshot_url", "raw_url", "archived_at"}``."""

_PICS = "https://pics.dmm.co.jp"
_AWS = "https://awsimgsrc.dmm.co.jp/pics_dig/"
_MONO = "mono/movie/"
_MONO_CATEGORY = "adult"
"""aws 的 mono 路径省去了分类目录; 存档里的 pics 原址带它, 有码 (``adult``) 是绝大多数."""


def archive_original_url(url: str) -> str | None:
    """DMM 剧照大图地址 → 存档里存在的 ``pics.dmm.co.jp`` 原址; (fork, Q46) 片商官网的图原样返回;
    其他 (别的站、DMM 小样图) 返回 ``None``."""
    if is_maker_image(url):
        return url
    clean = url.split("?", 1)[0].split("#", 1)[0]
    # 只看开头, 不拆网址: 数据占用与清理要对全库几十万个地址各问一次
    if not clean.startswith((_AWS, f"{_PICS}/")) or is_sample_name(clean.rsplit("/", 1)[-1]):
        return None
    if clean.startswith(_AWS):
        rel = clean[len(_AWS) :]
        if rel.startswith(_MONO) and rel.count("/") == 3:  # mono/movie/<cid>/<文件>: 补回分类目录
            rel = f"{_MONO}{_MONO_CATEGORY}/{rel[len(_MONO) :]}"
        return f"{_PICS}/{rel}"
    return clean


def archive_key(original_url: str) -> str:
    """存档副本在资源表里的键 (合成地址, 不能直接请求; 不带时间戳, 同一张图稳定命中缓存)."""
    return f"{SNAPSHOT_ROOT}/id_/{original_url}"


def archive_candidates(urls_by_site: dict[str, list[str]], *, limit: int | None = None) -> list[str]:
    """各站地址里的 DMM 剧照大图, 转成存档原址并按出现顺序去重 (pics 与 aws 副本是同一张);
    (fork, Q46) 片商官网的剧照排在全部 DMM 图之后."""
    seen: dict[str, None] = {}
    for urls in urls_by_site.values():
        for url in urls:
            original = archive_original_url(url)
            if original is not None:
                seen.setdefault(original)
    found = sorted(seen, key=is_maker_image)  # 稳定排序: DMM 在前
    return found if limit is None else found[:limit]


def archive_refs(urls: Iterable[str]) -> list[str]:
    """一批剧照地址对应的存档资源键 (给孤儿清理算「仍被引用」用)."""
    return [archive_key(o) for u in urls if (o := archive_original_url(u)) is not None]


class SnapshotDownloader:
    """给 ``ResourceStore.acquire`` 用的下载通道: 把资源键换成快照的原始地址, 经存档门串行下载.

    只实现 ``acquire`` 用到的 ``download``. 下载以 ``fail_fast_statuses={429}`` 关掉 ``WebClient`` 的通用 429 重试, 第一次 429 就带着
    ``Retry-After`` 回到这里, 在门里按存档门的规则 (``Retry-After`` 退避, 超上限或二次 429 熔断冷却) 退避重试一次、再失败就冷却并抛 ``RequestError``,
    这个异常穿过 ``acquire`` 到兜底循环, 放弃剩下的.
    """

    def __init__(self, web: WebClient, http: HttpClient, raw_url: str) -> None:
        self._web = web
        self._http = http
        self._raw_url = raw_url

    def __getattr__(self, name: str) -> Any:
        """只实现 ``download``: 别的 ``WebClient`` 方法被调到 (例如对合成键做 HEAD 核对) 明确报错, 不是含糊的 ``AttributeError``."""
        if name.startswith("_"):  # 协议探测 (copy / pickle / getattr 默认值) 仍按属性不存在处理
            raise AttributeError(name)
        raise NotImplementedError(f"SnapshotDownloader 只支持 download, 不支持 {name} (资源键是合成地址, 不能直接请求)")

    async def download(self, url: str, dest: Path, *, status_out: list[int] | None = None, **kwargs: Any) -> bool:
        seen: list[int] = []
        waits: list[float] = []

        async def request() -> bool:
            seen.clear()
            waits.clear()
            # 429 不走 WebClient 的通用短退避 (fail_fast), 带回 Retry-After 交存档门按它退避 / 熔断
            ok = await self._web.download(
                self._raw_url,
                dest,
                status_out=seen,
                fail_fast_statuses=_FAIL_FAST_429,
                retry_after_out=waits,
                **kwargs,
            )
            if not ok and 429 in seen:
                raise RequestError(
                    self._raw_url,
                    RequestFailure(
                        kind=FailureKind.HTTP_STATUS,
                        status=429,
                        message="HTTP 429",
                        retry_after=waits[-1] if waits else None,
                    ),
                )
            return ok

        try:
            return await _gated(self._http, request, url=self._raw_url)
        finally:
            if status_out is not None:
                status_out.extend(seen)


_ADMISSIONS: WeakKeyDictionary[Any, asyncio.Semaphore] = WeakKeyDictionary()
"""出站通道 (``WebClient``) → 存档剧照兜底的放行名额. 与 ``archive._gate_for`` 同样按通道分: 热重载重建网络栈后换新的一份."""


def _admission_capacity(http: HttpClient) -> int:
    """同时放几部片: 存档主机在代理池里有几个出口就几部 (每个出口一部的请求就能占满它的节奏), 没有池时 1 部."""
    pooled = pooled_plan(http, CDX_ENDPOINT)
    return len(pooled[1].exits) if pooled is not None else 1


@asynccontextmanager
async def _admitted(client: WebClient, http: HttpClient) -> AsyncGenerator[None]:
    """排到这部片的放行名额再继续 (按到达顺序); 等的时候不记排队时间钟 (不占总时限, 也不占 ``QUEUE_TOTAL_LIMIT``), 但让出工作位."""
    gate = _ADMISSIONS.get(client)
    if gate is None:
        gate = _ADMISSIONS[client] = asyncio.Semaphore(_admission_capacity(http))
    with net_waiting():
        await gate.acquire()
    try:
        yield
    finally:
        gate.release()


def budget_for(candidates: int) -> float:
    """一部片的存档兜底总时限 (秒): 按候选张数每 ``ARCHIVE_STILL_BUDGET_STILLS`` 张一档、每档 ``ARCHIVE_STILL_BUDGET`` 秒, 至少一档.
    从放行起算, 不含等放行、在存档门前排队与等出口恢复的时间; 超时放弃, 已下到的保留."""
    return ARCHIVE_STILL_BUDGET * max(1, -(-candidates // ARCHIVE_STILL_BUDGET_STILLS))


class _Budget:
    """一部片的总时限计时: 放行时开始; 截止时刻随本次兜底的排队时间钟顺延, 只算自己在做事的时间."""

    def __init__(self, total: float) -> None:
        self.clock = QueueClock()
        self.admitted = asyncio.Event()
        self.total = total
        self._started = 0.0

    def start(self) -> None:
        self._started = time.monotonic()
        self.admitted.set()

    def left(self, now: float | None = None) -> float:
        """还剩几秒 (放行前是整个预算)."""
        if not self.admitted.is_set():
            return self.total
        current = time.monotonic() if now is None else now
        return self._started + self.total + self.clock.waited(current) - current

    async def watch(self, limit: asyncio.Timeout) -> None:
        """看门: 放行后自己在做事的时间用完就让 ``limit`` 立刻到期 (兜底在当前那一步收到 ``TimeoutError``)."""
        await self.admitted.wait()
        loop = asyncio.get_running_loop()
        while (left := self.left()) > 0:
            await asyncio.sleep(max(left, 1.0) if self.clock.queueing else left)
        limit.reschedule(loop.time())


STOP_RATE_LIMITED = "rate_limited"
"""停下的原因: 全部出口 / 门都在限速冷却, 最早恢复的时间已超过剩余预算."""
STOP_QUEUE = "queue_timeout"
"""停下的原因: 在存档门前排队超过上限."""
STOP_BUDGET = "budget"
"""停下的原因: 总时限 (``budget_for``) 用完."""
STOP_FAILED = "failed"
"""停下的原因: 存档不可达或其它请求错误."""
ARCHIVE_COOLDOWN_RETRIES = 6
"""一步 (查快照 / 下一张) 因限速失败后, 等出口恢复再试的最多次数."""
ARCHIVE_WAIT_MAX = 60.0
"""单次等恢复的上限 (秒): 等得更久就停下记成可补抓, 不让一个任务长时间占着工作位 (最早恢复晚于它的当作等不起)."""
_MIN_PAUSE = 1.0


def _is_rate_limited(exc: SourceError) -> bool:
    return exc.reason is FailureReason.RATE_LIMITED or exc.http_status == 429


async def _until_recovered[T](step: Callable[[], Awaitable[T]], http: HttpClient, url: str, budget: _Budget) -> T:
    """跑一步; 因限速失败 (全部出口 429 / 门冷却) 时, 预算内等最早恢复的出口再试 (单次最多等 ``ARCHIVE_WAIT_MAX`` 秒), 等不起 (最早恢复晚于剩余预算或上限) 就把原错误抛出."""
    for attempt in range(ARCHIVE_COOLDOWN_RETRIES + 1):
        try:
            return await step()
        except SourceError as exc:
            if not _is_rate_limited(exc) or attempt == ARCHIVE_COOLDOWN_RETRIES:
                raise
            wait = max(recovery_wait(http, url), _MIN_PAUSE)
            if wait > ARCHIVE_WAIT_MAX or wait >= budget.left():
                raise
            logger.info("extrafanart web archive rate limited, waiting for an exit", wait=round(wait, 1), url=url)
            with queue_wait():  # 记进排队时间钟: 在工作位里的等待能触发让位
                await archive_gate._sleep(wait)
    raise AssertionError("unreachable")  # pragma: no cover


async def acquire_archived_stills(
    store: ResourceStore,
    urls_by_site: dict[str, list[str]],
    client: WebClient,
    *,
    recheck_hours: float | None = None,
    size_policy: SizePolicy | None = None,
    report: ExtrafanartReport | None = None,
) -> list[Path]:
    """取候选剧照在存档里的副本, 返回落盘路径 (按候选顺序); 没有候选、没有快照、存档不可用时返回已取到的 (可能为空). 不抛异常.

    要发存档请求时先排放行名额 (``_admitted``), 预算从放行起算、不含排队 (``_Budget``).
    全部出口 / 门都在限速冷却时不放弃: 在预算内等最早恢复的出口再继续 (``_until_recovered``); 预算用完或等不起才停,
    已下到的保留, 没处理完的张数与原因记进 ``report`` (``archive_unfinished`` / ``archive_stop``), 供刮削记成可补抓.
    """
    originals = archive_candidates(urls_by_site, limit=live("scraping.archive_still_max", ARCHIVE_STILL_MAX))
    if not originals:
        return []
    http = HttpClient(web=client)
    budget = _Budget(budget_for(len(originals)))
    paths: list[Path] = []
    misses = 0
    maker_from = sum(not is_maker_image(o) for o in originals)  # (fork, Q46) 这个下标起是片商官网的
    gave_up_dmm = False
    stopped_at: int | None = None
    stop: str | None = None
    if report is not None:
        report.archive_ran = True
    index = 0
    try:
        with bind_queue_clock(budget.clock):
            async with AsyncExitStack() as stack, asyncio.timeout(None) as limit:
                watchdog = asyncio.create_task(budget.watch(limit))

                async def admit() -> None:
                    if not budget.admitted.is_set():
                        await stack.enter_async_context(_admitted(client, http))
                        budget.start()

                try:
                    for index, original in enumerate(originals):
                        if index == maker_from and index:  # (fork, Q46) DMM 的取到了就不再取官网的 (同一批画面)
                            if paths:
                                break
                            misses, gave_up_dmm = 0, False
                        if gave_up_dmm and index < maker_from:
                            continue
                        key = archive_key(original)
                        cached = await store.resolve(key)
                        if cached is not None:
                            paths.append(cached)
                            misses = 0
                            continue
                        if await known_missing(key, recheck_hours):
                            snapshot = None  # (负缓存) 核对间隔内存档确认过没有快照: 不再查
                        else:
                            await admit()
                            snapshot = await _until_recovered(
                                lambda original=original: find_snapshot_200(http, original),
                                http,
                                CDX_ENDPOINT,
                                budget,
                            )
                            if snapshot is None:
                                await rc.note_resource_fetch(
                                    key, rc.OUTCOME_ARCHIVE_MISSING, kind="fanart", detail={"original_url": original}
                                )
                        if snapshot is None:
                            misses += 1
                            if misses >= ARCHIVE_STILL_MAX_MISSES:
                                logger.info("extrafanart web archive has no snapshots, giving up", original=original)
                                if index < maker_from < len(originals) and not paths:  # (fork, Q46) 还有官网的可试
                                    gave_up_dmm = True
                                    continue
                                break
                            continue
                        misses = 0
                        await admit()
                        path = await _until_recovered(
                            lambda snapshot=snapshot, key=key: _fetch_snapshot(
                                store, client, http, key, snapshot, recheck_hours, size_policy
                            ),
                            http,
                            snapshot.raw_url,
                            budget,
                        )
                        if path is not None:
                            paths.append(path)
                finally:
                    watchdog.cancel()
    except (SourceError, TimeoutError) as exc:  # 网络类失败 (含 RequestError / 总时限): 预期内, 记一行警告放弃
        stopped_at = index
        stop = (
            STOP_BUDGET
            if isinstance(exc, TimeoutError)
            else STOP_RATE_LIMITED
            if _is_rate_limited(exc)
            else STOP_QUEUE
            if exc.detail == "queue_timeout"
            else STOP_FAILED
        )
        logger.warning(
            "extrafanart web archive fallback aborted",
            error=f"{type(exc).__name__}: {exc}",
            kept=len(paths),
            reason=stop,
            unfinished=len(originals) - index,
            queued=round(budget.clock.waited(), 1),
        )
    except Exception as exc:  # 兜底只是锦上添花, 不能影响主流程; 但非网络类异常是缺陷, 带堆栈记下来再放弃
        task_issues.warn("存档剧照兜底", "", exc)
        logger.exception("extrafanart web archive fallback crashed", kept=len(paths))
    if report is not None and stop is not None and stopped_at is not None:
        report.archive_stop, report.archive_unfinished = stop, len(originals) - stopped_at
    if paths:
        logger.info("extrafanart restored from web archive", count=len(paths), candidates=len(originals))
    return paths


CDX_ENDPOINT = "https://web.archive.org/cdx/search/cdx"
_TIMESTAMP = re.compile(r"\d{14}")


async def find_snapshot_200(http: HttpClient, original: str) -> Snapshot | None:
    """该原址最近一份 HTTP 200 快照; 存档明确答「没有」才返回 ``None`` (负缓存只依据这个答复), 取不到答复按请求 / 解析错误冒泡.

    不用可用性接口 (``/wayback/available``): 它只回「离给定时间最近的一份」, 下架后 DMM 图常有 302 的新快照 (实测 rbk00012jp-1 在
    2026-01 有 302 快照, 更早有 200), 最近一份是 302 就会被误判成没有; 它还会在超时时回 ``archived_snapshots: {}`` 加 ``error`` 字段
    (与「没有」同形). 这里用 CDX 接口在服务端按状态码过滤 (``filter=statuscode:200``) 并取最后一条 (``limit=-1``): 应答是
    ``[["timestamp","statuscode"], ["<14 位时间戳>","200"]]``, 没有 200 快照时是 ``[]``. 仍走存档门 (串行、间隔、429 退避 / 冷却).
    """
    query = f"{CDX_ENDPOINT}?" + urlencode(
        {"url": original, "output": "json", "filter": "statuscode:200", "fl": "timestamp,statuscode", "limit": "-1"}
    )
    data = await _gated(http, lambda: http.get_json(query, fail_fast_statuses=_FAIL_FAST_429), url=query)
    if not isinstance(data, list):
        raise SourceError(FailureReason.PARSE_ERROR, detail=query)
    rows = [row for row in data[1:] if isinstance(row, list) and len(row) >= 2]
    if not rows:
        return None
    timestamp, status = str(rows[-1][0]), str(rows[-1][1])
    if status != "200" or not _TIMESTAMP.fullmatch(timestamp):
        raise SourceError(FailureReason.PARSE_ERROR, detail=query)
    return Snapshot(original_url=original, timestamp=timestamp)


async def known_missing(key: str, recheck_hours: float | None) -> bool:
    """负缓存: 这个资源键当前的第一层观测是 ``archive_missing``, 且还在核对间隔内."""
    from .resource_store import PLACEHOLDER_RETRY_HOURS, ResourceStore

    row = await rc.latest_fetch(key)
    if row is None or row.get("outcome") != rc.OUTCOME_ARCHIVE_MISSING or not row.get("fetched_at"):
        return False
    hours = PLACEHOLDER_RETRY_HOURS if recheck_hours is None else recheck_hours
    return not ResourceStore._recheck_due({"checked_at": row["fetched_at"]}, hours)


async def _fetch_snapshot(
    store: ResourceStore,
    client: WebClient,
    http: HttpClient,
    key: str,
    snapshot: Snapshot,
    recheck_hours: float | None,
    size_policy: SizePolicy | None,
) -> Path | None:
    downloader = cast("WebClient", SnapshotDownloader(client, http, snapshot.raw_url))
    path = await store.acquire(key, downloader, recheck_hours=recheck_hours, kind="fanart", size_policy=size_policy)
    if path is None:
        return None
    await store.patch_meta(
        key,
        set_={
            META_ARCHIVE: {
                "service": ARCHIVE_SERVICE,
                "original_url": snapshot.original_url,
                "snapshot_url": snapshot.page_url,
                "raw_url": snapshot.raw_url,
                "archived_at": snapshot.archived_at,
            }
        },
    )
    return path
