"""(fork, Q336) 演员表改动依据记录的只读接口: 影片详情、演员、总表 (筛选分页), 以及共演记录的依据补读."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane.api.models.recompute import RecomputeResultDetail
from amane.lineage import append_only as ao
from amane.lineage import cast_changes as cc
from amane.lineage.store import VALUES

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


def _change(metadata_id: int, number: str, **kwargs: Any) -> cc.CastChange:
    data: dict[str, Any] = {
        "metadata_id": metadata_id,
        "number": number,
        "change": cc.ChangeKind.ADDED,
        "person": "甲",
        "person_key": cc.person_key("甲", 7),
        "actor_id": 7,
        "reason": cc.Reason.MULTI_SOURCE,
        "reason_text": "2 个独立来源列了甲",
        "occurred_at": "2026-12-20T00:00:00+00:00",
        "anchor": f"fv:{metadata_id}",
    }
    data.update(kwargs)
    return cc.CastChange(**data)


async def _write(app: FastAPI, changes: list[cc.CastChange]) -> None:
    conn = await app.state.runtime.lineage_store.connection()
    await cc.ensure_cast_tables(conn)
    await cc.record_cast_changes(conn, changes)


async def _film(repo: Repository, number: str) -> int:
    meta = await repo.upsert_metadata(number=number, title=f"{number} 标题")
    assert meta.id is not None
    return meta.id


@pytest.mark.asyncio(loop_scope="function")
async def test_empty_tables_return_nothing(repo: Repository, client: AsyncClient) -> None:
    film = await _film(repo, "ABC-123")
    assert (await client.get(f"lineage/movie/{film}")).json()["cast_changes"] == []
    for url in ("lineage/cast-changes", "lineage/actor/7/cast-changes"):
        body = (await client.get(url)).json()
        assert (body["items"], body["total"]) == ([], 0)


@pytest.mark.asyncio(loop_scope="function")
async def test_three_endpoints_filters_and_pages(repo: Repository, client: AsyncClient, app: FastAPI) -> None:
    a, b = await _film(repo, "ABC-123"), await _film(repo, "ABC-124")
    await _write(
        app,
        [
            _change(
                a,
                "ABC-123",
                listings=(cc.SiteListing(site="javdb", written="甲", url="https://example.com/1"),),
                triggered_by=cc.CastTrigger(kind=cc.TriggerKind.SCRAPE, task_id=5, rule_change_ids=("R1",)),
            ),
            _change(
                b,
                "ABC-124",
                change=cc.ChangeKind.REMOVED,
                reason=cc.Reason.UNEXPLAINED,
                certainty=cc.Certainty.RECONSTRUCTED,
                occurred_at="2026-12-21T00:00:00+00:00",
                counter=(cc.CoverageGap(site="avbase", neighbors=("ABC-122",)),),
            ),
        ],
    )
    conn = await app.state.runtime.lineage_store.connection()
    await cc.record_change_reviews(
        conn,
        [
            cc.ChangeReview(
                rule_change_id="R1",
                number="ABC-123",
                field="actors",
                verdict=cc.ReviewVerdict.CHANGE_OK,
                reason="原来漏了",
                reviewer="线程甲",
                review_file="r.json",
                review_file_sha="x",
            )
        ],
    )

    movie = (await client.get(f"lineage/movie/{a}")).json()["cast_changes"]
    assert [(c["person"], c["change"], c["current"]) for c in movie] == [("甲", "added", True)]
    assert movie[0]["listings"][0]["url"] == "https://example.com/1"
    assert movie[0]["triggered_by"]["task_id"] == 5
    assert movie[0]["reviews"][0]["reviewer"] == "线程甲"

    actor = (await client.get("lineage/actor/7/cast-changes")).json()
    assert actor["total"] == 2
    assert [c["number"] for c in actor["items"]] == ["ABC-124", "ABC-123"]
    assert actor["items"][0]["title"] == "ABC-124 标题"
    assert actor["items"][0]["counter"][0]["neighbors"] == ["ABC-122"]
    assert (await client.get("lineage/actor/8/cast-changes")).json()["total"] == 0

    async def numbers(query: str) -> list[str]:
        response = await client.get(f"lineage/cast-changes?{query}")
        assert response.status_code == 200, response.text
        return [c["number"] for c in response.json()["items"]]

    assert await numbers("") == ["ABC-124", "ABC-123"]
    assert await numbers("page_size=1&page=2") == ["ABC-123"]
    assert await numbers("unexplained_only=true") == ["ABC-124"]
    assert await numbers("unexplained_only=true&reasons=multi_source") == []
    assert await numbers("reasons=multi_source&reasons=unexplained") == ["ABC-124", "ABC-123"]
    assert await numbers("certainties=recorded") == ["ABC-123"]
    assert await numbers("changes=removed") == ["ABC-124"]
    assert (await client.get("lineage/cast-changes?reasons=nope")).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_costar_basis_falls_back_to_lineage(
    repo: Repository, client: AsyncClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 只测接口补读: 准备数据时不让仓库层自动记共演状态行 (那条路径由 tests/db/test_costar_transitions.py 测)
    from amane.lineage import runtime as lineage_runtime

    async def _no_record(changes: Any) -> None:
        return None

    monkeypatch.setattr(lineage_runtime, "record_cast_changes", _no_record)
    film = await _film(repo, "ABC-123")
    entry = {"status": "adopted", "reason": None, "sources": ["javdb"], "groups": ["javdb"], "written": {}}
    await repo.replace_costar_records(film, [{**entry, "name": "甲"}, {**entry, "name": "乙", "basis": "库里写的"}])
    await _write(
        app,
        [
            _change(film, "ABC-123", pages=(cc.PageListing(site="minnano"),)),
            _change(
                film,
                "ABC-123",
                change=cc.ChangeKind.COSTAR_STATUS,
                reason=cc.Reason.COSTAR_DECIDED,
                reason_text="定过了",
                costar=cc.CostarTransition(status_before="pending", status_after="adopted"),
                anchor="costar:1",
            ),
        ],
    )

    for url in (f"metadata/{film}/costars", "costars"):
        items = {i["name"]: i for i in (await client.get(url)).json()["items"]}
        assert items["甲"]["basis"] == "2 个独立来源列了甲"
        assert items["甲"]["evidence"]["pages"][0]["site"] == "minnano"
        assert [h["costar"]["status_after"] for h in items["甲"]["history"]] == ["adopted"]
        assert items["乙"]["basis"] == "库里写的"
        assert (items["乙"]["evidence"], items["乙"]["history"]) == (None, [])
    # 只补读, 不改主库.
    assert {r.name: r.basis for r in await repo.list_costar_records(film)}["甲"] is None


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_rows_list_supporting_sites(repo: Repository, client: AsyncClient, app: FastAPI) -> None:
    film = await _film(repo, "ABC-123")
    conn = await app.state.runtime.lineage_store.connection()
    for field, value in (("actors", '"甲"'), ("rating", "1")):
        await ao.append_row(
            conn,
            VALUES,
            {
                "number": "ABC-123",
                "variant": "",
                "metadata_id": film,
                "judgment_id": 1,
                "field": field,
                "item_index": 0,
                "value": value,
                "value_hash": "h",
                "origin": "site",
                "derived_from": '["javdb", "avbase"]',
                "locked": 0,
            },
            source="test",
        )
    rows = (await client.get(f"lineage/movie/{film}")).json()["fields"]
    supporters = {r["field"]: r["supporters"] for r in rows}
    assert (supporters["actors"], supporters["rating"]) == (["javdb", "avbase"], [])


def test_recompute_detail_accepts_cast_preview() -> None:
    preview = {
        "change": "removed",
        "person": "甲",
        "person_before": None,
        "actor_id": None,
        "reason": "page_counter",
        "reason_text": "有反证",
        "basis": {
            "listings": [{"site": "javdb", "written": "甲"}],
            "pages": [{"site": "minnano", "url": None}],
            "counter": [{"site": "avbase", "low": None, "high": None, "release": None, "neighbors": ["ABC-122"]}],
        },
    }
    row = {
        "run_id": "r",
        "metadata_id": 1,
        "number": "ABC-123",
        "status": "differs",
        "created_at": "2026-12-30T00:00:00+00:00",
    }
    detail = RecomputeResultDetail.model_validate({**row, "cast_changes": [preview]})
    assert detail.cast_changes[0].basis.counter[0].neighbors == ["ABC-122"]
    assert RecomputeResultDetail.model_validate(row).cast_changes == []
