"""``upsert_metadata(keep_fields=, keep_links=)``: 按部分重刮时范围外的字段保持库里现值 (不改锁)."""

import pytest

from amane.db.repository import Repository
from amane.enums import MetadataField


@pytest.mark.asyncio(loop_scope="function")
async def test_keep_fields_leaves_columns_sources_and_links_alone(repo: Repository) -> None:
    await repo.upsert_metadata(
        number="KEEP-001",
        title="old title",
        studio="old studio",
        release="2020-01-01",
        release_physical="2020-01-01",
        thumb_urls=["http://a/old.jpg"],
        external_ids={"dmm": "1"},
        field_sources={"title": "javdb", "studio": "javdb", "thumb_urls": "javdb"},
    )
    await repo.upsert_metadata(
        number="KEEP-001",
        title="new title",
        studio="new studio",
        release="2021-02-02",
        release_physical="2021-02-02",
        thumb_urls=["http://a/new.jpg"],
        external_ids={"dmm": "2"},
        field_sources={"title": "dmm", "studio": "dmm", "thumb_urls": "dmm"},
        keep_fields={MetadataField.TITLE, MetadataField.RELEASE},
        keep_links=True,
    )
    meta = await repo.get_metadata_by_number("KEEP-001")
    assert meta is not None
    assert (meta.title, meta.release, meta.release_physical) == ("old title", "2020-01-01", "2020-01-01")
    assert meta.external_ids == {"dmm": "1"}
    assert (meta.studio, meta.thumb_urls) == ("new studio", ["http://a/new.jpg"])
    assert meta.field_sources == {"title": "javdb", "studio": "dmm", "thumb_urls": "dmm"}
    assert meta.locked_fields == []  # 保持现值不是加锁


@pytest.mark.asyncio(loop_scope="function")
async def test_keep_fields_does_not_affect_new_rows(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="KEEP-002", title="t", keep_fields={MetadataField.TITLE}, keep_links=True)
    assert meta.title == "t"
