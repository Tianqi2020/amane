"""启动器参数与 xulstore 位置、互斥锁、登录状态记录、告警、登录窗口判定."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import pytest

from amane.enums import ForumWindowMode
from amane.forum import launcher
from amane.forum.hub import (
    ALERT_CHALLENGE_REQUIRED,
    ALERT_LOGIN_REQUIRED,
    ForumHub,
)
from amane.forum.launcher import (
    OFFSCREEN_POSITION,
    XULSTORE_FILE,
    camoufox_options,
    headless_argument,
    startup_window,
    write_window_position,
)
from amane.forum.login import FORUM_LOGIN_FORM, FORUM_LOGIN_PROBE, forum_logged_in
from amane.forum.profile import ForumLaunchOptions, ForumProfileBusy, ProfileLock
from amane.forum.state import ForumStateStore, LoginStatus
from amane.net.login_window import LoginWindowManager, LoginWindowState

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

BROWSER_WINDOW = "chrome://browser/content/browser.xhtml"


def read_window(profile: Path) -> dict[str, str]:
    data = json.loads((profile / XULSTORE_FILE).read_text(encoding="utf-8"))
    return data[BROWSER_WINDOW]["main-window"]


def test_corner_position_written_and_other_keys_kept(tmp_path: Path) -> None:
    (tmp_path / XULSTORE_FILE).write_text(
        json.dumps(
            {"other": {"x": {"a": "1"}}, BROWSER_WINDOW: {"sidebar": {}, "main-window": {"sizemode": "maximized"}}}
        )
    )
    write_window_position(tmp_path, position=(1240, 520), size=(680, 520))
    window = read_window(tmp_path)
    assert (window["screenX"], window["screenY"]) == ("1240", "520")
    assert (window["width"], window["height"], window["sizemode"]) == ("680", "520", "normal")  # 盖掉之前的最大化
    data = json.loads((tmp_path / XULSTORE_FILE).read_text(encoding="utf-8"))
    assert data["other"] == {"x": {"a": "1"}} and "sidebar" in data[BROWSER_WINDOW]


def test_no_position_clears_old_position_and_broken_file_is_replaced(tmp_path: Path) -> None:
    write_window_position(tmp_path, position=(OFFSCREEN_POSITION, OFFSCREEN_POSITION))
    write_window_position(tmp_path, position=None)
    window = read_window(tmp_path)
    assert "screenX" not in window and "screenY" not in window and window["width"]
    (tmp_path / XULSTORE_FILE).write_text("{not json")
    write_window_position(tmp_path, position=(OFFSCREEN_POSITION, OFFSCREEN_POSITION))
    assert read_window(tmp_path)["screenX"] == str(OFFSCREEN_POSITION)


def test_clearing_without_existing_file_creates_no_position(tmp_path: Path) -> None:
    write_window_position(tmp_path / "new", position=None)
    assert "screenX" not in read_window(tmp_path / "new")


def test_startup_window_follows_mode_and_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launcher, "primary_work_area", lambda: (48, 0, 1920, 1080))  # 任务栏在左边: 工作区不从 0 开始
    assert startup_window(ForumWindowMode.OFFSCREEN, "win32") == ((1240, 560), (680, 520))
    assert startup_window(ForumWindowMode.OFFSCREEN, "linux") == ((OFFSCREEN_POSITION, OFFSCREEN_POSITION), None)
    assert startup_window(ForumWindowMode.VISIBLE, "win32") == (None, (1280, 800))  # 登录窗口: 写回默认大小
    assert startup_window(ForumWindowMode.HEADLESS, "win32") == (None, None)
    monkeypatch.setattr(launcher, "primary_work_area", lambda: None)  # 读不到工作区: 不写位置
    assert startup_window(ForumWindowMode.OFFSCREEN, "win32") == (None, None)


@pytest.mark.parametrize(
    ("mode", "display", "expected"),
    [
        (ForumWindowMode.HEADLESS, True, True),
        (ForumWindowMode.HEADLESS, False, True),
        (ForumWindowMode.OFFSCREEN, True, False),
        (ForumWindowMode.VISIBLE, True, False),
        (ForumWindowMode.OFFSCREEN, False, "virtual"),
        (ForumWindowMode.VISIBLE, False, "virtual"),
    ],
)
def test_headless_argument(mode: ForumWindowMode, display: bool, expected: bool | str) -> None:
    assert headless_argument(mode, display=display) == expected


def test_camoufox_options_proxy_and_profile(tmp_path: Path) -> None:
    plain = camoufox_options(tmp_path, ForumLaunchOptions(None, ForumWindowMode.OFFSCREEN), display=True)
    assert plain["user_data_dir"] == str(tmp_path) and plain["persistent_context"] is True and "proxy" not in plain
    proxied = camoufox_options(
        tmp_path, ForumLaunchOptions("http://127.0.0.1:8080", ForumWindowMode.OFFSCREEN), display=True
    )
    assert plain["ignore_default_args"] == ["-foreground"]  # 屏外模式: 不让浏览器启动就抢前台
    visible = camoufox_options(tmp_path, ForumLaunchOptions(None, ForumWindowMode.VISIBLE), display=True)
    assert "ignore_default_args" not in visible
    assert proxied["proxy"]["server"].startswith("http://127.0.0.1:8080")


def test_profile_lock_is_exclusive() -> None:
    lock = ProfileLock()
    assert lock.try_acquire() and lock.held
    assert not lock.try_acquire()
    lock.release()
    assert not lock.held and lock.try_acquire()


def test_state_store_roundtrip_and_corruption(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    store = ForumStateStore(path)
    assert store.get().status is LoginStatus.UNKNOWN
    store.mark_logged_in()
    again = ForumStateStore(path).get()
    assert again.status is LoginStatus.LOGGED_IN and again.last_login_at is not None
    stored = path.read_text(encoding="utf-8")
    assert set(json.loads(stored)) == {
        "status",
        "last_login_at",
        "updated_at",
        "retry_at",
        "deferred_since",
        "visited_at",
    }
    path.write_text("garbage")
    assert ForumStateStore(path).get().status is LoginStatus.UNKNOWN
    path.write_text(json.dumps({"status": "nonsense"}))
    assert ForumStateStore(path).get().status is LoginStatus.UNKNOWN


class Alerts:
    def __init__(self) -> None:
        self.active: dict[str, str] = {}

    def raise_alert(self, key: str, code: str, severity: str, **params: str) -> bool:
        self.active[key] = severity
        return True

    def clear(self, key: str) -> bool:
        return self.active.pop(key, None) is not None


def test_hub_alerts_follow_login_state(tmp_path: Path) -> None:
    alerts = Alerts()
    hub = ForumHub(tmp_path, alerts=alerts)  # type: ignore[arg-type]
    hub.mark_login_required()
    assert alerts.active == {ALERT_LOGIN_REQUIRED: "error"}
    assert hub.state.get().status is LoginStatus.LOGGED_OUT
    hub.mark_challenge_required()
    assert ALERT_CHALLENGE_REQUIRED in alerts.active and hub.state.get().status is LoginStatus.NEEDS_VERIFY
    hub.mark_working()
    assert alerts.active == {} and hub.state.get().status is LoginStatus.LOGGED_IN
    hub.mark_login_required()
    hub.mark_logged_in()
    assert alerts.active == {}


class FakeContext:
    def __init__(self) -> None:
        self.pages: list[Any] = []


@pytest.mark.asyncio(loop_scope="function")
async def test_login_launcher_takes_lock_forces_visible_and_releases(tmp_path: Path) -> None:
    seen: list[ForumLaunchOptions] = []

    def launcher(profile_dir: Path, options: ForumLaunchOptions) -> Any:
        @asynccontextmanager
        async def session() -> AsyncIterator[FakeContext]:
            seen.append(options)
            yield FakeContext()

        return session()

    hub = ForumHub(tmp_path, launcher=launcher)
    launch = hub.login_launcher()
    async with launch(tmp_path, "http://p:1"):
        assert hub.lock.held
        with pytest.raises(ForumProfileBusy):
            async with launch(tmp_path, None):
                pytest.fail("不应进入")
    assert not hub.lock.held
    assert seen == [ForumLaunchOptions("http://p:1", ForumWindowMode.VISIBLE)]


class LoginPage:
    def __init__(self, url: str, html: str, member: Any) -> None:
        self.url, self._html, self._member = url, html, member

    async def content(self) -> str:
        return self._html

    async def evaluate(self, script: str) -> Any:
        return self._member


@pytest.mark.parametrize(
    ("url", "html", "member", "expected"),
    [
        ("https://f.invalid/", "<a>登出</a>", {"status": 200, "body": {"id": "u"}}, True),
        ("https://f.invalid/login", "<a>登出</a>", {"status": 200, "body": {"id": "u"}}, False),
        ("https://f.invalid/", "<a>登入</a><script>x='登出'</script>", {"status": 200, "body": {"id": "u"}}, False),
        ("https://f.invalid/", "<a>登出</a>", {"status": 401, "body": None}, False),
        ("https://f.invalid/", "<a>登出</a>", None, False),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_forum_logged_in_needs_all_three_signals(url: str, html: str, member: Any, expected: bool) -> None:
    assert await forum_logged_in(LoginPage(url, html, member), None) is expected


class WindowPage:
    """登录页没有表单 (选择器没核实过), 用户自己登录完成后才变成已登录."""

    def __init__(self) -> None:
        self.url = "https://f.invalid/login"
        self.logged_in = False
        self.fills: list[str] = []

    def is_closed(self) -> bool:
        return False

    async def goto(self, url: str, **_: Any) -> None:
        return None

    async def wait_for_selector(self, selector: str, **_: Any) -> None:
        raise TimeoutError

    async def fill(self, selector: str, value: str) -> None:
        self.fills.append(selector)

    async def cookies(self) -> list[dict[str, Any]]:
        return []


class WindowContext:
    def __init__(self, page: WindowPage) -> None:
        self.pages = [page]

    async def new_page(self) -> WindowPage:
        return self.pages[0]

    async def cookies(self) -> list[dict[str, Any]]:
        return []


@pytest.mark.asyncio(loop_scope="function")
async def test_login_window_with_missing_form_stays_open_until_user_logs_in(tmp_path: Path) -> None:
    import asyncio

    page = WindowPage()

    def launcher(profile_dir: Path, proxy: str | None) -> Any:
        @asynccontextmanager
        async def session() -> AsyncIterator[WindowContext]:
            yield WindowContext(page)

        return session()

    manager = LoginWindowManager(
        launcher=launcher, timeout=5, poll_interval=0.01, form_wait=0.05, close_delay=0, display_check=lambda: True
    )
    done: list[bool] = []

    async def on_success(cookies: list[Any]) -> None:
        done.append(True)

    checks = 0

    async def check(page_: Any, context: Any) -> bool:
        nonlocal checks
        checks += 1
        return page.logged_in

    manager.start(
        "forum:test",
        login_url="https://f.invalid/login",
        form=FORUM_LOGIN_FORM,
        probe=FORUM_LOGIN_PROBE,
        username="u",
        password="p",
        hosts=("f.invalid",),
        profile_dir=tmp_path,
        proxy=None,
        on_success=on_success,
        login_check=check,
    )
    await asyncio.sleep(0.4)  # 超过 form_wait: 默认站点这时已判失败, 表单可选的站点仍开着
    assert manager.status("forum:test").state is LoginWindowState.RUNNING and checks > 1
    page.logged_in = True
    for _ in range(100):
        if manager.status("forum:test").state is not LoginWindowState.RUNNING:
            break
        await asyncio.sleep(0.02)
    assert manager.status("forum:test").state is LoginWindowState.SUCCEEDED and done == [True]
