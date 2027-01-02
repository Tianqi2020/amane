"""(fork, Q46) 已有数据: 封套空着、快照里有 DUGA 封面的片, 规则挑出来、重算排重做图片."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest

from amane.aggregate.models import AggregatedMetadata
from amane.config import HotSettings, ScrapingConfig
from amane.enums import DownloadableResource
from amane.handlers import ScrapeHandler
from amane.handlers.rule_targets import MOVIE_TARGETS
from amane.media import ResourceStore
from tests.media.test_sample_jacket import DUGA, PORTRAIT, PORTRAIT_URL, _FrontClient

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.net.http import WebClient


@pytest.mark.parametrize(
    ("cached", "other", "expected"),
    [
        pytest.param(True, False, True, id="缓存里核对通过"),
        pytest.param(True, True, False, id="缓存里核对不通过"),
        pytest.param(False, False, True, id="还没下载, 下了才能核对"),
    ],
)
@pytest.mark.asyncio
async def test_rule_picks_film_and_recompute_asks_for_images(
    repo: Repository, tmp_path: Path, cached: bool, other: bool, expected: bool
) -> None:
    store = ResourceStore(engine=repo._engine, base_dir=tmp_path / "resources")
    web = cast(
        "WebClient", _FrontClient({PORTRAIT_URL: PORTRAIT, DUGA: (1000, 671)}, frozenset({DUGA} if other else ()))
    )
    assert await store.acquire(PORTRAIT_URL, web) is not None
    if cached:
        assert await store.acquire(DUGA, web) is not None
    raw: dict[str, dict[str, object]] = {"avbase": {"thumb_urls": [DUGA]}}
    await repo.upsert_metadata(number="TST-001", poster_urls=[PORTRAIT_URL], raw=raw)
    await repo.upsert_metadata(number="TST-002", poster_urls=[PORTRAIT_URL])  # 没有 DUGA 图
    await repo.upsert_metadata(number="TST-003", thumb_urls=[PORTRAIT_URL], raw=raw)  # 已有封套
    film = await repo.get_metadata_by_number("TST-001", "")
    assert film is not None

    handler = ScrapeHandler(
        repo=repo,
        factory=None,  # type: ignore[arg-type]
        resource_store=store,
        pipeline_config=HotSettings(scraping=ScrapingConfig(download_resources=[DownloadableResource.thumb])),
        adjudicator=None,
        web_client=web,
    )
    candidate = AggregatedMetadata(number="TST-001", duga_covers=[DUGA])
    found = await handler.restorable_images(film, {}, candidate)
    assert found == ({"thumb_urls": [DUGA]} if expected else {})
    pick = MOVIE_TARGETS.get("duga-cover-fill")
    assert pick is not None and await pick(repo, cast("object", None), None) == {film.id}  # type: ignore[arg-type]
