"""站点缺口清单与只补抓一个站的接口 (``/api/lineage/site-gaps``)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane.aggregate.stale import STALE_MARK

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient as HttpxClient


def _stale(reason: str) -> dict[str, Any]:
    return {STALE_MARK: {"reason": reason, "tried_at": "2026-12-10T00:00:00+00:00"}}


async def _insert(app: FastAPI, number: str, raw: dict[str, Any]) -> int:
    from amane.db.models import Metadata

    repo = app.state.runtime.repo
    async with repo._write_session() as session:
        row = Metadata(number=number, raw=raw)
        session.add(row)
        await session.commit()
        await session.refresh(row)
        assert row.id is not None
        return row.id


@pytest.mark.asyncio(loop_scope="function")
async def test_site_gaps_list_and_only_site_rescrape(client: HttpxClient, app: FastAPI) -> None:
    ok = await _insert(app, "OK-001", {"javdb": {"title": "t"}})
    failed = await _insert(app, "FAIL-001", {"javdb": _stale("login_required")})
    missing = await _insert(app, "MISS-001", {"dmm": {"title": "t"}})
    listing = await client.get("lineage/site-gaps", params={"site": "javdb"})
    assert listing.status_code == 200, listing.text
    body = listing.json()
    by_number = {i["number"]: i for i in body["items"]}
    assert set(by_number) == {"FAIL-001", "MISS-001"}
    assert by_number["FAIL-001"]["state"] == "failed" and by_number["FAIL-001"]["reason"] == "login_required"
    assert by_number["MISS-001"]["state"] == "missing"
    assert body["counts"] == {"failed": 1, "missing": 1}
    assert ok not in {i["metadata_id"] for i in body["items"]} and {failed, missing} <= {
        i["metadata_id"] for i in body["items"]
    }

    only_failed = (await client.get("lineage/site-gaps", params={"site": "javdb", "states": "failed"})).json()
    assert [i["number"] for i in only_failed["items"]] == ["FAIL-001"]

    resp = await client.post("lineage/site-gaps/rescrape", json={"site": "javdb", "states": ["failed"]})
    assert resp.status_code == 202, resp.text
    assert resp.json()["submitted"] == 1
    task = (await client.get(f"tasks/{resp.json()['task_ids'][0]}")).json()
    payload = task["payload"]
    assert (
        payload["number"] == "FAIL-001" and payload["only_sites"] == ["javdb"] and payload["fresh_sites"] == ["javdb"]
    )
    assert payload["no_organize"] is True

    # 没传 states 时默认只补 failed: missing 要显式传 (missing 含「站里本来就没有这部片」的情况)
    default = await client.post("lineage/site-gaps/rescrape", json={"site": "javdb"})
    assert default.status_code == 202 and default.json()["submitted"] == 1
    both = await client.post("lineage/site-gaps/rescrape", json={"site": "javdb", "states": ["failed", "missing"]})
    assert both.json()["submitted"] == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_rescrape_refused_while_login_circuit_open(client: HttpxClient, app: FastAPI) -> None:
    runtime = app.state.runtime
    await client.patch(
        "config",
        json={
            "scraping": {
                "site_config": {
                    "javdb": {
                        **runtime.config.hot.scraping.site_config["javdb"].model_dump(mode="json"),
                        "cookie": {"remember_me_token": "F"},
                    }
                }
            }
        },
    )
    runtime.sessions.trip_login("javdb")
    resp = await client.post("lineage/site-gaps/rescrape", json={"site": "javdb"})
    assert resp.status_code == 409


@pytest.mark.asyncio(loop_scope="function")
async def test_rescrape_refused_during_suspension_but_not_after_it_expires(client: HttpxClient, app: FastAPI) -> None:
    """账号停用到期前拒绝 (409); 到期后不再拒绝 (由探测请求决定恢复), 补抓照常入队."""
    import time

    runtime = app.state.runtime
    await client.patch(
        "config",
        json={
            "scraping": {
                "site_config": {
                    "javdb": {
                        **runtime.config.hot.scraping.site_config["javdb"].model_dump(mode="json"),
                        "cookie": {"remember_me_token": "F"},
                    }
                }
            }
        },
    )
    await _insert(app, "FAIL-002", {"javdb": _stale("account_suspended")})
    # 可推进的假时钟 (台账 Q215): 不靠真实时间, 慢机器上也不会在第一次请求前就到期
    now = [time.time()]
    runtime.sessions.wall_clock = lambda: now[0]
    runtime.sessions.suspend("javdb", now[0] + 60)
    resp = await client.post("lineage/site-gaps/rescrape", json={"site": "javdb"})
    assert resp.status_code == 409
    now[0] += 61
    assert runtime.sessions.suspension("javdb") is None  # 到期
    resp = await client.post("lineage/site-gaps/rescrape", json={"site": "javdb"})
    assert resp.status_code == 202, resp.text
