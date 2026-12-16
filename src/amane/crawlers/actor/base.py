from __future__ import annotations

import time
from abc import ABC, abstractmethod
from contextvars import ContextVar
from typing import TYPE_CHECKING, ClassVar, Protocol

import structlog

from ...net.connectivity import ConnectivityOutcome
from ...net.cookie_import import live_cookies
from ...net.errors import SourceError
from ..priority_lock import actor_request
from .models import ActorMetadata

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ...config import SiteConfig
    from ...enums import SiteName
    from ..base import CrawlerProfile
    from ..http import HttpClient


searched_urls: ContextVar[list[str] | None] = ContextVar("actor_searched_urls", default=None)
"""(fork, Q230) 演员刮削设一个空列表; 爬虫搜索阶段拿到详情页网址就追加进去. 取回被排队上限取消 (任务上下文是拷贝, 只有共享的可变列表能带出
来) 时, 补抓任务凭它直接取详情页, 不再重新搜索 (``handlers/actor_defer.py``)."""


class ActorFetcher(Protocol):
    async def fetch(self, name: str) -> ActorMetadata | None: ...


class ActorCrawler(ABC):
    """默认 ``_search`` → ``_scrape``. 纯头像来源可 override ``fetch()`` 直接查索引."""

    needs_romaji_name: ClassVar[bool] = False  # (fork) javdatabase
    """True: 站点只认罗马字名, 演员刮削处理给它的查找名之后追加本地 r18dev 库里查得到的罗马字读音 (其它来源不受影响)."""

    fill_only: ClassVar[bool] = False  # (fork) javdatabase / avwiki_perfect
    """True: 只填空来源. 库里某字段已有值时 (不论来源) 它既不覆盖也不参与覆盖, 库里为空才贡献; 见 ``aggregate/actor_fill_only.py``."""

    accepts_known_url: ClassVar[bool] = False  # (fork) minnano
    """True: 库里已记有这位演员在本站的详情页网址时, 演员刮削用 ``fetch_known(url)`` 直接取页, 跳过搜索 (取到的名字与查找名对不上再退回搜索)."""

    @classmethod
    @abstractmethod
    def profile(cls) -> CrawlerProfile: ...

    def __init__(self, client: HttpClient, config: SiteConfig | None = None):
        self._profile = self.profile()
        self.name: SiteName | str = self._profile.name
        self.client = client
        self.config = config
        self.base_url = self._profile.base_url
        self.cookies = dict(self._profile.cookies)
        self.headers = dict(self._profile.headers)
        self._resolve_config()

    def _resolve_config(self) -> None:
        if self.config is None:
            return
        if self.config.base_url:
            self.base_url = self.config.base_url.rstrip("/")
        for k, v in live_cookies(self.config.cookie, self.config.cookie_expires, time.time()).items():
            self.cookies[k] = v

    @property
    def logger(self) -> structlog.stdlib.BoundLogger:
        try:
            return self._logger
        except AttributeError:
            self._logger = structlog.get_logger(f"amane.crawlers.actor.{self.name}")
            return self._logger

    def not_configured_reason(self) -> str | None:
        """缺必需设置 (如 API token) 时返回原因: 调用方跳过本站、不算失败也不记警告 (Q203). 缺省 ``None`` = 可用."""
        return None

    def request_key(self, name: str) -> str:
        """这个查找名实际会发出的请求的去重键 (缺省: 名字本身); 不同名字落到同一请求时调用方只试一次."""
        return name.strip()

    async def fetch(self, name: str) -> ActorMetadata | None:
        return await self._guarded(lambda: self._fetch(name))

    async def fetch_known(
        self, url: str
    ) -> ActorMetadata | None:  # (fork) 已知详情页网址: 跳过搜索直接取页 (``accepts_known_url`` 的来源)
        return await self._guarded(lambda: self._scrape(url))

    async def _guarded(self, call: Callable[[], Awaitable[ActorMetadata | None]]) -> ActorMetadata | None:
        from ..base import guard_site_access, login_seq, note_login_failure

        client = getattr(self, "client", None)
        probe = guard_site_access(client, getattr(self, "base_url", ""))
        seq = login_seq(client)
        token = actor_request.set(True)  # (fork) 主机门里演员请求先于影片请求
        try:
            return await call()
        except SourceError as exc:
            note_login_failure(client, exc, seq)
            raise
        finally:
            actor_request.reset(token)
            if probe and client is not None:
                client.end_probe()

    async def _fetch(self, name: str) -> ActorMetadata | None:
        # 未命中返回 None. HTTP / 拦截失败冒泡 SourceError, 不允许当作 None.
        url = await self._search(name)
        if not url:
            return None
        sink = searched_urls.get()
        if sink is not None:
            sink.append(url)
        return await self._scrape(url)

    async def check_connectivity(self) -> ConnectivityOutcome:
        """连通性自检: 缺省 GET ``base_url``, 用与刮削相同的视图 (渲染来源经浏览器)."""
        return await self.client.check(self.base_url, cookies=self.cookies, headers=self.headers)

    async def _search(self, name: str) -> str | None:
        raise NotImplementedError

    async def _scrape(self, url: str) -> ActorMetadata | None:
        raise NotImplementedError
