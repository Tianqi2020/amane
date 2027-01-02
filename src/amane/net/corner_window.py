"""(fork) 「角落小窗」过盾: Cloudflare 的验证后台过不去时, 在屏幕角落临时开一个小浏览器窗口让验证自己通过, 拿到凭证后关窗, 之后直连复用.

背景 (2026-12-17/18 实测): JavLibrary 的验证页内嵌 Cloudflare Turnstile; 无头 patchright / camoufox、NAS 上的 solver 都过不去 (NAS 报
``Tier 3 cloudflare-persistent``), 推断过盾凭证绑定了有界面浏览器的指纹. 有窗口的 camoufox 在窗口可见且在前台时约 10 秒自己过, 放到屏外或隐藏桌面就过不了.
所以这里只做一件事: 需要时开一个贴着屏幕角落的小窗, 用 ``forum.offscreen`` 的守护 (``SWP_NOACTIVATE`` /
``SetWindowPlacement`` + ``SW_SHOWNOACTIVATE``, 不激活) 把它放在设置里的角落与大小, 过了验证就关窗.

2026-12-21: NAS 的 trawl 升到 2.0.1 并开 ``BROWSER_VIRTUAL_DISPLAY`` (虚拟显示里的有界面浏览器, 有 WebGL) 后能过 JavLibrary, 所以小窗改为兜底:
``BrowserPool`` 先用小窗手里的凭证直连 (``fetch(allow_window=False)``), 没有就先让 solver 过盾 (链里有 solver 且配了地址).
只有远端 solver 服务连不上 (连接失败 / 传输超时, ``RequestFailure.solver_unreachable``) 才转本机小窗 (R-57); 连得上但没取到页 (没过盾、
它自己回报超时、目标站连不上) 不开窗, 按失败排队. 每次都先试 solver.
本机开不了窗时不先试 solver, 照用户设的后端顺序走.

开窗前先问 (设置 ``confirm``, 默认开): 后台任务需要开窗时不直接开, 记下该来源「等你确认」(``on_pending(来源, True)`` -> 告警栏横幅),
这次按推迟返回 (``corner_awaiting_confirm``, 没发请求, 影片记进兜底站失败表稍后补抓); 用户点横幅上的按钮 (``open_on_request``) 才开窗.
用户主动发起的检查 (``pause_bypass``: 测试登录、连接测试) 本来就是用户点的, 照常直接开窗. 小窗过了或 solver 过了都清掉「等你确认」.
关掉 ``confirm`` = 需要时直接开窗 (旧行为).

流程 (``CornerWindowBackend.fetch``):

1. 该来源已有凭证 (``cf_clearance`` + 浏览器 UA + 同来源 cookie): 用 curl_cffi 按 UA 所属浏览器族的 TLS 指纹直连取页, 200 且不是挑战页就返回; 403 / 503 / 挑战页作废凭证.
2. 没有 (或刚作废): 每来源一把锁, 同一时刻只开一个窗. 开窗前依次判定 -- 冷却中 (失败后 2 分钟、上次开窗后 1 分钟内不再开) / 不可用 (非 Windows、没装 camoufox: 交回后端链) /
   配置目录被登录窗口占用 / 用户在用电脑或锁屏 (``launch_blocker``): 这两种「没发请求」的推迟用 ``browser_paused`` 失败返回, 不计入失败暂停也不算站点故障.
3. 开窗: 与该站「登录窗口」同一份持久配置 (登录态、指纹一致), 打开目标页, 轮询到挑战消失 (时限 ``timeout_seconds``), 取 cookie 与 UA 存成凭证, 返回页面正文, 关窗.
   超时 / 启动失败返回带固定错误码的失败 (消息以 ``corner_xxx:`` 开头), 记 warning 日志, 进入冷却; ``BrowserPool`` 把它计入按来源失败暂停 (Q229).

错误码 (``CornerCode``): ``corner_timeout`` / ``corner_launch_failed`` / ``corner_cooldown`` (计入失败暂停); ``corner_profile_busy`` / ``corner_deferred_user_active`` /
``corner_deferred_locked`` / ``corner_awaiting_confirm`` (推迟, 没发请求); ``corner_unavailable`` (本机跑不了, 交回后端链).

凭证只在内存里 (不落盘、不进日志: 日志只记 cookie 个数).
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import structlog
from curl_cffi import CurlError

from .. import failures  # (fork)
from ..enums import ForumWindowMode
from ..forum.errors import StopReason
from ..forum.offscreen import DEFAULT_CORNER, CornerSpec, WindowGate, launch_blocker
from .backends import module_available
from .browser import (
    _CLEARANCE_INVALID_STATUSES,
    _CLEARANCE_TIMEOUT_CAP_S,
    _curl_clearance_fetch,
    clearance_impersonate,
    filter_clearance_cookies,
)
from .camoufox_program import browser_ready  # (fork, Q630)
from .challenge import pause_bypass
from .errors import BROWSER_PAUSED_DETAIL, FailureKind, FailureReason, RequestFailure, classify_block
from .login_window import claim_profile, login_window_running, release_profile

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
    from contextlib import AbstractAsyncContextManager
    from pathlib import Path

    from ..config.manager import CornerWindowConfig

logger = structlog.get_logger()

FAILURE_COOLDOWN_S = 120.0
"""开窗失败 (超时、启动失败) 之后这么久不再开窗: 立刻返回 ``corner_cooldown`` 失败, 不拖影片."""
REOPEN_MIN_S = 60.0
"""上一次开窗 (成功也算) 之后这么久内不再开: 凭证刚拿到就又失效说明出口 / 指纹对不上, 反复开窗没用."""
POLL_INTERVAL_S = 1.0
CLOSE_DELAY_S = 3.0
"""过了 Cloudflare 验证后再等这么久才关小窗 (让站点写完验证凭证、用户也看得到验证通过)."""
_BROWSER_LAUNCH_TIMEOUT_MS = 60_000


class CornerCode(StrEnum):
    """角落小窗的固定错误码; 失败消息以 ``<码>:`` 开头, 日志的 ``code`` 字段同值."""

    TIMEOUT = "corner_timeout"
    LAUNCH_FAILED = "corner_launch_failed"
    COOLDOWN = "corner_cooldown"
    PROFILE_BUSY = "corner_profile_busy"
    DEFERRED_USER_ACTIVE = "corner_deferred_user_active"
    DEFERRED_LOCKED = "corner_deferred_locked"
    AWAITING_CONFIRM = "corner_awaiting_confirm"
    """开窗前要用户确认 (设置 ``confirm``): 推迟, 等用户点横幅上的按钮."""
    UNAVAILABLE = "corner_unavailable"


@dataclass(frozen=True, slots=True)
class CornerWindowSettings:
    enabled: bool = True
    sites: frozenset[str] = frozenset({"javlibrary"})
    corner: CornerSpec = DEFAULT_CORNER
    timeout_s: float = 90.0
    idle_minutes: int = 0
    confirm: bool = True

    @classmethod
    def from_config(cls, config: CornerWindowConfig) -> CornerWindowSettings:
        from .backends import solver_only_sources  # 延迟导入: 那边要读爬虫注册表

        return cls(
            enabled=config.enabled,
            # 只走过盾服务的来源不归小窗管: 保存过的设置里仍列着也一样 (后台取页与「打开验证窗口」都不开窗)
            sites=frozenset(config.sites) - solver_only_sources(),
            corner=CornerSpec(config.width, config.height, config.anchor),
            timeout_s=float(config.timeout_seconds),
            idle_minutes=config.idle_minutes,
            confirm=config.confirm,
        )


type CornerLauncher = Callable[[Path, str | None, CornerSpec], AbstractAsyncContextManager[Any]]
"""``(配置目录, 代理, 角落)`` -> 异步上下文管理器, 进入得到持久 context, 退出关闭浏览器 (并恢复登录窗口用的窗口位置). 测试注入假实现."""

type CornerFetcher = Callable[
    [str, str, Mapping[str, str], str, str | None, float], Awaitable[tuple[int, str, str | None]]
]


def failure_message(code: CornerCode, detail: str = "") -> str:
    return f"{code}: {detail}" if detail else str(code)


def corner_code_of(failure: RequestFailure | None) -> CornerCode | None:
    """失败是不是角落小窗产生的 (按消息开头的固定错误码认)."""
    if failure is None:
        return None
    for code in CornerCode:
        if failure.message.startswith(f"{code}"):
            return code
    return None


class _Unresolved(Exception):
    """到时限页面仍是挑战页."""


class _Credential:
    __slots__ = ("cookies", "reused", "user_agent")

    def __init__(self, cookies: list[dict[str, str]], user_agent: str) -> None:
        self.cookies = cookies
        self.user_agent = user_agent
        self.reused = False


def default_launcher(profile_dir: Path, proxy: str | None, corner: CornerSpec) -> AbstractAsyncContextManager[Any]:
    """有窗口的 camoufox (与登录窗口同一份持久配置), 守护把窗口放在 ``corner`` 角落并保持 (``WindowGate`` 一直 hold), 不激活.

    关窗后把配置目录 ``xulstore.json`` 里的窗口位置清掉、大小写回 1280x800, 否则之后的登录窗口会开成这个小窗.
    """
    # 函数内导入: ``forum.launcher`` 顶层导入 net 的浏览器与登录窗口模块, 顶层导入会成环
    from ..forum.launcher import launch_camoufox, startup_window, write_window_position
    from ..forum.profile import ForumLaunchOptions

    @contextlib.asynccontextmanager
    async def session() -> AsyncGenerator[Any]:
        options = ForumLaunchOptions(proxy=proxy, window_mode=ForumWindowMode.OFFSCREEN, gate=WindowGate(held=True))
        try:
            async with launch_camoufox(profile_dir, options, corner) as context:
                yield context
        finally:
            position, size = startup_window(ForumWindowMode.VISIBLE)
            try:
                write_window_position(profile_dir, position=position, size=size)
            except OSError as exc:
                logger.debug("corner window: restoring window position failed", error_class=type(exc).__name__)

    return session()


def default_available() -> bool:
    """本机跑得了角落小窗: Windows (有守护与桌面)、装了 camoufox, 打包版还要下载过浏览器本体."""
    return sys.platform == "win32" and module_available("camoufox") and browser_ready()  # (fork, Q630)


def _default_available_now() -> bool:
    """每次调用时才查 ``default_available`` (测试里把它整个换掉, 免得真的去开浏览器)."""
    return default_available()


class CornerWindowBackend:
    """见模块说明. 全部外部依赖 (启动器、直连取页、可用性、推迟判定、时钟) 都可注入, 测试不开真浏览器、不连网."""

    def __init__(
        self,
        *,
        settings: CornerWindowSettings,
        profile_dir_for: Callable[[str], Path],
        proxy: str | None = None,
        launcher: CornerLauncher = default_launcher,
        fetcher: CornerFetcher | None = None,
        acquire: Callable[[str], Awaitable[None]] | None = None,
        available: Callable[[], bool] | None = None,
        blocker: Callable[[int], StopReason | None] | None = None,
        profile_busy: Callable[[str], bool] = login_window_running,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        on_pending: Callable[[str, bool], None] | None = None,
    ) -> None:
        self._settings = settings
        self._profile_dir_for = profile_dir_for
        self._proxy = proxy
        self._launcher = launcher
        self._fetcher: CornerFetcher = fetcher or _curl_clearance_fetch
        self._acquire = acquire
        self._available: Callable[[], bool] = available if available is not None else _default_available_now
        self._blocker = blocker or self._default_blocker
        self._profile_busy = profile_busy
        self._monotonic = monotonic
        self._sleep = sleep
        self._credentials: dict[str, _Credential] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._cooldown_until: dict[str, float] = {}
        self._last_open: dict[str, float] = {}
        self._warned_unavailable = False
        self._closed = False
        self._pending: dict[str, str] = {}
        """等用户确认开窗的来源 -> 当时要取的网址 (点按钮时开这个网址)."""
        self._on_pending = on_pending
        self.opened = 0
        """开过几次窗 (测试与诊断用)."""

    @staticmethod
    def _default_blocker(idle_minutes: int) -> StopReason | None:
        return launch_blocker(ForumWindowMode.OFFSCREEN, idle_minutes)

    def set_acquire(self, acquire: Callable[[str], Awaitable[None]]) -> None:
        """直连取页前的限速许可 (``BrowserPool`` 接上 ``WebClient.acquire``)."""
        self._acquire = acquire

    @property
    def settings(self) -> CornerWindowSettings:
        return self._settings

    def handles(self, scope: str) -> bool:
        return self._settings.enabled and scope in self._settings.sites and not self._closed

    def has_clearance(self, scope: str) -> bool:
        return scope in self._credentials

    def can_open_window(self) -> bool:
        """本机开得了角落小窗 (Windows 且装了 camoufox); 开不了时 ``BrowserPool`` 照常走后端链, 不改 solver 的位置."""
        try:
            return self._available()
        except Exception:
            return False

    def pending_scopes(self) -> list[str]:
        """等用户确认开窗的来源."""
        return sorted(self._pending)

    def resolved(self, scope: str) -> None:
        """该来源已经不用开窗了 (solver 过了): 清掉「等你确认」."""
        if self._pending.pop(scope, None) is not None:
            self._notify(scope, pending=False)

    def _mark_pending(self, scope: str, url: str) -> None:
        first = scope not in self._pending
        self._pending[scope] = url
        if first:
            logger.info("corner window awaiting confirmation", scope=scope, code=str(CornerCode.AWAITING_CONFIRM))
            self._notify(scope, pending=True)

    def _notify(self, scope: str, *, pending: bool) -> None:
        if self._on_pending is None:
            return
        try:
            with failures.watch("corner_notify", "需要过验证的提示可能没出现"):
                self._on_pending(scope, pending)
        except Exception as exc:  # 告警栏出错不影响取页
            logger.warning("corner window pending listener failed", error_class=type(exc).__name__)

    async def open_on_request(self, scope: str, url: str) -> tuple[str | None, RequestFailure | None] | None:
        """用户点了「打开验证窗口」: 不问、不看冷却和「在用电脑」, 马上开窗 (登录窗口开着时仍推迟).

        开等确认时记下的网址, 没有就开 ``url`` (站点首页). 返回 ``None`` = 这个来源不归小窗管或本机开不了窗.
        """
        if not self.handles(scope):
            return None
        target = self._pending.get(scope) or url
        host = urlsplit(target).hostname
        if not host:
            return None
        lock = self._locks.setdefault(scope, asyncio.Lock())
        async with lock:
            return await self._open_window(
                target, scope, host, None, self._proxy, self._settings.timeout_s * 1000, user_request=True
            )

    async def close(self) -> None:
        self._closed = True
        self._credentials.clear()
        for scope in list(self._pending):
            self._pending.pop(scope, None)
            self._notify(scope, pending=False)

    # --- 取页 ---

    async def fetch(
        self,
        url: str,
        *,
        scope: str,
        cookies: Mapping[str, str] | None = None,
        timeout_ms: float,
        proxy: str | None = None,
        allow_window: bool = True,
    ) -> tuple[str | None, RequestFailure | None] | None:
        """``(正文, 失败)``; 返回 ``None`` = 这个来源 / 这台机器不适用, 调用方改走后端链.

        ``allow_window=False`` 只用手里的凭证直连 (不开窗): 返回 ``None`` 表示没有可用凭证 (``BrowserPool`` 先让 solver 试, 再决定开窗).
        """
        if not self.handles(scope):
            return None
        host = urlsplit(url).hostname
        if not host:
            return None
        effective_proxy = proxy or self._proxy
        tried = self._credentials.get(scope)
        reused = await self._reuse(url, scope, host, cookies, effective_proxy, timeout_ms)
        if reused is not None or not allow_window:
            return reused
        lock = self._locks.setdefault(scope, asyncio.Lock())
        async with lock:
            current = self._credentials.get(scope)
            if current is not None and current is not tried:
                # 排队期间别的请求已开窗拿到凭证: 直接用, 不再开第二个窗
                reused = await self._reuse(url, scope, host, cookies, effective_proxy, timeout_ms)
                if reused is not None:
                    return reused
            return await self._open_window(url, scope, host, cookies, effective_proxy, timeout_ms)

    async def _reuse(
        self,
        url: str,
        scope: str,
        host: str,
        extra_cookies: Mapping[str, str] | None,
        proxy: str | None,
        timeout_ms: float,
    ) -> tuple[str | None, RequestFailure | None] | None:
        """用凭证直连取页; ``None`` = 没有凭证或凭证刚作废 (该开窗了)."""
        credential = self._credentials.get(scope)
        if credential is None:
            return None
        impersonate = clearance_impersonate(credential.user_agent)
        jar = {c["name"]: c["value"] for c in filter_clearance_cookies(credential.cookies, host)}
        if impersonate is None or not jar:
            self._drop(scope, credential, "unusable credential")
            return None
        for name, value in (extra_cookies or {}).items():
            jar.setdefault(name, value)  # 浏览器里的同名 cookie (cf_clearance 等) 绑定它的 UA 与出口, 不被覆盖
        try:
            if self._acquire is not None:
                await self._acquire(url)
            status, text, _retry_after = await self._fetcher(
                url, credential.user_agent, jar, impersonate, proxy, min(timeout_ms / 1000, _CLEARANCE_TIMEOUT_CAP_S)
            )
        except CurlError, OSError, TimeoutError:
            # 网络层出错与凭证好坏无关: 保留凭证, 把这次当失败交回 (不开窗)
            return None, RequestFailure(
                kind=FailureKind.CURL, message="corner window: direct fetch with credential failed"
            )
        block = classify_block(text) if status == 200 else None
        if status in _CLEARANCE_INVALID_STATUSES or block in (
            FailureReason.CLOUDFLARE_CHALLENGE,
            FailureReason.CLOUDFLARE_BLOCKED,
        ):
            self._drop(scope, credential, f"status {status}" + (f", {block}" if block is not None else ""))
            return None
        if status == 429:
            return None, RequestFailure(
                kind=FailureKind.HTTP_STATUS, message="rate limited", status=429, reason=FailureReason.RATE_LIMITED
            )
        if status != 200:
            return None, RequestFailure(kind=FailureKind.HTTP_STATUS, message=f"http {status}", status=status)
        credential.reused = True
        return text, None

    def _drop(self, scope: str, credential: _Credential, reason: str) -> None:
        if self._credentials.get(scope) is credential:
            del self._credentials[scope]
        logger.info("corner window credential dropped", scope=scope, reason=reason, was_reused=credential.reused)

    # --- 开窗 ---

    def _fail(
        self, scope: str, code: CornerCode, detail: str = "", *, kind: FailureKind = FailureKind.UNEXPECTED
    ) -> tuple[None, RequestFailure]:
        """计入失败暂停的失败 (开窗没拿到页面), 同时进入冷却."""
        self._cooldown_until[scope] = self._monotonic() + FAILURE_COOLDOWN_S
        logger.warning("corner window failed", scope=scope, code=str(code), detail=detail or None)
        return None, RequestFailure(
            kind=kind, message=failure_message(code, detail), reason=FailureReason.CLOUDFLARE_CHALLENGE
        )

    def _defer(self, scope: str, code: CornerCode, detail: str = "") -> tuple[None, RequestFailure]:
        """没发请求的推迟: 消息用 ``browser_paused`` (下游认作「没发请求」, 不计站点故障), 错误码只进日志."""
        logger.info("corner window deferred", scope=scope, code=str(code), detail=detail or None)
        return None, RequestFailure(
            kind=FailureKind.UNEXPECTED, message=BROWSER_PAUSED_DETAIL, reason=FailureReason.CLOUDFLARE_CHALLENGE
        )

    async def _open_window(
        self,
        url: str,
        scope: str,
        host: str,
        cookies: Mapping[str, str] | None,
        proxy: str | None,
        timeout_ms: float,
        *,
        user_request: bool = False,
    ) -> tuple[str | None, RequestFailure | None] | None:
        if not self._available():
            if not self._warned_unavailable:
                self._warned_unavailable = True
                logger.warning(
                    "corner window unavailable on this machine; using the normal browser chain",
                    scope=scope,
                    code=str(CornerCode.UNAVAILABLE),
                )
            return None
        if self._settings.confirm and not user_request and not pause_bypass.get():
            # 开窗前先问: 后台任务不直接开, 等用户点横幅上的按钮
            self._mark_pending(scope, url)
            return None, RequestFailure(  # 同推迟 (没发请求); 不每次记日志, 只在刚开始等时记一次 (_mark_pending)
                kind=FailureKind.UNEXPECTED, message=BROWSER_PAUSED_DETAIL, reason=FailureReason.CLOUDFLARE_CHALLENGE
            )
        now = self._monotonic()
        wait = 0.0 if user_request else self._cooldown_until.get(scope, 0.0) - now
        if wait > 0:
            logger.debug("corner window in cooldown", scope=scope, retry_in_s=round(wait))
            return None, RequestFailure(
                kind=FailureKind.UNEXPECTED,
                message=failure_message(CornerCode.COOLDOWN, f"retry in {round(wait)}s"),
                reason=FailureReason.CLOUDFLARE_CHALLENGE,
            )
        last = self._last_open.get(scope)
        if not user_request and last is not None and now - last < REOPEN_MIN_S:
            self._cooldown_until[scope] = last + REOPEN_MIN_S
            return None, RequestFailure(
                kind=FailureKind.UNEXPECTED,
                message=failure_message(CornerCode.COOLDOWN, "credential invalidated right after opening"),
                reason=FailureReason.CLOUDFLARE_CHALLENGE,
            )
        if self._profile_busy(scope):
            return self._defer(scope, CornerCode.PROFILE_BUSY, "login window is open")
        try:
            blocked = None if user_request else self._blocker(self._settings.idle_minutes)
        except Exception as exc:
            logger.warning("corner window launch check failed, postponing", error_class=type(exc).__name__)
            return self._defer(scope, CornerCode.DEFERRED_USER_ACTIVE, "launch check failed")
        if blocked is not None:
            code = (
                CornerCode.DEFERRED_LOCKED if blocked is StopReason.SCREEN_LOCKED else CornerCode.DEFERRED_USER_ACTIVE
            )
            return self._defer(scope, code, str(blocked))
        if not claim_profile(scope):
            return self._defer(scope, CornerCode.PROFILE_BUSY, "profile in use")
        self._last_open[scope] = now
        self.opened += 1
        budget = self._settings.timeout_s
        logger.info(
            "corner window opening", scope=scope, width=self._settings.corner.width, height=self._settings.corner.height
        )
        try:
            html = await asyncio.wait_for(self._run_window(url, scope, host, cookies, proxy, budget), budget)
        except TimeoutError, _Unresolved:
            return self._fail(
                scope, CornerCode.TIMEOUT, f"challenge not passed within {round(budget)}s", kind=FailureKind.TIMEOUT
            )
        except Exception as exc:
            return self._fail(scope, CornerCode.LAUNCH_FAILED, type(exc).__name__)
        finally:
            release_profile(scope)
        logger.info("corner window passed the challenge", scope=scope, credential=scope in self._credentials)
        self._pending.pop(scope, None)
        self._notify(scope, pending=False)  # 总是通知: 旧实例 (设置改了重建前) 留下的横幅也一并清掉
        return html, None

    async def _run_window(
        self,
        url: str,
        scope: str,
        host: str,
        cookies: Mapping[str, str] | None,
        proxy: str | None,
        budget_s: float,
    ) -> str:
        deadline = self._monotonic() + budget_s
        async with self._launcher(self._profile_dir_for(scope), proxy, self._settings.corner) as context:
            pages = list(context.pages)
            page = pages[0] if pages else await context.new_page()
            if cookies:
                await context.add_cookies([{"name": n, "value": v, "url": url} for n, v in cookies.items()])
            await page.goto(url, timeout=_BROWSER_LAUNCH_TIMEOUT_MS, wait_until="domcontentloaded")
            html = await self._settle(page, deadline)
            user_agent = await page.evaluate("navigator.userAgent")
            jar = filter_clearance_cookies(await context.cookies(), host)
            if (
                isinstance(user_agent, str)
                and clearance_impersonate(user_agent) is not None
                and any(c["name"] == "cf_clearance" for c in jar)
            ):
                self._credentials[scope] = _Credential(jar, user_agent)
                logger.debug("corner window credential stored", scope=scope, cookies=len(jar))
            await self._sleep(CLOSE_DELAY_S)  # 过盾后再留几秒才关窗
            return html

    async def _settle(self, page: Any, deadline: float) -> str:
        """轮询页面正文直到不再是挑战页; 到时限抛 ``_Unresolved``. 导航瞬间读正文可能撞上框架重建, 读失败只算没读到."""
        while True:
            try:
                content = await page.content()
            except Exception:
                content = None
            if content is not None and classify_block(content) is not FailureReason.CLOUDFLARE_CHALLENGE:
                return content
            if self._monotonic() >= deadline:
                raise _Unresolved
            await self._sleep(POLL_INTERVAL_S)
