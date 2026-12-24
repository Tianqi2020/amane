"""(fork) 按需连接几个 Surfshark 节点, 供代理池使用. 契约见 ``docs/dev/proxy-pool.md``「Surfshark 节点」.

- 会话级对象 (挂在 ``ExitHealth`` 上), 热重载时保留; 设置有变才断开重连;
- ``exits`` 由路由在每次请求时调用: 没有连接就在后台开始连接并先返回空, 请求照走原线路, 不等待;
- ``idle_s`` 内没有请求就断开; 连接失败、mihomo 退出或节点全部断线时, ``RETRY_S`` 后有请求才再连;
- 只连接 ``count`` 个. 有节点断线或被正在访问的网站拦下时, 隔 ``SWAP_S`` 重连一次, 留下能用的, 其余换成没试过的,
  直到补足或列表里的节点都试过; ``max_barred`` 不为 0 时, 一个网站一天内拦下这么多个后也不再换;
- 别的代理软件正在使用的节点不连接; 使用中的节点被别的软件选中时立刻换掉;
- 换节点前先停止分配, 等正在进行的请求结束 (最多 ``DRAIN_S``), 能用的节点上的请求不会中断;
- 哪个节点在哪个网站被拦、上次使用了哪些节点也记在这里, 保存在 ``home`` 旁边, 重启后仍然有效.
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
DRAIN_S = 60.0
"""换节点前最多等正在进行的请求多久: 请求在发出之前还要等该节点的访问间隔."""
SETTLE_S = 120.0
"""原线路不能使用时, 最多等连接或换节点多久."""
LOST_AFTER = 3
"""连续多少次请求没有拿到回应就停用该节点."""
DEAD_S = 6 * 3600.0
"""停用的节点多久之内不再挑选."""
BARRED_S = 24 * 3600.0
"""被某个网站拦截的节点多久之内不再用于该网站."""
TRIAL_PASSES = 3
"""一个节点在一个网站上成功这么多次才算试用通过."""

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
    """重启后仍然需要的记录: 不重新试用已经被拦的节点, 沿用能用的节点."""

    last_used: list[str] = []
    barred: list[_Barred] = []


def read_memory(path: Path) -> NodeMemory:
    """(同步) 没有或已损坏时返回空记录."""
    try:
        return NodeMemory.model_validate_json(path.read_bytes())
    except OSError, ValidationError:
        return NodeMemory()


def write_memory(path: Path, memory: NodeMemory) -> None:
    """(同步) 先写临时文件再替换."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".tmp")
    partial.write_text(memory.model_dump_json(), encoding="utf-8")
    partial.replace(path)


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
        self._last_used: tuple[str, ...] = ()
        self._dead: dict[str, float] = {}
        self._barred: dict[tuple[str, str], float] = {}
        self._passes: dict[tuple[str, str], int] = {}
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
        return tuple(n.spec for n in self._nodes.values() if n.failures < LOST_AFTER and not self._is_barred(site, n))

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
        self._last_used = self._last_used or tuple(self._saved.last_used)

    async def _remember(self) -> None:
        """记录有变化时保存. 保存单独作为一个任务: 本协程被取消时线程仍在写文件, 下一次保存与断开都要等它写完."""
        if self._saving is not None:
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
        memory = NodeMemory(last_used=list(self._last_used), barred=barred)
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
        self._retry_at = self._clock() + RETRY_S
        logger.warning("surfshark nodes unavailable", problem=problem, retry_s=RETRY_S)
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
        skip = settings.skip | elsewhere | self._dead.keys() | {code for _, code in self._barred}
        nodes = choose_nodes(
            await self._catalog.nodes(),
            settings.count,
            skip=skip,
            prefer=(*settings.prefer, *self._last_used),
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
            if url is None or address is None or address in taken:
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
        swap_at = self._clock() + SWAP_S
        while sites := self._active_sites(settings):
            if not exits.alive:
                raise LineError("mihomo 意外退出")
            if all(node.failures >= LOST_AFTER for node in self._nodes.values()):
                raise LineError("节点全部断线")
            if taken := await self._in_use(settings.in_use_urls) & self._nodes.keys():
                logger.info("surfshark nodes used elsewhere", nodes=sorted(taken))
                self._settled.clear()
                return True
            if self._clock() >= swap_at:
                swap_at = self._clock() + SWAP_S
                if any(self._is_short(site, settings) for site in sites) and await self._has_untried(settings):
                    logger.info("surfshark nodes swapping", nodes=list(self._nodes), answers=dict(self._answers))
                    await self._drain()
                    return True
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
        """``site`` 可用的节点不足, 并且没有达到换节点的上限."""
        now = self._clock()
        barred = sum(until > now for (barred_site, _), until in self._barred.items() if barred_site == site)
        return (settings.max_barred == 0 or barred < settings.max_barred) and len(self._usable(site)) < settings.count

    async def _has_untried(self, settings: LineSettings) -> bool:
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
        self._answers[code] += 1
        self._passes[(site, code)] = self._passes.get((site, code), 0) + 1

    def silent(self, code: str) -> None:
        """经节点的请求没有拿到任何回应. 连续 ``LOST_AFTER`` 次就停用."""
        node = self._nodes.get(code)
        if node is None:
            return
        node.failures += 1
        if node.failures == LOST_AFTER:
            self._dead[code] = self._clock() + DEAD_S
            logger.warning("surfshark node lost", node=code)

    def proven(self, site: str, code: str) -> bool:
        """节点在 ``site`` 上是否已经试用通过."""
        return self._passes.get((site, code), 0) >= TRIAL_PASSES

    def bar(self, site: str, code: str, reason: str) -> bool:
        """``site`` 拦了这个节点, 一天内不再用于该网站. 返回此前是否已经试用通过."""
        passed = self.proven(site, code)
        self._passes.pop((site, code), None)
        self._barred[(site, code)] = self._clock() + BARRED_S
        logger.warning("surfshark node barred", site=site, node=code, reason=reason, passed_trial=passed)
        return passed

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
