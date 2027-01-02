"""站点「登录窗口」: 弹出程序自己的浏览器窗口 (camoufox, 有界面, 该站专属的持久配置), 自动填好账号密码并点一次登录;
登录成功后取该站 cookie 交给回调存进设置, 然后关窗.

每站最多一个窗口. 凭据只存在于任务的局部变量里:
状态、日志与异常信息都不含用户名、密码、cookie 值与页面文本, ``reason`` 只是固定类别字符串或异常类名.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import time
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlparse

import structlog

from ..crawlers.login_probe import LoginState, detect_login_state
from ..secret_scrub import scrub_text
from .browser import playwright_proxy
from .camoufox_program import launch_kwargs  # (fork, Q630)
from .cookie_import import domain_matches

if TYPE_CHECKING:
    from collections.abc import Iterable
    from contextlib import AbstractAsyncContextManager
    from pathlib import Path

    from ..crawlers.login_form import LoginForm
    from ..crawlers.login_probe import LoginProbe

logger = structlog.get_logger()

DEFAULT_TIMEOUT_S = 600.0
"""整个登录流程 (含用户在窗口里做人机验证) 的上限."""
POLL_INTERVAL_S = 2.0
CLOSE_DELAY_S = 3.0
"""登录完成 (cookie 已交出) 后再等这么久才关窗: 站点还在写登录态 / 用户想确认页面, 一闪而过会以为出错."""
FORM_WAIT_S = 60.0
"""等登录表单出现的上限 (页面可能先停在人机验证, 过了才出现表单)."""

#: 失败原因的固定类别 (异常另用异常类名).
REASON_NO_DISPLAY = "no_display"
REASON_NO_FORM = "form_not_found"
REASON_WINDOW_CLOSED = "window_closed"
REASON_PROFILE_BUSY = "profile_busy"
"""(fork) 该站的浏览器配置目录正被「角落小窗」(过盾) 占用: 同一目录不能同时开两个浏览器."""
_TARGET_CLOSED = "TargetClosedError"
"""Playwright 在用户关掉窗口后再操作页面 / 关闭上下文时抛的异常类名 (按类名比对, 不导入 playwright)."""

#: 不进设置的 Cloudflare 自家 cookie (过盾用, 与登录态无关; 存进设置只会过期后误导).
_CLOUDFLARE_COOKIE_PREFIXES = ("cf_", "__cf", "_cf")

#: camoufox 的 Firefox 偏好: 关掉保存密码与表单自动填充, 免得账号密码留在持久配置目录里.
BROWSER_PREFS: dict[str, bool] = {
    "signon.rememberSignons": False,
    "signon.autofillForms": False,
    "signon.generation.enabled": False,
    "extensions.formautofill.addresses.enabled": False,
    "extensions.formautofill.creditCards.enabled": False,
}


_MANAGERS: weakref.WeakSet[LoginWindowManager] = weakref.WeakSet()
_PROFILES_IN_USE: set[str] = set()


def login_window_running(site: str) -> bool:
    """(fork) 该站现在有没有运行中的登录窗口 (进程内所有管理器); 过盾小窗据此避开同一个浏览器配置目录."""
    return any(m.status(site).state is LoginWindowState.RUNNING for m in _MANAGERS)


def claim_profile(site: str) -> bool:
    """(fork) 过盾小窗占用该站的配置目录; 已被占用返回 ``False``. 用完必须 ``release_profile``."""
    if site in _PROFILES_IN_USE:
        return False
    _PROFILES_IN_USE.add(site)
    return True


def release_profile(site: str) -> None:
    _PROFILES_IN_USE.discard(site)


class LoginWindowState(StrEnum):
    IDLE = "idle"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class LoginWindowStatus:
    site: str
    state: LoginWindowState = LoginWindowState.IDLE
    started_at: float | None = None
    finished_at: float | None = None
    reason: str | None = None
    """失败类别: 固定字符串 (``no_display`` / ``form_not_found`` / ``window_closed``) 或异常类名; 不含页面文本与凭据."""
    cookie_names: tuple[str, ...] = ()
    """成功时存下的 cookie 名 (不含值)."""


#: 回调拿到的 cookie: (名, 值, 过期时间 unix 秒; 会话 cookie 为 ``None``).
LoginCookie = tuple[str, str, float | None]
OnSuccess = Callable[[list[LoginCookie]], Awaitable[None]]


LoginCheck = Callable[[Any, Any], Awaitable[bool]]
"""(fork) 站点自己的「已登录」判定: ``(页面, 浏览器 context)`` -> 是否已登录. 给了它就取代按探测标记 / cookie 的判定 (论坛要请求会员接口核对)."""

LoginLauncher = Callable[["Path", str | None], "AbstractAsyncContextManager[Any]"]
"""``(profile_dir, proxy)`` -> 异步上下文管理器, 进入得到浏览器 context, 退出关闭浏览器. 测试注入假实现."""


def default_launcher(profile_dir: Path, proxy: str | None) -> AbstractAsyncContextManager[Any]:
    """有界面的 camoufox, 用该站专属的持久配置目录 (cookie / localStorage 跨次保留, 减少重复验证).

    注意: 持久配置目录里存着该站的登录会话 (cookie 等), 等同登录凭据, 不要拷贝或分享; 保存密码与表单自动填充已关掉.
    """
    from camoufox.async_api import AsyncCamoufox  # noqa: PLC0415  # 延后加载: 重依赖或平台专用

    options: dict[str, Any] = {
        "headless": False,
        "persistent_context": True,
        "user_data_dir": str(profile_dir),
        "humanize": True,
        "locale": "ja-JP",
        "firefox_user_prefs": dict(BROWSER_PREFS),
    }
    if proxy:
        options["proxy"] = playwright_proxy(proxy)
    return cast("AbstractAsyncContextManager[Any]", AsyncCamoufox(**options, **launch_kwargs()))  # (fork, Q630)


def has_desktop_display() -> bool:
    """能不能弹出有界面的窗口: Linux 上要有 X11 / Wayland 显示, 其它系统 (Windows / macOS) 视为有."""
    if sys.platform.startswith("linux"):
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return True


def filter_cookies(raw: Iterable[Any], hosts: Iterable[str]) -> list[LoginCookie]:
    """按站点主机过滤浏览器 cookie (域名匹配含子域, 规则同导入 cookie), 转成 (名, 值, 过期时间|None); 同名后出现的覆盖前面的."""
    hosts = tuple(hosts)
    out: dict[str, LoginCookie] = {}
    for item in raw:
        name, value = item.get("name"), item.get("value")
        if not isinstance(name, str) or not name or not isinstance(value, str):
            continue
        if not domain_matches(item.get("domain"), hosts) or name.lower().startswith(_CLOUDFLARE_COOKIE_PREFIXES):
            continue
        expires = item.get("expires")
        stamp = float(expires) if isinstance(expires, int | float) and expires > 0 else None  # -1 = 会话 cookie
        out[name] = (name, value, stamp)
    return list(out.values())


class LoginWindowManager:
    """每站最多一个运行中的登录窗口任务; 状态只在内存里 (重启即忘)."""

    def __init__(
        self,
        *,
        launcher: LoginLauncher = default_launcher,
        timeout: float = DEFAULT_TIMEOUT_S,
        poll_interval: float = POLL_INTERVAL_S,
        form_wait: float = FORM_WAIT_S,
        close_delay: float = CLOSE_DELAY_S,
        display_check: Callable[[], bool] = has_desktop_display,
    ) -> None:
        self._launcher = launcher
        self._timeout = timeout
        self._poll_interval = poll_interval
        self._form_wait = form_wait
        self._close_delay = close_delay
        self._display_check = display_check
        self._status: dict[str, LoginWindowStatus] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        _MANAGERS.add(self)

    def status(self, site: str) -> LoginWindowStatus:
        return self._status.get(site) or LoginWindowStatus(site=site)

    def start(
        self,
        site: str,
        *,
        login_url: str,
        form: LoginForm,
        probe: LoginProbe,
        username: str,
        password: str,
        hosts: Iterable[str],
        profile_dir: Path,
        proxy: str | None,
        on_success: OnSuccess,
        launcher: LoginLauncher | None = None,
        login_check: LoginCheck | None = None,
    ) -> LoginWindowStatus:
        """开窗登录; 该站已有运行中的任务时原样返回它的状态. 必须在事件循环里调用.

        ``launcher`` / ``login_check`` (fork) 让某个站点用自己的启动器 (论坛要先拿浏览器配置目录的锁) 与已登录判定; 不给就用管理器的与默认判定.
        """
        task = self._tasks.get(site)
        if task is not None and not task.done():
            return self.status(site)
        now = time.time()
        if site in _PROFILES_IN_USE:
            busy = LoginWindowStatus(
                site, LoginWindowState.FAILED, started_at=now, finished_at=now, reason=REASON_PROFILE_BUSY
            )
            self._status[site] = busy
            logger.warning("login window unavailable", site=site, reason=REASON_PROFILE_BUSY)
            return busy
        if not self._display_check():
            failed = LoginWindowStatus(
                site, LoginWindowState.FAILED, started_at=now, finished_at=now, reason=REASON_NO_DISPLAY
            )
            self._status[site] = failed
            logger.warning("login window unavailable", site=site, reason=REASON_NO_DISPLAY)
            return failed
        running = LoginWindowStatus(site, LoginWindowState.RUNNING, started_at=now)
        self._status[site] = running
        self._tasks[site] = asyncio.create_task(
            self._run(
                site,
                login_url=login_url,
                form=form,
                probe=probe,
                username=username,
                password=password,
                hosts=tuple(hosts),
                profile_dir=profile_dir,
                proxy=proxy,
                on_success=on_success,
                launcher=launcher or self._launcher,
                login_check=login_check,
            ),
            name=f"login-window-{site}",
        )
        logger.info("login window started", site=site)
        return running

    async def cancel(self, site: str) -> LoginWindowStatus:
        """关掉该站的窗口 (没有运行中的任务时什么也不做), 返回最新状态."""
        task = self._tasks.get(site)
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            if self.status(site).state is LoginWindowState.RUNNING:  # 任务还没开始跑就被取消, _run 没机会收尾
                self._finish(site, LoginWindowState.CANCELLED)
        return self.status(site)

    async def close(self) -> None:
        """停掉全部窗口 (进程退出时调用)."""
        for site in list(self._tasks):
            await self.cancel(site)

    def _finish(
        self, site: str, state: LoginWindowState, *, reason: str | None = None, cookie_names: tuple[str, ...] = ()
    ) -> None:
        previous = self._status.get(site)
        started = previous.started_at if previous is not None else None
        self._status[site] = LoginWindowStatus(
            site, state, started_at=started, finished_at=time.time(), reason=reason, cookie_names=cookie_names
        )
        logger.info("login window finished", site=site, state=str(state), reason=reason, cookies=len(cookie_names))

    async def _run(
        self,
        site: str,
        *,
        login_url: str,
        form: LoginForm,
        probe: LoginProbe,
        username: str,
        password: str,
        hosts: tuple[str, ...],
        profile_dir: Path,
        proxy: str | None,
        on_success: OnSuccess,
        launcher: LoginLauncher,
        login_check: LoginCheck | None,
    ) -> None:
        failure: _LoginFailure | None = None
        names: tuple[str, ...] | None = None
        try:
            profile_dir.mkdir(parents=True, exist_ok=True)
            async with asyncio.timeout(self._timeout), launcher(profile_dir, proxy) as context:
                try:
                    names = await self._login(
                        context,
                        login_url=login_url,
                        form=form,
                        probe=probe,
                        username=username,
                        password=password,
                        hosts=hosts,
                        on_success=on_success,
                        login_check=login_check,
                    )
                except _LoginFailure as exc:
                    failure = exc  # 先记下, 让上下文正常退出: 用户已关窗时退出会抛 TargetClosedError, 不能盖掉它
            if failure is not None:
                raise failure
            self._finish(site, LoginWindowState.SUCCEEDED, cookie_names=names or ())
        except asyncio.CancelledError:
            self._finish(site, LoginWindowState.CANCELLED)
            raise
        except TimeoutError:
            self._finish(site, LoginWindowState.TIMEOUT)
        except _LoginFailure as exc:
            self._finish(site, LoginWindowState.FAILED, reason=exc.reason)
        except Exception as exc:
            name = type(exc).__name__
            # debug 级别只记 Playwright 错误的首行 (过一遍密钥脱敏), 方便排查; 状态里仍只有类名.
            logger.debug("login window error", site=site, error_class=name, first_line=_first_line(exc))
            if names is not None:
                # 登录已成功并交出 cookie, 只是退出上下文时窗口已被关掉: 仍算成功.
                self._finish(site, LoginWindowState.SUCCEEDED, cookie_names=names)
            elif failure is not None:
                self._finish(site, LoginWindowState.FAILED, reason=failure.reason)
            elif name == _TARGET_CLOSED:
                self._finish(site, LoginWindowState.FAILED, reason=REASON_WINDOW_CLOSED)
            else:
                self._finish(site, LoginWindowState.FAILED, reason=name)

    async def _login(
        self,
        context: Any,
        *,
        login_url: str,
        form: LoginForm,
        probe: LoginProbe,
        username: str,
        password: str,
        hosts: tuple[str, ...],
        on_success: OnSuccess,
        login_check: LoginCheck | None = None,
    ) -> tuple[str, ...]:
        page = context.pages[0] if context.pages else await context.new_page()
        if form.success_cookie_names:
            await _clear_cookies(context, form.success_cookie_names)
        await page.goto(login_url, wait_until="domcontentloaded", timeout=self._form_wait * 1000)

        submitted = False
        form_deadline = time.monotonic() + self._form_wait
        while True:
            if page.is_closed():
                raise _LoginFailure(REASON_WINDOW_CLOSED)
            if await self._logged_in(page, context, form, probe, login_check):
                break  # 持久配置里还有登录态 (或已经登录完): 不必再填
            if not submitted:
                if await self._form_visible(page, form):
                    await self._submit(page, form, username, password)
                    submitted = True
                elif time.monotonic() > form_deadline and not form.form_optional:
                    # 页面停在人机验证时表单迟迟不出现: 继续等用户做完, 超过上限才放弃.
                    # (表单可选的站点不放弃: 窗口一直开着, 表单之后出现仍会自动填.)
                    raise _LoginFailure(REASON_NO_FORM)
            await asyncio.sleep(self._poll_interval)

        cookies = filter_cookies(await context.cookies(), hosts)
        await on_success(cookies)
        if self._close_delay > 0:
            await asyncio.sleep(self._close_delay)  # 登录完成后再留几秒才关窗
        return tuple(name for name, _, _ in cookies)

    async def _form_visible(self, page: Any, form: LoginForm) -> bool:
        try:
            await page.wait_for_selector(form.username_selector, state="visible", timeout=self._poll_interval * 1000)
        except Exception:  # 超时 / 页面正在跳转: 下一轮再看
            return False
        return True

    @staticmethod
    async def _submit(page: Any, form: LoginForm, username: str, password: str) -> None:
        await page.fill(form.username_selector, username)
        await page.fill(form.password_selector, password)
        if form.remember_selector:
            await page.check(form.remember_selector)
        if form.human_check_selector and await page.query_selector(form.human_check_selector) is not None:
            # 表单里有验证项: 不点登录 (空着提交站点会弹错误提示), 焦点留在验证项上.
            await page.focus(form.human_check_selector)
            return
        if form.submit_selector:
            await page.click(form.submit_selector)  # 只点一次

    @staticmethod
    async def _logged_in(
        page: Any, context: Any, form: LoginForm, probe: LoginProbe, login_check: LoginCheck | None = None
    ) -> bool:
        """已登录的判定.

        0. (fork) 站点给了自己的判定 (``login_check``) 就只用它.
        1. 页面内容命中 ``probe`` 的已登录标记 (与「测试登录」同一套判定, 所有声明了探测的站都适用).
        2. 站点声明了 ``login_cookie_names`` 时, 页面已离开登录页且这些 cookie 都出现也算: 有的站登录后跳转页不含已登录标记.
           没声明的站 (如 javlibrary) 不走这条, 只看标记, 以免把别的 cookie 当成登录凭据.
        取页时页面可能正在跳转, 出错就当还没登录, 下一轮再看.
        """
        try:
            if login_check is not None:
                return await login_check(page, context)
            if form.success_cookie_names:
                # 站点声明了登录 cookie: 只认 cookie, 不看页面标记 (标记可能出现在未登录页面的脚本里).
                if urlparse(page.url).path == urlparse(form.path).path:
                    return False
                present = {item.get("name") for item in await context.cookies()}
                return all(name in present for name in form.success_cookie_names)
            html = await page.content()
            if detect_login_state(html, probe)[0] is LoginState.LOGGED_IN:
                return True
            if probe.login_cookie_names and urlparse(page.url).path != urlparse(form.path).path:
                present = {item.get("name") for item in await context.cookies()}
                return all(name in present for name in probe.login_cookie_names)
        except Exception:
            return False
        return False


async def _clear_cookies(context: Any, names: tuple[str, ...]) -> None:
    """清掉持久配置里这几个登录 cookie (每次点「登录」都重新登录, 不让旧会话的残留冒充成功)."""
    for name in names:
        try:
            await context.clear_cookies(name=name)
        except Exception as exc:  # 旧版 Playwright 不支持按名清: 退回只靠「离开登录页」判定
            logger.debug("login window could not clear cookie", cookie=name, error=type(exc).__name__)


def _first_line(exc: BaseException) -> str:
    text = str(exc).strip()
    return scrub_text(text.splitlines()[0][:300]) if text else ""


class _LoginFailure(Exception):
    """流程内的已知失败, ``reason`` 是固定类别."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason
