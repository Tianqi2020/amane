"""curl_cffi TLS 指纹模拟 + 限速 + 重试; 爬虫 / 图片 / Emby 等对外 HTTP 统一经此模块.

指纹按 host 选用, 被站点拦下时轮换; 契约见 ``WebClient.request``.
"""

import asyncio
import itertools
import json
import random
import re
import time
from contextlib import AbstractAsyncContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NamedTuple, cast
from urllib.parse import urljoin
from urllib.request import getproxies_environment
from uuid import uuid4

import aiofiles
import httpx2 as httpx
import structlog
from curl_cffi import CurlError, CurlHttpVersion
from curl_cffi.const import CurlECode
from curl_cffi.requests import AsyncSession, BrowserTypeLiteral, Response

from .. import (
    failures,  # (fork)
    task_issues,  # (fork)
)
from ..concurrency.net_activity import current_activity, net_waiting  # (fork) 任务层让位
from ..concurrency.priority import PrioritySemaphore  # (fork) 限速门前按任务优先级排队
from ..secret_scrub import redact_url
from ..utils.replace import write_via_unique_tmp  # (fork)
from .egress import EgressPolicy, ensure_http_scheme
from .errors import FailureKind, FailureReason, RequestError, RequestFailure, SourceError, classify_block
from .exit_errors import ExitsUnavailable, curl_failure_message  # (fork) 代理池
from .host_exclusive import HostExclusive  # (fork) 独占段
from .proxied_egress import ensure_allowed as ensure_site_egress  # (fork) 经代理的站点域名不按本机解析判内网
from .proxied_egress import resolves_remotely  # (fork)
from .rate_headers import RateHeaderTracker, parse_retry_after
from .recording import emit_response, get_bound_http_recorder, note_exit, skip_body_recording  # (fork) note_exit
from .remote_json import response_json  # (fork) 远程 JSON 不经 orjson
from .site_session import ACCOUNT_SUSPENDED_DETAIL, last_send_seq, response_set_cookies

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Generator, Iterable, Mapping
    from pathlib import Path

    from curl_cffi.requests.session import HttpMethod

    from ..config import SiteConfig
    from .bucket_stats import BucketStats
    from .clearance_gate import ClearanceGate, DirectAccess  # (fork)
    from .limiter_book import LimiterBook
    from .proxy_pool import ExitLease, ExitRouter
    from .site_session import SessionStore

logger = structlog.get_logger()


_IMPERSONATE_OPTIONS: tuple[BrowserTypeLiteral, ...] = (
    "chrome123",
    "chrome124",
    "chrome131",
    "chrome136",
    "firefox133",
    "firefox135",
    "safari184",  # (fork) 实测能过 minnano-av 的指纹 (chrome124 / firefox135 被它质询)
    "safari17_0",
    "edge101",
)
"""进程内可用的指纹; 轮换按此顺序取下一个."""

# (fork)
_SENT_VIA_PROXY: ContextVar[bool] = ContextVar("sent_via_proxy", default=False)  # (fork) 最近一次发出是否经代理
_PAID_PERMIT: ContextVar[list[bool] | None] = ContextVar("amane_paid_permit", default=None)
_RENDER_EXIT: ContextVar[tuple[str | None] | None] = ContextVar("amane_render_exit", default=None)  # (fork, Q485)


@contextmanager
def render_exit(proxy: str | None) -> Generator[None]:
    """(fork, Q485) 块内经 ``WebClient.acquire`` 取许可的请求 (浏览器 / solver / 小窗) 实际经 ``proxy`` 发出 (``None`` = 直连)."""
    token = _RENDER_EXIT.set((proxy,))
    try:
        yield
    finally:
        _RENDER_EXIT.reset(token)


def current_render_exit() -> tuple[str | None] | None:
    """(fork, Q485) 当前 ``render_exit`` 块记的出口 (一元组, 内层 ``None`` = 直连); 不在块内为 ``None``."""
    return _RENDER_EXIT.get()


_RETRYABLE_STATUS_CODES = frozenset({408, 429, 503, 504})


# (fork)
_DOWNLOAD_HTTP_VERSION = CurlHttpVersion.V1_1
"""``download`` 在 Firefox 指纹下改走的协议版本 (Chrome 指纹照旧按指纹协商 HTTP/2, 不受影响).

Firefox 的 HTTP/2 每流初始窗口只有 128KB (Chrome 约 6MB), 经日本代理往返 0.3–1 秒时单流只有 0.1–0.4 MB/s:
同一 URL 交替对比, firefox133/135 走 HTTP/2 拉 DMM 预告片 0.1–0.4 MB/s, 走 HTTP/1.1 或 Chrome 走 HTTP/2 为 1.6–4.5 MB/s
(2026-12-09 实测; 40 部新刮削 600s → 330s). 代价: 这条连接的 TLS 只声明 http/1.1 (ALPN, JA4 随之变化), 空闲连接在
WebClient 把这些下载放进单独的连接池 (``_h1_session``), 同 host 的页面请求不会复用这些 1.1 连接 (同一个池时实测
javbus 下载后的页面请求就变成了 1.1). 14 个图床实测两种协议的应答一致."""

_HTTP_VERSION_NAMES = {1: "1.0", 2: "1.1", 3: "2", 30: "3"}
"""CURLINFO_HTTP_VERSION 的取值 → 可读版本号, 记进下载日志."""

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def _rewrites_to_get(status: int, method: str) -> bool:
    """重定向是否把方法改成 GET. 301/302 只改 POST, 303 除 GET / HEAD 外都改 (与 curl 的跟随语义一致)."""
    if status == 303:
        return method not in ("GET", "HEAD")
    return status in (301, 302) and method == "POST"


_LOG_DOWNLOAD_BYTES = 5 * 1024**2
"""超过此大小的下载完成时记一条 info (主机 / 字节 / 耗时 / 续传次数); 图片不记."""

_REPLACE_ATTEMPTS = 3

FAILURE_SIZE_CAP = "size_cap"
"""``download(failure_out=...)`` 的取值: 正文超过 ``max_bytes``."""
FAILURE_PERMANENT = "permanent"
"""``download(failure_out=...)`` 的取值: 重试也不会好的请求错误 (TLS 校验失败、重定向超限、出站策略拒绝)."""
FAILURE_LOCAL_WRITE = "local_write"
"""(fork) 本机写盘没写成."""
FAILURE_LENGTH = "length"
"""(fork) 应答到了, 但长度与声明的对不上."""
_MAX_RESUMES = 3
"""单次下载断流后用 ``Range`` 续传的次数上限; 超过即失败, 不无限重连."""

_HEAD_OK_STATUSES = frozenset(range(400, 600))
"""HEAD 探测对任何应答码都不当失败: 状态码本身就是要判的信息."""

_DOWNLOAD_NOT_FOUND_STATUSES = frozenset({404, 410})  # (fork) 下载失败日志里按「预期结果」降级的状态码 (Q220)

_HEAD_405_LIMIT = 3
"""(fork) 同一主机连续这么多次 HEAD 都回 405 (期间没有成功) 才记下「不支持 HEAD」(Q221). awsimgsrc 只有约 70% 回 405, 一次不能定论."""
_HEAD_SKIP_SECONDS = 6 * 3600.0
"""(fork) 记下后这么久内不再对该主机发 HEAD (交回 ``skipped`` 的 405 结果); 过期后重新探测."""

_CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", re.IGNORECASE)


@dataclass(frozen=True)
class RemoteInfo:
    """远端应答头里能用来判断「内容有没有变」的几项. 缺失的项为 ``None``.

    ``status`` / ``content_type`` 供 HEAD 核对判「已下架」(404 / 410, 或 S3 风格主机的 403 xml); 状态码 >= 400 时长度不可信, 记为 ``None``."""

    length: int | None = None
    etag: str | None = None
    last_modified: str | None = None
    final_url: str | None = None
    status: int | None = None
    content_type: str | None = None
    skipped: bool = False
    """(fork) 没有真的发 HEAD: 该主机近期连续回 405, 进程内暂不再探测 (Q221); ``status`` 记 405, 调用方按「无法核对」处理."""


# (fork) 来源取舍读图片尺寸用: ``peek_bytes`` 与它的结果类型 (见 ``media/cover_ratio.py``)
@dataclass(frozen=True)
class PeekResult:
    """``WebClient.peek_bytes`` 的结果. ``status`` 为 ``None``: 没拿到应答 (连接 / 超时 / 出站被拒 / 读流中断), 属网络问题;
    ``data`` 为 ``None`` 且有状态码: 上游回了错误码或不可用的编码. ``final_url`` 是重定向终址."""

    data: bytes | None
    status: int | None
    final_url: str | None
    error: str | None = None


def remote_info(resp: Response, fallback_url: str, *, head: bool = False) -> RemoteInfo:
    """取应答的 ``Content-Length`` / ``ETag`` / ``Last-Modified`` 与重定向终址 (下载与 HEAD 探测共用同一口径).

    带真实编码 (``Content-Encoding`` 非 ``identity``) 的应答长度是压缩后的, 与落盘字节不可比, 记为 ``None``;
    ``identity`` 等于没编码. ``head=True`` 时 ``Content-Length: 0`` 当未知 (有的上游对 HEAD 回 0); 状态码 >= 400 的长度是错误页的.
    """
    length: int | None = None
    encoding = (resp.headers.get("Content-Encoding") or "").strip().lower()
    status = resp.status_code
    if encoding in ("", "identity") and not (isinstance(status, int) and status >= 400):
        try:
            length = int(resp.headers.get("Content-Length") or "")
        except ValueError:
            length = None
        if head and length == 0:
            length = None
    return RemoteInfo(
        length=length,
        etag=(resp.headers.get("ETag") or "").strip() or None,
        last_modified=(resp.headers.get("Last-Modified") or "").strip() or None,
        final_url=str(resp.url) if resp.url else fallback_url,
        status=status if isinstance(status, int) else None,
        content_type=(resp.headers.get("Content-Type") or "").strip().lower() or None,
    )


class _StreamResult(NamedTuple):
    written: int
    resumes: int
    http_version: int | None = None
    """最后一次应答实际用的协议 (CURLINFO_HTTP_VERSION 取值), 记进日志, 便于核对下载是否走了 HTTP/1.1."""


async def _replace_with_retry(src: Path, dst: Path) -> None:
    """改名到目标. Windows 上目标被杀软 / 索引器短暂占用会抛 ``PermissionError``, 重试几次."""
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            src.replace(dst)
            return
        except PermissionError:
            if attempt == _REPLACE_ATTEMPTS - 1:
                raise
            await asyncio.sleep(0.2)


def _validator(resp: Response) -> str | None:
    """``If-Range`` 用的校验值: 优先强 ETag, 否则 Last-Modified; 弱 ETag 不能用于 ``If-Range``."""
    etag = (resp.headers.get("ETag") or "").strip()
    if etag and not etag.startswith("W/"):
        return etag
    return (resp.headers.get("Last-Modified") or "").strip() or None


def _content_range(resp: Response) -> tuple[int | None, int | None]:
    """206 应答的 ``Content-Range`` 起点与总长; 缺失或无法解析的项为 ``None``."""
    m = _CONTENT_RANGE_RE.fullmatch((resp.headers.get("Content-Range") or "").strip())
    if m is None:
        return None, None
    return int(m.group(1)), (int(m.group(3)) if m.group(3) != "*" else None)


def _expected_size(resp: Response, offset: int) -> int | None:
    """完整文件应有的字节数; 无法确定时为 ``None``, 此时不做长度校验.

    带 ``Content-Encoding`` 的应答由 curl 解码, ``Content-Length`` 是压缩后的长度, 不能拿来对比落盘字节.
    """
    if resp.status_code == 206:
        total = _content_range(resp)[1]
        if total is not None:
            return total
    elif resp.headers.get("Content-Encoding"):
        return None
    try:
        length = int(resp.headers.get("Content-Length") or "")
    except ValueError:
        return None
    return offset + length if resp.status_code == 206 else length


_IMPERSONATE_REJECTED_STATUSES = frozenset({403, 406})
"""判定「站点拦下此指纹」的状态码: 站点按 TLS 指纹放行时给出的典型响应;
404 表示资源不存在, 换指纹无意义."""

_CHALLENGE_STATUSES = frozenset({403, 429, 503})
"""Cloudflare 质询可能使用的状态码 (managed challenge 多为 403, 限速质询为 429 / 503)."""


def _is_missing_image(host: str | None, url: str, status: int, challenged: bool) -> bool:
    """(fork) 见 ``proxy_pool.missing_image``."""
    from .proxy_pool import missing_image  # noqa: PLC0415  # 成环: net.proxy_pool 依赖回本模块

    return missing_image(host, url, status, challenged)


def _is_cloudflare_challenge(resp: Response) -> bool:
    """应答是 Cloudflare 质询页: ``cf-mitigated: challenge`` 头, 或质询状态码加质询页正文特征.

    质询只有执行 JS 才能越过, 换指纹与重试都无用, 调用方应直接交给浏览器 / solver.
    """
    if resp.status_code not in _CHALLENGE_STATUSES:
        return False
    if (resp.headers.get("cf-mitigated") or "").strip().lower() == "challenge":
        return True
    body = _failure_body(resp)
    return bool(body) and classify_block(body.decode("utf-8", errors="replace")) is FailureReason.CLOUDFLARE_CHALLENGE


_MAX_IMPERSONATE_ROTATIONS = 3
"""单次请求最多轮换的指纹数. 与重试预算分开计, 因此被拦时单次调用最多发出 4 次请求."""


class _FingerprintPicker:
    """按 host 选 TLS 指纹: 换过的指纹对该 host 保持, 后续请求不再试探原指纹.

    host 比来源更精确 (同一来源的 HTML 与图片可能落在不同 host), 比 URL 更稳定 (图片 URL 各不相同).

    (fork) 记住每个 host 上成功过的指纹 (``ok``) 与被拒的指纹 (带时间, ``REJECT_TTL`` 后失效), 给了 ``state_path`` 就落盘, 重启 / 热重载后沿用:
    进程默认指纹是随机挑的, 挑到被站点质询的 (minnano-av 对 chrome124 / firefox135 返回 403 + ``cf-mitigated: challenge``)
    就要靠运气; 有了记录, 默认指纹也优先用该 host 上次成功的.
    """

    # (fork)
    REJECT_TTL = 7 * 86400.0

    def __init__(
        self,
        options: tuple[BrowserTypeLiteral, ...],
        state_path: Path | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._options = options
        self._default: BrowserTypeLiteral = random.choice(options)
        self._chosen: dict[str, BrowserTypeLiteral] = {}
        # (fork)
        self._rejected: dict[str, dict[BrowserTypeLiteral, float]] = {}
        self._ok: dict[str, BrowserTypeLiteral] = {}
        self._path = state_path
        self._clock = clock
        self._load()

    @property
    def default(self) -> BrowserTypeLiteral:
        return self._default

    def select(self, host: str) -> BrowserTypeLiteral:
        # (fork)
        chosen = self._chosen.get(host)
        if chosen is not None:
            return chosen
        ok = self._ok.get(host)
        if ok is not None and ok not in self._live_rejected(host):
            return ok
        for option in (self._default, *self._options):  # 默认指纹被该 host 拒过: 换一个没被拒的
            if option not in self._live_rejected(host):
                return option
        return self._default

    def _live_rejected(self, host: str) -> set[BrowserTypeLiteral]:
        now = self._clock()
        return {fp for fp, at in self._rejected.get(host, {}).items() if now - at < self.REJECT_TTL}

    def has_next(self, host: str) -> bool:
        """该 host 还有没被拒过的指纹可换."""
        current = self.select(host)
        return any(o != current and o not in self._live_rejected(host) for o in self._options)

    def rotate(self, host: str) -> BrowserTypeLiteral | None:
        """把该 host 当前用的指纹记为拒绝项, 返回下一个未试过的; 全部试过返回 None."""
        # (fork)
        self._rejected.setdefault(host, {})[self.select(host)] = self._clock()
        if self._ok.get(host) == self.select(host):
            del self._ok[host]
        rejected = self._live_rejected(host)
        for option in self._options:
            if option not in rejected:
                self._chosen[host] = option
                # (fork)
                self._save()
                return option
        # (fork)
        self._save()
        return None

    def succeeded(self, host: str, fingerprint: BrowserTypeLiteral) -> None:
        """该 host 用这个指纹拿到了正常应答: 记下 (变了才落盘)."""
        if self._ok.get(host) != fingerprint:
            self._ok[host] = fingerprint
            self._save()

    def _load(self) -> None:
        if self._path is None:
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            return
        now = self._clock()
        valid = set(self._options)
        for host, row in data.items() if isinstance(data, dict) else ():
            if not isinstance(row, dict):
                continue
            ok = row.get("ok")
            if ok in valid:
                self._ok[host] = ok
            rejected = {
                fp: float(at)
                for fp, at in (row.get("rejected") or {}).items()
                if fp in valid and isinstance(at, int | float) and now - at < self.REJECT_TTL
            }
            if rejected:
                self._rejected[host] = rejected  # type: ignore[assignment]  # 键是从 valid 里筛出的指纹名, 类型检查看不出

    def _save(self) -> None:
        if self._path is None:
            return
        hosts = set(self._ok) | set(self._rejected)
        data = {h: {"ok": self._ok.get(h), "rejected": dict(self._rejected.get(h, {}))} for h in sorted(hosts)}
        try:
            write_via_unique_tmp(self._path, json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8"))  # (fork)
        except OSError:
            logger.warning("fingerprint state not saved", path=str(self._path))


class SpacedLimiter:
    """带随机抖动的严格平滑限流: 相邻两次请求开始的间隔 = ``1 / rate`` + ``[0, jitter]`` 内的均匀随机数 (拟人节奏), 无突发.

    随机源、时钟与睡眠都可注入 (测试用). 持锁等待, 所以多个等待者按任务优先级、同级按到达顺序放行.
    """

    def __init__(
        self,
        rate: float,
        jitter: float,
        *,
        rng: random.Random | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.base_interval = 1 / rate
        self.jitter = jitter
        self._rng = rng or random.Random()
        self._clock = clock
        self._sleep = sleep
        self._next = float("-inf")
        self._lock = PrioritySemaphore(1)  # (fork) 按任务优先级放行 (同级先来后到, 与 asyncio.Lock 一致)

    @property
    def time_period(self) -> float:
        """不算抖动的间隔 (与 ``AsyncLimiter.time_period`` 同名)."""
        return self.base_interval

    def configure(self, rate: float, jitter: float) -> None:
        """(fork) 就地改间隔 (设置重建时, 见 ``limiter_book.py``); 已经排好的下一次发出时刻不变."""
        self.base_interval = 1 / rate
        self.jitter = jitter

    def ready_in(self) -> float:
        """(fork) 现在来排队的话大约多少秒后放行 (不算抖动)."""
        return max(0.0, self._next - self._clock()) + self._lock.waiting * self.base_interval

    async def acquire(self) -> None:
        async with self._lock:
            wait = self._next - self._clock()
            if wait > 0:
                await self._sleep(wait)
            now = max(self._clock(), self._next)
            self._next = now + self.base_interval + self._rng.uniform(0, self.jitter)


class HostPace(NamedTuple):
    """一个主机的限速取值; ``rate`` / ``concurrency`` 为 ``None`` 表示没有站点设过."""

    rate: float | None = None
    jitter: float = 0.0
    concurrency: int | None = None

    def merged(self, rate: float | None, jitter: float, concurrency: int | None) -> HostPace:
        """(fork) 几个站共用一个主机时的唯一取值规则 (整站限速器与出口池都用它), 与站点遍历顺序无关:
        速率取设过的里最慢的, 抖动跟最慢的那个站 (同速取大), 并发取设过的最小正数 (0 = 不限, 同留空)."""
        paces = [(r, j) for r, j in ((self.rate, self.jitter), (rate, jitter)) if r is not None]
        slowest, spread = min(paces, key=lambda p: (p[0], -p[1])) if paces else (None, max(self.jitter, jitter))
        seats = [c for c in (self.concurrency, concurrency) if c]
        return HostPace(slowest, spread, min(seats, default=None))


class RateLimiters:
    """严格平滑限流, 完全无突发 (``SpacedLimiter``). (fork) ``book``: 会话级的限速桶, 给了就跨设置重建共用 (见 ``limiter_book.py``)."""

    _BUILTIN_HOSTS = frozenset({"127.0.0.1", "localhost"})
    _LOCALHOST_RATE = 300.0

    # (fork)
    def __init__(self, default_rate: float = 5, *, rng: random.Random | None = None, book: LimiterBook | None = None):
        self._default_rate = default_rate
        self._rng = rng
        self._book = book
        self._generation = book.next_generation() if book is not None else 0
        self._max_concurrency: dict[str, int] = {}
        self.network_rates: Mapping[str, float] = {}  # (fork) 设置里按主机指定的限速 (network.rate_limits)
        self._semaphores: dict[str, PrioritySemaphore] = {}  # (fork) 按任务优先级放行
        self._limiters: dict[str, SpacedLimiter] = {
            "127.0.0.1": _make_limiter(self._LOCALHOST_RATE),
            "localhost": _make_limiter(self._LOCALHOST_RATE),
        }

    # (fork)
    def _new(self, host: str, rate: float, jitter: float = 0) -> SpacedLimiter:
        if self._book is not None:
            return self._book.limiter((host, ""), rate, jitter, generation=self._generation, rng=self._rng)
        return _make_limiter(rate, jitter, rng=self._rng)

    @classmethod
    def from_config(
        cls,
        network_rate_limits: Mapping[str, float],
        site_configs: Mapping[str, SiteConfig],
        site_urls: Mapping[str, list[str]],
        *,
        source_rates: Mapping[str, float | None] | None = None,
        default_rate: float = 5,
        # (fork)
        rng: random.Random | None = None,
        book: LimiterBook | None = None,
    ) -> RateLimiters:
        # (fork)
        """优先级: 全局 network.rate_limits > site_config.rate_limit > 默认. 站点设置的 ``jitter_seconds`` 给该站的间隔加随机抖动."""
        instance = cls(default_rate=default_rate, rng=rng, book=book)

        # site_config.rate_limit (低优先级)
        paces: dict[str, HostPace] = {}
        for site_name, cfg in site_configs.items():
            # (fork)
            if cfg.rate_limit is None and cfg.max_concurrency is None:
                continue
            base_urls = list(site_urls.get(str(site_name), []))
            if cfg.base_url:
                base_urls.append(cfg.base_url)
            for url in base_urls:
                host = httpx.URL(url).host
                if host:
                    # (fork)
                    pace = paces.get(host, HostPace())
                    paces[host] = pace.merged(cfg.rate_limit, cfg.jitter_seconds, cfg.max_concurrency)
        for host, pace in paces.items():
            if pace.rate is not None:
                instance._limiters[host] = instance._new(host, pace.rate, pace.jitter)
            if pace.concurrency:
                instance.set_max_concurrency(host, pace.concurrency)

        # Plugin descriptors can provide a source-level default without being
        # forced into the core SiteConfig model.
        for source_name, rate in (source_rates or {}).items():
            if rate is None:
                continue
            for url in site_urls.get(str(source_name), []):
                host = httpx.URL(url).host
                if host and host not in instance._limiters:
                    # (fork)
                    instance._limiters[host] = instance._new(host, rate)

        # network.rate_limits (高优先级, 覆盖上一层)
        instance.network_rates = dict(network_rate_limits)
        for host, rate in network_rate_limits.items():
            # (fork)
            instance._limiters[host] = instance._new(host, rate)

        configured = len(instance._limiters) - len(cls._BUILTIN_HOSTS)
        if configured:
            logger.info("rate_limiters.created", configured_hosts=configured)

        return instance

    # (fork)
    def get(self, host: str, *, rate: float | None = None) -> SpacedLimiter:
        if host not in self._limiters:
            # (fork)
            self._limiters[host] = self._new(host, rate or self._default_rate)
        return self._limiters[host]

    def set_rate(self, host: str, rate: float) -> None:
        # (fork)
        self._limiters[host] = self._new(host, rate)

    def set_max_concurrency(self, host: str, limit: int) -> None:
        """该主机同时在途的请求上限 (``SiteConfig.max_concurrency``); 与限速独立: 限速管开始的间隔, 这里管同时在途的个数."""
        self._max_concurrency[host] = limit
        self._semaphores[host] = (
            self._book.seats((host, ""), limit, generation=self._generation)
            if self._book is not None
            else PrioritySemaphore(limit)
        )

    # (fork)
    def slot(self, host: str | None) -> AbstractAsyncContextManager[Any]:
        """占一个并发名额; 该主机没设上限时不占."""
        semaphore = self._semaphores.get(host) if host else None
        return semaphore if semaphore is not None else nullcontext()


def _make_limiter(rate: float, jitter: float = 0, *, rng: random.Random | None = None) -> SpacedLimiter:
    """(fork) 没有抖动的也用 ``SpacedLimiter``: 间隔与 ``AsyncLimiter(1, 1/rate)`` 相同, 但排队的按任务优先级放行."""
    return SpacedLimiter(rate, jitter, rng=rng)


def site_proxy_overrides(
    site_configs: Mapping[str, SiteConfig],
    site_urls: Mapping[str, list[str]],
    # (fork)
    asset_domains: Mapping[str, Iterable[str]] | None = None,
) -> dict[str, str | None]:
    # (fork)
    """按 host 汇总站点级代理: 值 ``None`` 表示该 host 直连 (站点关闭了代理).

    host 取自来源 profile 的 URL 与配置的 ``base_url``, 与 ``RateLimiters.from_config`` 是同一份集合;
    未出现在结果里的 host 使用全局 ``network.proxy``. 多个站点共享 host 时按遍历顺序最后一次写入生效.
    ``asset_domains`` 是各站的图床域 (``CrawlerProfile.asset_domains``), 以 ``.域名`` 为键写入, 匹配该域与全部子域. (fork)
    """
    overrides: dict[str, str | None] = {}
    # (fork)
    domains = asset_domains or {}
    for site, cfg in site_configs.items():
        if cfg.use_proxy and cfg.proxy is None:
            continue
        # (fork)
        value = cfg.proxy if cfg.use_proxy else None
        for url in (*site_urls.get(str(site), []), cfg.base_url):
            host = httpx.URL(url).host if url else None
            if host:
                # (fork)
                overrides[host] = value
        for domain in domains.get(str(site), ()):
            overrides[_DOMAIN_KEY_PREFIX + domain.strip(".").lower()] = value
    return overrides


# (fork)
_DOMAIN_KEY_PREFIX = "."
"""``site_proxy_overrides`` 结果里以它开头的键是整域匹配 (含子域), 其余是精确 host."""


def _domain_override(overrides: Mapping[str, str | None], host: str) -> tuple[bool, str | None]:
    """按 ``.域名`` 键找 host 所属图床域的站点代理: 由近到远逐级去掉最左一段, 命中第一个即返回."""
    labels = host.lower().split(".")
    for i in range(len(labels) - 1):
        key = _DOMAIN_KEY_PREFIX + ".".join(labels[i:])
        if key in overrides:
            return True, overrides[key]
    return False, None


def _failure_body(resp: Response | None) -> bytes | None:
    if resp is None:
        return None
    try:
        content = resp.content
    except Exception:
        return None
    return content[:_FAILURE_BODY_LIMIT]


# 失败响应正文保留上限 (防大响应驻留内存)
_FAILURE_BODY_LIMIT = 64 * 1024


def _with_same_origin_referer(
    host: str | None, headers: dict[str, str] | None, hosts: frozenset[str]
) -> dict[str, str] | None:
    """host 命中 ``hosts`` 且调用方未给出 Referer 时补同源 Referer; 已有则保持原值.

    站点按 Referer 前缀匹配, 结尾斜杠属于匹配条件, 不可省略. 不修改传入的字典.
    """
    if host is None or host not in hosts:
        return headers
    if headers is not None and any(k.lower() == "referer" for k in headers):
        return headers
    return {**(headers or {}), "Referer": f"https://{host}/"}


# (fork)
type CookieSource = Mapping[str, str] | Callable[[], Mapping[str, str] | None] | None
"""请求带的 cookie: 现成的映射, 或在占到并发名额、真正发出前才取值的函数 (取当时的会话值, 不用调用时就算好的旧值)."""


class _SkippedRequest(SourceError):
    """逐请求闸门不放行 (账号停用 / 请求预算): 请求没发出, 不重试."""


def _queue_clock() -> Any:
    """当前上下文里的排队时间钟 (第三段为每个站设置的), 没有就 ``None``; 延迟导入避免 net 与 crawlers 的包级循环."""
    from ..crawlers.queue_clock import current_queue_clock  # noqa: PLC0415  # 成环: crawlers 依赖回本模块

    return current_queue_clock()


_TLS_SETTING = "network.tls_insecure_hosts"
_CURLE_PEER_FAILED_VERIFICATION = CurlECode.PEER_FAILED_VERIFICATION
"""libcurl: 服务器证书或指纹校验失败 (自签、过期、主机名不符、链不全)."""


def _is_tls_verify_error(error: CurlError) -> bool:
    return error.code == _CURLE_PEER_FAILED_VERIFICATION


class WebClient:
    """出站 HTTP 通道. 代理按 host 解析 (站点级覆盖全局), 指纹按 host 选用, 被拦后换下一个."""

    def __init__(
        self,
        *,
        proxy: str | None = None,
        proxy_overrides: Mapping[str, str | None] | None = None,
        timeout: float = 30.0,
        max_retries: int = 2,
        max_clients: int = 50,
        limiters: RateLimiters,
        same_origin_referer_hosts: frozenset[str] = frozenset(),
        sessions: SessionStore | None = None,
        tls_insecure_hosts: Iterable[str] = (),
        exit_router: ExitRouter | None = None,  # (fork) 代理池: 见 ``net/proxy_pool.py``
        bucket_stats: BucketStats | None = None,  # (fork) 限速桶的排队数与发出数: 见 ``net/bucket_stats.py``
        rate_headers: RateHeaderTracker | None = None,  # (fork) 按站点响应头限速: 见 ``net/rate_headers.py``
        host_gate_actor_first: bool = True,  # (fork) 主机门里演员刮削的请求先于影片刮削: 见 ``crawlers/priority_lock.py``
        gate_scope: object | None = None,  # (fork) 主机门按它共用, 跨设置重建不变: 见 ``crawlers/host_gate.py``
        host_exclusive: HostExclusive | None = None,  # (fork) 会话级的独占段, 跨设置重建共用
        challenge_rotations: int = 8,  # (fork) 收到 Cloudflare 质询时, 转交浏览器 / solver 之前先换几个没试过的指纹
        fingerprint_state: Path | None = None,  # (fork) 各 host 成功 / 被拒的指纹落盘位置 (重启后沿用)
        site_domains: frozenset[str] = frozenset(),  # (fork) 已登记站点的域名: 见 ``net/proxied_egress.py``
    ):
        self._site_domains = site_domains  # (fork)
        # (fork) 质询后面的站要带过盾 cookie, 见 ``net/clearance_gate.py``
        self.clearance_gate: ClearanceGate | None = None
        self._challenge_rotations = challenge_rotations
        self.host_gate_actor_first = host_gate_actor_first
        self.exit_router = exit_router  # (fork)
        self._buckets = bucket_stats  # (fork)
        self._rate_headers = rate_headers  # (fork)
        self.gate_scope: object = gate_scope if gate_scope is not None else self  # (fork)
        self.host_exclusive = (
            host_exclusive if host_exclusive is not None else HostExclusive()
        )  # (fork) 同主机的独占段 (JavLibrary 打开详情页后立即写入): 见 ``net/host_exclusive.py``
        self._sessions = sessions
        self._proxy = proxy
        self._proxy_overrides = dict(proxy_overrides or {})
        self._timeout = timeout
        self._max_retries = max_retries
        self._limiters = limiters
        self._same_origin_referer_hosts = same_origin_referer_hosts
        self._tls_insecure_hosts = frozenset(h.lower() for h in tls_insecure_hosts if h)
        self._fingerprints = _FingerprintPicker(_IMPERSONATE_OPTIONS, fingerprint_state)
        self._head_405_streak: dict[str, int] = {}  # (fork) 主机 → 连续回 405 的次数 (Q221)
        self._head_skip_until: dict[str, float] = {}  # (fork) 主机 → 暂不发 HEAD 到何时 (monotonic) (Q221)
        self._session = AsyncSession(
            max_clients=max_clients,
            # (fork)
            verify=True,
            max_redirects=20,
            timeout=timeout,
            impersonate=self._fingerprints.default,
        )
        # (fork)
        # Firefox 指纹下的下载 (固定 HTTP/1.1) 用单独的连接池: 共用一个池时, 下载留下的 1.1 空闲连接会被同 host 的
        # 页面请求复用, 页面也变成 1.1, 指纹前后对不上. Cookie 与主会话共用同一个 jar (传 CookieJar 即共享, 不是复制).
        self._h1_session = AsyncSession(
            max_clients=max_clients,
            verify=True,
            max_redirects=20,
            timeout=timeout,
            impersonate=self._fingerprints.default,
            # (fork)
            cookies=self._session.cookies.jar,
        )
        # 日志给出进程默认指纹, 便于判断某站点是否按 TLS 指纹放行.
        logger.info("web client created", impersonate=self._fingerprints.default)

    def network_rate(self, host: str) -> float | None:
        """(fork) 设置里按主机指定的限速 (req/s); 没指定是 ``None``."""
        return self._limiters.network_rates.get(host) if self._limiters is not None else None

    def slot(self, url: str) -> AbstractAsyncContextManager[Any]:
        """该 host 的并发名额 (``SiteConfig.max_concurrency``); 不经 ``request`` 的通道 (浏览器渲染) 用它让并发上限同样生效."""
        return self._limiters.slot(httpx.URL(url).host)

    def verifies_tls(self, host: str | None) -> bool:
        """``host`` 的 HTTPS 是否校验证书: 默认校验; 只有设置 ``network.tls_insecure_hosts`` 里的主机 (含子域名) 放行."""
        if not host or not self._tls_insecure_hosts:
            return True
        host = host.lower()
        return not any(host == h or host.endswith("." + h) for h in self._tls_insecure_hosts)

    @contextmanager
    def paid_permit(self) -> Generator[None]:
        """块内下一次 ``acquire`` 免付: 调用方已经为这个逻辑请求取过许可、计过预算 (见 ``HttpClient._render``).

        浏览器通道 (角落小窗 / solver) 取到 clearance 后会再用 ``acquire`` 走一次带凭证的直连, 与外层是同一个页面的同一次取回:
        不免付的话一个页面占两个限速许可、两次预算 (12-18 JavLibrary 每部片约 6 次请求的原因之一). 只免一次."""
        token = _PAID_PERMIT.set([True])
        try:
            yield
        finally:
            _PAID_PERMIT.reset(token)

    def use_paid_permit(self) -> bool:
        """(fork) 一个不经 ``acquire`` 的站点请求 (浏览器 / solver) 要算在外层许可上: 有免付位就用掉.

        返回假 = 外层许可已经被别的请求用掉, 调用方要自己取; 不在 ``paid_permit`` 块里时返回真."""
        cell = _PAID_PERMIT.get()
        if cell is None:
            return True
        unused, cell[0] = cell[0], False
        return unused

    async def acquire(self, url: str) -> None:
        """按 host 取得限速许可. 供不经 ``request`` 的通道 (浏览器渲染 / solver) 复用同一限速."""
        cell = _PAID_PERMIT.get()
        if cell is not None and cell[0]:
            cell[0] = False
            return
        host = httpx.URL(url).host
        clock = _queue_clock()
        if clock is not None:
            clock.begin()  # 等限速许可的时间不计入调用方的总时限 (第三段取回时限)
        try:
            with net_waiting():  # (fork) 任务层让位
                # (fork, Q485) 站点限速按 IP 算 (用户 12-26: 分清站点 / 账号 / IP, 叠加的照叠加): 主机按出口限速时,
                # 桶按实际出口定, 与直连是同一个桶; 不按出口限速的主机整站一个桶
                router = self.exit_router
                limiter = None
                if router is not None and host:
                    via = _RENDER_EXIT.get()
                    limiter = router.rendered_limiter(host, via[0] if via is not None else self._proxy_for(host))
                await (limiter or self._limiters.get(host)).acquire()
        finally:
            if clock is not None:
                clock.end()
        self._gate_request(url, host)
        if self._sessions is not None and host:
            self._sessions.record_request(host)  # 浏览器渲染也是一次发往站点的请求, 计入请求预算

    def _gate_request(self, url: str, host: str | None) -> None:
        """逐请求闸门: 已占到名额、取到许可, 马上要发出时再查一次停用与预算 (排队期间站点可能被停用 / 预算用完); 不放行就不发."""
        if self._sessions is None or not host:
            return
        detail = self._sessions.request_gate(host)
        if detail is None:
            return
        reason = FailureReason.ACCOUNT_SUSPENDED if detail == ACCOUNT_SUSPENDED_DETAIL else FailureReason.RATE_LIMITED
        raise _SkippedRequest(reason, url=url, detail=detail)

    def _proxy_for(self, host: str | None) -> str | None:
        """该 host 实际使用的代理: 站点级设定优先, 含显式直连 (值为 ``None``)."""
        if host in self._proxy_overrides:
            return self._proxy_overrides[host]
        # (fork)
        if host:
            found, proxy = _domain_override(self._proxy_overrides, host)
            if found:
                return proxy
        return self._proxy

    async def ensure_egress(self, egress: EgressPolicy, url: str, *, use_proxy: bool = True) -> None:  # (fork)
        """``egress`` 的地址判定, 但经代理发出的站点域名不按本机解析判内网 (见 ``net/proxied_egress.py``).
        ``request`` 逐跳用它; 先判定再决定是否发请求的调用方 (图片代理) 也用它, 与实际发出时同一口径."""
        await ensure_site_egress(
            egress,
            url,
            domains=self._site_domains,
            proxied=lambda host: self._resolved_by_proxy(host, use_proxy),
        )

    async def _ensure_connected(self, egress: EgressPolicy, url: str, resp: Response) -> None:
        """(fork) 没经任何代理发出的应答, 复查 curl 实际连上的地址 (见 ``EgressPolicy.ensure_connected``).
        看这次实际用的出口 (``_send`` 记下的), 不看整个出口计划; 经代理时应答里记的是代理的地址, 不查."""
        if not isinstance(resp, Response) or not resp.primary_ip or getproxies_environment():
            return
        if _SENT_VIA_PROXY.get():
            return
        try:
            egress.ensure_connected(url, resp.primary_ip)
        except RequestError:
            await self._close(resp)
            raise

    def _resolved_by_proxy(self, host: str, use_proxy: bool) -> bool:  # (fork) 见 ``net/proxied_egress.py``
        """这个 host 的请求一定经由代理解析主机名的代理发出: 在代理池里时池中每个出口都是, 否则站点级 / 全局代理是."""
        if not use_proxy:
            return False
        plan = self.exit_router.plan_for(host) if self.exit_router is not None else None
        if plan is not None:
            return all(resolves_remotely(spec.proxy) for spec in plan.exits)
        return resolves_remotely(self._proxy_for(host))

    def _exit_label(self, host: str | None, use_proxy: bool) -> str | None:  # (fork) 记进 http exchange 的出口标签
        """没走代理池时的出口标签: ``direct`` (直连) / ``site`` (站点专用代理) / ``global`` (全局代理); 只有标签, 没有地址."""
        if not use_proxy:
            return "direct"
        proxy = self._proxy_for(host)
        if proxy is None:
            return "direct"
        return "global" if proxy == self._proxy else "site"

    async def request(
        self,
        method: HttpMethod,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        # (fork)
        cookies: CookieSource = None,
        data: Any | None = None,
        json: Any | None = None,
        use_proxy: bool = True,
        timeout: float | None = None,
        allow_redirects: bool = True,
        ok_statuses: frozenset[int] | None = None,
        max_attempts: int | None = None,
        egress: EgressPolicy | None = None,
        stream: bool = False,
        challenge_fails_fast: bool = False,
        for_download: bool = False,
        fail_fast_statuses: frozenset[int] | None = None,
        rotate_on_block: bool = True,  # (fork) False: 403 / 406 不换指纹重发 (限速严格的来源用)
        stop_before_redirect: Callable[[str], bool] | None = None,  # (fork) 仅 egress 给定时生效
    ) -> Response:
        # (fork)
        """``ok_statuses`` 额外视为成功 (例如 RSS 304), 不重试、不当失败. 重试用尽后抛 ``RequestError``.

        ``max_retries`` 是首次请求之外的**重试次数** (``2`` → 最多发 3 次请求); ``max_attempts`` 是
        **总尝试次数** 上限, 供一次性的探测向下覆盖 (探测传 1 表示只发一次). 两者都至少发一次请求,
        配置 0 表示不重试而不是一次都不发.

        ``use_proxy=False`` 强制直连 (本机 solver 服务用), 否则按 host 应用站点级代理, 未配置时用全局
        ``network.proxy``. 代理地址由 ``_proxy_for`` 决定, 同一 host 的连续请求走同一代理.

        ``egress`` 给定时重定向不由 curl 跟随, 而是每一跳先过 ``EgressPolicy.ensure_allowed`` 再发,
        ``allow_redirects`` 因此不再生效; URL 来自第三方数据时使用 (见 ``docs/dev/api.md``).
        ``stream=True`` 返回未读完的应答, 调用方用 ``_close`` 收尾.
        (fork) ``stop_before_redirect``: 与 ``egress`` 同用. 重定向目标 (已解析成绝对地址) 令它返回真时不再跟随, 直接返回
        那个重定向应答 (调用方按状态码与 ``Location`` 自行判断); 用于上游把缺图 302 到占位图时省掉对占位图的那一次请求.

        403/406 另按「站点拦下此指纹」处理: 换下一个未试过的指纹重发, 换过的指纹对该 host 保持.
        轮换不占重试次数, 单次请求最多换 ``_MAX_IMPERSONATE_ROTATIONS`` 次; 该 host 的指纹全部被拒后
        不再轮换, 按原状态失败.

        ``challenge_fails_fast``: Cloudflare 质询应答 (``cf-mitigated: challenge`` 头, 或质询状态码加质询页正文) (fork)
        换指纹与重试都无用, 只有调用方能把请求转给浏览器 / solver 时才传 True, 此时一次请求即以
        ``cloudflare_challenge`` 失败, 日志只记 info. 不传时质询仍按原逻辑轮换 / 重试 (无处可转), 只把过程日志降为 info,
        最终失败照记 error.

        ``fail_fast_statuses``: 这些状态码不走通用重试 (默认只对 408 / 429 / 503 / 504 退避重试), 第一次收到就按失败抛出,
        ``RequestFailure.retry_after`` 带上 ``Retry-After`` 头; 调用方要按自己的节奏退避 (如存档门, 见 ``crawlers/archive.py``) 时传.

        ``for_download``: 资源下载专用 (``download`` 传入). 该 host 当前用 Firefox 指纹时改走 HTTP/1.1,
        见 ``_DOWNLOAD_HTTP_VERSION``; 其余请求按指纹协商, 与不传相同.
        """
        ensure_http_scheme(url)
        if egress is None:
            return await self._send(
                method,
                url,
                headers=headers,
                cookies=cookies,
                data=data,
                json=json,
                use_proxy=use_proxy,
                timeout=timeout,
                allow_redirects=allow_redirects,
                ok_statuses=ok_statuses,
                max_attempts=max_attempts,
                stream=stream,
                challenge_fails_fast=challenge_fails_fast,
                for_download=for_download,
                fail_fast_statuses=fail_fast_statuses,
                rotate_on_block=rotate_on_block,  # (fork)
            )

        current_method: HttpMethod = method
        current_url = url
        for _ in range(egress.max_redirects + 1):
            # 逐跳复查: curl 自带的跟随只看首跳, 一个公网 URL 可以 302 到内网.
            await self.ensure_egress(egress, current_url, use_proxy=use_proxy)  # (fork) 原为 egress.ensure_allowed
            resp = await self._send(
                current_method,
                current_url,
                headers=headers,
                cookies=cookies,
                data=data,
                json=json,
                use_proxy=use_proxy,
                timeout=timeout,
                allow_redirects=False,
                ok_statuses=ok_statuses,
                max_attempts=max_attempts,
                stream=stream,
                challenge_fails_fast=challenge_fails_fast,
                for_download=for_download,
                fail_fast_statuses=fail_fast_statuses,
                rotate_on_block=rotate_on_block,  # (fork)
            )
            await self._ensure_connected(egress, current_url, resp)  # (fork)
            location = resp.headers.get("Location") if resp.status_code in _REDIRECT_STATUSES else None
            if not location:
                return resp
            # (fork)
            next_url = urljoin(current_url, location)
            if stop_before_redirect is not None and stop_before_redirect(next_url):
                return resp
            await self._close(resp)
            # (fork)
            current_url = next_url
            if _rewrites_to_get(resp.status_code, current_method):
                current_method = "GET"
                # 改写成 GET 的跳转按语义丢弃请求体; 否则 curl 会把 body 重新设回去.
                data = None
                json = None

        raise RequestError(
            url, RequestFailure(kind=FailureKind.CURL, message=f"重定向超过 {egress.max_redirects} 跳", permanent=True)
        )

    async def _send(self, method: HttpMethod, url: str, **kwargs: Any) -> Response:
        """单次请求 (含重试): 先过该主机的独占段 (别的任务在独占段里时等它结束), 再交给 ``_send_attempts``."""
        gate = self.clearance_gate  # (fork)
        if gate is not None and "access" not in kwargs and gate.handles(httpx.URL(url).host):
            return await self._send_with_clearance(gate, method, url, kwargs)
        async with self.host_exclusive.shared(httpx.URL(url).host):
            return await self._send_attempts(method, url, **kwargs)

    async def _send_with_clearance(
        self, gate: ClearanceGate, method: HttpMethod, url: str, kwargs: dict[str, Any]
    ) -> Response:
        """(fork) 带过盾记录直连: 不经代理池 (不会暂停出口), 不换指纹; 被质询就作废记录、重新验证后再发一次."""
        kwargs = {**kwargs, "use_proxy": False, "rotate_on_block": False, "challenge_fails_fast": True}
        for attempt in itertools.count():
            access = await gate.access(url)
            try:
                resp = await self._send(method, url, access=access, **kwargs)
            except RequestError as exc:
                failure = exc.failure
                if failure is None or (
                    failure.reason is not FailureReason.CLOUDFLARE_CHALLENGE and failure.status not in (403, 503)
                ):
                    raise
                gate.rejected(url, access, f"status {failure.status}")
                if attempt:
                    raise
                continue
            gate.succeeded(url, access)
            return resp
        raise AssertionError  # 不会走到

    # (fork)
    async def _send_attempts(
        self,
        method: HttpMethod,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        # (fork)
        cookies: CookieSource = None,
        data: Any | None = None,
        json: Any | None = None,
        use_proxy: bool = True,
        timeout: float | None = None,
        allow_redirects: bool = True,
        ok_statuses: frozenset[int] | None = None,
        max_attempts: int | None = None,
        stream: bool = False,
        challenge_fails_fast: bool = False,
        for_download: bool = False,
        fail_fast_statuses: frozenset[int] | None = None,
        rotate_on_block: bool = True,  # (fork) False: 403 / 406 不换指纹重发 (限速严格的来源用)
        access: DirectAccess | None = None,  # (fork) 过盾记录: 指纹、UA、cookie、出口都按它
    ) -> Response:
        """单次请求的尝试循环; 重定向策略由 ``request`` 决定."""
        host = httpx.URL(url).host
        headers = _with_same_origin_referer(host, headers, self._same_origin_referer_hosts)
        if access is not None:  # (fork)
            headers = {**(headers or {}), "User-Agent": access.user_agent}
        need_permit = (
            True  # 限速许可在占到并发名额之后再取: 先取许可再排队, 排队期间许可作废, 名额一放开两个请求会同时发出
        )

        key = host or url
        total_attempts = 1 + self._max_retries
        attempts = max(1, total_attempts if max_attempts is None else min(max_attempts, total_attempts))
        t0 = time.monotonic()
        # (fork)
        queue_s = 0.0  # 各次尝试里等并发名额与限速许可的时间合计: 记日志时从 elapsed_ms 里分出去, 别把排队当成请求变慢
        failure: RequestFailure | None = None
        resp: Response | None = None
        sent = 0
        retries = 0
        rotations = 0
        challenged = False
        challenge_rotated = 0  # (fork) 因质询换指纹的次数
        failovers = 0  # (fork) 代理池: 换出口重发的次数, 不占重试预算
        left: ExitLease | None = None  # (fork) 本次请求上一次尝试用的出口
        exit_name: str | None = None  # (fork)
        while True:
            sent += 1
            resp = None
            issued = 0
            lease: ExitLease | None = None  # (fork)
            failover = False  # (fork)
            proxy: str | None = None  # (fork)
            impersonate = (  # (fork)
                self._fingerprints.select(key) if access is None else cast("BrowserTypeLiteral", access.impersonate)
            )
            # 按本次尝试的指纹定: 轮换到 Firefox 后才改走 HTTP/1.1, 换回 Chrome 即恢复协商.
            http_version = _DOWNLOAD_HTTP_VERSION if for_download and impersonate.startswith("firefox") else None
            session = self._h1_session if http_version is not None else self._session
            should_retry = False
            clock = _queue_clock()
            if clock is not None:
                clock.begin()  # 等并发名额与限速许可的时间不计入调用方的总时限 (第三段取回时限)
            queue_start: float | None = time.monotonic()
            activity = current_activity()  # (fork) 任务层让位: 排队段记「排队」, 拿到许可后记「发送」
            net_phase: str | None = None
            if activity is not None:
                activity.enter_wait()
                net_phase = "wait"
            bucket: tuple[str, str] | None = None  # (fork) 限速桶统计: (主机, 出口标签), 排队中才有
            try:
                if use_proxy and self.exit_router is not None:  # (fork) 代理池: 直连 HTTP 经池分配出口
                    lease = await self.exit_router.begin(host, after=left)
                    if lease is not None:
                        lease.url = url
                        lease.fingerprint = impersonate  # (fork) 换出口核对要比同一个指纹
                exit_name = lease.name if lease is not None else self._exit_label(host, use_proxy)  # (fork)
                if self._buckets is not None:  # (fork)
                    bucket = (host or "", exit_name or "direct")
                    self._buckets.enter_wait(*bucket)
                async with lease.slot() if lease is not None else self._limiters.slot(host):  # (fork)
                    if need_permit:
                        if lease is not None:  # (fork)
                            await lease.permit()
                        else:  # (fork, Q485) 过盾记录直连不经出口路由: 限速按它实际走的出口归桶
                            routed = None
                            if access is not None and self.exit_router is not None and host:
                                routed = self.exit_router.rendered_limiter(host, access.proxy)
                            await (routed or self._limiters.get(host)).acquire()
                        need_permit = False
                    if self._rate_headers is not None and host:  # (fork) 站点响应头说额度快用完 / 被叫停: 发出前按它等
                        await self._rate_headers.pause(host, exit_name or "direct")
                    queue_s += time.monotonic() - queue_start
                    queue_start = None
                    if clock is not None:
                        clock.end()
                    if activity is not None:  # (fork) 先记发送再撤排队: 中间不会有「全在排队」的瞬间
                        activity.enter_send()
                        activity.exit_wait()
                        net_phase = "send"
                    if self._buckets is not None and bucket is not None:  # (fork)
                        self._buckets.exit_wait(*bucket)
                        self._buckets.sent(*bucket)
                        bucket = None
                    self._gate_request(url, host)
                    if lease is not None:  # (fork)
                        lease.confirm()
                    # 序号在占到名额、取完许可之后、合并 cookie 之前领: 排队期间用户导入了新 cookie 的话, 这次请求带的是新值, 它的应答也该被认.
                    issued = self._sessions.next_seq() if self._sessions is not None else 0
                    last_send_seq.set(issued)
                    if self._sessions is not None and host:
                        self._sessions.record_request(host)  # 请求预算: 只数真正发出的 (含重试与换指纹重发)
                    sent_cookies = cast("Mapping[str, str] | None", cookies() if callable(cookies) else cookies)
                    proxy = (
                        (lease.proxy if lease is not None else self._proxy_for(host)) if use_proxy else None
                    )  # (fork)
                    if access is not None:  # (fork)
                        proxy = access.proxy
                        sent_cookies = {**(sent_cookies or {}), **access.cookies}
                    _SENT_VIA_PROXY.set(bool(proxy))  # (fork) 见 ``_ensure_connected``
                    # (fork) 第一层记出口名; 过盾记录走代理时出口名不明, 记空 (同时清掉上一次请求留下的)
                    note_exit(url, (exit_name or "direct") if access is None or access.proxy is None else None)
                    resp = await session.request(
                        method,
                        url,
                        headers=headers,
                        cookies=dict(sent_cookies) if sent_cookies else None,
                        data=data,
                        json=json,
                        proxy=proxy,
                        timeout=timeout or self._timeout,
                        allow_redirects=allow_redirects,
                        impersonate=impersonate,
                        stream=stream,
                        http_version=http_version,  # None: 不设该选项, 按指纹协商
                        verify=self.verifies_tls(host),
                        # (fork) 多账号站: 下发的 cookie 不进连接共用的 cookie 罐, 否则会随下一个账号的请求一起发出; 各账号的会话自己从响应头记
                        # (fork) 带过盾记录的请求同样不进: 下次带什么以过盾记录为准
                        discard_cookies=access is not None or (lease is not None and lease.plan.accounts),
                    )
                self._observe_cookies(url, issued, resp)
                if (
                    self._rate_headers is not None and host
                ):  # (fork) 记各站点响应头里的限速信息 (没有这些头的站什么都不记)
                    self._rate_headers.observe(host, exit_name or "direct", resp.status_code, resp.headers)
                extra_ok = ok_statuses or frozenset()
                if (
                    resp.status_code < 300
                    or resp.status_code in extra_ok
                    or (resp.status_code in _REDIRECT_STATUSES and resp.headers.get("Location"))
                ):
                    if lease is not None:  # (fork)
                        lease.ok()
                    if access is None:
                        self._fingerprints.succeeded(key, impersonate)  # (fork) 记住该 host 能用的指纹
                    self._record_exchange(
                        method, url, resp=resp, error=None, t0=t0, queue_s=queue_s, exit_name=exit_name
                    )
                    return resp

                # (fork)
                challenged = _is_cloudflare_challenge(resp)
                failure = RequestFailure(
                    kind=FailureKind.HTTP_STATUS,
                    status=resp.status_code,
                    message=f"HTTP {resp.status_code}",
                    body=_failure_body(resp),
                    # (fork)
                    reason=FailureReason.CLOUDFLARE_CHALLENGE if challenged else None,
                    retry_after=parse_retry_after(resp.headers.get("Retry-After")),
                )
                should_retry = resp.status_code in _RETRYABLE_STATUS_CODES and not (
                    fail_fast_statuses and resp.status_code in fail_fast_statuses
                )
                # (fork) 质询可能只是这个 TLS 指纹被拒 (minnano-av 对 chrome124 / firefox135 返回 403 + cf-mitigated: challenge, 换指纹就过):
                # 先换一两个没试过的指纹, 换过仍被质询才算站点真的在拦 —— 这之前不暂停出口、不转浏览器 / solver.
                rotate_first = (
                    challenged
                    and rotate_on_block
                    and resp.status_code in _IMPERSONATE_REJECTED_STATUSES
                    and challenge_rotated < self._challenge_rotations
                    and self._fingerprints.has_next(key)
                    and (lease is None or lease.rotates_fingerprint)
                )
                if lease is not None:  # (fork) 429 冷却该出口 (调用方自己管 429 的不记); 多出口的质询暂停该出口并换
                    failover = lease.failed(
                        status=resp.status_code,
                        retry_after=failure.retry_after,
                        owns_429=bool(fail_fast_statuses and 429 in fail_fast_statuses),
                        challenged=challenged and not rotate_first,
                        fingerprint_trial=rotate_first,
                    )
                if rotate_first:
                    challenge_rotated += 1
                    failover = False
                elif (
                    challenged
                    and challenge_fails_fast
                    and not (failover and lease is not None and failovers < lease.plan.max_failovers)
                ):  # (fork) 还能换出口就先换出口重发
                    # 不是指纹被拒也不是瞬时故障: 立即失败, 由上层转浏览器 / solver (见 crawlers/http.py).
                    break

            except _SkippedRequest:
                raise  # 排队期间站点被停用 / 预算用完: 没发请求, 原样交给上层按「跳过」处理 (不重试, 不当失败)
            except ExitsUnavailable:
                raise  # (fork) 代理池: 出口全部冷却 / 不可达 (``exits_cooling`` / ``exits_down``), 没发请求, 原样交给上层
            except CurlError as e:
                if lease is not None:  # (fork) 出口连不上: 标记并换
                    failover = lease.failed(error=e)
                if _is_tls_verify_error(e):
                    # 证书不过重试也不会过: 直接失败, 日志点明可在设置里按主机放行.
                    logger.warning(
                        "tls certificate verification failed", host=host, url=url, error=str(e), setting=_TLS_SETTING
                    )
                    failure = RequestFailure(
                        kind=FailureKind.CURL,
                        message=f"TLS 证书校验失败 (可信的站点可加入 {_TLS_SETTING}): {e}",
                        permanent=True,
                    )
                else:
                    failure = RequestFailure(  # (fork) 代理没开着时消息不同: 请求没发到站点
                        kind=FailureKind.CURL, message=curl_failure_message(e, proxied=bool(proxy))
                    )
                    should_retry = True
            except TimeoutError:
                failure = RequestFailure(kind=FailureKind.TIMEOUT, message="timeout")
                should_retry = True
            except Exception as e:
                failure = RequestFailure(kind=FailureKind.UNEXPECTED, message=f"unexpected: {type(e).__name__}: {e}")
            finally:
                if queue_start is not None:  # 排队中途被跳过 / 取消: 等过的时间也算排队
                    queue_s += time.monotonic() - queue_start
                if clock is not None:
                    clock.end()
                if self._buckets is not None and bucket is not None:  # (fork) 排队中途失败 / 取消
                    self._buckets.exit_wait(*bucket)
                if activity is not None:  # (fork)
                    if net_phase == "wait":
                        activity.exit_wait()
                    elif net_phase == "send":
                        activity.exit_send()
                if lease is not None:  # (fork)
                    lease.release()
                    left = lease

            if (
                failover and lease is not None and failovers < lease.plan.max_failovers
            ):  # (fork) 换出口重发, 不占重试预算
                failovers += 1
                logger.info("proxy exit failover", exit=lease.name, host=host, failovers=failovers)
                need_permit = True
                await self._close(resp)
                continue
            if lease is not None:  # (fork) 没换成出口 (次数用完): 撤掉换出口核对, 之后的重发可能换了指纹, 不能拿来比
                lease.recheck = False

            if (
                rotate_on_block
                and resp is not None
                and resp.status_code in _IMPERSONATE_REJECTED_STATUSES
                and not _is_missing_image(host, url, resp.status_code, challenged)  # 缺图不换整个主机的指纹
            ):  # (fork)
                # 先记录拒绝项并选出下一个: 预算用尽时它留给该 host 的下一次请求, 不重复试探同一个指纹.
                rotated = self._fingerprints.rotate(key)
                if rotated is None:
                    logger.warning("host rejected every fingerprint", url=url, status=resp.status_code)
                # (fork)
                elif rotations < (
                    max(_MAX_IMPERSONATE_ROTATIONS, self._challenge_rotations)
                    if challenged
                    else _MAX_IMPERSONATE_ROTATIONS
                ):
                    rotations += 1
                    # (fork)
                    (logger.info if challenged else logger.warning)(
                        "impersonate rotated",
                        url=redact_url(url),
                        status=resp.status_code,
                        rejected=impersonate,
                        impersonate=rotated,
                    )
                    # (fork)
                    # 轮换重发是同一 host 的额外请求, 与首次请求一样要限速许可 (严格平滑桶不允许突发); 下一轮占到名额后再取.
                    need_permit = True
                    await self._close(resp)
                    continue

            if not should_retry or retries >= attempts - 1:
                break
            wait = retries * 3 + 2 + random.uniform(-1, 1)
            retries += 1
            logger.info(
                "request retry",
                method=method,
                url=redact_url(url),
                attempt=retries,
                max_attempts=attempts,
                error=failure.message if failure else None,
                retry_in=wait,
                exit=exit_name,  # (fork)
            )
            await self._close(resp)
            await asyncio.sleep(wait)
            # (fork)
            need_permit = True  # 重发也是同一 host 的一次请求, 下一轮占到名额后重新取限速许可

        await self._close(resp)
        # (fork)
        # 快速失败的质询是预期内的转交, 不是故障: 上层转浏览器失败时自会报错.
        if get_bound_http_recorder() is not None:
            log_failed = logger.debug
        elif challenged and challenge_fails_fast:
            log_failed = logger.info
        else:
            log_failed = logger.error
        log_failed(
            "request failed",
            method=method,
            url=redact_url(url),
            error=failure.message if failure else None,
            attempts=sent,
            duration_s=round(time.monotonic() - t0 - queue_s, 2),
            queue_s=round(queue_s, 2),
            exit=exit_name,  # (fork)
        )
        self._record_exchange(
            method,
            url,
            resp=resp,
            error=failure.message if failure else None,
            t0=t0,
            attempts=sent,
            queue_s=queue_s,
            exit_name=exit_name,  # (fork)
        )
        raise RequestError(url, failure)

    # (fork)
    def _observe_cookies(self, url: str, issued: int, resp: Response) -> None:
        """应答里的 Set-Cookie 交给站点会话 (见 ``site_session``); 任何失败都不影响请求本身."""
        if self._sessions is None:
            return
        try:
            with failures.watch("cookie_update", "会话 cookie 没更新, 之后可能掉登录"):
                headers = response_set_cookies(resp)
                if headers:
                    self._sessions.observe(url, issued, headers)
        except Exception:
            logger.warning("site session cookie update failed", exc_info=True)

    def _record_exchange(
        self,
        method: str,
        url: str,
        *,
        resp: Response | None,
        error: str | None,
        t0: float,
        attempts: int | None = None,
        queue_s: float = 0.0,
        exit_name: str | None = None,  # (fork) 出口名 (池里的名字或 direct / site / global)
    ) -> None:
        rec = get_bound_http_recorder()
        if rec is None:
            return
        content_type: str | None = None
        status: int | None = None
        body: bytes | None = None
        if resp is not None:
            status = resp.status_code
            content_type = resp.headers.get("Content-Type") or resp.headers.get("content-type")
            try:
                body = resp.content
            except Exception:
                body = None
        rec.record_http(
            method=str(method),
            url=url,
            status=status,
            error=error,
            content_type=content_type,
            body=body,
            # elapsed_ms 只计真正发请求到收完 (含重试间隔), 排队另记 queue_ms: 并发名额与限速许可挤占的时间不是请求变慢.
            elapsed_ms=max(0, int((time.monotonic() - t0 - queue_s) * 1000)),
            queue_ms=int(queue_s * 1000),
            attempts=attempts,
            exit=exit_name,  # (fork)
        )

    @staticmethod
    async def _close(resp: Response | None) -> None:
        """丢弃的应答: 先中止传输再关闭. 非流式应答上两步都是空操作.

        流式应答的正文由 curl 后台任务持续写入队列, 只停止消费不会停止传输 — 不先置中止标志,
        ``aclose`` 会等到整份正文传完, 上限也就挡不住内存占用.
        """
        if resp is None:
            return
        quit_now = cast("asyncio.Event | None", resp.quit_now)
        if quit_now is not None:
            quit_now.set()
        try:
            await resp.aclose()
        except Exception as e:
            logger.debug("stream close error (ignored)", error=str(e))

    async def get_text(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        # (fork)
        cookies: CookieSource = None,
        encoding: str = "utf-8",
        use_proxy: bool = True,
        # (fork)
        challenge_fails_fast: bool = False,
    ) -> str:
        # (fork)
        resp = await self.request(
            "GET",
            url,
            headers=headers,
            cookies=cookies,
            use_proxy=use_proxy,
            challenge_fails_fast=challenge_fails_fast,
        )
        emit_response("GET", url, resp)
        try:
            resp.encoding = encoding
            return resp.text
        except Exception as e:
            raise RequestError(url, RequestFailure(kind=FailureKind.UNEXPECTED, message=f"decode error: {e}")) from e

    async def get_json(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        # (fork)
        cookies: CookieSource = None,
        use_proxy: bool = True,
        # (fork)
        fail_fast_statuses: frozenset[int] | None = None,
    ) -> Any:
        resp = await self.request(
            "GET", url, headers=headers, cookies=cookies, use_proxy=use_proxy, fail_fast_statuses=fail_fast_statuses
        )
        emit_response("GET", url, resp)
        try:
            return response_json(resp)  # (fork)
        except Exception as e:
            raise RequestError(
                url, RequestFailure(kind=FailureKind.UNEXPECTED, message=f"JSON parse error: {e}")
            ) from e

    async def get_bytes(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        # (fork)
        cookies: CookieSource = None,
        use_proxy: bool = True,
        egress: EgressPolicy | None = None,
        # (fork)
        fail_fast_statuses: frozenset[int] | None = None,
    ) -> bytes:
        with skip_body_recording():
            # (fork)
            resp = await self.request(
                "GET",
                url,
                headers=headers,
                cookies=cookies,
                use_proxy=use_proxy,
                egress=egress,
                fail_fast_statuses=fail_fast_statuses,
            )
        return resp.content

    async def post_text(
        self,
        url: str,
        *,
        data: Any | None = None,
        json: Any | None = None,
        headers: dict[str, str] | None = None,
        # (fork)
        cookies: CookieSource = None,
        encoding: str = "utf-8",
        use_proxy: bool = True,
    ) -> str:
        resp = await self.request(
            "POST", url, data=data, json=json, headers=headers, cookies=cookies, use_proxy=use_proxy
        )
        # (fork)
        emit_response("POST", url, resp)
        try:
            resp.encoding = encoding
            return resp.text
        except Exception as e:
            raise RequestError(url, RequestFailure(kind=FailureKind.UNEXPECTED, message=f"decode error: {e}")) from e

    async def post_json(
        self,
        url: str,
        *,
        data: Any | None = None,
        json: Any | None = None,
        headers: dict[str, str] | None = None,
        # (fork)
        cookies: CookieSource = None,
        use_proxy: bool = True,
    ) -> Any:
        resp = await self.request(
            "POST", url, data=data, json=json, headers=headers, cookies=cookies, use_proxy=use_proxy
        )
        emit_response("POST", url, resp)
        try:
            return response_json(resp)  # (fork)
        except Exception as e:
            raise RequestError(
                url, RequestFailure(kind=FailureKind.UNEXPECTED, message=f"JSON parse error: {e}")
            ) from e

    # (fork)
    async def head_info(
        self, url: str, *, use_proxy: bool = True, egress: EgressPolicy | None = None
    ) -> RemoteInfo | None:
        # (fork)
        """HEAD 探测远端的 ``RemoteInfo``; 只有网络层失败 (连接 / 超时 / 出站被拒) 或逐请求闸门不放行 (账号停用 / 预算) 返回 ``None``, 不重试
        (同主机连续 3 次 405 后 6 小时内不再发, 交回 ``skipped=True`` 的 405 结果).

        4xx / 5xx (含 405 不支持 HEAD、404 / 410 已下架、403) 不当失败: 不走通用失败路径 (不记 ERROR、不因 403 / 406 (fork)
        轮换指纹), 带状态码和 content-type 原样交回, 由调用方判断. 发 ``Accept-Encoding: identity``:
        带压缩协商时有的上游 (awsimgsrc) 对 HEAD 偶发 405, 长度也可能是压缩后的.

        与 ``download`` 走同一个 ``request`` 入口: 出站检查 (``egress``, 重定向逐跳复查)、代理、按 host 的限速都一样. (fork)
        选 HEAD 而不是「GET 后只读头就中断」: 后者在 curl 里要先建立整段传输再切断, 对大文件仍可能被上游计费 / 限速.
        """
        host = (httpx.URL(url).host or "").lower()
        if host and self._head_skip_until.get(host, 0.0) > time.monotonic():
            # (fork) 该主机近期连续对 HEAD 回 405: 暂不再发, 调用方按「无法核对」处理, 第一层记「跳过」而不是网络失败 (Q221).
            return RemoteInfo(final_url=url, status=405, skipped=True)
        try:
            resp = await self.request(
                "HEAD",
                url,
                use_proxy=use_proxy,
                egress=egress,
                max_attempts=1,
                for_download=True,
                ok_statuses=_HEAD_OK_STATUSES,
                headers={"Accept-Encoding": "identity"},
            )
        except RequestError as e:
            logger.info("head probe failed", url=url, status=e.failure.status if e.failure else None, error=e.message)
            return None
        except _SkippedRequest as e:  # (fork) Q412: 账号停用 / 预算用完, 请求没发出, 按取不到处理
            logger.info("head probe skipped", url=url, reason=e.reason, detail=e.detail)
            return None
        try:
            info = remote_info(resp, url, head=True)
        finally:
            await self._close(resp)
        if host:
            if info.status != 405:
                self._head_405_streak.pop(host, None)  # 一次成功就清掉计数与跳过记录
                self._head_skip_until.pop(host, None)
            elif (streak := self._head_405_streak.get(host, 0) + 1) >= _HEAD_405_LIMIT:
                self._head_405_streak.pop(host, None)
                self._head_skip_until[host] = time.monotonic() + _HEAD_SKIP_SECONDS
            else:
                self._head_405_streak[host] = streak
        return info

    # (fork) 来源取舍读图片尺寸用, 不改 ``download`` / ``request`` 的行为
    async def peek_bytes(
        self,
        url: str,
        # (fork)
        limit: int,
        *,
        use_proxy: bool = True,
        egress: EgressPolicy | None = None,
    ) -> PeekResult:
        # (fork)
        """只取正文开头至多 ``limit`` 字节 (读图片尺寸用): ``Range: bytes=0-{limit-1}`` 的流式 GET, 读够就切断, 不下载整份.

        与 ``download`` 走同一个 ``request`` 入口 (出站检查、代理、按 host 的限速与并发闸门、证书校验都一样), 不重试.
        上游忽略 ``Range`` 回 200 时照样只读 ``limit`` 字节后切断. 带 ``Content-Encoding`` 的应答不可靠
        (长度与位置对不上), 当取不到. 不抛异常: ``PeekResult.status`` 为 ``None`` 表示没有拿到应答 (连接 / 超时 / 出站被拒),
        状态码 >= 400 时 ``data`` 为 ``None``; 调用方据此区分「网络问题」与「上游没有」.
        """
        # (fork)
        try:
            with skip_body_recording():
                resp = await self.request(
                    "GET",
                    url,
                    headers={"Range": f"bytes=0-{limit - 1}", "Accept-Encoding": "identity"},
                    use_proxy=use_proxy,
                    egress=egress,
                    stream=True,
                    max_attempts=1,
                    for_download=True,
                )
        except SourceError as e:  # 请求错误、出站被拒、逐请求闸门不放行 (账号停用 / 预算): 都没有应答
            status = e.failure.status if isinstance(e, RequestError) and e.failure else None
            logger.info("peek failed", url=url, status=status, error=str(e))
            return PeekResult(None, status, None, str(e) or type(e).__name__)
        final_url = str(resp.url) if resp.url else url
        try:
            # (fork)
            if resp.status_code not in (200, 206):
                return PeekResult(None, resp.status_code, final_url, "unexpected status")
            if resp.headers.get("Content-Encoding", "identity") != "identity":
                return PeekResult(None, resp.status_code, final_url, "encoded body")
            buf = bytearray()
            try:
                async for chunk in resp.aiter_content():
                    buf += chunk
                    if len(buf) >= limit:
                        break
            except CurlError as e:
                logger.info("peek stream failed", url=url, error=f"{type(e).__name__}: {e}")
                return PeekResult(None, None, final_url, f"{type(e).__name__}: {e}")
            return PeekResult(bytes(buf[:limit]), resp.status_code, final_url, None)
        finally:
            await self._close(resp)

    # (fork)
    async def download(
        self,
        url: str,
        dest: Path,
        *,
        use_proxy: bool = True,
        egress: EgressPolicy | None = None,
        max_bytes: int | None = None,
        reject_final_url: Callable[[str], bool] | None = None,
        status_out: list[int] | None = None,
        failure_out: list[str] | None = None,
        info_out: list[RemoteInfo] | None = None,
        fail_fast_statuses: frozenset[int] | None = None,  # (fork) 存档下载: 429 不走通用重试, 交存档门退避
        retry_after_out: list[float] | None = None,  # (fork) 失败应答的 Retry-After (秒) 追加进去
    ) -> bool:
        # (fork)
        """单连接流式下载: 整段一次 GET, 边收边写临时文件, 完成并校验后原子改名到 ``dest``. 失败返回 False.

        内存只占一个缓冲块, 与文件大小无关. 整段下载在限速器上算一次请求 (重试与断流续传另计).
        读流中断 (curl 异常) 时用 ``Range`` 从已写字节处续传, 带 ``If-Range`` 防止资源中途变化,
        最多 ``_MAX_RESUMES`` 次, 每次前退避 1-2 秒. 无法续传的情形从头重下, 同样计入次数:
        上游忽略 ``Range`` (续传请求回 200)、应答带 ``Content-Encoding`` (已写的是解码后的字节, 与编码流的位置无关).
        有长度声明时, 落盘字节数必须与之相等; 续传应答给出的总长与首次不同也判失败.

        ``max_bytes`` 给定时不信任 ``Content-Length``: 超过上限即中止并切断上游.
        ``reject_final_url`` 在拿到首个应答头 (重定向终址已知) 后调用, 返回真则不读正文并返回 False,
        调用方据此识别上游改派的占位图, 无需另发 HEAD.
        ``status_out`` 给定时, 失败于 HTTP 错误状态 (404 等) 就把状态码追加进去, 调用方据此区分「上游确实没有」与
        连接 / 超时之类的瞬时失败.
        ``failure_out`` 给定时, 失败于「超过 ``max_bytes``」追加 ``FAILURE_SIZE_CAP``, 失败于重试也不会好的请求错误
        (TLS 证书校验失败、重定向超限、出站策略拒绝) 追加 ``FAILURE_PERMANENT``; (fork) 写盘失败追加 ``FAILURE_LOCAL_WRITE``,
        长度对不上追加 ``FAILURE_LENGTH``; 其余失败不追加.

        ``info_out`` 给定时, 下载成功后把最终应答的 ``RemoteInfo`` (长度 / ETag / Last-Modified / 终址) 追加进去.

        (fork) ``fail_fast_statuses``: 这些状态码不走通用重试, 第一次收到即失败 (同 ``request``); ``retry_after_out`` 给定时把失败应答的
        ``Retry-After`` 秒数追加进去. 存档剧照下载靠这两个参数把 429 交给存档门 (``media/archive_still.py``).

        失败时 ``dest`` 保持原状, 临时文件一并清除.
        """
        tmp = dest.with_name(f"{dest.name}.{uuid4().hex[:8]}.part")
        t0 = time.monotonic()
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            # 响应体直接落盘, 不进 HTTP 记录器 (否则录制会把整份正文读进内存).
            with skip_body_recording():
                result = await self._stream_to_file(
                    url,
                    tmp,
                    use_proxy=use_proxy,
                    egress=egress,
                    max_bytes=max_bytes,
                    reject_final_url=reject_final_url,
                    status_out=status_out,
                    failure_out=failure_out,
                    info_out=info_out,
                    fail_fast_statuses=fail_fast_statuses,  # (fork)
                    retry_after_out=retry_after_out,  # (fork)
                )
            if result is None:
                return False
            await _replace_with_retry(tmp, dest)
            if result.written > _LOG_DOWNLOAD_BYTES:
                logger.info(
                    "download complete",
                    host=httpx.URL(url).host,
                    bytes=result.written,
                    duration_s=round(time.monotonic() - t0, 2),
                    resumes=result.resumes,
                    http_version=_HTTP_VERSION_NAMES.get(result.http_version or 0, result.http_version),
                )
            return True
        except OSError as e:
            if failure_out is not None:
                failure_out.append(FAILURE_LOCAL_WRITE)  # (fork)
            logger.error("file write failed", path=str(dest), error=str(e))
            task_issues.warn("下载的文件写不进磁盘", dest.name, e)  # (fork)
            return False
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError as e:
                logger.warning("temp file cleanup failed", path=str(tmp), error=str(e))

    # (fork)
    async def _stream_to_file(
        self,
        url: str,
        # (fork)
        tmp: Path,
        *,
        use_proxy: bool,
        egress: EgressPolicy | None,
        max_bytes: int | None,
        reject_final_url: Callable[[str], bool] | None,
        status_out: list[int] | None = None,
        failure_out: list[str] | None = None,
        info_out: list[RemoteInfo] | None = None,
        fail_fast_statuses: frozenset[int] | None = None,  # (fork)
        retry_after_out: list[float] | None = None,  # (fork)
    ) -> _StreamResult | None:
        written = 0
        expected: int | None = None
        validator: str | None = None
        encoded = False
        resumes = 0
        checked = False
        negotiated: int | None = None
        info: RemoteInfo | None = None
        while True:
            # 编码流 (Content-Encoding) 的续传位置与已写的解码字节对不上, 只能重来.
            resuming = written > 0 and not encoded
            if written > 0 and encoded:
                logger.warning("encoded stream, restarting download", url=url, had=written)
                written = 0
            headers: dict[str, str] | None = None
            if resuming:
                headers = {"Range": f"bytes={written}-"}
                if validator:
                    headers["If-Range"] = validator
            try:
                resp = await self.request(
                    "GET",
                    url,
                    headers=headers,
                    use_proxy=use_proxy,
                    egress=egress,
                    stream=True,
                    for_download=True,
                    fail_fast_statuses=fail_fast_statuses,  # (fork)
                    stop_before_redirect=reject_final_url,  # (fork) 重定向到占位图时不去请求占位图
                )
            except RequestError as e:
                status = e.failure.status if e.failure else None
                # (fork) 404 / 410 是上游下架或没有这个文件 (如 DMM 预告片的某档画质), 是预期结果, 不记 ERROR (Q220); 429 等真失败照旧.
                log = logger.warning if status in _DOWNLOAD_NOT_FOUND_STATUSES else logger.error
                log("download failed", url=url, status=status, reason=e.reason, error=e.message)
                if status_out is not None and e.failure is not None and e.failure.status is not None:
                    status_out.append(e.failure.status)
                # (fork)
                if retry_after_out is not None and e.failure is not None and e.failure.retry_after is not None:
                    retry_after_out.append(e.failure.retry_after)
                if failure_out is not None and e.failure is not None and e.failure.permanent:
                    failure_out.append(FAILURE_PERMANENT)
                return None
            except _SkippedRequest as e:  # (fork) Q412: 账号停用 / 预算用完, 请求没发出, 按下载失败 (瞬时) 返回
                logger.info("download skipped", url=url, reason=e.reason, detail=e.detail)
                return None

            interrupted: CurlError | None = None
            try:
                if not checked:
                    checked = True
                    if reject_final_url is not None:
                        location = resp.headers.get("Location") if resp.status_code in _REDIRECT_STATUSES else None
                        # (fork) egress 路径下被拒的重定向目标没有被跟随, 应答就是那个 3xx: 按 Location 判拒.
                        final = urljoin(url, location) if location else (str(resp.url) if resp.url else url)
                        if reject_final_url(final):
                            return None
                negotiated = resp.http_version
                partial = resp.status_code == 206
                if resuming and partial:
                    resumed_at, total = _content_range(resp)
                    if resumed_at != written or (expected is not None and total != expected):
                        logger.error(
                            "resume range mismatch",
                            url=url,
                            expected_offset=written,
                            got_offset=resumed_at,
                            expected_total=expected,
                            got_total=total,
                        )
                        if failure_out is not None:
                            failure_out.append(FAILURE_LENGTH)  # (fork)
                        return None
                    if expected is None:
                        # 首次应答没给长度: 用续传应答的总长补上, 让末尾的长度校验生效.
                        expected = total
                else:
                    if resuming:
                        logger.warning("range ignored, restarting download", url=url, status=resp.status_code)
                    written = 0
                    encoded = bool(resp.headers.get("Content-Encoding"))
                    validator = _validator(resp)
                    expected = _expected_size(resp, 0)
                    info = remote_info(resp, url)
                try:
                    async with aiofiles.open(tmp, "ab" if written else "wb") as f:
                        try:
                            async for chunk in resp.aiter_content():
                                written += len(chunk)
                                if max_bytes is not None and written > max_bytes:
                                    logger.error("download exceeds size cap", url=url, bytes=written, cap=max_bytes)
                                    if failure_out is not None:
                                        failure_out.append(FAILURE_SIZE_CAP)
                                    return None
                                try:
                                    await f.write(chunk)
                                except OSError as e:
                                    logger.error("file write failed", path=str(tmp), error=str(e))
                                    task_issues.warn("下载的文件写不进磁盘", tmp.name, e)  # (fork)
                                    if failure_out is not None:
                                        failure_out.append(FAILURE_LOCAL_WRITE)  # (fork)
                                    return None
                        except CurlError as e:
                            # curl 的读流异常 (超时 / 断连 / 读不全) 同时是 OSError 子类, 须先于写盘错误判定.
                            interrupted = e
                except OSError as e:
                    logger.error("file write failed", path=str(tmp), error=str(e))
                    task_issues.warn("下载的文件写不进磁盘", tmp.name, e)  # (fork)
                    if failure_out is not None:
                        failure_out.append(FAILURE_LOCAL_WRITE)  # (fork)
                    return None
                except Exception as e:
                    logger.error("download stream failed", url=url, error=f"{type(e).__name__}: {e}")
                    return None
            finally:
                await self._close(resp)

            if expected is not None and written > expected:
                logger.error("download length mismatch", url=url, expected=expected, got=written)
                if failure_out is not None:
                    failure_out.append(FAILURE_LENGTH)  # (fork)
                return None
            if expected == written or (expected is None and interrupted is None):
                if info_out is not None and info is not None:
                    info_out.append(info)
                return _StreamResult(written, resumes, negotiated)

            resumes += 1
            reason = f"{type(interrupted).__name__}: {interrupted}" if interrupted else "short body"
            if resumes > _MAX_RESUMES:
                logger.error("download stream failed", url=url, written=written, expected=expected, error=reason)
                if failure_out is not None and interrupted is None:
                    failure_out.append(FAILURE_LENGTH)  # (fork) 每次都正常收完却不够长
                return None
            logger.warning("download interrupted, resuming", url=url, written=written, expected=expected, error=reason)
            await asyncio.sleep(random.uniform(1, 2))

    async def close(self) -> None:
        # (fork)
        for session in (self._session, self._h1_session):
            try:
                await session.close()
            except Exception as e:
                logger.debug("session close error (ignored)", error=str(e))
