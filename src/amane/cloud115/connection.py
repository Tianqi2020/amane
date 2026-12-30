"""与 115 的公共连接: 登录、传输名额与专用线路由后台重新打包和其他传输共用一份.

各连各的会各占一套名额, 合起来超过 115 的上限; 两条线路用同一把密钥连同一个节点时会互相打断.
"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog
from curl_cffi.requests import AsyncSession

from ..db.models import TaskStatus
from ..enums import TaskType
from ..net.mihomo_line import MihomoLine, mihomo_line
from ..net.mihomo_program import ensure_mihomo
from ..net.surfshark import NodeCatalog
from ..net.surfshark_city import surfshark_city
from .api import LoginLost
from .budget import SpaceBudget
from .cloud_download.api import WebCloudDownload
from .guard import GuardedApi
from .password_login import has_credentials, relogin
from .session_store import load_session
from .transfer.api import TransferApi
from .transfer.courier import TransferSlots, WebCourier
from .web_api import RETRY_WAITS, WebApi

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable
    from pathlib import Path

    from ..config import HotSettings
    from ..config.manager import Cloud115Config
    from ..db.repository import Repository
    from .api import Cloud115Api, Session
    from .cloud_download.api import CloudDownloadApi
    from .transfer.courier import Courier
    from .transfer.slots import Lane

logger = structlog.get_logger()

_UPLOAD_SITE = "https://oss-cn-shenzhen.aliyuncs.com/"
"""115 的上传服务器所在的存储服务, 用来判断专用线路通不通."""
_RECHECK_S = 5.0

BUSY_TASKS = (
    TaskType.DISCARD,
    TaskType.DISCARD_RESTORE,
    TaskType.DISCARD_DATA_PACK,
    TaskType.ORGANIZE,
    TaskType.UPSCALE,
    TaskType.POSTER_UPSCALE,
)
"""这些任务在跑时后台重新打包给它们让硬盘与网络."""


@dataclass(slots=True)
class Connection:
    api: Cloud115Api
    slots: TransferSlots
    courier: Callable[[Lane], Courier]
    cloud: CloudDownloadApi
    closers: list[AsyncSession[Any]] = field(default_factory=list)
    remote: asyncio.Lock = field(default_factory=asyncio.Lock)
    """列目录、建文件夹、移动、删除一次一个: 同时建同名文件夹会撞."""
    space: SpaceBudget = field(default_factory=lambda: SpaceBudget(0))
    """本机临时文件夹的名额, 各种传输合用. 上限由每一轮开始时按硬盘剩余填 (``stops.local_limit``)."""

    async def close(self) -> None:
        for http in self.closers:
            await http.close()
        await self.api.close()


type Connect = Callable[[Session, Cloud115Config, Path, str | None], Connection]
"""最后一个是专用线路的代理地址, 没有为空."""


@dataclass(frozen=True, slots=True)
class WebClients:
    """接口、下载、上传各走设置里定的代理."""

    web: WebApi
    downloads: AsyncSession[Any]
    uploads: AsyncSession[Any]

    async def close(self) -> None:
        await self.downloads.close()
        await self.uploads.close()
        await self.web.close()


def open_clients(session: Session, cfg: Cloud115Config, data_dir: Path, line: str | None) -> WebClients:
    proxy = cfg.repack_proxy or cfg.proxy or None

    async def again() -> Session:
        return await relogin(cfg, data_dir, session)

    web = WebApi(
        session,
        list_api=cfg.list_api,
        gap=(cfg.request_gap_min_s, cfg.request_gap_max_s),
        proxy=proxy,
        relogin=again if has_credentials(cfg) else None,
        retry_waits=RETRY_WAITS,
    )
    transfer = line or proxy
    return WebClients(
        web, AsyncSession(proxy=None if cfg.repack_download_direct else transfer), AsyncSession(proxy=transfer)
    )


def connect_web(session: Session, cfg: Cloud115Config, data_dir: Path, line: str | None = None) -> Connection:
    clients = open_clients(session, cfg, data_dir, line)
    slots = TransferSlots(cfg.repack_downloads, cfg.repack_uploads)
    transfer = TransferApi(clients.web)

    def courier(lane: Lane) -> Courier:
        return WebCourier(transfer, clients.downloads, clients.uploads, slots, workers=cfg.repack_downloads, lane=lane)

    return Connection(clients.web, slots, courier, WebCloudDownload(clients.web), [clients.downloads, clients.uploads])


@asynccontextmanager
async def dedicated_line(hot: HotSettings, data_dir: Path, catalog: NodeCatalog) -> AsyncGenerator[MihomoLine | None]:
    """设置里选了城市才有; 第一次用时先下载 mihomo. 起不来抛 ``LineError``."""
    if not hot.cloud115.repack_line_city:
        yield None
        return
    node = await surfshark_city(hot.cloud115.repack_line_city, hot.network.surfshark, catalog)
    program = await ensure_mihomo(data_dir, hot.network.proxy)
    async with mihomo_line(program, node, data_dir / "cloud115" / "line", _UPLOAD_SITE) as line:
        yield line


def connection_settings(hot: HotSettings) -> tuple[object, ...]:
    """改了就要重新连接的设置."""
    cfg, account = hot.cloud115, hot.network.surfshark
    return (
        cfg.login_app,
        cfg.list_api,
        cfg.request_gap_min_s,
        cfg.request_gap_max_s,
        cfg.proxy,
        cfg.repack_proxy,
        cfg.repack_download_direct,
        cfg.repack_line_city,
        account.private_key,
        account.address,
    )


class NotLoggedIn(LoginLost):
    """还没登录 115."""


@dataclass(slots=True)
class _Open:
    connection: Connection
    line: MihomoLine | None
    settings: tuple[object, ...]
    stack: AsyncExitStack[bool | None]
    users: int = 0


@dataclass(frozen=True, slots=True)
class Lease:
    """借到的公共连接. ``outdated`` 之后要尽快还: 后来的人等旧的都还了才能重新连接."""

    connection: Connection
    outdated: Callable[[], bool]
    """设置变了, 或专用线路断了."""


@dataclass(frozen=True, slots=True)
class _Member:
    halt: Callable[[], Awaitable[None]]
    resume: Callable[[], None]


class ConnectionHub:
    """第一个借的人来时连接, 最后一个还了就断开."""

    def __init__(
        self,
        hot: Callable[[], HotSettings],
        data_dir: Path,
        *,
        repo: Repository,
        catalog: NodeCatalog | None = None,
        connect: Connect = connect_web,
    ) -> None:
        self._repo = repo
        self._hot = hot
        self._data_dir = data_dir
        self._catalog = catalog or NodeCatalog(data_dir / "surfshark" / "servers.json")
        self._connect = connect
        self._open: _Open | None = None
        self._turn = asyncio.Condition()
        self._members: list[_Member] = []
        self._quiet = 0

    def join(self, halt: Callable[[], Awaitable[None]], resume: Callable[[], None]) -> None:
        """登记一个会用连接的服务: ``quiet`` 时调 ``halt`` 让它停下并还掉连接, 之后调 ``resume``."""
        self._members.append(_Member(halt, resume))

    @property
    def quieted(self) -> bool:
        """盘点、整理或撤销正在进行: 各服务不得开始新的一轮."""
        return self._quiet > 0

    @asynccontextmanager
    async def quiet(self) -> AsyncGenerator[None]:
        """盘点、整理、撤销期间全部传输停下; 做了一半的由各服务留着进度."""
        self._quiet += 1
        try:
            for member in self._members:
                await member.halt()
            yield
        finally:
            self._quiet -= 1
            for member in self._members:
                member.resume()

    @asynccontextmanager
    async def line(self) -> AsyncGenerator[MihomoLine | None]:
        """单独起一条专用线路 (试传用). 只能在 ``quiet`` 里用: 同一个节点同时只能有一条."""
        async with dedicated_line(self._hot(), self._data_dir, self._catalog) as line:
            yield line

    @asynccontextmanager
    async def lease(self) -> AsyncGenerator[Lease]:
        """没登录抛 ``NotLoggedIn``, 专用线路起不来抛 ``LineError``."""
        async with self._turn:
            while self._open is not None and self._outdated(self._open):
                with suppress(TimeoutError):
                    async with asyncio.timeout(_RECHECK_S):  # 设置改回去或线路的状态变化没有人通知
                        await self._turn.wait()
            if self._open is None:
                self._open = await self._start()
            current = self._open
            current.users += 1
        try:
            yield Lease(current.connection, lambda: self._outdated(current))
        finally:
            await self._give_back(current)

    def _outdated(self, current: _Open) -> bool:
        return current.settings != connection_settings(self._hot()) or (
            current.line is not None and not current.line.alive
        )

    async def _start(self) -> _Open:
        hot = self._hot()
        session = load_session(self._data_dir)
        if session is None:
            raise NotLoggedIn("还没登录 115")
        async with AsyncExitStack() as stack:
            line = await stack.enter_async_context(self.line())
            connection = self._connect(session, hot.cloud115, self._data_dir, line.url if line is not None else None)
            stack.push_async_callback(connection.close)
            connection.api = GuardedApi(
                connection.api, self._repo, lambda: self._hot().cloud115
            )  # 整理、归档、换包经这个接口的写请求过闸 (传输与云下载不经过)
            return _Open(connection, line, connection_settings(hot), stack.pop_all())

    async def _give_back(self, current: _Open) -> None:
        async with self._turn:
            current.users -= 1
            if current.users == 0:
                self._open = None
                await current.stack.aclose()
            self._turn.notify_all()

    async def adjust_slots(self, connection: Connection, repo: Repository) -> bool:
        """按现在的设置与别的任务忙不忙调名额; 返回后台重新打包要不要让路."""
        cfg = self._hot().cloud115
        busy = bool(await repo.find_tasks(statuses=[TaskStatus.RUNNING], task_types=BUSY_TASKS))
        connection.slots.resize(cfg.repack_downloads, cfg.repack_uploads, yielding=busy)
        return busy
