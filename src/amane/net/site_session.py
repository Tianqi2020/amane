"""配了 cookie 的站点的会话状态: 服务器下发的 Set-Cookie 回写、持久化去抖, 以及登录失效熔断.

问题: 站点设置里的 cookie (``SiteConfig.cookie``) 是导入时的一份快照. 请求时把它显式传给 curl, 同名键会盖过 curl 会话 jar
里服务器刚下发的新值 (如 javdb 的 ``_jdb_session`` 会滚动更新), 程序于是永远拿旧会话访问, 直到站点判为未登录.

做法: 每个站一个 ``SiteSession`` 保存「当前有效」的 cookie, 请求用它而不是设置里的旧值; ``WebClient`` 收到应答后把
Set-Cookie 交给 ``SessionStore.observe``, 它按站点域名找到会话并更新. 更新后的值经 ``persist`` 回调写回设置 (接设置的热更新与保存),
重启后仍用最新值; 服务器删掉的项只从会话里去掉, 设置里已存的照旧保留 (``_keep_saved_cookies``). 会话对象跨热重载保留 (``SessionStore.sync`` 只在设置里的 cookie 被用户改过时才重置).

并发: 每次请求发出时领一个单调序号, 同名 cookie 只接受序号更大的更新 (晚发出的请求看到的是更新的服务器状态),
旧请求的应答晚到也不会反向覆盖. 删除 (``Max-Age<=0`` 或已过期的 ``Expires``) 同样带序号, 并留墓碑防止被旧值复活.

持久化去抖: 值没变不写; 两次写盘至少隔 ``min_interval`` 秒, 间隔内的变更挂起, 到点由定时器 (或下一次观察) 合并写一次.

熔断: 只有 probe 显式声明了登录 cookie 名、且设置里配了其中之一的站才受管 (没声明的站一律不熔断).
信号分强弱: 整页登录表单 (``reject_login_page``) 是强信号, 一次就熔断; 页面正文里的登录标记子串是弱信号, 本进程里先见过
该站「已登录」再见到「未登录」, 或连续 ``WEAK_LIMIT`` 次才熔断. 熔断后 ``Crawler.fetch`` 在发请求前直接跳过 (不算失败, 见 ``aggregate``);
用户改了该站的 cookie 设置 (``sync`` 重置会话)、导入 / 测试登录成功 (``release_login``) 或手动重试后解除.

账号停用: 站点把请求过快的账号临时停用时 (页面写明恢复时间), 不是会话被作废, 重新导入 cookie 也没用. 识别到停用页立即熔断该站并记下
``suspended_until`` (见 ``crawlers.login_probe.detect_suspension``), 到期前该站一律跳过 (同登录熔断, 不发请求、不算失败); 到期后只放一个请求探测:
取回正常页面就恢复, 又是停用页就按新的时间重新熔断. 停用到期前导入 cookie / 测试登录 / 手动重试都不解除 (手动重试要显式 ``force``).

请求预算: 站点设置的每小时 / 每天上限. 按站记下每次真正发出的请求的时间 (滚动窗口), 超限时该站这次刮削被跳过 (不算失败, 不熔断).
停用时间与请求时间都存进数据目录下的 ``site_state.json`` (跨重启保留, 重启后不会又拿被停用的账号去撞一次).

重置 / 解除时记下序号下限 ``floor``: 之前发出的请求晚到, 既不能覆盖新 cookie, 也不能重新触发熔断.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import math
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import structlog

from .. import failures  # (fork)
from ..account_keys import ACCOUNT_SEP, SITES_WITH_ACCOUNTS, account_key, split_account_key  # (fork) 多账号
from ..utils.replace import write_via_unique_tmp  # (fork)
from .cookie_import import registered_domain

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Mapping

    from curl_cffi.requests import Response

    from ..config import SiteConfig

    type _Cookies = tuple[dict[str, str], dict[str, float]]
    type PersistFn = Callable[[str, dict[str, str], dict[str, float], _Cookies | None], _Cookies | None]

logger = structlog.get_logger()

DEFAULT_PERSIST_INTERVAL = 60.0
"""两次把会话 cookie 写回设置之间的最小间隔 (秒)."""

WEAK_LIMIT = 3
"""弱信号 (页面里的「未登录」标记) 在本进程没见过「已登录」时, 连续这么多次才熔断."""

last_send_seq: ContextVar[int | None] = ContextVar("site_session_last_send_seq", default=None)
"""当前任务里最近一次真正发出的请求的序号 (``WebClient`` 占到并发名额、取完许可后、合并 cookie 之前领): 登录信号带它, 序号不大于
``login_floor`` (重置 / 解除熔断之前发出的) 的忽略; 抓取开始时清成 ``None``."""

CIRCUIT_OPEN_DETAIL = "circuit_open"
"""熔断期间被跳过的刮削记在 outcome 的 detail 上, 与真正撞到登录墙的 ``login_required`` 区分."""

ACCOUNT_SUSPENDED_DETAIL = "account_suspended"
"""账号停用期间被跳过的刮削 (outcome ``account_suspended``); 到期后探测请求又撞到停用页时 detail 是 ``suspended`` (真的请求了, 算失败)."""

BUDGET_EXHAUSTED_DETAIL = "budget_exhausted"
"""请求预算 (每小时 / 每天上限) 用完而被跳过的刮削 (outcome ``rate_limited``)."""

BACKFILL_SHARE_DETAIL = "backfill_share"
"""缺项补问自己的份额用完: 同样没发请求, 但不是站点预算用完, 「预算恢复后补抓」不认它."""

SKIP_DETAILS = frozenset(
    {CIRCUIT_OPEN_DETAIL, ACCOUNT_SUSPENDED_DETAIL, BUDGET_EXHAUSTED_DETAIL, BACKFILL_SHARE_DETAIL}
)
"""outcome 的 detail 是这些之一 = 这次没发请求: 不算失败, 库里的快照原样保留, 聚合按「冻结」处理 (见 ``aggregate.engine``)."""

DEFAULT_SUSPEND_SECONDS = 24 * 3600
"""停用页没写 (或没解析出) 恢复时间时按这么久算."""
MAX_SUSPEND_SECONDS = 7 * 24 * 3600
"""页面写的恢复时间最多信到这么远 (解析错 / 页面里别处的日期不能把一个站停上几年)."""
PAST_SUSPEND_SECONDS = 3600
"""页面写的恢复时间已经过去 (服务器时区解析偏差 / 时钟差): 1 小时后放一个探测去看看."""

STATE_SAVE_INTERVAL_S = 5.0
"""(fork, Q413) 请求计数最多这么久重写一次状态文件."""

PROBE_TIMEOUT = 300.0
"""到期后放行的那个探测请求, 这么久还没结束就当它丢了, 允许下一个来探测."""

HOUR = 3600.0
DAY = 24 * 3600.0
probe_active: ContextVar[bool] = ContextVar("site_probe_active", default=False)
"""当前任务里的请求是不是账号停用到期后放行的那个探测 (``HttpClient.access_gate`` 置位, ``end_probe`` 清除): 只有探测请求才能解除停用."""

bound_session: ContextVar[str | None] = ContextVar("site_bound_session", default=None)
"""(fork) 多账号: 当前刮削绑定的会话键 (``javdb`` 或 ``javdb@<账号名>``, 见 ``net/site_accounts.py``). 按 host 找会话时先看它;
没绑定时只用主账号的会话 (带 ``@`` 的会话只在绑定时用)."""

STATE_FILE = "site_state.json"
"""数据目录下保存各站停用时间与请求时间的文件; 不放进 config.toml (不是用户设置, 也不该被设置接口读写)."""


_BACKFILL_SHARE: ContextVar[dict[str, int] | None] = ContextVar("backfill_share", default=None)
"""(fork) 当前任务是缺项补问时它自己的每天份额 (站 -> 请求数): 期间发出的请求另记一笔, 用完这个站就当预算用完."""


@contextmanager
def backfill_share_scope(shares: dict[str, int]) -> Generator[None]:
    token = _BACKFILL_SHARE.set(dict(shares) or None)
    try:
        yield
    finally:
        _BACKFILL_SHARE.reset(token)


@dataclass(frozen=True, slots=True)
class SetCookie:
    name: str
    value: str
    expires: float | None
    """unix 秒; ``None`` = 会话 cookie."""
    delete: bool
    domain: str | None = None


def parse_set_cookie(header: str, now: float) -> SetCookie | None:
    """解析一条 ``Set-Cookie``; 认不出返回 ``None``. ``Max-Age`` 优先于 ``Expires``."""
    parts = [p.strip() for p in header.split(";")]
    name, sep, value = parts[0].partition("=")
    name = name.strip()
    if not sep or not name:
        return None
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1]
    max_age: float | None = None
    expires: float | None = None
    domain: str | None = None
    for attr in parts[1:]:
        key, _, raw = attr.partition("=")
        key = key.strip().lower()
        raw = raw.strip()
        if key == "max-age":
            try:
                max_age = float(raw)
            except ValueError:
                continue
        elif key == "expires":
            try:
                expires = parsedate_to_datetime(raw).timestamp()
            except TypeError, ValueError:
                continue
        elif key == "domain" and raw:
            domain = raw.lstrip(".").lower()
    if max_age is not None:
        expires = now + max_age
    delete = expires is not None and expires <= now
    return SetCookie(name=name, value=value, expires=None if delete else expires, delete=delete, domain=domain)


def response_set_cookies(resp: Response) -> list[tuple[str, str]]:
    """应答 (含重定向途中各跳) 的 ``Set-Cookie`` 头原文, 每条带它所属那一跳的 URL (逐跳按各自的主机归属)."""
    out: list[tuple[str, str]] = []
    for item in (*(resp.history or ()), resp):
        hop = str(item.url or "")
        out.extend((hop, v) for v in item.headers.get_list("set-cookie") if v)
    return out


class SettingsChanged(Exception):
    """写回前发现设置里该站的 cookie 与上次对齐的不一致 (用户改过): 放弃这次写回, 由 ``SessionStore.sync`` 处理."""


def resolve_suspend_until(until: float | None, now: float) -> float:
    """页面解析出的恢复时间 -> 实际记下的: 没解析出按 24 小时; 已过去按 1 小时后探测; 最多 7 天."""
    if until is None:
        return now + DEFAULT_SUSPEND_SECONDS
    if until <= now:
        return now + PAST_SUSPEND_SECONDS
    return min(until, now + MAX_SUSPEND_SECONDS)


class SiteSession:
    """一个站点当前有效的 cookie 与登录熔断状态. 不含任何站点之外的 cookie."""

    def __init__(
        self,
        site: str,
        values: Mapping[str, str] | None = None,
        expires: Mapping[str, float] | None = None,
        *,
        domains: frozenset[str] = frozenset(),
    ) -> None:
        self.site = site
        self.domains = domains
        self.values: dict[str, str] = dict(values or {})
        self.expires: dict[str, float] = {k: v for k, v in (expires or {}).items() if k in self.values}
        self.tracked = bool(self.values)
        """设置里配过 cookie: 只有这样的站才回写 Set-Cookie、才受熔断管."""
        self.stale: dict[str, set[str]] = {}
        """每个名字被取代掉的旧值: 爬虫实例构造时拷贝的旧值要换成当前值 (见 ``HttpClient._merge_cookies``)."""
        self._seq: dict[str, int] = {}
        self.login_names: frozenset[str] = frozenset()
        """probe 声明的登录 cookie 名; 空 = 没声明, 该站不纳入熔断."""
        self.floor = -1
        """cookie 更新的序号下限: 序号不大于它的请求是用户重新导入 cookie 之前发出的, 它的 Set-Cookie 不认."""
        self.login_floor = -1
        """登录信号的序号下限: 重置 / 解除熔断之前发出的请求, 它的登录判定不认."""
        self.seen_logged_in = False
        self.weak_count = 0
        self.login_lost = False
        self.login_lost_detail: str | None = None
        self.login_lost_at: float | None = None
        self.suspended_until: float | None = None
        """账号停用到什么时候 (unix 秒); 到期后仍保留, 直到探测请求取回正常页面才清除."""
        self.suspended_at: float | None = None
        self.probing_since: float | None = None
        """到期后放行的探测请求的发出时间; 非空 = 探测在途, 其余请求继续跳过."""
        self.hits: list[float] = []
        """最近 24 小时内真正发出的请求的时间 (unix 秒, 升序), 用来数请求预算."""
        self.hourly_limit: int | None = None
        self.daily_limit: int | None = None
        self.backfill_hits: list[float] = []
        """(fork) 最近 24 小时内缺项补问真正发出的请求时间. 份额按站给, 同一个站的各账号共用这一份 (``SessionStore``)."""

    def backfill_sent(self, now: float) -> int:
        self.backfill_hits[:] = [t for t in self.backfill_hits if t > now - DAY]
        return len(self.backfill_hits)

    def share_used_up(self, now: float) -> bool:
        share = (_BACKFILL_SHARE.get() or {}).get(split_account_key(self.site)[0])
        return share is not None and self.backfill_sent(now) >= share

    def covers(self, host: str) -> bool:
        host = host.lower()
        return any(host == d or host.endswith("." + d) for d in self.domains)

    def apply(self, cookies: Iterable[SetCookie], seq: int) -> bool:
        """按序号合并服务器下发的 cookie; 返回值是否有变化. 域属性指向站点之外的项忽略."""
        changed = False
        if seq <= self.floor:
            return False
        for item in cookies:
            if item.domain is not None and registered_domain(item.domain) not in self.domains:
                continue
            if seq <= self.floor or seq <= self._seq.get(item.name, 0):
                continue  # 比已接受的更旧: 旧请求的应答晚到, 不反向覆盖
            self._seq[item.name] = seq
            if item.delete:
                if item.name in self.values:
                    self.stale.setdefault(item.name, set()).add(self.values.pop(item.name))
                    self.expires.pop(item.name, None)
                    changed = True
                continue
            old = self.values.get(item.name)
            new_expires = item.expires
            if old == item.value and self.expires.get(item.name) == new_expires:
                continue
            if old is not None and old != item.value:
                self.stale.setdefault(item.name, set()).add(old)
            self.values[item.name] = item.value
            if new_expires is None:
                self.expires.pop(item.name, None)
            else:
                self.expires[item.name] = new_expires
            changed = True
        return changed

    def reset(self, values: Mapping[str, str], expires: Mapping[str, float], floor: int | None = None) -> None:
        """设置里的 cookie 被用户改过: 以设置为准重来, 熔断一并解除. ``floor`` 之前发出的请求的结果不再认.

        ``stale`` 不清空: 值变了的名字把旧值并进去 (旧 worker 里的爬虫实例构造时拷贝了旧值, 请求时要被过滤掉).
        """
        self.floor = max(self.floor, floor if floor is not None else max(self._seq.values(), default=-1))
        for name, old in self.values.items():
            if values.get(name) != old:
                self.stale.setdefault(name, set()).add(old)
        self.values = dict(values)
        for name, new in values.items():
            self.stale.get(name, set()).discard(new)  # 新值不能同时是被取代的旧值
        self.expires = {k: v for k, v in expires.items() if k in self.values}
        self.tracked = bool(self.values)
        self._seq.clear()
        self.seen_logged_in = False
        self.release_login(self.floor)

    def circuit_open(self) -> bool:
        return self.tracked and self.login_lost

    def login_eligible(self) -> bool:
        """只有 probe 显式声明了登录 cookie 名, 且设置里配了其中之一的站才受熔断管."""
        return self.tracked and any(name in self.values for name in self.login_names)

    def trip_login(self, detail: str | None = None, *, strong: bool = True, seq: int | None = None) -> bool:
        """判定登录失效. 强信号一次就进入熔断; 弱信号要先见过「已登录」, 或连续 ``WEAK_LIMIT`` 次.

        返回是否新进入 (已在该状态返回 ``False``). 没配登录 cookie 的站不受影响; ``seq`` 不大于 ``floor`` 的请求 (重置前发出) 忽略.
        """
        if not self.login_eligible() or self.login_lost or (seq is not None and seq <= self.login_floor):
            return False
        if not strong:
            self.weak_count += 1
            if not self.seen_logged_in and self.weak_count < WEAK_LIMIT:
                return False
        self.login_lost = True
        self.login_lost_detail = detail
        self.login_lost_at = time.time()
        return True

    def note_logged_in(self, seq: int | None = None) -> None:
        """页面显示已登录 (本进程里确认过 cookie 有效): 弱信号计数清零."""
        if seq is not None and seq <= self.login_floor:
            return
        self.seen_logged_in = True
        self.weak_count = 0

    # -- 账号停用 ----------------------------------------------------------

    def suspend(self, until: float, now: float) -> bool:
        """记下账号停用到 ``until``; 返回是否是新进入 / 恢复时间有变."""
        changed = self.suspended_until != until
        self.suspended_until = until
        if self.suspended_at is None or changed:
            self.suspended_at = now
        self.probing_since = None
        return changed

    def suspension_active(self, now: float) -> bool:
        return self.suspended_until is not None and now < self.suspended_until

    def clear_suspension(self) -> bool:
        was = self.suspended_until is not None
        self.suspended_until = None
        self.suspended_at = None
        self.probing_since = None
        return was

    # -- 请求预算 ----------------------------------------------------------

    def _prune(self, now: float) -> None:
        cut = now - DAY
        if self.hits and self.hits[0] <= cut:
            self.hits = [t for t in self.hits if t > cut]

    def record_hit(self, now: float) -> None:
        self._prune(now)
        self.hits.append(now)

    def budget_exhausted(self, now: float) -> bool:
        self._prune(now)
        if self.daily_limit and len(self.hits) >= self.daily_limit:
            return True
        if self.hourly_limit:
            cut = now - HOUR
            return sum(1 for t in self.hits if t > cut) >= self.hourly_limit
        return False

    def budget_used(self, now: float) -> tuple[int, int]:
        """(最近 1 小时, 最近 24 小时) 已发出的请求数."""
        self._prune(now)
        cut = now - HOUR
        return sum(1 for t in self.hits if t > cut), len(self.hits)

    def gate(self, now: float) -> tuple[str | None, bool]:
        """发请求前的总闸: ``(跳过原因的 detail, 本次是否是到期后的探测)``; 原因 ``None`` = 放行.

        顺序: 账号停用 (到期前、或探测在途) → 登录熔断 → 请求预算. 到期后第一个放行的是探测 (占住探测位, 结束时 ``end_probe``).
        """
        probe = False
        if self.suspended_until is not None:
            if now < self.suspended_until:
                return ACCOUNT_SUSPENDED_DETAIL, False
            if self.probing_since is not None and now - self.probing_since < PROBE_TIMEOUT:
                return ACCOUNT_SUSPENDED_DETAIL, False
            probe = True
        if self.circuit_open():
            return CIRCUIT_OPEN_DETAIL, False
        if self.budget_exhausted(now):
            return BUDGET_EXHAUSTED_DETAIL, False
        if self.share_used_up(now):
            return BACKFILL_SHARE_DETAIL, False
        if probe:
            self.probing_since = now
        return None, probe

    def blocked(self, now: float) -> str | None:
        """(fork) ``gate`` 会不会挡下 (不占探测位、不改状态): 多账号选账号时用, 被挡的账号不分到刮削."""
        if self.suspended_until is not None and (
            now < self.suspended_until or (self.probing_since is not None and now - self.probing_since < PROBE_TIMEOUT)
        ):
            return ACCOUNT_SUSPENDED_DETAIL
        if self.circuit_open():
            return CIRCUIT_OPEN_DETAIL
        if self.budget_exhausted(now):
            return BUDGET_EXHAUSTED_DETAIL
        return None

    def end_probe(self) -> None:
        self.probing_since = None

    def request_gate(self, now: float, *, probe: bool) -> str | None:
        """逐请求闸门 (已占到并发名额、取到限速许可, 马上要发出): 排队期间站点被停用 / 预算用完了就不发.

        停用到期前一律不放行; 到期后只有探测请求自己放行. 返回跳过原因的 detail, ``None`` = 放行.
        """
        if self.suspended_until is not None and not (probe and now >= self.suspended_until):
            return ACCOUNT_SUSPENDED_DETAIL
        if self.budget_exhausted(now):
            return BUDGET_EXHAUSTED_DETAIL
        if self.share_used_up(now):
            return BACKFILL_SHARE_DETAIL
        return None

    def confirm_probe(self, now: float, *, probe: bool) -> bool:
        """探测请求取回了正常页面: 停用已到期时才解除 (别的请求、到期前的正常页面都不能解除); 返回是否解除了."""
        if probe and self.suspended_until is not None and now >= self.suspended_until:
            return self.clear_suspension()
        return False

    def release_login(self, floor: int | None = None) -> bool:
        was = self.login_lost
        if floor is not None:
            self.login_floor = max(self.login_floor, floor)  # 只给登录信号设下限, 不动 cookie 更新的下限
        self.login_lost = False
        self.login_lost_detail = None
        self.login_lost_at = None
        self.weak_count = 0
        return was


@contextlib.contextmanager
def account_bound(key: str) -> Generator[None]:
    """(fork) 块内按会话键 ``key`` 这个账号发请求 (登录检查用; 刮削由 ``net/site_accounts.py`` 选账号)."""
    token = bound_session.set(key)
    try:
        yield
    finally:
        bound_session.reset(token)


LONG_EXIT_WAIT = 30.0
"""(fork) 多账号站: 账号的出口要等超过这么久时, 不当作能用的账号 (与 ``proxy_pool.ALL_COOLING_WAIT_MAX`` 相同)."""


@dataclass(slots=True)
class AccountUse:
    """(fork) 多账号: 按会话键记正在绑定的刮削数、最近一次被选的先后, 与人机验证没过之后歇到什么时候 (``SessionStore`` 的单调时钟)."""

    active: dict[str, int] = field(default_factory=dict)
    picked: dict[str, int] = field(default_factory=dict)
    rest: dict[str, float] = field(default_factory=dict)
    turn: int = 0


class SessionStore:
    """全部站点的会话. 进程内一份, 跨热重载保留."""

    def __init__(
        self,
        persist: PersistFn | None = None,
        *,
        min_interval: float = DEFAULT_PERSIST_INTERVAL,
        clock: Callable[[], float] = time.monotonic,
        on_login_state: Callable[[str, bool], None] | None = None,
        on_suspension: Callable[[str, float | None], None] | None = None,
        state_path: Path | None = None,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._persist = persist
        self._min_interval = min_interval
        self._clock = clock
        self.on_login_state = on_login_state
        self.on_suspension = on_suspension
        self.wall_clock = wall_clock
        self._state_path = state_path
        self._state: dict[str, dict[str, Any]] = self._load_state()
        """文件里读到的各站状态 (停用时间 / 请求时间): 站点会话建好时套上去, 文件里有而设置里没有的站原样带着写回."""
        self._sessions: dict[str, SiteSession] = {}
        self._backfill_hits: dict[str, list[float]] = {}
        """(fork) 各站缺项补问发出的请求时间, 由该站全部账号的会话共用."""
        self._removed: dict[str, SiteSession] = {}
        """(fork) 设置里删掉 / 停用的账号: 已经绑定它的刮削还用它做完 (不能换成主账号的登录态从它的出口发出), 之后的刮削选不到它."""
        self._disabled: set[str] = set()
        """``_removed`` 里只是停用的: 再启用时接着用同一个会话 (请求记录、停用时间、还没写回设置的 cookie). 删掉的同名重建算新账号."""
        self.exit_wait: Callable[[str], float] | None = None
        """(fork) 多账号站的账号的出口还要等多少秒才能用 (``ExitRouter.account_wait``), 建网络栈时接上."""
        self.account_use = AccountUse()
        """(fork) 多账号: 各账号正在绑定的刮削数与最近一次被选的时间 (``net/site_accounts.py``)."""
        self._known: dict[str, _Cookies] = {}
        """每站最近一次与设置对齐的内容 (同步时读到的, 或我们写回的): 设置与它不同就是用户改了."""
        self._dirty: set[str] = set()
        self._last_flush: dict[str, float] = {}
        self._timer: asyncio.TimerHandle | None = None
        self._state_timer: asyncio.TimerHandle | None = None  # (fork, Q413) 请求计数的延后写盘
        self._state_saved_at = float("-inf")  # (fork, Q413)
        self._counter = itertools.count(1)
        self.last_seq = 0

    def clock(self) -> float:
        return self._clock()

    def next_seq(self) -> int:
        self.last_seq = next(self._counter)
        return self.last_seq

    def get(self, site: str) -> SiteSession | None:
        return self._sessions.get(site)

    def bound(self, key: str) -> SiteSession | None:
        """(fork) 正在进行的刮削绑定的会话; 期间账号被删掉 / 停用的也给."""
        return self._sessions.get(key) or self._removed.get(key)

    def sessions(self) -> dict[str, SiteSession]:
        """各站主账号的会话; 其他账号见 ``accounts``."""
        return {key: session for key, session in self._sessions.items() if ACCOUNT_SEP not in key}

    def accounts(self, site: str) -> list[SiteSession]:
        """(fork) 这个站可以分到刮削的账号, 主账号在前. 有其他账号时只算有登录 cookie 的 (都没有就只有主账号)."""
        primary = self._sessions.get(site)
        if primary is None:
            return []
        prefix = f"{site}{ACCOUNT_SEP}"
        others = [
            s
            for key, s in self._sessions.items()
            if key.startswith(prefix) and s.login_eligible() and self._exit_wait(key) != math.inf
        ]
        if not others:
            return [primary]
        return [primary, *others] if primary.login_eligible() else others

    def _exit_wait(self, key: str) -> float:
        return self.exit_wait(key) if self.exit_wait is not None else 0.0

    def open_accounts(self, site: str) -> list[SiteSession]:
        """(fork) 现在能发请求的账号: 没停用、没掉登录、预算没用完, 多账号站的出口也不用等很久 (``LONG_EXIT_WAIT``)."""
        now = self.wall_clock()
        return [s for s in self.accounts(site) if s.blocked(now) is None and self._exit_wait(s.site) <= LONG_EXIT_WAIT]

    def sync(
        self,
        site_configs: Mapping[str, SiteConfig],
        domains: Mapping[str, frozenset[str]],
        login_names: Mapping[str, frozenset[str]] | None = None,
    ) -> None:
        """与设置对齐 (启动与每次热重载). 设置里的 cookie 与上次对齐的一致就保留内存里更新的会话, 不一致 (用户改过) 就重置.

        (fork) 多账号: ``SITES_WITH_ACCOUNTS`` 里的站, ``accounts`` 里启用的每个账号各一个会话 (键 ``<站名>@<账号名>``, 域与登录 cookie 名同站点,
        请求预算没填就跟站点); 设置里删掉 / 停用的账号会话一并去掉.
        """
        wanted: set[str] = set()
        for site, cfg in site_configs.items():
            site = str(site)
            site_domains = domains.get(site, frozenset())
            names = login_names.get(site, frozenset()) if login_names is not None else None
            self._sync_one(site, cfg.cookie, cfg.cookie_expires, site_domains, names, cfg.hourly_limit, cfg.daily_limit)
            if site not in SITES_WITH_ACCOUNTS:
                continue
            for name, account in cfg.accounts.items():
                if not account.enabled:
                    continue
                key = account_key(site, name)
                wanted.add(key)
                self._sync_one(
                    key,
                    account.cookie,
                    account.cookie_expires,
                    site_domains,
                    names,
                    account.hourly_limit if account.hourly_limit is not None else cfg.hourly_limit,
                    account.daily_limit if account.daily_limit is not None else cfg.daily_limit,
                )
        existing = {account_key(str(site), name) for site, cfg in site_configs.items() for name in cfg.accounts}
        for key in [k for k in self._sessions if ACCOUNT_SEP in k and k not in wanted]:
            self._save_state()  # 停用的账号之后不再更新状态文件, 先存下现在的
            session = self._removed[key] = self._sessions.pop(key)
            self._disabled.add(key)  # 还没写回设置的 cookie 照常写回 (``_flush_site``)
            if session.login_lost:
                self._notify(key, lost=False)
            if session.suspended_until is not None:
                self._notify_suspension(key, None)
        gone = [k for k in {*self._disabled, *self._state} if ACCOUNT_SEP in k and k not in existing]
        for key in gone:
            self._disabled.discard(key)
            self._dirty.discard(key)
            self._known.pop(key, None)
            self._state.pop(key, None)
        if gone:
            self._save_state()

    def _sync_one(
        self,
        key: str,
        cookie: Mapping[str, str],
        cookie_expires: Mapping[str, float],
        site_domains: frozenset[str],
        names: frozenset[str] | None,
        hourly_limit: int | None,
        daily_limit: int | None,
    ) -> None:
        values = {k: str(v) for k, v in cookie.items()}
        expires = dict(cookie_expires)
        session = self._sessions.get(key)
        old = self._removed.pop(key, None) if session is None else None
        if old is not None and key in self._disabled:
            # 停用后又启用: 接着用原来的会话, 设置里的 cookie 改过的话下面会重置
            session = self._sessions[key] = old
            if old.login_lost:
                self._notify(key, lost=True)
            if old.suspended_until is not None:
                self._notify_suspension(key, old.suspended_until)
        self._disabled.discard(key)
        if session is None:
            session = self._sessions[key] = SiteSession(key, values, expires, domains=site_domains)
            session.backfill_hits = self._backfill_hits.setdefault(split_account_key(key)[0], session.backfill_hits)
            if old is not None:  # 删掉后同名重建: 原来那个账号还没回来的应答不认
                session.floor = session.login_floor = self.last_seq
            if names is not None:
                session.login_names = names
            self._apply_state(session)
            session.hourly_limit = hourly_limit or None
            session.daily_limit = daily_limit or None
            self._known[key] = (dict(values), dict(expires))
            return
        session.hourly_limit = hourly_limit or None
        session.daily_limit = daily_limit or None
        session.domains = site_domains
        if names is not None:
            session.login_names = names
        if self._known.get(key) != (values, expires):
            was_lost = session.login_lost
            session.reset(values, expires, self.last_seq)
            self._known[key] = (dict(values), dict(expires))
            self._dirty.discard(key)
            if was_lost:
                logger.info("site cookie changed, login circuit released", site=key)
                self._notify(key, lost=False)

    def _host_sessions(self, host: str) -> list[SiteSession]:
        """(fork) 覆盖这个 host 的会话: 当前刮削绑定了账号且它覆盖该 host 就只用它; 否则只用主账号的会话."""
        bound = bound_session.get()
        if bound is not None:
            session = self.bound(bound)
            if session is not None and session.covers(host):
                return [session]
        return [s for k, s in self._sessions.items() if ACCOUNT_SEP not in k and s.covers(host)]

    def trip_login(self, site: str, detail: str | None = None, *, strong: bool = True, seq: int | None = None) -> None:
        session = self.bound(site)
        if session is not None and session.trip_login(detail, strong=strong, seq=seq):
            logger.warning("site login lost, scraping paused until cookie updated or retried", site=site, detail=detail)
            if site in self._sessions:  # 设置里已经删掉 / 停用的账号不告警: 之后没有地方能解除
                self._notify(site, lost=True)

    def note_logged_in(self, site: str, seq: int | None = None) -> None:
        session = self.bound(site)
        if session is not None:
            session.note_logged_in(seq)

    def release_login(self, site: str) -> bool:
        """解除熔断 (手动重试 / 导入 cookie / 测试登录成功): 此刻之前发出的请求的结果不再认, 值没变也能解除."""
        session = self._sessions.get(site)
        if session is None or not session.release_login(self.last_seq):
            return False
        logger.info("site login circuit released manually", site=site)
        self._notify(site, lost=False)
        return True

    # -- 总闸: 账号停用 / 请求预算 -------------------------------------------

    def gate(self, site: str) -> tuple[str | None, bool]:
        """``SiteSession.gate`` 的入口; 没有该站会话时放行."""
        session = self.bound(site)
        if session is None:
            return None, False
        detail, probe = session.gate(self.wall_clock())
        if probe:
            self._save_state()  # 探测位占用也记一笔 (进程在探测中被杀, 重启后不必等 PROBE_TIMEOUT 以外的东西)
        return detail, probe

    def end_probe(self, site: str) -> None:
        session = self.bound(site)
        if session is not None:
            session.end_probe()

    def request_gate(self, host: str) -> str | None:
        """``SiteSession.request_gate`` 的入口: 覆盖这个 host 的站点会话里, 有一个不放行就返回它的原因."""
        now = self.wall_clock()
        probe = probe_active.get()
        for session in self._host_sessions(host):
            if (detail := session.request_gate(now, probe=probe)) is not None:
                return detail
        return None

    def confirm_probe(self, site: str) -> bool:
        """到期后的探测请求取回了正常页面: 解除停用 (只有探测请求能解除, 见 ``SiteSession.confirm_probe``)."""
        session = self.bound(site)
        if session is None or not session.confirm_probe(self.wall_clock(), probe=probe_active.get()):
            return False
        self._save_state()
        logger.info("site account suspension cleared by probe", site=site)
        self._notify_suspension(site, None)
        return True

    def suspend(self, site: str, until: float | None = None) -> float | None:
        """识别到账号停用页: 立即熔断到 ``until`` (没解析出恢复时间按 ``DEFAULT_SUSPEND_SECONDS`` 算); 返回实际记下的恢复时间."""
        session = self.bound(site)
        if session is None:
            return None
        now = self.wall_clock()
        target = resolve_suspend_until(until, now)
        changed = session.suspend(target, now)
        self._save_state()
        if changed:
            logger.warning("site account suspended, scraping paused until it is restored", site=site, until=target)
            if site in self._sessions:
                self._notify_suspension(site, target)
        return target

    def clear_suspension(self, site: str) -> bool:
        """探测取回了正常页面 / 手动 ``force`` 重试: 停用解除."""
        session = self._sessions.get(site)
        if session is None or not session.clear_suspension():
            return False
        self._save_state()
        logger.info("site account suspension cleared", site=site)
        self._notify_suspension(site, None)
        return True

    def announce_suspensions(self) -> None:
        """启动时把状态文件里还没解除的停用通知出去 (告警栏), 重启后用户仍看得到."""
        for site, session in self._sessions.items():
            if session.suspended_until is not None:
                self._notify_suspension(site, session.suspended_until)

    def suspension(self, site: str) -> float | None:
        """停用到什么时候 (到期前才返回; 到期后等探测, 返回 ``None``)."""
        session = self._sessions.get(site)
        if session is None or not session.suspension_active(self.wall_clock()):
            return None
        return session.suspended_until

    def record_request(self, host: str) -> None:
        """``WebClient`` 每真正发出一个请求 (含重试、换指纹重发、浏览器渲染) 就记一笔, 数请求预算."""
        now = self.wall_clock()
        hit = False
        shares = _BACKFILL_SHARE.get() or {}  # (fork)
        for session in self._host_sessions(host):
            if session.hourly_limit or session.daily_limit:
                session.record_hit(now)
                hit = True
            if split_account_key(session.site)[0] in shares:
                session.backfill_hits.append(now)
                hit = True
        if hit:
            self._save_state_soon()

    def _save_state_soon(self) -> None:
        """(fork, Q413) 只多记了请求时间时不必每次重写整份状态文件: 间隔 ``STATE_SAVE_INTERVAL_S`` 内的并成一次 (停用等
        其它变化照旧立即写); 退出前 ``flush`` 补写. 没有事件循环 (同步调用) 时立即写."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._save_state()
            return
        wait = self._state_saved_at + STATE_SAVE_INTERVAL_S - self._clock()
        if wait <= 0:
            self._state_saved_at = self._clock()
            self._save_state()
        elif self._state_timer is None:
            self._state_timer = loop.call_later(wait, self._save_pending_state)

    def _save_pending_state(self) -> None:
        """(fork, Q413) 把延后的请求计数写下去."""
        if self._state_timer is None:
            return
        self._state_timer.cancel()
        self._state_timer = None
        self._state_saved_at = self._clock()
        self._save_state()

    def budget_status(self, site: str) -> tuple[int, int] | None:
        session = self._sessions.get(site)
        return session.budget_used(self.wall_clock()) if session is not None else None

    def backfill_sent(self, site: str) -> int:
        """(fork) 缺项补问最近 24 小时对这个站真正发出的请求数."""
        session = self._sessions.get(site)
        return session.backfill_sent(self.wall_clock()) if session is not None else 0

    def _notify_suspension(self, site: str, until: float | None) -> None:
        if self.on_suspension is not None:
            try:
                with failures.watch("suspension_notify", "账号停用的提示没发出来"):
                    self.on_suspension(site, until)
            except Exception:
                logger.warning("suspension listener failed", site=site, exc_info=True)

    # -- 状态文件 ------------------------------------------------------------

    def _load_state(self) -> dict[str, dict[str, Any]]:
        if self._state_path is None:
            return {}
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except OSError, ValueError:
            self._keep_broken_state()
            return {}
        sites = data.get("sites") if isinstance(data, dict) else None
        if not isinstance(sites, dict):
            self._keep_broken_state()  # 能解析但不是我们写的结构: 同样先留存再从空开始
            return {}
        return {str(k): v for k, v in sites.items() if isinstance(v, dict)}

    def _keep_broken_state(self) -> None:
        """状态文件解析失败: 先改名留存 (``site_state.json.bad-<时间>``, 免得下次保存把线索覆盖掉, 账号停用 / 预算记录丢了也能人工核对), 再从空开始."""
        path = self._state_path
        if path is None:
            return
        target = path.with_name(f"{path.name}.bad-{int(self.wall_clock())}")
        title = "站点状态文件坏了, 账号停用与额度记录已从空开始"  # (fork)
        try:
            path.replace(target)
        except OSError as exc:
            logger.warning(
                "site state file unreadable and could not be set aside, starting empty", path=str(path), exc_info=True
            )
            failures.note("site_state_broken", title, exc, threshold=1, hint="如有账号被停用过, 请先别大量刮削")
            return
        logger.warning("site state file unreadable, set aside and starting empty", path=str(path), kept=str(target))
        failures.note("site_state_broken", title, f"原文件已改名为 {target.name}", threshold=1, hint="请人工核对")

    def _apply_state(self, session: SiteSession) -> None:
        entry = self._state.get(session.site)
        if not entry:
            return
        until = entry.get("suspended_until")
        if isinstance(until, int | float):
            session.suspended_until = float(until)
            at = entry.get("suspended_at")
            session.suspended_at = float(at) if isinstance(at, int | float) else None
        hits = entry.get("hits")
        if isinstance(hits, list):
            session.hits = sorted(float(t) for t in hits if isinstance(t, int | float))
            session._prune(self.wall_clock())
        sent = entry.get("backfill_hits")
        if isinstance(sent, list):
            session.backfill_hits[:] = sorted(float(t) for t in sent if isinstance(t, int | float))

    def _save_state(self) -> None:
        """整份原子写 (临时文件 + 替换). 失败只记警告: 状态丢了最坏是重启后少记一段预算, 不能挡住刮削."""
        if self._state_timer is not None:  # (fork, Q413) 这次整份写出, 延后的那次不必再写
            self._state_timer.cancel()
            self._state_timer = None
        if self._state_path is None:
            return
        now = self.wall_clock()
        merged = dict(self._state)
        for site, session in self._sessions.items():
            session._prune(now)
            entry: dict[str, Any] = {}
            if session.suspended_until is not None:
                entry["suspended_until"] = session.suspended_until
                if session.suspended_at is not None:
                    entry["suspended_at"] = session.suspended_at
            if session.hits:
                entry["hits"] = [round(t, 1) for t in session.hits]
            if ACCOUNT_SEP not in site and session.backfill_sent(now):
                entry["backfill_hits"] = [round(t, 1) for t in session.backfill_hits]
            if entry:
                merged[site] = entry
            else:
                merged.pop(site, None)
        self._state = merged
        try:
            with failures.watch("site_state_save", "站点状态存不下, 重启后额度与停用记录会丢"):
                write_via_unique_tmp(
                    self._state_path, json.dumps({"sites": merged}, ensure_ascii=False).encode("utf-8")
                )
        except OSError as exc:
            logger.warning("persisting site state failed", error=type(exc).__name__)

    def _notify(self, site: str, *, lost: bool) -> None:
        if self.on_login_state is not None:
            try:
                with failures.watch("login_notify", "掉登录的提示没发出来"):
                    self.on_login_state(site, lost)
            except Exception:
                logger.warning("login state listener failed", site=site, exc_info=True)

    # -- Set-Cookie 回写 -------------------------------------------------

    def observe(self, url: str, seq: int, set_cookie_headers: Iterable[str | tuple[str, str]]) -> None:
        """``WebClient`` 收到应答后调用; ``seq`` 是该请求发出时领的序号. 头可以是 ``(那一跳的 URL, 原文)``, 逐跳按各自的主机归属."""
        now = time.time()
        for entry in set_cookie_headers:
            hop_url, header = entry if isinstance(entry, tuple) else (url, entry)
            host = (urlparse(hop_url or url).hostname or "").lower()
            if not host:
                continue
            item = parse_set_cookie(header, now)
            if item is None:
                continue
            owners = [s for s in self._host_sessions(host) if s.tracked]
            # 多个站共用一个注册域时, 只给已经有这个名字的站; 只有一个站覆盖时全收.
            targets = [s for s in owners if item.name in s.values] or (owners if len(owners) == 1 else [])
            for session in targets:
                if session.apply([item], seq):
                    self._mark_dirty(session.site)

    def _mark_dirty(self, site: str) -> None:
        self._dirty.add(site)
        self.flush_due()

    def flush_due(self) -> None:
        """写盘间隔已到的脏站点立即写; 没到的挂一个定时器到点再写."""
        if not self._dirty:
            return
        now = self._clock()
        wait: float | None = None
        for site in sorted(self._dirty):
            remaining = self._last_flush.get(site, float("-inf")) + self._min_interval - now
            if remaining <= 0:
                self._flush_site(site)
            else:
                wait = remaining if wait is None else min(wait, remaining)
        if wait is not None and self._dirty and self._timer is None:
            with contextlib.suppress(RuntimeError):  # 没有事件循环 (同步调用): 下一次观察或 flush 再写
                self._timer = asyncio.get_running_loop().call_later(wait, self._on_timer)

    def _on_timer(self) -> None:
        self._timer = None
        self.flush_due()

    def flush(self) -> None:
        """立即写出全部脏站点 (退出前调用), 不受间隔限制."""
        self._save_pending_state()  # (fork, Q413)
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        for site in sorted(self._dirty):
            self._flush_site(site)

    def _flush_site(self, site: str) -> None:
        session = self._sessions.get(site) or (self._removed.get(site) if site in self._disabled else None)
        self._dirty.discard(site)
        if session is None or self._persist is None:
            return
        known = self._known.get(site)
        snapshot = _keep_saved_cookies(site, session, known)
        if known == snapshot:
            return  # 与设置里的一致: 不重复写
        self._last_flush[site] = self._clock()
        try:
            stored = self._persist(site, *snapshot, known)
        except SettingsChanged:
            # 设置里的 cookie 已经不是我们上次对齐的内容 (用户刚改过): 不覆盖, 交给下一次 sync 重置会话.
            logger.info("site cookie settings changed meanwhile, session write-back skipped", site=site)
            return
        except Exception as exc:
            # 只记异常类型: 异常文本可能带着请求或配置里的值.
            logger.warning("persisting site session cookies failed", site=site, error=type(exc).__name__)
            self._dirty.add(site)
            return
        # 以写完后设置里实际存的值为准 (如 ``_drop_stale_cookie_expires`` 可能删掉了过期时间), 否则之后会被误判成用户改过.
        self._known[site] = (dict(stored[0]), dict(stored[1])) if stored is not None else snapshot
        logger.info("site session cookies persisted", site=site, names=sorted(snapshot[0]))


def _keep_saved_cookies(site: str, session: SiteSession, known: _Cookies | None) -> _Cookies:
    """(fork) 要写回设置的 cookie: 会话当前的值, 加上设置里已存、却被服务器删掉 (或已过期) 的项.

    登出页、封锁页、人机验证页常带「删除 cookie」的 Set-Cookie; 照写回去设置里的登录就没了, 用户只看到 cookie 莫名变空.
    服务器的删除只影响本进程的会话 (不再发送, 登录失效由熔断提示), 设置里的项只有用户自己能删 (导入替换 / 设置页).
    """
    values, expires = dict(session.values), dict(session.expires)
    if known is None:
        return values, expires
    kept = sorted(name for name in known[0] if name not in values)
    for name in kept:
        values[name] = known[0][name]
        if name in known[1]:
            expires[name] = known[1][name]
    if kept:
        logger.warning("site deleted saved cookies, settings keep them", site=site, names=kept)
    return values, expires
