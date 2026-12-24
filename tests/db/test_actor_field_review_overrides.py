"""(fork) 程序结掉的来源待审: 可改为「是她」、可撤销且不再重结; 「可能混了两个人」的行不被刮削与重审清掉. 全部用合成数据."""

from __future__ import annotations

import pytest
import pytest_asyncio
from sqlmodel import col, select

from amane.db.models import Actor, ActorFieldReviewKind, ActorFieldReviewStatus
from amane.db.repos.actor_field_reviews import SPLIT_REVIEW_FIELD, ActorFieldReviewDraft
from amane.db.repository import Repository


def _draft(field: str, resolution: str | None = None) -> ActorFieldReviewDraft:
    return ActorFieldReviewDraft(
        field=field,
        kind=ActorFieldReviewKind.UNVERIFIED,
        candidates={},
        kept_value=None,
        reason="合成理由",
        resolution=resolution,
        evidence_digest="d1" if resolution else "",
    )


@pytest_asyncio.fixture
async def actor_id(repo: Repository) -> int:
    await repo.upsert_metadata(number="ZZZ-001", actors=["架空花子"])
    async with repo._session() as session:
        found = (await session.exec(select(Actor.id).where(col(Actor.name) == "架空花子"))).one()
    assert found is not None
    return found


async def _rows(repo: Repository, actor_id: int):
    return {r.field: r for r in await repo.list_actor_field_reviews(actor_id=actor_id)}


@pytest.mark.asyncio
async def test_auto_closed_source_can_be_adopted_and_stays_adopted(repo: Repository, actor_id: int) -> None:
    await repo.replace_actor_field_reviews(actor_id, [_draft("source:javdb", "auto_no_evidence")])
    row = (await _rows(repo, actor_id))["source:javdb"]
    assert row.id is not None and row.status is ActorFieldReviewStatus.RESOLVED
    adopted = await repo.adopt_actor_source(row.id)
    assert adopted is not None and adopted.resolution == "adopted"
    await repo.replace_actor_field_reviews(actor_id, [_draft("source:javdb", "auto_no_evidence")])
    assert (await _rows(repo, actor_id))["source:javdb"].resolution == "adopted"


@pytest.mark.asyncio
async def test_undone_auto_close_is_not_closed_again(repo: Repository, actor_id: int) -> None:
    drafts = [_draft("source:javdb", "auto_no_evidence")]
    await repo.replace_actor_field_reviews(actor_id, drafts)
    logs, _ = await repo.list_rejudge_log(kind="actor_field", offset=0, limit=10)
    assert len(logs) == 1 and logs[0].id is not None
    await repo.undo_rejudge_columns(logs[0].id)
    assert (await _rows(repo, actor_id))["source:javdb"].status is ActorFieldReviewStatus.PENDING
    await repo.replace_actor_field_reviews(actor_id, drafts)
    assert (await _rows(repo, actor_id))["source:javdb"].status is ActorFieldReviewStatus.PENDING


@pytest.mark.asyncio
async def test_split_row_survives_a_rescrape(repo: Repository, actor_id: int) -> None:
    await repo.replace_actor_field_reviews(actor_id, [_draft(SPLIT_REVIEW_FIELD)])
    await repo.replace_actor_field_reviews(actor_id, [])
    assert SPLIT_REVIEW_FIELD in await _rows(repo, actor_id)
