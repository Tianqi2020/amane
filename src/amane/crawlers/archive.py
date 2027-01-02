"""网页存档 (Internet Archive Wayback Machine) 的取页共用件: 查快照、取原始页、按声明解码、全局间隔.

兜底来源 (``wayback_dmm`` / ``wayback_official``) 共用. 流程固定两步: 先用可用性接口查精确网址有没有快照
(没有就一个字节的页面都不取), 有才取页; 取页走 ``<timestamp>id_/<原网址>``, 拿到存档时的原始字节,
不带存档工具栏与链接改写. 两步都直连 (``archive.org`` 不走日本出口, 见站点默认设置), 间隔不小于
``ARCHIVE_MIN_INTERVAL`` 秒, 同一出站通道上同一时刻只有一个存档请求在途; 5xx 的退避沿用 ``WebClient``.

429 在门内处理 (``_gated``): 请求不走 ``WebClient`` 的通用重试 (2 秒 / 5 秒的短退避对限速无用), 而是按 ``Retry-After``
(没有则 ``RATE_LIMIT_DEFAULT_WAIT`` 秒, 最长 ``RATE_LIMIT_MAX_WAIT`` 秒) 持门等待后重试一次; 仍 429 才按 ``rate_limited`` 失败.
排队等门的时间另记在 ``QueueClock`` 里, 且最长 ``GATE_QUEUE_LIMIT`` 秒, 见 ``ArchiveGate.run``.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode
from weakref import WeakKeyDictionary

from ..concurrency.net_activity import net_waiting  # (fork) 任务层让位
from ..live_setting import live
from ..net.errors import FailureReason, RequestError, SourceError
from .archive_pool import ArchiveGatePool, pooled_plan  # (fork) 多出口
from .http import capture_response
from .models import ArchiveRef, MediaMetadata
from .priority_lock import PrioritySemaphore, actor_request
from .queue_clock import current_queue_clock, queue_wait

if TYPE_CHECKING:
    from .http import HttpClient

AVAILABLE_ENDPOINT = "https://archive.org/wayback/available"
CDX_ENDPOINT = "https://web.archive.org/cdx/search/cdx"
CDX_MIN_LENGTH = 8000
"""``find_snapshot_cdx`` 挑快照的最小长度 (CDX 的 ``length``, 压缩后的字节数): 年龄确认页只有 2.4 KB 上下, 站点详情页 14 KB 以上."""
SNAPSHOT_ROOT = "https://web.archive.org/web"
ARCHIVE_MIN_INTERVAL = 4.0
"""存档请求之间的最小间隔 (秒), 查可用性与取页共用一个计时."""
RATE_LIMIT_DEFAULT_WAIT = 30.0
"""429 没带 ``Retry-After`` 时, 门内等多久再重试 (秒)."""
RATE_LIMIT_MAX_WAIT = 60.0
"""门内为 429 最长等多久 (秒): ``Retry-After`` 再大也封顶, 不让一个站把门占死."""
GATE_QUEUE_LIMIT = 600.0
"""存档请求在门前排一次队的上限 (秒): 超过就放弃这次请求 (``SourceError(TIMEOUT, detail="queue_timeout")``), 不无限排下去.
只管存档请求 (``_gated``); ``host_gate.paced`` 的门不设上限."""
QUEUE_TOTAL_LIMIT = 900.0
"""一个取回任务 (一个兜底站一部片) 累计排队的上限 (秒), 多次进门叠加也不能超过."""
COOLDOWN_DEFAULT = 60.0
"""二次 429 且没带 ``Retry-After`` 时, 门冷却多久 (秒)."""
COOLDOWN_MAX = 3600.0
"""``Retry-After`` 再大, 冷却也封顶 (秒), 免得常驻进程里门被冷却成一天."""

_sleep = asyncio.sleep
"""等待用的睡眠 (测试里换成假时钟)."""

_TIMESTAMP = re.compile(r"\d{14}")
_META_CHARSET = re.compile(rb"""charset\s*=\s*["']?\s*([A-Za-z0-9_\-]+)""", re.IGNORECASE)
_FALLBACK_ENCODINGS = ("utf-8", "euc_jp", "cp932")


@dataclass(frozen=True)
class Snapshot:
    original_url: str
    timestamp: str

    @property
    def raw_url(self) -> str:
        """存档时的原始页面 (``id_``: 不带工具栏、不改写链接)."""
        return f"{SNAPSHOT_ROOT}/{self.timestamp}id_/{self.original_url}"

    @property
    def page_url(self) -> str:
        """存档页 (带工具栏, 浏览器里直接打开看): 原站下架后用它代替原网址."""
        return f"{SNAPSHOT_ROOT}/{self.timestamp}/{self.original_url}"

    @property
    def archived_at(self) -> str:
        """存档时间 (ISO 8601 UTC), 由 14 位时间戳 ``YYYYMMDDhhmmss`` 换算."""
        ts = self.timestamp
        return f"{ts[0:4]}-{ts[4:6]}-{ts[6:8]}T{ts[8:10]}:{ts[10:12]}:{ts[12:14]}Z"

    def ref(self) -> ArchiveRef:
        return ArchiveRef(
            service="wayback", url=self.page_url, original_url=self.original_url, archived_at=self.archived_at
        )


def attach_snapshot(meta: MediaMetadata, snapshot: Snapshot) -> MediaMetadata:
    """给存档来源的结果记上存档引用: ``source_url`` 改为存档页网址 (原站已下架, 原网址打不开), 原网址在 ``archive`` 里."""
    meta.archive = snapshot.ref()
    meta.source_url = snapshot.page_url
    return meta


class ArchiveGate:
    """串行化存档请求并保证相邻请求至少隔 ``interval`` 秒.

    默认排队不设上限 (``host_gate.paced`` 的各个主机门沿用); 存档请求 (``_gated``) 传 ``queue_limit``.
    门还有一个限速冷却 (``cool_down``): 冷却期内新来的和排队中的请求都不再发出, 直接以 ``rate_limited`` 失败."""

    def __init__(self) -> None:
        self._lock = PrioritySemaphore(
            1
        )  # (fork) 带优先级的锁: ``actor_first`` 开时演员请求先取, 关时与 ``asyncio.Lock`` 一样 FIFO
        self.actor_first = False  # (fork) 演员刮削的请求在本门排队时先于影片刮削 (``host_gate.gate_for`` 按设置给)
        self._last = 0.0
        self._next_slot = 0.0  # (fork) 发出时刻间隔模式下下一次最早的发出时刻
        self._in_flight: tuple[int, PrioritySemaphore] | None = None  # (fork) 发出时刻间隔模式的同时在途 (上限, 名额)
        self._cooldown_until = 0.0
        self.odd_url: str | None = None  # (fork) 上一个认不出页面的网址, 见 ``get_minnano_page``

    def cool_down(self, seconds: float) -> None:
        """冷却 ``seconds`` 秒 (已在冷却时取更晚的截止)."""
        self._cooldown_until = max(self._cooldown_until, time.monotonic() + seconds)

    def cooldown_remaining(self) -> float:
        """(fork) 冷却还剩几秒 (没在冷却为 0)."""
        return max(0.0, self._cooldown_until - time.monotonic())

    def _high(self) -> bool:
        return self.actor_first and actor_request.get()

    def _check_cooldown(self) -> None:
        if time.monotonic() < self._cooldown_until:
            clock = current_queue_clock()
            if clock is not None:
                clock.abort = "cooldown"
            raise SourceError(FailureReason.RATE_LIMITED, detail="cooldown")

    async def run[T](
        self,
        interval: float,
        call: Callable[[], Awaitable[T]],
        *,
        queue_limit: float | None = None,
        slot_paced: bool = False,
        max_in_flight: int = 2,
        check: Callable[[], None] | None = None,  # (fork)
    ) -> T:
        """在门里执行 ``call``. 等锁的时间记进当前上下文的 ``QueueClock`` (若有); ``queue_limit`` (秒, ``None`` = 不限) 内
        没等到就放弃, 抛 ``SourceError(TIMEOUT, detail="queue_timeout")``; 冷却中抛 ``SourceError(RATE_LIMITED, detail="cooldown")``.
        两种放弃 ``call`` 都一次也没执行. (fork) ``check`` 在轮到自己、还没开始等间隔时调用, 抛异常就不再等."""
        self._check_cooldown()
        if (
            slot_paced
        ):  # (fork) 只规定相邻两次的发出时刻至少隔 interval, 请求可以重叠, 同时在途最多 ``max_in_flight`` 个
            return await self._run_slotted(interval, call, queue_limit, max_in_flight, check)
        await self._acquire(queue_limit)
        try:
            self._check_cooldown()  # 排队期间别人撞上了限速
            if check is not None:  # (fork)
                check()
            wait = self._last + interval - time.monotonic()
            if wait > 0:
                with queue_wait():  # (fork) 等间隔也算排队
                    await _sleep(wait)
            try:
                result = await call()
            finally:
                self._last = time.monotonic()
            clock = current_queue_clock()
            if clock is not None:
                clock.abort = None
            return result
        finally:
            self._lock.release()

    async def _run_slotted[T](
        self,
        interval: float,
        call: Callable[[], Awaitable[T]],
        queue_limit: float | None,
        max_in_flight: int,
        check: Callable[[], None] | None = None,
    ) -> T:
        """(fork) 发出时刻间隔模式: 先占一个在途名额 (最多 ``max_in_flight`` 个同时在途), 再在锁里领下一个发出时刻
        (与上一个发出时刻至少隔 ``interval`` 秒), 锁外等到那个时刻才发; 响应回来不影响后面的发出时刻. 等名额、等发出时刻都记进排队."""
        if self._in_flight is None or self._in_flight[0] != max_in_flight:
            # 上限变了: 新来的请求用新名额, 之前的用完旧名额为止
            self._in_flight = (max_in_flight, PrioritySemaphore(max_in_flight))
        seats = self._in_flight[1]
        clock = current_queue_clock()
        if clock is not None:
            clock.begin()
        try:
            with net_waiting():  # (fork) 任务层让位: 等在途名额也是排队
                async with asyncio.timeout(queue_limit):
                    await seats.acquire(high=self._high())
        except TimeoutError:
            if clock is not None:
                clock.abort = "queue_timeout"
            raise SourceError(FailureReason.TIMEOUT, detail="queue_timeout") from None
        finally:
            if clock is not None:
                clock.end()
        try:
            await self._acquire(queue_limit)
            try:
                self._check_cooldown()
                if check is not None:  # 不占发出时刻
                    check()
                now = time.monotonic()
                slot = max(now, self._next_slot)
                self._next_slot = slot + interval
            finally:
                self._lock.release()
            if slot > now:
                with queue_wait():
                    await _sleep(slot - now)
            result = await call()
            clock = current_queue_clock()
            if clock is not None:
                clock.abort = None
            return result
        finally:
            seats.release()

    async def _acquire(self, limit: float | None) -> None:
        clock = current_queue_clock()
        if clock is not None:
            clock.begin()
        try:
            with net_waiting():  # (fork) 任务层让位: 等门也是排队
                async with asyncio.timeout(limit):
                    await self._lock.acquire(high=self._high())
        except TimeoutError:
            if clock is not None:
                clock.abort = "queue_timeout"
            raise SourceError(FailureReason.TIMEOUT, detail="queue_timeout") from None
        finally:
            if clock is not None:
                clock.end()


_GATES: WeakKeyDictionary[Any, ArchiveGate] = WeakKeyDictionary()


def gate_scope(client: HttpClient) -> Any:
    """(fork) 门按它共用: 会话级对象 (跨设置重建不变); 没给的是 ``WebClient`` 自己."""
    web = client.web_client
    return getattr(web, "gate_scope", web)


def _gate_for(client: HttpClient) -> ArchiveGate:
    """同一进程的所有存档来源共用一个门 (见 ``gate_scope``)."""
    key = gate_scope(client)
    gate = _GATES.get(key)
    if gate is None:
        gate = _GATES[key] = ArchiveGate()
    return gate


def rate_limit_wait(retry_after: float | None) -> float:
    """429 后在门内等的秒数: 取 ``Retry-After``, 没有就 ``RATE_LIMIT_DEFAULT_WAIT``, 封顶 ``RATE_LIMIT_MAX_WAIT``."""
    wait = (
        live("network.archive_429_wait_seconds", RATE_LIMIT_DEFAULT_WAIT)
        if retry_after is None or retry_after <= 0
        else retry_after
    )
    return min(wait, live("network.archive_429_wait_max_seconds", RATE_LIMIT_MAX_WAIT))


async def _gated[T](client: HttpClient, request: Callable[[], Awaitable[T]], *, url: str) -> T:
    """在存档门里发请求. 429 不交给 ``WebClient`` 的通用重试: 持门按 ``Retry-After`` 等待后重试一次 (别的存档请求不能插队),
    仍 429 就按 ``rate_limited`` 失败. 其余错误 (含 5xx 的通用重试) 不受影响, 只对存档请求生效.

    熔断: ``Retry-After`` 超过 ``RATE_LIMIT_MAX_WAIT`` (等不起) 或重试后仍 429 时, 给门记冷却 (取 ``Retry-After``, 没有就
    ``COOLDOWN_DEFAULT``, 封顶 ``COOLDOWN_MAX``); 冷却期内排队中的和新来的存档请求都直接以 ``rate_limited`` (``cooldown``) 失败, 不再发出.

    ``url`` 是这次请求的网址: 代理池给它的主机配了不止一个出口时 (``archive_pool.pooled_plan``) 改走多出口门, 否则是上面的旧门."""
    if getattr(client.web_client, "offline_replay", False) is True:  # (fork) 重新解析只读存着的网页, 不排队
        return await request()
    pooled = pooled_plan(client, url)  # (fork) 多出口
    gate = _gate_for(client)

    async def attempt() -> T:
        try:
            return await request()
        except RequestError as exc:
            if exc.http_status != 429:
                raise
            retry_after = exc.failure.retry_after if exc.failure else None
            if retry_after is not None and retry_after > live(
                "network.archive_429_wait_max_seconds", RATE_LIMIT_MAX_WAIT
            ):
                gate.cool_down(min(retry_after, live("network.archive_cooldown_max_seconds", COOLDOWN_MAX)))
                raise
            await _sleep(rate_limit_wait(retry_after))
            try:
                return await request()
            except RequestError as again:
                if again.http_status == 429:
                    second = again.failure.retry_after if again.failure else None
                    gate.cool_down(
                        min(
                            second
                            if second is not None
                            else live("network.archive_cooldown_seconds", COOLDOWN_DEFAULT),
                            live("network.archive_cooldown_max_seconds", COOLDOWN_MAX),
                        )
                    )
                raise

    limit = live("network.archive_queue_limit_seconds", GATE_QUEUE_LIMIT)
    clock = current_queue_clock()
    if clock is not None:
        limit = min(limit, max(0.0, live("network.archive_queue_total_seconds", QUEUE_TOTAL_LIMIT) - clock.waited()))
    if pooled is not None:  # (fork) 多出口: 每个 (出口组, 主机) 一道子门, 429 立刻换出口, 不持门干等
        router, plan, host = pooled
        pool = router.health.extra("archive_gates", ArchiveGatePool)
        return await pool.run(
            router,
            plan,
            host,
            request,
            interval=live("network.archive_min_interval_seconds", ARCHIVE_MIN_INTERVAL),
            queue_limit=limit,
            sleep=_sleep,
        )
    return await gate.run(
        live("network.archive_min_interval_seconds", ARCHIVE_MIN_INTERVAL), attempt, queue_limit=limit
    )


def recovery_wait(client: HttpClient, url: str) -> float:
    """(fork) 存档请求被限速挡下后, 最早还要等几秒才有出口 / 门可用 (0 = 现在就有): 多出口取各出口冷却里最短的, 单门取门的冷却余量.

    存档剧照兜底 (``media/archive_still``) 据此决定是等一等再继续, 还是等不起就停.
    """
    pooled = pooled_plan(client, url)
    if pooled is not None:
        router, plan, host = pooled
        return min(router.health.available_in(spec, host) for spec in plan.exits)
    return _gate_for(client).cooldown_remaining()


_FAIL_FAST_429 = frozenset({429})


async def find_snapshot(client: HttpClient, url: str) -> Snapshot | None:
    """该精确网址是否有 HTTP 200 的快照; 有则给出最近一份. 查询失败按请求错误冒泡, 没有快照返回 ``None``."""
    query = f"{AVAILABLE_ENDPOINT}?{urlencode({'url': url})}"
    data = await _gated(client, lambda: client.get_json(query, fail_fast_statuses=_FAIL_FAST_429), url=query)
    closest = (data.get("archived_snapshots") or {}).get("closest") if isinstance(data, dict) else None
    if not isinstance(closest, dict) or not closest.get("available"):
        return None
    if str(closest.get("status")) != "200":
        return None
    timestamp = str(closest.get("timestamp") or "")
    if not _TIMESTAMP.fullmatch(timestamp):
        return None
    return Snapshot(original_url=url, timestamp=timestamp)


def parse_cdx(text: str, *, min_length: int = CDX_MIN_LENGTH) -> list[Snapshot]:
    """CDX 文本 (每行 ``timestamp statuscode length``) → HTTP 200 且长度不小于 ``min_length`` 的快照时间戳, 新的在前.

    302 / 301 与长度小的 (年龄确认页、软 404) 都不要: 它们是「没有内容」, 不是失败. 行格式不对的行跳过."""
    found: list[tuple[str, int]] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 3 or not _TIMESTAMP.fullmatch(parts[0]) or parts[1] != "200":
            continue
        try:
            length = int(parts[2])
        except ValueError:
            continue
        if length >= min_length:
            found.append((parts[0], length))
    return [Snapshot(original_url="", timestamp=ts) for ts, _ in sorted(found, reverse=True)]


def _require_cdx(text: str, query: str) -> None:
    """(fork) CDX 应答 200 但不是清单 (维护页、服务端异常文本): 按暂时取不到处理, 不能当成「没有快照」. 空正文与 ``[]`` 是没有."""
    body = text.strip()
    if body in ("", "[]") or any(_TIMESTAMP.fullmatch(line.split()[0]) for line in body.splitlines() if line.strip()):
        return
    raise SourceError(FailureReason.SERVER_ERROR, detail=f"CDX 应答不是快照清单: {query}")


async def find_snapshots_cdx(client: HttpClient, url: str, *, min_length: int = CDX_MIN_LENGTH) -> list[Snapshot]:
    """按 CDX 接口列出该精确网址里 HTTP 200 且长度够大的快照 (新的在前; 没有为空). 可用性接口只给「最近一份」,
    最近一份常是年龄确认页 / 302, 所以要看全表. 查询失败按请求错误冒泡."""
    query = f"{CDX_ENDPOINT}?{urlencode({'url': url, 'fl': 'timestamp,statuscode,length', 'filter': 'statuscode:200'})}"
    raw = await _gated(client, lambda: client.get_bytes(query, fail_fast_statuses=_FAIL_FAST_429), url=query)
    text = raw.decode("utf-8", errors="replace")
    _require_cdx(text, query)
    return [Snapshot(original_url=url, timestamp=s.timestamp) for s in parse_cdx(text, min_length=min_length)]


async def find_snapshots_cdx_prefix(client: HttpClient, prefix: str, accept: Callable[[str], bool]) -> list[Snapshot]:
    """(fork) 按网址前缀列出 HTTP 200 的快照 (新的在前; 没有为空), ``original_url`` 是各条自己的原网址, ``accept`` 判断要不要.
    同一页面在存档里有多种写法 (协议 / 端口 / ``index.html``) 时用它. 不按长度筛, 查询失败按请求错误冒泡."""
    params = {
        "url": prefix,
        "matchType": "prefix",
        "fl": "timestamp,statuscode,length,original",
        "filter": "statuscode:200",
    }
    query = f"{CDX_ENDPOINT}?{urlencode(params)}"
    raw = await _gated(client, lambda: client.get_bytes(query, fail_fast_statuses=_FAIL_FAST_429), url=query)
    text = raw.decode("utf-8", errors="replace")
    _require_cdx(text, query)
    found: list[Snapshot] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 4 or not _TIMESTAMP.fullmatch(parts[0]) or parts[1] != "200" or not accept(parts[3]):
            continue
        found.append(Snapshot(original_url=parts[3], timestamp=parts[0]))
    return sorted(found, key=lambda s: s.timestamp, reverse=True)


async def fetch_snapshot_html(client: HttpClient, snapshot: Snapshot) -> str:
    """取快照原始页并按页面声明的编码解码."""
    raw = await _gated(
        client, lambda: client.get_bytes(snapshot.raw_url, fail_fast_statuses=_FAIL_FAST_429), url=snapshot.raw_url
    )
    if not raw:
        raise SourceError(FailureReason.EMPTY_RESPONSE, detail=snapshot.raw_url)
    # 二进制通道取回的网页存档: 它就是详情页, 显式交给当前详情阶段的截取器 (``get_bytes`` 本身不截)
    capture_response(method="GET", url=snapshot.raw_url, http_status=200, content_type="text/html", body=raw)
    return decode_html(raw)


def decode_html(raw: bytes) -> str:
    """按 BOM 与前 4 KB 里的 ``charset`` 声明解码; 声明缺失或与字节对不上时依次试 UTF-8 / EUC-JP / CP932.

    DMM 旧页可能是 EUC-JP, 声明也未必可信, 所以任何一档都按严格模式解, 对不上才换下一档, 全部失败才替换乱码.
    """
    if raw.startswith(codecs.BOM_UTF8):
        return raw[len(codecs.BOM_UTF8) :].decode("utf-8", errors="replace")
    candidates: list[str] = []
    match = _META_CHARSET.search(raw[:4096])
    if match is not None:
        declared = match.group(1).decode("ascii", errors="ignore")
        with contextlib.suppress(LookupError):
            candidates.append(codecs.lookup(declared).name)
    candidates.extend(name for name in _FALLBACK_ENCODINGS if name not in candidates)
    for name in candidates:
        try:
            return raw.decode(name)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")
