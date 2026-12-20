"""演员新建时按比对键查重 (台账 Q108: 北条麻妃 / 北條麻妃 两条记录); 以及站点结果比对用的影片清单."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlmodel import select

from amane.db.actor_lookup import resolve_actor_by_name
from amane.db.models import Actor, ActorAlias, MetadataActor, NfoFieldReview, NfoReviewChoice, NfoReviewStatus
from amane.enums import MetadataField

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


async def _actor_names(repo: Repository) -> list[str]:
    async with repo._session() as session:
        return sorted((await session.exec(select(Actor.name))).all())


async def test_scrape_write_reuses_the_key_equal_actor(repo: Repository) -> None:
    await repo.upsert_metadata("JUR-328", actors=["北條麻妃"])
    await repo.upsert_metadata("JUQ-357", actors=["北条麻妃"])
    assert await _actor_names(repo) == ["北條麻妃"]


async def test_manual_nfo_review_choice_does_not_create_a_key_equal_actor(repo: Repository) -> None:
    """人工在字段审核里选了 NFO 的写法 (北條): 库里已有同键的 北条, 不再新建第二个实体."""
    await repo.upsert_metadata("JUQ-357", actors=["北条麻妃"])
    film = await repo.upsert_metadata("JUR-328", actors=["别人"])
    assert film.id is not None
    async with repo._write_session() as session:
        review = NfoFieldReview(
            metadata_id=film.id,
            field=MetadataField.ACTORS,
            status=NfoReviewStatus.PENDING,
            nfo_value=["北條麻妃"],
            online_value=["别人"],
        )
        session.add(review)
        await session.commit()
        await session.refresh(review)
        review_id = review.id
    assert review_id is not None

    resolved = await repo.resolve_nfo_review(review_id, NfoReviewChoice.NFO, {"actors": ["北條麻妃"]})

    assert resolved is not None
    metadata, _review = resolved
    assert metadata.actors == ["北条麻妃"]
    assert "北條麻妃" not in await _actor_names(repo)


async def test_existing_duplicates_do_not_breed_a_third_entity(repo: Repository) -> None:
    """已有两个同键实体 (旧存量): 再来一个同键写法时归到影片多的那个, 不再新建."""
    async with repo._write_session() as session:
        first, second = Actor(name="北條麻妃"), Actor(name="北条麻妃")
        session.add_all([first, second])
        await session.commit()
    films = [await repo.upsert_metadata(f"DUP-{i}", actors=["x"]) for i in range(3)]
    async with repo._write_session() as session:
        busy = (await session.exec(select(Actor).where(Actor.name == "北条麻妃"))).one()
        assert busy.id is not None
        for film in films[:2]:
            assert film.id is not None
            session.add(MetadataActor(metadata_id=film.id, actor_id=busy.id, position=1))
        await session.commit()

    async with repo._write_session() as session:
        actor = await resolve_actor_by_name(session, "北条 麻妃", by_key=True)
        await session.commit()
    assert actor is not None and actor.name == "北条麻妃"
    assert await _actor_names(repo) == ["x", "北条麻妃", "北條麻妃"]


async def _two_records_of_one_person(repo: Repository, *, second_ids: dict[str, str]) -> tuple[int, int]:
    """甲 (影片多) 与乙 (刮削新建的短名实体) 的别名里都收着「现艺名」; 甲的展示名不在乙的别名里, 只能靠站点 id 认."""
    async with repo._write_session() as session:
        first = Actor(
            name="旧艺名甲",
            provider_ids={"minnano": "https://www.minnano-av.com/actress100.html", "avbase": "45"},
        )
        second = Actor(name="短名", provider_ids=second_ids)
        session.add_all([first, second])
        await session.flush()
        assert first.id is not None and second.id is not None
        session.add_all(
            [ActorAlias(actor_id=a, name="现艺名乙", position=0, match_key="现艺名乙") for a in (first.id, second.id)]
        )
        await session.commit()
        return first.id, second.id


async def test_alias_holders_sharing_site_ids_do_not_breed_a_third_entity(repo: Repository) -> None:
    """同一个资料站页面 (minnano 与 avbase 都一致) 挂在两条实体上: 它们是同一人的重复建档, 别名命中时取影片多的那条, 不新建展示名实体."""
    first, second = await _two_records_of_one_person(
        repo, second_ids={"minnano": "https://www.minnano-av.com/actress100.html", "avbase": "45"}
    )
    film = await repo.upsert_metadata("ONE-001", actors=["x"])
    assert film.id is not None
    async with repo._write_session() as session:
        session.add(MetadataActor(metadata_id=film.id, actor_id=first, position=1))
        await session.commit()
    async with repo._write_session() as session:
        actor = await resolve_actor_by_name(session, "现艺名乙")
        await session.commit()
    assert actor is not None and actor.id == first
    assert "现艺名乙" not in await _actor_names(repo)
    assert second != first


async def test_alias_holders_with_different_site_ids_stay_ambiguous(repo: Repository) -> None:
    """站点 id 不一致的两条实体只是共用一个别名: 仍是歧义, 以该名字新建展示名实体 (不归给任何一个共享候选)."""
    await _two_records_of_one_person(
        repo, second_ids={"minnano": "https://www.minnano-av.com/actress999.html", "avbase": "46"}
    )
    async with repo._write_session() as session:
        actor = await resolve_actor_by_name(session, "现艺名乙")
        await session.commit()
    assert actor is not None and actor.name == "现艺名乙"


async def test_one_site_id_alone_does_not_link_alias_holders(repo: Repository) -> None:
    """只有一个键的 id 一致 (可能是合集页或搜错的页面) 不够认同一人."""
    await _two_records_of_one_person(
        repo, second_ids={"minnano": "https://www.minnano-av.com/actress100.html", "avbase": "46"}
    )
    async with repo._write_session() as session:
        actor = await resolve_actor_by_name(session, "现艺名乙")
        await session.commit()
    assert actor is not None and actor.name == "现艺名乙"


async def test_ambiguous_display_name_does_not_bridge_the_alias_holders(repo: Repository) -> None:
    """展示名「れおな」同时是两个别人的别名: 它不把这几个互不相干的人连成一个 (仍是歧义); 只是一个实体的别名时照样连."""
    async with repo._write_session() as session:
        bare, a, b = Actor(name="れおな"), Actor(name="甲れおな"), Actor(name="乙れおな")
        session.add_all([bare, a, b])
        await session.flush()
        assert a.id is not None and b.id is not None
        session.add_all([ActorAlias(actor_id=i, name="れおな", position=0, match_key="れおな") for i in (a.id, b.id)])
        await session.commit()
    ids, _, ambiguous = (await repo.actor_entities_with_ambiguity(["れおな"]))["れおな"]
    assert ambiguous and ids == frozenset()


async def test_display_name_that_is_one_entitys_alias_still_links(repo: Repository) -> None:
    async with repo._write_session() as session:
        bare, a = Actor(name="れおな"), Actor(name="甲れおな")
        session.add_all([bare, a])
        await session.flush()
        assert a.id is not None
        session.add(ActorAlias(actor_id=a.id, name="れおな", position=0, match_key="れおな"))
        await session.commit()
    ids, _, ambiguous = (await repo.actor_entities_with_ambiguity(["れおな"]))["れおな"]
    assert not ambiguous and len(ids) == 2


async def test_entities_with_different_site_ids_are_not_linked_by_name(repo: Repository) -> None:
    """展示名恰好是另一实体的别名, 但两边的资料站人物页 id 不同 (资料站当作两个人): 不连成一人, 读路径按歧义处理."""
    async with repo._write_session() as session:
        first = Actor(name="甲乙", provider_ids={"avbase": "1"})
        second = Actor(name="丙丁", provider_ids={"avbase": "2"})
        session.add_all([first, second])
        await session.flush()
        assert first.id is not None
        session.add(ActorAlias(actor_id=first.id, name="丙丁", position=0, match_key="丙丁"))
        await session.commit()
    ids, _, ambiguous = (await repo.actor_entities_with_ambiguity(["丙丁"]))["丙丁"]
    assert ambiguous and ids == frozenset()


async def test_name_link_still_works_when_site_ids_do_not_conflict(repo: Repository) -> None:
    async with repo._write_session() as session:
        first = Actor(name="甲乙", provider_ids={"avbase": "1"})
        second = Actor(name="丙丁", provider_ids={"minnano": "9"})
        session.add_all([first, second])
        await session.flush()
        assert first.id is not None
        session.add(ActorAlias(actor_id=first.id, name="丙丁", position=0, match_key="丙丁"))
        await session.commit()
    ids, _, ambiguous = (await repo.actor_entities_with_ambiguity(["丙丁"]))["丙丁"]
    assert not ambiguous and len(ids) == 2


async def test_duplicate_entities_with_an_agreeing_site_id_stay_linked_despite_one_differing_key(
    repo: Repository,
) -> None:
    """重复建档的同一人: minnano / avbase 一致、只有 javdb 页面不同: 不算冲突, 照旧连成一人 (719 / 789 型)."""
    async with repo._write_session() as session:
        first = Actor(name="甲乙", provider_ids={"minnano": "9", "avbase": "1", "javdb": "a"})
        second = Actor(name="丙丁", provider_ids={"minnano": "9", "avbase": "1", "javdb": "b"})
        session.add_all([first, second])
        await session.flush()
        assert first.id is not None
        session.add(ActorAlias(actor_id=first.id, name="丙丁", position=0, match_key="丙丁"))
        await session.commit()
    ids, _, ambiguous = (await repo.actor_entities_with_ambiguity(["丙丁"]))["丙丁"]
    assert not ambiguous and len(ids) == 2
