"""(fork) 弃置片的数据单独成一类: 分类页计数、演员计数、系列架默认不含弃置片 (统一条件 ``metadata_not_discarded``)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.discard import DiscardRecord
from amane.db.models import FacetKind, Metadata, SortOrder, metadata_not_discarded
from amane.db.repo_types import ActorBrowseParams
from amane.db.repos import SeriesShelfSort

if TYPE_CHECKING:
    from amane.db.repository import Repository


async def _seed(repo: Repository) -> tuple[int, int]:
    """两部同演员、同片商、同系列、同标签的片, 弃置其中一部; 返回 (留下的 id, 弃置的 id)."""
    kept = await repo.upsert_metadata(
        number="DXC-001", actors=["演员甲"], studio="片商甲", publisher="厂牌甲", series="系列甲", tags=["标签甲"]
    )
    gone = await repo.upsert_metadata(
        number="DXC-002", actors=["演员甲"], studio="片商甲", publisher="厂牌甲", series="系列甲", tags=["标签甲"]
    )
    assert kept.id is not None and gone.id is not None
    assert await repo.apply_metadata_discard(gone.id, DiscardRecord(), []) is not None
    return kept.id, gone.id


async def _count(repo: Repository, kind: FacetKind, name: str) -> int:
    items, _ = await repo.list_facets(kind, search=name, limit=10)
    return next(item.count for item in items if item.name == name)


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("kind", "name"),
    [
        (FacetKind.ACTOR, "演员甲"),
        (FacetKind.STUDIO, "片商甲"),
        (FacetKind.PUBLISHER, "厂牌甲"),
        (FacetKind.SERIES, "系列甲"),
        (FacetKind.TAG, "标签甲"),
    ],
)
async def test_facet_counts_skip_discarded(repo: Repository, kind: FacetKind, name: str) -> None:
    await _seed(repo)

    assert await _count(repo, kind, name) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_get_facet_count_skips_discarded(repo: Repository) -> None:
    await _seed(repo)
    items, _ = await repo.list_facets(FacetKind.ACTOR, search="演员甲", limit=10)
    studios, _ = await repo.list_facets(FacetKind.STUDIO, search="片商甲", limit=10)

    actor = await repo.get_facet(FacetKind.ACTOR, items[0].id)
    studio = await repo.get_facet(FacetKind.STUDIO, studios[0].id)

    assert actor is not None and actor.count == 1
    assert studio is not None and studio.count == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_browse_count_and_filmless_skip_discarded(repo: Repository) -> None:
    kept_id, gone_id = await _seed(repo)
    lone = await repo.upsert_metadata(number="DXC-003", actors=["只在弃置片里的演员"])
    assert lone.id is not None
    assert await repo.apply_metadata_discard(lone.id, DiscardRecord(), []) is not None

    items, _ = await repo.browse_actors(ActorBrowseParams(search="演员", filmless="hide"))

    by_name = {item.name: item.count for item in items}
    assert by_name["演员甲"] == 1
    # 默认隐藏零作品演员: 只演过弃置片的演员也算零作品
    assert "只在弃置片里的演员" not in by_name
    assert kept_id != gone_id


@pytest.mark.asyncio(loop_scope="function")
async def test_series_shelf_counts_only_kept_films(repo: Repository) -> None:
    await _seed(repo)
    only_gone = await repo.upsert_metadata(number="DXC-009", series="系列乙")
    assert only_gone.id is not None
    assert await repo.apply_metadata_discard(only_gone.id, DiscardRecord(), []) is not None

    rows, total = await repo.series_shelf(sort_by=SeriesShelfSort.NAME, order=SortOrder.ASC)

    assert {r.name: r.count for r in rows} == {"系列甲": 1}
    assert total == 1


def test_not_discarded_predicate_is_the_single_condition() -> None:
    assert str(metadata_not_discarded()) == str(Metadata.discarded_at.is_(None))  # type: ignore[union-attr]


@pytest.mark.asyncio(loop_scope="function")
async def test_facet_cover_never_comes_from_a_discarded_film(repo: Repository) -> None:
    kept = await repo.upsert_metadata(
        number="KEEP-9", studio="片商封面", release="2020-01-01", poster_urls=["https://i/k.jpg"]
    )
    gone = await repo.upsert_metadata(
        number="GONE-9", studio="片商封面", release="2024-01-01", poster_urls=["https://i/g.jpg"]
    )
    assert gone.id is not None and kept.id is not None
    await repo.apply_metadata_discard(gone.id, DiscardRecord(), [])
    items, _ = await repo.list_facets(FacetKind.STUDIO, limit=10)
    facet_id = next(i.id for i in items if i.name == "片商封面")

    covers = await repo.facet_covers(FacetKind.STUDIO, [facet_id])

    assert covers[facet_id].number == "KEEP-9"
