"""/api/network: 来源连通性探测的接线与 JSON 形状."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, NoReturn

import pytest

from amane.enums import BrowserBackendName, SiteName
from amane.net.backends import BackendProbe, ConnectedBrowser
from amane.net.browser import DEFAULT_BACKEND_ORDER
from amane.net.bucket_stats import BUCKET_STATS_KEY, BucketStats
from amane.net.errors import FailureKind, RequestError, RequestFailure
from amane.net.proxy_pool import ExitSpec

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi import FastAPI
    from httpx2 import AsyncClient as HttpxClient


class _Resp:
    """只提供探测读取的字段."""

    def __init__(self, text: str, status: int = 200) -> None:
        self.status_code = status
        self.url = "https://stub.example.test/"
        self.headers: dict[str, str] = {}
        self._text = text

    @property
    def text(self) -> str:
        return self._text


def _ok(url: str) -> _Resp:
    return _Resp("<html>ok</html>")


def _curl_error(url: str) -> NoReturn:
    raise RequestError(url, RequestFailure(kind=FailureKind.CURL, message="curl error"))


def _geo_restricted(url: str) -> _Resp:
    return _Resp("<html>not available in your region</html>")


def _stub_transport(app: FastAPI, monkeypatch: pytest.MonkeyPatch, handler: Callable[[str], _Resp]) -> list[str]:
    """替换唯一出站通道: 记录被探测的地址, 不真发网络."""
    urls: list[str] = []

    async def request(method: str, url: str, **kwargs: Any) -> _Resp:
        urls.append(url)
        return handler(url)

    monkeypatch.setattr(app.state.runtime.web_client, "request", request)
    return urls


@pytest.mark.asyncio(loop_scope="function")
async def test_network_check(client: HttpxClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """请求体形状与响应 JSON 形状.

    探测范围, 判定与原因分类在各自实现层覆盖 (tests/crawlers/test_connectivity.py 与 tests/net);
    这里只钉住端点特有的部分: 始终 200, 逐来源条目字段, 以及未探测时哪些字段为空.
    """
    # javlibrary 声明 needs_browser: 它的探测经浏览器后端, 不走被替换的出站通道, 会真实联网; 这里不探它.
    routes = app.state.runtime.config.hot.scraping.content_routes
    for content_type, sites in routes.items():
        routes[content_type] = [site for site in sites if site != SiteName.JAVLIBRARY]
    # (fork) javten 同样声明 needs_browser; avwikidb 只经过盾服务, 这里没配: 兜底路由里都去掉, 不探它们.
    rescue = app.state.runtime.config.hot.scraping.rescue_routes
    for content_type, sites in rescue.items():
        rescue[content_type] = [site for site in sites if site not in (SiteName.JAVTEN, SiteName.AVWIKIDB)]
    # 演员来源 xslist 同样声明 needs_browser.
    actors = app.state.runtime.config.hot.actor_scraping
    actors.profile_sites = [site for site in actors.profile_sites if site != SiteName.XSLIST]
    # 省略 body 与空对象走同一分支: 探测当前热配置真正会请求的全部来源.
    for body in (None, {}):
        urls = _stub_transport(app, monkeypatch, _ok)

        resp = await client.post("network/check", json=body)

        assert resp.status_code == 200
        items = resp.json()["items"]
        by_id = {item["source_id"]: item for item in items}
        assert len(items) == len(by_id)
        assert {"dmm", "javdb", "gfriends"} <= set(by_id)
        assert (by_id["dmm"]["kind"], by_id["gfriends"]["kind"]) == ("film", "actor")
        # 假通道恒成功, 因此不出现 failed; skipped 是来源自己声明不探测 (离线镜像 / 缺凭据).
        assert "failed" not in {item["status"] for item in items}
        assert {item["url"] for item in items if item["status"] == "ok"} == set(urls)
        # 只有真探测过的条目才有耗时: 界面据此显示「—」而不是 0 ms.
        assert all(item["elapsed_ms"] is not None for item in items if item["status"] == "ok")
        assert all(item["elapsed_ms"] is None for item in items if item["status"] != "ok")
        # 结论与结构化原因一一对应: 失败带 reason, 未探测带 skip_reason, 其余两者皆空.
        for item in items:
            assert (item["reason"] is not None) == (item["status"] == "failed")
            assert (item["skip_reason"] is not None) == (item["status"] == "skipped")

    # 单点重试: 只探传入的那一个来源.
    urls = _stub_transport(app, monkeypatch, _ok)

    resp = await client.post("network/check", json={"source_ids": ["javdb"]})

    assert resp.status_code == 200
    (item,) = resp.json()["items"]
    assert (item["source_id"], item["kind"], item["status"]) == ("javdb", "film", "ok")
    assert urls == [item["url"]]

    # 不存在的来源计入条目报 skipped, 不当作失败; 原因走枚举, 界面按它本地化.
    _stub_transport(app, monkeypatch, _ok)

    resp = await client.post("network/check", json={"source_ids": ["nope", "javdb"]})

    assert resp.status_code == 200
    by_id = {item["source_id"]: item for item in resp.json()["items"]}
    assert (
        by_id["nope"]["status"],
        by_id["nope"]["skip_reason"],
        by_id["nope"]["reason"],
        by_id["nope"]["elapsed_ms"],
    ) == ("skipped", "unknown_source", None, None)
    assert by_id["javdb"]["status"] == "ok"

    # 失败只进条目: 端点仍 200; 没走到 HTTP 的失败没有状态码.
    failure_cases: list[tuple[Callable[[str], _Resp], str, int | None]] = [
        (_curl_error, "network", None),
        (_geo_restricted, "geo_restricted", 200),
    ]
    for stub, reason, http_status in failure_cases:
        _stub_transport(app, monkeypatch, stub)

        resp = await client.post("network/check", json={"source_ids": ["javdb"]})

        assert resp.status_code == 200
        (item,) = resp.json()["items"]
        assert (item["status"], item["reason"], item["http_status"]) == ("failed", reason, http_status)


@pytest.mark.asyncio(loop_scope="function")
async def test_browser_backend_report(client: HttpxClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """形状与来源: 每行一个后端, ``selected`` 取热配置, 探测参数取热配置."""
    seen: dict[str, object] = {}

    async def fake_probe(*, solver_url: str, bsk_path: str | None = None) -> tuple[BackendProbe, ...]:
        seen["args"] = (solver_url, bsk_path)
        return (
            BackendProbe(
                backend=BrowserBackendName.BSK,
                available=True,
                detail="ok",
                version="0.3.3",
                browsers=(ConnectedBrowser("b1", "edge", "0.3.3", False),),
            ),
            BackendProbe(backend=BrowserBackendName.SOLVER, available=False, detail="无法连接 solver"),
        )

    monkeypatch.setattr("amane.api.routes.network.probe_backends", fake_probe)

    resp = await client.get("network/browser")

    assert resp.status_code == 200
    body = resp.json()
    browser = app.state.runtime.config.hot.network.browser
    assert body["selected"] == [backend.value for backend in browser.backend or DEFAULT_BACKEND_ORDER]
    assert seen["args"] == (browser.solver_url, browser.bsk_path)
    assert [item["backend"] for item in body["items"]] == ["bsk", "solver"]
    bsk, solver = body["items"]
    assert (bsk["available"], bsk["version"], bsk["detail"]) == (True, "0.3.3", "ok")
    assert bsk["browsers"] == [
        {"instance_id": "b1", "name": "edge", "extension_version": "0.3.3", "unresponsive": False}
    ]
    assert (solver["available"], solver["detail"], solver["browsers"]) == (False, "无法连接 solver", [])


@pytest.mark.asyncio
async def test_exit_status_lists_names_and_cooling_but_never_addresses(app: FastAPI, client: HttpxClient) -> None:
    """GET /network/exits: 池里出口的冷却与不可达状态; 只有名字与秒数."""
    empty = await client.get("network/exits")
    assert empty.status_code == 200 and empty.json() == {
        "exits": [],
        "buckets": [],
        "rate_headers": [],
        "surfshark": {"state": "off", "problem": None, "retry_in_s": 0, "list_problem": None, "nodes": []},
        "paused": {},
    }
    health = app.state.runtime.exit_health
    spec = ExitSpec("jp1", "http://FAKE-USER:FAKE-PW-1@jp1.exit.test:1", "jp", "g", "jp1-key")
    health.cool(spec, "web.archive.org", 90)
    health.mark_down(spec, "web.archive.org")
    body = (await client.get("network/exits")).json()
    [row] = body["exits"]
    assert row["name"] == "jp1" and row["down_s"] > 0 and 0 < row["cooling"]["web.archive.org"] <= 90
    assert "exit.test" not in str(body) and "FAKE-PW-1" not in str(body)


@pytest.mark.asyncio
async def test_exit_status_lists_rate_buckets_by_queue_then_usage(app: FastAPI, client: HttpxClient) -> None:
    """(fork) GET /network/exits 的 buckets: 各限速桶 (主机 × 出口标签) 的排队数与发出数, 排队多的在前; 只有主机名与标签."""
    stats = app.state.runtime.exit_health.extra(BUCKET_STATS_KEY, BucketStats)
    stats.sent("img.example.test", "jp1")
    stats.sent("img.example.test", "jp1")
    stats.enter_wait("javdb.com", "site")
    stats.sent("javdb.com", "site")
    body = (await client.get("network/exits")).json()
    assert body["buckets"] == [
        {"host": "javdb.com", "exit": "site", "waiting": 1, "sent_1h": 1, "sent_24h": 1},
        {"host": "img.example.test", "exit": "jp1", "waiting": 0, "sent_1h": 2, "sent_24h": 2},
    ]


@pytest.mark.asyncio
async def test_exit_status_shows_paused_sites_and_why_nodes_are_unavailable(app: FastAPI, client: HttpxClient) -> None:
    """(fork) 整站暂停的剩余时间, 以及启用了节点却没填私钥时的原因 (告警栏同样提示)."""
    app.state.runtime.exit_health.pause_host("www.av-league.com", 600)
    saved = await client.patch("config", json={"network": {"surfshark": {"enabled": True}}})
    assert saved.status_code == 200
    body = (await client.get("network/exits")).json()
    assert 0 < body["paused"]["www.av-league.com"] <= 600
    assert body["surfshark"]["problem"] == "没有填写 Surfshark 的 WireGuard 私钥"
    alerts = (await client.get("system/alerts")).json()["items"]
    assert [a["code"] for a in alerts if a["code"].startswith("surfshark")] == ["surfshark_unavailable"]
