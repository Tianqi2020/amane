"""(fork) 来源的一览突然少了很多时不当成下架: 原清单保留并提醒."""

import pytest

from amane.crawlers.models import SeriesWork
from amane.db.repository import Repository

from .test_series_catalogs import _link, _works

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _listed(repo: Repository, catalog_id: int) -> dict[str, bool]:
    return {w.number: w.in_source for w in await repo.list_series_catalog_works(catalog_id)}


async def _setup(repo: Repository, *numbers: str) -> int:
    catalog_id, _ = await _link(repo, "系列甲")
    await repo.apply_series_works(catalog_id, _works(*numbers))
    return catalog_id


async def test_sharply_shorter_list_keeps_works_and_warns(repo: Repository) -> None:
    catalog_id = await _setup(repo, "A-1", "A-2", "A-3", "A-4", "A-5")
    added = await repo.apply_series_works(catalog_id, _works("A-1", "A-6"))
    assert added == 1
    assert await _listed(repo, catalog_id) == dict.fromkeys(["A-1", "A-2", "A-3", "A-4", "A-5", "A-6"], True)
    catalog = await repo.get_series_catalog(catalog_id)
    assert catalog is not None and catalog.refresh_error is not None and "5" in catalog.refresh_error


@pytest.mark.parametrize("kept", [("A-1", "A-2", "A-3"), ("A-1", "A-2", "A-3", "A-4")])
async def test_small_drop_is_applied(repo: Repository, kept: tuple[str, ...]) -> None:
    catalog_id = await _setup(repo, "A-1", "A-2", "A-3", "A-4", "A-5")
    await repo.apply_series_works(catalog_id, _works(*kept))
    listed = await _listed(repo, catalog_id)
    assert [n for n, ok in sorted(listed.items()) if ok] == list(kept)
    catalog = await repo.get_series_catalog(catalog_id)
    assert catalog is not None and catalog.refresh_error is None


async def test_one_of_two_works_removed_is_applied(repo: Repository) -> None:
    catalog_id = await _setup(repo, "A-1", "A-2")
    await repo.apply_series_works(catalog_id, [SeriesWork(number="A-1")])
    assert await _listed(repo, catalog_id) == {"A-1": True, "A-2": False}
