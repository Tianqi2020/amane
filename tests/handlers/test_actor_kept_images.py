"""(fork) 库里已有的头像跟来源网址走: 只填空页、依据不够但网址照留的页, 图留着 (不新加); 判为别人、撤网址、撤头像的照撤."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from sqlmodel import select

from amane.aggregate.actor import AggregatedActor
from amane.aggregate.actor_identity import RIVAL_PAGE, Assessment, Evidence, Resolution, SiteStatus
from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorMetadata
from amane.db.models import Actor, ActorCorrection, FacetKind
from amane.db.repos.actor_field_reviews import RestoredValues
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_profile_fix import fix_profile
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload
from amane.handlers.rule_targets import actor_targets

from .test_actor_scrape import _FakeActorCrawler, _FakeFactory

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

_PAGE = "https://a.example/p/1"
_A, _B, _OLD, _NEW, _ADDED = (f"https://img.example/{n}.jpg" for n in ("a", "b", "old", "new", "added"))


async def _actor(repo: Repository, images: list[str], source: str = "avbase") -> Actor:
    async with repo._write_session() as session:
        actor = Actor(
            name="架空頭子",
            image_urls=images,
            field_sources={"image_urls": source},
            source_urls={"stashdb": _PAGE},
        )
        session.add(actor)
        await session.commit()
    return actor


def _merged(images: list[str], source: str = "avbase") -> AggregatedActor:
    return AggregatedActor(image_urls=images, field_sources={"image_urls": source}, source_urls={"stashdb": _PAGE})


def _pages(*old: str) -> dict[str, ActorMetadata | None]:
    return {
        "avbase": ActorMetadata(name="架空頭子", image_urls=[_A, _B]),
        "stashdb": ActorMetadata(name="別の名", source_url=_PAGE, image_urls=[*old, _NEW]),
    }


@pytest.mark.parametrize(
    ("library", "result", "expected"),
    [
        pytest.param([_A, _OLD, _B], [_A, _B], [_A, _OLD, _B], id="原位放回"),
        pytest.param([_B, _OLD], [_A, _B], [_A, _B, _OLD], id="插在库里前一张之后"),
        pytest.param([_OLD, _A, _B], [_A, _B], [_OLD, _A, _B], id="没有新图: 次序与首图不变"),
        pytest.param([_OLD, _A, _B], [_ADDED, _A, _B], [_ADDED, _OLD, _A, _B], id="有新图: 新图仍在前"),
        pytest.param([_OLD], [_A, _B], [_A, _B, _OLD], id="前后都没有放末尾"),
    ],
)
@pytest.mark.parametrize("status", [SiteStatus.ACCEPTED, SiteStatus.UNUSED, SiteStatus.HELD])
async def test_library_images_of_linked_pages_stay(
    repo: Repository, status: SiteStatus, library: list[str], result: list[str], expected: list[str]
) -> None:
    """ACCEPTED 即只填空页; UNUSED / HELD 即依据不够、网址照留的页."""
    actor = await _actor(repo, library)
    resolution = Resolution(
        status={"avbase": SiteStatus.ACCEPTED, "stashdb": status}, lacking_sites=frozenset({"stashdb"})
    )
    fill = {"stashdb"} if status is SiteStatus.ACCEPTED else set()
    spared: set[str] = set()
    fixed = await fix_profile(
        repo,
        actor,
        _merged(result),
        resolution,
        _pages(_OLD),
        RestoredValues(),
        fill_only=fill,
        keep_image_sites=spared,
    )
    assert fixed.image_urls == expected  # 页上库里没有的图不新加
    assert fixed.field_sources["image_urls"] == "avbase"
    assert spared == (set() if status is SiteStatus.ACCEPTED else {"stashdb"})


@pytest.mark.parametrize(
    ("status", "detail"),
    [
        pytest.param(SiteStatus.FOREIGN, {}, id="判为别人"),
        pytest.param(SiteStatus.UNUSED, {}, id="有反证的不用"),
        pytest.param(SiteStatus.HELD, {RIVAL_PAGE: [9]}, id="共有页撤头像"),
    ],
)
async def test_images_of_revoked_pages_are_not_restored(
    repo: Repository, status: SiteStatus, detail: dict[str, object]
) -> None:
    actor = await _actor(repo, [_A, _OLD])
    resolution = Resolution(
        status={"avbase": SiteStatus.ACCEPTED, "stashdb": status},
        assessments={"stashdb": Assessment(Evidence.NONE, detail=detail)},
    )
    fixed = await fix_profile(repo, actor, _merged([_A]), resolution, _pages(_OLD), RestoredValues())
    assert fixed.image_urls == [_A]


async def test_revoked_images_are_dropped_one_by_one_beside_kept_ones(repo: Repository) -> None:
    """本次没有任何新图 (合并结果就是库里那一份): 判为别人的逐张撤并记纠正行, 依据不够页的留下."""
    actor = await _actor(repo, [_B, _OLD], source="minnano")
    resolution = Resolution(
        status={"minnano": SiteStatus.FOREIGN, "stashdb": SiteStatus.UNUSED}, lacking_sites=frozenset({"stashdb"})
    )
    pages = {**_pages(_OLD), "minnano": ActorMetadata(name="他の人", image_urls=[_B])}
    fixed = await fix_profile(repo, actor, _merged([_B, _OLD], "minnano"), resolution, pages, RestoredValues())
    assert fixed.image_urls == [_OLD]
    assert fixed.field_sources["image_urls"] == "stashdb"
    async with repo._session() as session:
        rows = (await session.exec(select(ActorCorrection).where(ActorCorrection.target == "image_urls"))).all()
    assert len(rows) == 1


async def test_scrape_keeps_avatar_of_a_held_page_whose_link_stays(repo: Repository) -> None:
    """写库之后的回撤不把网址照留的页的头像整份退掉."""
    await repo.upsert_metadata(number="KI-1", actors=["アンナ"])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor = await repo.get_actor(next(a.id for a in actors if a.name == "アンナ"))
    assert actor is not None and actor.id is not None
    page = ActorMetadata(name="桃谷りり", source_url=_PAGE, image_urls=[_OLD])
    actor.gender = ActorGender.FEMALE
    actor.image_urls = [_OLD]
    actor.field_sources = {"image_urls": "minnano"}
    actor.source_urls = {"minnano": _PAGE}
    await repo.save_actor(actor)
    factory = _FakeFactory(
        {"minnano": _FakeActorCrawler({"アンナ": page}), "wikipedia": _FakeActorCrawler({"アンナ": page})}
    )
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.MINNANO, SiteName.WIKIPEDIA], image_sites=[], download_images=False
        )
    )
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)
    await handler.handle(ActorScrapePayload(actor_id=actor.id, use_cache=set()))
    saved = await repo.get_actor(actor.id)
    assert saved is not None
    assert "minnano" in saved.source_urls
    assert saved.image_urls == [_OLD]
    assert saved.field_sources["image_urls"] == "minnano"


async def test_rerun_picks_actors_whose_avatar_comes_from_a_linked_page(repo: Repository) -> None:
    async with repo._write_session() as session:
        page = ActorMetadata(name="架空", image_urls=[_OLD]).model_dump(mode="json")
        with_it = Actor(name="架空寅子", image_urls=[_OLD], raw={str(SiteName.JAVDATABASE): page})
        without = Actor(name="架空卯子", image_urls=[_A], raw={str(SiteName.JAVDATABASE): page})
        session.add_all([with_it, without])
        await session.commit()
    assert with_it.id is not None and without.id is not None
    assert await actor_targets(["actor-avatar-follows-link"], repo, [with_it.id, without.id]) == [with_it.id]
