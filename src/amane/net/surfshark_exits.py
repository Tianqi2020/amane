"""(fork) 代理池里使用 Surfshark 节点的网站. 契约见 ``docs/dev/proxy-pool.md``「Surfshark 节点」.

在 ``ExitRouter`` 之上只改这些网站 (``network.surfshark.sites``) 的行为:

- 请求在原线路和节点之间分配, 每个 IP 各按站点设置限速, 合计另受 ``total_multiple`` 限制;
- 原线路收到 429 或连续收到 403: 只冷却这个出口, 节点照常使用; 原线路的出口都遇到人机验证时整站暂停;
- 已试用通过的节点收到 429: 由 ``NodeLine`` 换一个, 到时间后可以再选它;
- 试用期内的节点收到 429, 任何节点收到 403 或遇到人机验证: 同样换一个, 一天内不再用于这个网站 (试用通过的停 2 小时);
- 以上情况当次请求都回到原线路; 没有 IP 可用也没有节点可换时, 整站暂停到最早恢复的一个;
- 一个请求重发时只走原线路 (换出口、换指纹、出错重试都算), 不换到节点.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

import httpx2 as httpx
import structlog

from ..concurrency.priority import task_priority
from ..config.proxy_exits import NODE_SITE_SOURCES, NodeSite
from ..crawlers.queue_clock import queue_wait
from .limiter_book import LIMITER_BOOK_KEY, LimiterBook
from .original_route import note_exit_use, note_node_use, original_only, original_route
from .proxy_pool import (
    ALL_COOLING_WAIT_MAX,
    BLOCK_LADDER,
    EXIT_DIRECT,
    EXIT_GLOBAL,
    EXIT_PACED_HOSTS,
    HOST_LIMITS,
    REJECT_THRESHOLD,
    ExitHealth,
    ExitLease,
    ExitRouter,
    ExitSpec,
    HostLimits,
    SitePlan,
    _address_group,
    exit_key,
    missing_image,
    pinned_exit,
)
from .surfshark_line import LineSettings, NodeLine, node_line

if TYPE_CHECKING:
    from ..config.manager import HotSettings, SiteConfig
    from .http import RateLimiters, SpacedLimiter

logger = structlog.get_logger()

_BLOCKED_STATUSES = frozenset({403, 406})
NODE_REST_LADDER: tuple[float, ...] = (2700.0, 5400.0, 10800.0)
"""节点收到 429 且没有 ``Retry-After`` 时休息的秒数, 连续再收到升档. AV-LEAGUE 实测: 休息 10 分钟的节点 1 分钟内又收到 429,
休息 38 至 72 分钟的都能再答 20 次左右."""


NODE_TOTAL = "nodes"
"""使用节点的 host 上全部 IP 合计的限速桶 (``LimiterBook`` 键的出口一栏)."""


@dataclass(frozen=True, slots=True)
class NodeHost:
    """一个使用节点的 host. ``base`` 是原线路的用法, ``hosts`` 是同一网站的全部 host (整站暂停时一起停)."""

    site: NodeSite
    hosts: tuple[str, ...]
    base: SitePlan
    total: SpacedLimiter
    max_lanes: int | None = None
    """``HOST_LIMITS`` 里的主机: 主机门最多按这么多个 IP 放行, 免得都堵在合计限速前."""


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

    def bar(self, reason: str) -> None:
        """停用这个节点."""
        if self.spec.node is not None:
            limits = HOST_LIMITS.get(self.host)
            self._line.bar(
                self._node_host.site,
                self.spec.node,
                reason,
                max_new_blocked=limits.max_new_blocked if limits is not None else None,
            )

    def _refused(self) -> None:
        """原线路收到 403 且没有别的原线路可换: 连续 ``REJECT_THRESHOLD`` 次说明站点在拦这个出口, 只冷却它.
        每次恢复都会使分到它的那位演员查询失败, 而节点照常可用, 所以按 ``BLOCK_LADDER`` 停得久一些."""
        health = self.router.health
        if len(self.plan.exits) == 1 or self.plan.sticky:  # 其余情况 ``ExitLease.failed`` 已经记过
            health.reject(self.spec, self.host, ())
        if health.rejects(self.spec, self.host) >= REJECT_THRESHOLD and self._ready(self.spec):
            seconds = health.cool(
                self.spec, self.host, None, ladder=BLOCK_LADDER, cap=BLOCK_LADDER[-1], note="rejected"
            )
            logger.info("proxy exit rejected", exit=self.name, host=self.host, pause_s=seconds)

    def _ready(self, spec: ExitSpec) -> bool:
        return self.router.health.ready_in(spec.group, self.host) <= 0

    def _limited(self, node: str, retry_after: float | None) -> None:
        """节点收到 429: 这个 IP 的次数用完了 (可能是共用它的别人用的), 休息后还能用."""
        if self._ready(self.spec):
            seconds = self.router.health.cool(
                self.spec, self.host, retry_after, ladder=NODE_REST_LADDER, cap=NODE_REST_LADDER[-1]
            )
            self._line.rest(self._node_host.site, node, seconds)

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
        if missing_image(self.host, self.url, status, challenged):
            # 不停用节点, 也不算原线路被拒. 节点回的回原线路再取一次: 节点真被拦时不把存在的图当成缺图
            return node is not None and not self.pinned
        if status == 429 and node is not None:
            self._limited(node, retry_after)
            return not self._site_limited(status, retry_after, challenged) and not self.pinned
        if status == 429 and self.pinned:
            self._pause(retry_after, "http_429")
            return False
        if node is None:
            switched = super().failed(
                status=status,
                error=error,
                retry_after=retry_after,
                owns_429=owns_429,
                challenged=challenged,
                fingerprint_trial=fingerprint_trial,
            )
            if self.pinned or fingerprint_trial or self.halted:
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
            # 没成功过的节点第一次就被质询多半是这个 IP 信誉差, 不是整站限速: 只停用它, 不计入整站暂停
            worked = self._line.succeeded(self._node_host.site, node)
            self.bar("challenge")
            return not (worked and self._site_limited(status, retry_after, challenged))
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
        account_exits: Mapping[str, ExitSpec] | None = None,
        account_hosts: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(
            plans,
            health,
            limiters,
            network_rates=network_rates,
            account_exits=account_exits,
            account_hosts=account_hosts,
        )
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
        """正在使用的 IP 数 (节点加没有冷却的原线路); 节点没有连接时与不使用节点一样."""
        found = self.node_hosts.get(host)
        plan = self.plan_for(host)
        if found is None or plan is None or plan is found.base:
            return super().lanes(host)
        ips = sum(spec.node is not None or self.health.available_in(spec, host) <= 0 for spec in plan.exits)
        return ips if found.max_lanes is None else min(ips, found.max_lanes)

    def rests_each_ip(self, host: str) -> bool:
        return host in self.node_hosts

    def rechecks(self, host: str) -> bool:
        return host not in self.node_hosts  # 使用节点的网站对 403 另有规则 (原线路被拒后改等节点, 之后重查)

    async def begin(self, host: str | None, *, after: ExitLease | None = None) -> ExitLease | None:
        if after is None:
            await self._wait_for_an_ip(host)
            return await super().begin(host)
        with original_route():
            return await super().begin(host, after=after)

    async def _wait_for_an_ip(self, host: str | None) -> None:
        """成批补抓的请求 (任务优先级为负), 以及原线路都不能使用、刚被拒绝过时, 等正在连接或更换的节点可用, 否则排队的请求会全部失败.
        等过仍没有 IP 可用就整站暂停."""
        found = self.node_hosts.get(host) if host is not None else None
        if found is None or host is None or original_only() or pinned_exit() is not None:
            return
        original = super()._choose(found.base, host)[0]
        usable = original is not None and not self.health.rejects(original, host) and task_priority.get() >= 0
        if usable or self.health.paused_in(host) > 0:
            return
        if self._line.exits(found.site):  # 没有连接时开始连接
            return
        if self._line.changing:
            with queue_wait():
                await self._line.settled()
        if original is not None or self._line.exits(found.site) or self._line.changing:
            return
        left = min(self._line.free_in(found.site), *(self.health.available_in(s, host) for s in found.base.exits))
        if left > ALL_COOLING_WAIT_MAX:
            self.pause_site(host, left, exit_name="all", reason="every_ip_limited")

    def _choose(self, plan: SitePlan, host: str) -> tuple[ExitSpec | None, float, bool]:
        """原线路先按自己的规则选出一个, 再与各节点比较谁更空闲; 原线路都在冷却时只用节点."""
        found = self.node_hosts.get(host)
        if found is None:
            return super()._choose(plan, host)
        spec, wait, down = super()._choose(found.base, host)
        paused = self.health.paused_in(host)
        if paused > 0 and not original_only():  # 暂停结束时节点已经可用, 不必等原线路恢复
            return None, paused, False
        nodes = [s for s in plan.exits if s.node is not None]
        if not nodes:
            return spec, wait, down
        options = [*([spec] if spec is not None else []), *nodes]
        if host in EXIT_PACED_HOSTS:  # 按 IP 有最小间隔: 先选最早轮到的
            return self._earliest(plan, host, options), 0.0, False
        return min(options, key=self._load), 0.0, False

    def limiter(self, lease: ExitLease) -> SpacedLimiter:
        """按 IP 有最小间隔的主机使用节点时, 原线路也按出口各算: 整站那一份的频率是站点设置的, 不含这个间隔."""
        if lease.host in self.node_hosts and lease.host in EXIT_PACED_HOSTS:
            return self._exit_limiter(lease.plan, lease.host, lease.spec)
        return super().limiter(lease)

    def _pause_limited(self, host: str, limits: HostLimits, retry_after: float | None, exit_name: str) -> None:
        found = self.node_hosts.get(host)
        if found is None:
            super()._pause_limited(host, limits, retry_after, exit_name)
            return
        self.pause_site(host, retry_after, exit_name=exit_name, reason="several_ips_limited")
        self._line.hold(found.site, self.health.paused_in(host))

    def _lease(self, plan: SitePlan, spec: ExitSpec, host: str, *, pinned: bool) -> ExitLease:
        found = self.node_hosts.get(host)
        if found is None:
            return super()._lease(plan, spec, host, pinned=pinned)
        self._occupy(spec)
        own = replace(plan, scope="exit", sticky=False) if spec.node is not None else found.base
        lease = NodeLease(self, own, spec, host, pinned=pinned, node_host=found, line=self._line)
        note_node_use(lease if spec.node is not None else None)
        note_exit_use(lease)  # (fork, Q374)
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
    node_hosts = _node_hosts(hot, site_urls, router, proxy_overrides, health) if settings is not None else {}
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
        account_exits=router.account_exits if router is not None else None,
        account_hosts=router.account_hosts if router is not None else None,
    )


def _node_hosts(
    hot: HotSettings,
    site_urls: Mapping[str, list[str]],
    router: ExitRouter | None,
    proxy_overrides: Mapping[str, str | None],
    health: ExitHealth,
) -> dict[str, NodeHost]:
    out: dict[str, NodeHost] = {}
    book = health.extra(LIMITER_BOOK_KEY, LimiterBook)
    generation = book.next_generation()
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
            multiple = hot.network.surfshark.total_multiple
            limits = HOST_LIMITS.get(host)
            if limits is not None:  # 单个 IP 的频率取站点设置与最小间隔中较慢的
                single = min(single, 1 / limits.interval)
                multiple = min(multiple, limits.total_multiple or multiple)
            times = max(multiple, len(base.exits) if base.scope == "exit" else 1)
            out[host] = NodeHost(
                site,
                tuple(owners),
                base,
                book.limiter((host, NODE_TOTAL), single * times, jitter / times, generation=generation),
                None if limits is None else max(1, int(times)),
            )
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
        exits=(ExitSpec(name, proxy, "unknown", _address_group(proxy, {}), key),),
        scope="site",
        sticky=False,
        rate=cfg.rate_limit if cfg.rate_limit is not None else hot.network.default_rate_limit,
        jitter=cfg.jitter_seconds,
        host_concurrency=cfg.max_concurrency or None,
    )
