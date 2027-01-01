"""(fork, Q625) 已有数据: 封套空着、缓存里 DMM 剧照首张是本片封套的片, 规则挑出来、重算排重做图片, 重做后封套补上."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest

from amane.aggregate.models import AggregatedMetadata
from amane.config import HotSettings, NfoImportConfig, ScrapingConfig
from amane.crawlers.models import MediaMetadata
from amane.enums import DownloadableResource
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.models import CacheKind, ScrapePart
from amane.handlers.rule_targets import MOVIE_TARGETS
from amane.media import ResourceStore
from amane.parsing import ContentType
from tests.aggregate.test_engine import MockCrawler
from tests.handlers.test_scrape_cover import _Factory
from tests.media.test_sample_jacket import PORTRAIT, PORTRAIT_URL, SCAN, STILL, _FrontClient

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.net.http import WebClient

NUMBER = "TST-001"


@pytest.mark.parametrize("locked", [False, True])
@pytest.mark.asyncio
async def test_rule_picks_film_and_recompute_asks_for_images(repo: Repository, tmp_path: Path, locked: bool) -> None:
    store = ResourceStore(engine=repo._engine, base_dir=tmp_path / "resources")
    web = cast("WebClient", _FrontClient({PORTRAIT_URL: PORTRAIT, STILL: SCAN}))
    for url in (PORTRAIT_URL, STILL):
        assert await store.acquire(url, web) is not None
    await repo.upsert_metadata(number=NUMBER, poster_urls=[PORTRAIT_URL], extrafanart_urls={"dmm": [STILL]})
    await repo.upsert_metadata(number="TST-002", poster_urls=[PORTRAIT_URL])  # 没有剧照
    film = await repo.get_metadata_by_number(NUMBER, "")
    assert film is not None
    if locked:
        film.locked_fields = ["thumb_urls"]

    assert await MOVIE_TARGETS["sample-picture-jacket"](repo, cast("object", None), None) == {film.id}  # type: ignore[arg-type]

    handler = ScrapeHandler(
        repo=repo,
        factory=None,  # type: ignore[arg-type]
        resource_store=store,
        pipeline_config=HotSettings(scraping=ScrapingConfig(download_resources=[DownloadableResource.thumb])),
        adjudicator=None,
        web_client=web,
    )
    found = await handler.restorable_images(film, {}, AggregatedMetadata(number=NUMBER))
    assert found == ({} if locked else {"thumb_urls": [STILL]})


@pytest.mark.asyncio
async def test_scrape_writes_the_borrowed_jacket_and_image_redo_keeps_it(repo: Repository, tmp_path: Path) -> None:
    store = ResourceStore(engine=repo._engine, base_dir=tmp_path / "resources")
    web = _FrontClient({PORTRAIT_URL: PORTRAIT, STILL: SCAN})
    media = MediaMetadata(
        number=NUMBER, title="朝の散歩", thumb_urls=[PORTRAIT_URL], poster_urls=[PORTRAIT_URL], extrafanart=[STILL]
    )
    factory = _Factory({"dmm": MockCrawler(media)})
    hot = HotSettings(
        nfo_import=NfoImportConfig(auto_on_scrape=False),
        scraping=ScrapingConfig(
            download_resources=[DownloadableResource.thumb, DownloadableResource.poster],
            content_routes={ContentType.CENSORED: ["dmm"]},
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
    for extra in ({"use_cache": set()}, {"use_cache": {CacheKind.metadata}, "parts": {ScrapePart.images}}):
        payload = {"number": NUMBER, "content_type": ContentType.CENSORED, "media_file_id": None, **extra}
        assert (await handler.handle(ScrapePayload.model_validate(payload))).success
        film = await repo.get_metadata_by_number(NUMBER, "")
        assert film is not None
        assert film.thumb_urls[:1] == [STILL]
        assert film.poster_urls[:1] == [PORTRAIT_URL]
    assert await MOVIE_TARGETS["sample-picture-jacket"](repo, cast("object", None), None) == set()  # type: ignore[arg-type]
