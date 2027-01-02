"""(fork) 代理池: 按站点把直连 HTTP 请求分到多个出口, 并跟踪出口的限速冷却与连通性.

契约见 ``docs/dev/proxy-pool.md``. 组成:

- ``ExitSpec`` / ``SitePlan``: 出口与某个站点 (host) 的用法, 由 ``ExitRouter.from_config`` 从设置展开;
- ``ExitHealth``: 出口 × host 的 429 冷却、出口整体不可达的标记; 会话级对象, 热重载重建 ``WebClient`` 时保留;
- ``ExitRouter`` / ``ExitLease``: ``WebClient._send`` 每次尝试开头 ``begin`` 取得出口, 结束时 ``ok`` / ``failed`` 回报;
- ``pin_exit``: 存档门 (``crawlers/archive_pool.py``) 自己选出口时指定, ``WebClient`` 不再换.

日志只写出口名, 不写代理地址 (地址里可能带凭据).
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
import time
from collections.abc import AsyncGenerator, Callable, Generator, Iterable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

import httpx2 as httpx
import structlog
from curl_cffi import CurlError

from ..account_keys import SITES_WITH_ACCOUNTS, account_key, split_account_key
from ..concurrency.priority import PrioritySemaphore
from ..crawlers.queue_clock import queue_wait, queued_semaphore
from ..enums import CLEARANCE_SITES, SITES_WITHOUT_EXIT_SCOPE
from ..live_setting import live
from .errors import FailureKind, FailureReason, RequestFailure
from .exit_errors import ExitsUnavailable
from .http import DOMAIN_KEY_PREFIX, HostPace
from .limiter_book import LIMITER_BOOK_KEY, LimiterBook
from .original_route import note_exit_use
from .site_session import bound_session

if TYPE_CHECKING:
    from collections.abc import Mapping

    from ..config.manager import HotSettings, NetworkConfig, SiteConfig
    from .http import RateLimiters, SpacedLimiter

logger = structlog.get_logger()

EXIT_DIRECT = "direct"
EXIT_GLOBAL = "global"
POOL_TOKEN = "@pool"
EXIT_SITE = "site"
"""(fork) 多账号站的主账号用站点「专用代理」(不在池里) 时, 给它的临时出口名."""

ALL_COOLING_WAIT_MAX = 30.0
"""``WebClient`` 路径: 全部出口都在冷却 / 不可达时, 最早恢复在这么多秒内就等, 否则立即抛 ``exits_cooling``."""
COOL_LADDER: tuple[float, ...] = (30.0, 60.0, 120.0, 300.0, 600.0)
"""连续 429 且没带 ``Retry-After`` 时的冷却秒数, 依次递增, 到头后沿用最后一档."""
COOL_MAX = 3600.0
"""``Retry-After`` 再大, 冷却也封顶 (秒)."""
BLOCK_LADDER: tuple[float, ...] = (3600.0, 7200.0, 14400.0)
"""(fork) 多出口、非粘性的站点在某出口上遇到 Cloudflare 质询: 该出口组在这个 host 上暂停这么多秒 (连续再遇到升档), 请求换别的出口."""
REJECT_LADDER: tuple[float, ...] = (600.0, 1800.0, 3600.0)
"""(fork) 多出口、非粘性的站点在某出口上连续被拒 (403 / 406, 没有质询特征) 而别的出口成功过: 该出口组在这个 host 上暂停这么多秒 (再被拒升档)."""
REJECT_OTHER_OK_WINDOW = 1800.0
"""「别的出口成功过」只认这么多秒以内的成功 (更早的成功不能证明站点现在对别的出口放行)."""
REJECT_THRESHOLD = 3
"""连续被拒多少次 (中间没有成功) 才暂停出口: 单次 403 可能只是这个指纹 / 这个请求的事 (换指纹会先试)."""
PAUSE_LADDER: tuple[float, ...] = (600.0, 1800.0, 3600.0)
"""整站暂停 (``ExitHealth.pause_host``) 没有 ``Retry-After`` 时的秒数, 连续再暂停升档."""
PAUSE_FORGET_S = 3600.0
"""上次整站暂停结束后这么久没有再暂停, 升档重新算."""
DOWN_LADDER: tuple[float, ...] = (60.0, 300.0)
"""出口连不上时的不可达标记秒数 (连续再失败升到下一档)."""
MAX_FAILOVERS = 3
"""单次请求最多换几次出口 (再受 ``len(exits) - 1`` 限制)."""

RECHECK_QUIET_S = 1800.0
"""(fork) 换出口核对发现两个出口都被拒 (不是出口的事) 之后, 这么多秒内该 host 不再核对."""
_CURL_CONNECT_CODES = frozenset({5, 7, 97})
"""libcurl: 解析不了代理 (5) / 连不上 (7) / 代理握手失败 (97)."""
_CURL_TIMEOUT_CODE = 28
_REJECT_STATUSES = frozenset({403, 406})
_ANSWERED_STATUSES = frozenset({404, 410})
"""(fork) 换出口核对时, 除成功外算「站点对这个 IP 正常应答」的状态码."""

type Scope = Literal["site", "exit"]


@dataclass(frozen=True, slots=True)
class ExitSpec:
    """一个出口. ``proxy`` 为 ``None`` 表示直连; ``group`` 相同的出口共用一个公网 IP (限速与冷却合并计算)."""

    name: str
    proxy: str | None = field(repr=False)
    region: str
    group: str
    key: str
    max_concurrency: int | None = None
    node: str | None = None
    """Surfshark 节点的短名 (``surfshark_line.py``); 其它出口为空."""


@dataclass(frozen=True, slots=True)
class SitePlan:
    """某个 host 的出口用法 (多个站点共用 host 时已合并). ``rate`` / ``jitter`` / ``host_concurrency`` 是站点的限速设置,
    ``scope="exit"`` 时每个 (host, 出口组) 各按它建一份限速器与并发名额."""

    sites: tuple[str, ...]
    exits: tuple[ExitSpec, ...]
    scope: Scope
    sticky: bool
    rate: float = 2.0
    jitter: float = 0.0
    host_concurrency: int | None = None
    accounts: bool = False
    """(fork) 多账号站的计划: ``exits`` 第一个是主账号的出口, 其余是各账号的; 请求只走绑定账号的出口 (没绑定走主账号的), 不换出口."""

    def is_primary(self, spec: ExitSpec) -> bool:
        """主账号的出口, 或与它同一个公网 IP."""
        return spec.group == self.exits[0].group

    @property
    def max_failovers(self) -> int:
        return min(len(self.exits) - 1, MAX_FAILOVERS)


def exit_key(name: str, proxy: str | None) -> str:
    """出口的稳定标识: 名字 + 地址的短摘要 (改了地址就是另一个出口, 旧的冷却记录不沿用); 摘要不可逆, 不泄露地址."""
    if proxy is None:
        return name
    return f"{name}-{hashlib.sha1(proxy.encode(), usedforsecurity=False).hexdigest()[:8]}"


def _proxy_address(url: str) -> str:
    """(fork) 代理的「主机 + 端口」; 账号密码与协议都不参与 (mixed-port 在同一端口上同时接 http 与 socks). 没写端口按协议补默认
    (https 443, 其余 1080, 同 curl). ``localhost`` 与 ``127.0.0.1`` 是同一台. 端口写错 (设置校验不查端口) 时退回去掉账号密码的
    原文参与归组, 不抛出: 归组在每次建网络栈时跑, 抛出会让程序起不来."""
    parts = urlsplit(url if "://" in url else f"http://{url}")
    try:
        port = parts.port
    except ValueError:
        return parts.netloc.rpartition("@")[2].lower()
    host = (parts.hostname or "").lower()
    if port is None:
        port = 443 if parts.scheme.lower() == "https" else 1080
    return f"{'127.0.0.1' if host == 'localhost' else host}:{port}"


def _down_key(spec: ExitSpec) -> str:
    """(fork) 不可达标记按什么记: 代理地址 (同一地址起几个名字时, 一个连不上就都算); 直连按出口键."""
    return spec.key if spec.proxy is None else _proxy_address(spec.proxy)


def _shared_groups(network: NetworkConfig) -> dict[str, str]:
    """(fork) 代理地址 → 池里给这个地址显式填的出口分组 (几个都填了取先列的)."""
    shared: dict[str, str] = {}
    first: dict[str, str] = {}  # 地址 → 先列的那个出口名
    for name, cfg in network.proxy_exits.items():
        if cfg.enabled and cfg.egress_group:
            address, group = _proxy_address(cfg.url), f"g:{cfg.egress_group}"
            if shared.setdefault(address, group) != group:
                logger.warning("proxy exit same address in different groups", exit=name, other=first[address])
            first.setdefault(address, name)
    return shared


def _address_group(proxy: str | None, shared: Mapping[str, str]) -> str:
    """(fork, Q485) 没填出口分组时按实际代理地址归组: 同一个地址起几个名字 (含全局代理、站点专用代理) 是同一个公网 IP,
    限速与冷却合并计算. 没有代理就是直连."""
    if not proxy:
        return EXIT_DIRECT
    address = _proxy_address(proxy)
    return shared.get(address) or f"a:{hashlib.sha1(address.encode(), usedforsecurity=False).hexdigest()[:8]}"


# ---- 健康状态 ----


@dataclass(slots=True)
class _Streak:
    until: float = 0.0
    count: int = 0


class ExitHealth:
    """出口 × host 的限速冷却与不可达标记. 冷却按 (``ExitSpec.group``, host) 记 (同一公网 IP 合并), 不可达按 (代理地址, host) 记 (同一地址起几个名字时一起算).

    会话级: ``AppRuntime`` 持有, 热重载重建网络栈时原样传入, 冷却记录跨重建保留. 时钟可注入 (测试用).
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._cool: dict[tuple[str, str], _Streak] = {}
        self._down: dict[tuple[str, str], _Streak] = {}
        self._rejects: dict[tuple[str, str], int] = {}
        self._reject_rungs: dict[
            tuple[str, str], int
        ] = {}  # 被拒暂停的升档计数, 与 429 / 质询的 ``_Streak.count`` 分开
        self._ok_at: dict[tuple[str, str], float] = {}
        self._blocked_rungs: dict[tuple[str, str], int] = {}  # (fork) 经换出口核对证实被拒的升档计数
        self._blocked_until: dict[tuple[str, str], float] = {}  # (fork) 按核对结果暂停到什么时刻
        self._refused_all: dict[str, float] = {}  # (fork) host → 核对发现两个出口都被拒的时刻
        self._pauses: dict[str, _Streak] = {}  # host → 整站暂停, 与出口无关
        self._paused_sites: dict[str, tuple[str, ...]] = {}  # host → 因此不能请求的来源
        self._limited: dict[str, dict[str, float]] = {}  # (fork) host → 出口组 → 最近一次 429 / 人机验证
        self._specs: dict[str, ExitSpec] = {}
        self._notes: dict[str, str] = {}
        self._extras: dict[str, Any] = {}

    def extra[T](self, name: str, factory: Callable[[], T]) -> T:
        """挂在健康状态上的会话级附属对象 (存档门池): 同名只建一次, 随 ``ExitHealth`` 一起跨重建保留."""
        if name not in self._extras:
            self._extras[name] = factory()
        return self._extras[name]

    def remember(self, spec: ExitSpec) -> None:
        self._specs[spec.key] = spec

    def retain(self, specs: Iterable[ExitSpec]) -> None:
        """重载设置后只保留当前路由还在用的出口: 改了地址 (key 变) 或删掉的出口, 它们的状态行与冷却 / 不可达记录一并丢掉."""
        keep = {spec.key: spec for spec in specs}
        groups = {spec.group for spec in keep.values()}
        self._specs = keep
        self._cool = {k: v for k, v in self._cool.items() if k[0] in groups}
        addresses = {_down_key(spec) for spec in keep.values()}
        self._down = {k: v for k, v in self._down.items() if k[0] in addresses}
        self._rejects = {k: v for k, v in self._rejects.items() if k[0] in groups}
        self._reject_rungs = {k: v for k, v in self._reject_rungs.items() if k[0] in groups}
        self._ok_at = {k: v for k, v in self._ok_at.items() if k[0] in groups}
        self._blocked_rungs = {k: v for k, v in self._blocked_rungs.items() if k[0] in groups}
        self._blocked_until = {k: v for k, v in self._blocked_until.items() if k[0] in groups}
        self._notes = {k: v for k, v in self._notes.items() if k in keep}

    def ready_in(self, group: str, host: str) -> float:
        """该出口组在 host 上还要冷却多少秒 (含整站暂停); 0 = 可用."""
        entry = self._cool.get((group, host))
        cooling = max(0.0, entry.until - self.clock()) if entry is not None else 0.0
        return max(cooling, self.paused_in(host))

    def pause_host(self, host: str, retry_after: float | None, sites: Iterable[str] = ()) -> float:
        """整站暂停: 任何出口都不再请求 host. 有 ``Retry-After`` 按它 (封顶 ``COOL_MAX``), 否则走 ``PAUSE_LADDER``. 返回还要暂停多少秒.
        已在暂停中时不升档: 同时发出的请求会陆续失败. ``sites``: 因此不能请求的来源, 见 ``paused_sites``."""
        self._paused_sites[host] = tuple(sites)
        now = self.clock()
        entry = self._pauses.setdefault(host, _Streak())
        if entry.until > now:
            return entry.until - now
        if now - entry.until > PAUSE_FORGET_S:
            entry.count = 0
        if retry_after is not None and retry_after > 0:
            seconds = min(retry_after, COOL_MAX)
        else:
            seconds = PAUSE_LADDER[min(entry.count, len(PAUSE_LADDER) - 1)]
        entry.count += 1
        entry.until = now + seconds
        return seconds

    def note_limited(self, group: str, host: str) -> int:
        """(fork) 记下出口组在 host 上收到 429 或人机验证, 返回 ``SEVERAL_IPS_WINDOW`` 内这样的出口组数."""
        now = self.clock()
        seen = {g: at for g, at in self._limited.get(host, {}).items() if now - at <= SEVERAL_IPS_WINDOW}
        seen[group] = now
        self._limited[host] = seen
        return len(seen)

    def forget_limited(self, host: str) -> None:
        """(fork) 整站暂停后重新计数: 暂停结束时一个出口受限不该立刻又停."""
        self._limited.pop(host, None)

    def paused_in(self, host: str) -> float:
        """host 还要整站暂停多少秒; 0 = 没有暂停."""
        entry = self._pauses.get(host)
        return max(0.0, entry.until - self.clock()) if entry is not None else 0.0

    def paused_hosts(self) -> dict[str, float]:
        """正在整站暂停的 host → 剩余秒数."""
        return {host: left for host in self._pauses if (left := self.paused_in(host)) > 0}

    def paused_sites(self) -> frozenset[str]:
        """因整站暂停而不能请求的来源."""
        return frozenset(site for host in self.paused_hosts() for site in self._paused_sites.get(host, ()))

    def down_in(self, spec: ExitSpec, host: str) -> float:
        """该出口在 host 上还要标记不可达多少秒; 0 = 未标记. 按 (地址, host) 记: 一个 host 的隧道失败不连累别的 host."""
        entry = self._down.get((_down_key(spec), host))
        return max(0.0, entry.until - self.clock()) if entry is not None else 0.0

    def available_in(self, spec: ExitSpec, host: str) -> float:
        """出口在 host 上最早可用的等待秒数 (取冷却与不可达的较大者)."""
        return max(self.ready_in(spec.group, host), self.down_in(spec, host))

    def cool(
        self,
        spec: ExitSpec,
        host: str,
        retry_after: float | None,
        *,
        ladder: tuple[float, ...] = COOL_LADDER,
        cap: float = COOL_MAX,
        note: str = "429",
    ) -> float:
        """记一次 429 (或质询, ``note`` 区分): 冷却该出口组 × host. 有 ``Retry-After`` 按它, 否则按连续次数走 ``ladder``; 都封顶 ``cap``.
        返回冷却秒数."""
        self.remember(spec)
        entry = self._cool.setdefault((spec.group, host), _Streak())
        if retry_after is not None and retry_after > 0:
            seconds = retry_after
        else:
            seconds = ladder[min(entry.count, len(ladder) - 1)]
        seconds = min(seconds, cap)
        entry.count += 1
        entry.until = max(entry.until, self.clock() + seconds)
        self._notes[spec.key] = f"{note} @ {host}"
        return seconds

    def mark_down(self, spec: ExitSpec, host: str) -> float:
        """出口在 host 上连不上: 标记不可达, 连续再失败时间升档. 返回标记秒数. 直连 (无代理地址) 不标记, 返回 0."""
        if spec.proxy is None:
            return 0.0
        self.remember(spec)
        entry = self._down.setdefault((_down_key(spec), host), _Streak())
        seconds = DOWN_LADDER[min(entry.count, len(DOWN_LADDER) - 1)]
        entry.count += 1
        entry.until = self.clock() + seconds
        self._notes[spec.key] = f"connect failed @ {host}"
        return seconds

    def succeed(self, spec: ExitSpec, host: str) -> None:
        """成功一次: 清掉连续计数 (进行中的冷却照常到期); 出口的不可达标记一并解除."""
        entry = self._cool.get((spec.group, host))
        if entry is not None:
            entry.count = 0
        self._rejects.pop((spec.group, host), None)
        self._reject_rungs.pop((spec.group, host), None)
        self._blocked_rungs.pop((spec.group, host), None)
        self._blocked_until.pop((spec.group, host), None)
        self._ok_at[(spec.group, host)] = self.clock()
        if (down := (_down_key(spec), host)) in self._down:
            del self._down[down]
            self._notes.pop(spec.key, None)

    def reject(self, spec: ExitSpec, host: str, others: Iterable[ExitSpec]) -> float | None:
        """记一次站点拒绝 (403 / 406, 没有质询特征). 连续达到 ``REJECT_THRESHOLD`` 次、且 ``others`` 里有一个出口在这个 host 上成功过
        并且现在可用时, 暂停该出口组 × host (``REJECT_LADDER`` 升档) 并返回暂停秒数; 其余情况只计数、返回 ``None`` (维持现状)."""
        key = (spec.group, host)
        if self._blocked_until.get(key, 0.0) > self.clock():
            return None  # (fork) 已按核对结果暂停: 迟到的 403 不计数, 否则到期后短档熔断会抢在核对前面
        count = self._rejects.get(key, 0) + 1
        self._rejects[key] = count
        if count < REJECT_THRESHOLD:
            return None
        now = self.clock()
        mine = self._ok_at.get(key, float("-inf"))
        if not any(
            o.group != spec.group
            and (o.group, host) in self._ok_at
            and self._ok_at[(o.group, host)] >= mine
            and now - self._ok_at[(o.group, host)] <= REJECT_OTHER_OK_WINDOW
            and self.available_in(o, host) <= 0
            for o in others
        ):
            return None
        remaining = self.ready_in(spec.group, host)
        if remaining > 0:  # 已在暂停中 (同时发出的请求陆续回 403): 不再升档, 只告诉调用方换出口
            return remaining
        self.remember(spec)
        rung = self._reject_rungs.get(key, 0)
        seconds = REJECT_LADDER[min(rung, len(REJECT_LADDER) - 1)]
        self._reject_rungs[key] = rung + 1
        entry = self._cool.setdefault(key, _Streak())
        entry.until = max(entry.until, now + seconds)
        self._notes[spec.key] = f"rejected @ {host}"
        return seconds

    def block_rejected(self, spec: ExitSpec, host: str) -> float | None:
        """(fork) 换出口核对证实只有这个出口被拒: 按 ``BLOCK_LADDER`` 暂停该出口组 × host, 返回暂停秒数.
        已按核对结果暂停中 (同时发出的请求陆续核对完) 时不升档, 返回 ``None``; 别的原因的较短暂停 (如短档熔断) 延长到这一档.
        连续被拒的计数与短档的升档一并清掉: 这个出口之后归这条规则管."""
        key = (spec.group, host)
        if self._blocked_until.get(key, 0.0) > self.clock():
            return None
        self._rejects.pop(key, None)
        self._reject_rungs.pop(key, None)
        self.remember(spec)
        rung = self._blocked_rungs.get(key, 0)
        seconds = BLOCK_LADDER[min(rung, len(BLOCK_LADDER) - 1)]
        self._blocked_rungs[key] = rung + 1
        entry = self._cool.setdefault(key, _Streak())
        entry.until = max(entry.until, self.clock() + seconds)
        self._blocked_until[key] = entry.until
        self._notes[spec.key] = f"rejected @ {host}"
        return seconds

    def note_refused_everywhere(self, host: str) -> None:
        """(fork) 核对用的另一个出口也被拒: 记下时间."""
        self._refused_all[host] = self.clock()

    def refused_everywhere(self, host: str) -> bool:
        """(fork) 最近 ``RECHECK_QUIET_S`` 秒内有过「两个出口都被拒」."""
        at = self._refused_all.get(host)
        return at is not None and self.clock() - at < RECHECK_QUIET_S

    def rejects(self, spec: ExitSpec, host: str) -> int:
        """该出口组在 host 上当前连续被拒次数."""
        return self._rejects.get((spec.group, host), 0)

    def snapshot(self) -> list[dict[str, Any]]:
        """脱敏快照 (只有出口名、host 与剩余秒数, 不含地址), 供状态接口与日志."""
        now = self.clock()
        rows: list[dict[str, Any]] = []
        for key, spec in sorted(self._specs.items(), key=lambda kv: kv[1].name):
            cooling = {
                host: round(entry.until - now, 1)
                for (group, host), entry in self._cool.items()
                if group == spec.group and entry.until > now
            }
            down_s = max((self.down_in(spec, host) for (k, host) in self._down if k == _down_key(spec)), default=0.0)
            rows.append(
                {
                    "name": spec.name,
                    "down_s": round(down_s, 1),
                    "cooling": cooling,
                    "note": self._notes.get(key),
                }
            )
        return rows


# ---- 出口选择 ----

DIRECT_EXIT = ExitSpec(EXIT_DIRECT, None, "unknown", EXIT_DIRECT, EXIT_DIRECT)
"""直连出口."""

_PIN: ContextVar[ExitSpec | None] = ContextVar("amane_pinned_exit", default=None)


@contextmanager
def pin_exit(spec: ExitSpec) -> Generator[None]:
    """块内发出的请求固定走 ``spec``: ``WebClient`` 不再按池选择、不换出口、不记 429 冷却 (由调用方自己管, 见存档门)."""
    token = _PIN.set(spec)
    try:
        yield
    finally:
        _PIN.reset(token)


def pinned_exit() -> ExitSpec | None:
    """当前上下文里 ``pin_exit`` 指定的出口 (没有就 ``None``)."""
    return _PIN.get()


def _is_connect_failure(error: BaseException) -> bool:
    """出口本身连不上 (解析 / 连接 / 代理握手失败, 或连接代理阶段超时); 目标站点的失败 (含经代理的隧道超时) 不算.
    超时 (28) 只有消息明确是「连接超时」时才算: 隧道建立 (``CONNECT``) 超时是目标站点慢, 不归咎出口."""
    if not isinstance(error, CurlError):
        return False
    code = error.code
    if code in _CURL_CONNECT_CODES:
        return True
    if code != _CURL_TIMEOUT_CODE:
        return False
    text = str(error).lower()
    return "connection timed out" in text and "connect aborted" not in text


def _cooling_error(host: str, wait: float, *, down: bool) -> ExitsUnavailable:
    url = f"https://{host}/"
    if down:
        return ExitsUnavailable(url, RequestFailure(kind=FailureKind.CURL, message="exits_down", retry_after=wait))
    failure = RequestFailure(
        kind=FailureKind.HTTP_STATUS,
        status=429,
        message="exits_cooling",
        reason=FailureReason.RATE_LIMITED,
        retry_after=wait,
    )
    return ExitsUnavailable(url, failure)


@dataclass(frozen=True, slots=True)
class HostLimits:
    """(fork) 一个主机上叠加的几层限速 (依据见 ``docs/dev/proxy-pool.md``「限速的层次」). 账号与 API key 的限额不在这里: 那些站不分 IP."""

    interval: float
    """同一个 IP 相邻两次发出请求的最小间隔 (秒)."""
    sources: tuple[str, ...]
    """请求这个主机的来源, 整站暂停时一起停."""
    single_flight: bool = False
    """按出口各算时, 每个 IP 同时在途最多一个请求."""
    total_multiple: float | None = None
    """使用 Surfshark 节点时, 整站合计最多是单个 IP 的几倍 (与设置的 ``total_multiple`` 取小); ``None`` = 只看设置."""
    pause_all: bool = False
    """``SEVERAL_IPS_WINDOW`` 内有 ``SEVERAL_IPS`` 个出口组收到 429 或人机验证时整站暂停."""
    max_new_blocked: int | None = None
    """接连这么多个没成功过的 Surfshark 节点第一次请求就被拦 (人机验证或 403), 一段时间内不再为这个站换新节点
    (``surfshark_line.NO_NEW_S``); ``None`` = 不限."""


_SEESAAWIKI_SITES = ("sougouwiki", "sougouwiki_film", "avwiki_perfect")  # (fork) 共用 seesaawiki.jp 的来源
HOST_LIMITS: Mapping[str, HostLimits] = {
    "www.minnano-av.com": HostLimits(
        6.0, ("minnano", "minnano_film"), total_multiple=4.0, pause_all=True, max_new_blocked=6
    ),
    "seesaawiki.jp": HostLimits(5.0, _SEESAAWIKI_SITES, single_flight=True, pause_all=True),
}
"""(fork) 主机 → 限速层次. 没有登记的主机只按站点设置限速."""
SEVERAL_IPS = 2
SEVERAL_IPS_WINDOW = 600.0
_IMAGE_PATH = re.compile(r"\.(?:jpe?g|png|gif|webp)$", re.IGNORECASE)


def missing_image(host: str | None, url: str, status: int | None, challenged: bool) -> bool:
    """(fork) 登记了限速层次的主机上图片回 403: 图片与页面同主机, 缺图也回 403, 与出口和指纹无关."""
    if status != 403 or challenged or host not in HOST_LIMITS:
        return False
    return _IMAGE_PATH.search(urlsplit(url).path) is not None


EXIT_PACED_HOSTS: Mapping[str, float] = {host: limits.interval for host, limits in HOST_LIMITS.items()}
"""(fork) 主机门 (``crawlers/host_gate.py``) 按出口各算间隔的主机 → 同一个 IP 相邻两次发出请求的最小间隔 (秒). 站点按出口限速且有几个出口能用时,
各个出口的请求可以同时进行, 每个 IP 仍不快过这个间隔; 其余主机整站一个一个来."""
# (fork, Q576) 设置里能改的那几项: 主机 -> (间隔字段, 整站倍数字段)
_LIMIT_SETTINGS = {
    "www.minnano-av.com": ("network.minnano_interval_seconds", "network.minnano_total_multiple"),
    "seesaawiki.jp": ("network.seesaawiki_interval_seconds", None),
}


def host_interval(host: str, constant: float) -> float:
    """(fork, Q576) ``host`` 的每 IP 间隔: 有设置项的按设置, 否则是调用方给的 ``constant``."""
    fields = _LIMIT_SETTINGS.get(host)
    return live(fields[0], constant) if fields else constant


def host_limits(host: str) -> HostLimits | None:
    """(fork, Q576) ``HOST_LIMITS`` 里这个主机现在生效的限速层次 (按设置)."""
    limits = HOST_LIMITS.get(host)
    if limits is None or host not in _LIMIT_SETTINGS:
        return limits
    interval_field, multiple_field = _LIMIT_SETTINGS[host]
    multiple = limits.total_multiple
    if multiple_field is not None:
        multiple = live(multiple_field, multiple)
    return replace(limits, interval=live(interval_field, limits.interval), total_multiple=multiple)


EXIT_SINGLE_FLIGHT_HOSTS = frozenset(host for host, limits in HOST_LIMITS.items() if limits.single_flight)
"""(fork) 按出口各算时, 每个 IP 同时在途最多一个请求的主机."""
DIRECT_AND_DEFAULT_SITES: Mapping[str, tuple[str, ...]] = {"seesaawiki.jp": _SEESAAWIKI_SITES}
"""(fork) 主机 → 共用它的来源. 这些站没有账号, 按 IP 限速 (用户 12-17: 几个 IP 就能并行), 直连也能用; 可其中有的默认关着「使用代理」,
按通常规则整个主机不加默认出口, 只剩直连一个 IP. 所以只要它们都没自己配出口 / 专用代理 / cookie, 这个主机就走直连加 ``network.default_exits``."""
ACCOUNT_EXITS_KEY = "account_exits"
"""(fork) ``ExitHealth.extra`` 里多账号站各账号现在的出口 (会话键 → 出口 key) 的名字."""


class ExitLease:
    """一次尝试占用的出口. ``WebClient._send`` 用法: ``begin`` → ``slot`` / ``permit`` → 发请求 → ``ok`` 或 ``failed`` → ``release``."""

    def __init__(self, router: ExitRouter, plan: SitePlan, spec: ExitSpec, host: str, *, pinned: bool) -> None:
        self.router = router
        self.plan = plan
        self.spec = spec
        self.host = host
        self.pinned = pinned
        self.url = ""
        """这次请求的网址 (多账号站按不同网址数连续被拒)."""
        self.checked = False
        """(fork) 本次请求已经做过换出口核对 (随 ``begin(after=)`` 传给下一次尝试)."""
        self.recheck = False
        """(fork) 这个出口回了 403 / 406, 下一次尝试要换别的出口组核对."""
        self.accused: ExitSpec | None = None
        """(fork) 本次尝试在核对的出口 (它刚拒绝过同一个请求)."""
        self.fingerprint: str | None = None
        """(fork) 本次尝试用的 TLS 指纹."""
        self.accused_fingerprint: str | None = None
        """(fork) ``accused`` 被拒那次用的指纹."""
        self.exonerated = False
        """(fork) 本次请求核对过且两个出口都被拒: 之后的 403 / 406 不算在出口头上."""
        self.halted = False
        """(fork) 本次失败使整站暂停 (或收到应答时已在暂停): 不换出口."""
        self._released = False

    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def proxy(self) -> str | None:
        return self.spec.proxy

    @property
    def _comparable(self) -> bool:
        """(fork) 本次是核对, 且与被核对那次同一个指纹 (别的请求可能中途换了指纹, 那样两次没法比)."""
        return self.accused is not None and self.fingerprint == self.accused_fingerprint

    @property
    def can_mark_down(self) -> bool:
        """只有真代理、且计划里还有别的出口可换时才记不可达; 直连永远不标, 单出口保持原来的重试次数 (钉住的请求同样)."""
        return self.spec.proxy is not None and len(self.plan.exits) > 1

    @property
    def rotates_fingerprint(self) -> bool:
        """遇到质询时是否先在这个出口上换 TLS 指纹再试."""
        return True

    def slot(self) -> AbstractAsyncContextManager[None]:
        """并发名额: 站点 (或 站点 × 出口组) 的名额, 再加出口自己的合计上限; 等待记进排队时间."""
        return self.router.slot(self)

    async def permit(self) -> None:
        """限速许可: ``scope=site`` 取整站的限速器, ``scope=exit`` 取本出口组的."""
        await self.router.limiter(self).acquire()

    def confirm(self) -> None:
        """马上要发出时再核对一次: 排队期间设置里给账号换了出口就不发 (见 ``ExitRouter._bound_exit``);
        (fork) 排队期间整站暂停了也不发."""
        self.router.ensure_not_halted(self.host)
        if self.plan.accounts:
            self.router.bound_exit(self.host)

    def ok(self) -> None:
        self.router.health.succeed(self.spec, self.host)
        if self._comparable:  # (fork) 别的出口成功了: 原出口确实被拒
            self._confirm_rejected()
        if self.plan.accounts:
            self.router.rejected_urls.pop((self.spec.group, self.host), None)
        self.router.note_active(self)

    def failed(
        self,
        *,
        status: int | None = None,
        error: BaseException | None = None,
        retry_after: float | None = None,
        owns_429: bool = False,
        challenged: bool = False,
        fingerprint_trial: bool = False,
    ) -> bool:
        """记一次失败, 返回是否应换出口重发 (不占重试预算).

        - 出口连不上 (``can_mark_down``: 真代理且计划里不止一个出口): 按 (出口, host) 标记不可达并换 (粘性也换); 指定了出口
          (``pin_exit``) 的只标记不换. 直连与单出口不标记, 照原重试.
        - 429: ``owns_429`` (调用方把 429 列进 ``fail_fast_statuses``, 自己按节奏退避) 或指定了出口时只放行; 否则冷却该出口 × host,
          非粘性换下一个, 粘性不换 (沿用原重试路径, 下次 ``begin`` 会等冷却结束).
        - Cloudflare 质询 (``challenged``): 计划里有多个出口且非粘性时, 该出口组在这个 host 上按 ``BLOCK_LADDER`` 暂停 (1 小时起) 并换出口;
          粘性 (账号站、登录态) 与单出口不暂停, 照原路径交给浏览器 / solver.
        - 没有质询特征的 403 / 406 (``fingerprint_trial``: 正在换指纹试探的质询不算): 非粘性、非钉住、计划里有多个出口时按出口计连续次数,
          达到 ``REJECT_THRESHOLD`` 且别的出口近 30 分钟内在该 host 上成功过并现在可用 (只对页面 host, 资源下载不计), 暂停该出口组 (``REJECT_LADDER``) 并换.
        - (fork) 上一条没到暂停条件时换别的出口组核对一次 (``_ask_other_exit``, ``ExitRouter.rechecks`` 为假的 host 不做): 核对的请求成功,
          或回了 404 / 410, 原出口按 ``BLOCK_LADDER`` 暂停; 也回 403 / 406 则与出口无关, ``RECHECK_QUIET_S`` 内不再核对, 这个请求之后的
          403 / 406 也不计数; 其他结果、或两次指纹不同, 不下结论.
        - 其余 (5xx / 404 / 解析错误) 是站点的事, 不归咎出口.
        - (fork) ``HOST_LIMITS`` 里标了 ``pause_all`` 的主机: 几个出口组接连收到 429 或人机验证时整站暂停, 不换出口.
        """
        if missing_image(self.host, self.url, status, challenged):
            return False
        switch = self._judge(
            status=status,
            error=error,
            retry_after=retry_after,
            owns_429=owns_429,
            challenged=challenged,
            fingerprint_trial=fingerprint_trial,
        )
        return not self._site_limited(status, retry_after, challenged) and switch

    def _site_limited(self, status: int | None, retry_after: float | None, challenged: bool) -> bool:
        """(fork) 记一次 429 / 人机验证, 返回整站是否因此 (或已经) 暂停. 账号站、粘性计划与钉住出口的请求不算."""
        if (status == 429 or challenged) and not (self.pinned or self.plan.sticky or self.plan.accounts):
            self.halted = self.router.note_limited(self, retry_after)
        return self.halted

    def _judge(
        self,
        *,
        status: int | None,
        error: BaseException | None,
        retry_after: float | None,
        owns_429: bool,
        challenged: bool,
        fingerprint_trial: bool,
    ) -> bool:
        """(fork) 这个出口自己的冷却与暂停, 返回值同 ``failed`` (整站暂停另算)."""
        router = self.router
        if self.plan.accounts:
            self._account_failed(status, error, retry_after, challenged, fingerprint_trial)
            return False
        if error is not None and _is_connect_failure(error) and self.can_mark_down:
            seconds = router.health.mark_down(self.spec, self.host)
            router.drop_active(self)
            logger.warning("proxy exit down", exit=self.name, host=self.host, down_s=seconds)
            return not self.pinned
        if status == 429 and not self.pinned and not owns_429:
            seconds = router.health.cool(self.spec, self.host, retry_after)
            logger.info("proxy exit cooled", exit=self.name, host=self.host, cool_s=seconds)
            return not self.plan.sticky
        if challenged and not self.pinned and not self.plan.sticky and len(self.plan.exits) > 1:
            if router.health.ready_in(self.spec.group, self.host) > 0:  # 已在暂停中: 不再升档, 只换出口
                return True
            seconds = router.health.cool(
                self.spec, self.host, None, ladder=BLOCK_LADDER, cap=BLOCK_LADDER[-1], note="challenge"
            )
            logger.warning("proxy exit challenged", exit=self.name, host=self.host, pause_s=seconds)
            return True
        if (
            status in _REJECT_STATUSES
            and not challenged
            and not fingerprint_trial
            and not self.pinned
            and not self.plan.sticky
            and len(self.plan.exits) > 1
            and router.is_page_host(self.host)  # 图床 / 资源下载的 403 (缺图等) 与出口无关
        ):
            if self.accused is not None:  # (fork) 核对的出口也被拒: 不是出口的事, 谁都不暂停
                if self._comparable:
                    self.exonerated = True
                    router.health.note_refused_everywhere(self.host)
                return False
            if self.exonerated:  # (fork) 换指纹重发又被拒: 不计数; 出口已在暂停中的照旧换
                return router.health.ready_in(self.spec.group, self.host) > 0 and self._ask_other_exit()
            seconds = router.health.reject(self.spec, self.host, self.plan.exits)
            if seconds is not None:
                logger.info(
                    "proxy exit rejected",
                    sites=list(self.plan.sites),
                    exit=self.name,
                    host=self.host,
                    rejects=router.health.rejects(self.spec, self.host),
                    pause_s=seconds,
                    resume_at=(datetime.now(UTC) + timedelta(seconds=seconds)).isoformat(timespec="seconds"),
                )
                return True
            return self._ask_other_exit()  # (fork)
        if (
            self._comparable and status in _ANSWERED_STATUSES and not challenged and not fingerprint_trial
        ):  # (fork) 站点对这个 IP 正常应答
            self._confirm_rejected()
        return False

    def _ask_other_exit(self) -> bool:
        """(fork) 返回是否换出口重发同一个请求. 出口已经在暂停中 (同时发出的请求陆续回 403) 时只换, 不核对.

        熔断要连续几次、且别的出口成功过才暂停, 记录又只在内存: 某个出口一直被站点拒绝时, 不核对的话轮到它的请求要失败好几次."""
        health = self.router.health
        if not self.router.rechecks(self.host) or not any(
            o.group != self.spec.group and health.available_in(o, self.host) <= 0 for o in self.plan.exits
        ):
            return False
        if health.ready_in(self.spec.group, self.host) > 0:
            return True
        if self.checked or health.refused_everywhere(self.host):
            return False
        self.checked = self.recheck = True
        return True

    def _confirm_rejected(self) -> None:
        """(fork) 核对证实 ``accused`` 被站点拒绝: 暂停它."""
        assert self.accused is not None
        seconds = self.router.health.block_rejected(self.accused, self.host)
        if seconds is not None:
            logger.info(
                "proxy exit rejected",
                sites=list(self.plan.sites),
                exit=self.accused.name,
                host=self.host,
                confirmed_by=self.name,
                pause_s=seconds,
            )

    def _account_failed(
        self,
        status: int | None,
        error: BaseException | None,
        retry_after: float | None,
        challenged: bool,
        fingerprint_trial: bool,
    ) -> None:
        """(fork) 多账号站: 账号的出口不换, 只记下它暂时不能用, 之后的刮削改选别的账号 (``net/site_accounts.py``).

        429 按 ``Retry-After`` 冷却; 出口连不上标记不可达; 连续 ``REJECT_THRESHOLD`` 个不同的网址回没有质询特征的 403 / 406 按 ``BLOCK_LADDER`` 停
        (同一个网址换指纹重发、换账号重来都只算一个: 那一页本身可能就不给看).
        质询: 其他账号没有浏览器可转 (浏览器走的是主账号的出口), 按 ``BLOCK_LADDER`` 停; 主账号照原样交给浏览器."""
        health, spec, host = self.router.health, self.spec, self.host
        if error is not None:
            if spec.proxy is not None and _is_connect_failure(error):
                seconds = health.mark_down(spec, host)
                logger.warning("proxy exit down", exit=self.name, host=host, down_s=seconds)
            return
        if status == 429:
            seconds = health.cool(spec, host, retry_after)
            logger.info("proxy exit cooled", exit=self.name, host=host, cool_s=seconds)
            return
        if fingerprint_trial or not self.router.is_page_host(host):
            return
        if challenged:
            blocked = not self.plan.is_primary(spec)
        elif status in _REJECT_STATUSES:
            urls = self.router.rejected_urls.setdefault((spec.group, host), set())
            urls.add(self.url)
            blocked = len(urls) >= REJECT_THRESHOLD
        else:
            return
        if blocked and health.ready_in(spec.group, host) <= 0:
            self.router.rejected_urls.pop((spec.group, host), None)
            note = "challenge" if challenged else "rejected"
            seconds = health.cool(spec, host, None, ladder=BLOCK_LADDER, cap=BLOCK_LADDER[-1], note=note)
            logger.warning("proxy exit account blocked", exit=self.name, host=host, pause_s=seconds, reason=note)

    def rest_alone(self, seconds: float) -> bool:
        """(fork, Q374) 只让这个出口休息 (正文里认出的人机验证页); 没有别的 IP 可用、指定出口或账号 / 粘性计划时不动, 返回假."""
        if self.pinned or self.plan.sticky or self.plan.accounts:
            return False
        plan, health = self.router.plan_for(self.host), self.router.health
        if plan is None or not any(
            o.group != self.spec.group and health.available_in(o, self.host) <= 0 for o in plan.exits
        ):
            return False
        health.cool(self.spec, self.host, seconds, note="challenge")
        return True

    def release(self) -> None:
        if not self._released:
            self._released = True
            self.router.release(self)


@dataclass(slots=True)
class _ExitUse:
    inflight: int = 0
    last_used: float = float("-inf")


class ExitRouter:
    """按 host 查出口用法并分配出口. 一份热配置对应一个实例; 冷却记录在会话级的 ``ExitHealth`` 里."""

    def __init__(
        self,
        plans: Mapping[str, SitePlan],
        health: ExitHealth,
        limiters: RateLimiters,
        *,
        network_rates: Mapping[str, float] | None = None,
        account_exits: Mapping[str, ExitSpec] | None = None,
        account_hosts: Mapping[str, str] | None = None,
        shared_groups: Mapping[str, str] | None = None,  # (fork, Q485) 代理地址 → 显式填的出口分组
    ) -> None:
        self._plans = dict(plans)
        self._shared_groups = dict(shared_groups or {})
        self._account_exits = dict(account_exits or {})
        """(fork) 多账号: 会话键 (``javdb`` / ``javdb@<名>``) → 该账号固定的出口."""
        self._current_exits = health.extra(ACCOUNT_EXITS_KEY, dict[str, str])
        self.rejected_urls = health.extra("account_rejected_urls", dict[tuple[str, str], set[str]])
        """(fork) 多账号站: (出口组, host) → 上次成功以来被拒绝的网址."""
        self._account_hosts = dict(account_hosts or {})
        """(fork) 多账号站 → 它的页面 host (看出口在这个 host 上是否冷却 / 不可达)."""
        self.health = health
        self.limiters = limiters
        self._network_rates = dict(network_rates or {})
        self._use: dict[str, _ExitUse] = {}
        self._host_busy: dict[tuple[str, str], int] = {}  # (fork) (host, 出口组) 在途数, 只记单在途主机
        self._active: dict[int, str] = {}
        self._book = health.extra(LIMITER_BOOK_KEY, LimiterBook)  # 各出口的限速桶跨设置重建共用
        self._generation = self._book.next_generation()
        self._limiters: dict[tuple[str, str], SpacedLimiter] = {}
        self._host_sems: dict[tuple[str, str], PrioritySemaphore] = {}
        self._exit_sems: dict[str, PrioritySemaphore] = {}
        for plan in self._plans.values():
            for spec in plan.exits:
                health.remember(spec)

    # -- 查询 --

    @property
    def plans(self) -> Mapping[str, SitePlan]:
        return self._plans

    def plan_for(self, host: str | None) -> SitePlan | None:
        """host 的出口用法: 先精确匹配, 再按图床域 (含子域) 由近到远匹配."""
        if not host:
            return None
        found = self._plans.get(host)
        if found is not None:
            return found
        labels = host.lower().split(".")
        for i in range(len(labels) - 1):
            plan = self._plans.get(DOMAIN_KEY_PREFIX + ".".join(labels[i:]))
            if plan is not None:
                return plan
        return None

    def is_page_host(self, host: str | None) -> bool:
        """host 是站点页面的 host (计划里精确匹配); 按图床域匹配到的资源下载不算."""
        return host is not None and host in self._plans

    def lanes(self, host: str) -> int:
        """来源自己的主机门 (``crawlers/host_gate.py``) 应按几个 IP 放行: ``EXIT_PACED_HOSTS`` 里的是现在能用的 IP 数, 其余整站一个一个来."""
        plan = self.plan_for(host) if host in EXIT_PACED_HOSTS else None
        if plan is None or plan.scope != "exit" or plan.sticky:
            return 1
        return max(1, len({spec.group for spec in plan.exits if self.health.available_in(spec, host) <= 0}))

    def rest_left(self, host: str) -> float | None:
        """(fork) ``host`` 由几个 IP 分担时, 还要多久才有一个能用 (0 = 现在就有); 只有一个 IP 时为 ``None``."""
        plan = self.plan_for(host)
        if plan is None or plan.scope != "exit" or plan.sticky or len({spec.group for spec in plan.exits}) < 2:
            return None
        return min(self.health.available_in(spec, host) for spec in plan.exits)

    def rechecks(self, host: str) -> bool:
        """(fork) ``host`` 上出口被拒时是否换出口核对."""
        return True

    def note_limited(self, lease: ExitLease, retry_after: float | None) -> bool:
        """(fork) ``lease`` 收到 429 或人机验证. 标了 ``pause_all`` 的主机上几个 IP 接连如此就整站暂停; 返回整站是否在暂停."""
        host = lease.host
        limits = host_limits(host)
        if limits is None or not limits.pause_all:
            return False
        if self.health.paused_in(host) > 0:
            return True
        if self.health.note_limited(lease.spec.group, host) < SEVERAL_IPS:
            return False
        self.health.forget_limited(host)
        self._pause_limited(host, limits, retry_after, lease.name)
        return True

    def _pause_limited(self, host: str, limits: HostLimits, retry_after: float | None, exit_name: str) -> None:
        seconds = self.health.pause_host(host, retry_after, limits.sources)
        logger.warning(
            "site paused",
            hosts=[host],
            sources=list(limits.sources),
            pause_s=round(seconds),
            exit=exit_name,
            reason="several_ips_limited",
        )

    def halted_for(self, host: str | None) -> float:
        """(fork) ``pause_all`` 的主机还要整站暂停多少秒; 别的主机与没有暂停时为 0."""
        limits = host_limits(host) if host else None
        return self.health.paused_in(host) if host and limits is not None and limits.pause_all else 0.0

    def halted(self, source: str) -> bool:
        """(fork) ``source`` 请求的主机 (``pause_all`` 的) 正在整站暂停."""
        return self.halted_left(source) > 0

    def halted_left(self, source: str) -> float:
        """(fork) ``source`` 请求的主机还要整站暂停多少秒; 0 = 没有暂停."""
        return max((self.halted_for(h) for h, limits in HOST_LIMITS.items() if source in limits.sources), default=0.0)

    def ensure_not_halted(self, host: str) -> None:
        """(fork) 整站暂停中就抛 ``ExitsUnavailable`` (请求不发出)."""
        if (left := self.halted_for(host)) > 0:
            raise _cooling_error(host, left, down=False)

    def rests_each_ip(self, host: str) -> bool:
        """``host`` 被限速后, 各个 IP 的休息与整站暂停是否都由路由安排 (使用 Surfshark 节点的网站). 是则主机门不再另外冷却."""
        return False

    @property
    def account_exits(self) -> Mapping[str, ExitSpec]:
        """(fork) 多账号站各账号 (会话键) 固定的出口; 出口名不认识的账号不在里面."""
        return self._account_exits

    @property
    def account_hosts(self) -> Mapping[str, str]:
        return self._account_hosts

    def account_wait(self, key: str) -> float:
        """(fork) 账号的出口在它的站上还要冷却 / 不可达多少秒; 0 = 可用. 没有可用的出口、或设置里已经给它换了出口 (这是旧的网络栈) 时是无穷大."""
        site, name = split_account_key(key)
        spec, host = self._account_exits.get(key), self._account_hosts.get(site)
        if spec is None:
            return 0.0 if name is None else math.inf
        if self._moved(key, spec):
            return math.inf
        return self.health.available_in(spec, host) if host is not None else 0.0

    def _moved(self, key: str, spec: ExitSpec) -> bool:
        return self._current_exits.get(key, spec.key) != spec.key

    # -- 分配 --

    async def begin(self, host: str | None, *, after: ExitLease | None = None) -> ExitLease | None:
        """给 host 的一次尝试取出口; ``after`` 是同一请求上一次尝试用的出口: 它要求核对时 (``recheck``) 改选别的出口组. host 不在池里返回 ``None`` (走原路径). 全部出口冷却 / 不可达时: 最早恢复在
        ``ALL_COOLING_WAIT_MAX`` 秒内就等 (计入排队时间), 否则抛 ``ExitsUnavailable`` (429, ``exits_cooling``; 全不可达是 ``exits_down``)."""
        plan = self.plan_for(host)
        if plan is None or host is None:
            return None
        if plan.accounts:  # (fork) 多账号站: 绑定的账号固定它的出口
            return await self._account_lease(plan, self._bound_exit(plan, host), host)
        pinned = _PIN.get()
        if pinned is not None:
            return self._lease(plan, pinned, host, pinned=True)
        if after is not None and after.recheck:  # (fork) 换出口核对: 只在别的出口组里选
            others = tuple(s for s in plan.exits if s.group != after.spec.group)
            if (other := self._choose(replace(plan, exits=others), host)[0]) is not None:
                lease = self._lease(plan, other, host, pinned=False)
                lease.checked, lease.accused, lease.accused_fingerprint = True, after.spec, after.fingerprint
                return lease
        down = False
        for _ in range(3):  # 等过一次仍没有 (被别的请求抢先重新冷却) 就再等一轮, 最多三轮
            spec, wait, down = self._choose(plan, host)
            if spec is not None:
                lease = self._lease(plan, spec, host, pinned=False)
                if after is not None:  # (fork)
                    lease.checked, lease.exonerated = after.checked, after.exonerated
                return lease
            if wait > ALL_COOLING_WAIT_MAX:
                logger.warning(
                    "proxy exits all cooling", host=host, exits=[s.name for s in plan.exits], wait_s=round(wait, 1)
                )
                raise _cooling_error(host, wait, down=down)
            with queue_wait():
                await asyncio.sleep(wait)
        raise _cooling_error(host, 0.0, down=down)

    def bound_exit(self, host: str | None) -> ExitSpec | None:
        """(fork) 多账号站: 当前刮削绑定的账号的出口 (不能用时抛 ``ExitsUnavailable``); 别的站为 ``None``."""
        plan = self.plan_for(host)
        return self._bound_exit(plan, host) if plan is not None and plan.accounts and host is not None else None

    def _bound_exit(self, plan: SitePlan, host: str) -> ExitSpec:
        """(fork) 当前刮削绑定的账号的出口; 没绑定 (连通性检查、不经刮削入口的请求等) 走主账号的.

        绑定的账号没有可用的出口时拒绝: 请求带的是它的 cookie, 不能从主账号的 IP 发出. 设置里给账号换了出口后, 还在用旧网络栈的刮削也拒绝:
        cookie 是新旧共用的最新值, 可能是在新出口上登录得到的."""
        key = bound_session.get()
        if key is None or split_account_key(key)[0] not in plan.sites:
            key = next((site for site in plan.sites if site in self._account_exits), None)
            if key is None:
                return plan.exits[0]
        spec = self._account_exits.get(key)
        if spec is None or self._moved(key, spec):
            logger.warning("proxy exit account route gone", host=host, account=key)
            raise _cooling_error(host, 0.0, down=True)
        return spec

    async def _account_lease(self, plan: SitePlan, spec: ExitSpec, host: str) -> ExitLease:
        """(fork) 账号固定的出口: 冷却 / 不可达在 ``ALL_COOLING_WAIT_MAX`` 秒内就等 (计入排队时间), 否则抛 ``ExitsUnavailable``; 不换出口."""
        for _ in range(3):
            wait = self.health.available_in(spec, host)
            if wait <= 0:
                return self._lease(plan, spec, host, pinned=True)
            if wait > ALL_COOLING_WAIT_MAX:
                logger.warning("proxy exit account cooling", host=host, exit=spec.name, wait_s=round(wait, 1))
                raise _cooling_error(host, wait, down=self.health.down_in(spec, host) > 0)
            with queue_wait():
                await asyncio.sleep(wait)
        raise _cooling_error(host, 0.0, down=False)

    def _choose(self, plan: SitePlan, host: str) -> tuple[ExitSpec | None, float, bool]:
        """(选中的出口, 否则最早可用的等待秒数, 等待是否因为全部不可达)."""
        usable = [spec for spec in plan.exits if self.health.down_in(spec, host) <= 0]
        candidates = usable
        if plan.sticky and usable:
            candidates = [self._sticky_exit(plan, usable)]
        ready = [spec for spec in candidates if self.health.ready_in(spec.group, host) <= 0]
        if (
            ready and host in EXIT_PACED_HOSTS and plan.scope == "exit"
        ):  # 先选这个主机上最早轮到的 IP, 别的站占着哪个出口不影响; (fork) 单在途主机先避开正有请求的 IP
            return self._earliest(plan, host, ready), 0.0, False
        if ready:
            return min(ready, key=self._load), 0.0, False
        considered = candidates or list(plan.exits)
        wait = min(self.health.available_in(spec, host) for spec in considered)
        down = not usable
        return None, wait, down

    def _earliest(self, plan: SitePlan, host: str, specs: list[ExitSpec]) -> ExitSpec:
        """(fork) ``specs`` 里在 ``host`` 上最早轮到的 IP."""
        return min(
            specs,
            key=lambda s: (
                self._host_busy.get((host, s.group), 0),
                self._exit_limiter(plan, host, s).ready_in(),
                self._load(s),
            ),
        )

    def _load(self, spec: ExitSpec) -> tuple[int, float]:
        use = self._use.get(spec.key)
        return (use.inflight, use.last_used) if use is not None else (0, float("-inf"))

    def _sticky_exit(self, plan: SitePlan, usable: list[ExitSpec]) -> ExitSpec:
        """粘性: 沿用该站点上次的出口, 它不可达了才换 (取列表里第一个可用的); 换的时候记 warning."""
        pid = id(plan)
        active = self._active.get(pid)
        for spec in usable:
            if spec.key == active:
                return spec
        chosen = usable[0]
        if active is not None:
            names = {s.key: s.name for s in plan.exits}
            logger.warning("proxy exit switched", sites=list(plan.sites), old=names.get(active), new=chosen.name)
        self._active[pid] = chosen.key
        return chosen

    def _lease(self, plan: SitePlan, spec: ExitSpec, host: str, *, pinned: bool) -> ExitLease:
        self._occupy(spec)
        if host in EXIT_SINGLE_FLIGHT_HOSTS:  # (fork)
            self._host_busy[(host, spec.group)] = self._host_busy.get((host, spec.group), 0) + 1
        lease = ExitLease(self, plan, spec, host, pinned=pinned)
        note_exit_use(lease)  # (fork, Q374)
        return lease

    def _occupy(self, spec: ExitSpec) -> None:
        use = self._use.setdefault(spec.key, _ExitUse())
        use.inflight += 1
        use.last_used = self.health.clock()

    def release(self, lease: ExitLease) -> None:
        use = self._use.get(lease.spec.key)
        if use is not None and use.inflight > 0:
            use.inflight -= 1
        busy = (lease.host, lease.spec.group)  # (fork)
        if self._host_busy.get(busy, 0) > 0:
            self._host_busy[busy] -= 1

    def note_active(self, lease: ExitLease) -> None:
        if lease.plan.sticky and not lease.pinned:
            self._active.setdefault(id(lease.plan), lease.spec.key)

    def drop_active(self, lease: ExitLease) -> None:
        if self._active.get(id(lease.plan)) == lease.spec.key:
            del self._active[id(lease.plan)]

    # -- 限速与并发 --

    def limiter(self, lease: ExitLease) -> SpacedLimiter:
        plan, host = lease.plan, lease.host
        if plan.scope == "site" or (plan.accounts and plan.is_primary(lease.spec)):  # 主账号与浏览器渲染共用整站那一份
            return self.limiters.get(host)
        return self._exit_limiter(plan, host, lease.spec)

    def rendered_limiter(self, host: str, proxy: str | None) -> SpacedLimiter | None:
        """(fork, G-14 / Q485) 不走出口路由的请求 (浏览器 / solver) 经 ``proxy`` (``None`` = 直连) 发出时该占哪个桶:
        与从同一个出口组直连的请求同一个. ``None`` = 整站那一个 (不按出口限速的计划、主账号的出口、计划里没有这个 IP).

        层次与依据: 站点层按 IP 还是整站由计划的 ``scope`` 定 (用户 12-30, 见 ``_whole_site``); 账号层另算 (非主账号
        按它的出口组一份, 会话的请求预算照旧另计). ``proxy`` 是按设置推的: 过盾请求和复用直连没指定代理时按直连算."""
        plan = self.plan_for(host)
        if plan is None or plan.scope != "exit":
            return None
        group = _address_group(proxy, self._shared_groups)
        for spec in plan.exits:
            if spec.group == group:
                if plan.accounts and plan.is_primary(spec):
                    return None
                return self._exit_limiter(plan, host, spec)
        return None

    def _exit_limiter(self, plan: SitePlan, host: str, spec: ExitSpec) -> SpacedLimiter:
        key = (host, spec.group)
        found = self._limiters.get(key)
        if found is None:
            rate = self._network_rates.get(host, plan.rate)
            if host in EXIT_PACED_HOSTS:
                limits = host_limits(host)
                rate = min(rate, 1 / (limits.interval if limits is not None else EXIT_PACED_HOSTS[host]))
            found = self._limiters[key] = self._book.limiter(
                key, rate, 0.0 if host in self._network_rates else plan.jitter, generation=self._generation
            )
        return found

    def slot(self, lease: ExitLease) -> AbstractAsyncContextManager[None]:
        return self._slot(lease)

    @asynccontextmanager
    async def _slot(self, lease: ExitLease) -> AsyncGenerator[None]:
        plan, spec, host = lease.plan, lease.spec, lease.host
        async with AsyncExitStack() as stack:
            if plan.scope == "site" or (plan.accounts and plan.is_primary(spec)):
                await stack.enter_async_context(self.limiters.slot(host))
            elif limit := (1 if host in EXIT_SINGLE_FLIGHT_HOSTS else plan.host_concurrency):  # (fork)
                key = (host, spec.group)
                sem = self._host_sems.get(key)
                if sem is None:
                    sem = self._host_sems[key] = self._book.seats(key, limit, generation=self._generation)
                await stack.enter_async_context(queued_semaphore(sem))
            if spec.max_concurrency:
                exit_sem = self._exit_sems.get(spec.key)
                if exit_sem is None:
                    exit_sem = self._exit_sems[spec.key] = self._book.seats(
                        ("", spec.key), spec.max_concurrency, generation=self._generation
                    )
                await stack.enter_async_context(queued_semaphore(exit_sem))
            yield

    # -- 构建 --

    @classmethod
    def from_config(
        cls,
        hot: HotSettings,
        site_urls: Mapping[str, list[str]],
        asset_domains: Mapping[str, Iterable[str]],
        health: ExitHealth,
        limiters: RateLimiters,
    ) -> ExitRouter | None:
        """按设置展开各站点的出口: ``@pool`` (池里已启用且地区符合的出口, 按设置里的顺序) / ``direct`` / ``global`` / 具体名;
        去重, 按 ``exit_region`` 过滤; 不认识的名字丢弃并记 warning (只记名字). 解析不出出口的站点不进池. 没有任何站点进池返回 ``None``."""
        network = hot.network
        named, direct, global_spec = _known_exits(network)
        with_accounts = [site for site, cfg in hot.scraping.site_config.items() if _enabled_accounts(site, cfg)]
        _note_account_exits(hot, health, named, direct, global_spec)
        if (
            not named and not with_accounts
        ):  # 池里没有可用出口 = 没启用代理池: 不建路由, 全部走旧路径 (wayback 的默认值含 direct, 也不例外)
            health.retain(())
            return None
        builders: dict[str, _PlanBuilder] = {}
        defaulted: dict[str, list[str]] = {}  # (fork) 用默认出口的站点 → 它的 host 键
        reserved: set[str] = set()  # 不适用默认出口的站点用到的 host 键: 这些 host 不加默认出口
        account_exits: dict[str, ExitSpec] = {}  # (fork) 多账号: 会话键 → 出口
        account_hosts: dict[str, str] = {}
        for site, cfg in hot.scraping.site_config.items():
            keys = _site_keys(site, cfg.base_url, site_urls, asset_domains)
            if site in with_accounts:  # (fork) 多账号站: 每个账号一个出口, 各一份限速与并发名额
                specs = _account_plan(site, cfg, network, named, direct, global_spec, account_exits)
                reserved.update(keys)
                pages = [key for key in keys if not key.startswith(DOMAIN_KEY_PREFIX)]
                if pages:  # 填了 ``base_url`` 时请求发往它
                    own = httpx.URL(cfg.base_url).host if cfg.base_url else None
                    account_hosts[site] = own if own in pages else pages[0]
                pace = (cfg.rate_limit, cfg.jitter_seconds, cfg.max_concurrency)
                for key in pages:
                    builders.setdefault(key, _PlanBuilder()).merge(site, specs, "exit", False, *pace, accounts=True)
                # 图床不分账号: 与没有其他账号时一样
                if chosen := _chosen_exits(site, cfg, named, direct, global_spec, warn=True):
                    for key in keys[len(pages) :]:
                        builders.setdefault(key, _PlanBuilder()).merge(site, chosen, "site", True, *pace)
                continue
            if not named:
                continue
            if not cfg.proxy_exits:
                if network.default_exits and _takes_default_exits(site, cfg):
                    defaulted[site] = keys
                else:
                    reserved.update(keys)
                continue
            reserved.update(keys)
            specs = _chosen_exits(site, cfg, named, direct, global_spec, warn=True)
            if not specs:
                _warn_region_unmet(site, cfg.exit_region)
                continue
            scope: Scope = "site" if _whole_site(site, cfg) else cfg.rate_limit_scope
            sticky = True if site in _ACCOUNT_SITES else cfg.sticky_exit
            for key in keys:
                builders.setdefault(key, _PlanBuilder()).merge(
                    site, specs, scope, sticky, cfg.rate_limit, cfg.jitter_seconds, cfg.max_concurrency
                )
        shared = _merge_direct_and_default(  # (fork) 这些主机走直连加默认出口
            builders, hot, site_urls, asset_domains, defaulted, named, direct, global_spec
        )
        for site, keys in defaulted.items():  # (fork) 无账号站的默认出口: 每个出口各一份限速, 请求交给最先空出来的出口
            cfg = hot.scraping.site_config[site]
            specs = _expand(site, network.default_exits, named, direct, global_spec)
            if specs and not any(_region_ok(s, cfg.exit_region) for s in specs):
                _warn_region_unmet(site, cfg.exit_region)
            specs = [s for s in specs if _region_ok(s, cfg.exit_region)]
            free = [key for key in keys if key not in reserved and key not in shared]
            if not specs or not free:
                continue
            for key in free:
                builders.setdefault(key, _PlanBuilder()).merge(
                    site, specs, "exit", False, cfg.rate_limit, cfg.jitter_seconds, cfg.max_concurrency
                )
        plans = {key: b.build(network.default_rate_limit) for key, b in builders.items()}
        health.retain(spec for plan in plans.values() for spec in plan.exits)
        if not plans:
            return None
        for key, plan in plans.items():
            logger.info(
                "proxy exit plan",
                host=key,
                sites=list(plan.sites),
                exits=[s.name for s in plan.exits],
                scope=plan.scope,
                sticky=plan.sticky,
            )
        return cls(
            plans,
            health,
            limiters,
            network_rates=network.rate_limits,
            account_exits=account_exits,
            account_hosts=account_hosts,
            shared_groups=_shared_groups(network),
        )


_ACCOUNT_SITES: frozenset[str] = frozenset(SITES_WITHOUT_EXIT_SCOPE)  # (fork) 账号站名单只写一份 (``enums``)
"""构建时再强制一次 (设置校验已拒绝): 账号站的限速只能整站一份, 出口必须粘性 (登录态绑定 IP)."""


def _site_keys(
    site: str, base_url: str | None, site_urls: Mapping[str, list[str]], asset_domains: Mapping[str, Iterable[str]]
) -> list[str]:
    """站点的 host 键: 站点网址与 ``base_url`` 的 host, 加图床域 (``DOMAIN_KEY_PREFIX`` + 域名, 含子域); 去重保序."""
    keys: list[str] = []
    for url in (*site_urls.get(site, []), base_url):
        host = httpx.URL(url).host if url else None
        if host:
            keys.append(host)
    keys.extend(DOMAIN_KEY_PREFIX + d.strip(".").lower() for d in asset_domains.get(site, ()))
    return list(dict.fromkeys(keys))


def _whole_site(site: str, cfg: SiteConfig) -> bool:
    """(fork) 限速整站一份的站: 账号站、要过盾的站、配了 cookie 或 API 密钥的站. 用户 12-30: 「这个要看它是不是要过盾，如果不是要过盾，
    那就是每个接口分开来；如果要过盾或者是有账号的，那就是按照统一计算。」(「接口」指出口, 「它」按站理解, 只会更慢)."""
    keyed = (cfg.api_token or "").strip() or (cfg.api_user or "").strip()
    return site in _ACCOUNT_SITES or site in CLEARANCE_SITES or bool(cfg.cookie or keyed)


def _takes_default_exits(site: str, cfg: SiteConfig) -> bool:
    """(fork) 站点没配自己的出口时, 是否改走 ``network.default_exits``: 只限原本走全局代理 (``use_proxy`` 开、没填专用代理)、
    且限速不必整站一份 (``_whole_site``) 的站: 账号站、要过盾的站、配了 cookie (登录态可能绑 IP) 或 API key (限额按账号算,
    换 IP 不会多) 的站都不用默认出口."""
    return not _whole_site(site, cfg) and cfg.use_proxy and not cfg.proxy


def _merge_direct_and_default(
    builders: dict[str, _PlanBuilder],
    hot: HotSettings,
    site_urls: Mapping[str, list[str]],
    asset_domains: Mapping[str, Iterable[str]],
    defaulted: Mapping[str, list[str]],
    named: Mapping[str, ExitSpec],
    direct: ExitSpec,
    global_spec: ExitSpec,
) -> set[str]:
    """(fork) 按 ``DIRECT_AND_DEFAULT_SITES`` 给主机建「直连 + 默认出口」的计划 (直连排第一), 返回建了的主机.

    不建的情况 (保持通常规则): 没设默认出口或池里没有启用的出口; 其中任一站自己配了出口 / 专用代理 / cookie; 别的不适用默认出口的站也用
    这个主机; 过滤后除直连外没有出口. 几个站限定了出口地区的话, 出口要同时符合."""
    network = hot.network
    done: set[str] = set()
    if not named or not network.default_exits:
        return done
    keys = {
        str(site): _site_keys(site, cfg.base_url, site_urls, asset_domains)
        for site, cfg in hot.scraping.site_config.items()
    }
    for host, sites in DIRECT_AND_DEFAULT_SITES.items():
        configs = {str(site): cfg for site, cfg in hot.scraping.site_config.items() if site in sites}
        users = [site for site in configs if host in keys[site]]
        if not users or any(cfg.proxy_exits or cfg.proxy or cfg.cookie for cfg in configs.values()):
            continue
        if any(host in found for site, found in keys.items() if site not in sites and site not in defaulted):
            continue
        specs = _expand(users[0], [EXIT_DIRECT, *network.default_exits], named, direct, global_spec)
        specs = [  # 没设全局代理时的 ``global`` 就是直连, 不能算两个 IP
            s
            for s in specs
            if (s.name != EXIT_GLOBAL or s.proxy is not None)
            and all(_region_ok(s, cfg.exit_region) for cfg in configs.values())
        ]
        if all(s.proxy is None for s in specs):
            continue
        for site in users:
            cfg = configs[site]
            builders.setdefault(host, _PlanBuilder()).merge(
                site, specs, "exit", False, cfg.rate_limit, cfg.jitter_seconds, cfg.max_concurrency
            )
        done.add(host)
    return done


def _known_exits(network: NetworkConfig) -> tuple[dict[str, ExitSpec], ExitSpec, ExitSpec]:
    """(池里启用的出口, 直连, 全局代理)."""
    named: dict[str, ExitSpec] = {}
    shared = _shared_groups(network)  # (fork)
    for name, cfg in network.proxy_exits.items():
        if not cfg.enabled:
            continue
        group = f"g:{cfg.egress_group}" if cfg.egress_group else _address_group(cfg.url, shared)  # (fork)
        named[name] = ExitSpec(
            name=name,
            proxy=cfg.url,
            region=cfg.region,
            group=group,
            key=exit_key(name, cfg.url),
            max_concurrency=cfg.max_concurrency,
        )
    direct = DIRECT_EXIT
    global_key = exit_key(EXIT_GLOBAL, network.proxy)
    return (
        named,
        direct,
        ExitSpec(EXIT_GLOBAL, network.proxy, "unknown", _address_group(network.proxy, shared), global_key),
    )


def _chosen_exits(
    site: str,
    cfg: SiteConfig,
    named: Mapping[str, ExitSpec],
    direct: ExitSpec,
    global_spec: ExitSpec,
    *,
    warn: bool = False,
) -> list[ExitSpec]:
    """站点自己选的出口 (按地区过滤); 池里没有可用出口、没选、或一个都不符时为空 = 走站点代理 / 全局代理. 账号站只留第一个."""
    if not named or not cfg.proxy_exits:
        return []
    specs = [s for s in _expand(site, cfg.proxy_exits, named, direct, global_spec) if _region_ok(s, cfg.exit_region)]
    if site in _ACCOUNT_SITES and len(specs) > 1:  # 一个账号固定一个出口 (设置界面也只让选一个)
        if warn:
            logger.warning("proxy exit account site single", site=site, used=specs[0].name, dropped=len(specs) - 1)
        specs = specs[:1]
    return specs


def login_exit(hot: HotSettings, site: str, account: str | None) -> ExitSpec | None:
    """(fork) 多账号站的登录窗口走的出口: 与这个账号刮削时同一个 (登录态绑定 IP). 出口名不认识时返回 ``None``."""
    cfg = hot.scraping.site_config[site]
    known = _known_exits(hot.network)
    if account is None:
        return _primary_account_exit(site, cfg, hot.network, *known)
    return _account_exit(site, cfg, account, *known)


def has_other_accounts(hot: HotSettings, site: str) -> bool:
    """(fork) 这个站启用了其他账号."""
    cfg = hot.scraping.site_config.get(site)
    return cfg is not None and bool(_enabled_accounts(site, cfg))


def _account_exit(
    site: str, cfg: SiteConfig, account: str, named: Mapping[str, ExitSpec], direct: ExitSpec, global_spec: ExitSpec
) -> ExitSpec | None:
    found = _expand(site, cfg.accounts[account].exits[:1] or [EXIT_DIRECT], named, direct, global_spec)
    return found[0] if found else None


def _note_account_exits(
    hot: HotSettings, health: ExitHealth, named: Mapping[str, ExitSpec], direct: ExitSpec, global_spec: ExitSpec
) -> None:
    """(fork) 登记多账号站每个账号现在的出口 (会话级, 新旧网络栈共用): 旧网络栈据此发现账号已经换了出口 (``ExitRouter._bound_exit``).
    没有登记的 (删掉、停用、出口名不认识) 保持上一次的, 还没做完的刮削照旧."""
    current = health.extra(ACCOUNT_EXITS_KEY, dict[str, str])
    for site in map(str, SITES_WITH_ACCOUNTS):
        cfg = hot.scraping.site_config.get(site)
        if cfg is None:
            continue
        current[site] = _primary_account_exit(site, cfg, hot.network, named, direct, global_spec).key
        for name in _enabled_accounts(site, cfg):
            if (spec := _account_exit(site, cfg, name, named, direct, global_spec)) is not None:
                current[account_key(site, name)] = spec.key


def _enabled_accounts(site: str, cfg: SiteConfig) -> list[str]:
    """(fork) 多账号站里启用的其他账号名; 不是多账号站或没有账号时为空."""
    if site not in SITES_WITH_ACCOUNTS:
        return []
    return [name for name, account in cfg.accounts.items() if account.enabled]


def _primary_account_exit(
    site: str,
    cfg: SiteConfig,
    network: NetworkConfig,
    named: Mapping[str, ExitSpec],
    direct: ExitSpec,
    global_spec: ExitSpec,
) -> ExitSpec:
    """(fork) 多账号站主账号的出口: ``proxy_exits`` 的第一个 → 站点专用代理 (是池里某个出口的地址就用那个出口) → 全局代理 → 直连.
    与没开多账号时这个站走的路一致."""
    if chosen := _chosen_exits(site, cfg, named, direct, global_spec):
        return chosen[0]
    if not cfg.use_proxy:
        return direct
    proxy = cfg.proxy or network.proxy
    if not proxy:
        return direct
    for spec in named.values():
        if spec.proxy == proxy:
            return spec
    if proxy == network.proxy:
        return global_spec
    group = _address_group(proxy, _shared_groups(network))  # (fork)
    return ExitSpec(EXIT_SITE, proxy, "unknown", group, exit_key(EXIT_SITE, proxy))


def _account_plan(
    site: str,
    cfg: SiteConfig,
    network: NetworkConfig,
    named: Mapping[str, ExitSpec],
    direct: ExitSpec,
    global_spec: ExitSpec,
    account_exits: dict[str, ExitSpec],
) -> list[ExitSpec]:
    """(fork) 多账号站的出口表 (第一个是主账号的), 并把每个账号的出口记进 ``account_exits``. 出口名不认识的账号不分刮削 (记 warning);
    和别的账号共用一个出口组 (同一个公网 IP) 的照用, 但共用一份限速 (记 warning, 等于没提速)."""
    primary = _primary_account_exit(site, cfg, network, named, direct, global_spec)
    account_exits[account_key(site, None)] = primary
    specs: dict[str, ExitSpec] = {primary.key: primary}
    groups: dict[str, str] = {primary.group: "main"}
    for name in _enabled_accounts(site, cfg):
        spec = _account_exit(site, cfg, name, named, direct, global_spec)
        if spec is None:
            logger.warning("proxy exit account unknown", site=site, account=name)
            continue
        if spec.group in groups:
            logger.warning(
                "proxy exit account shares ip", site=site, account=name, other=groups[spec.group], exit=spec.name
            )
        groups.setdefault(spec.group, name)
        account_exits[account_key(site, name)] = spec
        specs.setdefault(spec.key, spec)
    return list(specs.values())


def _region_ok(spec: ExitSpec, region: str) -> bool:
    if region == "any":
        return True
    return spec.region == ("jp" if region == "jp" else "other")


def _warn_region_unmet(site: str, region: str) -> None:
    """(fork) 站点限定了出口地区、池里却没有符合的: 会退回站点代理 / 全局代理, 出口地区多半不对, 记一条告警."""
    if region != "any":
        logger.warning("proxy exit region unmet, falling back to site or global proxy", site=str(site), region=region)


def _expand(
    site: str,
    tokens: Iterable[str],
    named: Mapping[str, ExitSpec],
    direct: ExitSpec,
    global_spec: ExitSpec,
) -> list[ExitSpec]:
    out: dict[str, ExitSpec] = {}
    for token in tokens:
        if token == POOL_TOKEN:
            for spec in named.values():
                out.setdefault(spec.key, spec)
        elif token == EXIT_DIRECT:
            out.setdefault(direct.key, direct)
        elif token == EXIT_GLOBAL:
            out.setdefault(global_spec.key, global_spec)
        elif token in named:
            out.setdefault(named[token].key, named[token])
        else:
            logger.warning("proxy exit unknown", site=site, exit=token)
    return list(out.values())


class _PlanBuilder:
    """多个站点共用一个 host 时合并: 出口取并集 (保序), 有站点要整站限速就整站, 有站点要粘性就粘性."""

    def __init__(self) -> None:
        self._sites: list[str] = []
        self._exits: dict[str, ExitSpec] = {}
        self._scope: Scope = "exit"
        self._sticky = False
        self._pace = HostPace()
        self._accounts = False

    def merge(
        self,
        site: str,
        specs: list[ExitSpec],
        scope: Scope,
        sticky: bool,
        rate: float | None,
        jitter: float,
        concurrency: int | None,
        *,
        accounts: bool = False,
    ) -> None:
        self._accounts = self._accounts or accounts
        if site not in self._sites:
            self._sites.append(site)
        for spec in specs:
            self._exits.setdefault(spec.key, spec)
        if scope == "site":
            self._scope = "site"
        self._sticky = self._sticky or sticky
        self._pace = self._pace.merged(rate, jitter, concurrency)

    def build(self, default_rate: float) -> SitePlan:
        return SitePlan(
            sites=tuple(self._sites),
            exits=tuple(self._exits.values()),
            scope=self._scope,
            sticky=self._sticky,
            rate=default_rate if self._pace.rate is None else self._pace.rate,
            jitter=self._pace.jitter,
            host_concurrency=self._pace.concurrency,
            accounts=self._accounts,
        )
