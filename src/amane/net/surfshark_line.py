"""(fork) 按需连接几个 Surfshark 节点, 供代理池使用. 契约见 ``docs/dev/proxy-pool.md``「Surfshark 节点」.

- 会话级对象 (挂在 ``ExitHealth`` 上), 热重载时保留; 设置有变才断开重连;
- ``exits`` 由路由在每次请求时调用: 没有连接就在后台开始连接并先返回空, 请求照走原线路, 不等待;
- ``idle_s`` 内没有请求就断开; 连接失败、mihomo 退出或节点全部断线时, ``RETRY_S`` 后有请求才再连;
- 哪个节点在哪个网站被拦也记在这里, 断开重连后仍然有效, 只在内存里.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol

import structlog
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException

from .mihomo_exits import ExitNode, MihomoExits, mihomo_exits, read_identity
from .mihomo_line import LineError, WireGuardNode
from .proxy_pool import ExitHealth, ExitSpec
from .surfshark import (
    LIST_MAX_AGE,
    WIREGUARD_PORT,
    CachedList,
    ServerListError,
    SurfsharkNode,
    choose_nodes,
    download_server_list,
    parse_server_list,
    read_cache,
    write_cache,
)

logger = structlog.get_logger()

TRACE_URL = "https://www.cloudflare.com/cdn-cgi/trace"
"""返回访问者的公网 IP: 既确认节点接通, 又用于核对各节点的 IP 互不相同."""
SPARE = 2
"""多连接几个备用: 有节点不通、断线或被某个网站拦截时顶上."""
STAGGER_S = 1.0
RETRY_S = 600.0
CHECK_S = 5.0
LOST_AFTER = 3
"""连续多少次请求没有拿到回应就停用该节点."""
DEAD_S = 6 * 3600.0
"""停用的节点多久之内不再挑选."""
BARRED_S = 24 * 3600.0
"""被某个网站拦截的节点多久之内不再用于该网站."""
TRIAL_PASSES = 3
"""一个节点在一个网站上成功这么多次才算试用通过."""

type LineState = Literal["off", "idle", "connecting", "running", "failed"]
type NodeState = Literal["ready", "spare", "lost"]


@dataclass(frozen=True, slots=True)
class LineSettings:
    program: Path
    key_file: Path
    count: int
    prefer: tuple[str, ...] = ()
    skip: frozenset[str] = frozenset()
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


class OpenExits(Protocol):
    def __call__(
        self,
        program: Path,
        identity: WireGuardNode,
        home: Path,
        nodes: Sequence[ExitNode],
        probe_url: str,
        *,
        stagger: float,
        probe: Callable[[str, str, float], Awaitable[str | None]],
    ) -> AbstractAsyncContextManager[MihomoExits]: ...


async def public_address(proxy: str, url: str, timeout: float) -> str:
    """经 ``proxy`` 访问 ``url`` 得到的公网 IP. 失败时抛 ``RequestException``, 内容不对时返回空."""
    async with AsyncSession(proxy=proxy) as http:
        reply = await http.get(url, timeout=timeout)
    return next((line[3:].strip() for line in reply.text.splitlines() if line.startswith("ip=")), "")


class NodeLine:
    def __init__(
        self,
        home: Path,
        *,
        on_problem: Callable[[str | None], None] = lambda _: None,
        clock: Callable[[], float] = time.monotonic,
        open_exits: OpenExits = mihomo_exits,
        download: Callable[[], Awaitable[bytes]] = download_server_list,
        address: Callable[[str, str, float], Awaitable[str]] = public_address,
    ) -> None:
        self._home = home
        self._on_problem = on_problem
        self._clock = clock
        self._open = open_exits
        self._download = download
        self._address = address
        self._settings: LineSettings | None = None
        self._task: asyncio.Task[None] | None = None
        self._nodes: dict[str, _Node] = {}
        self._addresses: dict[str, str] = {}
        self._wanted_at = float("-inf")
        self._retry_at = float("-inf")
        self._problem: str | None = None
        self._list_problem: str | None = None
        self._list_lock = asyncio.Lock()
        self._last_used: tuple[str, ...] = ()
        self._dead: dict[str, float] = {}
        self._barred: dict[tuple[str, str], float] = {}
        self._passes: dict[tuple[str, str], int] = {}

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

    async def aclose(self) -> None:
        self._settings = None
        task = self._task
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def exits(self, site: str) -> tuple[ExitSpec, ...]:
        """``site`` 现在可以使用的节点, 最多 ``count`` 个. 没有连接时在后台开始连接, 这次先返回空."""
        settings = self._settings
        if settings is None:
            return ()
        now = self._clock()
        self._wanted_at = now
        if self._task is None or self._task.done():
            if now >= self._retry_at:
                self._task = asyncio.create_task(self._run(settings), name="surfshark-nodes")
            return ()
        usable = [n.spec for n in self._nodes.values() if n.failures < LOST_AFTER and not self._is_barred(site, n)]
        return tuple(usable[: settings.count])

    async def _run(self, settings: LineSettings) -> None:
        try:
            identity = await asyncio.to_thread(read_identity, settings.key_file)
            chosen = await self._choose(settings)
            async with self._open(
                settings.program,
                identity,
                self._home / "run",
                [ExitNode(n.code, n.host, n.public_key, WIREGUARD_PORT) for n in chosen],
                TRACE_URL,
                stagger=STAGGER_S,
                probe=self._probe,
            ) as exits:
                self._adopt(chosen, exits)
                self._report(None)
                logger.info("surfshark nodes connected", nodes=list(self._nodes))
                await self._hold(settings, exits)
            logger.info("surfshark nodes idle, disconnected")
        except (LineError, ServerListError) as exc:
            self._give_up(str(exc))
        except Exception as exc:  # 只记类型: 异常的内容可能带有配置
            self._give_up(f"意外错误: {type(exc).__name__}")
        finally:
            self._nodes = {}
            self._addresses = {}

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
        skip = settings.skip | self._dead.keys() | {code for _, code in self._barred}
        nodes = choose_nodes(
            (await self.server_list()).nodes,
            settings.count + SPARE,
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

    async def _hold(self, settings: LineSettings, exits: MihomoExits) -> None:
        """保持连接到没有请求为止."""
        while self._clock() - self._wanted_at < settings.idle_s:
            if not exits.alive:
                raise LineError("mihomo 意外退出")
            if all(node.failures >= LOST_AFTER for node in self._nodes.values()):
                raise LineError("节点全部断线")
            await asyncio.sleep(CHECK_S)

    # -- 服务器列表 --

    async def server_list(self) -> CachedList:
        """一天内的缓存直接使用, 过期重新取. 取不到或格式变了时沿用旧缓存, 没有缓存才抛 ``ServerListError``."""
        path = self._home / "servers.json"
        async with self._list_lock:
            cached = await asyncio.to_thread(read_cache, path)
            now = datetime.now(UTC)
            if cached is not None and now - cached.fetched_at < LIST_MAX_AGE:
                return cached
            try:
                content = await self._download()
                nodes = parse_server_list(content)
            except ServerListError as exc:
                self._list_problem = str(exc)
                if cached is None:
                    raise
                logger.warning("surfshark server list not refreshed", problem=str(exc), kept=cached.fetched_at)
                return cached
            await asyncio.to_thread(write_cache, path, content)
            self._list_problem = None
            return CachedList(nodes, now)

    # -- 各节点的表现 --

    def _is_barred(self, site: str, node: _Node) -> bool:
        return self._barred.get((site, node.info.code), float("-inf")) > self._clock()

    def answered(self, site: str, code: str) -> None:
        """节点在 ``site`` 上取到了内容."""
        node = self._nodes.get(code)
        if node is not None:
            node.failures = 0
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

    def bar(self, site: str, code: str, reason: str) -> bool:
        """``site`` 拦了这个节点, 一天内不再用于该网站. 返回此前是否已经试用通过."""
        passed = self._passes.pop((site, code), 0) >= TRIAL_PASSES
        self._barred[(site, code)] = self._clock() + BARRED_S
        logger.warning("surfshark node barred", site=site, node=code, reason=reason, passed_trial=passed)
        return passed

    def status(self) -> LineStatus:
        """脱敏状态: 没有节点地址、公网 IP 与密钥."""
        settings = self._settings
        if settings is None:
            return LineStatus("off", problem=self._problem, list_problem=self._list_problem)
        running = self._task is not None and not self._task.done()
        retry_in = max(0.0, self._retry_at - self._clock())
        state: LineState = "idle"
        if running:
            state = "running" if self._nodes else "connecting"
        elif self._problem is not None:
            state = "failed"
        rows: list[NodeStatus] = []
        active = 0
        for code, node in self._nodes.items():
            node_state: NodeState = "lost"
            if node.failures < LOST_AFTER:
                node_state = "ready" if active < settings.count else "spare"
                active += 1
            now = self._clock()
            barred = sorted(site for (site, c), until in self._barred.items() if c == code and until > now)
            rows.append(NodeStatus(code, node.info.country_code, node.info.city, node_state, barred))
        return LineStatus(state, self._problem, retry_in, self._list_problem, rows)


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
