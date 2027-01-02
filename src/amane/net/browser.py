# (fork)
"""浏览器后端: 协议、按顺序切换、按来源会话复用与失败映射.

``HttpClient`` 的渲染路径经 ``BrowserClient`` 协议调用; 本地引擎与外部 solver 服务可互换.
``BrowserPool`` 按配置的顺序逐个尝试后端: 前一个失败 (超时、挑战未过、引擎出错) 就换下一个, (fork)
并按来源记住上次成功的后端, 下次从它开始.
站点代理 (``SiteConfig.proxy``) 经 ``get_page(proxy=...)`` 逐请求传入: 本地引擎按来源 context 设置, solver 写入请求体
与会话创建命令, bsk 驱动用户自己的浏览器, 不接受代理. 未传时本地引擎沿用启动时的全局代理, solver 沿用服务自身配置.
后端不感知爬虫层: 结果以 ``BrowserPageResult`` 返回, 失败语义由 ``RequestFailure`` 表达, 由
``HttpClient`` 统一分类. 协议中的 ``timeout`` 与 ``BrowserPool`` 的超时参数均为毫秒 (与 Playwright 一致).
"""

from __future__ import annotations

import asyncio
import ipaddress
import itertools
import math
import os
import shutil
import time
from abc import ABC, abstractmethod
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any, Literal, NotRequired, Protocol, TypedDict
from urllib.parse import unquote, urlencode, urlsplit

import structlog
from curl_cffi import CurlError
from curl_cffi.requests import AsyncSession

from ..enums import BrowserBackendName
from .backends import MODULE_BACKENDS, module_available
from .bsk import BskBackend
from .challenge import ChallengeMemory, pause_bypass
from .clearance_gate import DirectAccess  # (fork)
from .errors import (
    BROWSER_PAUSED_DETAIL,
    SELECTOR_TIMEOUT,
    FailureKind,
    FailureReason,
    RequestError,
    RequestFailure,
    SendWithdrawn,
    SourceError,
    classify_block,
)
from .recording import skip_body_recording
from .remote_json import response_json  # (fork) 远程 JSON 不经 orjson
from .site_session import SKIP_DETAILS

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
    from contextlib import AbstractAsyncContextManager, AbstractContextManager

    from .clearance_store import ClearanceStore  # (fork)
    from .corner_window import CornerWindowBackend
    from .http import WebClient

logger = structlog.get_logger()


def _render_exit(proxy: str | None) -> AbstractContextManager[None]:
    """(fork, Q485) ``http.render_exit``; 函数内导入, 理由同 ``_queue_wait``."""
    from .http import render_exit

    return render_exit(proxy)


def _current_render_exit() -> tuple[str | None] | None:
    from .http import current_render_exit

    return current_render_exit()


def _queue_wait() -> AbstractContextManager[None]:
    """(fork) 等锁记入排队时间; 延迟导入避免 net 与 crawlers 的包级循环 (同 ``http._queue_clock``)."""
    from ..crawlers.queue_clock import queue_wait

    return queue_wait()


def _solver_blocked(block: FailureReason | None, failure: RequestFailure | None) -> bool:
    """(fork) solver 确实过不了盾: 拿回的仍是质询/拦截页, 或失败原因是 Cloudflare 质询/拦截."""
    if block is not None:
        return True
    return failure is not None and failure.reason in (
        FailureReason.CLOUDFLARE_CHALLENGE,
        FailureReason.CLOUDFLARE_BLOCKED,
    )


def _queued(semaphore: asyncio.Semaphore) -> AbstractAsyncContextManager[None]:
    """(fork) ``async with semaphore`` 的替身, 取得之前的等待记入排队时间."""
    from ..crawlers.queue_clock import queued_semaphore

    return queued_semaphore(semaphore)


BrowserPageResult = tuple[str | None, RequestFailure | None]


# (fork)
@dataclass(frozen=True, slots=True)
class FormPostResult:
    """经 solver 提交表单的结果: 站点自己的 HTTP 状态与应答正文 (solver 本身出错不在这里, 抛 ``RequestError``)."""

    status: int
    body: str


"""(html, failure): 成功时 failure 为 None, 失败时 html 为 None."""

# 挑战页轮询间隔与浏览器空闲关闭时限 (秒).
_CHALLENGE_POLL_S = 1.0
_IDLE_TIMEOUT_S = 600.0
# 同一后端的并发页数上限. 限速由 RateLimiters 承担, 这里只约束浏览器资源.
_MAX_CONCURRENCY = 2
# (fork)
_SOLVER_DEFAULT_CONCURRENCY = 2
# solver 的 HTTP 调用在服务端等待挑战之外留出的余量 (秒), 以及会话建立 / 销毁的调用时限.
_SOLVER_HTTP_SLACK_S = 10.0
_SOLVER_SESSION_TIMEOUT_S = 15.0
_SOLVER_ERROR_BODY = 64 * 1024
"""(fork) 站点错误页留多少字节给拦截判定."""
_SOLVER_REVERIFY_INTERVAL_S = 20.0
"""(fork) 打开了 ``solver_fresh_session`` 的来源: 一次送 solver 取页失败后, 至少隔这么久才再送 (成功后不等)."""
# (fork) 换会话时新会话名的序号; 进程内共用, 池热重建后也不会撞上没销毁掉的旧名.
_SESSION_SERIAL = itertools.count(1)
# 直连复用的超时上限 (秒); 一次复用失败只多花这么久就回退 solver.
_CLEARANCE_TIMEOUT_CAP_S = 15.0
# 同一来源连续这么多次「刚记下就复用失败」后停用复用 (直到池重建): 说明出口 / 指纹对不上, 复用只是白费一次直连.
_CLEARANCE_BREAKER_LIMIT = 3
# 熔断后的冷却时间 (秒): 到期重新允许复用 (出口 / 指纹问题可能已恢复), 再连续失败则立即重新熔断.
_CLEARANCE_BREAKER_COOLDOWN_S = 600.0
# (fork) 凭证拿到超过这么久才被拒 = 过期 (重新拿, 不计熔断); cf_clearance 约 30 分钟失效.
_CLEARANCE_MAX_AGE_S = 25 * 60.0
# 这些状态码说明 clearance 失效 (被拦); 其余非 200 (404 等) 与挑战无关, 只是这个 URL 不能直连取到, 不作废.
_CLEARANCE_INVALID_STATUSES = frozenset({403, 503})
# (fork) 带 cookie 的直连 POST (JavLibrary 状态同步): 只有 503 算 clearance 失效, 403 / 401 交回调用方.
_POST_CLEARANCE_INVALID_STATUS = 503
# 直连复用遇 429: 无 Retry-After 时等这么久 (秒), 最长不超过上限; 之后经限速器重试一次.
_CLEARANCE_429_DEFAULT_WAIT_S = 5.0
_CLEARANCE_429_MAX_WAIT_S = 30.0
# solver 的错误应答也是 JSON 信封 (FlareSolverr 用 500, trawl 用 400 / 429), 一律读信封里的 message.
_SOLVER_ENVELOPE_STATUSES = frozenset(range(400, 600))
# 建会话命令回这些状态码表示服务不认该命令 (如 trawl 1.x 回 400): 永久不带会话. 其余拒绝只影响本次.
_SOLVER_NO_SESSION_STATUSES = frozenset({400, 404, 405, 501})
# (fork) 角落小窗管的来源先让 solver 过盾; solver 确实过不了盾 (拿回质询/拦截页) 的来源这么久 (秒) 内不再先试 solver, 直接开小窗 (免得每次都白等一趟 solver).
CORNER_SOLVER_SKIP_S = 1800.0
# (fork) solver 因别的原因没成 (连不上、过载、超时等, 不一定是过不了盾): 只隔这么久 (秒) 再先试 solver.
CORNER_SOLVER_RETRY_S = 300.0
# 渲染拿到正文但仍是这些拦截页时换下一个后端: 换一个引擎或出口可能过得去.
# 登录、年龄确认、地区限制等与引擎无关, 换后端也一样, 不切换.
# 选择器等待超时: 页面已渲染但元素没出现, 换后端结果一样, 不切换.
_SELECTOR_TIMEOUT = SELECTOR_TIMEOUT
_FAILOVER_BLOCKS = frozenset(
    {
        FailureReason.CLOUDFLARE_CHALLENGE,
        FailureReason.CLOUDFLARE_BLOCKED,
        FailureReason.IP_BANNED,
        FailureReason.EMPTY_RESPONSE,
    }
)


def split_proxy_credentials(proxy: str) -> tuple[str, str | None, str | None]:
    """代理 URL 拆成 (不含凭据的地址, 用户名, 密码); 浏览器引擎与 solver 都要求凭据单独传."""
    parts = urlsplit(proxy)
    if parts.username is None and parts.password is None:
        return proxy, None, None
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port is not None else host
    bare = f"{parts.scheme}://{netloc}"
    return bare, unquote(parts.username or "") or None, unquote(parts.password or "") or None


class PlaywrightProxy(TypedDict, total=False):
    """Playwright 系 (playwright / patchright) 的 ``ProxySettings`` 结构.

    字段与必选性须与库里的定义逐项一致 (TypedDict 可写, 不一致就不兼容): ``server`` 实际总会给出.
    """

    server: str
    bypass: str | None
    username: str | None
    password: str | None


def playwright_proxy(proxy: str) -> PlaywrightProxy:
    """Playwright 的 ``proxy`` 选项: ``server`` 不含凭据, 用户名与密码单独成键."""
    server, username, password = split_proxy_credentials(proxy)
    options: PlaywrightProxy = {"server": server}
    if username is not None:
        options["username"] = username
    if password is not None:
        options["password"] = password
    return options


def _is_loopback(url: str) -> bool:
    """(fork) 地址指向本机回环 (``localhost`` / ``127.x`` / ``::1``)."""
    host = (urlsplit(url if "://" in url else f"//{url}").hostname or "").lower()
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:  # 主机名: 只认 localhost
        return host == "localhost"


def solver_proxy(proxy: str) -> dict[str, str]:
    """FlareSolverr 请求体的 ``proxy`` 对象."""
    url, username, password = split_proxy_credentials(proxy)
    options = {"url": url}
    if username is not None:
        options["username"] = username
    if password is not None:
        options["password"] = password
    return options


def clearance_impersonate(user_agent: str) -> str | None:
    """按 UA 浏览器族选 TLS 指纹: cf_clearance 绑定指纹与 UA, 两者须同族. 认不出的族不复用."""
    lower = user_agent.lower()
    if "firefox" in lower:
        return "firefox"
    if "chrome" in lower or "chromium" in lower or "edg/" in lower:
        return "chrome"
    return None


def filter_clearance_cookies(cookies: object, host: str) -> list[dict[str, str]]:
    """只保留 domain 匹配请求 host (含父域) 的 cookie; solver 的浏览器池可能混有别站 cookie."""
    if not isinstance(cookies, list):
        return []
    host = host.lower()
    kept: list[dict[str, str]] = []
    for item in cookies:
        if not isinstance(item, dict):
            continue
        name, value, domain = item.get("name"), item.get("value"), item.get("domain")
        if not (isinstance(name, str) and isinstance(value, str) and isinstance(domain, str) and name):
            continue
        bare = domain.lower().lstrip(".")
        if bare and (host == bare or host.endswith("." + bare)):
            kept.append({"name": name, "value": value, "domain": domain})
    return kept


def parse_retry_after(value: str | None, *, default: float = _CLEARANCE_429_DEFAULT_WAIT_S) -> float:
    """``Retry-After`` (秒数或 HTTP 日期) 转等待秒数, 夹到 [0, 上限]; 缺失 / 无法解析用默认值."""
    wait = default
    if value:
        text = value.strip()
        try:
            wait = float(text)
        except ValueError:
            try:
                moment = parsedate_to_datetime(text)
                wait = (moment - datetime.now(moment.tzinfo or UTC)).total_seconds()
            except TypeError, ValueError, IndexError:
                wait = default
    if not math.isfinite(wait):
        wait = default
    return min(max(wait, 0.0), _CLEARANCE_429_MAX_WAIT_S)


async def _curl_clearance_fetch(
    url: str, user_agent: str, cookies: Mapping[str, str], impersonate: str, proxy: str | None, timeout_s: float
) -> tuple[int, str, str | None]:
    """返回 (状态码, 正文, Retry-After 头原文)."""
    async with AsyncSession() as session:
        resp = await session.get(
            url,
            headers={"User-Agent": user_agent},
            cookies=dict(cookies),
            impersonate=impersonate,  # type: ignore[arg-type]  # 运行时取的指纹名, curl_cffi 标注是字面量联合
            proxy=proxy,
            timeout=timeout_s,
            allow_redirects=True,
        )
        return resp.status_code, resp.text, resp.headers.get("Retry-After")


# (fork) JavLibrary 状态同步: 带登录 cookie 的 POST 复用 solver 的 clearance 直连发送 (solver 不转发 cookie).
async def _curl_clearance_post(
    url: str,
    user_agent: str,
    cookies: Mapping[str, str],
    impersonate: str,
    proxy: str | None,
    timeout_s: float,
    body: str,
    headers: Mapping[str, str],
) -> tuple[int, str]:
    """用 solver 过盾得到的 UA / cookie 直连发表单 POST; 返回 (状态码, 正文)."""
    async with AsyncSession() as session:
        resp = await session.post(
            url,
            headers={"User-Agent": user_agent, **headers},
            data=body,
            cookies=dict(cookies),
            impersonate=impersonate,  # type: ignore[arg-type]  # 运行时取的指纹名, curl_cffi 标注是字面量联合
            proxy=proxy,
            timeout=timeout_s,
            allow_redirects=False,
        )
        return resp.status_code, resp.text


def _clearance_expiry(cookies: object) -> float | None:
    """(fork) solver 给的 cf_clearance 到期时刻 (unix 秒); 没给返回 ``None``."""
    for item in cookies if isinstance(cookies, list) else []:
        if isinstance(item, dict) and item.get("name") == "cf_clearance":
            value = item.get("expires", item.get("expiry"))
            if isinstance(value, int | float) and value > 0:
                return float(value)
    return None


class _Clearance:
    __slots__ = ("cookies", "expires_at", "obtained_at", "reused", "user_agent")

    def __init__(
        self, cookies: list[dict[str, str]], user_agent: str, obtained_at: float, expires_at: float | None = None
    ) -> None:
        self.obtained_at = obtained_at  # (fork) monotonic
        self.expires_at = expires_at  # (fork) unix 秒
        self.cookies = cookies
        self.user_agent = user_agent
        self.reused = False  # 是否至少成功复用过一次


def is_selector_timeout(failure: RequestFailure | None) -> bool:
    """失败是否为 ``wait_for`` 选择器等待超时 (不触发后端切换)."""
    return failure is not None and failure.kind is FailureKind.TIMEOUT and failure.message.startswith(_SELECTOR_TIMEOUT)


class BrowserBackend(Protocol):
    """单个浏览器引擎."""

    async def get_page(
        self,
        url: str,
        *,
        scope: str,
        cookies: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        wait_for: str | None = None,
        timeout: float | None = None,
        network_idle_timeout: float | None = None,
        # (fork)
        proxy: str | None = None,
    ) -> BrowserPageResult: ...

    async def close(self) -> None: ...


# (fork)
DEFAULT_BACKEND_ORDER: tuple[BrowserBackendName, ...] = (
    BrowserBackendName.SOLVER,
    BrowserBackendName.PATCHRIGHT,
    BrowserBackendName.CAMOUFOX,
)
"""全局与网站都没设后端顺序时的内置顺序."""


class BrowserClient(Protocol):
    """``HttpClient`` 依赖的浏览器通道: 按后端名解析实际引擎, 调用方不感知实现."""

    def resolve(self, site_backends: Sequence[BrowserBackendName] | None) -> tuple[BrowserBackendName, ...]: ...

    def has_usable_backend(self, site_backends: Sequence[BrowserBackendName] | None = None) -> bool: ...

    @property
    def solver_configured(self) -> bool: ...  # (fork) 见 ``BrowserPool.solver_configured``

    async def get_page(
        self,
        url: str,
        *,
        scope: str,
        # (fork)
        backend: Sequence[BrowserBackendName] | None = None,
        cookies: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        wait_for: str | None = None,
        timeout: float | None = None,
        network_idle_timeout: float | None = None,
        proxy: str | None = None,
        solver_only: bool = False,  # (fork) 只用 solver, 见 ``BrowserPool.get_page``
    ) -> BrowserPageResult: ...

    async def post_form(
        self,
        url: str,
        *,
        data: Mapping[str, str],
        cookies: Mapping[str, str] | None = None,
        timeout: float | None = None,
        proxy: str | None = None,
        scope: str | None = None,  # (fork) JavLibrary 状态同步: 直连 POST 复用 clearance 的站点范围
        confirm: Callable[[], Awaitable[bool]] | None = None,  # (fork) 真正发出前核一次, 假则抛 ``SendWithdrawn``
    ) -> FormPostResult: ...


@dataclass(slots=True)
class _PauseState:
    failures: int = 0
    trips: int = 0
    until: float = 0.0
    probing: bool = False
    failed_at: float = 0.0
    """(fork, Q275) 上一次记失败的时刻: 在它之前就发出的请求是同一批, 不重复计."""


class BrowserPool:
    # (fork)
    """按配置解析并缓存后端实例; 引擎惰性启动, 空列表不产生任何实例.

    后端是有顺序的列表, 逐个尝试直到拿到可用正文. 顺序的解析: 全局列表非空则所有网站用全局; (fork)
    全局为空用网站自己的列表; 网站也没设用 ``DEFAULT_BACKEND_ORDER``. 不用浏览器由网站的 ``use_browser=off`` 表达.
    solver 经注入的 HTTP 通道出站, 因此复用本实例的调用方在热重建后须调用 ``rebind_web_client``.
    """

    def __init__(
        self,
        *,
        # (fork)
        default_backends: Sequence[BrowserBackendName],
        solver_url: str,
        proxy: str | None,
        web_client: WebClient,
        timeout_ms: float,
        bsk_path: str | None = None,
        solver_concurrency: int = _SOLVER_DEFAULT_CONCURRENCY,
        solver_reuse_clearance: bool = True,
        solver_reuse_proxy: str = "",
        challenge_reprobe_s: float = 0.0,
        failure_pause_threshold: int = 0,
        failure_pause_s: float = 0.0,
        failure_pause_max_s: float = 3600.0,  # (fork) 翻倍的上限; 起始值更大时按起始值
        corner: CornerWindowBackend | None = None,
        clearance_store: ClearanceStore | None = None,  # (fork) 见 ``net.clearance_store``
        solver_fresh_session_scopes: frozenset[str] = frozenset(),  # (fork) 见 ``CrawlerProfile.solver_fresh_session``
        solver_warmup_urls: Mapping[str, str] | None = None,  # (fork) 见 ``CrawlerProfile.solver_warmup_url``
        solver_loopback_proxy_skip_scopes: frozenset[str] = frozenset(),  # (fork) 见 ``solver_skips_loopback_proxy``
    ) -> None:
        self._clearance_store = clearance_store
        self._solver_fresh_session_scopes = solver_fresh_session_scopes
        self._solver_warmup_urls = dict(solver_warmup_urls or {})
        self._solver_loopback_proxy_skip_scopes = solver_loopback_proxy_skip_scopes
        self._corner = corner  # (fork) 角落小窗过盾 (见 ``net.corner_window``); 没有 = 不启用
        if corner is not None:
            # 直连复用与 WebClient 共用同一套按 host 限速; 取当前实例, 热重建后随 rebind_web_client 更新
            corner.set_acquire(lambda url: self._web.acquire(url))
        self._pause_threshold = failure_pause_threshold
        self._pause_s = failure_pause_s
        self._pause_max_s = failure_pause_max_s
        self._pause_states: dict[str, _PauseState] = {}
        self._corner_solver_locks: dict[str, asyncio.Lock] = {}  # (fork) 来源 -> 先试 solver 的锁 (同来源一次只一个)
        self._corner_solver_skip_until: dict[str, float] = {}  # (fork) 来源 -> 到这个时刻 (monotonic) 前不先试 solver
        self._solver_concurrency = solver_concurrency
        self._solver_reuse_clearance = solver_reuse_clearance
        self._solver_reuse_proxy = solver_reuse_proxy
        self._default = tuple(b for b in dict.fromkeys(default_backends) if b is not BrowserBackendName.OFF)
        self._solver_url = solver_url
        self._proxy = proxy  # (fork, Q588 ①) 过盾一律直连: 不传给任何后端
        self._web = web_client
        self._timeout_ms = timeout_ms
        self._bsk_path = bsk_path
        self._instances: dict[BrowserBackendName, BrowserBackend] = {}
        # (fork)
        # 来源 → 上次拿到可用正文的后端; 下次从它开始, 不必每次从头试一遍失败的后端.
        self._preferred: dict[str, BrowserBackendName] = {}
        self.challenged_scopes = ChallengeMemory(reprobe_s=challenge_reprobe_s)
        """已确认被 Cloudflare 质询挡住的来源 (带过期与 cookie 签名); 随池存活, 网络栈热重建 (池保留) 后不必再直连试探."""
        self._closed = False

    @property
    def has_default_proxy(self) -> bool:
        """(fork) 没有逐请求指定代理时会不会经别的代理发出 (全局代理 / solver 复用的代理)."""
        return bool(self._solver_reuse_proxy)

    @property
    def default_proxy(self) -> str | None:
        """(fork, Q485) 没有逐请求指定代理时本机浏览器后端的出口 (限速按它归桶): 直连 (Q588 ①, 过盾一律直连, 不用全局代理)."""
        return None

    @property
    def solver_exit(self) -> str | None:
        """(fork, Q485) 没有逐请求指定代理时过盾服务与直连复用的出口: 过盾复用代理, 没设即直连."""
        return self._solver_reuse_proxy or None

    def resolve(self, site_backends: Sequence[BrowserBackendName] | None = None) -> tuple[BrowserBackendName, ...]:
        """按尝试顺序给出后端: 全局非空用全局, 否则用网站自己的, 都没有用默认顺序."""
        if self._default:
            return self._default
        site = tuple(b for b in dict.fromkeys(site_backends or ()) if b is not BrowserBackendName.OFF)
        return site or DEFAULT_BACKEND_ORDER

    @property
    def solver_configured(self) -> bool:
        """(fork) 配了 solver 地址没有 (不看后端列表, 不连服务): ``solver_only`` 来源据此决定要不要发请求."""
        return bool(self._solver_url)

    def has_usable_backend(self, site_backends: Sequence[BrowserBackendName] | None = None) -> bool:
        """按分发实际带的引擎判断是否有后端可用 (不连服务): 本地引擎要模块在, bsk 要 CLI 在, solver 只要配了地址."""
        for name in self.resolve(site_backends):
            if name is BrowserBackendName.SOLVER:
                if self._solver_url:
                    return True
            elif name is BrowserBackendName.BSK:
                if shutil.which(self._bsk_path or "bsk"):
                    return True
            elif module_available(MODULE_BACKENDS.get(name, "")):
                return True
        return False

    @property
    def corner(self) -> CornerWindowBackend | None:
        """(fork) 角落小窗过盾 (没启用为 ``None``); 接口「打开验证窗口」经它开窗."""
        return self._corner

    async def open_corner_window(self, scope: str, url: str) -> tuple[str | None, RequestFailure | None] | None:
        """(fork) 横幅上的「打开验证窗口」: 马上开角落小窗 (见 ``CornerWindowBackend.open_on_request``).

        过了也解除该来源的失败暂停 (同用户主动检测成功). 返回 ``None`` = 没启用小窗、该来源不归小窗管或本机开不了窗.
        """
        corner = self._corner
        if corner is None or not corner.handles(scope):
            return None
        result = await corner.open_on_request(scope, url)
        if result is not None and result[1] is None and (state := self._pause_states.pop(scope, None)) is not None:
            logger.info("browser pause cleared by the corner window", scope=scope, trips=state.trips)
        return result

    def has_clearance(self, scope: str) -> bool:
        """solver 手里是否有该来源可直连复用的过盾记录 (有就不必重探: 复用本身就绕开了 solver)."""
        if self._corner is not None and self._corner.handles(scope) and self._corner.has_clearance(scope):
            return True
        solver = self._instances.get(BrowserBackendName.SOLVER)
        return isinstance(solver, SolverBackend) and solver.has_clearance(scope)

    # (fork) 见 ``net.clearance_gate``: 过盾记录在 solver 后端手里
    def solver_reuse_allowed(self, scope: str) -> bool:
        if not self._solver_url or self._closed:
            return False
        solver = self._instance(BrowserBackendName.SOLVER)
        return isinstance(solver, SolverBackend) and solver.direct_reuse_allowed(scope)

    def solver_access(self, scope: str, url: str, proxy: str | None) -> DirectAccess | None:
        if not self._solver_url or self._closed:
            return None
        solver = self._instance(BrowserBackendName.SOLVER)
        return solver.direct_access(scope, url, proxy) if isinstance(solver, SolverBackend) else None

    def solver_access_ok(self, scope: str, access: DirectAccess) -> None:
        solver = self._instances.get(BrowserBackendName.SOLVER)
        if isinstance(solver, SolverBackend):
            solver.direct_access_ok(scope, access)

    def solver_access_rejected(self, scope: str, access: DirectAccess, reason: str) -> None:
        solver = self._instances.get(BrowserBackendName.SOLVER)
        if isinstance(solver, SolverBackend):
            solver.direct_access_rejected(scope, access, reason)

    def rebind_web_client(self, web_client: WebClient) -> None:
        """热重建复用本实例时同步新的 HTTP 通道 (solver 经它出站)."""
        self._web = web_client

    # --- (fork, Q229) 按来源暂停: 全部后端连续失败几次后一段时间不再去试 ---
    # 过盾失败每次要等 solver + 两个本地引擎各自超时 (实测 1~3 分钟); 站点 / 出口被判死时整批影片都白等这一趟.
    # 连续失败 ``threshold`` 次 (全部后端都没拿到可用正文) 就暂停 ``pause_s`` 秒, 期间直接返回失败 (不发任何请求, 失败的影片照常记进
    # 兜底站失败表, 站点恢复后自动补抓); 到期放一个请求试探, 通了解除, 又失败则暂停时间翻倍 (最长见 failure_pause_max_minutes).

    def pause_remaining(self, scope: str) -> float:
        """该来源还要暂停多少秒; 没在暂停为 0."""
        state = self._pause_states.get(scope)
        return max(0.0, state.until - time.monotonic()) if state is not None else 0.0

    def paused(self, scope: str) -> bool:
        """该来源现在是否被暂停 (含到期后试探请求还在途中); 用户主动检查 (``pause_bypass``) 不受限."""
        if self._pause_threshold <= 0 or self._pause_s <= 0 or pause_bypass.get():
            return False
        state = self._pause_states.get(scope)
        return state is not None and state.until > 0 and (time.monotonic() < state.until or state.probing)

    def _pause_gate(self, scope: str) -> tuple[RequestFailure | None, bool]:
        """(拦下的失败 / None, 本次是否是到期后的试探请求)."""
        if self._pause_threshold <= 0 or self._pause_s <= 0 or pause_bypass.get():
            return None, False
        state = self._pause_states.get(scope)
        if state is None or state.until <= 0:
            return None, False
        now = time.monotonic()
        if now < state.until or state.probing:
            logger.debug("browser fetch skipped: paused", scope=scope, retry_in_s=round(max(0.0, state.until - now)))
            return (
                RequestFailure(
                    kind=FailureKind.UNEXPECTED,
                    message=BROWSER_PAUSED_DETAIL,  # 固定值 (剩余秒数只进日志): 下游按它认出「没发请求」
                    reason=FailureReason.CLOUDFLARE_CHALLENGE,
                ),
                False,
            )
        state.probing = True
        return None, True

    def _pause_note(self, scope: str, *, ok: bool, probe: bool, started: float) -> None:
        if self._pause_threshold <= 0 or self._pause_s <= 0:
            return
        if pause_bypass.get():
            # 用户主动检测 (连接测试 / 登录检测): 失败不计数; 成功说明来源现在是通的, 解除暂停 (免得检测页显示正常、刮削仍被暂停)
            if ok and (state := self._pause_states.pop(scope, None)) is not None:
                logger.info("browser pause cleared by a successful check", scope=scope, trips=state.trips)
            return
        state = self._pause_states.setdefault(scope, _PauseState())
        if probe:
            state.probing = False
        if ok:
            if state.trips:
                logger.info("browser pause cleared", scope=scope, trips=state.trips)
            self._pause_states.pop(scope, None)
            return
        if not probe and started < state.failed_at:  # (fork, Q275) 同时等着的一起失败只算一次
            return
        state.failed_at = time.monotonic()
        state.failures += 1
        if probe or state.failures >= self._pause_threshold:
            state.trips += 1
            seconds = min(self._pause_s * 2 ** min(state.trips - 1, 16), max(self._pause_s, self._pause_max_s))
            state.until = time.monotonic() + seconds
            state.failures = 0
            logger.warning(
                "browser paused after repeated failures", scope=scope, pause_s=round(seconds), trips=state.trips
            )

    async def get_page(
        self,
        url: str,
        *,
        scope: str,
        backend: Sequence[BrowserBackendName] | None = None,
        cookies: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        wait_for: str | None = None,
        timeout: float | None = None,
        network_idle_timeout: float | None = None,
        proxy: str | None = None,
        skip: Collection[BrowserBackendName] = (),
        solver_only: bool = False,
    ) -> BrowserPageResult:
        """按后端顺序取一页. (fork) ``solver_only``: 只用 solver, 不看全局与网站的后端顺序, 不进角落小窗."""
        paused, probe = self._pause_gate(scope)
        if paused is not None:
            return None, paused
        started = time.monotonic()  # (fork, Q275)
        settled = False
        failed_backends: list[str] = []  # 链里已经失败的后端 (选择器超时不算): 外层取消时据此判断这次算不算失败
        try:
            html, failure = await self._get_page_chain(
                url,
                scope=scope,
                backend=backend,
                cookies=cookies,
                headers=headers,
                wait_for=wait_for,
                timeout=timeout,
                network_idle_timeout=network_idle_timeout,
                proxy=proxy,
                failed_backends=failed_backends,
                skip=skip,
                solver_only=solver_only,
            )
            deferred = failure is not None and failure.message == BROWSER_PAUSED_DETAIL  # (fork) 角落小窗推迟: 没发请求
            if (
                not is_selector_timeout(failure) and not deferred and not self._closed
            ):  # 选择器超时 / 池关闭与站点好坏无关
                ok = html is not None and classify_block(html) not in _FAILOVER_BLOCKS
                self._pause_note(scope, ok=ok, probe=probe, started=started)
                settled = True
            return html, failure
        except asyncio.CancelledError:
            # 兜底阶段对单站有外层时限 (``RESCUE_TIMEOUT``), 链里 solver 失败后第二个后端挂住时就是被它取消的: 这种取消不进
            # ``except Exception``, 不记就永远凑不够连续失败. 链里已有后端失败、池没关, 就算一次失败.
            if failed_backends and not self._closed:
                self._pause_note(scope, ok=False, probe=probe, started=started)
                settled = True
            raise
        finally:
            if probe and not settled:
                state = self._pause_states.get(scope)
                if state is not None:
                    state.probing = False

    async def _get_page_chain(
        self,
        url: str,
        *,
        scope: str,
        backend: Sequence[BrowserBackendName] | None = None,
        cookies: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        wait_for: str | None = None,
        timeout: float | None = None,
        network_idle_timeout: float | None = None,
        proxy: str | None = None,
        failed_backends: list[str] | None = None,
        skip: Collection[BrowserBackendName] = (),
        solver_only: bool = False,
    ) -> BrowserPageResult:
        resolved = (BrowserBackendName.SOLVER,) if solver_only else self.resolve(backend)  # (fork)
        chain = tuple(name for name in resolved if name not in skip)
        if not chain:
            return None, RequestFailure(kind=FailureKind.UNEXPECTED, message="browser backend disabled")
        order = self._ordered(chain, scope)
        last_failure: RequestFailure | None = None
        blocked_html: str | None = None
        effective_timeout = timeout if timeout is not None else self._timeout_ms
        if not solver_only and self._corner is not None and self._corner.handles(scope):
            # (fork) 角落小窗管的来源: 小窗凭证直连 -> solver 过盾 -> 屏幕角落开小窗; 本机开不了窗 (非 Windows 等) 时照常走后端链.
            corner = self._corner
            early = await corner.fetch(
                url, scope=scope, cookies=cookies, timeout_ms=effective_timeout, proxy=proxy, allow_window=False
            )
            if early is not None:
                return self._corner_outcome(early, failed_backends)
            solver_tried = False
            if corner.can_open_window() and self._corner_solver_first(order):
                # 同来源只让一个请求先试 solver, 其余排队 (记入排队时间): 轮到时先看小窗凭证与跳过期, 不白等一趟 solver
                lock = self._corner_solver_locks.setdefault(scope, asyncio.Lock())
                with _queue_wait():
                    await lock.acquire()
                try:
                    early = await corner.fetch(
                        url, scope=scope, cookies=cookies, timeout_ms=effective_timeout, proxy=proxy, allow_window=False
                    )
                    if early is not None:
                        return self._corner_outcome(early, failed_backends)
                    if self._closed:
                        return None, RequestFailure(kind=FailureKind.UNEXPECTED, message="browser pool closed")
                    if self._corner_solver_due(scope):
                        solver_tried = True
                        html, failure = await self._call_backend(
                            BrowserBackendName.SOLVER,
                            url,
                            scope=scope,
                            cookies=cookies,
                            headers=headers,
                            wait_for=wait_for,
                            timeout=effective_timeout,
                            network_idle_timeout=network_idle_timeout,
                            proxy=proxy,
                        )
                        if is_selector_timeout(failure):
                            return html, failure
                        block = classify_block(html) if html is not None else None
                        if html is not None and block not in _FAILOVER_BLOCKS:
                            self._corner_solver_skip_until.pop(scope, None)
                            corner.resolved(scope)  # 不用开窗了: 清掉「等你确认」的横幅
                            return html, None
                        skip_s = CORNER_SOLVER_SKIP_S if _solver_blocked(block, failure) else CORNER_SOLVER_RETRY_S
                        self._corner_solver_skip_until[scope] = time.monotonic() + skip_s
                        logger.info(
                            "solver did not pass; falling back to corner window",
                            scope=scope,
                            reason=str(block) if block is not None else None,
                            error=failure.message if failure is not None else None,
                            skip_solver_s=round(skip_s),
                        )
                        if failed_backends is not None:
                            failed_backends.append(str(BrowserBackendName.SOLVER))
                        if html is not None:
                            blocked_html = html
                        else:
                            last_failure = failure
                finally:
                    lock.release()
            corner_result = await corner.fetch(
                url, scope=scope, cookies=cookies, timeout_ms=effective_timeout, proxy=proxy
            )
            if corner_result is not None:
                return self._corner_outcome(corner_result, failed_backends)
            if solver_tried:
                order = tuple(name for name in order if name is not BrowserBackendName.SOLVER)
        for index, name in enumerate(order):
            if self._closed:
                return None, RequestFailure(kind=FailureKind.UNEXPECTED, message="browser pool closed")
            html, failure = await self._call_backend(
                name,
                url,
                scope=scope,
                cookies=cookies,
                headers=headers,
                wait_for=wait_for,
                timeout=effective_timeout,
                network_idle_timeout=network_idle_timeout,
                proxy=proxy,
            )
            if is_selector_timeout(failure):
                return html, failure
            block = classify_block(html) if html is not None else None
            if html is not None and block not in _FAILOVER_BLOCKS:
                if self._preferred.get(scope) is not name:
                    logger.info("browser backend selected", scope=scope, backend=str(name))
                self._preferred[scope] = name
                return html, None
            if failed_backends is not None:
                failed_backends.append(str(name))
            if html is not None:
                blocked_html = html
            else:
                last_failure = failure
            if index + 1 < len(order):
                logger.warning(
                    "browser backend failed; trying next",
                    scope=scope,
                    backend=str(name),
                    next=str(order[index + 1]),
                    reason=str(block) if block is not None else None,
                    error=failure.message if failure is not None else None,
                )
        # 全部失败: 拿到过拦截页正文就交还正文, 由 ``HttpClient`` 按正文归类; 否则交还最后一个失败.
        if blocked_html is not None:
            return blocked_html, None
        return None, last_failure

    async def post_form(
        self,
        url: str,
        *,
        data: Mapping[str, str],
        cookies: Mapping[str, str] | None = None,
        timeout: float | None = None,
        proxy: str | None = None,
        scope: str | None = None,  # (fork) JavLibrary 状态同步: 直连 POST 复用 clearance 的站点范围
        confirm: Callable[[], Awaitable[bool]] | None = None,  # (fork) 真正发出前核一次, 假则抛 ``SendWithdrawn``
    ) -> FormPostResult:
        """经 solver 提交表单 (站点前有 Cloudflare 时直连 POST 会 403); 只有 solver 支持 POST, 本地浏览器后端不提供.

        没配 solver 地址抛 ``SourceError(CRAWLER_UNAVAILABLE)``, 消息写明要配的设置; 池已关闭同理.
        """
        if not self._solver_url:
            raise SourceError(
                FailureReason.CRAWLER_UNAVAILABLE,
                url=url,
                detail="solver not configured (network.browser.solver_url): form POST needs a solver",
            )
        if self._closed:
            # (fork)
            raise RequestError(url, RequestFailure(kind=FailureKind.UNEXPECTED, message="browser pool closed"))
        backend = self._instance(BrowserBackendName.SOLVER)
        if not isinstance(backend, SolverBackend):
            raise SourceError(FailureReason.CRAWLER_UNAVAILABLE, url=url, detail="solver backend unavailable")
        return await backend.post_form(
            url,
            # (fork)
            data=data,
            cookies=cookies,
            # (fork)
            timeout=timeout if timeout is not None else self._timeout_ms,
            proxy=proxy,
            scope=scope,  # (fork) JavLibrary 状态同步
            confirm=confirm,  # (fork)
        )

    def _use_paid_permit(self) -> bool:
        """(fork) 当前 ``WebClient`` 上调用方取过的许可还能不能顶这一次请求 (测试替身没有这个方法时能)."""
        from .http import WebClient  # 函数内导入: ``http`` 经代理池回到本模块所在的导入链, 顶层导入会成环

        web = self._web
        return web.use_paid_permit() if isinstance(web, WebClient) else True

    async def _call_backend(
        self,
        name: BrowserBackendName,
        url: str,
        *,
        scope: str,
        cookies: Mapping[str, str] | None,
        headers: Mapping[str, str] | None,
        wait_for: str | None,
        timeout: float,
        network_idle_timeout: float | None,
        proxy: str | None,
    ) -> BrowserPageResult:
        """调一个后端取页; 后端抛的异常转成失败 (不让一个引擎的错误打断整条链)."""
        try:
            return await self._instance(name).get_page(
                url,
                scope=scope,
                cookies=cookies,
                headers=headers,
                wait_for=wait_for,
                timeout=timeout,
                network_idle_timeout=network_idle_timeout,
                proxy=proxy,
            )
        except SourceError as exc:  # (fork) Q412: 账号停用 / 预算用完是「跳过」, 不当引擎出错
            if exc.detail in SKIP_DETAILS:
                raise
            logger.error("browser backend raised", scope=scope, backend=str(name), error=str(exc))
            return None, RequestFailure(
                kind=FailureKind.UNEXPECTED, message=f"browser backend error: {type(exc).__name__}: {exc}"
            )
        except Exception as exc:
            logger.error("browser backend raised", scope=scope, backend=str(name), error=str(exc))
            return None, RequestFailure(
                kind=FailureKind.UNEXPECTED, message=f"browser backend error: {type(exc).__name__}: {exc}"
            )

    def _corner_solver_first(self, order: Sequence[BrowserBackendName]) -> bool:
        """(fork) 小窗管的来源开窗前要不要先试 solver: 链里有 solver 且配了地址."""
        return BrowserBackendName.SOLVER in order and bool(self._solver_url)

    def _corner_solver_due(self, scope: str) -> bool:
        """(fork) 不在 solver 没过后的跳过期里."""
        return time.monotonic() >= self._corner_solver_skip_until.get(scope, 0.0)

    @staticmethod
    def _corner_outcome(
        result: tuple[str | None, RequestFailure | None], failed_backends: list[str] | None
    ) -> BrowserPageResult:
        corner_html, corner_failure = result
        if corner_html is not None and classify_block(corner_html) not in _FAILOVER_BLOCKS:
            return corner_html, None
        if failed_backends is not None:
            failed_backends.append("corner")
        return corner_html, corner_failure

    def _ordered(self, chain: tuple[BrowserBackendName, ...], scope: str) -> tuple[BrowserBackendName, ...]:
        preferred = self._preferred.get(scope)
        if preferred is None or preferred not in chain or chain[0] is preferred:
            return chain
        return (preferred, *(name for name in chain if name is not preferred))

    def _instance(self, name: BrowserBackendName) -> BrowserBackend:
        instance = self._instances.get(name)
        if instance is None:
            instance = self._create(name)
            self._instances[name] = instance
        return instance

    def _create(self, name: BrowserBackendName) -> BrowserBackend:
        match name:
            case BrowserBackendName.PATCHRIGHT:
                return PatchrightBackend(proxy=None, default_timeout=self._timeout_ms)  # (fork, Q588 ①) 过盾直连
            case BrowserBackendName.CAMOUFOX:
                return CamoufoxBackend(proxy=None, default_timeout=self._timeout_ms)  # (fork, Q588 ①)
            case BrowserBackendName.BSK:
                return BskBackend(bsk_path=self._bsk_path, default_timeout=self._timeout_ms)
            case BrowserBackendName.SOLVER:
                return SolverBackend(
                    web_provider=lambda: self._web,
                    url=self._solver_url,
                    default_timeout=self._timeout_ms,
                    concurrency=self._solver_concurrency,
                    reuse_clearance=self._solver_reuse_clearance,
                    reuse_proxy=self._solver_reuse_proxy,
                    # 直连复用与 WebClient 共用同一套按 host 限速; 取当前实例, 热重建后随 rebind_web_client 更新.
                    acquire=lambda url: self._web.acquire(url),
                    covered=self._use_paid_permit,  # (fork)
                    clearance_store=self._clearance_store,  # (fork)
                    fresh_session_scopes=self._solver_fresh_session_scopes,  # (fork)
                    warmup_urls=self._solver_warmup_urls,  # (fork)
                    loopback_proxy_skip_scopes=self._solver_loopback_proxy_skip_scopes,  # (fork)
                )
            case _:
                raise ValueError(f"unsupported browser backend: {name}")

    async def close(self) -> None:
        self._closed = True
        # (fork)
        if self._corner is not None:
            await self._corner.close()
        instances = list(self._instances.values())
        self._instances.clear()
        for instance in instances:
            await instance.close()


class _ChallengeUnresolved(Exception):
    """导航结束仍在挑战页: 由 ``_LocalBackend`` 转成带原因的失败."""


class _BackendClosed(Exception):
    """后端已关闭: 拒绝重新启动引擎."""


class _PageUnreadable(Exception):
    """等待期内未读到任何正文: 页面崩溃或已关闭, 与挑战未解决区分."""

    def __init__(self, error: BaseException | None) -> None:
        super().__init__(str(error) if error is not None else "page content unreadable")
        self.error = error


_WaitUntil = Literal["commit", "domcontentloaded", "load", "networkidle"]


class _Cookie(TypedDict, total=False):
    """playwright 系 ``SetCookieParam`` 的结构镜像.

    引擎是可选依赖, 协议不能直接引用其类型; 字段须与引擎定义保持一致才能结构匹配.
    """

    name: str
    value: str
    url: str | None
    domain: str | None
    path: str | None
    expires: float | None
    httpOnly: bool | None
    secure: bool | None
    sameSite: Literal["Lax", "None", "Strict"] | None
    partitionKey: str | None


class _PageLike(Protocol):
    """``_LocalBackend`` 使用的页面能力: 导航, 读取正文与等待选择器."""

    async def goto(self, url: str, *, timeout: float, wait_until: _WaitUntil) -> object: ...

    async def content(self) -> str: ...

    async def wait_for_load_state(
        self, state: Literal["load", "domcontentloaded", "networkidle"], *, timeout: float
    ) -> object: ...

    async def wait_for_selector(self, selector: str, *, timeout: float) -> object: ...

    async def close(self) -> None: ...


class _ContextLike(Protocol):
    """``_LocalBackend`` 使用的 context 能力: 注入 cookie / 请求头, 创建页面."""

    async def add_cookies(self, cookies: Sequence[_Cookie]) -> None: ...

    async def set_extra_http_headers(self, headers: dict[str, str]) -> None: ...

    async def new_page(self) -> _PageLike: ...

    # (fork)
    async def close(self) -> None: ...


class _BrowserLike(Protocol):
    """``_LocalBackend`` 使用的浏览器能力: 按来源创建独立 context."""

    # (fork)
    async def new_context(self, *, proxy: PlaywrightProxy | None = None) -> _ContextLike: ...


class _LocalBackend(ABC):
    """playwright 系本地引擎共用: 会话复用, 挑战等待, 并发与空闲释放.

    每个来源一个 context: 同一来源的连续请求复用 clearance; 不同来源互不污染 cookie.
    返回给调用方的正文仍由 ``HttpClient`` 二次分类, 这里只等待挑战消解.
    """

    def __init__(self, *, proxy: str | None, default_timeout: float, idle_timeout: float = _IDLE_TIMEOUT_S) -> None:
        self._proxy = proxy
        self._default_timeout = default_timeout
        self._idle_timeout = idle_timeout
        self._stack: AsyncExitStack | None = None
        self._browser: _BrowserLike | None = None
        # (fork)
        # 来源 -> (创建 context 时的站点代理, context); 站点代理变化时重建该来源的 context.
        self._contexts: dict[str, tuple[str | None, _ContextLike]] = {}
        self._semaphore = asyncio.Semaphore(_MAX_CONCURRENCY)
        self._launch_lock = asyncio.Lock()
        self._context_lock = asyncio.Lock()  # (fork) Q412: 同一来源并发首个请求只建一个 context
        self._active = 0
        self._idle_gen = 0
        self._idle_task: asyncio.Task[None] | None = None
        self._closed = False

    @abstractmethod
    async def _launch(self, stack: AsyncExitStack) -> _BrowserLike:
        """启动浏览器, 并把退出清理压入 ``stack``."""

    async def get_page(
        self,
        url: str,
        *,
        scope: str,
        cookies: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        wait_for: str | None = None,
        timeout: float | None = None,
        network_idle_timeout: float | None = None,
        # (fork)
        proxy: str | None = None,
    ) -> BrowserPageResult:
        effective = timeout if timeout is not None else self._default_timeout
        self._active += 1
        self._schedule_idle()
        try:
            async with _queued(self._semaphore):  # (fork) 等信号量记入排队时间
                return await self._fetch(
                    url,
                    scope=scope,
                    cookies=cookies,
                    headers=headers,
                    wait_for=wait_for,
                    timeout=effective,
                    network_idle_timeout=network_idle_timeout,
                    # (fork)
                    proxy=proxy,
                )
        finally:
            self._active -= 1

    async def _fetch(
        self,
        url: str,
        *,
        scope: str,
        cookies: Mapping[str, str] | None,
        headers: Mapping[str, str] | None,
        wait_for: str | None,
        timeout: float,
        network_idle_timeout: float | None,
        # (fork)
        proxy: str | None,
    ) -> BrowserPageResult:
        page: _PageLike | None = None
        try:
            # (fork)
            context = await self._context(scope, proxy)
            # 引擎启动 (含 camoufox 首次下载) 不计入单次渲染时限.
            deadline = time.monotonic() + timeout / 1000
            if cookies:
                context_cookies: list[_Cookie] = [
                    {"name": name, "value": value, "url": url} for name, value in cookies.items()
                ]
                await context.add_cookies(context_cookies)
            if headers:
                await context.set_extra_http_headers(dict(headers))
            page = await context.new_page()
            await page.goto(url, timeout=timeout, wait_until="domcontentloaded")
            content = await self._settle_challenge(page, deadline)
            if network_idle_timeout is not None:
                content = await self._idle_content(page, content, network_idle_timeout, deadline)
            if wait_for is not None:
                remaining = max(1.0, (deadline - time.monotonic()) * 1000)
                # (fork)
                try:
                    await page.wait_for_selector(wait_for, timeout=remaining)
                except Exception as exc:
                    if not _is_timeout(exc):
                        raise
                    return None, RequestFailure(kind=FailureKind.TIMEOUT, message=f"{_SELECTOR_TIMEOUT}: {wait_for}")
                content = await page.content()
            return content, None
        except _BackendClosed:
            return None, RequestFailure(kind=FailureKind.UNEXPECTED, message="browser backend closed")
        except _PageUnreadable as exc:
            if exc.error is not None and _is_timeout(exc.error):
                return None, RequestFailure(kind=FailureKind.TIMEOUT, message=f"browser page unreadable: {url}")
            detail = "unknown" if exc.error is None else f"{type(exc.error).__name__}: {exc.error}"
            logger.error("browser page unreadable", url=url, error=detail)
            return None, RequestFailure(kind=FailureKind.UNEXPECTED, message=f"browser page unreadable: {detail}")
        except _ChallengeUnresolved:
            return None, RequestFailure(
                kind=FailureKind.UNEXPECTED,
                message=f"cloudflare challenge not resolved: {url}",
                reason=FailureReason.CLOUDFLARE_CHALLENGE,
            )
        except Exception as exc:
            if _is_timeout(exc):
                return None, RequestFailure(kind=FailureKind.TIMEOUT, message=f"browser timeout: {url}")
            logger.error("browser page fetch failed", url=url, error=str(exc))
            return None, RequestFailure(
                kind=FailureKind.UNEXPECTED,
                message=f"browser error: {type(exc).__name__}: {exc}",
            )
        finally:
            if page is not None:
                try:
                    await page.close()
                except Exception as exc:
                    logger.debug("browser page close failed (ignored)", url=url, error=str(exc))

    async def _idle_content(self, page: _PageLike, settled: str, timeout_ms: float, deadline: float) -> str:
        """等网络静默到上限再读正文; 挑战页与长轮询不会 idle, 到点按当前正文继续.

        ``wait_for_load_state`` 判的是当前状态, 已静默立即返回, 所以放在挑战消解之后不会空等.
        静默期间可能发生导航, 重读撞上框架重建时沿用已消解挑战的正文, 不把整次渲染判死.
        """
        budget = min(timeout_ms, _remaining_ms(deadline))
        if budget > 0:
            try:
                await page.wait_for_load_state("networkidle", timeout=budget)
            except Exception as exc:
                if _is_timeout(exc):
                    logger.debug("network idle wait timed out", timeout_ms=budget)
                else:
                    logger.warning("network idle wait failed", error=str(exc))
        try:
            return await page.content()
        except Exception as exc:
            logger.debug("content reread after idle failed; keep settled content", error=str(exc))
            return settled

    async def _settle_challenge(self, page: _PageLike, deadline: float) -> str:
        """轮询正文直到挑战消解; 超时抛 ``_ChallengeUnresolved`` 或 ``_PageUnreadable``.

        导航瞬间读正文可能撞上框架重建; 读失败不视为空页, 计入等待直到超时.
        整个等待期一次都没读到正文时抛 ``_PageUnreadable``, 页面崩溃不误报为挑战未解决.
        """
        read_ok = False
        last_error: BaseException | None = None
        while True:
            try:
                content: str | None = await page.content()
            except Exception as exc:
                content = None
                last_error = exc
            else:
                read_ok = True
            if content is not None and classify_block(content) is not FailureReason.CLOUDFLARE_CHALLENGE:
                return content
            if time.monotonic() >= deadline:
                if not read_ok:
                    raise _PageUnreadable(last_error)
                raise _ChallengeUnresolved
            await asyncio.sleep(_CHALLENGE_POLL_S)

    async def _ensure_browser(self) -> _BrowserLike:
        browser = self._browser
        if browser is not None:
            return browser
        async with self._launch_lock:
            if self._closed:
                raise _BackendClosed
            browser = self._browser
            if browser is None:
                stack = AsyncExitStack()
                try:
                    browser = await self._launch(stack)
                except BaseException:
                    await stack.aclose()
                    raise
                self._browser = browser
                self._stack = stack
        return browser

    async def _context(self, scope: str, proxy: str | None) -> _ContextLike:
        """来源的 context; 站点代理与创建时不同则关闭旧 context 重建 (``None`` 沿用浏览器启动时的全局代理)."""
        async with self._context_lock:  # (fork) Q412
            cached = self._contexts.get(scope)
            if cached is not None and cached[0] == proxy:
                return cached[1]
            browser = await self._ensure_browser()
            # (fork)
            context = await browser.new_context(proxy=playwright_proxy(proxy) if proxy else None)
            self._contexts[scope] = (proxy, context)
        if cached is not None:
            try:
                await cached[1].close()
            except Exception as exc:
                logger.debug("browser context close failed (ignored)", scope=scope, error=str(exc))
        return context

    def _schedule_idle(self) -> None:
        if self._idle_timeout <= 0:
            return
        self._idle_gen += 1
        self._idle_task = asyncio.create_task(self._idle_close(self._idle_gen))

    async def _idle_close(self, gen: int) -> None:
        """代际替代取消: 已有请求时重新计时, 关闭途中被越过不会中断退出清理."""
        await asyncio.sleep(self._idle_timeout)
        if gen != self._idle_gen:
            return
        if self._active:
            self._schedule_idle()
            return
        await self._close_browser()

    async def _close_browser(self, *, force: bool = False) -> None:
        async with self._launch_lock:
            if self._active and not force:
                return
            self._contexts.clear()
            stack, self._stack = self._stack, None
            self._browser = None
            if stack is not None:
                await stack.aclose()

    async def close(self) -> None:
        self._closed = True
        self._idle_gen += 1
        task, self._idle_task = self._idle_task, None
        await self._close_browser(force=True)
        # 释放完成后取消残留的休眠任务; cleanup 只在锁内进行, 此刻不可能被打断.
        if task is not None and not task.done():
            task.cancel()


class PatchrightBackend(_LocalBackend):
    """patchright 驱动的系统 Chrome; ``AMANE_SHOW_BROWSER`` 置位时强制有头."""

    async def _launch(self, stack: AsyncExitStack) -> _BrowserLike:
        from patchright.async_api import async_playwright

        playwright = await stack.enter_async_context(async_playwright())
        browser = await playwright.chromium.launch(
            channel="chrome",
            headless=os.getenv("AMANE_SHOW_BROWSER") is None,
            args=["--disable-blink-features=AutomationControlled"],
            # (fork)
            proxy=playwright_proxy(self._proxy) if self._proxy else None,
        )
        stack.push_async_callback(browser.close)
        return browser


class _CamoufoxOptions(TypedDict):
    """``AsyncCamoufox`` 的启动参数."""

    headless: bool
    humanize: bool
    locale: str
    # (fork)
    proxy: NotRequired[PlaywrightProxy]


class CamoufoxBackend(_LocalBackend):
    """stealth Firefox; 浏览器二进制在首次启动时下载."""

    async def _launch(self, stack: AsyncExitStack) -> _BrowserLike:
        from camoufox.async_api import AsyncCamoufox
        from playwright.async_api import Browser

        options: _CamoufoxOptions = {
            "headless": os.getenv("AMANE_SHOW_BROWSER") is None,
            "humanize": True,
            "locale": "ja-JP",
        }
        if self._proxy:
            # (fork)
            options["proxy"] = playwright_proxy(self._proxy)
        browser = await stack.enter_async_context(AsyncCamoufox(**options))
        # 未启用 persistent_context, 返回值必为 Browser.
        if not isinstance(browser, Browser):
            raise RuntimeError("camoufox persistent context is not supported")
        return browser


class SolverBackend:
    # (fork)
    """FlareSolverr 兼容服务: HTML 取自 ``solution.response``, 会话按来源复用且同会话串行.

    页面渲染只用 ``request.get`` (表单提交见 ``post_form``, ``request.post``, 不用会话); 请求头与选择器等待由 solver 自行决定, (fork)
    因此 ``headers`` / ``wait_for`` 不参与转发 (本地后端支持).

    服务拒绝建会话时 (不支持会话命令, 如 trawl 1.x; 或会话数已满, 如 trawl 2.x 默认 4 个),
    该来源改为不带会话请求: 这类服务自带验证结果缓存, 不依赖会话复用 clearance.
    """

    def __init__(
        self,
        *,
        web_provider: Callable[[], WebClient],
        url: str,
        default_timeout: float,
        concurrency: int = _SOLVER_DEFAULT_CONCURRENCY,
        reuse_clearance: bool = False,
        reuse_proxy: str | None = None,
        clearance_fetcher: Callable[
            [str, str, Mapping[str, str], str, str | None, float],
            Awaitable[tuple[int, str] | tuple[int, str, str | None]],
        ]
        | None = None,
        clearance_poster: Callable[..., Awaitable[tuple[int, str]]]
        | None = None,  # (fork) 直连 POST 的发送函数 (测试替身)
        acquire: Callable[[str], Awaitable[None]] | None = None,
        covered: Callable[[], bool] | None = None,  # (fork) 见 ``WebClient.use_paid_permit``
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        clearance_store: ClearanceStore | None = None,  # (fork) 打开了跨重启保留的来源见它; 其余来源只在内存
        fresh_session_scopes: frozenset[str] = frozenset(),  # (fork) 失败后换会话、两次送 solver 隔开的来源
        warmup_urls: Mapping[str, str] | None = None,  # (fork) 来源 -> 先送 solver 过盾的那一页
        loopback_proxy_skip_scopes: frozenset[str] = frozenset(),  # (fork) 回环站点代理不传给远端 solver 的来源
    ) -> None:
        self._monotonic = monotonic
        self._warmup_urls = dict(warmup_urls or {})
        self._loopback_proxy_skip_scopes = loopback_proxy_skip_scopes
        self._fresh_session_scopes = fresh_session_scopes
        self._solver_failed_at: dict[
            str, float
        ] = {}  # (fork) 来源 -> 上一次 solver 取页失败的时刻 (成功即清; 只记上面这些来源)
        self._session_names: dict[str, str] = {}  # (fork) 来源 -> 换过之后的会话名; 没换过的就是来源名
        self._stale_sessions: dict[str, str] = {}  # (fork) 还没销毁成功的旧会话名 -> 来源
        self._clearance_poster = clearance_poster or _curl_clearance_post  # (fork) JavLibrary 状态同步
        self._acquire = acquire
        self._covered = covered
        self._sleep = sleep
        self._reuse_clearance = reuse_clearance
        self._reuse_proxy = reuse_proxy or None
        self._clearance_fetcher = clearance_fetcher or _curl_clearance_fetch
        self._clearances: dict[str, _Clearance] = {}
        self._store = clearance_store if reuse_clearance else None  # (fork)
        if self._store is not None:
            for scope, (stored, age) in self._store.load(_CLEARANCE_MAX_AGE_S).items():
                self._clearances[scope] = _Clearance(
                    stored.cookies, stored.user_agent, monotonic() - age, stored.expires_at
                )
        self._clearance_quick_failures: dict[str, int] = {}
        self._clearance_disabled: dict[str, float] = {}  # 来源 -> 冷却到期时刻 (monotonic)
        # (fork) 页面以外的直连 (图片下载) 单独计数与冷却: 图片被拒不影响取页面复用过盾记录
        self._direct_failures: dict[str, int] = {}
        self._direct_disabled: dict[str, float] = {}
        self._web_provider = web_provider
        self._url = url.rstrip("/")
        self._default_timeout = default_timeout
        self._sessions: set[str] = set()
        # (fork)
        # 会话创建时的站点代理; 代理变化后旧会话的出口不再对应, 须销毁重建.
        self._session_proxy: dict[str, str | None] = {}
        # 服务拒绝建会话的来源: 之后不带会话请求, 也不再尝试建会话.
        self._sessionless: set[str] = set()
        self._semaphore = asyncio.Semaphore(max(1, concurrency))
        self._scope_locks: dict[str, asyncio.Lock] = {}
        self._lock = asyncio.Lock()
        self._closed = False

    def has_clearance(self, scope: str) -> bool:
        return self._reuse_clearance and scope in self._clearances and not self._reuse_disabled(scope)

    # (fork) 页面以外的直连 (图片下载) 借用同一份过盾记录, 见 ``net.clearance_gate``
    def direct_reuse_allowed(self, scope: str) -> bool:
        """现在许不许图片直连借用过盾记录: 设置开着, 取页面与图片两个熔断都不在冷却中. 不许时也不必去过盾."""
        if not self._reuse_clearance or self._reuse_disabled(scope):
            return False
        until = self._direct_disabled.get(scope)
        if until is None:
            return True
        if self._monotonic() < until:
            return False
        del self._direct_disabled[scope]
        self._direct_failures[scope] = _CLEARANCE_BREAKER_LIMIT - 1
        return True

    def direct_access(self, scope: str, url: str, proxy: str | None) -> DirectAccess | None:
        clearance = self._clearances.get(scope) if self.direct_reuse_allowed(scope) else None
        host = urlsplit(url).hostname
        if clearance is None or not host:
            return None
        impersonate = clearance_impersonate(clearance.user_agent)
        cookies = {c["name"]: c["value"] for c in filter_clearance_cookies(clearance.cookies, host)}
        if impersonate is None or not cookies:
            return None
        return DirectAccess(cookies, clearance.user_agent, impersonate, proxy or self._reuse_proxy, clearance)

    def direct_access_ok(self, scope: str, access: DirectAccess) -> None:
        if isinstance(access.token, _Clearance):
            access.token.reused = True
            self._clearance_quick_failures.pop(scope, None)
            self._direct_failures.pop(scope, None)

    def direct_access_rejected(self, scope: str, access: DirectAccess, reason: str) -> None:
        clearance = access.token
        if not isinstance(clearance, _Clearance):
            return
        current = self._clearances.get(scope) is clearance
        self._drop_clearance(scope, clearance, reason, count=False)
        if not current or self._expired(clearance):
            return
        failures = self._direct_failures.get(scope, 0) + 1
        self._direct_failures[scope] = failures
        if failures >= _CLEARANCE_BREAKER_LIMIT:
            self._direct_disabled[scope] = self._monotonic() + _CLEARANCE_BREAKER_COOLDOWN_S
            logger.warning("direct downloads with clearance paused for scope", scope=scope, failures=failures)

    async def get_page(
        self,
        url: str,
        *,
        scope: str,
        cookies: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        wait_for: str | None = None,
        timeout: float | None = None,
        network_idle_timeout: float | None = None,
        # (fork)
        proxy: str | None = None,
    ) -> BrowserPageResult:
        if wait_for is not None or network_idle_timeout is not None:
            logger.debug("solver ignores wait_for and network idle timeout", scope=scope)
        effective = timeout if timeout is not None else self._default_timeout
        if (  # (fork) 远端 solver 够不着本机回环代理: 过盾与复用都不带它, 两者同一出口
            proxy and scope in self._loopback_proxy_skip_scopes and _is_loopback(proxy) and not _is_loopback(self._url)
        ):
            proxy = None
        first = [True]  # (fork) Q412: 本页第一个站点请求算在调用方已取的许可上, 之后每个请求各取一个
        paid = _current_render_exit()  # (fork, Q485) 调用方那一个许可是按哪个出口取的

        async def take() -> None:
            if first[0]:
                first[0] = False
                covered = self._covered is None or self._covered()
                # (fork, Q485) 实际出口和调用方取许可时记的不一样: 那一个许可记在别的桶上, 这里照实际出口另取
                if covered and (paid is None or _current_render_exit() == paid):
                    return
            if self._acquire is not None:
                await self._acquire(url)

        tried = self._clearances.get(scope)  # 本请求已试过的 clearance (没有则为 None)
        reused, _ = await self._try_reuse_clearance(url, scope, effective, cookies, proxy, take=take)
        if reused is not None:
            logger.info("solver clearance reused", scope=scope)  # (fork) 正常日志: 看得出每页是直连复用还是过盾
            return reused, None
        # 加锁顺序固定: scope 锁 -> 全局信号量 -> _lock (会话创建). 先拿 scope 锁, 同来源排队的请求
        # 就不会各自占着信号量干等, 饿死别的来源.
        lock = self._lock_for(scope)
        # 已确认不支持会话的来源不依赖会话标签, 不必同 scope 串行; 其余来源持锁直到确认会话状态.
        fresh = scope in self._fresh_session_scopes  # (fork) 要隔开重试的来源即使没有会话也串行
        held = fresh or scope not in self._sessionless
        if held:
            with _queue_wait():  # (fork) 等 scope 锁记入排队时间 (不计入第三段取回时限)
                await lock.acquire()
        try:
            # (fork) 在拿全局信号量之前等, 不挡别的来源; 排队期间别的请求记下了新 clearance 的直接去复用, 不等.
            if fresh and not (self.has_clearance(scope) and self._clearances.get(scope) is not tried):
                await self._space_out(scope)
            async with _queued(self._semaphore):  # (fork) 等全局信号量同上
                current = self._clearances.get(scope)
                if current is not None and current is not tried:
                    # 排队期间别的请求已记下 / 刷新 clearance (含首批并发时原本没有的): 再试一次复用 (仅一次, 不循环),
                    # 免得一窝蜂都去打 solver.
                    # 持有信号量时不睡 429 等待.
                    reused, _ = await self._try_reuse_clearance(
                        url, scope, effective, cookies, proxy, take=take, retry_429=False
                    )
                    if reused is not None:
                        logger.info("solver clearance reused", scope=scope, after_queue=True)  # (fork)
                        return reused, None
                try:
                    session = await self._ensure_session(scope, proxy)
                except RequestError as exc:
                    return None, exc.failure or RequestFailure(kind=FailureKind.UNEXPECTED, message=exc.message)
                if held and not fresh and session is None and scope in self._sessionless:
                    # 探测刚确认不支持会话 (或排队期间别人已确认): 本次请求起不再占用 scope 锁.
                    lock.release()
                    held = False
                failed = True  # (fork) 被取消或抛错也按失败隔开
                try:
                    with self._exit_of(proxy):  # (fork, Q485)
                        html, failure = await self._fetch_via_solver(
                            url, scope, session, effective, cookies, proxy, take
                        )
                    failed = _unusable_page(html, failure) is not None
                finally:
                    if fresh:  # (fork)
                        if failed:
                            self._solver_failed_at[scope] = self._monotonic()
                        else:
                            self._solver_failed_at.pop(scope, None)
            if fresh:  # (fork) 信号量已放开, scope 锁还拿着
                await self._reset_failed_session(scope, html, failure)
            return html, failure
        finally:
            if held:
                lock.release()

    async def _fetch_via_solver(
        self,
        url: str,
        scope: str,
        session: str | None,
        effective: float,
        cookies: Mapping[str, str] | None,
        proxy: str | None,
        take: Callable[[], Awaitable[None]],
    ) -> BrowserPageResult:
        """(fork) 送 solver 取页. 声明了 warmup 页且手里没有 clearance 的来源: 先让 solver 打开那一页过盾, 再直连取 ``url``.

        warmup 没成就按这次 solver 失败返回, 不接着送 ``url`` (免得连发); warmup 过了但没拿到 clearance 或直连取不到, 照旧把
        ``url`` 送 solver. warmup 页只为拿 cookie, 正文不交给调用方.
        """
        warmup = self._warmup_urls.get(scope)
        if (
            warmup is not None
            and warmup != url
            and self._reuse_clearance
            and not self._reuse_disabled(scope)
            and scope not in self._clearances  # 还在的 clearance 只是这一页直连取不到 (404 等): 直接送 solver
        ):
            html, failure = await self._fetch(warmup, scope, session, effective, None, proxy, take)
            why = _unusable_page(html, failure)
            ok = failure is None and why is None
            logger.info("solver warmup", scope=scope, result="ok" if ok else "failed")
            if not ok:
                return None, failure or RequestFailure(kind=FailureKind.UNEXPECTED, message=f"solver warmup: {why}")
            reused, _ = await self._try_reuse_clearance(
                url, scope, effective, cookies, proxy, take=take, retry_429=False
            )
            if reused is not None:
                logger.info("solver clearance reused", scope=scope, after_warmup=True)
                return reused, None
        return await self._fetch(url, scope, session, effective, cookies, proxy, take)

    async def _space_out(self, scope: str) -> None:
        """(fork) 本来源上一次 solver 取页失败不足 ``_SOLVER_REVERIFY_INTERVAL_S`` 就等够; 记作排队时间."""
        failed_at = self._solver_failed_at.get(scope)
        if failed_at is None:
            return
        wait = failed_at + _SOLVER_REVERIFY_INTERVAL_S - self._monotonic()
        if wait > 0:
            with _queue_wait():
                await self._sleep(wait)

    async def _reset_failed_session(self, scope: str, html: str | None, failure: RequestFailure | None) -> None:
        """(fork) 这次没取到可用页面: 换掉本来源的 solver 会话, 下一次请求用新名字新建."""
        why = _unusable_page(html, failure)
        if why is None or self._closed:
            return
        if scope not in self._sessions:  # 这次没带会话: 只补销毁欠着的旧会话
            await self._destroy_stale_sessions()
            return
        logger.info("solver session reset", scope=scope, why=why)
        await self._retire_session(scope)

    def _session_name(self, scope: str) -> str:
        return self._session_names.get(scope, scope)

    async def _retire_session(self, scope: str) -> None:
        """丢掉本来源当前的会话并销毁.

        (fork) 要隔开重试的来源换新名字: 销毁不掉时远端那个卡住的会话还在, 同名 ``sessions.create`` 会回 ok 接着用它.
        """
        self._sessions.discard(scope)
        self._session_proxy.pop(scope, None)
        if scope not in self._fresh_session_scopes:
            await self._destroy_session(scope, scope)
            return
        # 先换名并记下旧名再发销毁: 中途超时、抛错或任务被取消都不会回到旧名, 旧名留到下次再销毁.
        self._stale_sessions[self._session_name(scope)] = scope
        self._session_names[scope] = f"{scope}-{next(_SESSION_SERIAL)}"
        await self._destroy_stale_sessions()

    async def _destroy_stale_sessions(self) -> None:
        """(fork) 销毁欠着的旧会话; 不成的留着下次再试."""

        async def destroy(name: str, scope: str) -> None:
            if await self._destroy_session(scope, name):
                self._stale_sessions.pop(name, None)

        await asyncio.gather(*(destroy(name, scope) for name, scope in list(self._stale_sessions.items())))

    async def _fetch(
        self,
        url: str,
        scope: str,
        session: str | None,
        effective: float,
        cookies: Mapping[str, str] | None,
        proxy: str | None,
        take: Callable[[], Awaitable[None]],
    ) -> BrowserPageResult:
        await take()  # (fork) Q412: solver 浏览器向站点发的请求也占限速许可
        try:
            data = await self._request_get(url, session, effective, cookies, proxy)
        except RequestError as exc:
            return None, exc.failure or RequestFailure(kind=FailureKind.UNEXPECTED, message=exc.message)
        if not _solver_ok(data):
            message = _solver_message(data)
            if session is not None and _is_missing_session(message):
                self._sessions.discard(scope)
                try:
                    session = await self._ensure_session(scope, proxy)
                    data = await self._request_get(url, session, effective, cookies, proxy)
                except RequestError as exc:
                    return None, exc.failure or RequestFailure(kind=FailureKind.UNEXPECTED, message=exc.message)
                if not _solver_ok(data):
                    return None, _solver_failure(_solver_message(data))
            else:
                return None, _solver_failure(message)

        solution = data.get("solution")
        if not isinstance(solution, dict):
            return None, RequestFailure(kind=FailureKind.UNEXPECTED, message="solver response has no solution")
        html = solution.get("response")
        if not isinstance(html, str):
            return None, RequestFailure(kind=FailureKind.UNEXPECTED, message="solver solution has no response")
        status = solution.get("status")  # (fork) 站点自己的状态码: 限速 / 质询 / 服务器错误不能当成功的页面交出去
        if isinstance(status, int) and (status in (403, 429) or 500 <= status < 600):
            return None, RequestFailure(
                kind=FailureKind.HTTP_STATUS,
                message=f"HTTP {status} via solver",
                status=status,
                body=html.encode("utf-8")[:_SOLVER_ERROR_BODY],
            )
        self._record_clearance(url, scope, solution)
        if cookies and classify_block(html) is FailureReason.AGE_VERIFICATION:
            # solver 的 ``request.get`` 不转发请求里的 cookie (12-15 实测): 带年龄确认 cookie 的站 (minnano 的 ``age_verified``) 第一次经 solver
            # 取到的是年龄确认页. 过盾后 clearance 已记下, 马上用它连同 cookie 直连重取一次 (之后的请求本来就走直连复用), 不把确认页当结果返回.
            again, _ = await self._try_reuse_clearance(
                url, scope, effective, cookies, proxy, take=take, retry_429=False
            )
            if again is not None:
                logger.debug("solver age gate page replaced by direct fetch with cookies", scope=scope)
                return again, None
        return html, None

    async def post_form(
        self,
        url: str,
        *,
        data: Mapping[str, str],
        cookies: Mapping[str, str] | None = None,
        timeout: float | None = None,
        proxy: str | None = None,
        scope: str | None = None,  # (fork) JavLibrary 状态同步: 直连 POST 复用 clearance 的站点范围
        confirm: Callable[[], Awaitable[bool]] | None = None,  # (fork) 真正发出前核一次, 假则抛 ``SendWithdrawn``
    ) -> FormPostResult:
        """表单 (``application/x-www-form-urlencoded``) 发往站点, 返回站点自己的状态与正文 (含 4xx / 5xx, 由调用方按业务判定).

        **带 cookie (登录态) 时不走 solver**: 12-15 实测, solver 的 ``request.get`` / ``request.post`` 都不转发请求里的 ``cookies``
        (带不带 domain / 放不放 Cookie 头都一样), 经它发出的写请求是未登录状态, 站点回 ``ERROR: -1``. 读页面能带上登录态,
        是因为 ``get_page`` 先走「复用 solver 的 cf_clearance 直连」(cookie 放在直连请求里). 因此带 cookie 的 POST 同样复用
        clearance 直连: 没有 clearance 先让 solver 打开站点首页拿一个; 直连被拦 (403 / 503 / 挑战页) 就作废 clearance, 重新拿一次.
        拿不到 clearance (复用被关 / 熔断 / solver 过不了盾) 抛 ``CRAWLER_UNAVAILABLE``, 不会发一个没有登录态的写请求.
        不带 cookie 时用 solver 的 ``request.post`` (不用会话). 服务端下发的 Set-Cookie 与读路径一致, 不回写会话.
        solver 出错 (连不上 / 业务状态非 ok / 缺 solution) 抛 ``RequestError``. cookie 值是凭据: 只放进请求, 日志与异常里不出现.
        """
        effective = timeout if timeout is not None else self._default_timeout
        if cookies:
            return await self._post_form_direct(
                url, data, cookies, effective, proxy, scope or urlsplit(url).hostname or url, confirm
            )
        return await self._post_form_via_solver(url, data, effective, proxy, confirm)

    def _exit_of(self, proxy: str | None) -> AbstractContextManager[None]:
        """(fork, Q485) 过盾服务取页的限速出口: 逐请求代理, 否则过盾复用代理; 两个都没有即直连 (和复用直连同一个桶)."""
        return _render_exit(proxy or self._reuse_proxy)

    async def _post_form_direct(
        self,
        url: str,
        data: Mapping[str, str],
        cookies: Mapping[str, str],
        timeout_ms: float,
        proxy: str | None,
        scope: str,
        confirm: Callable[[], Awaitable[bool]] | None,
    ) -> FormPostResult:
        parts = urlsplit(url)
        host = parts.hostname
        origin = f"{parts.scheme}://{parts.netloc}"
        body = urlencode(dict(data))
        headers = {
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Origin": origin,
            "Referer": f"{origin}/",
        }
        timeout_s = min(timeout_ms / 1000, _CLEARANCE_TIMEOUT_CAP_S)
        opened = False  # (fork) Q412: 开首页用掉了调用方的许可
        for attempt in range(2):
            clearance = (
                self._clearances.get(scope) if self._reuse_clearance and not self._reuse_disabled(scope) else None
            )
            if clearance is None and self._reuse_clearance and not self._reuse_disabled(scope):
                # 没有可复用的 clearance: 让 solver 打开站点首页过盾 (顺带记下 cf_clearance / UA), 登录 cookie 不经 solver.
                await self.get_page(f"{origin}/", scope=scope, timeout=timeout_ms, proxy=proxy)
                opened = True
                clearance = self._clearances.get(scope)
            impersonate = clearance_impersonate(clearance.user_agent) if clearance is not None else None
            if clearance is None or impersonate is None or not host:
                break
            merged = {c["name"]: c["value"] for c in filter_clearance_cookies(clearance.cookies, host)}
            # solver 过盾得到的 cf_clearance / __cf_bm 绑定它的 UA 与出口, 调用方导入的同名 cookie 不得覆盖.
            for name, value in cookies.items():
                merged.setdefault(name, value)
            actual = proxy or self._reuse_proxy
            paid = _current_render_exit()
            first = attempt == 0 and not opened  # 第一个请求算在调用方已取的许可上
            if first and self._covered is not None:
                self._covered()  # (fork, Q485) 用掉它: 之后的请求另取
            if self._acquire is not None and (not first or (paid is not None and paid != (actual,))):
                with _render_exit(actual):  # (fork, Q485) 直连复用实际走的出口
                    await self._acquire(url)
            if confirm is not None and not await confirm():  # (fork) 过盾与限速都等完了, 发出前核一次
                raise SendWithdrawn
            try:
                # (fork)
                status, text = await self._clearance_poster(
                    url, clearance.user_agent, merged, impersonate, proxy or self._reuse_proxy, timeout_s, body, headers
                )
            except Exception as exc:
                # 请求带着登录 cookie: 异常文字可能含请求细节, 日志只记异常类型名.
                self._drop_clearance(
                    scope,
                    clearance,
                    type(exc).__name__,
                    expected=isinstance(exc, CurlError | OSError | TimeoutError),
                )
                raise RequestError(
                    url,
                    RequestFailure(kind=FailureKind.UNEXPECTED, message=f"direct POST failed: {type(exc).__name__}"),
                ) from None
            block = classify_block(text) if text else None
            # 写请求只把挑战页 / 503 当 clearance 失效; 401 / 403 (没登录、被站点拒绝) 是站点对这次写的答复, 交回调用方
            # (网关的 WRITE_REJECTED 分支), 不作废 clearance、不计入熔断.
            if status == _POST_CLEARANCE_INVALID_STATUS or block in _FAILOVER_BLOCKS:
                self._drop_clearance(scope, clearance, f"POST status {status}" + (f", {block}" if block else ""))
                continue
            clearance.reused = True
            return FormPostResult(status=status, body=text)
        raise SourceError(
            FailureReason.CRAWLER_UNAVAILABLE,
            url=url,
            detail="login cookies cannot be sent through the solver, and no Cloudflare clearance could be reused for a direct POST",
        )

    async def _post_form_via_solver(
        self,
        url: str,
        data: Mapping[str, str],
        effective: float,
        proxy: str | None,
        confirm: Callable[[], Awaitable[bool]] | None,
    ) -> FormPostResult:
        """``request.post``: 不用会话, 不带 cookie."""
        payload: dict[str, Any] = {
            "cmd": "request.post",
            "url": url,
            "postData": urlencode(dict(data)),
            "maxTimeout": int(effective),
            # 部分 solver (trawl) 要求带 Content-Type, 否则 400 "body requires a Content-Type header"; FlareSolverr 自己会补, 多给无妨.
            "headers": {"Content-Type": "application/x-www-form-urlencoded"},
        }
        if proxy:
            payload["proxy"] = solver_proxy(proxy)
        async with self._semaphore:
            if confirm is not None and not await confirm():  # (fork)
                raise SendWithdrawn
            result = await self._post(payload, timeout_s=effective / 1000 + _SOLVER_HTTP_SLACK_S)
        if not _solver_ok(result):
            raise RequestError(url, _solver_failure(_solver_message(result)))
        solution = result.get("solution")
        if not isinstance(solution, dict):
            raise RequestError(
                url, RequestFailure(kind=FailureKind.UNEXPECTED, message="solver response has no solution")
            )
        body = solution.get("response")
        status = solution.get("status")
        if not isinstance(body, str) or not isinstance(status, int) or isinstance(status, bool):
            raise RequestError(
                url, RequestFailure(kind=FailureKind.UNEXPECTED, message="solver solution has no response or status")
            )
        return FormPostResult(status=status, body=body)

    def _record_clearance(self, url: str, scope: str, solution: dict[str, Any]) -> None:
        # (fork) 每次过盾都在正常日志里记下记没记成 clearance、没记成的原因 (只记 cookie 名, 不记值), 好查「为什么每页都要过盾」.
        if not self._reuse_clearance:
            logger.info("solver clearance not recorded", scope=scope, why="reuse_off")
            return
        user_agent = solution.get("userAgent")
        host = urlsplit(url).hostname
        if not (isinstance(user_agent, str) and user_agent and host):
            logger.info("solver clearance not recorded", scope=scope, why="no_user_agent")
            return
        if clearance_impersonate(user_agent) is None:
            logger.info(
                "solver clearance not recorded",
                scope=scope,
                why="user_agent_not_recognized",
                user_agent=user_agent[:120],
            )
            return
        if self._reuse_disabled(scope):
            logger.info("solver clearance not recorded", scope=scope, why="reuse_breaker_open")
            return
        raw = solution.get("cookies")
        cookies = filter_clearance_cookies(raw, host)
        # 没有 cf_clearance 说明该页没过 Cloudflare 盾 (如 use_browser=always 的 JS 渲染站): 直连拿到的是原始 HTML, 不能替代渲染.
        if any(c["name"] == "cf_clearance" for c in cookies):
            self._clearances[scope] = _Clearance(cookies, user_agent, self._monotonic(), _clearance_expiry(raw))
            if self._store is not None:  # (fork)
                self._store.save(scope, cookies, user_agent, _clearance_expiry(raw))
            logger.info("solver clearance recorded", scope=scope)
            return
        names = sorted(
            {str(c.get("name")) for c in raw if isinstance(c, dict) and c.get("name")}
            if isinstance(raw, list)
            else set()
        )
        logger.info("solver clearance not recorded", scope=scope, why="no_cf_clearance_cookie", cookie_names=names[:20])

    async def _try_reuse_clearance(
        self,
        url: str,
        scope: str,
        timeout_ms: float,
        extra_cookies: Mapping[str, str] | None,
        proxy: str | None,
        *,
        take: Callable[[], Awaitable[None]],
        retry_429: bool = True,
    ) -> tuple[str | None, _Clearance | None]:
        """用上次过盾的 cookie / UA 直连取页; 返回 (正文, 失败的 clearance).

        正文为 None 表示未命中 / 失效 (调用方改走 solver); 第二项非 None 时是刚判定失效的那条记录.
        直连不占 solver 并发信号量与 scope 锁: 它不经过 solver 的浏览器标签.
        ``take``: (fork) 发站点请求前取限速许可 (见 ``get_page``: 本页第一个请求算在调用方已取的许可上). ``retry_429=False`` 时遇 429 不等待重试, 直接回退 (用于占着全局信号量的场合).
        """
        clearance = self._clearances.get(scope) if self._reuse_clearance and not self._reuse_disabled(scope) else None
        host = urlsplit(url).hostname
        if clearance is None or not host:
            return None, None
        impersonate = clearance_impersonate(clearance.user_agent)
        # clearance 绑定出口 IP: 站点代理给定时 solver 经它出站, 直连复用也必须走同一个代理.
        reuse_proxy = proxy or self._reuse_proxy
        cookies = {c["name"]: c["value"] for c in filter_clearance_cookies(clearance.cookies, host)}
        if impersonate is None or not cookies:
            return None, None
        # solver 过盾得到的 cf_clearance / __cf_bm 绑定它的 UA 与出口, 导入的同名 cookie 不得覆盖.
        for name, value in (extra_cookies or {}).items():
            cookies.setdefault(name, value)
        timeout_s = min(timeout_ms / 1000, _CLEARANCE_TIMEOUT_CAP_S)
        status = 0
        text = ""
        for attempt in range(2):
            # 直连不经 WebClient.request, 须自己按 host 取限速许可 (与 WebClient 同一个 RateLimiters).
            # (fork) 放在 try 外: 逐请求闸门不放行 (停用 / 预算) 不是 clearance 失效.
            with _render_exit(reuse_proxy):  # (fork, Q485) 直连复用实际走的出口
                await take()
            try:
                status, text, retry_after = _normalize_fetch(
                    await self._clearance_fetcher(
                        url, clearance.user_agent, cookies, impersonate, reuse_proxy, timeout_s
                    )
                )
            except Exception as exc:
                self._drop_clearance(
                    scope,
                    clearance,
                    # (fork) 预期内的连接错误进正常日志, 只记类型名 (报错文字可能带 URL / 代理串)
                    type(exc).__name__
                    if isinstance(exc, CurlError | OSError | TimeoutError)
                    else f"{type(exc).__name__}: {exc}",
                    expected=isinstance(exc, CurlError | OSError | TimeoutError),
                )
                return None, clearance
            if status != 429:
                break
            # 限流不代表 clearance 失效: 保留记录、不计熔断; 按 Retry-After 等一下, 经限速器重试一次.
            if attempt == 0 and retry_429:
                wait = parse_retry_after(retry_after)
                logger.debug("solver clearance reuse rate limited; retrying once", scope=scope, wait=wait)
                await self._sleep(wait)
                continue
            logger.debug("solver clearance reuse rate limited; falling back to solver", scope=scope)
            return None, None
        block = classify_block(text) if status == 200 else None
        if status in _CLEARANCE_INVALID_STATUSES or block in _FAILOVER_BLOCKS:
            self._drop_clearance(scope, clearance, f"status {status}" + (f", {block}" if block is not None else ""))
            return None, clearance
        if status != 200:
            # 404 等与挑战无关: 这个 URL 直连取不到, 交给 solver 走常规路径; clearance 仍有效, 不计熔断.
            logger.debug("solver clearance reuse got non-challenge status; falling back", scope=scope, status=status)
            return None, None
        clearance.reused = True
        self._clearance_quick_failures.pop(scope, None)
        return text, None

    def _expired(self, clearance: _Clearance) -> bool:
        """(fork) 放久了自然过期: 只是重新拿一个, 不说明出口或指纹对不上."""
        return self._monotonic() - clearance.obtained_at >= _CLEARANCE_MAX_AGE_S or (
            clearance.expires_at is not None and time.time() >= clearance.expires_at
        )

    def _drop_clearance(
        self, scope: str, clearance: _Clearance, reason: str, *, expected: bool = True, count: bool = True
    ) -> None:
        current = self._clearances.get(scope) is clearance
        if current:
            del self._clearances[scope]
            if self._store is not None:  # (fork)
                self._store.discard(scope)
        if expected:
            logger.info(
                "solver clearance reuse failed; falling back to solver", scope=scope, reason=reason
            )  # (fork) 正常日志
        else:
            logger.warning(
                "solver clearance reuse raised unexpectedly; falling back to solver", scope=scope, reason=reason
            )
        if not current or clearance.reused or not count:  # (fork) count=False: 只作废, 不计取页面的熔断
            # 同一条 clearance 被并发请求同时判失效时, 只有第一个 (实际作废它的) 计入熔断.
            return
        if self._expired(clearance):
            return
        failures = self._clearance_quick_failures.get(scope, 0) + 1
        self._clearance_quick_failures[scope] = failures
        if failures >= _CLEARANCE_BREAKER_LIMIT and scope not in self._clearance_disabled:
            self._clearance_disabled[scope] = self._monotonic() + _CLEARANCE_BREAKER_COOLDOWN_S
            logger.warning(
                "solver clearance reuse disabled for scope after repeated immediate failures "
                "(egress IP or TLS fingerprint likely differs from the solver's)",
                scope=scope,
                failures=failures,
            )

    def _reuse_disabled(self, scope: str) -> bool:
        """熔断中返回 True; 冷却到期则解除, 并把失败计数留在阈值前一格 (探测再失败立即重新熔断)."""
        until = self._clearance_disabled.get(scope)
        if until is None:
            return False
        if self._monotonic() < until:
            return True
        del self._clearance_disabled[scope]
        self._clearance_quick_failures[scope] = _CLEARANCE_BREAKER_LIMIT - 1
        return False

    def _lock_for(self, scope: str) -> asyncio.Lock:
        """会话级互斥: 一个会话只有一个浏览器标签, 并发请求会互相读到对方导航的正文."""
        lock = self._scope_locks.get(scope)
        if lock is None:
            lock = asyncio.Lock()
            self._scope_locks[scope] = lock
        return lock

    async def _request_get(
        # (fork)
        self,
        url: str,
        session: str | None,
        timeout_ms: float,
        cookies: Mapping[str, str] | None,
        proxy: str | None,
    ) -> dict[str, Any]:
        # (fork)
        payload: dict[str, Any] = {"cmd": "request.get", "url": url, "maxTimeout": int(timeout_ms)}
        if session is not None:
            payload["session"] = session
        if proxy:
            payload["proxy"] = solver_proxy(proxy)
        if cookies:
            payload["cookies"] = [{"name": name, "value": value} for name, value in cookies.items()]
        return await self._post(payload, timeout_s=timeout_ms / 1000 + _SOLVER_HTTP_SLACK_S)

    # (fork)
    async def _ensure_session(self, scope: str, proxy: str | None) -> str | None:
        """返回请求要带的会话名; 服务拒绝建会话时返回 None, 本次请求不带会话.

        服务不认会话命令 (400 / 404 / 405 / 501) 时该来源永久不带会话; 其他拒绝 (会话已满, 一时出错)
        只影响本次, 下次仍会尝试建会话.

        连不上服务 (``RequestError``) 照常抛出: 那不是「不支持会话」, 不能据此永久放弃会话.
        """
        if scope in self._sessions and self._session_proxy.get(scope) == proxy:
            return self._session_name(scope)
        if scope in self._sessionless:
            if self._closed:
                raise self._closed_error()
            return None
        async with self._lock:
            if self._closed:
                raise self._closed_error()
            if scope in self._sessions:
                # (fork)
                if self._session_proxy.get(scope) == proxy:
                    return self._session_name(scope)
                await self._retire_session(scope)
            if scope in self._sessionless:
                return None
            name = self._session_name(scope)
            create: dict[str, Any] = {"cmd": "sessions.create", "session": name}
            if proxy:
                # FlareSolverr 带会话的请求忽略请求体里的代理, 会话自己的代理在创建时确定.
                create["proxy"] = solver_proxy(proxy)
            status, data = await self._post_status(create, timeout_s=_SOLVER_SESSION_TIMEOUT_S)
            message = _solver_message(data)
            # 同名会话已存在同样可用, 不视为失败.
            if not _solver_ok(data) and not _is_existing_session(message):
                # (fork)
                if status in _SOLVER_NO_SESSION_STATUSES:
                    logger.warning(
                        "solver does not support sessions; requesting without session from now on",
                        session=scope,
                        status=status,
                        message=message,
                    )
                    self._sessionless.add(scope)
                else:
                    logger.warning(
                        "solver refused session; requesting without session this time",
                        session=scope,
                        status=status,
                        message=message,
                    )
                return None
            if self._closed:
                # close 的销毁快照可能错过本次创建; 立即回收, 不写回 _sessions.
                # (fork)
                await self._destroy_session(scope, name)
                raise self._closed_error()
            self._sessions.add(scope)
            # (fork)
            self._session_proxy[scope] = proxy
            return name

    def _closed_error(self) -> RequestError:
        return RequestError(self._url, RequestFailure(kind=FailureKind.UNEXPECTED, message="solver backend closed"))

    async def _post(self, payload: dict[str, Any], *, timeout_s: float) -> dict[str, Any]:
        # (fork)
        return (await self._post_status(payload, timeout_s=timeout_s))[1]

    async def _post_status(self, payload: dict[str, Any], *, timeout_s: float) -> tuple[int, dict[str, Any]]:
        web = self._web_provider()
        # solver 响应内嵌目标页 HTML, 只记 meta 避免任务记录膨胀.
        with skip_body_recording():
            resp = await web.request(
                # (fork)
                "POST",
                f"{self._url}/v1",
                json=payload,
                use_proxy=False,
                timeout=timeout_s,
                max_attempts=1,
                ok_statuses=_SOLVER_ENVELOPE_STATUSES,
            )
        status = int(resp.status_code)
        try:
            data = response_json(resp)  # (fork)
        except Exception as exc:
            if status >= 400:
                raise self._status_error(status) from exc
            raise RequestError(
                self._url,
                RequestFailure(kind=FailureKind.UNEXPECTED, message=f"solver response is not JSON: {exc}"),
            ) from exc
        if not isinstance(data, dict):
            # (fork)
            if status >= 400:
                raise self._status_error(status)
            raise RequestError(
                self._url, RequestFailure(kind=FailureKind.UNEXPECTED, message="solver response is not an object")
            )
        # (fork)
        return status, data

    def _status_error(self, status: int) -> RequestError:
        return RequestError(
            self._url, RequestFailure(kind=FailureKind.HTTP_STATUS, status=status, message=f"HTTP {status}")
        )

    async def close(self) -> None:
        self._closed = True
        # (fork)
        sessions = [(scope, self._session_name(scope)) for scope in self._sessions]
        self._sessions.clear()
        self._session_proxy.clear()
        self._sessionless.clear()
        self._clearances.clear()
        await asyncio.gather(
            *(self._destroy_session(scope, name) for scope, name in sessions),
            self._destroy_stale_sessions(),  # (fork)
        )

    # (fork)
    async def _destroy_session(self, scope: str, name: str) -> bool:
        """销毁名为 ``name`` 的会话, 返回远端是否确实没有它了; 失败只记日志, 不抛出."""
        fresh = scope in self._fresh_session_scopes
        try:
            data = await self._post({"cmd": "sessions.destroy", "session": name}, timeout_s=_SOLVER_SESSION_TIMEOUT_S)
        except Exception as exc:
            if fresh:  # (fork)
                logger.warning("solver session destroy failed", scope=scope, session=name, error=type(exc).__name__)
            else:
                logger.debug("solver session destroy failed (ignored)", session=name, error=str(exc))
            return False
        if not fresh or _solver_ok(data) or _is_gone_session(_solver_message(data)):
            return True
        logger.warning("solver session destroy failed", scope=scope, session=name, error="SolverError")  # (fork)
        return False


def _normalize_fetch(result: tuple[int, str] | tuple[int, str, str | None]) -> tuple[int, str, str | None]:
    if len(result) == 2:
        return result[0], result[1], None
    return result


def _solver_ok(data: dict[str, Any]) -> bool:
    return data.get("status") == "ok"


def _solver_message(data: dict[str, Any]) -> str:
    message = data.get("message")
    return message if isinstance(message, str) and message else "solver error"


def _solver_failure(message: str) -> RequestFailure:
    lower = message.lower()
    if "timeout" in lower:
        return RequestFailure(kind=FailureKind.TIMEOUT, message=message)
    if "challenge" in lower:
        return RequestFailure(kind=FailureKind.UNEXPECTED, message=message, reason=FailureReason.CLOUDFLARE_CHALLENGE)
    return RequestFailure(kind=FailureKind.UNEXPECTED, message=message)


def _unusable_page(html: str | None, failure: RequestFailure | None) -> str | None:
    """(fork) solver 取页没拿到可用页面的类别: 质询 / 拦截 / 空页 / solver 自己出错. 站点的正常答复 (404、429、5xx) 返回 ``None``."""
    if failure is None:
        block = classify_block(html or "")
        return str(block) if block in _FAILOVER_BLOCKS else None
    if failure.status is None or failure.body is None:  # solver 自己的失败: 报错 / 超时 / 连不上 / 应答残缺
        return str(failure.reason or failure.kind)
    block = classify_block("", failure=failure)  # 带正文的是站点状态码
    if block in _FAILOVER_BLOCKS:
        return str(block)
    return "http_403" if failure.status == 403 else None


def _is_missing_session(message: str) -> bool:
    lower = message.lower()
    return "session" in lower and ("not found" in lower or "does not exist" in lower or "unknown" in lower)


def _is_gone_session(message: str) -> bool:
    """(fork) 销毁会话的应答说它本来就不在 (FlareSolverr: ``The session doesn't exist.``)."""
    return _is_missing_session(message) or "doesn't exist" in message.lower()


def _is_existing_session(message: str) -> bool:
    lower = message.lower()
    return "session" in lower and ("already" in lower or "exist" in lower)


def _remaining_ms(deadline: float) -> float:
    return max(0.0, (deadline - time.monotonic()) * 1000)


def _is_timeout(exc: BaseException) -> bool:
    """playwright 的 TimeoutError 不继承内建异常, 且可选依赖不能顶层导入, 按类名识别."""
    return isinstance(exc, TimeoutError) or type(exc).__name__ == "TimeoutError"
