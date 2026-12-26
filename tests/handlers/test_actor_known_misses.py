"""(fork) 演员刮削沿用期限内的「没有」."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorFetcher, ActorMetadata
from amane.db.models import FacetKind
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload, CacheKind
from amane.sources import SOURCES_DB_NAME, SourcesStore
from amane.sources import runtime as sources_runtime

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from amane.db.repository import Repository

_NAME = "虚构花子"


class _Crawler:
    def __init__(self, hit: ActorMetadata | None = None) -> None:
        self.hit = hit
        self.calls = 0

    async def fetch(self, name: str) -> ActorMetadata | None:
        self.calls += 1
        return self.hit.model_copy(deep=True) if self.hit is not None else None


class _Factory:
    def __init__(self, crawlers: dict[str, _Crawler]) -> None:
        self._crawlers = crawlers

    async def get_actor_crawlers(self, names: Iterable[str]) -> dict[str, ActorFetcher]:
        return {n: self._crawlers[n] for n in names if n in self._crawlers}


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncIterator[SourcesStore]:
    found = SourcesStore(tmp_path / SOURCES_DB_NAME)
    previous = sources_runtime.get_store()
    sources_runtime.set_store(found)
    yield found
    sources_runtime.set_store(previous)
    await found.close()


def _handler(repo: Repository, minnano: _Crawler, gfriends: _Crawler) -> ActorScrapeHandler:
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.MINNANO], image_sites=[SiteName.GFRIENDS], download_images=False
        )
    )
    factory = _Factory({"minnano": minnano, "gfriends": gfriends})
    return ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)


def _avatar() -> ActorMetadata:
    return ActorMetadata(name=_NAME, image_urls=["https://img.example/a.jpg"])


async def _actor(repo: Repository) -> int:
    await repo.upsert_metadata(number="KM-001", actors=[_NAME])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = next(a.id for a in actors if a.name == _NAME)
    assert actor_id is not None
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.gender = ActorGender.FEMALE
    await repo.save_actor(actor)
    return actor_id


async def _rows(store: SourcesStore, table: str) -> list[str]:
    conn = await store.connection()
    async with conn.execute(f"SELECT site_key FROM {table} ORDER BY id") as cur:
        return [str(row[0]) for row in await cur.fetchall()]


@pytest.mark.asyncio
async def test_second_scrape_skips_sites_that_said_no(repo: Repository, store: SourcesStore) -> None:
    actor_id = await _actor(repo)
    minnano, gfriends = _Crawler(), _Crawler(_avatar())
    handler = _handler(repo, minnano, gfriends)
    assert (await handler.handle(ActorScrapePayload(actor_id=actor_id))).success
    first = minnano.calls

    again = await handler.handle(ActorScrapePayload(actor_id=actor_id))

    assert again.success and again.result is not None
    assert first == 1 and minnano.calls == 1
    assert await _rows(store, "fetch_attempts") == ["minnano"]  # 沿用的不记新行: 期限从真问那次算


@pytest.mark.parametrize("case", ["alias", "recheck", "refresh", "only_changed", "no_cache"])
@pytest.mark.asyncio
async def test_asked_again_when(repo: Repository, store: SourcesStore, case: str) -> None:
    actor_id = await _actor(repo)
    minnano, gfriends = _Crawler(), _Crawler(_avatar())
    handler = _handler(repo, minnano, gfriends)
    assert (await handler.handle(ActorScrapePayload(actor_id=actor_id))).success
    assert minnano.calls == 1
    if case == "alias":
        actor = await repo.get_actor(actor_id)
        assert actor is not None
        await repo.save_actor(actor, aliases=["虚构别名"])
    payload = ActorScrapePayload(
        actor_id=actor_id,
        use_cache=set() if case == "no_cache" else {CacheKind.metadata},
        recheck_misses=case == "recheck",
        refresh_sites=["minnano"] if case == "refresh" else [],
        only_changed=case == "only_changed",
    )

    assert (await handler.handle(payload)).success

    assert minnano.calls > 1
