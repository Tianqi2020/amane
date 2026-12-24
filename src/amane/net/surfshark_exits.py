"""(fork) 代理池里使用 Surfshark 节点的网站. 契约见 ``docs/dev/proxy-pool.md``「Surfshark 节点」.

在 ``ExitRouter`` 之上只改这些网站 (``network.surfshark.sites``) 的行为:

- 请求在原线路和节点之间分配, 每个 IP 各按站点设置限速, 合计另受 ``total_multiple`` 限制;
- 原线路收到 429 或连续收到 403: 只冷却这个出口, 节点照常使用; 原线路的出口都遇到人机验证时整站暂停;
- 已试用通过的节点收到 429: 只冷却它, 到时间后继续使用; 所有 IP 都在冷却时整站暂停到最早恢复的一个;
- 试用期内的节点收到 429, 任何节点收到 403 或遇到人机验证: 一天内不再用于这个网站, 由 ``NodeLine`` 换一个;
- 以上情况当次请求都回到原线路;
- 一个请求重发时只走原线路 (换出口、换指纹、出错重试都算), 不换到节点.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

import httpx2 as httpx
import structlog

from ..config.proxy_exits import NODE_SITE_SOURCES, NodeSite
from ..crawlers.queue_clock import queue_wait
from .http import _make_limiter
from .original_route import note_node_use, original_only, original_route
from .proxy_pool import (
    BLOCK_LADDER,
    EXIT_DIRECT,
    EXIT_GLOBAL,
    PAUSE_LADDER,
    REJECT_LADDER,
    REJECT_THRESHOLD,
    ExitHealth,
    ExitLease,
    ExitRouter,
    ExitSpec,
    SitePlan,
    exit_key,
    pinned_exit,
)
from .surfshark_line import LineSettings, NodeLine, node_line

if TYPE_CHECKING:
    from aiolimiter import AsyncLimiter

    from ..config.manager import HotSettings, SiteConfig
    from .http import RateLimiters, SpacedLimiter

logger = structlog.get_logger()

_BLOCKED_STATUSES = frozenset({403, 406})


@dataclass(frozen=True, slots=True)
class NodeHost:
    """一个使用节点的 host. ``base`` 是原线路的用法, ``hosts`` 是同一网站的全部 host (整站暂停时一起停)."""

    site: NodeSite
    hosts: tuple[str, ...]
    base: SitePlan
    total: AsyncLimiter | SpacedLimiter


class NodeLease(ExitLease):
    """使用节点的网站上的一次尝试, 可能分到节点, 也可能分到原线路."""

    def __init__(
        self,
        router: NodeExitRouter,
        plan: SitePlan,
        spec: ExitSpec,
        host: str,
        *,
        pinned: bool,
        node_host: NodeHost,
        line: NodeLine,
    ) -> None:
        super().__init__(router, plan, spec, host, pinned=pinned)
        self._node_host = node_host
        self._line = line
        self._router = router
        if spec.node is not None:
            line.take(spec.node)

    @property
    def rotates_fingerprint(self) -> bool:
        return self.spec.node is None

    async def permit(self) -> None:
        await super().permit()
        await self._node_host.total.acquire()

    def ok(self) -> None:
        if self.spec.node is None:
            super().ok()
        else:
            self.router.health.succeed(self.spec, self.host)
            self._line.answered(self._node_host.site, self.spec.node)

    def release(self) -> None:
        if not self._released and self.spec.node is not None:
            self._line.give_back(self.spec.node)
        super().release()

    def _pause(self, retry_after: float | None, reason: str) -> None:
        self._router.pause_site(self.host, retry_after, exit_name=self.name, reason=reason)

    def bar(self, reason: str) -> bool:
        """停用这个节点, 返回此前是否已试用通过."""
        return self.spec.node is not None and self._line.bar(self._node_host.site, self.spec.node, reason)

    def _refused(self) -> None:
        """原线路收到 403 且没有别的原线路可换: 连续 ``REJECT_THRESHOLD`` 次说明站点在拦这个出口, 只冷却它."""
        health = self.router.health
        if len(self.plan.exits) == 1 or self.plan.sticky:  # 其余情况 ``ExitLease.failed`` 已经记过
            health.reject(self.spec, self.host, ())
        if health.rejects(self.spec, self.host) >= REJECT_THRESHOLD and self._ready(self.spec):
            seconds = health.cool(
                self.spec, self.host, None, ladder=REJECT_LADDER, cap=REJECT_LADDER[-1], note="rejected"
            )
            logger.info("proxy exit rejected", exit=self.name, host=self.host, pause_s=seconds)

    def _ready(self, spec: ExitSpec) -> bool:
        return self.router.health.ready_in(spec.group, self.host) <= 0

    def _limited(self, node: str, retry_after: float | None) -> None:
        """节点收到 429. 试用期内多半是共用这个 IP 的别人用完了次数, 停用; 试用通过的是自己用完的, 休息后还能用."""
        if not self._line.proven(self._node_host.site, node):
            self.bar("http_429")
            return
        if self._ready(self.spec):
            seconds = self.router.health.cool(self.spec, self.host, retry_after, ladder=PAUSE_LADDER)
            logger.info("surfshark node cooled", node=node, host=self.host, pause_s=round(seconds))
        left = self._router.soonest(self.host)
        if left > 0:
            self._pause(left, "every_ip_limited")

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
        node = self.spec.node
        if status == 429 and self.pinned:
            if node is None or self.bar("http_429"):
                self._pause(retry_after, "http_429")
            return False
        if status == 429 and node is not None:
            self._limited(node, retry_after)
            return True
        if node is None:
            switched = super().failed(
                status=status,
                error=error,
                retry_after=retry_after,
                owns_429=owns_429,
                challenged=challenged,
                fingerprint_trial=fingerprint_trial,
            )
            if self.pinned or fingerprint_trial:
                return switched
            if challenged:  # 站点要求人机验证时不改用节点
                if not any(self._ready(spec) for spec in self.plan.exits):
                    self._pause(BLOCK_LADDER[0], "challenge")
            elif status in _BLOCKED_STATUSES and not switched:
                self._refused()
            return switched
        if error is not None:
            self._line.silent(node)
            return not self.pinned
        if self.pinned:  # 存档来源自己选出口, 403 多为该网页不允许查看, 与 IP 无关
            return False
        if challenged:
            self.bar("challenge")
            return True
        if status in _BLOCKED_STATUSES:
            self.bar(f"http_{status}")
            return True
        return False


class NodeExitRouter(ExitRouter):
    def __init__(
        self,
        plans: Mapping[str, SitePlan],
        health: ExitHealth,
        limiters: RateLimiters,
        *,
        network_rates: Mapping[str, float],
        node_hosts: Mapping[str, NodeHost],
        line: NodeLine,
    ) -> None:
        super().__init__(plans, health, limiters, network_rates=network_rates)
        self.node_hosts = dict(node_hosts)
        self._line = line

    def plan_for(self, host: str | None) -> SitePlan | None:
        found = self.node_hosts.get(host) if host else None
        if found is None:
            return super().plan_for(host)
        nodes = () if original_only() else self._line.exits(found.site)
        if not nodes:
            return found.base
        return replace(found.base, exits=(*found.base.exits, *nodes))

    def lanes(self, host: str) -> int:
        """正在使用的 IP 数 (没有冷却的节点与原线路); 节点没有连接时与不使用节点一样."""
        found = self.node_hosts.get(host)
        plan = self.plan_for(host)
        if found is None or plan is None or plan is found.base:
            return super().lanes(host)
        return max(1, sum(self.health.available_in(spec, host) <= 0 for spec in plan.exits))

    def nodes_ready(self, host: str) -> bool:
        found = self.node_hosts.get(host)
        if found is None or self.health.paused_in(host) > 0:
            return False
        return self._line.changing or any(self._rested(spec, host) for spec in self._line.exits(found.site))

    def _rested(self, spec: ExitSpec, host: str) -> bool:
        return self.health.available_in(spec, host) <= 0

    def soonest(self, host: str) -> float:
        """最早多少秒后有 IP 可用; 正在换节点时很快会有, 返回 0."""
        plan = self.plan_for(host)
        if plan is None or self._line.changing:
            return 0.0
        return min(self.health.available_in(spec, host) for spec in plan.exits)

    async def begin(self, host: str | None, *, after: ExitLease | None = None) -> ExitLease | None:
        if after is None:
            await self._wait_for_nodes(host)
            return await super().begin(host)
        with original_route():
            return await super().begin(host)

    async def _wait_for_nodes(self, host: str | None) -> None:
        """原线路都不能使用、节点正在连接或更换时, 等节点可用, 否则排队的请求会全部失败."""
        found = self.node_hosts.get(host) if host is not None else None
        if found is None or host is None or original_only() or pinned_exit() is not None:
            return
        if self.nodes_ready(host) and self._line.changing and super()._choose(found.base, host)[0] is None:
            with queue_wait():
                await self._line.settled()

    def _choose(self, plan: SitePlan, host: str) -> tuple[ExitSpec | None, float, bool]:
        """原线路先按自己的规则选出一个, 再与没有冷却的节点比较谁更空闲; 原线路都在冷却时只用节点."""
        found = self.node_hosts.get(host)
        if found is None:
            return super()._choose(plan, host)
        spec, wait, down = super()._choose(found.base, host)
        nodes = [s for s in plan.exits if s.node is not None and self._rested(s, host)]
        if not nodes or self.health.paused_in(host) > 0:
            return spec, wait, down
        return min([*([spec] if spec is not None else []), *nodes], key=self._load), 0.0, False

    def _lease(self, plan: SitePlan, spec: ExitSpec, host: str, *, pinned: bool) -> ExitLease:
        found = self.node_hosts.get(host)
        if found is None:
            return super()._lease(plan, spec, host, pinned=pinned)
        self._occupy(spec)
        own = replace(plan, scope="exit", sticky=False) if spec.node is not None else found.base
        lease = NodeLease(self, own, spec, host, pinned=pinned, node_host=found, line=self._line)
        note_node_use(lease if spec.node is not None else None)
        return lease

    def pause_site(self, host: str, retry_after: float | None, *, exit_name: str, reason: str) -> None:
        found = self.node_hosts[host]
        for name in found.hosts:
            seconds = self.health.pause_host(name, retry_after, NODE_SITE_SOURCES[found.site])
        logger.warning(
            "site paused",
            site=found.site,
            hosts=list(found.hosts),
            pause_s=round(seconds),
            exit=exit_name,
            reason=reason,
        )


def line_settings(hot: HotSettings) -> tuple[LineSettings | None, str | None]:
    """(节点连接的设置, 不能使用的原因). 没有启用时都为空."""
    cfg = hot.network.surfshark
    if not cfg.enabled or not cfg.sites:
        return None, None
    if not cfg.private_key:
        return None, "没有填写 Surfshark 的 WireGuard 私钥"
    settings = LineSettings(
        private_key=cfg.private_key,
        address=cfg.address,
        count=cfg.node_count,
        prefer=tuple(cfg.nodes),
        skip=frozenset({*cfg.skip_nodes, hot.cloud115.repack_line_city} - {""}),  # 115 专用线路用同一把密钥
        in_use_urls=tuple(cfg.in_use_urls),
        max_barred=cfg.max_barred,
        idle_s=cfg.idle_minutes * 60.0,
    )
    return settings, None


def build_exit_router(
    hot: HotSettings,
    site_urls: Mapping[str, list[str]],
    asset_domains: Mapping[str, Iterable[str]],
    health: ExitHealth,
    limiters: RateLimiters,
    proxy_overrides: Mapping[str, str | None],
) -> ExitRouter | None:
    """代理池的路由; 启用了 Surfshark 节点时加上节点. 没有登记 ``NodeLine`` 的进程 (重算子进程) 不使用节点."""
    router = ExitRouter.from_config(hot, site_urls, asset_domains, health, limiters)
    line = node_line(health)
    if line is None:
        return router
    settings, problem = line_settings(hot)
    line.configure(settings, problem=problem)
    node_hosts = _node_hosts(hot, site_urls, router, proxy_overrides) if settings is not None else {}
    if not node_hosts:
        return router
    logger.info("surfshark nodes enabled", hosts=sorted(node_hosts))
    return NodeExitRouter(
        router.plans if router is not None else {},
        health,
        limiters,
        network_rates=hot.network.rate_limits,
        node_hosts=node_hosts,
        line=line,
    )


def _node_hosts(
    hot: HotSettings,
    site_urls: Mapping[str, list[str]],
    router: ExitRouter | None,
    proxy_overrides: Mapping[str, str | None],
) -> dict[str, NodeHost]:
    out: dict[str, NodeHost] = {}
    for site in hot.network.surfshark.sites:
        names = [str(source) for source in NODE_SITE_SOURCES[site]]
        configs = {name: cfg for name in names if (cfg := hot.scraping.site_config.get(name)) is not None}
        if any(cfg.cookie or cfg.exit_region == "jp" for cfg in configs.values()):
            logger.warning("surfshark nodes skipped", site=site, reason="填写了 cookie 或限定日本出口")
            continue
        urls = {name: [*site_urls.get(name, []), cfg.base_url] for name, cfg in configs.items()}
        owners: dict[str, SiteConfig] = {}
        for name, cfg in configs.items():
            for url in urls[name]:
                if url and (host := httpx.URL(url).host):
                    owners.setdefault(host, cfg)
        for host, cfg in owners.items():
            base = _original_plan(hot, site, host, cfg, router, proxy_overrides)
            single = hot.network.rate_limits.get(host, base.rate)
            jitter = 0.0 if host in hot.network.rate_limits else base.jitter
            times = max(hot.network.surfshark.total_multiple, len(base.exits) if base.scope == "exit" else 1)
            out[host] = NodeHost(site, tuple(owners), base, _make_limiter(single * times, jitter / times))
    return out


def _original_plan(
    hot: HotSettings,
    site: NodeSite,
    host: str,
    cfg: SiteConfig,
    router: ExitRouter | None,
    proxy_overrides: Mapping[str, str | None],
) -> SitePlan:
    """不使用节点时这个 host 的线路: 代理池里有就用它的, 否则是站点代理、全局代理或直连."""
    if router is not None and (plan := router.plan_for(host)) is not None:
        return plan
    proxy = proxy_overrides.get(host, hot.network.proxy)
    name = EXIT_DIRECT if proxy is None else EXIT_GLOBAL if proxy == hot.network.proxy else "site"
    key = exit_key(name, proxy)
    return SitePlan(
        sites=(site,),
        exits=(ExitSpec(name, proxy, "unknown", key, key),),
        scope="site",
        sticky=False,
        rate=cfg.rate_limit if cfg.rate_limit is not None else hot.network.default_rate_limit,
        jitter=cfg.jitter_seconds,
        host_concurrency=cfg.max_concurrency or None,
    )
