"""/api/config/sites/{site}/cookies: 导入、列出、测试登录. 全部用自造假值; 响应与日志不得含 cookie 值."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any, cast

import pytest

from tests.helpers import LOAD_TOLERANT_TIMEOUT

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient as HttpxClient

SECRET = "FAKE-SECRET-VALUE"
FUTURE = int(time.time()) + 90 * 86400
PAST = int(time.time()) - 3600


def _export(*items: dict[str, Any]) -> str:
    return json.dumps({"url": "https://www.javlibrary.com", "cookies": list(items)})


def _c(name: str, domain: str = ".javlibrary.com", **kw: Any) -> dict[str, Any]:
    return {"name": name, "value": SECRET, "domain": domain, "path": "/", **kw}


class _Resp:
    def __init__(self, text: str) -> None:
        self.status_code = 200
        self.url = "https://www.javlibrary.com/cn/"
        self.headers: dict[str, str] = {}
        self.text = text


def _stub(app: FastAPI, monkeypatch: pytest.MonkeyPatch, html: str) -> list[dict[str, str] | None]:
    seen: list[dict[str, str] | None] = []

    async def request(method: str, url: str, **kwargs: Any) -> _Resp:
        given: Any = kwargs.get("cookies")
        resolved = cast("dict[str, str] | None", given() if callable(given) else given)
        seen.append(resolved)
        return _Resp(html)

    monkeypatch.setattr(app.state.runtime.web_client, "request", request)
    return seen


@pytest.mark.asyncio(loop_scope="function")
async def test_import_list_and_replace_merge(client: HttpxClient, app: FastAPI) -> None:
    text = _export(_c("dm", expirationDate=FUTURE), _c("tmp", session=True), _c("NID", ".google.com"))
    resp = await client.post("config/sites/javlibrary/cookies/import", json={"text": text})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert {i["name"]: i["status"] for i in body["imported"]} == {"dm": "valid", "tmp": "session"}
    assert body["skipped"] == [{"name": "NID", "domain": ".google.com", "reason": "domain_mismatch"}]
    assert SECRET not in resp.text

    site = app.state.runtime.config.hot.scraping.site_config["javlibrary"]
    assert site.cookie == {"dm": SECRET, "tmp": SECRET}
    assert site.cookie_expires == {"dm": float(FUTURE)}

    listed = await client.get("config/sites/javlibrary/cookies")
    assert listed.status_code == 200 and SECRET not in listed.text
    assert {i["name"]: i["status"] for i in listed.json()["items"]} == {"dm": "valid", "tmp": "session"}

    # merge 保留旧项; replace (默认) 清掉旧项与旧过期记录.
    merged = await client.post(
        "config/sites/javlibrary/cookies/import",
        json={"text": _export(_c("b", expirationDate=PAST)), "mode": "merge"},
    )
    assert {i["name"]: i["status"] for i in merged.json()["imported"]} == {"b": "expired"}
    listed = await client.get("config/sites/javlibrary/cookies")
    assert {i["name"] for i in listed.json()["items"]} == {"dm", "tmp", "b"}

    await client.post("config/sites/javlibrary/cookies/import", json={"text": "a=1; b=2"})
    site = app.state.runtime.config.hot.scraping.site_config["javlibrary"]
    assert site.cookie == {"a": "1", "b": "2"} and site.cookie_expires == {}


@pytest.mark.asyncio(loop_scope="function")
async def test_import_errors_and_unknown_site(client: HttpxClient) -> None:
    bad = await client.post("config/sites/javlibrary/cookies/import", json={"text": _export(_c("x", ".other.com"))})
    assert bad.status_code == 422 and "other.com" in bad.json()["detail"]
    assert SECRET not in bad.text
    unknown = await client.get("config/sites/nope/cookies")
    assert unknown.status_code == 404


@pytest.mark.asyncio(loop_scope="function")
async def test_login_test_reports_state_marker_and_sent_cookie_names(
    client: HttpxClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    await client.post(
        "config/sites/javlibrary/cookies/import",
        json={"text": _export(_c("dm", expirationDate=FUTURE), _c("old", expirationDate=PAST))},
    )

    # javlibrary 声明已知被挡 (needs_browser), auto 下登录探测会直接走浏览器; 本机没有后端, 这里只验证直连的 cookie 与标记.
    site = app.state.runtime.config.hot.scraping.site_config["javlibrary"]
    patched = await client.patch(
        "config",
        json={"scraping": {"site_config": {"javlibrary": {**site.model_dump(mode="json"), "use_browser": "off"}}}},
    )
    assert patched.status_code == 200

    # 真实页面的写法: 脚本里两种链接都有, 只有「我的帐号」页标题能说明已登录.
    seen = _stub(
        app, monkeypatch, '<title>我的帐号 - JAVLibrary</title><a href="logout.php">x</a><a href="login.php">y</a>'
    )
    resp = await client.post("config/sites/javlibrary/cookies/test")
    assert resp.status_code == 200
    body = resp.json()
    assert (body["state"], body["marker"], body["sent_cookies"]) == ("logged_in", "我的帐号 - JAVLibrary", ["dm"])
    assert body["url"].endswith("/cn/myaccount.php") and SECRET not in resp.text
    assert seen == [{"dm": SECRET}]  # 过期项没有发出

    _stub(app, monkeypatch, '<title>登入 - JAVLibrary</title><a href="logout.php">x</a><input type="password">')
    body = (await client.post("config/sites/javlibrary/cookies/test")).json()
    assert (body["state"], body["marker"]) == ("logged_out", "登入 - JAVLibrary")

    _stub(app, monkeypatch, "<html>nothing</html>")
    body = (await client.post("config/sites/javlibrary/cookies/test")).json()
    assert (body["state"], body["reason"], body["marker"]) == ("unknown", "no_marker", None)

    # 不走浏览器 (use_browser=off): 挑战页直接报被拦住.
    _stub(app, monkeypatch, "<html>Just a moment...<script>window._cf_chl_opt={}</script></html>")
    body = (await client.post("config/sites/javlibrary/cookies/test")).json()
    assert (body["state"], body["reason"]) == ("unknown", "blocked")


@pytest.mark.asyncio(loop_scope="function")
async def test_login_test_unsupported_site_and_no_cookie(client: HttpxClient) -> None:
    body = (await client.post("config/sites/dmm/cookies/test")).json()
    assert (body["state"], body["reason"]) == (None, "unsupported")
    body = (await client.post("config/sites/javlibrary/cookies/test")).json()
    assert (body["state"], body["reason"]) == ("unknown", "no_cookie")


@pytest.mark.asyncio(loop_scope="function")
async def test_manual_cookie_value_edit_drops_stale_expiry(
    client: HttpxClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """手工改同名 cookie 的值, 旧过期时间同步作废: 新值照常发送, 没改的项过期记录保留 (Q72)."""
    text = _export(_c("dm", expirationDate=PAST), _c("keep", expirationDate=FUTURE), _c("tmp", expirationDate=FUTURE))
    await client.post("config/sites/javlibrary/cookies/import", json={"text": text})

    def site_entry() -> dict[str, Any]:
        return app.state.runtime.config.hot.scraping.site_config["javlibrary"].model_dump(mode="json")

    entry = site_entry()
    entry["cookie"] = {**entry["cookie"], "dm": "NEW-VALUE"}  # dm 改值; tmp 值与过期记录原样带回
    # 只有登录 cookie、没有 cf_clearance 时 javlibrary 会预切换过盾 (Q78); 这里要验证直连发出的 cookie
    entry["use_browser"] = "off"
    patched = await client.patch("config", json={"scraping": {"site_config": {"javlibrary": entry}}})
    assert patched.status_code == 200, patched.text

    site = app.state.runtime.config.hot.scraping.site_config["javlibrary"]
    assert site.cookie["dm"] == "NEW-VALUE"
    assert site.cookie_expires == {"keep": float(FUTURE), "tmp": float(FUTURE)}

    seen = _stub(app, monkeypatch, '<a href="logout.php">x</a>')
    body = (await client.post("config/sites/javlibrary/cookies/test")).json()
    assert "dm" in body["sent_cookies"]
    assert seen == [{"dm": "NEW-VALUE", "keep": SECRET, "tmp": SECRET}]

    # 导入自己写的新过期时间不受影响: 值变了而且过期时间也变了.
    await client.post(
        "config/sites/javlibrary/cookies/import",
        json={"text": _export({**_c("dm", expirationDate=FUTURE), "value": "IMPORTED"}), "mode": "merge"},
    )
    site = app.state.runtime.config.hot.scraping.site_config["javlibrary"]
    assert site.cookie["dm"] == "IMPORTED" and site.cookie_expires["dm"] == float(FUTURE)


# -- 登录窗口 (假 launcher, 不启动真实浏览器) ---------------------------------------


@pytest.fixture
def clean_connection_log() -> Any:
    """状态页的观察记录是进程级单例: 用到它的用例前后都清空, 不串到别的用例."""
    from amane.connections.log import connection_log

    connection_log().reset()
    yield
    connection_log().reset()


async def _set_login_credentials(
    client: HttpxClient, app: FastAPI, user: str = "FAKE-USER-NAME", password: str = "FAKE-PASSWORD-VALUE"
) -> None:
    site = app.state.runtime.config.hot.scraping.site_config["javlibrary"]
    entry = {**site.model_dump(mode="json"), "login_username": user, "login_password": password}
    patched = await client.patch("config", json={"scraping": {"site_config": {"javlibrary": entry}}})
    assert patched.status_code == 200, patched.text


def _fake_windows(app: FastAPI, **kw: Any) -> Any:
    from amane.net.login_window import LoginWindowManager
    from tests.net.test_login_window import FakeLauncher, FakePage

    launcher = FakeLauncher(FakePage(**kw))
    app.state.runtime.login_windows = LoginWindowManager(
        launcher=launcher,
        timeout=LOAD_TOLERANT_TIMEOUT,
        poll_interval=0.01,
        form_wait=LOAD_TOLERANT_TIMEOUT,
        close_delay=0,
        display_check=lambda: True,
    )
    return launcher


async def _wait_login(client: HttpxClient) -> dict[str, Any]:
    import asyncio

    deadline = time.monotonic() + LOAD_TOLERANT_TIMEOUT
    while time.monotonic() < deadline:
        body = (await client.get("config/sites/javlibrary/login")).json()
        if body["state"] != "running":
            return cast("dict[str, Any]", body)
        await asyncio.sleep(0.01)
    raise AssertionError("login window did not finish")


@pytest.mark.asyncio(loop_scope="function")
async def test_login_window_errors(client: HttpxClient, app: FastAPI) -> None:
    _fake_windows(app)
    assert (await client.post("config/sites/nope/login")).status_code == 404
    unsupported = await client.post("config/sites/dmm/login")  # 没有登录表单的站
    assert unsupported.status_code == 422 and unsupported.json()["detail"] == "login_form_unsupported"
    assert (await client.get("config/sites/dmm/login")).status_code == 422
    missing = await client.post("config/sites/javlibrary/login")
    assert missing.status_code == 422 and missing.json()["detail"] == "missing_credentials"

    await _set_login_credentials(client, app)
    until = time.time() + 3600
    monkey_suspension = app.state.runtime.sessions
    original = monkey_suspension.suspension
    monkey_suspension.suspension = lambda site: until if site == "javlibrary" else original(site)
    try:
        blocked = await client.post("config/sites/javlibrary/login")
    finally:
        monkey_suspension.suspension = original
    assert blocked.status_code == 409
    assert blocked.json()["detail"] == {"code": "account_suspended", "suspended_until": until}
    assert "FAKE-PASSWORD-VALUE" not in blocked.text


@pytest.mark.asyncio(loop_scope="function")
async def test_login_window_success_saves_cookies_and_releases_circuit(
    client: HttpxClient, app: FastAPI, clean_connection_log: None
) -> None:
    from amane.connections.log import LOGGED_OUT, TRIGGER_LOGIN, TRIGGER_SCHEDULED, connection_log

    await _set_login_credentials(client, app)
    launcher = _fake_windows(app)
    sent: list[dict[str, Any]] = []
    bus = app.state.runtime.event_bus
    original_broadcast = bus.broadcast

    async def record(event: Any) -> None:
        sent.append(event.data)
        await original_broadcast(event)

    bus.broadcast = record
    # 上一次定时检查判成「未登录」: 登录窗口成功后状态页不能再等下一次检查才翻过来
    connection_log().observe("javlibrary", TRIGGER_SCHEDULED, LOGGED_OUT, "logout_marker")
    # 先有一个旧 cookie 与熔断: merge 保留旧项, 成功后熔断解除
    await client.post("config/sites/javlibrary/cookies/import", json={"text": "old=1"})
    sessions = app.state.runtime.sessions
    session = sessions.get("javlibrary")
    assert session is not None
    session.login_lost = True
    assert (await client.get("config/sites/javlibrary/login-circuit")).json()["open"] is True

    started = await client.post("config/sites/javlibrary/login")
    assert started.status_code == 200 and started.json()["state"] == "running"
    done = await _wait_login(client)
    assert done["state"] == "succeeded" and set(done["cookie_names"]) == {"userid", "session"}
    assert "FAKE-COOKIE-VALUE" not in json.dumps(done) and "FAKE-PASSWORD-VALUE" not in json.dumps(done)
    assert launcher.closed == 1

    site = app.state.runtime.config.hot.scraping.site_config["javlibrary"]
    assert site.cookie == {"old": "1", "userid": "FAKE-COOKIE-VALUE", "session": "FAKE-COOKIE-VALUE"}
    assert site.cookie_expires == {"userid": 1900000000.5}
    assert site.login_username == "FAKE-USER-NAME"  # 账号密码没被冲掉
    circuit = (await client.get("config/sites/javlibrary/login-circuit")).json()
    assert circuit["open"] is False

    latest = connection_log().latest("javlibrary")
    assert latest is not None and (latest.trigger, latest.state) == (TRIGGER_LOGIN, "logged_in")
    items = {i["id"]: i for i in (await client.get("connections")).json()["items"]}
    row = items["site:javlibrary"]
    assert row["code"] != "logged_out" and row["level"] != "error", row
    assert row["last_verified_at"] is not None and row["checks"][0]["trigger"] == TRIGGER_LOGIN
    # 状态写好之后才通知界面: 通知排在保存设置的 config.updated 之后
    assert {"type": "connections.changed"} in sent
    assert sent.index({"type": "connections.changed"}) > sent.index({"type": "config.updated"})
    assert "FAKE-COOKIE-VALUE" not in json.dumps(sent)

    listed = (await client.get("config/sites/javlibrary/cookies")).json()
    assert listed["has_login_form"] is True and SECRET not in json.dumps(listed)
    assert (await client.get("config/sites/dmm/cookies")).json()["has_login_form"] is False


@pytest.mark.asyncio(loop_scope="function")
async def test_login_window_cancel_and_duplicate(client: HttpxClient, app: FastAPI) -> None:
    await _set_login_credentials(client, app)
    launcher = _fake_windows(app, login_after_submit=False)
    first = (await client.post("config/sites/javlibrary/login")).json()
    again = (await client.post("config/sites/javlibrary/login")).json()
    assert first["started_at"] == again["started_at"]
    cancelled = await client.delete("config/sites/javlibrary/login")
    assert cancelled.status_code == 200 and cancelled.json()["state"] == "cancelled"
    assert launcher.closed <= 1
    assert (await client.delete("config/sites/dmm/login")).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_login_window_uses_configured_credentials(client: HttpxClient, app: FastAPI) -> None:
    """login_username / login_password 改值后, 登录窗口填进表单的内容随之不同."""
    filled: list[dict[str, str]] = []
    for user, password in (("FAKE-USER-A", "FAKE-PASS-A"), ("FAKE-USER-B", "FAKE-PASS-B")):
        await _set_login_credentials(client, app, user, password)
        launcher = _fake_windows(app)
        assert (await client.post("config/sites/javlibrary/login")).status_code == 200
        assert (await _wait_login(client))["state"] == "succeeded"
        filled.append(dict(launcher.page.filled))
    assert filled[0] == {"#userid": "FAKE-USER-A", "#password": "FAKE-PASS-A"}
    assert filled[1] == {"#userid": "FAKE-USER-B", "#password": "FAKE-PASS-B"}


class _FakeCorner:
    """(fork) 角落小窗的替身: 只管 javlibrary; ``open_on_request`` 记下参数、返回给定结果."""

    def __init__(self, result: Any) -> None:
        self.result = result
        self.calls: list[tuple[str, str]] = []

    def handles(self, scope: str) -> bool:
        return scope == "javlibrary"

    async def open_on_request(self, scope: str, url: str) -> Any:
        self.calls.append((scope, url))
        return self.result

    async def close(self) -> None:
        pass  # 关停时浏览器池会关它


@pytest.mark.asyncio(loop_scope="function")
async def test_open_corner_window_endpoint(client: HttpxClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    from amane.net.corner_window import CornerCode, failure_message
    from amane.net.errors import FailureKind, FailureReason, RequestFailure

    pool = app.state.runtime.browser
    assert pool is not None and pool.corner is not None  # 默认启用角落小窗, 且接上了告警栏
    assert pool.corner._on_pending is not None

    passed = _FakeCorner(("<html>ok</html>", None))
    monkeypatch.setattr(pool, "_corner", passed)
    assert (await client.post("config/sites/nope/corner-window/open")).status_code == 404
    other = await client.post("config/sites/dmm/corner-window/open")  # 不归小窗管
    assert other.status_code == 409 and other.json()["detail"] == "corner_window_unavailable"
    ok = await client.post("config/sites/javlibrary/corner-window/open")
    assert ok.status_code == 200 and ok.json() == {"site": "javlibrary", "passed": True, "code": None}
    assert passed.calls == [("javlibrary", "https://www.javlibrary.com/")]

    timeout = RequestFailure(
        kind=FailureKind.UNEXPECTED,
        message=failure_message(CornerCode.TIMEOUT, "not passed in 90s"),
        reason=FailureReason.CLOUDFLARE_CHALLENGE,
    )
    monkeypatch.setattr(pool, "_corner", _FakeCorner((None, timeout)))
    failed = (await client.post("config/sites/javlibrary/corner-window/open")).json()
    assert failed == {"site": "javlibrary", "passed": False, "code": "corner_timeout"}

    monkeypatch.setattr(pool, "_corner", _FakeCorner(None))  # 本机开不了窗
    assert (await client.post("config/sites/javlibrary/corner-window/open")).status_code == 409
    monkeypatch.setattr(pool, "_corner", None)  # 没启用
    assert (await client.post("config/sites/javlibrary/corner-window/open")).status_code == 409


@pytest.mark.asyncio(loop_scope="function")
async def test_passing_the_window_requeues_films_that_waited_for_it(
    client: HttpxClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch, stop_worker: None
) -> None:
    """等确认期间这部片记进兜底站失败表; 在横幅上过了验证后马上只补抓这个站, 不整理."""
    from amane.db.repos import RescueOutcome
    from amane.enums import TaskType

    runtime = app.state.runtime
    repo = runtime.repo
    movie = await repo.upsert_metadata(number="ABC-123")
    waiting = RescueOutcome(site="javlibrary", status="failed", reason="browser_paused", wanted=("title",))
    await repo.record_rescue_outcomes(movie.id or 0, None, [waiting], fault_threshold=99)
    monkeypatch.setattr(runtime.browser, "_corner", _FakeCorner(("<html>ok</html>", None)))

    assert (await client.post("config/sites/javlibrary/corner-window/open")).json()["passed"] is True
    (task,) = await repo.find_tasks(task_types=[TaskType.SCRAPE])
    assert task.payload["only_sites"] == ["javlibrary"] and task.payload["no_organize"] is True


@pytest.mark.asyncio(loop_scope="function")
async def test_corner_window_banner_shows_and_clears(client: HttpxClient, app: FastAPI) -> None:
    from amane.app.alerts import corner_pending_listener

    listen = corner_pending_listener(app.state.runtime.alerts)

    async def banners() -> list[dict[str, Any]]:
        items = (await client.get("system/alerts")).json()["items"]
        return [i for i in items if i["code"] == "corner_window_required"]

    listen("javlibrary", True)
    shown = await banners()
    assert len(shown) == 1 and shown[0]["params"] == {"site": "javlibrary"} and shown[0]["severity"] == "warning"
    listen("javlibrary", False)
    assert await banners() == []
