"""(fork) ``find_page_claims``: 库里别的 (有影片的) 演员是否采用着同一个外部页."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import delete as sqla_delete
from sqlmodel import col

from amane.aggregate.actor_identity import CLAIM_HELD, PageClaim
from amane.db.actor_page_index import actor_page_index
from amane.db.models import Actor, MetadataActor
from amane.db.repos.actor_field_reviews import ActorIdentityDraft

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

PAGE = {"javdatabase": {"javdatabase": "sakura-ayame"}}


async def _actor(repo: Repository, name: str, *, films: bool = True) -> int:
    await repo.upsert_metadata(f"{name}-001", actors=[name])
    [actor] = await repo.get_actors_by_names([name])
    assert actor.id is not None
    if not films:  # 空壳: 演员行还在, 一部影片都不挂
        async with repo._write_session() as session:
            await session.exec(sqla_delete(MetadataActor).where(col(MetadataActor.actor_id) == actor.id))
            await session.commit()
    return actor.id


async def _record(repo: Repository, actor_id: int, *, status: str, evidence: str, **detail: object) -> None:
    await repo.replace_actor_identity_records(
        actor_id,
        [
            ActorIdentityDraft(
                site="javdatabase",
                evidence=evidence,
                status=status,
                common_films=1 if evidence == "confirmed" else 0,
                listed_films=3,
                reason="",
                detail={"page_ids": {"javdatabase": "sakura-ayame"}, **detail},
                snapshot_fetched_at=None,
            )
        ],
    )


@pytest.mark.parametrize(
    ("setup", "expected"),
    [
        pytest.param("adopted-id", [PageClaim(2, "桜あやめ", True)], id="provider-ids-and-confirmed-record"),
        pytest.param("record-only", [PageClaim(2, "桜あやめ", False)], id="accepted-record-without-the-merged-id"),
        pytest.param("claim-held", [PageClaim(2, "桜あやめ", False)], id="held-because-of-a-claim-still-counts"),
        pytest.param("held-other-reason", [PageClaim(2, "桜あやめ", False)], id="any-status-counts"),
        pytest.param("snapshot-only", [PageClaim(2, "桜あやめ", False)], id="snapshot-without-any-record"),
        pytest.param("other-id", [], id="different-page"),
        pytest.param("no-films", [], id="actor-without-films-is-ignored"),
    ],
)
async def test_find_page_claims(repo: Repository, setup: str, expected: list[PageClaim]) -> None:
    me = await _actor(repo, "佐倉あやめ")
    other = await _actor(repo, "桜あやめ", films=setup != "no-films")
    assert other == 2
    actor = await repo.get_actor(other)
    assert actor is not None
    if setup in ("adopted-id", "no-films"):
        actor.provider_ids = {"javdatabase": "https://www.javdatabase.com/idols/sakura-ayame/"}
        await repo.save_actor(actor)
        await _record(repo, other, status="accepted", evidence="confirmed")
    elif setup == "record-only":
        await _record(repo, other, status="accepted", evidence="none")
    elif setup == "claim-held":
        await _record(repo, other, status="held", evidence="none", **{CLAIM_HELD: True})
    elif setup == "held-other-reason":
        await _record(repo, other, status="held", evidence="none")
    elif setup == "snapshot-only":
        actor.raw = {"javdatabase": {"name": "Ayame Sakura", "provider_ids": {"javdatabase": "Sakura-Ayame"}}}
        await repo.save_actor(actor)
    else:
        actor.provider_ids = {"javdatabase": "yuna-mizuki"}
        await repo.save_actor(actor)

    claims = await repo.find_page_claims(me, PAGE)

    assert claims.get("javdatabase", []) == expected
    assert await repo.find_page_claims(me, {}) == {}


async def test_snapshots_are_not_rescanned_for_every_actor(repo: Repository) -> None:
    """(fork, 审查第 3 轮) 快照只整表读一次, 之后只重读改过的演员; 改过的马上查得到, 换掉的编号不再算."""
    me = await _actor(repo, "佐倉あやめ")
    others = [await _actor(repo, f"桜あやめ{i}") for i in range(5)]

    async def snapshot(actor_id: int, slug: str) -> None:
        actor = await repo.get_actor(actor_id)
        assert actor is not None
        actor.raw = {"javdatabase": {"name": "x", "provider_ids": {"javdatabase": slug}}, "_note": {"k": 1}}
        await repo.save_actor(actor)

    await snapshot(others[0], "Sakura-Ayame")
    assert [c.actor_id for c in (await repo.find_page_claims(me, PAGE))["javdatabase"]] == [others[0]]
    async with repo._session() as session:
        index = actor_page_index(session)
    read = index.rows_read
    for _ in range(3):
        await repo.find_page_claims(me, PAGE)
    assert index.rows_read == read

    await snapshot(others[1], "https://www.javdatabase.com/idols/sakura-ayame/")
    await snapshot(others[0], "someone-else")
    assert [c.actor_id for c in (await repo.find_page_claims(me, PAGE))["javdatabase"]] == [others[1]]
    assert index.rows_read == read + 2


async def test_rolled_back_snapshot_is_not_indexed(repo: Repository) -> None:
    me = await _actor(repo, "佐倉あやめ")
    other = await _actor(repo, "桜あやめ")
    assert await repo.find_page_claims(me, PAGE) == {}
    async with repo._write_session() as session:
        actor = await session.get(Actor, other)
        assert actor is not None
        actor.raw = {"javdatabase": {"provider_ids": {"javdatabase": "sakura-ayame"}}}
        session.add(actor)
        await session.flush()
        await session.rollback()
    assert await repo.find_page_claims(me, PAGE) == {}
