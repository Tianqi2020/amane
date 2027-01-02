"""爬虫 HTTP 封装: HTML 按来源策略在直连与浏览器之间路由.

``get_html`` 是浏览器渲染的唯一入口: ``use_browser=auto`` 先直连, 首次命中 Cloudflare 挑战后该来源改用
浏览器并保持; ``always`` 一律渲染; ``off`` 一律直连. 判定集中在 ``RenderPolicy``, 派生视图共享已切换的
scope. 表单 POST 用 ``post_html``, 浏览器渲染只提供 GET, 因此该路径一律直连; 站点前有 Cloudflare 的表单 POST 用 ``post_form_via_solver`` (只经 solver).
``get_json`` / ``get_bytes`` / ``download`` 永远直连, 不走 HTML 拦截启发式.

``for_source`` 派生的视图带该来源的默认 cookie (``SiteConfig.cookie``): 视图上所有携带 cookie 的请求
(含浏览器渲染与连通性探测) 在调用方未给时用默认值, 给了时按键合并, 调用方的同名键优先. 爬虫实现不必逐处传参.
已过期的默认 cookie (``SiteConfig.cookie_expires``) 在每次请求发出前剔除, 不随时间推移才失效的设置重建.
详情页截取: ``capture_detail()`` 打开一个 ``PageCapture``, 期间 ``get_text / get_html / _direct_html / post_html /
get_json / post_json / _render`` 取到的文本类应答 (html / json / xml / text) 记成 ``CapturedPage``. 只记响应元信息与响应体,
不记请求头、Cookie、Set-Cookie; 二进制 (``get_bytes`` / ``download``) 不截; 单个响应体超过 ``CAPTURE_MAX_BYTES``
只留元信息并标 ``truncated``. 直连被拦截页判定为挑战而转浏览器时, 被拦的那份不留. 截取器按 ContextVar 生效, 对爬虫透明;
页面的交付: ``Crawler.fetch`` 在详情阶段 (``_scrape``) 开 ``capture_detail()``, 结束时把页面并入外层; 调用方在
``crawler.fetch`` 外面开 ``collect_details()`` 即可在 ``with`` 结束后取到该次详情阶段的全部页面 (``pages``); 搜索阶段的请求
经 ``SearchTrace`` 另收在它的 ``search`` (只留最后 ``MAX_SEARCH_PAGES`` 份), 不进 ``pages``, 由调用方决定要不要 (引擎只在没找到时记). 不挂在 crawler 实例上 (实例被并发任务共用), 也不进 ``MediaMetadata`` 的序列化字段; 没有外层收集器时丢弃.
视图同时把站点代理 (``SiteConfig.proxy``) 随渲染请求交给浏览器通道; 直连请求的代理由 ``WebClient`` 按 host 解析.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    AsyncExitStack,
    asynccontextmanager,
    contextmanager,
    nullcontext,
)
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable
from urllib.parse import urlparse

import structlog

from ..account_keys import split_account_key  # (fork) 多账号
from ..connections.log import TRIGGER_PAGE, connection_log
from ..enums import BrowserBackendName, BrowserMode
from ..net.anon_wall import SKIP_DETAILS_ALL, anon_walls
from ..net.challenge import ChallengeMemory, cookie_signature, pause_bypass
from ..net.connectivity import ConnectivityOutcome, probe_get
from ..net.cookie_import import expired_names, registered_domain
from ..net.errors import (
    BROWSER_PAUSED_DETAIL,
    FailureKind,
    FailureReason,
    RequestError,
    RequestFailure,
    SourceError,
    classify_block,
)
from ..net.exit_errors import ExitsUnavailable  # (fork)
from ..net.host_exclusive import HostExclusive
from ..net.http import render_exit  # (fork)
from ..net.proxy_pool import ExitRouter  # (fork)
from ..net.recording import bind_page_sink, exit_for, get_page_sink, reset_page_sink
from ..net.site_accounts import NO_BROWSER_DETAIL, AccountPicker  # (fork) 多账号
from ..net.site_session import (
    SessionStore,
    SiteSession,
    bound_session,
    last_send_seq,
    probe_active,
    resolve_suspend_until,
)
from .login_probe import LoginProbe, LoginState, detect_login_state, detect_suspension
from .queue_clock import queue_wait  # (fork) 任务层让位: 等名额也是排队

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Iterable, Mapping, Sequence
    from pathlib import Path

    from curl_cffi.requests import Response
    from curl_cffi.requests.session import HttpMethod

    from ..config import SiteConfig
    from ..net.browser import BrowserClient, FormPostResult
    from ..net.http import WebClient


logger = structlog.get_logger()


def _site_domains(urls: Iterable[str | None]) -> frozenset[str]:
    domains: set[str] = set()
    for url in urls:
        host = urlparse(url).hostname if url else None
        if host:
            domains.add(registered_domain(host))
    return frozenset(domains)


CAPTURE_MAX_BYTES = 5 * 1024 * 1024
"""单个响应体的截取上限; 超过只记元信息, 不存 body."""

_TEXT_MARKERS = ("html", "json", "xml", "text", "javascript")


# (fork) 通道与浏览器的可选能力 (测试替身可以没有): ``isinstance`` 判有没有, 有才调用.
@runtime_checkable
class _ClearanceBrowser(Protocol):
    def has_clearance(self, scope: str) -> bool: ...


@runtime_checkable
class _PausableBrowser(Protocol):
    def paused(self, scope: str) -> bool: ...


@runtime_checkable
class _ProxiedBrowser(Protocol):
    @property
    def has_default_proxy(self) -> bool: ...


@runtime_checkable
class _SlottedChannel(Protocol):
    def slot(self, url: str) -> AbstractAsyncContextManager[Any]: ...


@runtime_checkable
class _ExclusiveChannel(Protocol):
    host_exclusive: HostExclusive


@runtime_checkable
class _PermitChannel(Protocol):
    def paid_permit(self) -> AbstractContextManager[None]: ...


@dataclass(frozen=True)
class CapturedPage:
    """一次详情阶段文本应答的快照. 不含请求头与 Cookie."""

    method: str
    url: str
    final_url: str | None
    http_status: int | None
    content_type: str | None
    fetched_at: datetime
    rendered: bool
    truncated: bool
    body: bytes
    origin_kind: str | None = None
    """``None`` 是 HTTP 应答; 其余是不经过网络请求的原始来源: ``file`` (本机文件)、``db`` (本机镜像库行)、``reuse`` (进程内缓存 / 留存页面的复用)."""
    origin_time: datetime | None = None
    """来源自带的时间 (文件修改时间、镜像库导入时间)."""
    origin_version: str | None = None
    origin_detail: Mapping[str, Any] | None = None
    """只放白名单键 (见 ``sources.store.ORIGIN_DETAIL_KEYS``); 不放连接串、库名之类."""
    exit: str | None = None
    """(fork) 直连请求用的出口名; 浏览器渲染、复用留存页等为空."""


@dataclass
class PageCapture:
    pages: list[CapturedPage] = field(default_factory=list)

    def __call__(
        self,
        *,
        method: str,
        url: str,
        final_url: str | None,
        http_status: int | None,
        content_type: str | None,
        body: bytes,
        rendered: bool,
    ) -> None:
        if content_type and not any(marker in content_type.lower() for marker in _TEXT_MARKERS):
            return
        truncated = len(body) > CAPTURE_MAX_BYTES
        self.pages.append(
            CapturedPage(
                method=method,
                url=url,
                final_url=final_url,
                http_status=http_status,
                content_type=content_type,
                fetched_at=datetime.now(UTC),
                rendered=rendered,
                truncated=truncated,
                body=b"" if truncated else body,
                exit=None if rendered else exit_for(url),  # (fork)
            )
        )


MAX_SEARCH_PAGES = 4
"""搜索阶段留下的页面数上限 (一次 miss 最多存最后这么多份搜索页)."""


@dataclass
class SearchTrace(PageCapture):
    """搜索阶段 (``capture_detail()`` 之外) 的页面. 只在这次取回没找到时由引擎并进第一层 ``fetch_attempts``, 命中时丢弃."""

    def __call__(self, **kwargs: Any) -> None:
        super().__call__(**kwargs)
        del self.pages[:-MAX_SEARCH_PAGES]  # 留最后几份: 搜索串往往逐个试, 最后一次最能说明为什么没找到


@dataclass
class DetailCollector(PageCapture):
    """``collect_details()`` 的收集器: ``pages`` 是详情阶段的页面, ``search`` 是搜索阶段的页面."""

    search: SearchTrace = field(default_factory=SearchTrace)
    notes: list[str] = field(default_factory=list)
    """(fork) 来源对这次取回的备注, 没拿到快照时记到第一层 ``fetch_attempts.note``."""
    probe_errors: list[tuple[int | None, str]] = field(default_factory=list)
    """(fork) 直接开详情页时请求没成的 ``(状态码, 失败原因)``, 不含 404: 有它时这次取回不能记成「没有这部片」."""


_capture_ctx: ContextVar[PageCapture | None] = ContextVar("page_capture", default=None)


def current_capture() -> PageCapture | None:
    return _capture_ctx.get()


def page_rewinder() -> Callable[[], None]:
    """(fork) 记下收集器现在有哪些页面; 调用返回的函数就丢掉之后收集的 (多账号站换账号重来: 前一次撞到的停用页不是这部片的原文)."""
    capture = _capture_ctx.get()
    if capture is None:
        return lambda: None
    pages, search = list(capture.pages), capture.search if isinstance(capture, DetailCollector) else None
    searched = list(search.pages) if search is not None else []

    def rewind() -> None:
        capture.pages[:] = pages
        if search is not None:
            search.pages[:] = searched

    return rewind


@contextmanager
def capture_detail() -> Generator[PageCapture]:
    """打开详情页截取. 嵌套时内层结束把页面并入外层 (外层是调用方的收集器)."""
    parent = _capture_ctx.get()
    capture = PageCapture()
    token = _capture_ctx.set(capture)
    sink_token = bind_page_sink(capture)
    try:
        yield capture
    finally:
        reset_page_sink(sink_token)
        _capture_ctx.reset(token)
        if parent is not None:
            parent.pages.extend(capture.pages)


def record_source_page(
    *,
    method: str,
    url: str,
    body: bytes,
    content_type: str | None,
    origin_kind: str,
    origin_time: datetime | None = None,
    origin_version: str | None = None,
    origin_detail: Mapping[str, Any] | None = None,
    fetched_at: datetime | None = None,
    final_url: str | None = None,
    http_status: int | None = None,
) -> CapturedPage | None:
    """把一份不是 HTTP 应答的原始来源 (本机文件、镜像库行、进程缓存里的页面) 记进当前详情阶段的截取器 (没有就什么都不做, 返回 ``None``).

    超过 ``CAPTURE_MAX_BYTES`` 同样只记元信息并标 ``truncated``. 网址原样记 (不当网络地址打码).
    """
    sink = _detail_sink()
    if sink is None:
        return None
    truncated = len(body) > CAPTURE_MAX_BYTES
    page = CapturedPage(
        method=method,
        url=url,
        final_url=final_url,
        http_status=http_status,
        content_type=content_type,
        fetched_at=fetched_at or datetime.now(UTC),
        rendered=False,
        truncated=truncated,
        body=b"" if truncated else body,
        origin_kind=origin_kind,
        origin_time=origin_time,
        origin_version=origin_version,
        origin_detail=origin_detail,
    )
    sink.pages.append(page)
    return page


def replay_captured(pages: Iterable[CapturedPage], *, reused: str) -> list[CapturedPage]:
    """进程缓存 / 留存页命中时没有发请求: 把当初截到的页面原样放回当前截取 (``origin_kind="reuse"``, ``fetched_at`` 保留原时刻,
    ``origin_detail={"reused": <来源>}``), 这份快照才有页面作依据. 返回放回去的页面 (没有截取器时为空). 被截断的页没有正文, 不重放."""
    out: list[CapturedPage] = []
    for page in pages:
        if page.truncated:
            continue
        replayed = record_source_page(
            method=page.method,
            url=page.url,
            body=page.body,
            content_type=page.content_type,
            origin_kind="reuse",
            origin_detail={"reused": reused},
            fetched_at=page.fetched_at,
            final_url=page.final_url,
            http_status=page.http_status,
        )
        if replayed is not None:
            out.append(replayed)
    return out


def record_direct_page(url: str, note: str, error: Exception | None = None) -> None:
    """(fork) 不经检索、按编号直接开详情页的结果记进调用方的收集器 (没有就什么都不做): ``note`` 记到尝试上. 请求失败的应答不经过
    page sink, 这里补一条没有正文的页面记录 (网址、状态码); 没发出请求的 (熔断 / 停用 / 预算) 不记."""
    capture = _capture_ctx.get()
    if not isinstance(capture, DetailCollector):
        return
    if error is None:
        capture.notes.append(note)
        return
    status: int | None = None
    reason = type(error).__name__
    if isinstance(error, SourceError):
        if error.detail in SKIP_DETAILS_ALL:
            return
        status = error.http_status
        reason = str(error.reason)
    if status != 404 and reason != FailureReason.NOT_FOUND:
        capture.probe_errors.append((status, reason if status is None else str(FailureReason.HTTP_ERROR)))
    capture.notes.append(f"{note}: {f'HTTP {status}' if status is not None else type(error).__name__}")
    if all(page.url != url for page in capture.pages):
        capture.pages.append(
            CapturedPage(
                method="GET",
                url=url,
                final_url=None,
                http_status=status,
                content_type=None,
                fetched_at=datetime.now(UTC),
                rendered=False,
                truncated=False,
                body=b"",
                exit=exit_for(url),
            )
        )


def keep_search_pages() -> None:
    """(fork) 检索页并进详情页 (排在前面): 命中时检索页本来会丢掉, 检索没结果、按编号直接开页取到的要留着看得出来历."""
    capture = _capture_ctx.get()
    if isinstance(capture, DetailCollector):
        capture.pages[:0] = capture.search.pages
        capture.search.pages.clear()


def discard_captured(pages: Iterable[CapturedPage]) -> None:
    """把这些页面从外层收集器里撤掉: 详情阶段内试探过、最后被否决的页面 (比如同一站里品番对不上的候选页) 不算这部片的原文."""
    outer = _capture_ctx.get()
    if outer is not None:
        gone = {id(page) for page in pages}
        outer.pages[:] = [page for page in outer.pages if id(page) not in gone]


@contextmanager
def collect_details() -> Generator[DetailCollector]:
    """调用方的收集器: 自己不记录, 只接收内层 ``capture_detail()`` 结束时并入的页面.

    它同时把 ``search`` (``SearchTrace``) 绑成默认 sink: ``capture_detail()`` 之外 (搜索阶段) 的请求记在 ``search.pages``,
    不进 ``pages``; 没找到时调用方把它们一并记下, 事后能分清是「下架」还是「搜索串错了」.
    """
    collector = DetailCollector()
    token = _capture_ctx.set(collector)
    sink_token = bind_page_sink(collector.search)
    try:
        yield collector
    finally:
        reset_page_sink(sink_token)
        _capture_ctx.reset(token)


def _detail_sink() -> PageCapture | None:
    """当前截取器: ``capture_detail()`` 绑定的 page sink (详情阶段), 或 ``collect_details()`` 绑定的 ``SearchTrace`` (搜索阶段, 记在
    收集器的 ``search``, 不进 ``pages``). ``collect_details()`` 的外层收集器本身在 ``_capture_ctx`` 里但不是 sink, 它的 ``pages``
    只接收内层 ``capture_detail()`` 并入的详情页."""
    sink = get_page_sink()
    return sink if isinstance(sink, PageCapture) else None


def _captured_count() -> int:
    capture = _detail_sink()
    return len(capture.pages) if capture is not None else 0


def captured_mark() -> int:
    """(fork) 当前截取器里已有几页; 配合 ``drop_captured_since``."""
    return _captured_count()


def drop_captured_since(mark: int) -> None:
    """(fork) 来源从正文认出拦截页时, 撤掉 ``mark`` 之后记下的页面."""
    _drop_captured_since(mark)


def _drop_captured_since(mark: int) -> None:
    """丢掉 ``mark`` 之后记下的页面 (被判为拦截页、随后改走浏览器或报错的那份)."""
    capture = _detail_sink()
    if capture is not None:
        del capture.pages[mark:]


def capture_response(
    *,
    method: str,
    url: str,
    http_status: int | None,
    content_type: str | None,
    body: bytes,
    final_url: str | None = None,
    rendered: bool = False,
) -> None:
    """详情页应答的显式截取: 爬虫在详情阶段绕开 ``get_text / get_html / get_json`` (用 ``client.request`` 或 ``get_bytes``) 取页面时,
    自己把这份应答交给当前详情阶段的截取器 (没有就什么都不做). 只收文本类, 与其它入口同一套规则 (5 MB 上限、不记头与 Cookie)."""
    sink = _detail_sink()
    if sink is not None:
        sink(
            method=method,
            url=url,
            final_url=final_url,
            http_status=http_status,
            content_type=content_type,
            body=body,
            rendered=rendered,
        )


_age_check: ContextVar[bool] = ContextVar("amane_html_age_check", default=True)
"""(fork) 当前 ``get_html`` 要不要按年龄确认字样判拦截."""


def _page_block(text: str) -> FailureReason | None:
    """(fork) ``get_html`` 路径取回页面的拦截判定."""
    reason = classify_block(text)
    if reason is FailureReason.AGE_VERIFICATION and not _age_check.get():
        return None
    return reason


# 渲染路径收尾前的网络静默上限: 挑战页与长轮询页面永远不会 idle, 到点就按当前正文继续.
_NETWORK_IDLE_TIMEOUT_MS = 3000.0


@dataclass
class RenderPolicy:
    # (fork)
    """按来源的浏览器策略; 派生视图共享同一份 ``memory`` (已确认被质询挡住的来源, 带过期与 cookie 签名)."""

    mode: BrowserMode
    memory: ChallengeMemory  # (fork)
    available: Callable[[], bool]

    def should_render(self, scope: str, signature: str = "", *, preset: bool = False) -> bool:  # (fork)
        """``preset``: 视图自己的「已知必须过盾」, 不进共享记忆."""
        if self.mode is BrowserMode.ALWAYS:
            return True
        return self.mode is BrowserMode.AUTO and (preset or self.memory.active(scope, signature))  # (fork)

    def can_escalate(self) -> bool:  # (fork)
        """直连遇质询时调用方是否能转浏览器: 只有 auto 且有可用后端才能, 此时直连层可以对质询快速失败."""
        return self.mode is BrowserMode.AUTO and self.available()

    def escalate(self, scope: str, reason: FailureReason | None, signature: str = "") -> bool:
        """直连结果命中 Cloudflare 挑战且策略允许时, 记下该 scope (与当前 cookie 签名) 并返回 True."""
        if reason is not FailureReason.CLOUDFLARE_CHALLENGE or not self.can_escalate():
            return False
        self.memory.add(scope, signature)  # (fork)
        return True


class HttpClient:
    """构造函数注入 WebClient / BrowserClient. 按来源策略由 ``for_source`` 派生."""

    def __init__(
        self,
        web: WebClient,
        browser: BrowserClient | None = None,
        *,
        source: str | None = None,
        browser_mode: BrowserMode = BrowserMode.AUTO,
        browser_backend: Sequence[BrowserBackendName] | None = None,  # (fork)
        browser_timeout: float = 30000.0,
        browser_required: ChallengeMemory | None = None,  # (fork)
        needs_browser: bool = False,
        solver_only: bool = False,
        default_cookies: Mapping[str, str] | None = None,
        default_cookie_expires: Mapping[str, float] | None = None,
        browser_proxy: str | None = None,
        cookie_domains: frozenset[str] = frozenset(),
        login_probe: LoginProbe | None = None,
        sessions: SessionStore | None = None,
        session: SiteSession | None = None,
    ):
        self._web = web
        self._sessions = sessions  # (fork)
        # 当前有效的 cookie 与登录熔断状态: 配了会话仓库的站点与仓库共享 (服务器下发的新值回写在这里), 否则只是构造时的一份快照.
        self._own_session = session or SiteSession(source or "", default_cookies, default_cookie_expires)
        if login_probe is not None and login_probe.login_cookie_names:
            self._own_session.login_names = frozenset(login_probe.login_cookie_names)
        self._warned_expired: set[tuple[str, str]] = set()
        self._login_probe = login_probe
        self._warned_logged_out: set[str] = set()
        self._cookie_domains = cookie_domains
        self._browser_proxy = browser_proxy
        self._browser = browser
        self._source = source
        self._browser_backend = tuple(browser_backend) if browser_backend else None  # (fork)
        self._browser_timeout = browser_timeout
        self._own_policy = RenderPolicy(  # (fork)
            mode=browser_mode,
            memory=browser_required if browser_required is not None else ChallengeMemory(),  # (fork)
            available=lambda: browser is not None and browser.has_usable_backend(browser_backend),
        )
        self._needs_browser = needs_browser
        self._solver_only = solver_only  # (fork) 见 ``CrawlerProfile.solver_only``

    @property
    def _session(self) -> SiteSession:
        """当前有效的会话: 这次刮削绑定了本站的另一个账号 (``net/site_accounts.py``) 时是它的会话, 否则是主账号的. (fork)"""
        bound = bound_session.get()
        if bound is not None and self._sessions is not None and split_account_key(bound)[0] == self._source:
            found = self._sessions.bound(bound)
            if found is not None:
                return found
        return self._own_session

    @property
    def _policy(self) -> RenderPolicy:
        """(fork) 绑定了另一个账号时不用浏览器: 浏览器走站点 (主账号) 的代理, 会把这个账号的登录态从别的 IP 发出去."""
        if self._session is self._own_session:
            return self._own_policy
        return replace(self._own_policy, mode=BrowserMode.OFF)

    def account_picker(self) -> AccountPicker | None:
        """(fork) 本站配了其他账号时, 刮削入口用它选账号 (``crawlers/base.py``); 否则 ``None``."""
        router = self._web.exit_router
        if self._sessions is None or self._source is None or not isinstance(router, ExitRouter):
            return None
        if self._source not in router.account_hosts:
            return None
        return AccountPicker(self._source, self._sessions, router)

    @property
    def _default_cookies(self) -> dict[str, str]:
        return self._session.values

    @property
    def _cookie_expires(self) -> dict[str, float]:
        return self._session.expires

    @property
    def source_name(self) -> str | None:
        """这个视图所属的来源名 (``for_source`` 派生时给的); 通用视图为 ``None``."""
        return self._source

    def is_anonymous(self) -> bool:
        """该来源没配登录 Cookie (不受登录熔断管): 撞登录墙按匿名登录墙处理 (见 ``net.anon_wall``)."""
        return not self._session.login_eligible()

    def login_circuit_open(self) -> bool:
        """配了 cookie 的来源已判定登录失效: 刮削应直接跳过, 不再发请求 (见 ``net.site_session``)."""
        return self._session.circuit_open()

    def access_gate(self) -> tuple[str | None, bool]:
        """发请求前的总闸 (账号停用 / 登录熔断 / 请求预算): ``(跳过原因的 detail, 是否是到期后的探测)``, 见 ``SiteSession.gate``."""
        if self._sessions is not None and self._source is not None:
            detail, probe = self._sessions.gate(self._session.site)
        else:
            detail, probe = self._session.gate(time.time())
        if probe:
            probe_active.set(True)  # 这个请求 (及它所在任务里的后续请求) 是到期后的探测: 只有它能解除停用
        return detail, probe

    def end_probe(self) -> None:
        probe_active.set(False)
        if self._source is not None:
            anon_walls().end_probe(
                self._source
            )  # 匿名登录墙的探测位: 没给出搜索页结论 (详情页 / 超时 / 5xx) 也要还, 否则整站冻结到重启
        if self._sessions is not None and self._source is not None:
            self._sessions.end_probe(self._session.site)
        else:
            self._session.end_probe()

    def _check_suspension(self, url: str, html: str) -> None:
        """页面是账号停用说明页: 立即熔断到页面写的恢复时间并抛 ``ACCOUNT_SUSPENDED`` (先于登录页判定, 停用页可能也带登录入口);
        是正常页面时, 只有「到期后放行的那个探测请求」才能解除停用 (到期前来一张正常页面、别的请求取回的正常页面都不解除)."""
        probe = self._login_probe
        if probe is None or not probe.suspended_markers or not self._covers(url):
            return
        found = detect_suspension(html, probe)
        if found is None:
            if self._sessions is not None and self._source is not None:
                self._sessions.confirm_probe(self._session.site)
            else:
                self._session.confirm_probe(time.time(), probe=probe_active.get())
            return
        if self._sessions is not None and self._source is not None:
            self._sessions.suspend(self._session.site, found.until)
        else:
            now = time.time()
            self._session.suspend(resolve_suspend_until(found.until, now), now)
        raise SourceError(FailureReason.ACCOUNT_SUSPENDED, url=url, detail="suspended")

    def trip_login_circuit(self, detail: str | None = None, *, strong: bool = True, seq: int | None = None) -> None:
        """判定登录失效: 进入熔断并通知界面; 没配登录 cookie 的来源不受影响. 弱信号的规则见 ``SiteSession.trip_login``."""
        if self._sessions is not None and self._source is not None:
            self._sessions.trip_login(self._session.site, detail, strong=strong, seq=seq)
        else:
            self._session.trip_login(detail, strong=strong, seq=seq)

    def note_logged_in(self, seq: int | None = None) -> None:
        """页面显示已登录 (本进程里确认过 cookie 有效)."""
        if self._sessions is not None and self._source is not None:
            self._sessions.note_logged_in(self._session.site, seq)
        else:
            self._session.note_logged_in(seq)

    @property
    def web_client(self) -> WebClient:
        """Shared low-level client exposed to trusted source plugins."""
        return self._web

    def for_source(
        self,
        source: str,
        config: SiteConfig | None,
        urls: Iterable[str] = (),
        login_probe: LoginProbe | None = None,
        *,
        needs_browser: bool = False,
        solver_only: bool = False,
    ) -> HttpClient:
        """派生绑定来源的视图; 无来源配置时返回原对象.

        ``urls`` 是来源自身的入口地址 (profile), 与配置的 ``base_url`` 一起决定站点域名, 见 ``_merge_cookies``.
        ``needs_browser`` 是 profile 声明的「已知必须过盾」: ``auto`` 下该视图直接走浏览器, 省掉每次先直连被拦的往返.
        这只是视图自己的标志, 不写进共享记忆; 来源配了有效 cf_clearance 时不预切换 (直连可能放行), 命中质询才切换.
        (fork) ``solver_only`` (``CrawlerProfile.solver_only``): 视图取 HTML 只经过盾服务; 没有来源配置也照样锁住 (按默认站点配置派生).
        """
        if config is None:
            if not solver_only:  # (fork)
                return self
            from ..config import SiteConfig  # noqa: PLC0415  # 成环: config 依赖回本模块

            config = SiteConfig()
        return HttpClient(
            self._web,
            self._browser,
            source=source,
            browser_mode=config.use_browser,
            browser_backend=config.browser_backend,
            browser_timeout=self._browser_timeout,
            browser_required=self._own_policy.memory,  # (fork)
            needs_browser=needs_browser,
            solver_only=solver_only,
            default_cookies=config.cookie,
            default_cookie_expires=config.cookie_expires,
            browser_proxy=config.proxy,
            cookie_domains=_site_domains([*urls, config.base_url]),
            login_probe=login_probe,
            sessions=self._sessions,
            session=self._sessions.get(source) if self._sessions is not None else None,
        )

    def _valid_default_cookies(self) -> dict[str, str]:
        gone = expired_names(self._cookie_expires, time.time())
        return {k: v for k, v in self._default_cookies.items() if k not in gone}

    def _signature(self) -> str:
        """当前视图有效默认 cookie 的签名: 质询记忆只在 cookie 不变时有效."""
        return cookie_signature(self._valid_default_cookies())

    def _preset(self) -> bool:
        """profile 声明已知被挡, 且没有有效 cf_clearance 可能让直连放行: 一开始就走浏览器."""
        return (
            self._needs_browser
            and self._policy.mode is BrowserMode.AUTO
            and "cf_clearance" not in self._valid_default_cookies()
            and self._policy.available()
        )

    def _should_render(self, scope: str) -> bool:
        return self._policy.should_render(scope, self._signature(), preset=self._preset())

    def renders(self, url: str) -> bool:
        """(fork) ``get_html(url)`` 现在会不会直接经浏览器后端取 (不先直连)."""
        return self._should_render(self._scope(url))

    def _merge_cookies(self, url: str, cookies: Mapping[str, str] | None) -> dict[str, str] | None:
        """默认 cookie 与调用方 cookie 按键合并 (调用方优先); 两者都空时返回 ``None``.

        默认 cookie 只发给站点域名 (入口地址与 ``base_url`` 的注册域) 及其子域; 其它主机 (图片 CDN、第三方)
        不附加. 没有任何站点域名可依时不限制. 调用方显式传入的 cookie 在站外照发, 但爬虫普遍传 ``cookies=self.cookies``
        (已含配置的值): 站外 URL 上与默认 cookie 同名且同值的项一并剔除, 配置的值不外泄.
        (fork) 绑定了另一个账号时, 爬虫副本里主账号的值先去掉 (``_drop_primary_copies``), 不让主账号的登录态混进这个账号的请求.
        """
        cookies = self._drop_primary_copies(cookies)
        if not self._default_cookies:
            stale = self._session.stale
            kept = {k: v for k, v in (cookies or {}).items() if v not in stale.get(k, ())}
            return kept or None
        if not self._covers(url):
            outside = {k: v for k, v in (cookies or {}).items() if self._default_cookies.get(k) != v}
            return outside or None
        now = time.time()
        gone = expired_names(self._cookie_expires, now)
        if gone:
            self._warn_expired(gone)
        defaults = {k: v for k, v in self._default_cookies.items() if k not in gone}
        # 来源实例构造时的 cookie 副本 (``Crawler.cookies``) 也会带上已过期的同值项, 一并去掉.
        given = {k: v for k, v in (cookies or {}).items() if not (k in gone and v == self._default_cookies.get(k))}
        # 同样, 构造时拷贝的旧值 (已被服务器下发的新值取代) 不能盖过当前值; 已被服务器删除的名字一并丢弃.
        stale = self._session.stale
        given = {k: v for k, v in given.items() if v not in stale.get(k, ())}
        return {**defaults, **given} or None

    def _drop_primary_copies(self, cookies: Mapping[str, str] | None) -> Mapping[str, str] | None:
        """(fork) 多账号: 这次刮削绑定的不是主账号时, 去掉调用方 cookie 里等于主账号当前值或旧值的项 (``Crawler.cookies`` 是构造时从主账号设置拷的).
        不分名字一律去掉: 登录态不只在声明的登录 cookie 里 (如 javdb 的 ``_jdb_session``), 留下任何一项都可能把这个账号的请求变成主账号的.
        这个账号自己的值由会话补上 (``_default_cookies``)."""
        session, own = self._session, self._own_session
        if session is own or not cookies:
            return cookies
        return {k: v for k, v in cookies.items() if not (v == own.values.get(k) or v in own.stale.get(k, ()))}

    def _cookie_source(self, url: str, cookies: Mapping[str, str] | None) -> Callable[[], dict[str, str] | None]:
        """直连请求的 cookie: 占到并发名额、真正发出前才合并, 取当时的会话值 (排队期间服务器可能又下发了新值)."""
        return lambda: self._merge_cookies(url, cookies)

    def cookie_names(self, url: str, cookies: Mapping[str, str] | None = None) -> list[str]:
        """请求 ``url`` 时实际会带上的 cookie 名 (已剔除过期项, 只有名字)."""
        return sorted(self._merge_cookies(url, cookies) or {})

    def _note_login_state(self, url: str, html: str, seq: int | None = None) -> None:
        """配了 cookie 的来源: 页面显示已登录就记下; 只见未登录标记时警告一次, 并按弱信号计入熔断 (见 ``SiteSession.trip_login``)."""
        probe = self._login_probe
        if probe is None or not self._default_cookies or not self._covers(url):
            return
        state, marker = detect_login_state(html, probe)
        if self._source is not None and state is not LoginState.UNKNOWN:
            connection_log().observe(
                self._session.site, TRIGGER_PAGE, str(state), marker
            )  # 状态页: 刮削取到的页面里认出的登录标记
        if state is LoginState.LOGGED_IN:
            self.note_logged_in(seq)
            return
        if state is LoginState.LOGGED_OUT:
            self.trip_login_circuit(f"logged_out:{marker}", strong=False, seq=seq)
            account = self._session.site
            if account in self._warned_logged_out:
                return
            self._warned_logged_out.add(account)
            logger.warning(
                "site cookie configured but page looks logged out",
                source=account,
                marker=marker,
                cookie_names=sorted(self._default_cookies),
            )

    def _warn_expired(self, names: frozenset[str]) -> None:
        """每个来源每个 cookie 只警告一次, 日志只含名字."""
        account = self._session.site
        fresh = {name for name in names if (account, name) not in self._warned_expired}
        if fresh:
            self._warned_expired |= {(account, name) for name in fresh}
            logger.warning("site cookie expired, not sent", source=account or None, cookie_names=sorted(fresh))

    def _covers(self, url: str) -> bool:
        if not self._cookie_domains:
            return True
        host = (urlparse(url).hostname or "").lower()
        return any(host == domain or host.endswith("." + domain) for domain in self._cookie_domains)

    def _reject_solver_only(self, url: str) -> None:
        """(fork) ``solver_only`` 来源只能经走 solver 的入口 (``get_html`` 等) 取页: 会直接发请求的公开方法在开头拒绝."""
        if self._solver_only:
            raise SourceError(FailureReason.CRAWLER_UNAVAILABLE, url=url, detail="solver only")

    async def request(
        self,
        method: HttpMethod,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        allow_redirects: bool = True,
        max_attempts: int | None = None,
        rotate_on_block: bool = True,  # (fork)
        ok_statuses: frozenset[int] | None = None,  # (fork) surugaya: 页面正常但状态码是 404 的站点按成功取回
    ) -> Response:
        """需要读取响应头的单次请求 (年龄确认、ETag 探测); 默认 cookie 与其它入口一致."""
        self._reject_solver_only(url)
        return await self._web.request(
            method,
            url,
            headers=headers,
            cookies=self._cookie_source(url, cookies),
            allow_redirects=allow_redirects,
            max_attempts=max_attempts,
            rotate_on_block=rotate_on_block,  # (fork)
            ok_statuses=ok_statuses,  # (fork)
        )

    async def request_or_escalate(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        allow_redirects: bool = True,
    ) -> Response | None:
        """(fork) 要看状态码 / 重定向的单次直连 GET. ``None`` = 改用 ``get_html`` 取: 本来源已经走浏览器, 或这次应答是
        Cloudflare 质询且策略允许转 (已记下). 不允许转时质询照常按失败抛出 (不交给调用方当页面解析)."""
        scope = self._scope(url)
        if self._should_render(scope):
            return None
        self._reject_solver_only(url)
        signature = self._signature()
        try:
            resp = await self._web.request(
                "GET",
                url,
                headers=headers,
                cookies=self._cookie_source(url, cookies),
                allow_redirects=allow_redirects,
                challenge_fails_fast=self._policy.can_escalate(),
            )
        except RequestError as exc:
            if self._policy.escalate(scope, exc.reason, signature):
                return None
            raise
        if classify_block(resp.text) is FailureReason.CLOUDFLARE_CHALLENGE:
            if self._policy.escalate(scope, FailureReason.CLOUDFLARE_CHALLENGE, signature):
                return None
            raise SourceError(FailureReason.CLOUDFLARE_CHALLENGE, detail=url)
        return resp

    async def get_text(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        encoding: str = "utf-8",
    ) -> str:
        self._reject_solver_only(url)  # (fork)
        return await self._web.get_text(
            url, headers=headers, cookies=self._cookie_source(url, cookies), encoding=encoding
        )

    async def get_html(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        encoding: str = "utf-8",
        wait_for: str | None = None,
        age_check: bool = True,  # (fork)
    ) -> str:
        """取 HTML; ``wait_for`` 只在渲染路径生效 (等元素可见), 直连时忽略.

        (fork) ``age_check=False``: 不按正文里的年龄确认字样判拦截 (正常页面也写这些字的站自己认确认页), 质询 / 封禁页照判.
        """
        last_send_seq.set(None)
        token = _age_check.set(age_check)
        try:
            text = await self._get_html(url, headers=headers, cookies=cookies, encoding=encoding, wait_for=wait_for)
        finally:
            _age_check.reset(token)
        self._check_suspension(url, text)  # 先于登录判定: 停用页可能也带登录入口
        # 页面是哪个序号的请求取回来的 (渲染路径没有序号 = None): 重置 / 解除之前发出的请求, 登录判定不认.
        self._note_login_state(url, text, last_send_seq.get())
        return text

    async def _get_html(
        self,
        url: str,
        *,
        headers: dict[str, str] | None,
        cookies: dict[str, str] | None,
        encoding: str,
        wait_for: str | None,
    ) -> str:
        if self._solver_only:  # (fork) 不直连, 不看质询记忆与 cookie
            return await self._render(url, headers=headers, cookies=cookies, wait_for=wait_for)
        scope = self._scope(url)
        signature = self._signature()  # (fork)
        if self._policy.mode is BrowserMode.ALWAYS or self._preset():
            return await self._render(url, headers=headers, cookies=cookies, wait_for=wait_for)
        if self._policy.memory.active(scope, signature) and self._policy.mode is BrowserMode.AUTO:
            if self._reprobe_due(scope, signature):
                # 记忆过了重探间隔且 solver 没有可复用的 clearance: 放一个请求直连试探; 通了就忘掉记忆, 又被拦则照常转浏览器并刷新记忆.
                return await self._direct_html(
                    url,
                    headers=headers,
                    cookies=cookies,
                    encoding=encoding,
                    wait_for=wait_for,
                    may_escalate=True,
                    probe=True,
                )
            try:
                return await self._render(url, headers=headers, cookies=cookies, wait_for=wait_for)
            except RequestError as exc:
                if exc.detail == BROWSER_PAUSED_DETAIL:
                    # (fork, Q229) 浏览器被失败暂停 (没发请求): 记忆照留, 这次回退直连试一次 (直连也被挡就照常抛)
                    return await self._direct_html(
                        url,
                        headers=headers,
                        cookies=cookies,
                        encoding=encoding,
                        wait_for=wait_for,
                        may_escalate=False,
                        fail_fast=True,  # 记忆说这站有质询, 直连多半还是被挡: 遇到质询立刻失败, 不换指纹重试拖时间
                    )
                if exc.reason is FailureReason.CLOUDFLARE_CHALLENGE:
                    raise
                # 后端不可用 / 取页失败 (不是质询没过): 忘掉记忆, 直连试一次, 此次不再转浏览器.
                logger.warning("browser fetch failed, falling back to direct", source=scope, error=exc.message)
                self._policy.memory.discard(scope)
                return await self._direct_html(
                    url, headers=headers, cookies=cookies, encoding=encoding, wait_for=wait_for, may_escalate=False
                )
        return await self._direct_html(
            url, headers=headers, cookies=cookies, encoding=encoding, wait_for=wait_for, may_escalate=True
        )

    def _reprobe_due(self, scope: str, signature: str) -> bool:
        if not self._policy.memory.probe_pending(scope, signature):
            return False
        if isinstance(self._browser, _ClearanceBrowser) and self._browser.has_clearance(scope) is True:
            return False
        return self._policy.memory.probe_due(scope, signature)

    async def _direct_html(
        self,
        url: str,
        *,
        headers: dict[str, str] | None,
        cookies: dict[str, str] | None,
        encoding: str,
        wait_for: str | None,
        may_escalate: bool,
        probe: bool = False,
        fail_fast: bool = False,
    ) -> str:
        scope = self._scope(url)
        signature = self._signature()
        # 只有调用方真能转浏览器时, 直连层才对质询快速失败 (否则换指纹 / 重试照旧); (fork, Q229) ``fail_fast`` 强制快速失败 (浏览器暂停期间的回退直连).
        fast = fail_fast or (may_escalate and self._policy.can_escalate())
        mark = _captured_count()
        try:
            text = await self._web.get_text(
                url,
                headers=headers,
                cookies=self._cookie_source(url, cookies),
                encoding=encoding,
                challenge_fails_fast=fast,
            )
        except RequestError as exc:
            # Cloudflare 挑战页常以 403 返回, 直连层把它当 HTTP 失败抛出; 正文判定已写进 ``reason``.
            if may_escalate and self._policy.escalate(scope, exc.reason, signature):
                return await self._render(url, headers=headers, cookies=cookies, wait_for=wait_for)
            if probe and exc.http_status == 404:
                self._policy.memory.discard(scope)  # 404 是站点的正常应答, 不是质询: 直连已通
            raise
        reason = _page_block(text)
        if reason is not None:
            _drop_captured_since(mark)
        if reason is None:
            if probe:  # (fork)
                self._policy.memory.discard(scope)
                logger.info("challenge memory cleared by direct probe", scope=scope)
            if wait_for is not None:
                logger.debug("wait_for ignored on direct response", url=url, selector=wait_for)
            return text
        if may_escalate and self._policy.escalate(scope, reason, signature):  # (fork)
            return await self._render(url, headers=headers, cookies=cookies, wait_for=wait_for)
        raise SourceError(reason, detail=url)

    async def post_html(
        self,
        url: str,
        *,
        data: Any,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        encoding: str = "utf-8",
    ) -> str:
        """表单 POST 取 HTML. 浏览器渲染只提供 GET, 该路径一律直连, 拦截判定与 ``get_html`` 相同."""
        self._reject_solver_only(url)  # (fork)
        mark = _captured_count()
        text = await self._web.post_text(
            url, data=data, headers=headers, cookies=self._cookie_source(url, cookies), encoding=encoding
        )
        reason = classify_block(text)
        if reason is not None:
            _drop_captured_since(mark)  # (fork)
            raise SourceError(reason, detail=url)
        return text

    async def post_form_via_solver(
        self,
        url: str,
        *,
        data: Mapping[str, str],
        cookies: Mapping[str, str] | None = None,
        timeout: float | None = None,
        confirm: Callable[[], Awaitable[bool]] | None = None,  # (fork)
    ) -> FormPostResult:
        """表单 POST 经 solver 发出 (站点前有 Cloudflare, 直连 POST 会 403; ``post_html`` 只管直连).

        与渲染同一套名额与限速: 占本站并发名额、取限速许可 (同时计入请求预算, 预算用完或站点被停用时抛 ``SourceError``
        ``RATE_LIMITED`` / ``ACCOUNT_SUSPENDED``, 不发请求). 没配浏览器通道 / solver 抛 ``SourceError(CRAWLER_UNAVAILABLE)``.
        返回的是站点自己的状态与正文, 业务判定 (4xx / 登录页) 由调用方做.
        ``confirm``: 名额、限速、过盾都等完、真正发出前调用; 返回假就不发, 抛 ``SendWithdrawn``.
        """
        if self._browser is None:
            raise SourceError(
                FailureReason.CRAWLER_UNAVAILABLE, url=url, detail="browser backend disabled: form POST needs a solver"
            )
        self._reject_halted(url)  # (fork) 与渲染 GET 同一口径
        async with self._render_slot(url):
            with self._render_exit(url):  # (fork, Q485)
                await self._web.acquire(url)
                with self._paid():
                    result = await self._browser.post_form(
                        url,
                        data=data,
                        cookies=self._merge_cookies(url, cookies),
                        timeout=timeout,
                        proxy=self._render_proxy(url),
                        scope=self._scope(
                            url
                        ),  # (fork) JavLibrary 状态同步: 带 cookie 的直连 POST 按站点范围复用 clearance
                        confirm=confirm,  # (fork)
                    )
        # 空正文不判 (写接口成功时可能就是空应答); 有正文先过一遍拦截页判定 (挑战页 / 封禁 / 登录页等).
        reason = classify_block(result.body) if result.body else None
        if reason is not None:
            raise SourceError(reason, detail=url)
        return result

    async def get_json(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        fail_fast_statuses: frozenset[int] | None = None,  # (fork)
    ) -> Any:
        self._reject_solver_only(url)  # (fork)
        if fail_fast_statuses is None:
            return await self._web.get_json(url, headers=headers, cookies=self._cookie_source(url, cookies))
        return await self._web.get_json(
            url, headers=headers, cookies=self._cookie_source(url, cookies), fail_fast_statuses=fail_fast_statuses
        )

    async def get_bytes(  # (fork)
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        fail_fast_statuses: frozenset[int] | None = None,
    ) -> bytes:
        self._reject_solver_only(url)
        if fail_fast_statuses is None:
            return await self._web.get_bytes(url, headers=headers, cookies=self._cookie_source(url, cookies))
        return await self._web.get_bytes(
            url, headers=headers, cookies=self._cookie_source(url, cookies), fail_fast_statuses=fail_fast_statuses
        )

    async def post_json(
        self,
        url: str,
        *,
        json: Any,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,  # (fork)
    ) -> Any:
        self._reject_solver_only(url)  # (fork)
        return await self._web.post_json(url, json=json, headers=headers, cookies=self._cookie_source(url, cookies))

    async def _render(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        wait_for: str | None = None,
        timeout: float | None = None,
        network_idle: bool = True,
    ) -> str:
        # 未配置后端或获取失败抛 RequestError; 拦截页抛 SourceError.
        if self._solver_only and self._own_policy.mode is BrowserMode.OFF:  # (fork) 关了浏览器: 不改走直连
            raise SourceError(FailureReason.CRAWLER_UNAVAILABLE, url=url, detail="solver only: use_browser is off")
        if self._browser is None:
            raise RequestError(url, RequestFailure(kind=FailureKind.UNEXPECTED, message="browser backend disabled"))
        if self._solver_only and not self._browser.solver_configured:  # (fork) 没配 solver: 不发请求
            raise SourceError(
                FailureReason.CRAWLER_UNAVAILABLE,
                url=url,
                detail="solver not configured (network.browser.solver_url)",
            )
        # (fork, Q229) 来源被失败暂停时在占名额、排限速队之前就拒绝 (池里还会再判一次, 兜住排队期间才暂停的请求)
        if isinstance(self._browser, _PausableBrowser) and self._browser.paused(self._scope(url)) is True:
            raise RequestError(
                url,
                RequestFailure(
                    kind=FailureKind.UNEXPECTED,
                    message=BROWSER_PAUSED_DETAIL,
                    reason=FailureReason.CLOUDFLARE_CHALLENGE,
                ),
            )
        self._reject_halted(url)  # (fork)
        # (fork) 只走过盾服务的来源不看后端顺序, 也就不需要按账号跳过 bsk
        options: dict[str, Any] = {"solver_only": True} if self._solver_only else self._skipped_backends(url)
        # 并发名额先于限速许可 (同直连请求); 渲染也受站点 max_concurrency 约束.
        async with self._render_slot(url):
            with self._render_exit(url):  # (fork, Q485)
                await self._web.acquire(url)
                with self._paid():
                    html, failure = await self._browser.get_page(
                        url,
                        scope=self._scope(url),
                        backend=self._browser_backend,
                        cookies=self._merge_cookies(url, cookies),
                        headers=headers,
                        wait_for=wait_for,
                        timeout=timeout if timeout is not None else self._browser_timeout,
                        # 有选择器时它就是就绪信号; 没有才退回到有上限的网络静默. 探测不必等静默.
                        network_idle_timeout=None
                        if wait_for is not None or not network_idle
                        else _NETWORK_IDLE_TIMEOUT_MS,
                        proxy=self._render_proxy(url),
                        **options,
                    )
        if html is None:
            raise RequestError(
                url, failure or RequestFailure(kind=FailureKind.UNEXPECTED, message="browser fetch failed")
            )
        reason = _page_block(html)  # (fork)
        if reason is not None:
            raise SourceError(reason, detail=url)
        capture = _detail_sink()  # (fork)
        if capture is not None:
            capture(
                method="GET",
                url=url,
                final_url=url,
                http_status=None,
                content_type="text/html",
                body=html.encode("utf-8"),
                rendered=True,
            )
        return html

    async def check(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        direct: bool = False,  # (fork) 探的是一向直连的入口 (surugaya 检索页): 不经浏览器, 遇质询也不转
    ) -> ConnectivityOutcome:
        """按本视图的请求形态探测: 渲染视图经浏览器, 否则单次 HTTP GET; auto 命中挑战后切换."""
        scope = self._scope(url)
        if self._solver_only or (not direct and self._should_render(scope)):  # (fork)
            return await self._check_rendered(url, headers=headers, cookies=cookies)
        outcome = await probe_get(  # (fork)
            self._web,
            url,
            cookies=self._merge_cookies(url, cookies),
            headers=headers,
            challenge_fails_fast=self._policy.can_escalate(),
        )
        if not direct and self._policy.escalate(scope, outcome.reason, self._signature()):
            return await self._check_rendered(url, headers=headers, cookies=cookies)
        return outcome

    async def _check_rendered(
        self, url: str, *, headers: dict[str, str] | None, cookies: dict[str, str] | None
    ) -> ConnectivityOutcome:
        token = pause_bypass.set(True)  # (fork, Q229) 用户主动的连接测试不受失败暂停限制
        try:
            await self._render(url, headers=headers, cookies=cookies, network_idle=False)
        except SourceError as exc:
            return ConnectivityOutcome.failed(exc.reason, url=exc.url or url, http_status=exc.http_status)
        finally:  # (fork)
            pause_bypass.reset(token)
        return ConnectivityOutcome.ok(url, None)

    def _reject_halted(self, url: str) -> None:
        """(fork) 几个 IP 接连被限而整站暂停的主机: 浏览器与 solver 不走出口路由, 发出前在这里挡住."""
        router = self._web.exit_router
        if isinstance(router, ExitRouter) and (left := router.halted_for(urlparse(url).hostname)) > 0:
            failure = RequestFailure(
                kind=FailureKind.HTTP_STATUS,
                status=429,
                message="exits_cooling",
                reason=FailureReason.RATE_LIMITED,
                retry_after=left,
            )
            raise ExitsUnavailable(url, failure)

    def _render_exit(self, url: str) -> AbstractContextManager[None]:
        """(fork, Q485) 限速许可按这一页实际走的出口归桶."""
        default = "solver_exit" if self._solver_only else "default_proxy"  # 只走过盾服务的来源按它的出口
        return render_exit(self._render_proxy(url) or getattr(self._browser, default, None))

    def render_proxy(self, url: str) -> str | None:
        """(fork) 本视图取这个网址的页面走哪个代理 (带过盾记录的直连要和它一致, 见 ``crawlers/solver_gate.py``)."""
        return self._render_proxy(url)

    def _render_proxy(self, url: str) -> str | None:
        """浏览器取这一页走的代理: 站点代理 (``None`` = 不逐请求指定: 本机浏览器直连 (Q588 ①), 过盾服务走过盾复用代理, 没设也直连).
        (fork) 多账号站走主账号现在的出口: 站点代理可能正是别的账号的出口."""
        router = self._web.exit_router
        spec = router.bound_exit(urlparse(url).hostname) if isinstance(router, ExitRouter) else None
        if spec is None:
            return self._browser_proxy
        if spec.proxy is None and self._solver_uses_reuse_proxy():  # 主账号直连: 过盾服务不给代理就走复用代理, 不能直连
            raise SourceError(FailureReason.CRAWLER_UNAVAILABLE, url=url, detail=NO_BROWSER_DETAIL)
        return spec.proxy

    def _solver_uses_reuse_proxy(self) -> bool:
        """(fork) 这一视图的渲染可能交给过盾服务, 而过盾服务没有逐请求代理时经过盾复用代理发出.
        只用本机浏览器 (没给代理就直连) 时不算."""
        browser = self._browser
        if not isinstance(browser, _ProxiedBrowser) or not browser.has_default_proxy:
            return False
        return self._solver_only or BrowserBackendName.SOLVER in browser.resolve(self._browser_backend)

    def _skipped_backends(self, url: str) -> dict[str, Any]:
        """(fork) 多账号站不用 bsk: 它是用户自己的浏览器, 不听代理设置, 主账号的 cookie 会从别的线路发出. 返回给 ``get_page`` 的附加参数."""
        router = self._web.exit_router
        plan = router.plan_for(urlparse(url).hostname) if isinstance(router, ExitRouter) else None
        if self._browser is None or plan is None or not plan.accounts:
            return {}
        if set(self._browser.resolve(self._browser_backend)) <= {BrowserBackendName.BSK}:
            raise SourceError(FailureReason.CRAWLER_UNAVAILABLE, url=url, detail=NO_BROWSER_DETAIL)
        return {"skip": frozenset({BrowserBackendName.BSK})}

    @asynccontextmanager
    async def _render_slot(self, url: str) -> AsyncGenerator[None]:
        """渲染占的并发名额 (先过该主机的独占段); 通道对象没有 ``slot`` / ``host_exclusive`` (测试替身) 时不占."""
        if self._session is not self._own_session:  # (fork) 浏览器走主账号的代理: 别的账号的登录态不能从那里发
            raise SourceError(FailureReason.CRAWLER_UNAVAILABLE, url=url, detail=NO_BROWSER_DETAIL)
        self._render_proxy(url)  # 走不了主账号的出口时不排队
        manager: Any = self._web.slot(url) if isinstance(self._web, _SlottedChannel) else None
        if not isinstance(manager, AbstractAsyncContextManager):
            if asyncio.iscoroutine(manager):
                manager.close()
            manager = None
        exclusive = self._web.host_exclusive if isinstance(self._web, _ExclusiveChannel) else None
        async with AsyncExitStack() as stack:
            # 等独占段、等并发名额都是在站点门前排队: 记进本任务的排队数 (任务层让位, ``concurrency/net_activity``), 否则 N 个任务挤在
            # 同一个并发名额前时只有拿到名额、等限速许可的那一个算「排队」, 其余 N-1 个不让位、占着工作位 (12-18 开发版 JavLibrary 现场).
            with queue_wait():
                if isinstance(exclusive, HostExclusive):
                    await stack.enter_async_context(exclusive.shared(urlparse(url).hostname))
                if manager is not None:
                    await stack.enter_async_context(manager)
            yield

    def _paid(self) -> AbstractContextManager[None]:
        """外层已取过限速许可的这次浏览器取回: 通道里再 ``acquire`` 一次 (带凭证的直连) 免付, 同一个页面只占一个许可、计一次预算.
        通道对象没有 ``paid_permit`` (测试替身) 时不免."""
        manager: Any = self._web.paid_permit() if isinstance(self._web, _PermitChannel) else None
        if not isinstance(manager, AbstractContextManager):
            if asyncio.iscoroutine(manager):
                manager.close()
            return nullcontext()
        return manager

    def _scope(self, url: str) -> str:
        return self._source or urlparse(url).hostname or url

    async def download(self, url: str, dest: Path) -> bool:
        # 失败返回 False, 不抛异常. (fork) solver_only 视图例外: 这里是直连, 直接拒绝 (头像等图片经 media 层的 WebClient 下载).
        self._reject_solver_only(url)
        # 不传 egress: 刮削要下载内网 LAN 镜像, 地址判定会让这些来源全部失败; 协议白名单仍是全局底线.
        return await self._web.download(url, dest)
