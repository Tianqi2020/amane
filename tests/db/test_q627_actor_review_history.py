"""(fork, Q627) 用户定过的演员待审被程序改回待审时, 原结论留痕; 输入改回时自动恢复; 撤销这次改回后不再重复改."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
from sqlmodel import col, select

from amane.db.models import Actor, ActorFieldReviewKind, ActorFieldReviewStatus
from amane.db.repos.actor_field_reviews import NAME_OVERLAP_FIELD, ActorFieldReviewDraft

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


def _draft(field: str, other: str) -> ActorFieldReviewDraft:
    return ActorFieldReviewDraft(
        field=field,
        kind=ActorFieldReviewKind.CONFLICT,
        candidates={"160": ["minnano"], other: ["javdb"]},
        kept_value=160,
        reason="合成理由",
    )


@pytest_asyncio.fixture
async def actor_id(repo: Repository) -> int:
    await repo.upsert_metadata(number="ZZZ-001", actors=["架空花子"])
    async with repo._session() as session:
        found = (await session.exec(select(Actor.id).where(col(Actor.name) == "架空花子"))).one()
    assert found is not None
    return found


def _writer(repo: Repository, actor_id: int, field: str):
    async def apply(other: str) -> None:
        if field == NAME_OVERLAP_FIELD:
            await repo.save_actor_name_overlap_review(actor_id, _draft(field, other))
        else:
            await repo.replace_actor_field_reviews(actor_id, [_draft(field, other)])

    return apply


async def _row(repo: Repository, actor_id: int):
    (row,) = await repo.list_actor_field_reviews(actor_id=actor_id)
    return row


async def _logs(repo: Repository):
    logs, _ = await repo.list_rejudge_log(kind="actor_field", offset=0, limit=10)
    return logs


@pytest.mark.parametrize("field", ["height", NAME_OVERLAP_FIELD])
async def test_q627_reopened_user_decision_is_kept_in_history(repo: Repository, actor_id: int, field: str) -> None:
    apply = _writer(repo, actor_id, field)
    await apply("170")
    row = await _row(repo, actor_id)
    assert row.id is not None
    await repo.resolve_actor_field_review(row.id)

    await apply("175")

    assert (await _row(repo, actor_id)).status is ActorFieldReviewStatus.PENDING
    [log] = await _logs(repo)
    assert log.before["resolution"] == "kept" and log.before["status"] == ActorFieldReviewStatus.RESOLVED.value


@pytest.mark.parametrize("field", ["height", NAME_OVERLAP_FIELD])
async def test_q627_inputs_changing_back_restores_the_user_decision(
    repo: Repository, actor_id: int, field: str
) -> None:
    apply = _writer(repo, actor_id, field)
    await apply("170")
    row = await _row(repo, actor_id)
    assert row.id is not None
    decided = await repo.resolve_actor_field_review(row.id)
    assert decided is not None
    await apply("175")

    await apply("170")

    back = await _row(repo, actor_id)
    assert (back.status, back.resolution) == (ActorFieldReviewStatus.RESOLVED, "kept")
    assert back.resolved_at == decided.resolved_at
    assert all(log.undone_at is not None for log in await _logs(repo))  # 页面上不再挂「恢复待审」


async def test_q627_undoing_the_reopen_keeps_the_old_decision_across_rescrapes(repo: Repository, actor_id: int) -> None:
    apply = _writer(repo, actor_id, "height")
    await apply("170")
    row = await _row(repo, actor_id)
    assert row.id is not None
    await repo.resolve_actor_field_review(row.id)
    await apply("175")
    logs = await _logs(repo)
    assert logs and logs[0].id is not None
    await repo.undo_rejudge_columns(logs[0].id)

    await apply("175")

    back = await _row(repo, actor_id)
    assert (back.status, back.resolution) == (ActorFieldReviewStatus.RESOLVED, "kept")
