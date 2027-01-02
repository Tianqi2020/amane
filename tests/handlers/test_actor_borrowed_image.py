"""(fork) gfriends 给的文件名是另一位演员时不采用; 来源网址只新写采用的页."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from amane.aggregate.actor_avatar import gfriends_file_name
from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorMetadata
from amane.db.models import ActorAlias
from amane.enums import SiteName
from amane.handlers.actor_avatar import borrowed_image_owner
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload
from amane.handlers.rule_targets import ACTOR_TARGETS

from .test_actor_scrape import _actor_id, _FakeActorCrawler, _FakeFactory

if TYPE_CHECKING:
    from amane.db.repository import Repository


@pytest.mark.parametrize(
    ("path", "name"),
    [
        ("Content/2-x/野々宮みさと.jpg", "野々宮みさと"),
        ("Content/2-x/AI-Fix-野々宮みさと.jpg?t=1", "野々宮みさと"),
        ("https://example.test/blob/master/Content/a/%E9%87%8E%E3%80%85-2.jpg", "野々"),
    ],
)
def test_gfriends_file_name(path: str, name: str) -> None:
    assert gfriends_file_name(path) == name


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("file_name", "other_exists", "used"),
    [
        pytest.param("野々宮みさと", True, False, id="文件名是另一位演员"),
        pytest.param("旧い芸名", False, True, id="文件名是库里没有的名字 (多半是她的旧名)"),
        pytest.param("小野寺舞", True, True, id="文件名就是她"),
        pytest.param("ありさ", True, True, id="只有名的文件名认不出是哪一位"),
    ],
)
async def test_borrowed_gfriends_image(repo: Repository, file_name: str, other_exists: bool, used: bool) -> None:
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.MINNANO], image_sites=[SiteName.GFRIENDS], download_images=False
        )
    )
    if other_exists and file_name != "小野寺舞":
        await _actor_id(repo, file_name)
    actor_id = await _actor_id(repo, "小野寺舞")
    url = "https://img.example/x.jpg"
    page = ActorMetadata(
        name="小野寺舞",
        image_urls=[url],
        source_url="https://example.test/blob/x.jpg",
        content_path=f"Content/2-x/{file_name}.jpg",
    )
    stale = "https://example.test/stale"
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.image_urls = [url]
    actor.source_urls = {"gfriends": "https://example.test/blob/x.jpg", "minnano": stale}
    actor.raw = {"gfriends": page.model_dump()}
    await repo.save_actor(actor)
    picked = await ACTOR_TARGETS["actor-adopted-page-links"](repo, [actor_id])
    assert picked == (set() if used else {actor_id})

    factory = _FakeFactory(
        {
            "minnano": _FakeActorCrawler({"小野寺舞": ActorMetadata(name="小野寺舞", height=156)}),
            "gfriends": _FakeActorCrawler({"小野寺舞": page}),
        }
    )
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)
    assert (await handler.handle(ActorScrapePayload(actor_id=actor_id))).success

    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert (url in saved.image_urls) is used
    assert ("gfriends" in saved.source_urls) is used
    records = {r.site: r.status for r in await repo.list_actor_identity_records(actor_id)}
    assert records["gfriends"] == ("accepted" if used else "foreign")


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(("adopts", "borrowed"), [(True, True), (False, False)])
async def test_gfriends_file_named_by_an_alias_of_another_actor(repo: Repository, adopts: bool, borrowed: bool) -> None:
    """文件名是另一位的别名、那位采用着同一张图: 是那一位的."""
    other = await _actor_id(repo, "架空里穂")
    mine = await _actor_id(repo, "架空あかり")
    await repo.add_actor_alias_row(other, "はるかみらい")
    url = "https://example.test/blob/x.jpg"
    if adopts:
        actor = await repo.get_actor(other)
        assert actor is not None
        actor.source_urls = {"gfriends": url}
        await repo.save_actor(actor)
    me = await repo.get_actor(mine)
    assert me is not None
    page = ActorMetadata(name="架空あかり", source_url=url, content_path="Content/x/はるかみらい.jpg")
    assert (await borrowed_image_owner(repo, me, page, aliases=[]) is not None) is borrowed


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(("born", "owner"), [("1987-05-01", "朝倉ことみ"), ("1996-05-01", None)])
async def test_alias_link_does_not_make_two_birth_years_one_person(
    repo: Repository, born: str, owner: str | None
) -> None:
    """(fork, Q530) 文件名是另一位的展示名, 那一位的别名里写着她: 生日年份差得远时仍是那一位的图."""
    other = await repo.get_actor(await _actor_id(repo, "朝倉ことみ"))
    actor = await repo.get_actor(await _actor_id(repo, "美咲あや"))
    assert other is not None and other.id is not None and actor is not None
    other.birthday, actor.birthday = born, "1996-08-01"
    await repo.save_actor(other)
    await repo.save_actor(actor)
    async with repo._write_session() as session:
        session.add(ActorAlias(actor_id=other.id, name="美咲あや", position=0))
        await session.commit()
    page = ActorMetadata(name="美咲あや", content_path="Content/2-x/朝倉ことみ.jpg")
    assert await borrowed_image_owner(repo, actor, page, aliases=[]) == owner
