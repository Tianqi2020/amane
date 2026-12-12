"""/api/config/sites/{site}/cookies: 导入、列出、测试登录. 全部用自造假值; 响应与日志不得含 cookie 值."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any, cast

import pytest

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

    seen = _stub(app, monkeypatch, '<a href="logout.php">x</a><a href="login.php">y</a>')
    resp = await client.post("config/sites/javlibrary/cookies/test")
    assert resp.status_code == 200
    body = resp.json()
    assert (body["state"], body["marker"], body["sent_cookies"]) == ("logged_in", "logout.php", ["dm"])
    assert body["url"].endswith("/cn/") and SECRET not in resp.text
    assert seen == [{"dm": SECRET}]  # 过期项没有发出

    _stub(app, monkeypatch, '<a href="login.php">y</a>')
    body = (await client.post("config/sites/javlibrary/cookies/test")).json()
    assert (body["state"], body["marker"]) == ("logged_out", "login.php")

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
