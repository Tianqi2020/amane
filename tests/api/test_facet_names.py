"""片商 / 厂牌显示名映射的接口: 提交同步任务、未映射清单、规则的来路."""

from typing import TYPE_CHECKING, cast

import pytest

from amane.crawlers.r18dev import R18Database
from amane.db.models import FacetKind, TaskType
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
    assert body["payload"] == {"dry_run": True}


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
    assert body["items"] == [
        {"name": "ダブり", "count": 2, "reason": "multiple"},
        {"name": "どこにもない", "count": 1, "reason": "none"},
    ]


async def test_rule_list_shows_origin(client: AsyncClient, repo: Repository) -> None:
    await repo.upsert_metadata("A-1", studio="Alpha")
    item = (await repo.list_facets(FacetKind.STUDIO, search="Alpha"))[0][0]
    await client.patch(f"facets/studio/{item.id}", json={"name": "Beta"})

    rules = (await client.get("facets/studio/rules")).json()["items"]

    assert [(r["source_name"], r["origin"], r["evidence"]) for r in rules] == [("Alpha", "manual", None)]
    assert TaskType.FACET_NAMES_SYNC.value == "facet_names_sync"
