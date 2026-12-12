"""配了 cookie 的站点的会话状态: 服务器下发的 Set-Cookie 回写、持久化去抖, 以及登录失效熔断.

问题: 站点设置里的 cookie (``SiteConfig.cookie``) 是导入时的一份快照. 请求时把它显式传给 curl, 同名键会盖过 curl 会话 jar
里服务器刚下发的新值 (如 javdb 的 ``_jdb_session`` 会滚动更新), 程序于是永远拿旧会话访问, 直到站点判为未登录.

做法: 每个站一个 ``SiteSession`` 保存「当前有效」的 cookie, 请求用它而不是设置里的旧值; ``WebClient`` 收到应答后把
Set-Cookie 交给 ``SessionStore.observe``, 它按站点域名找到会话并更新. 更新后的值经 ``persist`` 回调写回设置 (接设置的热更新与保存),
重启后仍用最新值. 会话对象跨热重载保留 (``SessionStore.sync`` 只在设置里的 cookie 被用户改过时才重置).

并发: 每次请求发出时领一个单调序号, 同名 cookie 只接受序号更大的更新 (晚发出的请求看到的是更新的服务器状态),
旧请求的应答晚到也不会反向覆盖. 删除 (``Max-Age<=0`` 或已过期的 ``Expires``) 同样带序号, 并留墓碑防止被旧值复活.

持久化去抖: 值没变不写; 两次写盘至少隔 ``min_interval`` 秒, 间隔内的变更挂起, 到点由定时器 (或下一次观察) 合并写一次.

熔断: 只有 probe 显式声明了登录 cookie 名、且设置里配了其中之一的站才受管 (没声明的站一律不熔断).
信号分强弱: 整页登录表单 (``reject_login_page``) 是强信号, 一次就熔断; 页面正文里的登录标记子串是弱信号, 本进程里先见过
该站「已登录」再见到「未登录」, 或连续 ``WEAK_LIMIT`` 次才熔断. 熔断后 ``Crawler.fetch`` 在发请求前直接跳过 (不算失败, 见 ``aggregate``);
用户改了该站的 cookie 设置 (``sync`` 重置会话)、导入 / 测试登录成功 (``release_login``) 或手动重试后解除.

重置 / 解除时记下序号下限 ``floor``: 之前发出的请求晚到, 既不能覆盖新 cookie, 也不能重新触发熔断.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import time
from contextvars import ContextVar
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import structlog

from .cookie_import import registered_domain

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from ..config import SiteConfig

    type _Cookies = tuple[dict[str, str], dict[str, float]]
    type PersistFn = Callable[[str, dict[str, str], dict[str, float], _Cookies | None], _Cookies | None]

logger = structlog.get_logger()

DEFAULT_PERSIST_INTERVAL = 60.0
"""两次把会话 cookie 写回设置之间的最小间隔 (秒)."""

WEAK_LIMIT = 3
"""弱信号 (页面里的「未登录」标记) 在本进程没见过「已登录」时, 连续这么多次才熔断."""

last_send_seq: ContextVar[int | None] = ContextVar("site_session_last_send_seq", default=None)
"""当前任务里最近一次真正发出的请求的序号 (``WebClient`` 占到并发名额、取完许可、合并完 cookie 后才领): 登录信号带它, 序号不大于
``login_floor`` (重置 / 解除熔断之前发出的) 的忽略; 抓取开始时清成 ``None``."""

CIRCUIT_OPEN_DETAIL = "circuit_open"
"""熔断期间被跳过的刮削记在 outcome 的 detail 上, 与真正撞到登录墙的 ``login_required`` 区分."""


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


def response_set_cookies(resp: Any) -> list[tuple[str, str]]:
    """应答 (含重定向途中各跳) 的 ``Set-Cookie`` 头原文, 每条带它所属那一跳的 URL (逐跳按各自的主机归属)."""
    out: list[tuple[str, str]] = []
    history = list(getattr(resp, "history", None) or ())
    for item in (*history, resp):
        headers = getattr(item, "headers", None)
        if headers is None:
            continue
        get_list = getattr(headers, "get_list", None)
        values = get_list("set-cookie") if get_list is not None else [headers.get("set-cookie")]
        hop = str(getattr(item, "url", "") or "")
        out.extend((hop, v) for v in values if v)
    return out


class SettingsChanged(Exception):
    """写回前发现设置里该站的 cookie 与上次对齐的不一致 (用户改过): 放弃这次写回, 由 ``SessionStore.sync`` 处理."""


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

    def release_login(self, floor: int | None = None) -> bool:
        was = self.login_lost
        if floor is not None:
            self.login_floor = max(self.login_floor, floor)  # 只给登录信号设下限, 不动 cookie 更新的下限
        self.login_lost = False
        self.login_lost_detail = None
        self.login_lost_at = None
        self.weak_count = 0
        return was


class SessionStore:
    """全部站点的会话. 进程内一份, 跨热重载保留."""

    def __init__(
        self,
        persist: PersistFn | None = None,
        *,
        min_interval: float = DEFAULT_PERSIST_INTERVAL,
        clock: Callable[[], float] = time.monotonic,
        on_login_state: Callable[[str, bool], None] | None = None,
    ) -> None:
        self._persist = persist
        self._min_interval = min_interval
        self._clock = clock
        self.on_login_state = on_login_state
        self._sessions: dict[str, SiteSession] = {}
        self._known: dict[str, _Cookies] = {}
        """每站最近一次与设置对齐的内容 (同步时读到的, 或我们写回的): 设置与它不同就是用户改了."""
        self._dirty: set[str] = set()
        self._last_flush: dict[str, float] = {}
        self._timer: asyncio.TimerHandle | None = None
        self._counter = itertools.count(1)
        self.last_seq = 0

    def next_seq(self) -> int:
        self.last_seq = next(self._counter)
        return self.last_seq

    def get(self, site: str) -> SiteSession | None:
        return self._sessions.get(site)

    def sessions(self) -> dict[str, SiteSession]:
        return dict(self._sessions)

    def sync(
        self,
        site_configs: Mapping[str, SiteConfig],
        domains: Mapping[str, frozenset[str]],
        login_names: Mapping[str, frozenset[str]] | None = None,
    ) -> None:
        """与设置对齐 (启动与每次热重载). 设置里的 cookie 与上次对齐的一致就保留内存里更新的会话, 不一致 (用户改过) 就重置."""
        for site, cfg in site_configs.items():
            site = str(site)
            values = {k: str(v) for k, v in cfg.cookie.items()}
            expires = dict(cfg.cookie_expires)
            site_domains = domains.get(site, frozenset())
            session = self._sessions.get(site)
            if session is None:
                self._sessions[site] = SiteSession(site, values, expires, domains=site_domains)
                if login_names is not None:
                    self._sessions[site].login_names = login_names.get(site, frozenset())
                self._known[site] = (dict(values), dict(expires))
                continue
            session.domains = site_domains
            if login_names is not None:
                session.login_names = login_names.get(site, frozenset())
            if self._known.get(site) != (values, expires):
                was_lost = session.login_lost
                session.reset(values, expires, self.last_seq)
                self._known[site] = (dict(values), dict(expires))
                self._dirty.discard(site)
                if was_lost:
                    logger.info("site cookie changed, login circuit released", site=site)
                    self._notify(site, lost=False)

    def trip_login(self, site: str, detail: str | None = None, *, strong: bool = True, seq: int | None = None) -> None:
        session = self._sessions.get(site)
        if session is not None and session.trip_login(detail, strong=strong, seq=seq):
            logger.warning("site login lost, scraping paused until cookie updated or retried", site=site, detail=detail)
            self._notify(site, lost=True)

    def note_logged_in(self, site: str, seq: int | None = None) -> None:
        session = self._sessions.get(site)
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

    def _notify(self, site: str, *, lost: bool) -> None:
        if self.on_login_state is not None:
            try:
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
            owners = [s for s in self._sessions.values() if s.tracked and s.covers(host)]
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
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        for site in sorted(self._dirty):
            self._flush_site(site)

    def _flush_site(self, site: str) -> None:
        session = self._sessions.get(site)
        self._dirty.discard(site)
        if session is None or self._persist is None:
            return
        snapshot = (dict(session.values), dict(session.expires))
        known = self._known.get(site)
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
