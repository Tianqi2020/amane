"""演员新建时按比对键查重 (台账 Q108: 北条麻妃 / 北條麻妃 两条记录); 以及站点结果比对用的影片清单."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlmodel import select

from amane.db.actor_lookup import resolve_actor_by_name
from amane.db.models import Actor, MetadataActor, NfoFieldReview, NfoReviewChoice, NfoReviewStatus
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
