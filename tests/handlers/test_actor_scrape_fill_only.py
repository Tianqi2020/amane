"""演员刮削 (fork): 声明 ``fill_only`` 的来源 (javdatabase / avwiki_perfect) 不覆盖库内已有值, 库内为空才贡献; 普通来源行为不变.

用假爬虫 (不连库外资源、不发请求). 库内值来源不在本次结果里 (等同手填 / 已停用旧来源).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorFetcher, ActorMetadata
from amane.db.models import FacetKind
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload

if TYPE_CHECKING:
    from amane.db.repository import Repository


class _Crawler:
    def __init__(self, meta: ActorMetadata, *, fill_only: bool) -> None:
        self.fill_only = fill_only
        self._meta = meta

    async def fetch(self, name: str) -> ActorMetadata | None:
        return self._meta


class _Factory:
    def __init__(self, crawlers: dict[str, ActorFetcher]) -> None:
        self._crawlers = crawlers

    async def get_actor_crawlers(self, names: Iterable[str]) -> dict[str, ActorFetcher]:
        return {n: self._crawlers[n] for n in names if n in self._crawlers}


async def _scrape(repo: Repository, site: SiteName, *, fill_only: bool, library_birthday: str | None):
    hot = HotSettings(actor_scraping=ActorScrapingConfig(profile_sites=[site], image_sites=[], download_images=False))
    await repo.upsert_metadata(number="FO-001", actors=["三上悠亜"])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor = await repo.get_actor(next(a.id for a in actors if a.name == "三上悠亜"))
    assert actor is not None and actor.id is not None
    actor.gender = ActorGender.FEMALE
    actor.birthday = library_birthday
    await repo.save_actor(actor)
    meta = ActorMetadata(name="三上悠亜", birthday="1993-08-16", height=159, gender=ActorGender.FEMALE)
    handler = ActorScrapeHandler(
        repo, _Factory({site: _Crawler(meta, fill_only=fill_only)}), AsyncMock(), hot, web_client=None
    )
    await handler.handle(ActorScrapePayload(actor_id=actor.id))
    saved = await repo.get_actor(actor.id)
    assert saved is not None
    return saved


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("site", [SiteName.JAVDATABASE, SiteName.AVWIKI_PERFECT])
async def test_fill_only_keeps_library_value_and_fills_empty(repo: Repository, site: SiteName) -> None:
    saved = await _scrape(repo, site, fill_only=True, library_birthday="1990-01-01")
    assert saved.birthday == "1990-01-01"  # 库内已有: 不覆盖
    assert saved.height == 159  # 库内为空: 贡献


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("site", [SiteName.JAVDATABASE, SiteName.AVWIKI_PERFECT])
async def test_fill_only_contributes_when_library_empty(repo: Repository, site: SiteName) -> None:
    saved = await _scrape(repo, site, fill_only=True, library_birthday=None)
    assert saved.birthday == "1993-08-16"


@pytest.mark.asyncio(loop_scope="function")
async def test_normal_source_overrides_as_before(repo: Repository) -> None:
    saved = await _scrape(
        repo, SiteName.MINNANO, fill_only=False, library_birthday="1993-01-01"
    )  # 差不到一年: 照常覆盖
    assert saved.birthday == "1993-08-16"


@pytest.mark.asyncio(loop_scope="function")
async def test_on_demand_legacy_avwiki_snapshot_is_still_fill_only(repo: Repository) -> None:
    """按需模式下没请求 avwiki、只用库里旧快照时, 它仍是只填空来源: 库内罩杯 D (人工) 不被旧快照里的 G 覆盖."""
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.MINNANO, SiteName.AVBASE, SiteName.AVWIKI_PERFECT],
            image_sites=[],
            download_images=False,
        )
    )
    await repo.upsert_metadata(number="FO-002", actors=["三上悠亜"])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor = await repo.get_actor(next(a.id for a in actors if a.name == "三上悠亜"))
    assert actor is not None and actor.id is not None
    actor.gender = ActorGender.FEMALE
    actor.cup = "D"
    actor.field_sources = {"cup": "manual"}
    actor.raw = {"avwiki_perfect": {"name": "三上悠亜", "cup": "G", "gender": "female"}}
    await repo.save_actor(actor)
    full = {"birthday": "1993-08-16", "height": 159, "bust": 83, "waist": 58, "hip": 85, "gender": ActorGender.FEMALE}
    wiki = _Crawler(ActorMetadata(name="三上悠亜", cup="Z"), fill_only=True)
    crawlers: dict[str, ActorFetcher] = {
        "minnano": _Crawler(ActorMetadata(name="三上悠亜", **full), fill_only=False),  # type: ignore[arg-type]
        "avbase": _Crawler(ActorMetadata(name="三上悠亜", **full), fill_only=False),  # type: ignore[arg-type]
        "avwiki_perfect": wiki,
    }
    handler = ActorScrapeHandler(repo, _Factory(crawlers), AsyncMock(), hot, web_client=None)
    await handler.handle(ActorScrapePayload(actor_id=actor.id))
    saved = await repo.get_actor(actor.id)
    assert saved is not None and saved.cup == "D"
