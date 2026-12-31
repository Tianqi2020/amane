"""(fork) 多账号站的其他账号: 设置里加 / 删、导入 Cookie、测试登录、登录窗口、状态页都各看各的账号. 全部用自造假值."""

from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING, Any

import pytest

from amane.connections.log import connection_log
from amane.net.proxy_pool import login_exit
from amane.net.site_session import bound_session
from tests.helpers import wait_until

if TYPE_CHECKING:
    from collections.abc import Iterator

    from fastapi import FastAPI
    from httpx2 import AsyncClient as HttpxClient

JAVDB = "config/sites/javdb"
MAIN, OTHER = "MAIN-FAKE-VALUE", "OTHER-FAKE-VALUE"
EXIT = "http://b.exit.test:2"
FUTURE = int(time.time()) + 90 * 86400
B = {"account": "b"}


@pytest.fixture(autouse=True)
def _clean_log() -> Iterator[None]:
    connection_log().reset()
    yield
    connection_log().reset()


def _site(app: FastAPI) -> Any:
    return app.state.runtime.config.hot.scraping.site_config["javdb"]


async def _patch(client: HttpxClient, **fields: Any) -> Any:
    return await client.patch("config", json={"scraping": {"site_config": {"javdb": fields}}})


async def _setup(client: HttpxClient, **account: Any) -> None:
    exits = await client.patch("config", json={"network": {"proxy_exits": {"b": {"url": EXIT}}}})
    assert exits.status_code == 200, exits.text
    added = await _patch(
        client,
        cookie={"remember_me_token": MAIN},
        use_browser="off",
        accounts={"b": {"exits": ["b"], "cookie": {"remember_me_token": OTHER}, **account}},
    )
    assert added.status_code == 200, added.text
    assert MAIN not in added.text and OTHER not in added.text


def _export(name: str, value: str) -> str:
    cookie = {"name": name, "value": value, "domain": "javdb.com", "path": "/", "expirationDate": FUTURE}
    return json.dumps({"url": "https://javdb.com", "cookies": [cookie]})


@pytest.mark.asyncio(loop_scope="function")
async def test_editing_one_account_keeps_the_rest_and_removing_needs_confirmation(
    client: HttpxClient, app: FastAPI
) -> None:
    await _setup(client)
    assert (await _patch(client, accounts={"c": {"exits": ["direct"]}})).status_code == 200
    assert (await _patch(client, accounts={"b": {"hourly_limit": 100}})).status_code == 200
    site = _site(app)
    assert set(site.accounts) == {"b", "c"}
    assert site.accounts["b"].cookie == {"remember_me_token": OTHER} and site.accounts["b"].hourly_limit == 100

    refused = await _patch(client, accounts={"b": None})
    assert refused.status_code == 409
    paths = refused.json()["detail"]["paths"]
    assert paths == [f"scraping.site_config.javdb.accounts.b.{item}" for item in ("cookie", "exits")]
    confirmed = await client.patch(
        "config", json={"scraping": {"site_config": {"javdb": {"accounts": {"b": None}}}}, "_confirm_clear": paths}
    )
    assert confirmed.status_code == 200, confirmed.text
    assert set(_site(app).accounts) == {"c"} and _site(app).cookie == {"remember_me_token": MAIN}


@pytest.mark.asyncio(loop_scope="function")
async def test_removed_proxy_exit_stays_removed(client: HttpxClient, app: FastAPI) -> None:
    both = {"b": {"url": EXIT}, "c": {"url": "http://c.exit.test:3"}}
    assert (await client.patch("config", json={"network": {"proxy_exits": both}})).status_code == 200
    gone = {"network": {"proxy_exits": {"b": {"url": EXIT}, "c": None}}, "_confirm_clear": ["network.proxy_exits.c"]}
    assert (await client.patch("config", json=gone)).status_code == 200
    assert set(app.state.runtime.config.hot.network.proxy_exits) == {"b"}


@pytest.mark.parametrize("name", ["B", "a@b", "", "a.b", "-a"])
@pytest.mark.asyncio(loop_scope="function")
async def test_bad_account_names_are_refused(client: HttpxClient, name: str) -> None:
    assert (await _patch(client, accounts={name: {"exits": ["direct"]}})).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_import_goes_to_the_chosen_account(client: HttpxClient, app: FastAPI) -> None:
    await _setup(client)
    resp = await client.post(
        f"{JAVDB}/cookies/import", params=B, json={"text": _export("_jdb_session", "NEW-FAKE"), "mode": "merge"}
    )
    assert resp.status_code == 200, resp.text
    site = _site(app)
    assert site.accounts["b"].cookie == {"remember_me_token": OTHER, "_jdb_session": "NEW-FAKE"}
    assert site.accounts["b"].cookie_expires == {"_jdb_session": float(FUTURE)} and site.accounts["b"].exits == ["b"]
    assert site.cookie == {"remember_me_token": MAIN}
    names = [i["name"] for i in (await client.get(f"{JAVDB}/cookies", params=B)).json()["items"]]
    assert sorted(names) == ["_jdb_session", "remember_me_token"]
    assert [i["name"] for i in (await client.get(f"{JAVDB}/cookies")).json()["items"]] == ["remember_me_token"]
    missing = await client.get(f"{JAVDB}/cookies", params={"account": "nope"})
    assert missing.status_code == 404


@pytest.mark.asyncio(loop_scope="function")
async def test_login_test_uses_the_account_cookie_and_exit(
    client: HttpxClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _setup(client)
    seen: list[tuple[str | None, Any]] = []

    async def request(_method: str, url: str, **kwargs: Any) -> Any:
        given = kwargs.get("cookies")
        seen.append((bound_session.get(), given() if callable(given) else given))

        class _Resp:
            status_code, text, headers = 200, '<a href="/users/profile">x</a>', dict[str, str]()

        _Resp.url = url  # type: ignore[attr-defined]
        return _Resp()

    monkeypatch.setattr(app.state.runtime.web_client, "request", request)
    body = (await client.post(f"{JAVDB}/cookies/test", params=B)).json()
    assert body["state"] == "logged_in", body
    key, cookies = seen[0]
    assert key == "javdb@b" and cookies["remember_me_token"] == OTHER
    assert connection_log().latest("javdb@b") is not None and connection_log().latest("javdb") is None


@pytest.mark.asyncio(loop_scope="function")
async def test_login_window_uses_the_account_login_exit_and_profile(client: HttpxClient, app: FastAPI) -> None:
    from amane.net.login_window import LoginWindowManager
    from tests.net.test_login_window import FakeLauncher, FakePage

    await _setup(client)
    launcher = FakeLauncher(FakePage())
    app.state.runtime.login_windows = LoginWindowManager(
        launcher=launcher, timeout=5, poll_interval=0.01, form_wait=1, close_delay=0, display_check=lambda: True
    )
    refused = await client.post(f"{JAVDB}/login", params=B)
    assert refused.status_code == 422 and refused.json()["detail"] == "missing_credentials"
    filled = await _patch(client, accounts={"b": {"login_username": "FAKE-USER", "login_password": "FAKE-PASS"}})
    assert filled.status_code == 200
    started = await client.post(f"{JAVDB}/login", params=B)
    assert started.status_code == 200 and started.json()["site"] == "javdb"
    assert (await client.get(f"{JAVDB}/login")).json()["state"] == "idle"  # 主账号的窗口不受影响
    for _ in range(300):
        if (await client.get(f"{JAVDB}/login", params=B)).json()["state"] != "running":
            break
        await asyncio.sleep(0.01)
    [(profile, proxy)] = launcher.launched
    assert profile.name == "javdb@b" and proxy == EXIT


@pytest.mark.asyncio(loop_scope="function")
async def test_login_window_of_a_site_without_other_accounts_keeps_the_site_proxy(
    client: HttpxClient, app: FastAPI
) -> None:
    from amane.net.login_window import LoginWindowManager
    from tests.net.test_login_window import FakeLauncher, FakePage

    launcher = FakeLauncher(FakePage())
    exits = await client.patch("config", json={"network": {"proxy_exits": {"b": {"url": EXIT}}}})
    assert exits.status_code == 200
    login = {"login_username": "U", "login_password": "P", "proxy": "http://site.test:9", "proxy_exits": ["b"]}
    for accounts, expected in (({}, "http://site.test:9"), ({"b": {"exits": ["direct"]}}, EXIT)):
        assert (await _patch(client, **login, accounts=accounts)).status_code == 200
        app.state.runtime.login_windows = LoginWindowManager(
            launcher=launcher, timeout=5, poll_interval=0.01, form_wait=1, close_delay=0, display_check=lambda: True
        )
        assert (await client.post(f"{JAVDB}/login")).status_code == 200

        async def closed() -> bool:
            return (await client.get(f"{JAVDB}/login")).json()["state"] != "running"

        await wait_until(closed)
        assert launcher.launched[-1][1] == expected


@pytest.mark.asyncio(loop_scope="function")
async def test_new_cookie_typed_into_an_account_drops_the_old_expiry(client: HttpxClient, app: FastAPI) -> None:
    past = time.time() - 3600
    await _setup(client, cookie_expires={"remember_me_token": past})
    typed = {"cookie": {"remember_me_token": "TYPED-FAKE"}, "cookie_expires": {"remember_me_token": past}}
    assert (await _patch(client, accounts={"b": typed})).status_code == 200
    account = _site(app).accounts["b"]
    assert account.cookie == {"remember_me_token": "TYPED-FAKE"} and account.cookie_expires == {}


@pytest.mark.asyncio(loop_scope="function")
async def test_login_window_exit_matches_the_scraping_exit(
    client: HttpxClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _setup(client)
    hot = app.state.runtime.config.hot
    main, other = login_exit(hot, "javdb", None), login_exit(hot, "javdb", "b")
    assert other is not None and other.proxy == EXIT
    assert main is not None and main.proxy == hot.network.proxy
    await _patch(client, accounts={"b": {"exits": ["gone"], "login_username": "U", "login_password": "P"}})
    assert (await client.post(f"{JAVDB}/login", params=B)).json()["detail"] == "unknown_exit"
    # 带着它的 cookie 从主账号的 IP 发出会掉登录: 登录检查一个请求也不发
    seen: list[str] = []

    async def request(_method: str, url: str, **_kwargs: Any) -> Any:
        seen.append(url)
        raise AssertionError(url)

    monkeypatch.setattr(app.state.runtime.web_client, "request", request)
    refused = await client.post(f"{JAVDB}/cookies/test", params=B)
    assert refused.status_code == 422 and refused.json()["detail"] == "unknown_exit"
    row = (await client.post("connections/site:javdb@b/check")).json()
    assert (row["level"], row["code"], seen) == ("warn", "account_exit_missing", [])


@pytest.mark.asyncio(loop_scope="function")
async def test_connections_page_has_one_row_per_account(client: HttpxClient, app: FastAPI) -> None:
    await _setup(client)
    app.state.runtime.sessions.trip_login("javdb@b")
    rows = {i["id"]: i for i in (await client.get("connections")).json()["items"]}
    main, other = rows["site:javdb"], rows["site:javdb@b"]
    assert (main["name"], main["account"], other["name"], other["account"]) == ("javdb", None, "javdb", "b")
    assert other["level"] == "error" and main["level"] != "error"
    assert (await _patch(client, accounts={"c": {"exits": ["direct"]}})).status_code == 200
    fresh = {i["id"]: i for i in (await client.get("connections")).json()["items"]}["site:javdb@c"]
    assert (fresh["level"], fresh["code"]) == ("warn", "account_unused")
    assert (await _patch(client, accounts={"b": {"enabled": False}})).status_code == 200
    rows = {i["id"]: i for i in (await client.get("connections")).json()["items"]}
    off = rows["site:javdb@b"]  # 仍列出, 才能在那一行里改回来
    assert (off["level"], off["code"], "test" in off["actions"]) == ("off", "disabled", False)
    disabled = await client.post(f"{JAVDB}/cookies/test", params=B)
    assert disabled.status_code == 409


@pytest.mark.asyncio(loop_scope="function")
async def test_login_lost_alert_names_the_account_and_retry_resumes_only_it(client: HttpxClient, app: FastAPI) -> None:
    await _setup(client)
    sessions = app.state.runtime.sessions
    sessions.trip_login("javdb")
    sessions.trip_login("javdb@b")
    alerts = {a["key"]: a["params"] for a in (await client.get("system/alerts")).json()["items"]}
    assert alerts["site_login_lost:javdb@b"] == {"site": "javdb", "account": "b"}
    assert alerts["site_login_lost:javdb"] == {"site": "javdb"}
    assert (await client.post(f"{JAVDB}/login-circuit/retry", params=B)).json()["open"] is False
    assert sessions.get("javdb").circuit_open() and not sessions.get("javdb@b").circuit_open()
