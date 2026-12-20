"""(fork) 单站刮削任务的「站点暂时不可用就留队」判定.

手动批量「只补某一站」(``ScrapePayload.only_sites`` 非空) 的任务, 站点暂停 / 请求预算用完 / 登录熔断 / 过盾要人点 (浏览器通道暂停) 时,
任务照样走完整条管线 (缓存、翻译、图片、提交都做一遍) 才发现这个站发不出请求, 结果是白跑: 实测一批 1635 个任务里约 1100 个没发出一次请求就失败了.
这里给 worker 认领任务时用: 算出「现在发不出请求的站」, 只限定在这些站上的刮削任务本轮不认领、留在队列里, 站点恢复后再跑.

站点不可用来自两处:

- 站点会话的总闸 (账号停用 / 登录熔断 / 请求预算), 只读判断, 不占探测位 (``session_unavailable``);
- 最近一次任务结果里记着「没发请求的推迟」(``browser_paused`` / 角落小窗冷却或超时): 记下一小段时间 (``SiteHolds``), 期间同站的单站任务不再出队,
  免得队列里几百个任务一个接一个撞同一堵墙. 期限一到放行一个去试, 还不行就再记一段.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Collection, Iterable, Mapping
from typing import Any

from ..net.site_session import PROBE_TIMEOUT, SiteSession

BROWSER_PAUSED_HOLD_S = 300.0
"""浏览器通道暂停 (用户在用电脑 / 锁屏 / 登录窗口占用配置目录): 隔多久再放一个任务去试."""
CORNER_FAILURE_HOLD_S = 120.0
"""角落小窗开窗失败后的冷却 (与小窗自己的失败冷却一致)."""
_DEFER_DETAIL_PREFIXES: tuple[tuple[str, float], ...] = (
    ("browser_paused", BROWSER_PAUSED_HOLD_S),
    ("corner_cooldown", CORNER_FAILURE_HOLD_S),
    ("corner_timeout", CORNER_FAILURE_HOLD_S),
    ("corner_launch_failed", CORNER_FAILURE_HOLD_S),
)


def session_unavailable(session: SiteSession, now: float) -> bool:
    """这个站现在发不出请求: 账号停用中 (含探测在途)、登录熔断、请求预算用完. 与 ``SiteSession.gate`` 同口径, 但不占探测位.

    账号停用已到期时放行 (要有任务去做那次探测请求); 探测在途时挡住 (``PROBE_TIMEOUT`` 内).
    """
    if session.suspended_until is not None:
        if now < session.suspended_until:
            return True
        if session.probing_since is not None and now - session.probing_since < PROBE_TIMEOUT:
            return True
    return session.circuit_open() or session.budget_exhausted(now)


def deferred_hold_seconds(detail: object) -> float:
    """任务结果里某站的失败说明是「没发请求的推迟」时返回该记多久 (秒), 否则 0."""
    text = str(detail or "")
    for prefix, seconds in _DEFER_DETAIL_PREFIXES:
        if text.startswith(prefix):
            return seconds
    return 0.0


def holds_from_result(result: Mapping[str, Any] | None) -> dict[str, float]:
    """刮削任务结果里各站的 ``outcomes``: 失败且说明是「没发请求的推迟」的站 -> 该记多久 (秒)."""
    out: dict[str, float] = {}
    outcomes = (result or {}).get("outcomes")
    if not isinstance(outcomes, list):
        return out
    for item in outcomes:
        if not isinstance(item, Mapping) or item.get("outcome") != "failed":
            continue
        seconds = deferred_hold_seconds(item.get("detail"))
        site = str(item.get("site") or "")
        if seconds and site:
            out[site.split(":", 1)[0]] = max(seconds, out.get(site.split(":", 1)[0], 0.0))
    return out


class SiteHolds:
    """站 -> 记到什么时候 (单调时钟). 进程内, 重启清空 (最多多撞一次)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._until: dict[str, float] = {}

    def hold(self, sites: Iterable[str] | Mapping[str, float], seconds: float | None = None) -> None:
        now = self._clock()
        items = sites.items() if isinstance(sites, Mapping) else ((site, seconds or 0.0) for site in sites)
        for site, span in items:
            self._until[site] = max(self._until.get(site, 0.0), now + span)

    def active(self) -> frozenset[str]:
        now = self._clock()
        for site in [s for s, until in self._until.items() if until <= now]:
            del self._until[site]
        return frozenset(self._until)


def merge_blocked(*groups: Collection[str]) -> frozenset[str]:
    out: set[str] = set()
    for group in groups:
        out |= set(group)
    return frozenset(out)
