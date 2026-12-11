"""/lineage/movie 详情页提示与一键换源 (通用构造的数据)."""

from typing import TYPE_CHECKING

import pytest

from amane.enums import MetadataField

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

NUMBER = "ABC-001"


def _raw() -> dict:
    return {
        "good": {"number": NUMBER, "title": "好站标题", "studio": "好站片商"},
        "bad": {
            "number": NUMBER,
            "title": "错片标题",
            "studio": "错片商",
            "_identity": {"state": "excluded", "at": "2026-01-01T00:00:00+00:00"},
        },
    }


async def _locked_entry(repo: Repository):
    meta = await repo.upsert_metadata(NUMBER, title="错片标题", field_sources={"title": "bad"}, raw=_raw())
    assert meta.id is not None
    await repo.set_metadata_locks(meta.id, {MetadataField.TITLE})
    return meta


@pytest.mark.asyncio(loop_scope="function")
async def test_locked_value_from_barred_site_is_flagged_with_alternatives(
    client: AsyncClient, repo: Repository
) -> None:
    meta = await _locked_entry(repo)
    body = (await client.get(f"lineage/movie/{meta.id}")).json()
    assert body["issues"] == [
        {
            "kind": "locked_source_barred",
            "field": "title",
            "source_key": "bad",
            "verdict": "excluded",
            "alternatives": ["good"],
        }
    ]


@pytest.mark.asyncio(loop_scope="function")
async def test_choose_source_writes_value_unlocks_and_records_user(client: AsyncClient, repo: Repository) -> None:
    meta = await _locked_entry(repo)
    resp = await client.post(f"lineage/movie/{meta.id}/choose-source", json={"field": "title", "site": "good"})
    assert resp.status_code == 200
    again = await repo.get_metadata(meta.id or 0)
    assert again is not None
    assert (
        again.title == "好站标题"
        and again.field_sources["title"] == "good"
        and "title" not in (again.locked_fields or [])
    )
    body = (await client.get(f"lineage/movie/{meta.id}")).json()
    assert body["issues"] == []
    title = next(f for f in body["fields"] if f["field"] == "title")
    assert title["source_key"] == "good" and title["origin"] == "site"


@pytest.mark.asyncio(loop_scope="function")
async def test_choose_source_refuses_barred_site_and_missing_value(client: AsyncClient, repo: Repository) -> None:
    meta = await repo.upsert_metadata(NUMBER, title="x", raw=_raw())
    assert (
        await client.post(f"lineage/movie/{meta.id}/choose-source", json={"field": "title", "site": "bad"})
    ).status_code == 409
    assert (
        await client.post(f"lineage/movie/{meta.id}/choose-source", json={"field": "plot", "site": "good"})
    ).status_code == 409
    assert (
        await client.post(f"lineage/movie/{meta.id}/choose-source", json={"field": "number", "site": "good"})
    ).status_code == 422
