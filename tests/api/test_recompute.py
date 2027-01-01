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
    conflicted = await _movie(app, "AAA-003")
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
            {
                # (fork) 身份重判冲突: 结果是沿用站与站的旧标记算的, 照样可以采用
                **store_api.result_row(
                    run_id="r1", metadata_id=conflicted, number="AAA-003", variant="", status="differs"
                ),
                "changed_fields": '["plot"]',
                "detail": store_api.pack_detail(
                    {"plot": {"stored": "旧", "candidate": "新"}}, {}, ["title 取自原本被 excluded 的站 hmv"]
                ),
            },
        ],
    )

    runs = (await client.get("recompute/runs")).json()["items"]
    assert runs[0]["run_id"] == "r1" and runs[0]["counts"] == {"differs": 1, "same": 1}
    listing = (await client.get("recompute/runs/r1/results", params={"status": "differs"})).json()
    assert listing["total"] == 2 and listing["items"][0]["changed_fields"] == ["tags"]
    assert (await client.get("recompute/runs/r1/results", params={"field": "title"})).json()["total"] == 0
    assert (await client.get("recompute/runs/nope/results")).status_code == 404
    detail = (await client.get(f"recompute/results/{differs}")).json()
    assert detail["detail"]["tags"] == {"stored": ["a"], "candidate": ["b"]}

    assert detail["rejudge_conflict"] == [] and (await client.get(f"recompute/results/{conflicted}")).json()[
        "rejudge_conflict"
    ] == ["title 取自原本被 excluded 的站 hmv"]

    adopted = await client.post("recompute/adopt", json={"metadata_ids": [differs, same, 999, conflicted]})
    assert adopted.status_code == 202
    assert adopted.json()["submitted"] == 2 and sorted(adopted.json()["skipped"]) == sorted([same, 999])
    task = await app.state.runtime.repo.get_task(adopted.json()["task_ids"][0])
    assert task is not None and task.type is TaskType.SCRAPE
    assert (
        task.payload["offline"] is True and task.payload["no_organize"] is True and task.payload["number"] == "AAA-001"
    )
    # (Q337) 排着的还没开跑时再点一次采用: 并进去, 不另排
    again = await client.post("recompute/adopt", json={"metadata_ids": [differs, conflicted]})
    assert again.json()["task_ids"] == adopted.json()["task_ids"]


@pytest.mark.asyncio(loop_scope="function")
async def test_results_are_paged_and_filtered_in_sql_and_adopt_checks_the_reviewed_digest(
    client: AsyncClient, app: FastAPI, stop_worker: None
) -> None:
    """G5: 分页与字段过滤在 SQL 里做 (总数对、页对); 采用时带审过的摘要, 对不上的拒绝并列进 stale."""
    store = app.state.runtime.lineage_store
    ids = [await _movie(app, f"PPP-{i:03d}") for i in range(5)]
    await store_api.save_run(
        store,
        run_id="r2",
        scope="all",
        params={},
        state="done",
        total=5,
        done=5,
        counts={},
        last_id=ids[-1],
        task_id=None,
    )
    rows = []
    for index, metadata_id in enumerate(ids):
        fields = ["tags"] if index % 2 == 0 else ["title"]
        cmp = store_api.Comparison(
            status="differs", changed=fields, detail={fields[0]: {"stored": ["a"], "candidate": [f"b{index}"]}}
        )
        rows.append(
            store_api.result_row(
                run_id="r2",
                metadata_id=metadata_id,
                number=f"PPP-{index:03d}",
                variant="",
                status="differs",
                comparison=cmp,
            )
        )
    await store_api.save_results(store, rows)

    page = (await client.get("recompute/runs/r2/results", params={"page": 2, "page_size": 2})).json()
    assert page["total"] == 5 and [i["number"] for i in page["items"]] == ["PPP-002", "PPP-003"]
    tags = (await client.get("recompute/runs/r2/results", params={"field": "tags"})).json()
    assert tags["total"] == 3 and all(i["changed_fields"] == ["tags"] for i in tags["items"])
    assert all(i["digest"] for i in page["items"])

    first = (await client.get("recompute/runs/r2/results", params={"page_size": 2})).json()["items"]
    reviewed = {first[0]["metadata_id"]: first[0]["digest"], first[1]["metadata_id"]: "0000000000000000"}
    adopted = await client.post("recompute/adopt", json={"metadata_ids": list(reviewed), "digests": reviewed})
    body = adopted.json()
    assert body["submitted"] == 1 and body["stale"] == [first[1]["metadata_id"]]


@pytest.mark.asyncio(loop_scope="function")
async def test_rescrape_submits_only_the_sites_marked_needs_rescrape(
    client: AsyncClient, app: FastAPI, repo: Repository, stop_worker: None
) -> None:
    """离线重算只读缓存、不能联网重取: 跨站一致性判选错片的站记成 needs_rescrape; 批量提交时才排「只重刮这些站」的刮削."""
    store = app.state.runtime.lineage_store
    marked, plain = await _movie(app, "ABF-083"), await _movie(app, "AAA-002")
    await store_api.save_run(
        store,
        run_id="r3",
        scope="all",
        params={},
        state="done",
        total=2,
        done=2,
        counts={},
        last_id=plain,
        task_id=None,
    )
    sites = {
        "dmm": {
            "same_number": {
                "status": "needs_rescrape",
                "winner_sites": ["mgstage"],
                "hint": {"year": 2024, "studio": "プレステージ"},
            }
        },
        "r18dev:jp": {"same_number": {"status": "needs_rescrape", "winner_sites": ["mgstage"]}},
        "javdb": {"same_number": {"status": "picked", "file_minutes": 153.3}},
    }
    await store_api.save_results(
        store,
        [
            {
                **store_api.result_row(run_id="r3", metadata_id=marked, number="ABF-083", variant="", status="same"),
                "detail": store_api.pack_detail({}, sites),
            },
            store_api.result_row(run_id="r3", metadata_id=plain, number="AAA-002", variant="", status="same"),
        ],
    )
    assert await store_api.list_rescrape_needs(store, "r3") == {marked: ["dmm", "r18dev"]}

    assert (await client.post("recompute/rescrape", json={"run_id": "nope"})).status_code == 404
    done = await client.post("recompute/rescrape", json={"run_id": "r3"})
    assert done.status_code == 202
    body = done.json()
    assert body["matched"] == 1 and body["submitted"] == 1 and body["sites"] == {str(marked): ["dmm", "r18dev"]}
    task = await repo.get_task(body["task_ids"][0])
    assert task is not None and task.type is TaskType.SCRAPE
    assert task.payload["number"] == "ABF-083"
    assert task.payload["only_sites"] == ["dmm", "r18dev"] and task.payload["fresh_sites"] == ["dmm", "r18dev"]
    assert task.payload["fresh_hint"] == {"year": 2024, "studio": "プレステージ"}  # 第一次请求就带胜出那部片的线索
    assert not task.payload.get("offline")  # 联网只发生在这个排出来的任务里
    # 指定了没有标记的影片: 什么也不排
    none = await client.post("recompute/rescrape", json={"run_id": "r3", "metadata_ids": [plain]})
    assert none.json()["matched"] == 0 and none.json()["submitted"] == 0
