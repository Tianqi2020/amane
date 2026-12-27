"""写请求总记录与经接口写入时记下的操作者."""

import asyncio
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi import FastAPI
from httpx2 import ASGITransport, AsyncClient

from amane.api import middleware
from amane.api.routes import API_PREFIX
from amane.db.repository import Repository
from tests.api.test_auth import TOKEN, make_token_app

_UI = {"Origin": "http://test"}
_APPROVAL = "go ahead and add it"
_NAMED = {"X-Amane-Operator": "sync-script", "X-Amane-Approval": quote(_APPROVAL)}
_SECRET = "do-not-store-this"


async def _add_hold(client: AsyncClient, number: str, headers: dict[str, str]) -> None:
    resp = await client.post(
        f"holds?note={_SECRET}", json={"numbers": [number], "reason": "other", "note": _SECRET}, headers=headers
    )
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio(loop_scope="function")
async def test_every_write_is_logged_with_its_operator_and_without_content(
    client: AsyncClient, repo: Repository
) -> None:
    del client.headers["Origin"]  # 夹具默认按界面发; 这里要看脚本
    # 脚本不带头: api, 不能记成 ui (用不限人工的接口)
    assert (await client.post("tasks/worker/pause")).status_code == 200
    await _add_hold(client, "AAA-002", _UI)
    await _add_hold(client, "AAA-003", _NAMED)
    assert (await client.post("holds/999999/release", json={"basis": "x"}, headers=_UI)).status_code == 404
    assert (await client.get("holds")).status_code == 200  # 读请求不记

    holds = {h.number: h.operator for h in await repo.list_processing_holds()}
    assert holds == {"AAA-002": "ui", "AAA-003": "api:sync-script"}

    body = (await client.get("operation-log")).json()
    assert body["total"] == 4
    newest = body["items"][0]
    assert (newest["operator"], newest["method"], newest["status"]) == ("ui", "POST", 404)
    assert newest["path"] == "/api/holds/999999/release"
    assert newest["route"].endswith("/holds/{hold_id}/release")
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

    monkeypatch.setattr(repo, "add_operation", broken)
    await _add_hold(client, "AAA-001", _UI)
    assert [h.number for h in await repo.list_processing_holds()] == ["AAA-001"]


@pytest.mark.asyncio(loop_scope="function")
async def test_requests_rejected_before_authentication_are_not_logged(tmp_path: Path) -> None:
    app = make_token_app(tmp_path, TOKEN)
    body = {"numbers": ["AAA-001"], "reason": "other"}
    async with app.router.lifespan_context(app):
        outside = ASGITransport(app=app, client=("203.0.113.9", 1234))
        async with AsyncClient(transport=outside, base_url=f"http://test{API_PREFIX}/") as far:
            assert (await far.post("holds", json=body)).status_code == 403
        async with AsyncClient(transport=ASGITransport(app=app), base_url=f"http://test{API_PREFIX}/") as near:
            assert (await near.post("holds", json=body)).status_code == 401
            auth = {"Authorization": f"Bearer {TOKEN}", **_UI}
            assert (await near.post("holds", json={}, headers=auth)).status_code == 422
            assert (await near.post("holds/999999/release", json={"basis": "x"}, headers=auth)).status_code == 404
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
    release = asyncio.Event()

    async def stuck(_row: object) -> None:
        await release.wait()

    def boom(_paused: bool) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(repo, "add_operation", stuck)
    monkeypatch.setattr(app.state.runtime.worker, "set_paused", boom)
    monkeypatch.setattr(middleware, "_FAILED_LOG_WAIT", 0.05)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url=f"http://test{API_PREFIX}/", headers=_UI) as quiet:
        resp = await asyncio.wait_for(quiet.post("tasks/worker/pause"), timeout=5)
    release.set()
    assert resp.status_code == 500
