"""(fork) 拆人、撤回合并、改挂: 能撤销, 不动用户认过的东西."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlmodel import col, select

from amane.db.models import (
    Actor,
    ActorAlias,
    ActorCorrection,
    ActorFieldReview,
    ActorFieldReviewStatus,
    ActorIdentityRecord,
    FacetDedupReview,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
    Metadata,
)
from amane.db.repos import ActorCorrectionDraft
from tests.db.test_actor_unmerge import GONE, KEEP, _add, _cast, _numbers, _seed

if TYPE_CHECKING:
    from amane.db.repository import Repository


async def _cast_of(repo: Repository, number: str) -> list[str]:
    async with repo._session() as session:
        film = (await session.exec(select(Metadata).where(col(Metadata.number) == number))).one()
    return list(film.actors or [])


@pytest.mark.asyncio
async def test_relinked_films_come_back_when_the_withdrawal_is_reverted(repo: Repository) -> None:
    other = await _add(repo, Actor(name=KEEP), [])
    holder = await _add(repo, Actor(name=GONE), [("WW-001", _cast(KEEP)), ("GG-001", _cast(GONE))])
    async with repo._write_session() as session:
        session.add(ActorAlias(actor_id=holder, name=KEEP, position=0))
        await session.commit()
    draft = ActorCorrectionDraft(
        kind="alias", actor_id=holder, target=KEEP, new_value=None, reason="回撤", evidence={"sites": ["javdb"]}
    )
    await repo.apply_actor_corrections("w1", [draft], applied_by="actor_scrape.withdraw")
    await repo.relink_films_of_withdrawn_aliases(holder, [KEEP], batch_id="w1")
    assert await _numbers(repo, other) == ["WW-001"]

    ids = await repo.relink_correction_ids(batch_id="w1")
    result = await repo.revert_actor_corrections("w1")
    assert (result.done, result.skipped) == (2, [])
    assert await _numbers(repo, holder) == ["GG-001", "WW-001"]
    assert await _numbers(repo, other) == []
    assert await _cast_of(repo, "WW-001") == [GONE]
    assert KEEP in await repo.get_actor_aliases(holder)
    [change] = await repo.relink_revert_changes(ids)
    assert [(r.old, r.new) for r in change.renames] == [(KEEP, GONE)]


@pytest.mark.asyncio
async def test_reverted_backfill_relink_is_not_done_again(repo: Repository) -> None:
    other = await _add(repo, Actor(name=KEEP), [])
    holder = await _add(repo, Actor(name=GONE), [("WW-001", _cast(KEEP))])
    await repo.relink_films_of_withdrawn_aliases(holder, [KEEP])
    assert await _numbers(repo, other) == ["WW-001"]
    async with repo._session() as session:
        row = (await session.exec(select(ActorCorrection))).one()
    assert row.batch_id.startswith(f"relink-{holder}-")
    await repo.revert_actor_corrections(row.batch_id)
    assert await _numbers(repo, holder) == ["WW-001"] and await _numbers(repo, other) == []
    assert await repo.relink_films_of_withdrawn_aliases(holder, [KEEP]) == []
    assert await repo.stranded_films(holder, [KEEP]) == []


async def _record(repo: Repository, actor_id: int, detail: dict[str, object]) -> None:
    async with repo._write_session() as session:
        session.add(
            ActorIdentityRecord(
                actor_id=actor_id, site="wikipedia", evidence="confirmed", status="accepted", detail=detail
            )
        )
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["adopted", "trusted"])
async def test_merge_with_a_page_the_user_vouched_for_is_only_queued(repo: Repository, how: str) -> None:
    keep_id, gone_id, review_id = await _seed(repo)
    if how == "adopted":
        await _record(repo, keep_id, {"adopted": True})
    else:
        await repo.trust_actor_site(keep_id, "wikipedia")
    assert await repo.reverse_misfiled_merge(review_id, "依据") is None
    keep = await repo.get_actor(keep_id)
    assert keep is not None and "wikipedia" in keep.raw and keep.overview == "她的简介"
    assert await repo.get_actor(gone_id) is None
    async with repo._session() as session:
        [row] = (await session.exec(select(ActorFieldReview).where(col(ActorFieldReview.actor_id) == keep_id))).all()
    assert row.status is ActorFieldReviewStatus.PENDING and row.candidates == {GONE: ["wikipedia"]}
    assert await repo.misfiled_merges(keep_id) == []


@pytest.mark.asyncio
async def test_reverting_the_unmerge_record_puts_the_page_and_record_back(repo: Repository) -> None:
    keep_id, _, review_id = await _seed(repo)
    await _record(repo, keep_id, {"cast_name": GONE})
    async with repo._write_session() as session:  # 合并后才从对方页面来的一项: 撤回合并时撤下, 还原时放回
        actor = await session.get(Actor, keep_id)
        assert actor is not None
        actor.birthplace = "某地"
        actor.field_sources = {**actor.field_sources, "birthplace": "wikipedia"}
        session.add(actor)
        await session.commit()
    before = await repo.get_actor(keep_id)
    assert before is not None
    assert await repo.reverse_misfiled_merge(review_id, "依据") is not None
    assert await repo.list_actor_identity_records(keep_id) == []

    stripped = await repo.get_actor(keep_id)
    assert stripped is not None and "wikipedia" not in stripped.raw and stripped.birthplace is None

    result = await repo.revert_actor_corrections(f"unmerge-{keep_id}-{review_id}")
    assert (result.done, result.skipped) == (1, [])
    after = await repo.get_actor(keep_id)
    assert after is not None
    assert after.raw["wikipedia"] == before.raw["wikipedia"]
    assert after.birthplace == "某地" and after.field_sources["birthplace"] == "wikipedia"
    [record] = await repo.list_actor_identity_records(keep_id)
    assert record.detail == {"cast_name": GONE}
    assert await repo.mixed_actor_pages(keep_id) == []


@pytest.mark.asyncio
async def test_withdrawing_a_program_decline_is_logged_and_undoable(repo: Repository) -> None:
    async with repo._write_session() as session:
        row = FacetDedupReview(
            kind=FacetKind.ACTOR,
            names=[KEEP, GONE],
            reason="程序记的",
            source=FacetDedupSource.KEY,
            status=FacetDedupStatus.REJECTED,
        )
        session.add(row)
        await session.commit()
        await session.refresh(row)
    assert row.id is not None
    assert await repo.withdraw_program_decline(row.id, "撤回")
    [log], _ = await repo.list_rejudge_log(row_id=row.id)
    assert log.id is not None
    await repo.undo_rejudge_columns(log.id)
    async with repo._session() as session:
        restored = await session.get(FacetDedupReview, row.id)
    assert restored is not None
    assert restored.status is FacetDedupStatus.REJECTED and restored.reason == "程序记的"
    assert not await repo.withdraw_program_decline(row.id, "撤回")  # 撤销过的不再改
