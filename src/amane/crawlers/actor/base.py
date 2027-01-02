from __future__ import annotations

import time
from abc import ABC, abstractmethod
from contextlib import AbstractAsyncContextManager, AbstractContextManager, nullcontext
from contextvars import ContextVar
from typing import TYPE_CHECKING, ClassVar, Protocol, runtime_checkable
from urllib.parse import urljoin

import structlog
from parsel import Selector

from ...net.connectivity import ConnectivityOutcome
from ...net.cookie_import import live_cookies
from ...net.errors import SourceError
from ..priority_lock import actor_request
from .models import ActorMetadata

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from ...config import SiteConfig
    from ...enums import SiteName
    from ..base import CrawlerProfile
    from ..http import HttpClient


searched_urls: ContextVar[list[str] | None] = ContextVar("actor_searched_urls", default=None)
"""(fork, Q230) 演员刮削设一个空列表; 爬虫搜索阶段拿到详情页网址就追加进去. 取回被排队上限取消 (任务上下文是拷贝, 只有共享的可变列表能带出
来) 时, 补抓任务凭它直接取详情页, 不再重新搜索 (``handlers/actor_defer.py``)."""


film_window_start: ContextVar[str | None] = ContextVar("actor_film_window_start", default=None)
"""演员刮削设成库里这位演员最早一部影片的发行日 (``YYYY-MM-DD``): 站点作品表没列全 (分页) 时, 作品页翻到最早日期不晚于它为止,
才能判断「库里的影片都在页面窗口内」. 没设 (None) 不翻页."""

known_site_ids: ContextVar[Mapping[str, str] | None] = ContextVar("actor_known_site_ids", default=None)
"""(fork) 演员刮削设成库里已知的这位演员的站点编号 (键对齐 ``aggregate/actor_dup.py::SITE_KEYS``: ``wikidata`` 的 Q 号、``fanza`` 的女优编号、
``tmdb`` 的人物编号); 按编号查人的来源读它: ``wikidata`` 没有编号时不请求, ``tmdb`` 改按名字搜."""

MAX_EXTRA_FILM_PAGES = 3
"""为覆盖库里影片的日期最多多翻几页. 每翻一页多 1 次请求 (同一个站点主机、同样的限速), 一位演员最多多 3 次, 只发生在作品表没列全、
最早日期仍晚于库里最早影片时; 列全了、或第一页已经够早的演员一次也不多."""


def merge_film_pages(first: ActorMetadata, more: ActorMetadata) -> ActorMetadata:
    """把下一页的作品并进第一页的结果 (番号 / 标题去重保序, 最早日期取更早的, 是否列全以最后一页为准)."""
    dates = [d for d in (first.films_oldest, more.films_oldest) if d]
    return first.model_copy(
        update={
            "film_numbers": list(dict.fromkeys([*first.film_numbers, *more.film_numbers])),
            "film_titles": list(dict.fromkeys([*first.film_titles, *more.film_titles])),
            "films_oldest": min(dates) if dates else None,
            "film_entries": {**more.film_entries, **first.film_entries},  # (fork)
            "films_complete": more.films_complete,
        }
    )


class ActorFetcher(Protocol):
    async def fetch(self, name: str) -> ActorMetadata | None: ...


# (fork, Q419) 抓取器 (含测试替身) 可有可无的能力: 用 isinstance 判, 不按属性名反射.
@runtime_checkable
class ReportsNotConfigured(Protocol):
    def not_configured_reason(self) -> str | None: ...


@runtime_checkable
class FillOnlyAware(Protocol):
    fill_only: bool


@runtime_checkable
class RomajiAware(Protocol):
    needs_romaji_name: bool


@runtime_checkable
class HasBaseUrl(Protocol):
    base_url: str


@runtime_checkable
class HasClient(Protocol):
    client: object


@runtime_checkable
class HasWebClient(Protocol):
    web_client: object


@runtime_checkable
class HasExitRouter(Protocol):
    exit_router: object


class ActorCrawler(ABC):
    """默认 ``_search`` → ``_scrape``. 纯头像来源可 override ``fetch()`` 直接查索引."""

    needs_romaji_name: ClassVar[bool] = False  # (fork) javdatabase
    """True: 站点只认罗马字名, 演员刮削处理给它的查找名之后追加本地 r18dev 库里查得到的罗马字读音 (其它来源不受影响)."""

    fill_only: ClassVar[bool] = False  # (fork) javdatabase / avwiki_perfect
    """True: 只填空来源. 库里某字段已有别处来的值时它既不覆盖也不参与覆盖, 库里为空才贡献; 见 ``aggregate/actor_fill_only.py``."""

    accepts_known_url: ClassVar[bool] = False  # (fork) minnano
    """True: 库里已记有这位演员在本站的详情页网址时, 演员刮削用 ``fetch_known(url)`` 直接取页, 跳过搜索 (取到的名字与查找名对不上再退回搜索)."""

    keeps_miss_pages: ClassVar[bool] = False  # (fork) xslist
    """True: 没找到 / 出错时, ``capture_detail()`` 里截到的页面随第一层尝试记录一起存. 取到资料时的页面不受它影响."""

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
        # (fork)
        for k, v in live_cookies(self.config.cookie, self.config.cookie_expires, time.time()).items():
            self.cookies[k] = v

    @property
    def logger(self) -> structlog.stdlib.BoundLogger:
        try:
            return self._logger
        except AttributeError:
            self._logger = structlog.get_logger(f"amane.crawlers.actor.{self.name}")
            return self._logger

    async def _more_film_pages(
        self,
        first: ActorMetadata | None,
        text: str,
        page_url: str,
        *,
        next_xpath: str,
        load: Callable[[str], Awaitable[str]],
        parse: Callable[[str, str], ActorMetadata | None],
    ) -> ActorMetadata | None:
        """作品表没列全且最早日期晚于库里最早影片 (``film_window_start``) 时, 顺着「下一页」链接多翻几页 (最多 ``MAX_EXTRA_FILM_PAGES``).

        ``next_xpath`` 取下一页链接的 href; ``load(url)`` 取页面原文; ``parse(text, url)`` 解析一页. 取不到页、解析不出就停, 用已有的结果."""
        target = film_window_start.get()
        if first is None or target is None:
            return first
        merged = first
        for _ in range(MAX_EXTRA_FILM_PAGES):
            if merged.films_complete or (merged.films_oldest is not None and merged.films_oldest <= target):
                break
            href = Selector(text=text).xpath(next_xpath).get()
            if not href:
                break
            page_url = urljoin(page_url, href)
            try:
                text = await load(page_url)
            except SourceError:
                break
            more = parse(text, page_url)
            if more is None:
                break
            merged = merge_film_pages(merged, more)
        return merged

    def not_configured_reason(self) -> str | None:
        """缺必需设置 (如 API token) 时返回原因: 调用方跳过本站、不算失败也不记警告 (Q203). 缺省 ``None`` = 可用."""
        return None

    def request_key(self, name: str) -> str:
        """这个查找名实际会发出的请求的去重键 (缺省: 名字本身); 不同名字落到同一请求时调用方只试一次."""
        return name.strip()

    def visit(self) -> AbstractAsyncContextManager[None]:
        """(fork) 查询一位演员 (逐个查找名) 期间持有; 限制同时查询的演员数的来源覆盖它."""
        return nullcontext()

    async def fetch(self, name: str) -> ActorMetadata | None:
        return await self._guarded(lambda: self._fetch(name))

    async def fetch_known(
        self, url: str
    ) -> ActorMetadata | None:  # (fork) 已知详情页网址: 跳过搜索直接取页 (``accepts_known_url`` 的来源)
        return await self._guarded(lambda: self._scrape(url))

    async def _guarded(self, call: Callable[[], Awaitable[ActorMetadata | None]]) -> ActorMetadata | None:
        from ..base import with_account

        return await with_account(self, lambda: self._guarded_call(call))  # (fork) 多账号

    async def _guarded_call(self, call: Callable[[], Awaitable[ActorMetadata | None]]) -> ActorMetadata | None:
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
        with self.after_search():
            return await self._scrape(url)

    def after_search(self) -> AbstractContextManager[None]:
        """(fork, Q230) 包住「搜索命中后取详情页」这一段 (只有刚搜到时, 已知网址直接取页不算); 按账号限速的来源覆盖它."""
        return nullcontext()

    async def check_connectivity(self) -> ConnectivityOutcome:
        """连通性自检: 缺省 GET ``base_url``, 用与刮削相同的视图 (渲染来源经浏览器)."""
        return await self.client.check(self.base_url, cookies=self.cookies, headers=self.headers)

    async def _search(self, name: str) -> str | None:
        raise NotImplementedError

    async def _scrape(self, url: str) -> ActorMetadata | None:
        raise NotImplementedError
