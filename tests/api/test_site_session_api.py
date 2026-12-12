"""站点会话的设置回写、告警栏接口、熔断重试接口; 自造假值, 响应不得含 cookie 值."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.app.runtime import make_cookie_persister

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
                        "cookie": {"sid": OLD},
                    }
                }
            }
        },
    )
    assert resp.status_code == 200, resp.text
    other_before = runtime.config.hot.scraping.site_config["javlibrary"].model_dump()
    make_cookie_persister(runtime.config)("javdb", {"sid": NEW}, {"sid": 4_000_000_000.0})
    cfg = runtime.config.hot.scraping.site_config["javdb"]
    assert cfg.cookie == {"sid": NEW} and cfg.cookie_expires == {"sid": 4_000_000_000.0}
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
                        "cookie": {"sid": OLD},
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
    assert state["open"] is True and state["detail"] == "marker"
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
                        "cookie": {"sid": OLD},
                    }
                }
            }
        },
    )
    runtime.sessions.trip_login("javdb")
    text = '{"url":"https://javdb.com","cookies":[{"name":"sid","value":"IMPORTED-FAKE","domain":".javdb.com","path":"/"}]}'
    assert (await client.post("config/sites/javdb/cookies/import", json={"text": text})).status_code == 200
    assert runtime.sessions.get("javdb").circuit_open() is False
    assert await _login_alerts(client) == []
