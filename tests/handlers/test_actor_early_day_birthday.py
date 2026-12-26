"""(fork) 生日早一天: 走完整的演员离线重算, 现值来自常早一天的站时改成后一天 (后一天只有只填空来源写也照写). 名字与番号是编的, 日期组合取自实际情形;
``unlisted`` 是页面上没有作品可对照的 (只凭名字采用, 不写生日)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorFetcher, ActorMetadata
from amane.db.models import FacetKind
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload
from tests.handlers.test_actor_scrape_fill_only import _Crawler, _Factory

if TYPE_CHECKING:
    from amane.db.repository import Repository

_FILL_ONLY = {"javdatabase", "avwiki_perfect"}


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("source", "now", "pages", "expected", "unlisted"),
    [
        pytest.param(
            "javdatabase",
            "1982-11-10",
            {"javdatabase": "1982-11-10", "avwiki_perfect": "1982-11-11", "minnano": "1981-11-30"},
            "1982-11-11",
            {"minnano"},
            id="后一天只有只填空来源写",
        ),
        pytest.param(
            "javdatabase",
            "1981-05-22",
            {"javdatabase": "1981-05-22", "avwiki_perfect": "1981-05-23"},
            "1981-05-23",
            set(),
            id="只有两页",
        ),
        pytest.param(
            "javdatabase",
            "1979-05-30",
            {
                "javdatabase": "1979-05-30",
                "avwiki_perfect": "1979-05-31",
                "minnano": "1979-03-25",
                "javstash": "1979-03-05",
            },
            "1979-05-31",
            {"minnano", "javstash"},
            id="另有别的日期",
        ),
        pytest.param(
            "javdatabase",
            "1981-02-01",
            {"javdatabase": "1981-02-01", "avwiki_perfect": "1981-02-02", "minnano": "1981-02-02"},
            "1981-02-02",
            set(),
            id="后一天两页写",
        ),
        pytest.param(
            "javstash",
            "1974-02-27",
            {"javstash": "1974-02-27", "stashdb": "1974-02-27", "minnano": "1974-02-28", "javdatabase": "1974-02-28"},
            "1974-02-28",
            set(),
            id="两边都有常早一天的站",
        ),
    ],
)
async def test_offline_rescrape_moves_an_early_birthday_one_day_later(
    repo: Repository, source: str, now: str, pages: dict[str, str], expected: str, unlisted: set[str]
) -> None:
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName(s) for s in pages], image_sites=[], download_images=False
        )
    )
    await repo.upsert_metadata(number="ED-001", actors=["虚那甲"])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor = await repo.get_actor(next(a.id for a in actors if a.name == "虚那甲"))
    assert actor is not None and actor.id is not None
    metas = {
        site: ActorMetadata(
            name="虚那甲", birthday=day, gender=ActorGender.FEMALE, film_numbers=[] if site in unlisted else ["ED-001"]
        )
        for site, day in pages.items()
    }
    actor.gender = ActorGender.FEMALE
    actor.birthday = now
    actor.field_sources = {"birthday": source}
    actor.raw = {site: meta.model_dump(mode="json") for site, meta in metas.items()}
    await repo.save_actor(actor)
    crawlers: dict[str, ActorFetcher] = {
        site: _Crawler(meta, fill_only=site in _FILL_ONLY) for site, meta in metas.items()
    }
    handler = ActorScrapeHandler(repo, _Factory(crawlers), AsyncMock(), hot, web_client=None)

    await handler.handle(ActorScrapePayload(actor_id=actor.id, offline=True))

    saved = await repo.get_actor(actor.id)
    assert saved is not None and saved.birthday == expected
