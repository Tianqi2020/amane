"""片商 / 厂牌显示名映射的接口: 提交同步任务、未映射清单、规则的来路."""

from typing import TYPE_CHECKING, cast

import pytest

from amane.crawlers.r18dev import R18Database
from amane.db.models import FacetKind, TaskType
from tests.handlers import test_facet_names_by_film as by_film
from tests.handlers.test_facet_names_sync import LABELS, MAKERS, FakeR18

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_submit_facet_names_sync_dry_run(client: AsyncClient, stop_worker: None) -> None:
    response = await client.post("tasks", json={"type": "facet_names_sync", "dry_run": True})

    assert response.status_code == 202
    body = response.json()
    assert body["type"] == "facet_names_sync"
    assert body["payload"] == {"dry_run": True, "revert_task_id": None}


async def test_unmapped_list_needs_r18(client: AsyncClient) -> None:
    response = await client.get("facets/studio/unmapped")
    assert response.status_code == 200
    assert response.json() == {"available": False, "items": [], "total": 0}

    assert (await client.get("facets/series/unmapped")).status_code == 400


async def test_unmapped_list_reports_name_count_and_reason(client: AsyncClient, app: FastAPI, repo: Repository) -> None:
    app.state.runtime.r18_db = cast("R18Database", FakeR18(MAKERS, LABELS))
    await repo.upsert_metadata("A-1", studio="ダブり")
    await repo.upsert_metadata("A-2", studio="ダブり")
    await repo.upsert_metadata("B-1", studio="どこにもない")
    await repo.upsert_metadata("C-1", studio="マックスエー")

    body = (await client.get("facets/studio/unmapped")).json()

    assert body["available"] is True and body["total"] == 2
    assert [(i["name"], i["count"], i["reason"]) for i in body["items"]] == [
        ("ダブり", 2, "not_in_r18"),
        ("どこにもない", 1, "not_in_r18"),
    ]
    # 这些片 r18dev 都没有: 按片统计里认到 0 部.
    assert body["items"][0]["by_film"] == {
        "films": 2,
        "resolved": 0,
        "not_in_r18": 2,
        "no_brand": 0,
        "brands": [],
        "name_brands": 2,
    }


async def test_rule_list_shows_origin(client: AsyncClient, repo: Repository) -> None:
    await repo.upsert_metadata("A-1", studio="Alpha")
    item = (await repo.list_facets(FacetKind.STUDIO, search="Alpha"))[0][0]
    await client.patch(f"facets/studio/{item.id}", json={"name": "Beta"})

    rules = (await client.get("facets/studio/rules")).json()["items"]

    assert [(r["source_name"], r["origin"], r["evidence"]) for r in rules] == [("Alpha", "manual", None)]
    assert TaskType.FACET_NAMES_SYNC.value == "facet_names_sync"


async def test_unmapped_list_reports_by_film_reasons_and_stats(
    client: AsyncClient, app: FastAPI, repo: Repository
) -> None:
    """未映射接口返回新原因 (not_in_r18 / no_brand_in_r18 / split) 与按片统计; 按片认得的名字不再列出."""
    videos = [
        by_film.video("WANZ-001", maker=1),  # 全指向一个牌子: 认得, 不列
        by_film.video("KMP-001", maker=3),
        by_film.video("REAL-924", maker=4),
        by_film.video("MYS-001", maker=None),
    ]
    app.state.runtime.r18_db = cast("R18Database", FakeR18(by_film.MAKERS, by_film.LABELS, videos))
    await by_film._film(repo, "WANZ-001", "WANZ")
    await by_film._film(repo, "KMP-001", "K.M.P")
    await by_film._film(repo, "REAL-924", "K.M.P")
    await by_film._film(repo, "KMP-099", "K.M.P")  # r18dev 没有这部: 片级改完后仍剩
    await by_film._film(repo, "MYS-001", "ミステリー社")
    await by_film._film(repo, "GHO-001", "幽霊社")

    body = (await client.get("facets/studio/unmapped")).json()

    items = {i["name"]: i for i in body["items"]}
    assert set(items) == {"K.M.P", "ミステリー社", "幽霊社"} and body["total"] == 3
    assert items["ミステリー社"]["reason"] == "no_brand_in_r18" and items["幽霊社"]["reason"] == "not_in_r18"
    kmp = items["K.M.P"]
    # 片指向两个牌子, 同步会按片各自改, 剩下认不到的一部列为 split.
    assert kmp["reason"] == "split" and kmp["by_film"]["resolved"] == 2 and kmp["by_film"]["films"] == 3
    assert sorted((b["name"], b["films"], b["usable"]) for b in kmp["by_film"]["brands"]) == [
        ("K M Produce", 1, True),
        ("Real Works", 1, True),
    ]


async def test_submit_revert_of_a_sync_task(client: AsyncClient, stop_worker: None) -> None:
    response = await client.post("tasks", json={"type": "facet_names_sync", "dry_run": True, "revert_task_id": 9896})

    assert response.status_code == 202
    assert response.json()["payload"] == {"dry_run": True, "revert_task_id": 9896}


async def test_revert_markers_can_be_listed_and_cleared(client: AsyncClient, repo: Repository) -> None:
    marker = await repo.add_revert(FacetKind.PUBLISHER, 9896, ["SODSTAR", "SOD star"])

    listed = (await client.get("facets/names-reverts")).json()["items"]
    assert [(i["id"], i["kind"], i["task_id"], i["name_count"]) for i in listed] == [(marker.id, "publisher", 9896, 1)]
    assert sorted(listed[0]["names_sample"]) == ["SOD star", "SODSTAR"]

    assert (await client.delete(f"facets/names-reverts/{marker.id}")).status_code == 204
    assert (await client.get("facets/names-reverts")).json()["items"] == []
    assert (await client.delete(f"facets/names-reverts/{marker.id}")).status_code == 404

    (record,) = (await repo.list_undo_records(limit=1))[0]  # 清标记留了一条修改记录, 能放回
    assert record.kind == "facet_name_revert_clear" and record.id is not None
    await repo.restore_undo(record.id)
    assert [row.id for row in await repo.list_reverts()] == [marker.id]


async def test_film_rules_api_lists_with_kind_filter_and_paging(client: AsyncClient, repo: Repository) -> None:
    metas = [await repo.upsert_metadata(f"API-00{i}", publisher="x", release="2020-06-01") for i in range(1, 4)]
    ids = [m.id for m in metas if m.id is not None]
    assert len(ids) == 3
    await repo.upsert_film_rules(FacetKind.PUBLISHER, [(ids[0], "A", "B"), (ids[1], "C", "D")], task_id=11)
    await repo.upsert_film_rules(FacetKind.STUDIO, [(ids[2], "E", "F")], task_id=12)

    everything = (await client.get("facets/film-rules")).json()
    assert everything["total"] == 3
    only = (await client.get("facets/film-rules", params={"kind": "publisher"})).json()
    assert only["total"] == 2
    assert {(i["number"], i["kind"], i["source_name"], i["target_name"], i["task_id"]) for i in only["items"]} == {
        ("API-001", "publisher", "A", "B", 11),
        ("API-002", "publisher", "C", "D", 11),
    }
    assert all(i["created_at"] for i in only["items"])
    page = (await client.get("facets/film-rules", params={"kind": "publisher", "limit": 1, "offset": 1})).json()
    assert page["total"] == 2 and len(page["items"]) == 1 and page["items"][0]["id"] != only["items"][0]["id"]
    assert (await client.get("facets/film-rules", params={"kind": "series"})).status_code == 400
    assert (await client.get("facets/film-rules", params={"limit": 0})).status_code == 422
