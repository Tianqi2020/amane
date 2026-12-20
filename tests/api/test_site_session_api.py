"""站点会话的设置回写、告警栏接口、熔断重试接口; 自造假值, 响应不得含 cookie 值."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.app.runtime import make_cookie_persister
from amane.config.clear_guard import ClearConfirmRequired

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient as HttpxClient

OLD, NEW = "OLD-FAKE-VALUE", "NEW-FAKE-VALUE"


async def _login_alerts(client: HttpxClient) -> list[dict]:
    """只看站点登录失效的告警 (缺可选依赖的告警取决于运行环境装没装 browser extra)."""
    items = (await client.get("system/alerts")).json()["items"]
    return [i for i in items if i["code"] == "site_login_lost"]


@pytest.mark.asyncio(loop_scope="function")
async def test_persist_writes_settings_and_stays_masked(client: HttpxClient, app: FastAPI) -> None:
    runtime = app.state.runtime
    resp = await client.patch(
        "config",
        json={
            "scraping": {
                "site_config": {
                    "javdb": {
                        **runtime.config.hot.scraping.site_config["javdb"].model_dump(mode="json"),
                        "cookie": {"remember_me_token": OLD},
                    }
                }
            }
        },
    )
    assert resp.status_code == 200, resp.text
    other_before = runtime.config.hot.scraping.site_config["javlibrary"].model_dump()
    persist = make_cookie_persister(runtime.config)
    # (fork) 回写不能悄悄去掉设置里已存的项 (会话那边保留它们, 见 net/site_session.py::_keep_saved_cookies)
    with pytest.raises(ClearConfirmRequired):
        persist("javdb", {"sid": NEW}, {"sid": 4_000_000_000.0}, None)
    persist("javdb", {"remember_me_token": OLD, "sid": NEW}, {"sid": 4_000_000_000.0}, None)
    cfg = runtime.config.hot.scraping.site_config["javdb"]
    assert cfg.cookie == {"remember_me_token": OLD, "sid": NEW} and cfg.cookie_expires == {"sid": 4_000_000_000.0}
    assert runtime.config.hot.scraping.site_config["javlibrary"].model_dump() == other_before  # 不碰别的站
    shown = await client.get("config")
    assert NEW not in shown.text and OLD not in shown.text  # 接口返回设置时 cookie 值仍遮蔽
    text = runtime.config.cold.config_path.read_text(encoding="utf-8")
    assert NEW in text  # 已落盘


@pytest.mark.asyncio(loop_scope="function")
async def test_login_circuit_alert_and_retry(client: HttpxClient, app: FastAPI) -> None:
    runtime = app.state.runtime
    await client.patch(
        "config",
        json={
            "scraping": {
                "site_config": {
                    "javdb": {
                        **runtime.config.hot.scraping.site_config["javdb"].model_dump(mode="json"),
                        "cookie": {"remember_me_token": OLD},
                    }
                }
            }
        },
    )
    assert await _login_alerts(client) == []
    runtime.sessions.trip_login("javdb", "marker")
    items = await _login_alerts(client)
    assert [(i["code"], i["severity"], i["params"]) for i in items] == [("site_login_lost", "error", {"site": "javdb"})]
    state = (await client.get("config/sites/javdb/login-circuit")).json()
    assert state["open"] is True and state["detail"] == "login_required"
    retried = await client.post("config/sites/javdb/login-circuit/retry")
    assert retried.json()["open"] is False
    assert await _login_alerts(client) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_importing_cookies_releases_circuit(client: HttpxClient, app: FastAPI) -> None:
    runtime = app.state.runtime
    await client.patch(
        "config",
        json={
            "scraping": {
                "site_config": {
                    "javdb": {
                        **runtime.config.hot.scraping.site_config["javdb"].model_dump(mode="json"),
                        "cookie": {"remember_me_token": OLD},
                    }
                }
            }
        },
    )
    runtime.sessions.trip_login("javdb")
    text = '{"url":"https://javdb.com","cookies":[{"name":"remember_me_token","value":"IMPORTED-FAKE","domain":".javdb.com","path":"/"}]}'
    assert (await client.post("config/sites/javdb/cookies/import", json={"text": text})).status_code == 200
    assert runtime.sessions.get("javdb").circuit_open() is False
    assert await _login_alerts(client) == []


async def _set_cookie(client: HttpxClient, app: FastAPI, cookie: dict[str, str]) -> None:
    runtime = app.state.runtime
    resp = await client.patch(
        "config",
        json={
            "scraping": {
                "site_config": {
                    "javdb": {
                        **runtime.config.hot.scraping.site_config["javdb"].model_dump(mode="json"),
                        "cookie": cookie,
                    }
                }
            }
        },
    )
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio(loop_scope="function")
async def test_importing_identical_cookie_value_still_releases_circuit(client: HttpxClient, app: FastAPI) -> None:
    """导入的值与原来完全相同: 配置没变化, 重建里的 sync 不会重置会话, 但导入本身就要解除熔断."""
    runtime = app.state.runtime
    await _set_cookie(client, app, {"remember_me_token": "SAME-FAKE"})
    runtime.sessions.trip_login("javdb")
    assert runtime.sessions.get("javdb").circuit_open() is True
    text = '{"url":"https://javdb.com","cookies":[{"name":"remember_me_token","value":"SAME-FAKE","domain":".javdb.com","path":"/"}]}'
    assert (await client.post("config/sites/javdb/cookies/import", json={"text": text})).status_code == 200
    assert runtime.sessions.get("javdb").circuit_open() is False


@pytest.mark.asyncio(loop_scope="function")
async def test_successful_login_test_releases_circuit(
    client: HttpxClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    from amane.api.routes import site_cookies
    from amane.crawlers.login_probe import LoginCheck, LoginState

    runtime = app.state.runtime
    await _set_cookie(client, app, {"remember_me_token": "S-FAKE"})
    runtime.sessions.trip_login("javdb")

    async def fake_check(*_: object, **__: object) -> LoginCheck:
        return LoginCheck(LoginState.LOGGED_OUT)

    monkeypatch.setattr(site_cookies, "check_login", fake_check)
    assert (await client.post("config/sites/javdb/cookies/test")).status_code == 200
    assert runtime.sessions.get("javdb").circuit_open() is True  # 仍是未登录: 不解除

    async def fake_ok(*_: object, **__: object) -> LoginCheck:
        return LoginCheck(LoginState.LOGGED_IN, marker="m")

    monkeypatch.setattr(site_cookies, "check_login", fake_ok)
    assert (await client.post("config/sites/javdb/cookies/test")).status_code == 200
    assert runtime.sessions.get("javdb").circuit_open() is False


@pytest.mark.asyncio(loop_scope="function")
async def test_circuit_detail_is_a_fixed_category(client: HttpxClient, app: FastAPI) -> None:
    """来源 (含插件) 给的 detail 文本不原样返回: 只有固定类别."""
    runtime = app.state.runtime
    await _set_cookie(client, app, {"remember_me_token": "S-FAKE"})
    runtime.sessions.trip_login("javdb", "token=SECRET-FAKE-IN-DETAIL")
    shown = await client.get("config/sites/javdb/login-circuit")
    assert shown.json()["detail"] == "login_required"
    assert "SECRET-FAKE-IN-DETAIL" not in shown.text
