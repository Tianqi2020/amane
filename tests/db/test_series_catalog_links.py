"""系列-清单关联的清理与合并: 联动作品错挂、0 部片的系列、指向已删系列 / 清单的关联、合并后关联跟着目标走."""

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import text

from amane.db.models import FacetKind, Series, SeriesCatalogLink

if TYPE_CHECKING:
    from amane.db.repository import Repository

OWNER = "一般男女モニタリングAV"
COLLAB = "マジックミラー便／MM便"


async def _series(repo: Repository, name: str, number: str) -> int:
    await repo.upsert_metadata(number, series=name)
    return next(ref.id for ref in await repo.list_series_without_catalog() if ref.name == name)


async def _linked_catalog(repo: Repository, series_id: int) -> int | None:
    return await repo.get_series_catalog_id(series_id)


@pytest.mark.asyncio(loop_scope="function")
async def test_prune_demotes_collab_series_but_keeps_variants(repo: Repository) -> None:
    owner = await _series(repo, OWNER, "AAA-001")
    collab = await _series(repo, COLLAB, "AAA-002")
    camp_a = await _series(repo, "○○キャンプNTR", "BBB-001")
    camp_b = await _series(repo, "町内キャンプNTR", "BBB-002")
    owner_catalog = await repo.link_series_catalog(owner, "718", OWNER)
    await repo.link_series_catalog(collab, "718", OWNER)
    camp_catalog = await repo.link_series_catalog(camp_a, "916", "○○キャンプNTR")
    await repo.link_series_catalog(camp_b, "916", "○○キャンプNTR")

    preview = await repo.prune_series_catalog_links(dry_run=True)
    assert preview.removed == {"foreign": 1}
    assert await _linked_catalog(repo, collab) == owner_catalog.id  # 预演不写

    report = await repo.prune_series_catalog_links()
    assert report.removed == {"foreign": 1}
    assert await _linked_catalog(repo, collab) is None
    assert await repo.get_series_link_error(collab) is not None
    assert await _linked_catalog(repo, owner) == owner_catalog.id
    assert await _linked_catalog(repo, camp_a) == await _linked_catalog(repo, camp_b) == camp_catalog.id
    assert (await repo.prune_series_catalog_links()).total == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_link_conflict_rejects_collab_once_owner_is_linked(repo: Repository) -> None:
    owner = await _series(repo, OWNER, "AAA-001")
    await repo.link_series_catalog(owner, "718", OWNER)
    assert await repo.series_link_conflict(COLLAB, "718", OWNER) is not None
    assert await repo.series_link_conflict(OWNER, "718", OWNER) is None
    assert await repo.series_link_conflict("一般男女モニタリングAV 2", "718", OWNER) is None
    assert await repo.series_link_conflict(COLLAB, "999", "别的系列") is None  # 新清单, 没有同伴可比


@pytest.mark.asyncio(loop_scope="function")
async def test_prune_removes_zero_film_and_dangling_links(repo: Repository) -> None:
    real = await _series(repo, "系列甲", "AAA-001")
    catalog = await repo.link_series_catalog(real, "100", "系列甲")
    async with repo._write_session() as session:
        empty = Series(name="空系列")
        session.add(empty)
        await session.flush()
        assert empty.id is not None
        session.add(SeriesCatalogLink(series_id=empty.id, catalog_id=catalog.id))
        await session.commit()
        empty_id = empty.id
        await session.execute(text("PRAGMA foreign_keys=OFF"))  # 模拟外键没生效时遗留的悬空行
        await session.execute(
            text(
                "INSERT INTO series_catalog_links (series_id, catalog_id, checked_at) VALUES (9999, NULL, '2026-01-01')"
            )
        )
        await session.execute(text(f"UPDATE series_catalog_links SET catalog_id = 8888 WHERE series_id = {real}"))
        await session.commit()
        await session.execute(text("PRAGMA foreign_keys=ON"))

    expected = {"series_missing": 1, "catalog_missing": 1, "no_films": 1}
    assert (await repo.prune_series_catalog_links(dry_run=True)).removed == expected
    assert (await repo.prune_series_catalog_links()).removed == expected
    assert await _linked_catalog(repo, empty_id) is None
    assert (await repo.prune_series_catalog_links()).total == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_merge_series_moves_catalog_link_to_target(repo: Repository) -> None:
    keeper = await _series(repo, "○○キャンプNTR", "BBB-001")
    other = await _series(repo, "町内キャンプNTR", "BBB-002")
    catalog = await repo.link_series_catalog(other, "916", "○○キャンプNTR")
    assert await _linked_catalog(repo, keeper) is None

    assert await repo.merge_facets(FacetKind.SERIES, keeper, [other]) is not None
    assert await _linked_catalog(repo, keeper) == catalog.id
    assert await _linked_catalog(repo, other) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_merge_series_does_not_leave_duplicate_links(repo: Repository) -> None:
    keeper = await _series(repo, "○○キャンプNTR", "BBB-001")
    other = await _series(repo, "町内キャンプNTR", "BBB-002")
    catalog = await repo.link_series_catalog(keeper, "916", "○○キャンプNTR")
    await repo.link_series_catalog(other, "916", "○○キャンプNTR")

    await repo.merge_facets(FacetKind.SERIES, keeper, [other])
    async with repo._session() as session:
        rows = (await session.execute(text("SELECT series_id, catalog_id FROM series_catalog_links"))).all()
    assert [tuple(r) for r in rows] == [(keeper, catalog.id)]
