"""``GET /api/connections`` 与 ``POST /api/connections/{id}/check``: 登录与连接状态汇总 (只读判定, 响应不含 cookie / 密钥值)."""

from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING, Any, cast

import pytest

from amane.connections.checks import ConnectionChecker
from amane.connections.collector import reset_probe_cache
from amane.connections.log import KEY_INVALID, TRIGGER_REQUEST, connection_log
from amane.net.anon_wall import anon_walls
from amane.release import ReleaseChecker, ReleaseSnapshot

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient as HttpxClient

SECRET = "FAKE-SECRET-VALUE"
FUTURE = int(time.time()) + 90 * 86400
SOON = int(time.time()) + 3 * 86400


class _Release:
    """代替 GitHub 的发布列表; 默认查不到."""

    latest: str | None = None

    def __init__(self) -> None:
        self.forced: list[bool] = []


@pytest.fixture(autouse=True)
def release(monkeypatch: pytest.MonkeyPatch) -> _Release:
    stub = _Release()

    async def fetch(self: ReleaseChecker, *, force: bool, **kwargs: Any) -> ReleaseSnapshot:
        stub.forced.append(force)
        return ReleaseSnapshot(stub.latest, "https://example.com/r" if stub.latest else None, 1.0)

    monkeypatch.setattr(ReleaseChecker, "fetch", fetch)
    return stub


@pytest.fixture(autouse=True)
def _clean() -> Any:
    connection_log().reset()
    reset_probe_cache()
    anon_walls().reset()
    yield
    connection_log().reset()
    reset_probe_cache()
    anon_walls().reset()


def _cookies(*items: dict[str, Any]) -> str:
    return json.dumps({"url": "https://www.javlibrary.com", "cookies": list(items)})


def _c(name: str, **kw: Any) -> dict[str, Any]:
    return {"name": name, "value": SECRET, "domain": ".javlibrary.com", "path": "/", **kw}


class _Resp:
    def __init__(self, text: str) -> None:
        self.status_code = 200
        self.url = "https://www.javlibrary.com/cn/"
        self.headers: dict[str, str] = {}
        self.text = text


def _stub(app: FastAPI, monkeypatch: pytest.MonkeyPatch, html: str) -> list[Any]:
    calls: list[Any] = []

    async def request(method: str, url: str, **kwargs: Any) -> _Resp:
        calls.append(url)
        return _Resp(html)

    monkeypatch.setattr(app.state.runtime.web_client, "request", request)
    return calls


async def _direct(client: HttpxClient, app: FastAPI) -> None:
    """javlibrary 声明已知被挡 (needs_browser): 测试里关掉浏览器, 让探测走被替身接住的直连."""
    site = app.state.runtime.config.hot.scraping.site_config["javlibrary"]
    patched = await client.patch(
        "config",
        json={"scraping": {"site_config": {"javlibrary": {**site.model_dump(mode="json"), "use_browser": "off"}}}},
    )
    assert patched.status_code == 200


async def _items(client: HttpxClient) -> dict[str, dict[str, Any]]:
    resp = await client.get("connections")
    assert resp.status_code == 200, resp.text
    assert SECRET not in resp.text
    body = resp.json()
    assert sum(body["counts"].values()) == len(body["items"])
    return {item["id"]: item for item in body["items"]}


@pytest.mark.asyncio(loop_scope="function")
async def test_lists_every_declared_source(client: HttpxClient) -> None:
    items = await _items(client)
    # 登录站与密钥站来自代码里的声明, 不写死: 这里只核对已知声明的站都在
    for expected in ("site:javdb", "site:javlibrary", "site:fc2ppvdb", "forum:x999x"):
        assert expected in items, expected
    for expected in ("key:javstash", "key:stashdb", "key:dmm_affiliate"):
        assert expected in items, expected
    for expected in ("service:llm", "service:r18dev", "service:media_server"):
        assert expected in items, expected
    assert items["key:dmm_affiliate"]["level"] == "off"
    assert items["service:media_server"]["level"] == "off"
    assert items["service:r18dev"]["level"] == "off"
    assert items["service:llm"]["level"] == "off"
    # 没配 cookie 也没配过账号: 游客模式 (黄)
    assert (items["site:javdb"]["level"], items["site:javdb"]["code"]) == ("warn", "guest_mode")
    # 启用了 (在路由里) 但没填密钥: 黄
    assert (items["key:javstash"]["level"], items["key:javstash"]["code"]) == ("warn", "key_missing")


@pytest.mark.asyncio(loop_scope="function")
async def test_anonymous_wall_cooldown_shows_yellow_with_until(client: HttpxClient) -> None:
    anon_walls().configure(1, 10)
    anon_walls().note_wall("javdb")
    item = (await _items(client))["site:javdb"]
    assert (item["level"], item["code"]) == ("warn", "anon_wall_cooldown")
    assert item["until"] > time.time()


@pytest.mark.asyncio(loop_scope="function")
async def test_login_check_turns_status_green_then_red(
    client: HttpxClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Q509: 重新导入 cookie 后状态页即时更新."""
    await client.post(
        "config/sites/javlibrary/cookies/import",
        json={"text": _cookies(_c("userid", expirationDate=FUTURE), _c("session", expirationDate=FUTURE))},
    )
    await _direct(client, app)
    item = (await _items(client))["site:javlibrary"]
    assert (item["level"], item["code"]) == ("warn", "not_verified")
    assert item["cookie_set"] is True and item["cookie_expires_at"] == float(FUTURE)

    _stub(app, monkeypatch, "<title>我的帐号 - JAVLibrary</title>")
    resp = await client.post("connections/site:javlibrary/check")
    assert resp.status_code == 200, resp.text
    assert (resp.json()["level"], resp.json()["code"]) == ("ok", "logged_in")
    assert resp.json()["checks"][0]["trigger"] == "manual"

    _stub(app, monkeypatch, "<title>登入 - JAVLibrary</title>")
    resp = await client.post("connections/site:javlibrary/check")
    body = resp.json()
    assert (body["level"], body["code"], body["paused"]) == ("error", "logged_out", True)
    assert [c["state"] for c in body["checks"]] == ["logged_out", "logged_in"]

    # 重新导入 cookie: 旧 cookie 的「未登录」不再当现状, 历史保留
    await client.post(
        "config/sites/javlibrary/cookies/import",
        json={"text": _cookies(_c("userid", expirationDate=FUTURE), _c("session", expirationDate=FUTURE))},
    )
    item = (await _items(client))["site:javlibrary"]
    assert item["code"] != "logged_out" and item["paused"] is False
    assert connection_log().latest("javlibrary") is None
    assert [o.state for o in connection_log().history("javlibrary")] == ["logged_out", "logged_in"]


@pytest.mark.asyncio(loop_scope="function")
async def test_cookie_expiring_and_lost(client: HttpxClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    await client.post(
        "config/sites/javlibrary/cookies/import",
        json={"text": _cookies(_c("userid", expirationDate=SOON), _c("session", expirationDate=SOON))},
    )
    await _direct(client, app)
    _stub(app, monkeypatch, "<title>我的帐号 - JAVLibrary</title>")
    await client.post("connections/site:javlibrary/check")
    item = (await _items(client))["site:javlibrary"]
    assert (item["level"], item["code"]) == ("warn", "cookie_expiring")
    assert item["params"]["days"] in {"2", "3"}

    # 配过登录 cookie 之后 cookie 没了: 红色「Cookie 丢失」
    cfg = app.state.runtime.config.hot.scraping.site_config["javlibrary"]
    assert connection_log().had_cookie("javlibrary")
    cfg.cookie.clear()
    cfg.cookie_expires.clear()
    item = (await _items(client))["site:javlibrary"]
    assert (item["level"], item["code"], item["paused"]) == ("error", "cookie_missing", True)


@pytest.mark.asyncio(loop_scope="function")
async def test_key_rejected_by_site_is_red(client: HttpxClient, app: FastAPI) -> None:
    cfg = app.state.runtime.config.hot.scraping.site_config["javstash"]
    cfg.api_token, cfg.api_user = SECRET, "someone"
    item = (await _items(client))["key:javstash"]
    assert (item["level"], item["code"], item["account_set"]) == ("ok", "key_set", True)
    connection_log().observe("javstash", TRIGGER_REQUEST, KEY_INVALID, "http_401")
    item = (await _items(client))["key:javstash"]
    assert (item["level"], item["code"], item["paused"]) == ("error", "key_invalid", True)


@pytest.mark.asyncio(loop_scope="function")
async def test_unknown_and_uncheckable_ids(client: HttpxClient) -> None:
    assert (await client.post("connections/site:nope/check")).status_code == 404
    assert (await client.post("connections/key:javstash/check")).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_checker_skips_paused_sites_and_records(
    client: HttpxClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    await client.post(
        "config/sites/javlibrary/cookies/import",
        json={"text": _cookies(_c("userid", expirationDate=FUTURE), _c("session", expirationDate=FUTURE))},
    )
    await _direct(client, app)
    calls = _stub(app, monkeypatch, "<title>我的帐号 - JAVLibrary</title>")
    monkeypatch.setattr("amane.connections.checks.SITE_GAP_S", 0.0)
    runtime = app.state.runtime
    checker = ConnectionChecker(runtime)

    outcome = await checker.tick()
    assert outcome["javlibrary"] is None and len(calls) == 1
    assert outcome["javdb"] == "no_cookie"  # 没配 cookie 的站不发请求
    assert connection_log().history("javlibrary")[0].trigger == "scheduled"

    # 账号停用中: 不发请求
    runtime.sessions.suspend("javlibrary", time.time() + 3600)
    assert (await checker.tick())["javlibrary"] == "suspended"
    assert len(calls) == 1
    runtime.sessions.clear_suspension("javlibrary")
    cast("Any", runtime.sessions.get("javlibrary")).login_lost = True
    assert (await checker.tick())["javlibrary"] == "circuit_open"
    assert len(calls) == 1


class _StubMedia:
    outcome: Exception | None = None

    def __init__(self, cfg: Any) -> None:
        pass

    async def __aenter__(self) -> _StubMedia:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def ping(self) -> None:
        if _StubMedia.outcome is not None:
            raise _StubMedia.outcome


@pytest.mark.asyncio(loop_scope="function")
async def test_media_server_probe_outcomes_and_cache(
    client: HttpxClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    from amane.media_server import MediaServerAuthError, MediaServerError

    cfg = app.state.runtime.config.hot.media_server
    cfg.url, cfg.api_key = "http://media.test", SECRET
    monkeypatch.setattr("amane.connections.collector.MediaServerClient", _StubMedia)
    _StubMedia.outcome = None
    item = (await _items(client))["service:media_server"]
    assert (item["level"], item["code"]) == ("ok", "connected")

    # 缓存期内不再探测; 「重新检查」绕过缓存
    _StubMedia.outcome = MediaServerAuthError("401")
    assert (await _items(client))["service:media_server"]["code"] == "connected"
    resp = await client.post("connections/service:media_server/check")
    assert (resp.json()["level"], resp.json()["code"]) == ("error", "auth_failed")

    _StubMedia.outcome = MediaServerError("down")
    resp = await client.post("connections/service:media_server/check")
    assert resp.json()["code"] == "unreachable"
    _StubMedia.outcome = None


@pytest.mark.asyncio(loop_scope="function")
async def test_llm_model_missing_is_red_with_model_name(client: HttpxClient, app: FastAPI) -> None:
    from amane.llm.local_service import ServiceStatus

    status = ServiceStatus(
        enabled=True,
        llm_enabled=True,
        local=True,
        running=True,
        warn_not_running=False,
        model="some-model",
        model_listed=False,
        models_dir_set=False,
        translation_pause="model_missing",
    )

    async def fake_status() -> ServiceStatus:
        return status

    app.state.runtime.llm_service.status = fake_status
    item = (await _items(client))["service:llm"]
    assert (item["level"], item["code"], item["paused"]) == ("error", "model_missing_no_dir", True)
    assert item["params"]["model"] == "some-model" and item["actions"] == ["settings"]


@pytest.mark.asyncio(loop_scope="function")
async def test_official_release_is_tracked(client: HttpxClient, release: _Release) -> None:
    item = (await _items(client))["service:amane"]
    assert (item["group"], item["level"], item["code"]) == ("local", "warn", "upstream_unknown")
    assert item["actions"] == ["recheck"] and "url" not in item["params"]

    # 没查到的结果也缓存一会儿; 「重新检查」现在就查
    release.latest = "v999.0.0"
    assert (await _items(client))["service:amane"]["code"] == "upstream_unknown"
    assert release.forced == [False]
    item = (await client.post("connections/service:amane/check")).json()
    assert release.forced == [False, True]
    assert (item["level"], item["code"], item["paused"]) == ("warn", "upstream_newer", False)
    assert (item["params"]["latest"], item["params"]["url"]) == ("999.0.0", "https://example.com/r")
    assert item["actions"] == ["copy_update", "recheck"] and item["last_verified_at"] == 1.0

    release.latest = f"v{item['params']['current']}"
    item = (await client.post("connections/service:amane/check")).json()
    assert (item["level"], item["code"], item["actions"]) == ("ok", "upstream_latest", ["recheck"])


@pytest.mark.asyncio(loop_scope="function")
async def test_slow_github_does_not_hold_up_the_page(client: HttpxClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(self: ReleaseChecker, **kwargs: Any) -> ReleaseSnapshot:
        await asyncio.sleep(60)
        raise AssertionError

    monkeypatch.setattr(ReleaseChecker, "fetch", never)
    monkeypatch.setattr("amane.connections.collector.PROBE_TIMEOUT_S", 0.05)
    assert (await _items(client))["service:amane"]["code"] == "upstream_unknown"
