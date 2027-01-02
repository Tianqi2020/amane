"""(fork, Q627 ⑤) 系列清单刷新并条、清理关联删掉或降级的行能放回."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.crawlers.models import SeriesWork
from amane.db.models import SeriesCatalog, SeriesCatalogLink, SeriesCatalogWork, SeriesKindSource, SeriesWorkKind
from tests.undo_snapshot import assert_restored, snapshot

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _restore_last(repo: Repository, kind: str) -> None:
    records, _ = await repo.list_undo_records(kind=kind, limit=1)
    assert records, "没有修改记录"
    assert await repo.restore_undo(records[0].id or 0) is not None


async def test_rows_merged_by_a_refresh_can_be_restored(repo: Repository) -> None:
    async with repo._write_session() as session:
        catalog = SeriesCatalog(dmm_series_id="1", name="甲", initialized=True)
        session.add(catalog)
        await session.flush()
        assert catalog.id is not None
        session.add(SeriesCatalogWork(catalog_id=catalog.id, number="ABC-001", content_id="abc00001", title="甲一"))
        session.add(
            SeriesCatalogWork(
                catalog_id=catalog.id,
                number="ABC-001X",
                content_id="abc00001",
                title="甲二",
                is_new=True,
                kind=SeriesWorkKind.COMPILATION,
                kind_source=SeriesKindSource.MANUAL,
            )
        )
        await session.commit()
        catalog_id = catalog.id
    before = await snapshot(repo)

    await repo.apply_series_works(catalog_id, [SeriesWork(number="ABC-001", content_id="abc00001")], partial=True)
    await _restore_last(repo, "series_merge")

    after = await snapshot(repo)
    assert_restored(
        {"series_catalog_works": before["series_catalog_works"]},
        {"series_catalog_works": after["series_catalog_works"]},
    )


async def test_pruned_series_links_can_be_restored(repo: Repository) -> None:
    await repo.upsert_metadata("AAA-001", series="系列甲")
    refs = await repo.list_series_without_catalog()
    await repo.link_series_catalog(refs[0].id, "100", "系列甲")
    seed = await repo.get_metadata_by_number("AAA-001")
    assert seed is not None and seed.id is not None
    await repo.delete_metadata(seed.id)
    before = await snapshot(repo)

    report = await repo.prune_series_catalog_links()
    async with repo._session() as session:
        assert await session.get(SeriesCatalogLink, refs[0].id) is None, report
    await _restore_last(repo, "series_link_prune")

    after = await snapshot(repo)
    assert_restored(
        {"series_catalog_links": before["series_catalog_links"]},
        {"series_catalog_links": after["series_catalog_links"]},
    )
