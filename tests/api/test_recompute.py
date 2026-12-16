"""离线重算接口: 发起 (同类在跑 409)、运行列表、逐片结果与差异、采用 (排 ``offline=True`` 的刮削, 不整理)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import Metadata, TaskType
from amane.lineage import recompute as store_api

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


async def _movie(app: FastAPI, number: str) -> int:
    async with app.state.runtime.repo._write_session() as session:
        row = Metadata(number=number)
        session.add(row)
        await session.commit()
        await session.refresh(row)
        assert row.id is not None
        return row.id


@pytest.mark.asyncio(loop_scope="function")
async def test_start_submits_one_task_at_a_time(client: AsyncClient, stop_worker: None, repo: Repository) -> None:
    first = await client.post("recompute", json={"scope": "metadata_ids", "metadata_ids": [1], "max_per_second": 5})
    assert first.status_code == 202
    task = await repo.get_task(first.json()["task_id"])
    assert task is not None and task.type is TaskType.RECOMPUTE
    assert task.payload["scope"] == "metadata_ids" and task.payload["allow_model_calls"] is False
    assert (await client.post("recompute", json={})).status_code == 409
    assert (await client.post("recompute", json={"scope": "nope"})).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_runs_results_and_adopt(client: AsyncClient, app: FastAPI, stop_worker: None) -> None:
    store = app.state.runtime.lineage_store
    differs, same = await _movie(app, "AAA-001"), await _movie(app, "AAA-002")
    await store_api.save_run(
        store,
        run_id="r1",
        scope="all",
        params={},
        state="done",
        total=2,
        done=2,
        counts={"differs": 1, "same": 1},
        last_id=same,
        task_id=None,
    )
    await store_api.save_results(
        store,
        [
            store_api.result_row(run_id="r1", metadata_id=same, number="AAA-002", variant="", status="same"),
            {
                **store_api.result_row(
                    run_id="r1", metadata_id=differs, number="AAA-001", variant="", status="differs"
                ),
                "changed_fields": '["tags"]',
                "detail": store_api.pack_detail({"tags": {"stored": ["a"], "candidate": ["b"]}}),
            },
        ],
    )

    runs = (await client.get("recompute/runs")).json()["items"]
    assert runs[0]["run_id"] == "r1" and runs[0]["counts"] == {"differs": 1, "same": 1}
    listing = (await client.get("recompute/runs/r1/results", params={"status": "differs"})).json()
    assert listing["total"] == 1 and listing["items"][0]["changed_fields"] == ["tags"]
    assert (await client.get("recompute/runs/r1/results", params={"field": "title"})).json()["total"] == 0
    assert (await client.get("recompute/runs/nope/results")).status_code == 404
    detail = (await client.get(f"recompute/results/{differs}")).json()
    assert detail["detail"]["tags"] == {"stored": ["a"], "candidate": ["b"]}

    adopted = await client.post("recompute/adopt", json={"metadata_ids": [differs, same, 999]})
    assert adopted.status_code == 202
    assert adopted.json()["submitted"] == 1 and sorted(adopted.json()["skipped"]) == sorted([same, 999])
    task = await app.state.runtime.repo.get_task(adopted.json()["task_ids"][0])
    assert task is not None and task.type is TaskType.SCRAPE
    assert (
        task.payload["offline"] is True and task.payload["no_organize"] is True and task.payload["number"] == "AAA-001"
    )
