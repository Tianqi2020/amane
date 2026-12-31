"""(fork) 按需连接几个 Surfshark 节点, 供代理池使用. 契约见 ``docs/dev/proxy-pool.md``「Surfshark 节点」.

- 会话级对象 (挂在 ``ExitHealth`` 上), 热重载时保留; 设置有变才断开重连;
- ``exits`` 由路由在每次请求时调用: 没有连接就在后台开始连接并先返回空, 请求照走原线路, 不等待;
- ``idle_s`` 内没有请求就断开; 连接失败、mihomo 退出或节点全部断线时, ``RETRY_S`` 后有请求才再连;
- 只连接 ``count`` 个. 有节点断线、被正在访问的网站拦下或限速时, 隔 ``SWAP_S`` 重连一次, 留下能用的, 其余换成别的,
  近几天不好用次数少的先选, 直到补足或列表里的节点都试过; ``max_barred`` 不为 0 时, 一个网站一天内拦下这么多个后也不再换;
- 别的代理软件正在使用的节点不连接; 使用中的节点被别的软件选中时立刻换掉;
- 换节点前先停止分配, 等正在进行的请求结束 (最多 ``DRAIN_S``), 能用的节点上的请求不会中断;
- 哪个节点在哪个网站被拦、各节点不好用的次数、上次能用的节点也记在这里, 保存在 ``home`` 旁边, 重启后仍然有效.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, Protocol

import structlog
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException
from pydantic import BaseModel, ValidationError

from ..utils.replace import write_via_unique_tmp  # (fork)
from .mihomo_exits import MihomoExits, mihomo_exits
from .mihomo_line import LineError, WireGuardNode
from .nodes_in_use import nodes_in_use
from .proxy_pool import ExitHealth, ExitSpec
from .surfshark import WIREGUARD_PORT, NodeCatalog, ServerListError, SurfsharkNode, choose_nodes

logger = structlog.get_logger()

TRACE_URL = "https://www.cloudflare.com/cdn-cgi/trace"
"""返回访问者的公网 IP: 既确认节点接通, 又用于核对各节点的 IP 互不相同."""
STAGGER_S = 1.0
RETRY_S = 600.0
CHECK_S = 5.0
SWAP_S = 300.0
"""连接后至少过多久才换节点: 每个节点先试几次, 要换的攒在一起换. 重连的几秒内请求走原线路."""
EMPTY_SWAP_S = 60.0
"""一个能用的节点都没有时, 连接后至少过多久就换, 不等 ``SWAP_S``."""
DRAIN_S = 60.0
"""换节点前最多等正在进行的请求多久: 请求在发出之前还要等该节点的访问间隔."""
SETTLE_S = 120.0
"""原线路不能使用时, 最多等连接或换节点多久."""
LOST_AFTER = 3
"""连续多少次请求没有拿到回应就停用该节点."""
DEAD_S = 6 * 3600.0
"""连接不上或断线的节点多久之内不再挑选. 试用通过过的只停 ``RETRY_S``: 多半是一时没有接通."""
BARRED_S = 24 * 3600.0
"""试用期内就被某个网站拦截的节点多久之内不再用于该网站."""
PROVEN_BARRED_S = 2 * 3600.0
"""试用通过后才被拦截的节点多久之内不再用于该网站. 之后重新试用, 再被拦就按 ``BARRED_S``."""
FAULT_DAYS = 7
"""只计算最近几天内不好用的次数 (被拦、被限速、连接不上、断线)."""
TRIAL_PASSES = 3
"""一个节点在一个网站上成功这么多次才算试用通过."""
NO_NEW_S = 24 * 3600.0
"""接连几个新节点第一次请求就被拦 (``HostLimits.max_new_blocked``) 后, 这么久内不再为这个站用没成功过的节点."""

type LineState = Literal["off", "idle", "connecting", "running", "failed"]
type NodeState = Literal["ready", "lost"]


@dataclass(frozen=True, slots=True)
class LineSettings:
    private_key: str = field(repr=False)
    address: str = field(repr=False)
    count: int
    prefer: tuple[str, ...] = ()
    skip: frozenset[str] = frozenset()
    in_use_urls: tuple[str, ...] = ()
    max_barred: int = 0
    idle_s: float = 600.0


@dataclass(slots=True)
class _Node:
    info: SurfsharkNode
    spec: ExitSpec
    failures: int = 0


@dataclass(frozen=True, slots=True)
class NodeStatus:
    code: str
    country_code: str
    city: str
    state: NodeState
    barred_sites: list[str]


@dataclass(frozen=True, slots=True)
class LineStatus:
    state: LineState
    problem: str | None = None
    retry_in_s: float = 0.0
    list_problem: str | None = None
    nodes: list[NodeStatus] = field(default_factory=list)


class _Barred(BaseModel):
    site: str
    code: str
    until: datetime


class NodeMemory(BaseModel):
    """重启后仍然需要的记录: 不重新试用已经被拦的节点, 沿用能用的节点. ``proven`` 是各网站上试用通过的节点."""

    last_used: list[str] = []
    barred: list[_Barred] = []
    faults: dict[str, list[datetime]] = {}
    proven: dict[str, list[str]] = {}


def read_memory(path: Path) -> NodeMemory:
    """(同步) 没有或已损坏时返回空记录."""
    try:
        return NodeMemory.model_validate_json(path.read_bytes())
    except OSError, ValidationError:
        return NodeMemory()


def write_memory(path: Path, memory: NodeMemory) -> None:
    """(同步) 先写临时文件再替换."""
    write_via_unique_tmp(path, memory.model_dump_json().encode("utf-8"))


class OpenExits(Protocol):
    def __call__(
        self,
        program: Path,
        home: Path,
        nodes: Mapping[str, WireGuardNode],
        probe_url: str,
        *,
        stagger: float,
        probe: Callable[[str, str, float], Awaitable[str | None]],
    ) -> AbstractAsyncContextManager[MihomoExits]: ...


class InUse(Protocol):
    def __call__(self, urls: Sequence[str], *, lingering: bool = False) -> Awaitable[frozenset[str]]: ...


async def public_address(proxy: str, url: str, timeout: float) -> str:
    """经 ``proxy`` 访问 ``url`` 得到的公网 IP. 失败时抛 ``RequestException``, 内容不对时返回空."""
    async with AsyncSession(proxy=proxy) as http:
        reply = await http.get(url, timeout=timeout)
    return next((line[3:].strip() for line in reply.text.splitlines() if line.startswith("ip=")), "")


class NodeLine:
    def __init__(
        self,
        home: Path,
        catalog: NodeCatalog,
        program: Callable[[], Awaitable[Path]],
        *,
        on_problem: Callable[[str | None], None] = lambda _: None,
        clock: Callable[[], float] = time.monotonic,
        open_exits: OpenExits = mihomo_exits,
        address: Callable[[str, str, float], Awaitable[str]] = public_address,
        in_use: InUse = nodes_in_use,
    ) -> None:
        self._home = home
        self._catalog = catalog
        self._program = program
        self._on_problem = on_problem
        self._clock = clock
        self._open = open_exits
        self._address = address
        self._in_use = in_use
        self._settings: LineSettings | None = None
        self._task: asyncio.Task[None] | None = None
        self._nodes: dict[str, _Node] = {}
        self._addresses: dict[str, str] = {}
        self._wanted: dict[str, float] = {}  # 网站 → 最近一次请求的时刻
        self._retry_at = float("-inf")
        self._problem: str | None = None
        self._last_used: tuple[str, ...] = ()  # 不含之后不好用的
        self._faults: dict[str, list[datetime]] = {}  # 节点 → 最近每次不好用的时间
        self._dead: dict[str, float] = {}
        self._barred: dict[tuple[str, str], float] = {}
        self._held: dict[str, float] = {}  # 网站 → 整站暂停到何时, 期间不为它换节点
        self._passes: dict[tuple[str, str], int] = {}
        self._new_blocked: dict[str, int] = {}  # 网站 → 接连几个没成功过的节点第一次就被拦
        self._new_blocked_before: dict[tuple[str, str], int] = {}  # 节点第一次成功时清掉的计数
        self._no_new: dict[str, float] = {}  # 网站 → 到何时为止不用没成功过的节点
        self._memory_path = home.with_name("nodes.json")
        self._saved: NodeMemory | None = None
        self._saving: asyncio.Task[None] | None = None
        self._draining = False
        self._settled = asyncio.Event()  # 正在连接或换节点时没有设置
        self._settled.set()
        self._in_flight: Counter[str] = Counter()
        self._answers: Counter[str] = Counter()

    # -- 设置与生命周期 --

    def configure(self, settings: LineSettings | None, *, problem: str | None = None) -> None:
        """换设置. ``None`` = 不使用节点, ``problem`` 说明缺了什么. 与当前相同时不打断正在使用的连接."""
        if settings is None:
            self._report(problem)
        if settings == self._settings:
            return
        self._settings = settings
        self._retry_at = float("-inf")
        if settings is not None:
            self._report(None)
        if self._task is not None:
            self._task.cancel()
            self._settled.set()  # 还没有开始就被取消的任务不会自己设置

    async def aclose(self) -> None:
        self._settings = None
        task = self._task
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def exits(self, site: str) -> tuple[ExitSpec, ...]:
        """``site`` 现在可以使用的节点. 没有连接时在后台开始连接, 这次先返回空."""
        settings = self._settings
        if settings is None:
            return ()
        now = self._clock()
        if self._capped(site) and not self._has_worked(site):
            return ()  # 不为它换新节点, 也没有能用的: 不必为它连接
        self._wanted[site] = now
        if self._task is None or self._task.done():
            if now >= self._retry_at:
                self._settled.clear()
                self._task = asyncio.create_task(self._run(settings), name="surfshark-nodes")
            return ()
        return self._usable(site)

    @property
    def changing(self) -> bool:
        """正在连接或换节点, 很快会有节点可用."""
        return not self._settled.is_set()

    async def settled(self) -> None:
        """等到连接或换节点结束 (无论是否成功), 最多 ``SETTLE_S``."""
        with suppress(TimeoutError):
            async with asyncio.timeout(SETTLE_S):
                await self._settled.wait()

    def take(self, code: str) -> None:
        """一个请求分到了节点 ``code``."""
        self._in_flight[code] += 1

    def give_back(self, code: str) -> None:
        self._in_flight[code] -= 1

    def _usable(self, site: str) -> tuple[ExitSpec, ...]:
        if self._draining:
            return ()
        capped = self._capped(site)
        return tuple(
            n.spec
            for n in self._nodes.values()
            if n.failures < LOST_AFTER
            and not self._is_barred(site, n)
            and (not capped or self.succeeded(site, n.info.code))
        )

    def _capped(self, site: str) -> bool:
        return self._no_new.get(site, 0.0) > self._clock()

    def _has_worked(self, site: str) -> bool:
        return any(owner == site and passes > 0 for (owner, _), passes in self._passes.items())

    async def _run(self, settings: LineSettings) -> None:
        try:
            await self._recall()
            program = await self._program()
            while await self._connect(settings, program):
                self._disconnected()
            logger.info("surfshark nodes idle, disconnected", answers=dict(self._answers))
        except (LineError, ServerListError) as exc:
            self._give_up(str(exc))
        except Exception as exc:  # 只记类型: 异常的内容可能带有配置
            self._give_up(f"意外错误: {type(exc).__name__}")
        finally:
            self._disconnected()
            self._settled.set()
            await asyncio.shield(self._remember())

    async def _connect(self, settings: LineSettings, program: Path) -> bool:
        """连接一批节点并保持. 要换节点而断开时返回真, 没有请求而断开时返回假."""
        chosen = await self._choose(settings)
        async with self._open(
            program,
            self._home,
            {
                n.code: WireGuardNode(settings.address, settings.private_key, n.public_key, n.host, WIREGUARD_PORT)
                for n in chosen
            },
            TRACE_URL,
            stagger=STAGGER_S,
            probe=self._probe,
        ) as exits:
            self._adopt(chosen, exits)
            self._report(None)
            self._settled.set()
            logger.info("surfshark nodes connected", nodes=list(self._nodes))
            return await self._hold(settings, exits)

    def _disconnected(self) -> None:
        self._nodes = {}
        self._addresses = {}
        self._draining = False

    async def _recall(self) -> None:
        """本进程第一次连接前读取上次保存的记录."""
        if self._saved is not None:
            return
        self._saved = await asyncio.to_thread(read_memory, self._memory_path)
        now, wall = self._clock(), datetime.now(UTC)
        for item in self._saved.barred:
            left = (item.until - wall).total_seconds()
            if left > 0:
                self._barred.setdefault((item.site, item.code), now + min(left, BARRED_S))
        for site, codes in self._saved.proven.items():
            for code in codes:
                self._passes[(site, code)] = max(TRIAL_PASSES, self._passes.get((site, code), 0))
        self._last_used = self._last_used or tuple(self._saved.last_used)
        self._faults = {code: [*times] for code, times in self._saved.faults.items()}
        for item in self._saved.barred:  # 旧版的记录里没有次数: 被拦过的算一次
            self._faults.setdefault(item.code, [item.until - timedelta(seconds=BARRED_S)])

    async def _remember(self) -> None:
        """记录有变化时保存. 保存单独作为一个任务: 本协程被取消时线程仍在写文件, 下一次保存与断开都要等它写完."""
        # (fork) Q412: 循环等到没有在跑的保存; 同时醒来的另一个协程可能刚又开了一个
        while self._saving is not None and not self._saving.done():
            await asyncio.wait({self._saving})
        if self._saved is None:
            return
        now, wall = self._clock(), datetime.now(UTC).replace(microsecond=0)
        kept = {(item.site, item.code): item for item in self._saved.barred}
        barred: list[_Barred] = []
        for (site, code), until in sorted(self._barred.items()):
            if until <= now:
                continue
            item = _Barred(site=site, code=code, until=wall + timedelta(seconds=until - now))
            old = kept.get((site, code))
            same = old is not None and abs(old.until - item.until) < timedelta(minutes=1)
            barred.append(old if old is not None and same else item)
        faults = {code: [*self._faults[code]] for code in sorted(self._fault_counts())}
        proven: dict[str, list[str]] = {}
        for site, code in sorted(self._passes):
            if self.proven(site, code):
                proven.setdefault(site, []).append(code)
        memory = NodeMemory(last_used=list(self._last_used), barred=barred, faults=faults, proven=proven)
        if memory == self._saved:
            return
        self._saved = memory
        self._saving = asyncio.create_task(self._save(memory), name="surfshark-node-record")
        await asyncio.wait({self._saving})

    async def _save(self, memory: NodeMemory) -> None:
        """保存失败只影响重启之后, 不影响使用."""
        try:
            await asyncio.to_thread(write_memory, self._memory_path, memory)
        except OSError as exc:
            logger.warning("surfshark node record not saved", problem=type(exc).__name__)

    def _give_up(self, problem: str) -> None:
        """``RETRY_S`` 后再连接; 停用的节点在那之前到期的, 到期就连."""
        now = self._clock()
        waits = (until - now for until in (*self._barred.values(), *self._dead.values()) if until > now)
        wait = min([RETRY_S, *waits])
        self._retry_at = now + wait
        logger.warning("surfshark nodes unavailable", problem=problem, retry_s=round(wait))
        self._report(problem)

    def _report(self, problem: str | None) -> None:
        if problem != self._problem:
            self._problem = problem
            self._on_problem(problem)

    async def _choose(self, settings: LineSettings) -> list[SurfsharkNode]:
        now = self._clock()
        self._dead = {code: until for code, until in self._dead.items() if until > now}
        self._barred = {key: until for key, until in self._barred.items() if until > now}
        elsewhere = await self._in_use(settings.in_use_urls, lingering=True)
        active = self._active_sites(settings)
        needing = [site for site in active if not self._capped(site)] or active
        # 先只挑需要节点的网站都没停用的; 不够时再用只被一部分网站停用的补足 (别的网站照样能用).
        # 反过来会每次挑回同一批, 被拦的那个网站永远换不到节点
        barred_by_any = {code for site, code in self._barred if not needing or site in needing}
        barred_by_all = {code for _, code in self._barred if all((site, code) in self._barred for site in needing)}
        skip = settings.skip | elsewhere | self._dead.keys()
        faults = self._fault_counts()
        prefer = (*sorted(settings.prefer, key=lambda code: faults.get(code, 0)), *self._last_used)
        catalog = await self._catalog.nodes()
        nodes = choose_nodes(catalog, settings.count, skip=skip | barred_by_any, prefer=prefer, faults=faults)
        if len(nodes) < settings.count:
            taken = {node.code for node in nodes}
            nodes += choose_nodes(
                catalog, settings.count - len(nodes), skip=skip | barred_by_all | taken, prefer=prefer, faults=faults
            )
        if not nodes:
            raise LineError("没有可用的节点: 列表里的节点都被排除了")
        return nodes

    async def _probe(self, proxy: str, url: str, timeout: float) -> str | None:
        try:
            address = await self._address(proxy, url, timeout)
        except RequestException as exc:
            return type(exc).__name__
        if not address:
            return "没有返回公网 IP"
        self._addresses[proxy] = address
        return None

    def _adopt(self, chosen: Sequence[SurfsharkNode], exits: MihomoExits) -> None:
        """登记接通的节点. 公网 IP 相同的只留一个: 对网站来说它们是同一个访问者."""
        taken: set[str] = set()
        ready: dict[str, _Node] = {}
        for info in chosen:
            url = exits.urls.get(info.code)
            address = self._addresses.get(url) if url is not None else None
            if url is None or address is None:
                self._drop(info.code)
                continue
            if address in taken:
                self._dead[info.code] = self._clock() + DEAD_S
                continue
            taken.add(address)
            name = f"surf-{info.code}"
            ready[info.code] = _Node(info, ExitSpec(name, url, "other", name, name, node=info.code))
        if not ready:
            raise LineError(f"{len(chosen)} 个节点都连接不上")
        self._nodes = ready
        self._last_used = tuple(ready)

    async def _hold(self, settings: LineSettings, exits: MihomoExits) -> bool:
        """保持连接到没有请求 (返回假) 或该换节点 (返回真) 为止."""
        connected_at = self._clock()
        swap_at = connected_at + SWAP_S
        while sites := self._active_sites(settings):
            if not exits.alive:
                raise LineError("mihomo 意外退出")
            if all(node.failures >= LOST_AFTER for node in self._nodes.values()):
                raise LineError("节点全部断线")
            if taken := await self._in_use(settings.in_use_urls) & self._nodes.keys():
                logger.info("surfshark nodes used elsewhere", nodes=sorted(taken))
                self._settled.clear()
                return True
            now = self._clock()
            empty = any(not self._usable(site) for site in sites if not self._capped(site))  # 到上限的网站空着不催着换
            if now >= swap_at or (empty and now >= connected_at + EMPTY_SWAP_S):
                swap_at = now + SWAP_S
                if any(self._is_short(site, settings) for site in sites) and await self._has_others(settings):
                    logger.info("surfshark nodes swapping", nodes=list(self._nodes), answers=dict(self._answers))
                    await self._drain()
                    return True
                self._settled.set()  # 没有别的节点可换, 不再让请求等待
            await self._remember()
            await asyncio.sleep(CHECK_S)
        return False

    async def _drain(self) -> None:
        """停止分配节点, 等正在进行的请求结束."""
        self._draining = True
        self._settled.clear()
        deadline = self._clock() + DRAIN_S
        while any(self._in_flight[code] > 0 for code in self._nodes) and self._clock() < deadline:
            await asyncio.sleep(min(CHECK_S, 0.5))

    def _active_sites(self, settings: LineSettings) -> list[str]:
        now = self._clock()
        return [site for site, at in self._wanted.items() if now - at < settings.idle_s]

    def _is_short(self, site: str, settings: LineSettings) -> bool:
        """``site`` 可用的节点不足, 并且没有达到换节点的上限, 也没有整站暂停."""
        now = self._clock()
        if self._held.get(site, 0.0) > now or self._capped(site):
            return False
        barred = sum(until > now for (barred_site, _), until in self._barred.items() if barred_site == site)
        return (settings.max_barred == 0 or barred < settings.max_barred) and len(self._usable(site)) < settings.count

    async def _has_others(self, settings: LineSettings) -> bool:
        try:
            chosen = await self._choose(settings)
        except LineError, ServerListError:  # 没有别的节点可换: 继续用现有的
            return False
        return any(node.code not in self._nodes for node in chosen)

    # -- 各节点的表现 --

    def _is_barred(self, site: str, node: _Node) -> bool:
        return self._barred.get((site, node.info.code), float("-inf")) > self._clock()

    def answered(self, site: str, code: str) -> None:
        """节点在 ``site`` 上取到了内容."""
        node = self._nodes.get(code)
        if node is not None:
            node.failures = 0
            if code not in self._last_used and not self._is_barred(site, node):
                self._last_used += (code,)
        self._answers[code] += 1
        if not self.succeeded(site, code):  # 新节点成功: 从头数
            self._new_blocked_before[(site, code)] = self._new_blocked.pop(site, 0)
            self._no_new.pop(site, None)
        self._passes[(site, code)] = self._passes.get((site, code), 0) + 1

    def silent(self, code: str) -> None:
        """经节点的请求没有拿到任何回应. 连续 ``LOST_AFTER`` 次就停用."""
        node = self._nodes.get(code)
        if node is None:
            return
        node.failures += 1
        if node.failures == LOST_AFTER:
            self._drop(code)
            logger.warning("surfshark node lost", node=code)

    def _drop(self, code: str) -> None:
        """连接不上或断线的节点, 一段时间内不再挑选."""
        works = any(passes >= TRIAL_PASSES for (_, proven), passes in self._passes.items() if proven == code)
        self._dead[code] = self._clock() + (RETRY_S if works else DEAD_S)
        self._note_fault(code)

    def proven(self, site: str, code: str) -> bool:
        """节点在 ``site`` 上是否已经试用通过."""
        return self._passes.get((site, code), 0) >= TRIAL_PASSES

    def succeeded(self, site: str, code: str) -> bool:
        """节点在 ``site`` 上成功过."""
        return self._passes.get((site, code), 0) > 0

    def bar(self, site: str, code: str, reason: str, *, max_new_blocked: int | None = None) -> None:
        """``site`` 拦了这个节点, ``BARRED_S`` 内不再用于该网站; 试用通过的只停 ``PROVEN_BARRED_S``."""
        passed = self.proven(site, code)
        passes = self._passes.pop((site, code), 0)
        if reason == "challenge_page" and passes == 1:  # 唯一那次「成功」就是这张认不出的页面
            self._new_blocked[site] = self._new_blocked_before.get((site, code), 0)
            passes = 0
        now = self._clock()
        already = self._barred.get((site, code), float("-inf")) > now  # 同时发出的几个请求只算一次
        if max_new_blocked is not None and passes == 0 and not already:
            count = self._new_blocked.get(site, 0) + 1
            self._new_blocked[site] = count
            if count >= max_new_blocked:
                del self._new_blocked[site]
                self._no_new[site] = now + NO_NEW_S
                logger.warning("surfshark new nodes stopped", site=site, blocked=count, stop_s=round(NO_NEW_S))
        self._stop_using(site, code, PROVEN_BARRED_S if passed else BARRED_S)
        logger.warning("surfshark node barred", site=site, node=code, reason=reason, passed_trial=passed)

    def rest(self, site: str, code: str, seconds: float) -> None:
        """``site`` 限制了这个节点的访问次数: 换用别的, ``seconds`` 秒后可以再选它, 不用重新试用."""
        self._stop_using(site, code, seconds)
        logger.info("surfshark node limited", site=site, node=code, rest_s=round(seconds))

    def hold(self, site: str, seconds: float) -> None:
        """``site`` 整站暂停 ``seconds`` 秒: 换节点也没有用, 期间不为它换."""
        self._held[site] = max(self._held.get(site, 0.0), self._clock() + seconds)

    def _stop_using(self, site: str, code: str, seconds: float) -> None:
        """能用的节点都没有了时, 从现在起就算「正在换节点」: 排队的请求等新节点, 不直接失败."""
        now = self._clock()
        until = self._barred.get((site, code), float("-inf"))
        if until <= now:  # 同时发出的几个请求被拦只算一次
            self._note_fault(code)
        self._barred[(site, code)] = max(until, now + seconds)
        if self._nodes and not self._usable(site) and not self._capped(site):
            self._settled.clear()

    def _note_fault(self, code: str) -> None:
        self._faults.setdefault(code, []).append(datetime.now(UTC).replace(microsecond=0))
        self._last_used = tuple(used for used in self._last_used if used != code)

    def _fault_counts(self) -> dict[str, int]:
        """各节点最近 ``FAULT_DAYS`` 天不好用的次数, 不含 0 次的; 更早的记录在此清除."""
        since = datetime.now(UTC) - timedelta(days=FAULT_DAYS)
        recent = {code: [at for at in times if at > since] for code, times in self._faults.items()}
        self._faults = {code: times for code, times in recent.items() if times}
        return {code: len(times) for code, times in self._faults.items()}

    def free_in(self, site: str) -> float:
        """没有节点可用时, 最早多少秒后会有. 不知道时为无穷大."""
        now = self._clock()
        if self._retry_at > now:
            return self._retry_at - now
        capped = self._capped(site)
        waits = [
            until - now
            for (barred_site, code), until in self._barred.items()
            if barred_site == site and until > now and (not capped or self.succeeded(site, code))
        ]
        if capped:
            waits.append(self._no_new[site] - now)
        return min(waits, default=float("inf"))

    def status(self) -> LineStatus:
        """脱敏状态: 没有节点地址、公网 IP 与密钥."""
        settings = self._settings
        if settings is None:
            return LineStatus("off", problem=self._problem, list_problem=self._catalog.problem)
        running = self._task is not None and not self._task.done()
        retry_in = max(0.0, self._retry_at - self._clock())
        state: LineState = "idle"
        if running:
            state = "running" if self._nodes else "connecting"
        elif self._problem is not None:
            state = "failed"
        rows: list[NodeStatus] = []
        now = self._clock()
        for code, node in self._nodes.items():
            node_state: NodeState = "ready" if node.failures < LOST_AFTER else "lost"
            barred = sorted(site for (site, c), until in self._barred.items() if c == code and until > now)
            rows.append(NodeStatus(code, node.info.country_code, node.info.city, node_state, barred))
        return LineStatus(state, self._problem, retry_in, self._catalog.problem, rows)


@dataclass(slots=True)
class _Holder:
    line: NodeLine | None = None


def _holder(health: ExitHealth) -> _Holder:
    return health.extra("surfshark", _Holder)


def attach_node_line(health: ExitHealth, line: NodeLine) -> None:
    """登记本进程的节点连接. 只有主进程登记: 同一把密钥不能在两个进程里连接同一个节点."""
    _holder(health).line = line


def node_line(health: ExitHealth) -> NodeLine | None:
    return _holder(health).line


async def close_node_line(health: ExitHealth | None) -> None:
    line = node_line(health) if health is not None else None
    if line is not None:
        await line.aclose()
