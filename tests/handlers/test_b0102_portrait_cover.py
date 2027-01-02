"""(fork) 所有来源都没有横版封套时, 用海报那张竖版正面图当封套 (用户 01-02 定, 改清单 A-10); 有了横版就换回横版."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest

from amane.aggregate.models import AggregatedMetadata
from amane.config import HotSettings, NfoImportConfig, ScrapingConfig
from amane.crawlers.models import MediaMetadata
from amane.enums import DownloadableResource
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.rule_targets import MOVIE_TARGETS
from amane.media import ResourceStore
from amane.parsing import ContentType
from tests.aggregate.test_engine import MockCrawler
from tests.handlers.test_scrape_cover import _Factory
from tests.media.test_sample_jacket import PORTRAIT, PORTRAIT_URL, _FrontClient

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.models import Metadata
    from amane.db.repository import Repository
    from amane.net.http import WebClient

NUMBER = "TST-001"
WIDE = "https://cover.example.test/tst001.jpg"
SMALL = (423, 600)


def _handler(repo: Repository, tmp_path: Path, web: _FrontClient, thumbs: list[str]) -> ScrapeHandler:
    media = MediaMetadata(number=NUMBER, title="朝の散歩", thumb_urls=thumbs, poster_urls=[PORTRAIT_URL])
    return ScrapeHandler(
        repo=repo,
        factory=_Factory({"dmm": MockCrawler(media)}),  # type: ignore[arg-type]
        resource_store=ResourceStore(engine=repo._engine, base_dir=tmp_path / "resources"),
        pipeline_config=HotSettings(
            nfo_import=NfoImportConfig(auto_on_scrape=False),
            scraping=ScrapingConfig(
                download_resources=[DownloadableResource.thumb, DownloadableResource.poster],
                content_routes={ContentType.CENSORED: ["dmm"]},
            ),
        ),
        adjudicator=None,
        web_client=cast("WebClient", web),
    )


async def _scrape(repo: Repository, handler: ScrapeHandler) -> Metadata:
    payload = {"number": NUMBER, "content_type": ContentType.CENSORED, "media_file_id": None, "use_cache": set()}
    assert (await handler.handle(ScrapePayload.model_validate(payload))).success
    film = await repo.get_metadata_by_number(NUMBER, "")
    assert film is not None
    return film


@pytest.mark.asyncio
async def test_portrait_is_the_jacket_when_no_source_has_a_wide_one(repo: Repository, tmp_path: Path) -> None:
    web = _FrontClient({PORTRAIT_URL: PORTRAIT})
    film = await _scrape(repo, _handler(repo, tmp_path, web, [PORTRAIT_URL]))
    assert film.thumb_urls == [PORTRAIT_URL]
    assert film.poster_urls[:1] == [PORTRAIT_URL]


@pytest.mark.asyncio
async def test_small_portrait_is_not_used(repo: Repository, tmp_path: Path) -> None:
    web = _FrontClient({PORTRAIT_URL: SMALL})
    film = await _scrape(repo, _handler(repo, tmp_path, web, [PORTRAIT_URL]))
    assert film.thumb_urls == []


@pytest.mark.asyncio
async def test_wide_jacket_replaces_the_portrait_and_is_not_replaced_back(repo: Repository, tmp_path: Path) -> None:
    web = _FrontClient({PORTRAIT_URL: PORTRAIT, WIDE: (840, 565)})
    first = await _scrape(repo, _handler(repo, tmp_path, web, [PORTRAIT_URL]))
    assert first.thumb_urls == [PORTRAIT_URL]
    second = await _scrape(repo, _handler(repo, tmp_path, web, [PORTRAIT_URL, WIDE]))
    assert second.thumb_urls[:1] == [WIDE]
    assert second.poster_urls[:1] == [PORTRAIT_URL]
    # 横版还列着但这次下不到: 保持横版, 不退回竖图
    broken = _FrontClient({PORTRAIT_URL: PORTRAIT})
    third = await _scrape(repo, _handler(repo, tmp_path, broken, [PORTRAIT_URL, WIDE]))
    assert third.thumb_urls[:1] == [WIDE]


@pytest.mark.asyncio
async def test_wide_jacket_wins_over_the_portrait(repo: Repository, tmp_path: Path) -> None:
    web = _FrontClient({PORTRAIT_URL: PORTRAIT, WIDE: (840, 565)})
    film = await _scrape(repo, _handler(repo, tmp_path, web, [PORTRAIT_URL, WIDE]))
    assert film.thumb_urls[:1] == [WIDE]


@pytest.mark.asyncio
async def test_rule_picks_thumbless_films_and_recompute_asks_for_images(repo: Repository, tmp_path: Path) -> None:
    web = _FrontClient({PORTRAIT_URL: PORTRAIT})
    handler = _handler(repo, tmp_path, web, [])
    assert await handler._resource_store.acquire(PORTRAIT_URL, cast("WebClient", web)) is not None
    await repo.upsert_metadata(number=NUMBER, poster_urls=[PORTRAIT_URL])
    await repo.upsert_metadata(number="TST-002", poster_urls=[PORTRAIT_URL], thumb_urls=[WIDE])
    film = await repo.get_metadata_by_number(NUMBER, "")
    assert film is not None
    assert await MOVIE_TARGETS["b0102-portrait-cover"](repo, cast("object", None), None) == {film.id}  # type: ignore[arg-type]
    found = await handler.restorable_images(film, {}, AggregatedMetadata(number=NUMBER))
    assert found == {"thumb_urls": [PORTRAIT_URL]}
