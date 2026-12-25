"""登录窗口: 全部用假浏览器 (注入的假 launcher), 不启动任何真实浏览器. 凭据与 cookie 值全是自造假值."""

from __future__ import annotations

import asyncio
import dataclasses
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import pytest

from amane.crawlers.login_form import LoginForm
from amane.crawlers.login_probe import LoginProbe
from amane.net.login_window import (
    BROWSER_PREFS,
    REASON_NO_DISPLAY,
    LoginCookie,
    LoginWindowManager,
    LoginWindowState,
    filter_cookies,
    has_desktop_display,
)
from tests.helpers import LOAD_TOLERANT_TIMEOUT

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from pathlib import Path

USER = "FAKE-USER-NAME"
PASSWORD = "FAKE-PASSWORD-VALUE"
COOKIE_VALUE = "FAKE-COOKIE-VALUE"

FORM = LoginForm(
    path="/cn/login.php",
    username_selector="#userid",
    password_selector="#password",
    remember_selector="#rememberme",
    submit_selector="#btn_login",
)
PROBE = LoginProbe(path="/cn/", logged_in_markers=("logout.php",), logged_out_markers=("login.php",))
LOGIN_URL = "https://www.javlibrary.com/cn/login.php"
HOSTS = ("www.javlibrary.com",)

LOGIN_PAGE = '<form><input id="userid"><a href="login.php">login</a></form>'
HOME_PAGE = '<a href="logout.php">logout</a>'

BROWSER_COOKIES = [
    {"name": "userid", "value": COOKIE_VALUE, "domain": ".javlibrary.com", "expires": 1900000000.5},
    {"name": "session", "value": COOKIE_VALUE, "domain": "www.javlibrary.com", "expires": -1},
    {"name": "tracker", "value": COOKIE_VALUE, "domain": ".google.com", "expires": -1},
    {"name": "evil", "value": COOKIE_VALUE, "domain": ".com", "expires": -1},
]


class FakePage:
    def __init__(
        self, *, form_after_polls: int = 0, login_after_submit: bool = True, elements: tuple[str, ...] = ()
    ) -> None:
        self.elements = set(elements)  # query_selector 能找到的选择器
        self.url = LOGIN_URL
        self.closed = False
        self.actions: list[tuple[str, ...]] = []
        self.filled: dict[str, str] = {}  # 选择器 -> 实际填入的值 (全是自造假值)
        self._submitted = False
        self._login_after_submit = login_after_submit
        self._form_polls_left = form_after_polls  # 前几次等表单都超时 (模拟页面停在人机验证)

    def is_closed(self) -> bool:
        return self.closed

    async def goto(self, url: str, **_: Any) -> None:
        self.actions.append(("goto", url))

    async def content(self) -> str:
        return HOME_PAGE if self._submitted and self._login_after_submit else LOGIN_PAGE

    async def wait_for_selector(self, selector: str, **_: Any) -> None:
        if self._form_polls_left > 0:
            self._form_polls_left -= 1
            raise TimeoutError
        self.actions.append(("wait", selector))

    async def fill(self, selector: str, value: str) -> None:
        self.filled[selector] = value
        self.actions.append(("fill", selector, "<" + ("user" if value == USER else "pass") + ">"))

    async def check(self, selector: str) -> None:
        self.actions.append(("check", selector))

    async def query_selector(self, selector: str) -> object | None:
        return object() if selector in self.elements else None

    async def focus(self, selector: str) -> None:
        self.actions.append(("focus", selector))

    async def click(self, selector: str) -> None:
        self.actions.append(("click", selector))
        self._submitted = True
        if self._login_after_submit:
            self.url = "https://www.javlibrary.com/cn/"  # 登录成功后站点跳回首页


class FakeContext:
    def __init__(self, page: FakePage) -> None:
        self.pages = [page]
        self.page = page

    async def new_page(self) -> FakePage:
        return self.page

    async def cookies(self) -> list[dict[str, Any]]:
        return list(BROWSER_COOKIES)


class FakeLauncher:
    def __init__(self, page: FakePage | None = None, *, fail_with: Exception | None = None) -> None:
        self.page = page or FakePage()
        self.fail_with = fail_with
        self.launched: list[tuple[Path, str | None]] = []
        self.closed = 0

    def __call__(self, profile_dir: Path, proxy: str | None) -> Any:
        @asynccontextmanager
        async def cm() -> AsyncIterator[FakeContext]:
            self.launched.append((profile_dir, proxy))
            if self.fail_with is not None:
                raise self.fail_with
            try:
                yield FakeContext(self.page)
            finally:
                self.closed += 1

        return cm()


def _manager(launcher: FakeLauncher, **kw: Any) -> LoginWindowManager:
    options: dict[str, Any] = {
        "launcher": launcher,
        "timeout": 5,
        "poll_interval": 0.01,
        "form_wait": 1,
        "close_delay": 0,
        "display_check": lambda: True,
    }
    return LoginWindowManager(**{**options, **kw})


def _start(manager: LoginWindowManager, tmp_path: Path, saved: list[list[LoginCookie]] | None = None) -> Any:
    sink = saved if saved is not None else []

    async def on_success(cookies: list[LoginCookie]) -> None:
        sink.append(cookies)

    return manager.start(
        "javlibrary",
        login_url=LOGIN_URL,
        form=FORM,
        probe=PROBE,
        username=USER,
        password=PASSWORD,
        hosts=HOSTS,
        profile_dir=tmp_path / "browser-profiles" / "javlibrary",
        proxy="http://127.0.0.1:1",
        on_success=on_success,
    )


async def _wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    """等后台登录任务走到某一步; 不用固定 sleep, 慢机器 (CI) 上也不会还没跑到就去检查."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "等待超时"
        await asyncio.sleep(0.01)


async def _until_launched(launcher: FakeLauncher) -> None:
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        while not launcher.launched:
            await asyncio.sleep(0.01)


async def _wait_done(manager: LoginWindowManager, site: str = "javlibrary") -> Any:
    for _ in range(500):
        if manager.status(site).state is not LoginWindowState.RUNNING:
            break
        await asyncio.sleep(0.01)
    return manager.status(site)


@pytest.mark.asyncio(loop_scope="function")
async def test_success_fills_form_once_and_saves_filtered_cookies(tmp_path: Path) -> None:
    launcher = FakeLauncher(FakePage(form_after_polls=2))  # 前两轮表单还没出现 (人机验证中), 继续等
    manager = _manager(launcher)
    saved: list[list[LoginCookie]] = []
    assert _start(manager, tmp_path, saved).state is LoginWindowState.RUNNING
    status = await _wait_done(manager)

    assert status.state is LoginWindowState.SUCCEEDED and status.reason is None
    assert status.started_at is not None and status.finished_at is not None
    assert set(status.cookie_names) == {"userid", "session"}  # 别的域名、公共后缀的 cookie 不收
    assert saved == [[("userid", COOKIE_VALUE, 1900000000.5), ("session", COOKIE_VALUE, None)]]
    assert launcher.closed == 1  # 窗口已关
    assert (tmp_path / "browser-profiles" / "javlibrary").is_dir()
    assert launcher.launched[0][1] == "http://127.0.0.1:1"
    # 填一次、勾记住我、点一次登录
    fills = [a for a in launcher.page.actions if a[0] in {"fill", "check", "click"}]
    assert fills == [
        ("fill", "#userid", "<user>"),
        ("fill", "#password", "<pass>"),
        ("check", "#rememberme"),
        ("click", "#btn_login"),
    ]
    # 状态里没有凭据与 cookie 值
    dump = repr(status)
    assert USER not in dump and PASSWORD not in dump and COOKIE_VALUE not in dump


@pytest.mark.asyncio(loop_scope="function")
async def test_window_stays_open_for_close_delay_after_login(tmp_path: Path) -> None:
    """登录完成 (cookie 已交出) 后再等一阵才关窗, 免得一闪而过 (默认 3 秒, 测试里缩短)."""
    launcher = FakeLauncher(FakePage())
    manager = _manager(launcher, close_delay=0.4)
    saved: list[list[LoginCookie]] = []
    _start(manager, tmp_path, saved)
    for _ in range(300):
        if saved:
            break
        await asyncio.sleep(0.01)
    assert saved  # cookie 已交出
    assert launcher.closed == 0 and manager.status("javlibrary").state is LoginWindowState.RUNNING
    status = await _wait_done(manager)
    assert status.state is LoginWindowState.SUCCEEDED and launcher.closed == 1


def test_default_close_delay_is_three_seconds() -> None:
    from amane.net import corner_window, login_window

    assert login_window.CLOSE_DELAY_S == 3.0 and corner_window.CLOSE_DELAY_S == 3.0


@pytest.mark.asyncio(loop_scope="function")
async def test_timeout_closes_window(tmp_path: Path) -> None:
    launcher = FakeLauncher(FakePage(login_after_submit=False))  # 提交后一直是登录页 (验证没做完)
    manager = _manager(launcher, timeout=0.2)
    saved: list[list[LoginCookie]] = []
    _start(manager, tmp_path, saved)
    status = await _wait_done(manager)
    assert status.state is LoginWindowState.TIMEOUT and saved == []
    assert launcher.closed == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_cancel_closes_window_and_allows_restart(tmp_path: Path) -> None:
    launcher = FakeLauncher(FakePage(login_after_submit=False))
    manager = _manager(launcher)
    _start(manager, tmp_path)
    await _until_launched(launcher)
    status = await manager.cancel("javlibrary")
    assert status.state is LoginWindowState.CANCELLED and launcher.closed == 1
    # 取消后可以再开; 马上取消 (任务还没跑起来) 也要落成 cancelled
    _start(manager, tmp_path)
    assert (await manager.cancel("javlibrary")).state is LoginWindowState.CANCELLED
    assert (await manager.cancel("javlibrary")).state is LoginWindowState.CANCELLED  # 没有在跑的: 不动


@pytest.mark.asyncio(loop_scope="function")
async def test_duplicate_start_returns_existing_task(tmp_path: Path) -> None:
    launcher = FakeLauncher(FakePage(login_after_submit=False))
    manager = _manager(launcher)
    first = _start(manager, tmp_path)
    again = _start(manager, tmp_path)
    assert first.started_at == again.started_at and again.state is LoginWindowState.RUNNING
    await _until_launched(launcher)
    await asyncio.sleep(0.05)
    assert len(launcher.launched) == 1
    await manager.close()
    assert manager.status("javlibrary").state is LoginWindowState.CANCELLED
    assert launcher.closed == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_exception_reports_class_name_only(tmp_path: Path) -> None:
    launcher = FakeLauncher(fail_with=RuntimeError(f"boom {USER} {PASSWORD}"))
    manager = _manager(launcher)
    _start(manager, tmp_path)
    status = await _wait_done(manager)
    assert status.state is LoginWindowState.FAILED and status.reason == "RuntimeError"
    assert USER not in repr(status) and PASSWORD not in repr(status)


@pytest.mark.asyncio(loop_scope="function")
async def test_on_success_failure_is_failed(tmp_path: Path) -> None:
    manager = _manager(FakeLauncher())

    async def on_success(_: list[LoginCookie]) -> None:
        raise ValueError(COOKIE_VALUE)

    manager.start(
        "javlibrary",
        login_url=LOGIN_URL,
        form=FORM,
        probe=PROBE,
        username=USER,
        password=PASSWORD,
        hosts=HOSTS,
        profile_dir=tmp_path / "p",
        proxy=None,
        on_success=on_success,
    )
    status = await _wait_done(manager)
    assert status.state is LoginWindowState.FAILED and status.reason == "ValueError"


@pytest.mark.asyncio(loop_scope="function")
async def test_window_closed_by_user_fails(tmp_path: Path) -> None:
    page = FakePage(login_after_submit=False)
    page.closed = True
    manager = _manager(FakeLauncher(page))
    _start(manager, tmp_path)
    assert (await _wait_done(manager)).reason == "window_closed"


@pytest.mark.asyncio(loop_scope="function")
async def test_form_never_appears_fails(tmp_path: Path) -> None:
    manager = _manager(FakeLauncher(FakePage(form_after_polls=10**6)), form_wait=0.1)
    _start(manager, tmp_path)
    assert (await _wait_done(manager)).reason == "form_not_found"


@pytest.mark.asyncio(loop_scope="function")
async def test_no_display_fails_without_launching(tmp_path: Path) -> None:
    launcher = FakeLauncher()
    manager = _manager(launcher, display_check=lambda: False)
    status = _start(manager, tmp_path)
    assert status.state is LoginWindowState.FAILED and status.reason == REASON_NO_DISPLAY
    assert launcher.launched == []
    assert manager.status("javlibrary").reason == REASON_NO_DISPLAY


def test_has_desktop_display(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("amane.net.login_window.sys.platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert has_desktop_display() is False
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    assert has_desktop_display() is True
    monkeypatch.delenv("WAYLAND_DISPLAY")
    monkeypatch.setenv("DISPLAY", ":0")
    assert has_desktop_display() is True
    monkeypatch.setattr("amane.net.login_window.sys.platform", "win32")
    monkeypatch.delenv("DISPLAY")
    assert has_desktop_display() is True


def test_idle_status_for_unknown_site() -> None:
    assert LoginWindowManager().status("nope").state is LoginWindowState.IDLE


def test_filter_cookies_domain_rules_and_expiry() -> None:
    out = filter_cookies(
        [
            {"name": "a", "value": "1", "domain": ".javlibrary.com", "expires": 1900000000},
            {"name": "b", "value": "2", "domain": "www.javlibrary.com", "expires": -1},
            {"name": "c", "value": "3", "domain": "sub.javlibrary.com", "expires": -1},  # 兄弟子域不收
            {"name": "d", "value": "4", "domain": ".google.com"},
            {"name": "", "value": "5", "domain": ".javlibrary.com"},
        ],
        HOSTS,
    )
    assert out == [("a", "1", 1900000000.0), ("b", "2", None)]


@pytest.mark.asyncio(loop_scope="function")
async def test_login_cookie_names_path_when_probe_declares_them(tmp_path: Path) -> None:
    """probe 声明了 login_cookie_names 时: 页面离开登录页且这些 cookie 都在, 即使页面没有已登录标记也算成功."""
    probe = LoginProbe(
        path="/cn/", logged_in_markers=("never-present",), logged_out_markers=(), login_cookie_names=("userid",)
    )
    page = FakePage(login_after_submit=False)
    manager = _manager(FakeLauncher(page))
    saved: list[list[LoginCookie]] = []

    async def on_success(cookies: list[LoginCookie]) -> None:
        saved.append(cookies)

    manager.start(
        "javlibrary",
        login_url=LOGIN_URL,
        form=FORM,
        probe=probe,
        username=USER,
        password=PASSWORD,
        hosts=HOSTS,
        profile_dir=tmp_path / "p",
        proxy=None,
        on_success=on_success,
    )
    await asyncio.sleep(0.1)
    assert manager.status("javlibrary").state is LoginWindowState.RUNNING  # 还在登录页: 不算
    page.url = "https://www.javlibrary.com/cn/"
    status = await _wait_done(manager)
    assert status.state is LoginWindowState.SUCCEEDED and saved


class TargetClosedError(Exception):
    """Playwright 同名异常的替身 (按类名识别)."""


class ExitFailsLauncher(FakeLauncher):
    """用户已关窗: 退出上下文时抛 ``TargetClosedError``."""

    def __call__(self, profile_dir: Path, proxy: str | None) -> Any:
        @asynccontextmanager
        async def cm() -> AsyncIterator[FakeContext]:
            self.launched.append((profile_dir, proxy))
            try:
                yield FakeContext(self.page)
            finally:
                self.closed += 1
            raise TargetClosedError("Target page, context or browser has been closed\nCall log: FAKE")

        return cm()


@pytest.mark.asyncio(loop_scope="function")
async def test_target_closed_on_exit_does_not_hide_window_closed(tmp_path: Path) -> None:
    page = FakePage(login_after_submit=False)
    page.closed = True
    manager = _manager(ExitFailsLauncher(page))
    _start(manager, tmp_path)

    status = await _wait_done(manager)

    assert status.state is LoginWindowState.FAILED and status.reason == "window_closed"


@pytest.mark.asyncio(loop_scope="function")
async def test_target_closed_on_exit_after_success_is_still_success(tmp_path: Path) -> None:
    manager = _manager(ExitFailsLauncher(FakePage()))
    saved: list[list[LoginCookie]] = []
    _start(manager, tmp_path, saved)

    status = await _wait_done(manager)

    assert status.state is LoginWindowState.SUCCEEDED and len(saved) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_target_closed_during_login_maps_to_window_closed(tmp_path: Path) -> None:
    manager = _manager(FakeLauncher(fail_with=TargetClosedError("closed")))
    _start(manager, tmp_path)

    assert (await _wait_done(manager)).reason == "window_closed"


def test_filter_cookies_skips_cloudflare_cookies() -> None:
    out = filter_cookies(
        [
            {"name": name, "value": "v", "domain": ".javlibrary.com"}
            for name in ("cf_clearance", "__cf_bm", "_cfuvid", "__cflb", "CF_Authorization", "userid")
        ],
        HOSTS,
    )

    assert [name for name, _, _ in out] == ["userid"]


def test_browser_prefs_disable_saved_passwords_and_form_autofill() -> None:
    assert BROWSER_PREFS["signon.rememberSignons"] is False
    assert BROWSER_PREFS["signon.autofillForms"] is False
    assert all(value is False for value in BROWSER_PREFS.values())


#: javlibrary 真实页面的写法: 每页脚本里同时写着登入、登出链接, 登录页本身也有.
JL_SCRIPT_BOTH_LINKS = (
    '<script>if (getCookie("session") == null) { document.write(\'<a href="login.php">登入</a>\'); }'
    " else { document.write('<a href=\"logout.php\">登出</a>'); }</script>"
)


class ClearableContext(FakeContext):
    def __init__(self, page: FakePage, cookies: list[dict[str, Any]]) -> None:
        super().__init__(page)
        self.jar = list(cookies)
        self.cleared: list[str] = []

    async def cookies(self) -> list[dict[str, Any]]:
        return list(self.jar)

    async def clear_cookies(self, *, name: str) -> None:
        self.cleared.append(name)
        self.jar = [c for c in self.jar if c["name"] != name]


class ScriptLoginPage(FakePage):
    async def content(self) -> str:
        return JL_SCRIPT_BOTH_LINKS + LOGIN_PAGE


@pytest.mark.asyncio(loop_scope="function")
async def test_success_cookie_names_ignore_page_markers_and_clear_stale(tmp_path: Path) -> None:
    """表单声明了 success_cookie_names: 登录页脚本里有登出链接也不算成功; 旧 cookie 先清掉; 离开登录页且 cookie 齐了才成功."""
    form = LoginForm(
        path="/cn/login.php",
        username_selector="#userid",
        password_selector="#password",
        submit_selector="#btn_login",
        success_cookie_names=("userid", "session"),
    )
    page = ScriptLoginPage(login_after_submit=False)
    context = ClearableContext(page, BROWSER_COOKIES)  # 持久配置里残留旧的 userid / session

    @asynccontextmanager
    async def launch_cm() -> AsyncIterator[FakeContext]:
        yield context

    manager = LoginWindowManager(
        launcher=lambda _d, _p: launch_cm(),
        poll_interval=0.01,
        form_wait=1,
        timeout=5,
        close_delay=0,
        display_check=lambda: True,  # Linux CI 没有显示器, 不给这个会直接判 no_display
    )
    saved: list[list[LoginCookie]] = []

    async def on_success(cookies: list[LoginCookie]) -> None:
        saved.append(cookies)

    manager.start(
        "javlibrary",
        login_url=LOGIN_URL,
        form=form,
        probe=PROBE,
        username=USER,
        password=PASSWORD,
        hosts=HOSTS,
        profile_dir=tmp_path / "p",
        proxy=None,
        on_success=on_success,
    )
    await _wait_until(lambda: context.cleared == ["userid", "session"] and bool(page.filled))
    await asyncio.sleep(0.05)  # 再轮询几次: 登录页脚本里有 logout.php 也不能判成功
    assert manager.status("javlibrary").state is LoginWindowState.RUNNING
    page.url = "https://www.javlibrary.com/cn/"
    await asyncio.sleep(0.05)
    assert manager.status("javlibrary").state is LoginWindowState.RUNNING  # 离开了登录页, 但 cookie 还没设
    context.jar = list(BROWSER_COOKIES)  # 站点在登录成功后设了 userid / session
    status = await _wait_done(manager)
    assert status.state is LoginWindowState.SUCCEEDED and saved


def test_javlibrary_probe_not_fooled_by_script_links() -> None:
    """「测试登录」: 页面脚本里两种链接都有时, 只按「我的帐号」页与登录页的区别判定."""
    from amane.crawlers.login_probe import LoginState, detect_login_state
    from amane.crawlers.sites.javlibrary import JAVLIBRARY_LOGIN_FORM, JAVLIBRARY_LOGIN_PROBE

    login_page = f'<title>登入 - JAVLibrary</title>{JL_SCRIPT_BOTH_LINKS}<input type="password" id="password">'
    account_page = f"<title>我的帐号 - JAVLibrary</title>{JL_SCRIPT_BOTH_LINKS}"
    assert JAVLIBRARY_LOGIN_PROBE.path == "/cn/myaccount.php"
    assert detect_login_state(login_page, JAVLIBRARY_LOGIN_PROBE)[0] is LoginState.LOGGED_OUT
    assert detect_login_state(account_page, JAVLIBRARY_LOGIN_PROBE)[0] is LoginState.LOGGED_IN
    assert JAVLIBRARY_LOGIN_FORM.success_cookie_names == ("userid", "session")


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("elements", "clicked"),
    [
        pytest.param(("#verification",), False, id="human-check-present-leaves-submit-to-user"),
        pytest.param((), True, id="no-human-check-submits"),
    ],
)
async def test_human_check_field_is_left_to_user(tmp_path: Path, elements: tuple[str, ...], clicked: bool) -> None:
    """javlibrary 表单的「视觉验证」: 有它时只填账号密码、焦点移到它上面, 不点登录 (空着点会弹站点的错误提示)."""
    form = dataclasses.replace(FORM, human_check_selector="#verification")
    page = FakePage(elements=elements)
    manager = _manager(FakeLauncher(page))

    async def on_success(cookies: list[LoginCookie]) -> None:
        return None

    manager.start(
        "javlibrary",
        login_url=LOGIN_URL,
        form=form,
        probe=PROBE,
        username=USER,
        password=PASSWORD,
        hosts=HOSTS,
        profile_dir=tmp_path / "p",
        proxy=None,
        on_success=on_success,
    )
    await _wait_until(lambda: ("fill", "#password", "<pass>") in page.actions)
    await asyncio.sleep(0.05)
    assert (("click", "#btn_login") in page.actions) is clicked
    assert (("focus", "#verification") in page.actions) is not clicked
    assert page.filled == {"#userid": USER, "#password": PASSWORD}
    await manager.cancel("javlibrary")


def test_javlibrary_form_leaves_visual_check_to_user() -> None:
    from amane.crawlers.sites.javlibrary import JAVLIBRARY_LOGIN_FORM

    assert JAVLIBRARY_LOGIN_FORM.human_check_selector == "#verification"


def test_javdb_login_form_matches_real_signin_form() -> None:
    """javdb 登录窗口: 选择器都能在真实登录页 (夹具) 的「登入」表单里找到, 验证码留给用户."""
    from pathlib import Path

    from parsel import Selector

    from amane.crawlers.sites.javdb import JAVDB_LOGIN_FORM, JAVDB_LOGIN_PROBE, JavDBCrawler

    html = (Path(__file__).parents[1] / "crawlers" / "fixtures" / "javdb" / "login_form.html").read_text("utf-8")
    page = Selector(text=html)
    for selector in (
        JAVDB_LOGIN_FORM.username_selector,
        JAVDB_LOGIN_FORM.password_selector,
        JAVDB_LOGIN_FORM.remember_selector,
        JAVDB_LOGIN_FORM.submit_selector,
        JAVDB_LOGIN_FORM.human_check_selector,
    ):
        assert selector is not None and len(page.css(selector)) == 1, selector
    assert JAVDB_LOGIN_FORM.success_cookie_names == JAVDB_LOGIN_PROBE.login_cookie_names == ("remember_me_token",)
    assert JavDBCrawler.profile().login_form is JAVDB_LOGIN_FORM
