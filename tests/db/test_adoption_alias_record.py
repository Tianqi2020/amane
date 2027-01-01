"""(fork) 确认「是同一人」之后并进的别名按演员查确认记录 (``review_record.open_adoption``), 不靠任务载荷带批次号."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from amane.db.repos.review_record import ADOPT_ACTION, ALIASES_ACTION, REVIEW_ACTOR, open_adoption
from amane.db.undo_models import UndoRecord
from amane.handlers.models import ActorScrapePayload

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _add(repo: Repository, *, action: str, entity_id: int = 7, restored: bool = False, **kw: object) -> int:
    record = UndoRecord(
        kind=str(kw.pop("kind", REVIEW_ACTOR)),
        title="t",
        action=action,
        entity=str(kw.pop("entity", "actors")),
        entity_id=entity_id,
        batch=f"b-{action}-{entity_id}",
        restored_at=datetime.now(UTC) if restored else None,
    )
    async with repo._write_session() as session:
        session.add(record)
        await session.commit()
        await session.refresh(record)
    assert record.id is not None
    return record.id


async def _open(repo: Repository, actor_id: int = 7) -> int | None:
    async with repo._session() as session:
        found = await open_adoption(session, actor_id)
    return None if found is None else found.id


async def test_latest_open_adoption_of_the_actor(repo: Repository) -> None:
    assert await _open(repo) is None
    await _add(repo, action=ADOPT_ACTION)
    newer = await _add(repo, action=ADOPT_ACTION)
    assert await _open(repo) == newer
    await _add(repo, action="update")  # 「保留现值」那种待审结论
    await _add(repo, action=ALIASES_ACTION)  # 之后并进的别名
    await _add(repo, action=ADOPT_ACTION, entity_id=8)  # 另一位
    await _add(repo, action=ADOPT_ACTION, entity="metadata")  # 编号相同的影片
    await _add(repo, action=ADOPT_ACTION, kind="review_cover")
    assert await _open(repo) == newer


async def test_restored_adoption_is_no_longer_open(repo: Repository) -> None:
    older = await _add(repo, action=ADOPT_ACTION)
    await _add(repo, action=ADOPT_ACTION, restored=True)
    assert await _open(repo) == older


def test_actor_scrape_payload_carries_no_undo_batch() -> None:
    """批次号不进任务载荷: 复用、派生、撤销后还排着的任务都不用另外传递或清理."""
    assert "undo_batch" not in ActorScrapePayload.model_fields
