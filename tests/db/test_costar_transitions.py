"""(fork, Q336) 共演记录状态变化记成 ``costar_status`` 行; 新条目的依据摘要只写给还没有依据的行."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

import pytest

from amane import operator_context
from amane.config import HotSettings
from amane.db.models import CostarStatus
from amane.lineage import runtime as lineage_runtime
from amane.lineage.cast_changes import CastChange, ChangeKind, Reason, TriggerKind
from amane.reviews.rejudge.costar import CostarRejudger
from amane.reviews.rejudge.protocol import RejudgeContext

if TYPE_CHECKING:
    from amane.db.repository import Repository


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> list[CastChange]:
    seen: list[CastChange] = []

    async def capture(changes: Sequence[CastChange]) -> None:
        seen.extend(changes)

    monkeypatch.setattr(lineage_runtime, "record_cast_changes", capture)
    return seen


def _entry(name: str, status: str, reason: str | None = None, basis: str | None = None) -> dict[str, Any]:
    entry = {"name": name, "status": status, "reason": reason, "sources": ["javdb"], "groups": ["javdb"], "written": {}}
    return {**entry, "basis": basis} if basis else entry


async def _film(repo: Repository) -> int:
    meta = await repo.upsert_metadata(number="TR-1", actors=["甲"])
    assert meta.id is not None
    return meta.id


@pytest.mark.asyncio
async def test_each_path_records_one_row_with_the_operator(repo: Repository, recorded: list[CastChange]) -> None:
    metadata_id = await _film(repo)
    await repo.replace_costar_records(metadata_id, [_entry("乙", "pending", "single_source")])
    [new] = recorded
    assert (new.change, new.person, new.reason) == (ChangeKind.COSTAR_STATUS, "乙", Reason.COSTAR_RECOMPUTED)
    assert new.costar is not None and (new.costar.status_before, new.costar.status_after) == (None, "pending")
    assert new.before_list == ("甲",) and new.after_list == ("甲",)
    assert "站点组：javdb" in new.reason_text  # (Q462) 整组替换的路径
    assert new.triggered_by is not None and new.anchor.startswith("costar:>pending@")
    recorded.clear()

    [row] = await repo.list_costar_records(metadata_id)
    assert row.id is not None
    for act, operator, after in (
        (lambda: repo.set_costar_decision(row.id or 0, CostarStatus.ADOPTED), "ui", "adopted"),
        (lambda: repo.revoke_costar(metadata_id, "乙"), "api:脚本", "revoked"),
        (lambda: repo.unrevoke_costar(row.id or 0), "ui", "withdrawn"),
    ):
        with operator_context.as_operator(operator):
            assert await act()
        [change] = recorded
        assert (change.reason, change.decided_by) == (Reason.COSTAR_DECIDED, operator)
        assert "站点组：javdb" in change.reason_text  # (Q462) 人工处置的路径
        assert change.costar is not None and change.costar.status_after == after
        assert change.triggered_by is not None
        assert (change.triggered_by.kind, change.triggered_by.operator) == (TriggerKind.COSTAR_DECISION, operator)
        recorded.clear()


@pytest.mark.asyncio
async def test_unchanged_status_records_nothing_and_task_is_the_decider(
    repo: Repository, recorded: list[CastChange]
) -> None:
    metadata_id = await _film(repo)
    entry = _entry("乙", "pending", "single_source")
    with operator_context.as_task(7):
        await repo.replace_costar_records(metadata_id, [entry])
        assert [c.decided_by for c in recorded] == ["task:7"]
        recorded.clear()
        await repo.replace_costar_records(metadata_id, [entry])
        assert recorded == []
        await repo.replace_costar_records(metadata_id, [])
    [gone] = recorded
    assert gone.costar is not None and (gone.costar.status_before, gone.costar.status_after) == ("pending", "withdrawn")


@pytest.mark.asyncio
async def test_summary_fills_only_new_or_changed_rows_without_a_basis(
    repo: Repository, recorded: list[CastChange]
) -> None:
    metadata_id = await _film(repo)
    old = _entry("旧", "pending", "single_source")
    await repo.replace_costar_records(metadata_id, [old])
    entries = [old, _entry("新", "pending", "single_source"), _entry("裁", "adopted", "profile_backed", basis="裁定")]
    summaries = {"旧": "摘要旧", "新": "摘要新", "裁": "摘要裁"}
    await repo.replace_costar_records(metadata_id, entries, summaries=summaries)
    basis = {r.name: r.basis for r in await repo.list_costar_records(metadata_id)}
    assert basis == {"旧": None, "新": "摘要新", "裁": "裁定"}
    assert [c.costar.basis for c in recorded if c.costar and c.person == "新"] == ["摘要新"]
    # 重刮状态与原因没变、条目没带依据: 原有的摘要保留
    await repo.replace_costar_records(metadata_id, entries, summaries={"新": "另一句"})
    assert {r.name: r.basis for r in await repo.list_costar_records(metadata_id)}["新"] == "摘要新"


@pytest.mark.asyncio
async def test_record_failure_does_not_block_the_decision(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(changes: Sequence[CastChange]) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(lineage_runtime, "record_cast_changes", boom)
    metadata_id = await _film(repo)
    await repo.replace_costar_records(metadata_id, [_entry("乙", "pending", "single_source")])
    assert await repo.revoke_costar(metadata_id, "乙")
    assert [r.status for r in await repo.list_costar_records(metadata_id)] == [CostarStatus.REVOKED]


@pytest.mark.asyncio
async def test_rejudge_withdraw_is_recorded(repo: Repository, recorded: list[CastChange]) -> None:
    metadata_id = await _film(repo)
    await repo.replace_costar_records(metadata_id, [_entry("甲", "pending", "official_count_matched")])
    recorded.clear()
    rejudger = CostarRejudger(repo, HotSettings())
    rows = [r.record for r in (await repo.list_costar_rows(status=CostarStatus.PENDING, offset=0, limit=10))[0]]
    [verdict] = await rejudger.judge_rows(rows)
    result = await rejudger.apply(verdict, RejudgeContext(repo=repo, hot=HotSettings(), task_id=3))
    assert result.applied
    [change] = recorded
    assert change.reason is Reason.COSTAR_RECOMPUTED
    assert change.costar is not None and (change.costar.status_before, change.costar.status_after) == (
        "pending",
        "withdrawn",
    )
    assert (change.metadata_id, change.person) == (metadata_id, "甲")
    assert "站点组：javdb" in change.reason_text
    assert change.triggered_by is not None and change.triggered_by.kind is TriggerKind.REJUDGE
