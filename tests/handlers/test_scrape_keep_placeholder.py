"""(fork, Q573) 详情页把封面改指占位图时: 影片的封面网址和已有图片都不变; 以前已经被换掉的, 重做图片时换回来."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
from sqlmodel import select

from amane.db.completeness import CompletenessItem, missing_predicate
from amane.db.models import Metadata
from amane.enums import DownloadableResource, MetadataField
from amane.handlers.models import CacheKind, ScrapePart
from amane.handlers.rule_targets import MOVIE_TARGETS
from amane.lineage import runtime as lineage_runtime
from amane.lineage.store import LineageStore
from amane.media import ResourceStore
from tests.aggregate.test_engine import MockCrawler
from tests.handlers.test_scrape_cover import GONE, NUMBER, _CoverWeb, _scrape

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from pathlib import Path

    from amane.db.repository import Repository

OLD = "https://img.example.test/cover/old.jpg"
NO_IMAGE = "https://img.example.test/cover/noimage.jpg"
_KINDS = (DownloadableResource.thumb, DownloadableResource.poster)


@pytest.fixture
def resource_store(repo: Repository, tmp_path: Path) -> ResourceStore:
    """和 ``repo`` 同一个库 (生产里就是一个): 完整度查询与挑片要读资源表."""
    return ResourceStore(engine=repo._engine, base_dir=tmp_path / "resources")


@pytest_asyncio.fixture
async def lineage(tmp_path: Path) -> AsyncGenerator[LineageStore]:
    store = LineageStore(tmp_path / "lineage.db")
    lineage_runtime.set_store(store)
    yield store
    lineage_runtime.set_store(None)
    await store.close()


async def _run(repo: Repository, store: ResourceStore, thumb: str, **payload: Any) -> None:
    assert (
        await _scrape(repo, store, MockCrawler(None), _CoverWeb(), main_thumb=thumb, kinds=_KINDS, **payload)
    ).success


async def _film(repo: Repository) -> Any:
    meta = await repo.get_metadata_by_number(NUMBER, "")
    assert meta is not None
    return meta


async def _lacks_thumb(repo: Repository) -> bool:
    async with repo._session() as session:
        stmt = select(Metadata.id).where(missing_predicate(CompletenessItem.THUMB, (CompletenessItem.THUMB,)))
        return bool((await session.exec(stmt)).all())


@pytest.mark.parametrize(
    "placeholder",
    [pytest.param(GONE, id="下到了才认出"), pytest.param(NO_IMAGE, id="看网址就认出")],
)
@pytest.mark.asyncio
async def test_new_placeholder_address_keeps_the_cover(
    repo: Repository, resource_store: ResourceStore, placeholder: str
) -> None:
    await _run(repo, resource_store, OLD)
    before = await _film(repo)
    assert before.thumb_urls == [OLD]

    for _ in range(2):  # 第二次时快照早就不列旧网址了
        await _run(repo, resource_store, placeholder)
        after = await _film(repo)
        assert (after.thumb_urls, after.poster_urls) == (before.thumb_urls, before.poster_urls)
        assert await resource_store.resolve(after.thumb_urls[0]) is not None
        assert not await _lacks_thumb(repo)


@pytest.mark.asyncio
async def test_a_real_new_cover_still_replaces(repo: Repository, resource_store: ResourceStore) -> None:
    await _run(repo, resource_store, OLD)
    new = "https://img.example.test/cover/new.jpg"

    await _run(repo, resource_store, new)

    assert (await _film(repo)).thumb_urls == [new]


@pytest.mark.asyncio
async def test_cover_already_swapped_is_found_and_restored(
    repo: Repository, resource_store: ResourceStore, lineage: LineageStore
) -> None:
    await _run(repo, resource_store, OLD)
    from amane.handlers.scrape_keep import restored_images

    good = await _film(repo)
    await _run(repo, resource_store, GONE)  # 让本机记下它是占位图
    await repo.upsert_metadata(number=NUMBER, thumb_urls=[GONE])  # 旧代码写进去的样子
    assert await MOVIE_TARGETS["part7a-placeholder-cover"](repo, lineage, None) == {good.id}
    assert await restored_images(
        resource_store,
        lineage,
        await _film(repo),
        {},
        {MetadataField.THUMB_URLS: [GONE]},
        _KINDS,
    ) == {MetadataField.THUMB_URLS: [OLD]}

    await _run(repo, resource_store, GONE, parts={ScrapePart.images}, use_cache={CacheKind.metadata})

    assert (await _film(repo)).thumb_urls == [OLD]
    assert not await _lacks_thumb(repo)
    assert await MOVIE_TARGETS["part7a-placeholder-cover"](repo, lineage, None) == set()
