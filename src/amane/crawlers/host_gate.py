"""按主机的全局请求间隔: 同一出站通道上同一主机的请求串行, 相邻两次至少隔 ``interval`` 秒.

站点设置里的限速是按站名各算各的; 同一个主机上有几个来源 (如 seesaawiki.jp 上的演员资料与作品 wiki、みんなのAV 的演员页与作品页)
时, 用这个门让它们合计也不超过约定的频率. 门的做法与 ``archive`` 的存档门相同, 跨任务共享.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary

from ..concurrency.priority import PrioritySemaphore
from ..net.errors import FailureReason, RequestError
from ..net.proxy_pool import EXIT_PACED_HOSTS, ExitRouter, host_interval
from .archive import COOLDOWN_DEFAULT, COOLDOWN_MAX, ArchiveGate, gate_scope
from .queue_clock import queued_semaphore

if TYPE_CHECKING:
    from ..config.manager import SiteConfig
    from ..enums import SiteName
    from .http import HttpClient

SEESAAWIKI_HOST = "seesaawiki.jp"
SEESAAWIKI_INTERVAL = EXIT_PACED_HOSTS[SEESAAWIKI_HOST]
"""(fork, Q374) seesaawiki.jp (三个 wiki 来源合计) 同一个 IP 相邻两次发出请求的最小间隔 (秒); 值在 ``proxy_pool.HOST_LIMITS``."""
MINNANO_HOST = "www.minnano-av.com"
MINNANO_INTERVAL = EXIT_PACED_HOSTS[MINNANO_HOST]
"""みんなのAV (演员页与作品页两个来源合计) 同一个 IP 相邻两次发出请求的最小间隔 (秒)."""

SLOT_PACED_HOSTS: Mapping[str, float] = {SEESAAWIKI_HOST: SEESAAWIKI_INTERVAL}
"""(fork) 按「发出时刻间隔」限速的主机 -> 相邻两次请求发出的最小间隔 (秒): 不等上一个响应回来就可以发下一个, 但同时在途最多
``SLOT_MAX_IN_FLIGHT`` 个. seesaawiki.jp 单次响应约 3~4 秒, 旧做法 (串行、响应结束后再隔 3 秒) 每次合计约 6~7 秒, 几个演员任务并发时在
门前排成长队. 新做法发出间隔 5 秒、在途最多 1 个 (即发出间隔取「5 秒」与「上一个响应结束」中晚的那个: 请求不会叠在一起, 频率上限每 5 秒一次,
低于旧做法的名义上限 (响应很快时每 3 秒多一次); 响应约 3.4 秒的常态下与旧做法的实际速率 (约每 6.4 秒一次) 相比, 差别只在省掉响应后
再等 3 秒的那段). 遇到 429 给这个门记冷却 (同存档门): 冷却期内排队中的和新来的请求直接以 ``rate_limited`` 失败. 其余主机仍是串行且
从上一次结束算起. 代理池给主机配了几个 IP 时 (``ExitRouter.lanes``), 发出间隔除以 IP 数、在途上限乘 IP 数 (每个 IP 的间隔与单在途由路由保证);
某个 IP 的 429 由路由换出口, 全部 IP 都在休息时才冷却门."""
SLOT_MAX_IN_FLIGHT = 1
"""发出时刻间隔模式下同一主机同时在途的请求数上限."""

INTERVAL_SCALE = 1.0
"""间隔的整体倍率 (测试里置 0 免等待)."""

_GATES: WeakKeyDictionary[Any, dict[str, ArchiveGate]] = WeakKeyDictionary()


def gate_for(client: HttpClient, host: str) -> ArchiveGate:
    """同一进程 (``WebClient.gate_scope``) 里同一主机共用一个门; 保存设置重建网络栈后仍是同一个 (新旧 worker 合计不超频率)."""
    per_host = _GATES.setdefault(gate_scope(client), {})
    gate = per_host.get(host)
    if gate is None:
        gate = per_host[host] = ArchiveGate()
    # (fork) 每次取门都按当前设置刷新: 演员刮削的请求优先 (``network.host_gate_actor_first``)
    gate.actor_first = client.web_client.host_gate_actor_first
    return gate


def _lanes(client: HttpClient, host: str) -> int:
    """(fork) ``host`` 正在用几个 IP 请求 (见 ``ExitRouter.lanes``)."""
    router = client.web_client.exit_router
    return router.lanes(host) if isinstance(router, ExitRouter) else 1


def cool_host(client: HttpClient, host: str, seconds: float) -> None:
    """(fork) 被限速后冷却主机门. 使用 Surfshark 节点的网站不冷却: ``seconds`` 只是某一个出口的休息时间, 其余 IP 照常请求."""
    router = client.web_client.exit_router
    if not (isinstance(router, ExitRouter) and router.rests_each_ip(host)):
        gate_for(client, host).cool_down(seconds)


@dataclass(slots=True)
class _Seats:
    limit: int = 1
    turns: PrioritySemaphore = field(default_factory=lambda: PrioritySemaphore(1))

    def fit(self, limit: int) -> None:
        change, self.limit = limit - self.limit, limit
        if change:
            self.turns.add_seats(change)


_SEATS: WeakKeyDictionary[Any, dict[str, _Seats]] = WeakKeyDictionary()


@asynccontextmanager
async def one_visit(client: HttpClient, host: str) -> AsyncGenerator[None]:
    """(fork) 块内是查询一位演员的全部请求. 同时查询的演员数等于正在使用的 IP 数, 一位查完再开始下一位:
    请求分散到所有排队的演员时, 中途被限速会使整批都查不完."""
    seats = _SEATS.setdefault(gate_scope(client), {}).setdefault(host, _Seats())
    seats.fit(_lanes(client, host))
    try:
        async with queued_semaphore(seats.turns):
            seats.fit(_lanes(client, host))
            yield
    finally:
        seats.fit(_lanes(client, host))


def visits_waiting(client: HttpClient, host: str) -> int:
    """(fork) 有几位演员在排队等着查询 (``one_visit``)."""
    seats = _SEATS.get(gate_scope(client), {}).get(host)
    return seats.turns.waiting if seats is not None else 0


def site_interval(client: HttpClient, host: str, config: SiteConfig | None, site: SiteName, default: float) -> float:
    """(fork, Q577) 来源的门间隔跟着限速设置调快: 生效限速 (``network.rate_limits`` 里的主机优先于站点 ``rate_limit``)
    是该站默认限速的几倍, 间隔就缩短几倍. 调慢由限速器管, 门间隔仍是 ``default``."""
    from ..config.manager import default_site_rate  # noqa: PLC0415  # 成环: config 依赖回本模块

    override = client.web_client.network_rate(host)
    rate = override if isinstance(override, float | int) else config.rate_limit if config else None
    base = default_site_rate(site)
    return default * min(1.0, base / rate) if rate and base else default


async def paced[T](client: HttpClient, host: str, interval: float, call: Callable[[], Awaitable[T]]) -> T:
    """在主机门里执行 ``call``: 与上一次该主机的请求至少相隔 ``interval`` 秒 (``EXIT_PACED_HOSTS`` 与节点按每个 IP 算)."""
    if client.web_client.offline_replay is True:  # (fork) 重新解析只读存着的网页, 不排队
        return await call()
    slot_interval = SLOT_PACED_HOSTS.get(host)
    interval = host_interval(host, interval)  # (fork, Q576) 间隔按设置
    if slot_interval is not None:
        slot_interval = host_interval(host, slot_interval)
    gate = gate_for(client, host)
    exits = client.web_client.exit_router  # (fork)
    request = call

    def check() -> None:  # (fork) 整站暂停中不进门; 排队中的轮到时直接失败, 不再等间隔
        if isinstance(exits, ExitRouter):
            exits.ensure_not_halted(host)

    async def unless_halted() -> T:  # (fork) 等到发出时刻后再查一次
        check()
        return await request()

    check()
    call = unless_halted
    if slot_interval is None:
        lanes = _lanes(client, host)
        # (fork) 正在使用 Surfshark 节点, 或按出口各算间隔的主机: 间隔按每个 IP 从发出时刻算, 各个 IP 的请求可以同时进行
        if lanes > 1 or host in EXIT_PACED_HOSTS:
            return await gate.run(
                interval * INTERVAL_SCALE / lanes, call, slot_paced=True, max_in_flight=lanes, check=check
            )
        return await gate.run(interval * INTERVAL_SCALE, call, check=check)

    async def guarded() -> T:
        try:
            return await call()
        except RequestError as exc:
            if exc.http_status == 429:  # 限速: 门冷却 (取 Retry-After, 没有就 COOLDOWN_DEFAULT, 封顶 COOLDOWN_MAX)
                router = client.web_client.exit_router
                left = router.rest_left(host) if isinstance(router, ExitRouter) else None  # (fork)
                if isinstance(router, ExitRouter) and router.halted_for(host) > 0:
                    pass  # (fork) 整站暂停由路由记着, 门不另外冷却
                elif left is None:
                    retry_after = exc.failure.retry_after if exc.failure else None
                    gate.cool_down(
                        min(
                            retry_after if retry_after is not None else COOLDOWN_DEFAULT,
                            COOLDOWN_MAX,
                        )
                    )
                elif left > 0:  # (fork) 全部 IP 都不能用: 门停到最早恢复的一个, 不另外计时
                    gate.cool_down(min(left, COOLDOWN_MAX))
            raise

    lanes = _lanes(client, host)  # (fork)
    return await gate.run(
        slot_interval * INTERVAL_SCALE / lanes,
        guarded,
        slot_paced=True,
        max_in_flight=SLOT_MAX_IN_FLIGHT * lanes,
        check=check,
    )


async def paced_page(
    client: HttpClient, url: str, cookies: dict[str, str] | None, *, host: str, interval: float
) -> str | None:  # (fork)
    """经主机门取一页; 404 是「站内没有」(``None``), 其它失败冒泡."""
    try:
        return await paced(client, host, interval, lambda: client.get_html(url, cookies=cookies))
    except RequestError as exc:
        if exc.reason is FailureReason.NOT_FOUND:
            return None
        raise
