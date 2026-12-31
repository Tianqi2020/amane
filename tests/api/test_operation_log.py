"""写请求总记录与经接口写入时记下的操作者."""

import asyncio
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi import FastAPI
from httpx2 import ASGITransport, AsyncClient

from amane.api import middleware
from amane.api.routes import API_PREFIX
from amane.api.ui_session import HEADER_TOKEN
from amane.db.repository import Repository
from tests.api.conftest import as_script, ui_headers
from tests.api.test_auth import TOKEN, make_token_app
from tests.helpers import LOAD_TOLERANT_TIMEOUT

_APPROVAL = "go ahead and add it"
_NAMED = {"X-Amane-Operator": "sync-script", "X-Amane-Approval": quote(_APPROVAL)}
_SECRET = "do-not-store-this"


async def _keep(client: AsyncClient, name: str, headers: dict[str, str]) -> None:
    body = {"source_name": f"{name}{_SECRET}", "action": "keep"}
    resp = await client.put(f"genres/mappings?note={_SECRET}", json=body, headers=headers)
    assert resp.status_code == 204, resp.text


async def _kept(repo: Repository) -> dict[str, str | None]:
    rows = await repo.list_genre_mappings()
    return {r.source_name.removesuffix(_SECRET): r.operator for r in rows if r.source_name.endswith(_SECRET)}


@pytest.mark.asyncio(loop_scope="function")
async def test_every_write_is_logged_with_its_operator_and_without_content(
    client: AsyncClient, repo: Repository
) -> None:
    ui = {name: client.headers[name] for name in ("Cookie", HEADER_TOKEN)}
    as_script(client)  # 夹具默认按界面发; 这里要看脚本
    # 脚本不带头: api, 不能记成 ui (用不限人工的接口)
    assert (await client.post("tasks/worker/pause")).status_code == 200
    await _keep(client, "写法乙", ui)
    await _keep(client, "写法丙", _NAMED)
    assert (await client.patch("tag-translations/999999", json={"translated": "x"}, headers=ui)).status_code == 404
    assert (await client.get("genres/changes")).status_code == 200  # 读请求不记

    assert await _kept(repo) == {"写法乙": "ui", "写法丙": "api:sync-script"}

    body = (await client.get("operation-log")).json()
    assert body["total"] == 4
    newest = body["items"][0]
    assert (newest["operator"], newest["method"], newest["status"]) == ("ui", "PATCH", 404)
    assert newest["path"] == "/api/tag-translations/999999"
    assert newest["route"].endswith("/tag-translations/{translation_id}")
    assert newest["request_id"]
    assert [i["operator"] for i in body["items"]] == ["ui", "api:sync-script", "ui", "api"]
    assert [i["approval"] for i in body["items"]] == [None, _APPROVAL, None, None]  # 只有脚本带原话放行的记原话
    assert _SECRET not in (await client.get("operation-log")).text

    async def total(**params: str) -> int:
        return (await client.get("operation-log", params=params)).json()["total"]

    assert (await total(operator="api"), await total(operator="ui")) == (2, 2)
    assert (await total(since="2000-01-01T00:00:00Z"), await total(until="2000-01-01T00:00:00Z")) == (4, 0)


@pytest.mark.asyncio(loop_scope="function")
async def test_failed_log_write_does_not_block_the_request(
    client: AsyncClient, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(_row: object) -> None:
        raise RuntimeError("disk full")

    lost: list[str] = []
    monkeypatch.setattr(repo, "add_operation", broken)
    monkeypatch.setattr(middleware.failures, "lost", lambda key, _title, _error: lost.append(key))
    await _keep(client, "写法甲", {})
    assert await _kept(repo) == {"写法甲": "ui"}
    assert lost == ["operation_log"]  # (fork, Q404) 进告警栏, 不只写日志


@pytest.mark.asyncio(loop_scope="function")
async def test_requests_rejected_before_authentication_are_not_logged(tmp_path: Path) -> None:
    app = make_token_app(tmp_path, TOKEN)
    body = {"source_name": "写法甲", "action": "keep"}
    async with app.router.lifespan_context(app):
        outside = ASGITransport(app=app, client=("203.0.113.9", 1234))
        async with AsyncClient(transport=outside, base_url=f"http://test{API_PREFIX}/") as far:
            assert (await far.put("genres/mappings", json=body)).status_code == 403
        async with AsyncClient(transport=ASGITransport(app=app), base_url=f"http://test{API_PREFIX}/") as near:
            assert (await near.put("genres/mappings", json=body)).status_code == 401
            auth = {"Authorization": f"Bearer {TOKEN}", **await ui_headers(app)}
            assert (await near.put("genres/mappings", json={}, headers=auth)).status_code == 422
            assert (
                await near.patch("tag-translations/999999", json={"translated": "x"}, headers=auth)
            ).status_code == 404
            logged = (await near.get("operation-log", headers=auth)).json()
    assert [item["status"] for item in logged["items"]] == [404, 422]


@pytest.mark.asyncio(loop_scope="function")
async def test_callbacks_and_read_only_tools_are_not_logged(client: AsyncClient) -> None:
    await client.post("webhooks/clouddrive", json={})
    assert (await client.post("tools/sql_explore", json={"args": {"sql": "SELECT 1"}})).status_code == 200
    assert (await client.get("operation-log")).json()["total"] == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_a_raising_request_does_not_wait_for_a_stuck_log_write(
    app: FastAPI, client: AsyncClient, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 应用的第一个写请求要现建全部路由 (本机约 1 秒, CI 带覆盖率并行时更久), 先发掉, 不算进下面的时限
    assert (await client.post("tasks/worker/resume")).status_code == 200
    release = asyncio.Event()

    async def stuck(_row: object) -> None:
        await release.wait()

    def boom(_paused: bool) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(repo, "add_operation", stuck)
    monkeypatch.setattr(app.state.runtime.worker, "set_paused", boom)
    monkeypatch.setattr(middleware, "_FAILED_LOG_WAIT", 0.05)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url=f"http://test{API_PREFIX}/") as quiet:
        # ``release`` 之前写库永远写不完, 能返回就说明没等它; 时限只防挂死
        resp = await asyncio.wait_for(quiet.post("tasks/worker/pause"), timeout=LOAD_TOLERANT_TIMEOUT)
    release.set()
    assert resp.status_code == 500
