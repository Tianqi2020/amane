"""配了 cookie 的站点的会话状态: 服务器下发的 Set-Cookie 回写、持久化去抖, 以及登录失效熔断.

问题: 站点设置里的 cookie (``SiteConfig.cookie``) 是导入时的一份快照. 请求时把它显式传给 curl, 同名键会盖过 curl 会话 jar
里服务器刚下发的新值 (如 javdb 的 ``_jdb_session`` 会滚动更新), 程序于是永远拿旧会话访问, 直到站点判为未登录.

做法: 每个站一个 ``SiteSession`` 保存「当前有效」的 cookie, 请求用它而不是设置里的旧值; ``WebClient`` 收到应答后把
Set-Cookie 交给 ``SessionStore.observe``, 它按站点域名找到会话并更新. 更新后的值经 ``persist`` 回调写回设置 (接设置的热更新与保存),
重启后仍用最新值. 会话对象跨热重载保留 (``SessionStore.sync`` 只在设置里的 cookie 被用户改过时才重置).

并发: 每次请求发出时领一个单调序号, 同名 cookie 只接受序号更大的更新 (晚发出的请求看到的是更新的服务器状态),
旧请求的应答晚到也不会反向覆盖. 删除 (``Max-Age<=0`` 或已过期的 ``Expires``) 同样带序号, 并留墓碑防止被旧值复活.

持久化去抖: 值没变不写; 两次写盘至少隔 ``min_interval`` 秒, 间隔内的变更挂起, 到点由定时器 (或下一次观察) 合并写一次.

熔断: 配了 cookie 的站点一旦判定登录失效, 会话进入 ``login_lost``, 刮削在发请求前直接跳过 (``Crawler.fetch``);
用户改了该站的 cookie 设置 (``sync`` 重置会话) 或手动重试 (``SiteSession.release_login``) 后解除.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import structlog

from .cookie_import import registered_domain

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from ..config import SiteConfig

logger = structlog.get_logger()

DEFAULT_PERSIST_INTERVAL = 60.0
"""两次把会话 cookie 写回设置之间的最小间隔 (秒)."""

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


def response_set_cookies(resp: Any) -> list[str]:
    """应答 (含重定向途中各跳) 的全部 ``Set-Cookie`` 头原文."""
    out: list[str] = []
    history = list(getattr(resp, "history", None) or ())
    for item in (*history, resp):
        headers = getattr(item, "headers", None)
        if headers is None:
            continue
        get_list = getattr(headers, "get_list", None)
        values = get_list("set-cookie") if get_list is not None else [headers.get("set-cookie")]
        out.extend(v for v in values if v)
    return out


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
        self.login_lost = False
        self.login_lost_detail: str | None = None
        self.login_lost_at: float | None = None

    def covers(self, host: str) -> bool:
        host = host.lower()
        return any(host == d or host.endswith("." + d) for d in self.domains)

    def apply(self, cookies: Iterable[SetCookie], seq: int) -> bool:
        """按序号合并服务器下发的 cookie; 返回值是否有变化. 域属性指向站点之外的项忽略."""
        changed = False
        for item in cookies:
            if item.domain is not None and registered_domain(item.domain) not in self.domains:
                continue
            if seq <= self._seq.get(item.name, 0):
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

    def reset(self, values: Mapping[str, str], expires: Mapping[str, float]) -> None:
        """设置里的 cookie 被用户改过: 以设置为准重来, 熔断一并解除."""
        self.values = dict(values)
        self.expires = {k: v for k, v in expires.items() if k in self.values}
        self.tracked = bool(self.values)
        self.stale.clear()
        self._seq.clear()
        self.release_login()

    def circuit_open(self) -> bool:
        return self.tracked and self.login_lost

    def trip_login(self, detail: str | None = None) -> bool:
        """进入登录失效状态; 返回是否新进入 (已在该状态返回 ``False``). 没配 cookie 的站不受影响."""
        if not self.tracked or self.login_lost:
            return False
        self.login_lost = True
        self.login_lost_detail = detail
        self.login_lost_at = time.time()
        return True

    def release_login(self) -> bool:
        was = self.login_lost
        self.login_lost = False
        self.login_lost_detail = None
        self.login_lost_at = None
        return was


class SessionStore:
    """全部站点的会话. 进程内一份, 跨热重载保留."""

    def __init__(
        self,
        persist: Callable[[str, dict[str, str], dict[str, float]], None] | None = None,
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
        self._known: dict[str, tuple[dict[str, str], dict[str, float]]] = {}
        """每站最近一次与设置对齐的内容 (同步时读到的, 或我们写回的): 设置与它不同就是用户改了."""
        self._dirty: set[str] = set()
        self._last_flush: dict[str, float] = {}
        self._timer: asyncio.TimerHandle | None = None
        self._counter = itertools.count(1)

    def next_seq(self) -> int:
        return next(self._counter)

    def get(self, site: str) -> SiteSession | None:
        return self._sessions.get(site)

    def sessions(self) -> dict[str, SiteSession]:
        return dict(self._sessions)

    def sync(self, site_configs: Mapping[str, SiteConfig], domains: Mapping[str, frozenset[str]]) -> None:
        """与设置对齐 (启动与每次热重载). 设置里的 cookie 与上次对齐的一致就保留内存里更新的会话, 不一致 (用户改过) 就重置."""
        for site, cfg in site_configs.items():
            site = str(site)
            values = {k: str(v) for k, v in cfg.cookie.items()}
            expires = dict(cfg.cookie_expires)
            site_domains = domains.get(site, frozenset())
            session = self._sessions.get(site)
            if session is None:
                self._sessions[site] = SiteSession(site, values, expires, domains=site_domains)
                self._known[site] = (dict(values), dict(expires))
                continue
            session.domains = site_domains
            if self._known.get(site) != (values, expires):
                was_lost = session.login_lost
                session.reset(values, expires)
                self._known[site] = (dict(values), dict(expires))
                self._dirty.discard(site)
                if was_lost:
                    logger.info("site cookie changed, login circuit released", site=site)
                    self._notify(site, lost=False)

    def trip_login(self, site: str, detail: str | None = None) -> None:
        session = self._sessions.get(site)
        if session is not None and session.trip_login(detail):
            logger.warning("site login lost, scraping paused until cookie updated or retried", site=site, detail=detail)
            self._notify(site, lost=True)

    def release_login(self, site: str) -> bool:
        session = self._sessions.get(site)
        if session is None or not session.release_login():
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

    def observe(self, url: str, seq: int, set_cookie_headers: Iterable[str]) -> None:
        """``WebClient`` 收到应答后调用; ``seq`` 是该请求发出时领的序号."""
        host = (urlparse(url).hostname or "").lower()
        if not host:
            return
        now = time.time()
        parsed = [c for h in set_cookie_headers if (c := parse_set_cookie(h, now)) is not None]
        if not parsed:
            return
        owners = [s for s in self._sessions.values() if s.tracked and s.covers(host)]
        if not owners:
            return
        for item in parsed:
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
        if self._known.get(site) == snapshot:
            return  # 与设置里的一致: 不重复写
        self._last_flush[site] = self._clock()
        try:
            self._persist(site, *snapshot)
        except Exception:
            logger.warning("persisting site session cookies failed", site=site, exc_info=True)
            self._dirty.add(site)
            return
        self._known[site] = snapshot
        logger.info("site session cookies persisted", site=site, names=sorted(snapshot[0]))
