"""(fork, Q320) 撤销记录不重复写; 结案来源的身份记录不再写「请人核对」."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from sqlmodel import select

from amane.db.models import Actor, ActorAlias, ActorCorrection
from amane.db.repos import ActorCorrectionDraft

if TYPE_CHECKING:
    from amane.db.repository import Repository


@pytest.mark.asyncio(loop_scope="function")
async def test_withdrawing_the_same_alias_twice_keeps_one_record(repo: Repository) -> None:
    async with repo._write_session() as session:
        actor = Actor(name="甲乙")
        session.add(actor)
        await session.commit()
        await session.refresh(actor)
    assert actor.id is not None
    draft = ActorCorrectionDraft("alias", actor.id, "丙丁", None, "回撤", {"sites": ["javdb"]})
    for batch in ("b1", "b2"):
        async with repo._write_session() as session:
            session.add(ActorAlias(actor_id=actor.id, name="丙丁", position=0))
            await session.commit()
        result = await repo.apply_actor_corrections(batch, [draft], applied_by="t")
        assert result.targets == ["丙丁"]
        assert await repo.get_actor_aliases(actor.id) == []
    async with repo._session() as session:
        rows = (await session.exec(select(ActorCorrection))).all()
    assert [r.batch_id for r in rows] == ["b2"]


def test_closed_source_record_does_not_ask_for_a_human() -> None:
    from amane.handlers.actor_scrape import _record_reason  # 函数内导入: 别的用例在修前代码上也能跑

    closed = SimpleNamespace(
        closures={"javdb": ("auto_no_evidence", "没有证据能证明是她, 不采用. 没有作品对上, 请人核对", "d")},
        reasons={"javdb": "没有作品对上, 请人核对"},
    )
    assert _record_reason(closed, "javdb", "") == "没有证据能证明是她, 不采用. 没有作品对上"  # type: ignore[arg-type]
