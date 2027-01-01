"""(fork, Q573) 详情页把封面改指占位图时: 影片的封面网址和已有图片都不变; 以前已经被换掉的, 重做图片时换回来."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, cast

import pytest
import pytest_asyncio
from sqlmodel import select

from amane.aggregate.models import AggregatedMetadata
from amane.config import HotSettings, NfoImportConfig, ScrapingConfig
from amane.db.completeness import CompletenessItem, missing_predicate
from amane.db.models import Metadata
from amane.enums import DownloadableResource, MetadataField
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.models import CacheKind, RecomputePayload, ScrapePart
from amane.handlers.recompute import RecomputeHandler
from amane.handlers.rule_targets import MOVIE_TARGETS
from amane.handlers.scrape_keep import fields_left_without_images, restored_images
from amane.lineage import runtime as lineage_runtime
from amane.lineage.store import LineageStore
from amane.media import ResourceStore
from amane.media.resource_store import META_PLACEHOLDER
from amane.parsing import ContentType
from amane.sources import runtime as sources_runtime
from amane.sources.store import SourcesStore
from tests.aggregate.test_engine import MockCrawler
from tests.handlers.test_scrape_cover import GONE, JPTT, NUMBER, _CoverWeb, _Factory, _scrape
from tests.handlers.test_scrape_cover import _film as _media

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.net.http import WebClient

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


OTHER = "https://other.example.test/cover/other.jpg"  # 另一站列的真图


async def _two_sites(repo: Repository, store: ResourceStore, dmm: str, other: list[str], web: _CoverWeb) -> None:
    factory = _Factory(
        {
            "dmm": MockCrawler(_media(thumb_urls=[dmm])),
            "javbus": MockCrawler(_media(thumb_urls=other)),
            JPTT: MockCrawler(None),
        }
    )
    hot = HotSettings(
        nfo_import=NfoImportConfig(auto_on_scrape=False),
        scraping=ScrapingConfig(
            download_resources=list(_KINDS),
            content_routes={ContentType.CENSORED: ["dmm", "javbus"]},
            rescue_routes={ContentType.CENSORED: [JPTT]},
        ),
    )
    handler = ScrapeHandler(
        repo=repo,
        factory=factory,  # type: ignore[arg-type]
        resource_store=store,
        pipeline_config=hot,
        adjudicator=None,
        web_client=cast("WebClient", web),
    )
    payload = {"number": NUMBER, "content_type": ContentType.CENSORED, "media_file_id": None, "use_cache": set()}
    assert (await handler.handle(ScrapePayload.model_validate(payload))).success


@pytest.mark.asyncio
async def test_placeholder_beside_an_undownloadable_picture_keeps_the_cover(
    repo: Repository, resource_store: ResourceStore
) -> None:
    web = _CoverWeb(fail={OTHER})
    await _two_sites(repo, resource_store, OLD, [], web)
    before = await _film(repo)

    await _two_sites(repo, resource_store, GONE, [OTHER], web)

    after = await _film(repo)
    assert (after.thumb_urls, after.poster_urls) == (before.thumb_urls, before.poster_urls)


@pytest.mark.asyncio
async def test_placeholder_beside_a_downloadable_picture_takes_that_picture(
    repo: Repository, resource_store: ResourceStore
) -> None:
    web = _CoverWeb()
    await _two_sites(repo, resource_store, OLD, [], web)

    await _two_sites(repo, resource_store, GONE, [OTHER], web)

    assert (await _film(repo)).thumb_urls[:1] == [OTHER]


@pytest.mark.asyncio
async def test_swapped_poster_is_restored_unless_locked(
    repo: Repository, resource_store: ResourceStore, lineage: LineageStore
) -> None:
    await _run(repo, resource_store, OLD)
    good = await _film(repo)
    await _run(repo, resource_store, GONE)
    await repo.upsert_metadata(number=NUMBER, thumb_urls=[GONE], poster_urls=[GONE])

    found = await restored_images(
        resource_store, lineage, await _film(repo), {}, {MetadataField.POSTER_URLS: [GONE]}, _KINDS
    )
    assert found == {MetadataField.POSTER_URLS: good.poster_urls[:1]}
    handler = ScrapeHandler(
        repo=repo,
        factory=_Factory({}),  # type: ignore[arg-type]
        resource_store=resource_store,
        pipeline_config=HotSettings(scraping=ScrapingConfig(download_resources=list(_KINDS))),
        adjudicator=None,
        web_client=cast("WebClient", _CoverWeb()),
    )
    candidate = AggregatedMetadata(number=NUMBER, thumb_urls=[GONE], poster_urls=[GONE])
    assert set(await handler.restorable_images(await _film(repo), {}, candidate)) == {"thumb_urls", "poster_urls"}
    locked = await _film(repo)
    locked.locked_fields = ["thumb_urls"]
    assert set(await handler.restorable_images(locked, {}, candidate)) == {"poster_urls"}


@pytest.mark.parametrize(
    ("history", "expected"),
    [
        pytest.param([OLD, OTHER], OTHER, id="只认紧挨着的那个"),
        pytest.param([OLD, OTHER, GONE], OTHER, id="中间的占位图跳过"),
        pytest.param([OLD, "https://never.example.test/x.jpg"], None, id="紧挨着的站不住就不往前找"),
        pytest.param([OLD, "https://img.example.test/video/xyz00999/xyz00999pl.jpg"], None, id="别的编号不换回"),
    ],
)
@pytest.mark.asyncio
async def test_only_the_value_just_before_the_placeholder_is_restored(
    repo: Repository, resource_store: ResourceStore, lineage: LineageStore, history: list[str], expected: str | None
) -> None:
    for url in (OLD, OTHER, "https://img.example.test/video/xyz00999/xyz00999pl.jpg", GONE):
        await _run(repo, resource_store, url)  # 让本机有这些图 / 记下占位图
    conn = await lineage.connection()
    await conn.execute("DELETE FROM field_values WHERE field = 'thumb_urls'")
    for url in [*history, GONE]:
        await conn.execute(
            "INSERT INTO field_values (judgment_id, number, field, value, value_hash, origin, created_at, code_version) "
            "VALUES (0, ?, 'thumb_urls', ?, '', 'test', '', '')",
            (NUMBER, json.dumps(url)),
        )
        await conn.commit()
    await repo.upsert_metadata(number=NUMBER, thumb_urls=[GONE])

    found = await restored_images(
        resource_store, lineage, await _film(repo), {}, {MetadataField.THUMB_URLS: [GONE]}, _KINDS
    )

    assert found == ({MetadataField.THUMB_URLS: [expected]} if expected else {})


@pytest.mark.asyncio
async def test_offline_recompute_queues_the_image_redo_that_restores_the_cover(
    repo: Repository, resource_store: ResourceStore, lineage: LineageStore, tmp_path: Path
) -> None:
    """离线那条路: 重算认出能换回 → 离线采用排「只重做图片」 → 换回原封面."""
    await _run(repo, resource_store, OLD)
    await _run(repo, resource_store, GONE)
    await repo.upsert_metadata(number=NUMBER, thumb_urls=[GONE], poster_urls=[GONE])
    sources = SourcesStore(tmp_path / "sources.db")
    sources_runtime.set_store(sources)
    try:
        scrape = ScrapeHandler(
            repo=repo,
            factory=_Factory({"dmm": MockCrawler(_media(thumb_urls=[GONE]))}),  # type: ignore[arg-type]
            resource_store=resource_store,
            pipeline_config=HotSettings(scraping=ScrapingConfig(download_resources=list(_KINDS))),
            adjudicator=None,
            web_client=cast("WebClient", _CoverWeb()),
        )
        recompute = RecomputeHandler(repo, scrape, lambda: HotSettings().rating)
        pending = (
            await recompute.handle(RecomputePayload(scope="all", max_per_second=200, adopt_differs=True))
        ).followups
        kinds: list[set[str]] = []
        for _ in range(3):
            following = []
            for task in [t for t in pending if "number" in t.payload]:  # 演员刮削后继不在此列
                payload = ScrapePayload.model_validate(task.payload)
                kinds.append({"offline" if payload.offline else "online"})
                out = await scrape.handle(payload)
                assert out.success
                following += out.followups
            pending = following
    finally:
        sources_runtime.set_store(None)
        await sources.close()

    assert {"online"} in kinds
    assert (await _film(repo)).thumb_urls == [OLD]


@pytest.mark.parametrize(
    ("code", "kept"), [pytest.param("tst00123", True, id="本片预告"), pytest.param("xyz00999", False, id="别片预告")]
)
@pytest.mark.asyncio
async def test_only_a_trailer_of_this_film_is_kept(
    repo: Repository, resource_store: ResourceStore, code: str, kept: bool
) -> None:
    """(fork, Q572) 聚合丢掉的别片预告, 不因快照还列着、本机有文件就留下."""
    url = f"https://cc3001.example.test/litevideo/freepv/{code[0]}/{code[:3]}/{code}/{code}_mhb_w.mp4"
    assert await resource_store.resolve_source(url, cast("WebClient", _CoverWeb())) is not None
    prior = Metadata(number=NUMBER, trailer_urls=[url])
    raw = {"javbus": {"trailer_urls": [url]}}

    found = await fields_left_without_images(
        resource_store, prior, raw, {MetadataField.TRAILER_URLS: []}, (DownloadableResource.trailer,)
    )

    assert found == ({MetadataField.TRAILER_URLS} if kept else set())


FLAGGED = "https://img.example.test/cover/flagged.jpg"


@pytest.mark.asyncio
async def test_an_address_from_a_barred_site_is_not_restored(
    repo: Repository, resource_store: ResourceStore, lineage: LineageStore
) -> None:
    await _run(repo, resource_store, OLD)
    await _run(repo, resource_store, GONE)
    await repo.upsert_metadata(number=NUMBER, thumb_urls=[GONE])
    raw = {"javbus": {"thumb_urls": [OLD], "_identity": {"state": "excluded", "reason": "other_film"}}}

    found = await restored_images(
        resource_store, lineage, await _film(repo), raw, {MetadataField.THUMB_URLS: [GONE]}, _KINDS
    )

    assert found == {}


@pytest.mark.asyncio
async def test_a_flagged_row_the_user_judged_normal_is_no_placeholder(
    repo: Repository, resource_store: ResourceStore
) -> None:
    await _run(repo, resource_store, OLD)
    await resource_store._patch_meta_locked(OLD, {META_PLACEHOLDER: {"sha256": "old"}}, ())
    assert await resource_store.is_placeholder_address(OLD)
    record = await resource_store.get_by_url(OLD)
    assert record is not None and record.content_hash is not None

    resource_store.ledger.confirm(record.content_hash, "normal")

    assert not await resource_store.is_placeholder_address(OLD)


@pytest.mark.asyncio
async def test_a_flagged_new_address_with_a_local_file_keeps_the_cover(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """新地址只带占位标记、本机却有文件: 仍是占位图, 现用好图不让位."""
    await _run(repo, resource_store, OLD)
    assert await resource_store.resolve_source(FLAGGED, cast("WebClient", _CoverWeb())) is not None
    await resource_store._patch_meta_locked(FLAGGED, {META_PLACEHOLDER: {"sha256": "old"}}, ())
    prior = Metadata(number=NUMBER, thumb_urls=[OLD])

    found = await fields_left_without_images(
        resource_store,
        prior,
        {"dmm": {"thumb_urls": [FLAGGED]}},
        {MetadataField.THUMB_URLS: [FLAGGED]},
        _KINDS,
    )

    assert found == {MetadataField.THUMB_URLS}
