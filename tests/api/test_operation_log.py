"""写请求总记录与经接口写入时记下的操作者."""

import pytest
from httpx2 import AsyncClient

from amane.db.repository import Repository

_UI = {"Origin": "http://test"}
_NAMED = {"X-Amane-Operator": "sync-script"}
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
    await _add_hold(client, "AAA-001", {})  # 脚本不带头: api, 不能记成 ui
    await _add_hold(client, "AAA-002", _UI)
    await _add_hold(client, "AAA-003", _NAMED)
    assert (await client.post("holds/999999/release", json={"basis": "x"}, headers=_UI)).status_code == 404
    assert (await client.get("holds")).status_code == 200  # 读请求不记

    holds = {h.number: h.operator for h in await repo.list_processing_holds()}
    assert holds == {"AAA-001": "api", "AAA-002": "ui", "AAA-003": "api:sync-script"}

    body = (await client.get("operation-log")).json()
    assert body["total"] == 4
    newest = body["items"][0]
    assert (newest["operator"], newest["method"], newest["status"]) == ("ui", "POST", 404)
    assert newest["path"] == "/api/holds/999999/release"
    assert newest["route"].endswith("/holds/{hold_id}/release")
    assert newest["request_id"]
    assert [i["operator"] for i in body["items"]] == ["ui", "api:sync-script", "ui", "api"]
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
    await _add_hold(client, "AAA-001", {})
    assert [h.number for h in await repo.list_processing_holds()] == ["AAA-001"]
