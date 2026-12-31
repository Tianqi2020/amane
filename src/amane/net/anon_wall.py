"""(fork) 没配登录 Cookie 的站撞到登录墙时, 把整站暂停一段冷却时间.

javdb 游客按 IP 限次: 超过后搜索页整页换成登录表单 (``login_required``). 原来只让当前这部片失败, 站点不暂停, 12-20 一次匿名补图连发几十次
全部撞墙. 现在无 Cookie 的站在搜索页 **连续** 撞到登录墙 ``threshold`` 次 (中间没有一次搜索页正常) 就暂停 ``cooldown_minutes`` 分钟:
暂停期间该站的请求在发出前被拦下 (同登录熔断: 没发请求、不算失败、快照原样保留), 冷却到期放一个请求探测, 探测又撞墙立刻重新暂停,
取回正常页面则恢复. 只计搜索页 (和非无码详情页): javdb 无码条目的详情页游客打开本来就是登录页, 不是限次, 调用方不报给这里.

配了登录 Cookie 的站走原来的登录熔断 (``net.site_session``), 不归这里管. 状态只在内存里 (冷却只有几十分钟, 重启后重新数).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import structlog

from .errors import BROWSER_PAUSED_DETAIL, UNSENT_MARKS
from .site_session import SKIP_DETAILS

logger = structlog.get_logger()

ANON_WALL_DETAIL = "anonymous_login_wall"
"""被匿名登录墙暂停的请求的 ``SourceError.detail`` (outcome ``login_required``): 没发请求, 不算失败 (属于 ``SKIP_DETAILS_ALL``)."""

SKIP_DETAILS_ALL = SKIP_DETAILS | {ANON_WALL_DETAIL}
"""没发请求的跳过原因全集: 登录熔断 / 账号停用 / 预算用完, 加上匿名登录墙暂停."""

UNSENT_DETAILS: frozenset[str] = SKIP_DETAILS_ALL | UNSENT_MARKS | {BROWSER_PAUSED_DETAIL}
"""(fork) 请求根本没发出去的全部 ``SourceError.detail`` (唯一一份, 各处按需减项)."""

PAUSE_REASON = "anonymous_login_wall"

DEFAULT_THRESHOLD = 3
DEFAULT_COOLDOWN_MINUTES = 30


@dataclass
class _SiteState:
    streak: int = 0
    paused_at: float | None = None
    paused_until: float | None = None
    probing: bool = False
    total_walls: int = 0
    pauses: int = 0


@dataclass(frozen=True)
class AnonWallStatus:
    site: str
    paused: bool
    reason: str | None
    since: float | None
    until: float | None
    streak: int
    threshold: int
    pauses: int


@dataclass
class AnonWallRegistry:
    threshold: int = DEFAULT_THRESHOLD
    cooldown_minutes: int = DEFAULT_COOLDOWN_MINUTES
    clock: Callable[[], float] = field(default=time.time, repr=False)
    _sites: dict[str, _SiteState] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def _now(self) -> float:
        return self.clock()

    def configure(self, threshold: int, cooldown_minutes: int) -> None:
        self.threshold = max(1, int(threshold))
        self.cooldown_minutes = max(1, int(cooldown_minutes))

    def reset(self) -> None:
        with self._lock:
            self._sites.clear()

    def gate(self, site: str) -> str | None:
        """发请求前: 暂停期间返回 ``ANON_WALL_DETAIL``; 冷却到期后放行一个探测 (其余请求继续拦), 探测的结果由 ``note_wall`` / ``note_clear`` 定."""
        return self.gate_probe(site)[0]

    def gate_probe(self, site: str) -> tuple[str | None, bool]:
        """``gate`` 加「这次放行的是不是占了探测位的那个请求」: 占了探测位的调用方必须在结束时 ``end_probe`` (无论成败)."""
        with self._lock:
            state = self._sites.get(site)
            if state is None or state.paused_until is None:
                return None, False
            now = self._now()
            if now < state.paused_until:
                return ANON_WALL_DETAIL, False
            if state.probing:
                return ANON_WALL_DETAIL, False
            state.probing = True
            return None, True

    def note_wall(self, site: str) -> bool:
        """搜索页撞到登录墙 (调用方已确认该站没配登录 Cookie); 返回是否因此 (重新) 进入暂停."""
        with self._lock:
            state = self._sites.setdefault(site, _SiteState())
            state.total_walls += 1
            was_probing = state.probing and state.paused_until is not None
            state.probing = False
            if was_probing:
                state.streak = self.threshold  # 探测又撞墙: 马上重新暂停
            else:
                state.streak += 1
            if state.streak < self.threshold:
                return False
            now = self._now()
            state.paused_at = now
            state.paused_until = now + self.cooldown_minutes * 60
            state.pauses += 1
            streak, until = state.streak, state.paused_until
        logger.warning(
            "site paused: anonymous login wall",
            site=site,
            reason=PAUSE_REASON,
            streak=streak,
            cooldown_minutes=self.cooldown_minutes,
            until=until,
            probe=was_probing,
        )
        return True

    def note_clear(self, site: str) -> None:
        """搜索页取回了正常内容: 连续计数清零; 暂停中的探测成功则恢复.

        冷却还没到期时不解除: 这时回来的正常页面是暂停前就发出的请求, 不是探测."""
        with self._lock:
            state = self._sites.get(site)
            if state is None or (state.paused_until is not None and self._now() < state.paused_until):
                return
            recovered = state.paused_until is not None
            state.streak = 0
            state.paused_at = state.paused_until = None
            state.probing = False
        if recovered:
            logger.info("site resumed: anonymous login wall cleared", site=site)

    def end_probe(self, site: str) -> None:
        """探测请求没有给出搜索页结论 (失败 / 没走到搜索页): 释放探测位, 下一个请求再探."""
        with self._lock:
            state = self._sites.get(site)
            if state is not None:
                state.probing = False

    def blocking_sites(self) -> set[str]:
        """冷却期内、请求一定被拦的站 (冷却到期后要放一个探测过去, 那时不再算, 免得只补该站的任务永远留队没人探)."""
        with self._lock:
            now = self._now()
            return {site for site, s in self._sites.items() if s.paused_until is not None and now < s.paused_until}

    def status(self) -> list[AnonWallStatus]:
        with self._lock:
            return [
                AnonWallStatus(
                    site=site,
                    paused=s.paused_until is not None,
                    reason=PAUSE_REASON if s.paused_until is not None else None,
                    since=s.paused_at,
                    until=s.paused_until,
                    streak=s.streak,
                    threshold=self.threshold,
                    pauses=s.pauses,
                )
                for site, s in sorted(self._sites.items())
                if s.paused_until is not None or s.streak or s.pauses
            ]


_REGISTRY = AnonWallRegistry()


def anon_walls() -> AnonWallRegistry:
    return _REGISTRY
