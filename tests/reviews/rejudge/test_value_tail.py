"""(fork) 重审里的几处: 给出的理由要和实情一致, 读不出 / 写不进去的要留记录."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from structlog.testing import capture_logs

from amane import task_issues
from amane.config import HotSettings
from amane.db.models import (
    FacetDedupSource,
    FacetKind,
    IdentityReview,
    IdentityReviewStatus,
    UnmaskRecord,
)
from amane.db.repo_types import FacetGroupDraft
from amane.enums import MetadataField
from amane.lineage import runtime as lineage_runtime
from amane.reviews.rejudge import actor_field, image, unresolved
from amane.reviews.rejudge.facet_dedup import FacetDedupRejudger
from amane.reviews.rejudge.identity import IdentityRejudger
from amane.reviews.rejudge.protocol import RejudgeContext, RejudgeOutcome, RejudgeVerdict
from amane.reviews.rejudge.unmask import UnmaskRejudger

if TYPE_CHECKING:
    from amane.db.repository import Repository


@pytest.mark.asyncio
async def test_unreadable_snapshot_is_not_reported_as_missing(repo: Repository) -> None:
    meta = await repo.upsert_metadata("VT-001", raw={"javdb": {"runtime": "不是数字"}})
    assert meta.id is not None
    row = IdentityReview(
        media_file_id=1,
        metadata_id=meta.id,
        status=IdentityReviewStatus.PENDING,
        differences=[{"field": "title", "site": "javdb"}],
        difference_reasons=["other"],
    )
    verdict = await IdentityRejudger(repo, HotSettings())._judge_site_doubt(row)
    assert verdict is not None
    outcome, reason, detail = verdict
    assert outcome is RejudgeOutcome.NEEDS_RESCRAPE
    assert "读不出来" in reason and detail == {"unreadable_snapshots": ["javdb"]}


@pytest.mark.asyncio
async def test_unmask_keep_says_the_feature_is_off(repo: Repository) -> None:
    meta = await repo.upsert_metadata("VT-002", title="妖●な人妻")
    assert meta.id is not None
    hot = HotSettings()
    hot.unmask.enabled = False
    row = UnmaskRecord(
        id=1,
        metadata_id=meta.id,
        field=MetadataField.TITLE,
        original="妖●な人妻",
        restored="妖●な人妻",
        pending=1,
        lexicon_version="v",
    )
    verdict = await UnmaskRejudger(repo, hot)._judge_row(row)
    assert verdict.outcome is RejudgeOutcome.KEEP
    assert verdict.reason == "打码还原没开启, 这次没有重判"


@pytest.mark.asyncio
async def test_facet_merge_error_on_a_pending_row_is_reported(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    await repo.upsert_metadata("VT-004", studio="A")
    await repo.upsert_metadata("VT-005", studio="B")  # 待审行要求名字对得上现状
    row = await repo.add_pending_facet_dedup(
        FacetGroupDraft(kind=FacetKind.STUDIO, names=["A", "B"], reason="x", source=FacetDedupSource.SITE_ID)
    )
    assert row is not None and row.id is not None
    warned: list[str] = []

    async def fail(*_: object, **__: object) -> None:
        raise ValueError("名称已存在")

    monkeypatch.setattr(repo, "merge_facet_group", fail)
    monkeypatch.setattr(task_issues, "warn", lambda step, subject, reason, **_: warned.append(str(reason)))
    rejudger = FacetDedupRejudger(repo, HotSettings())
    verdict = RejudgeVerdict(
        row_id=row.id,
        outcome=RejudgeOutcome.AUTO,
        subject="s",
        reason="r",
        detail={"names": ["A", "B"], "canonical": "A"},
        snapshot=rejudger.row_snapshot(row),
    )
    result = await rejudger.apply(verdict, RejudgeContext(repo=repo, hot=HotSettings(), task_id=None, sync_nfo=False))
    assert not result.applied
    assert warned == ["名称已存在"]


@pytest.mark.asyncio
async def test_lineage_read_failure_in_cover_rejudge_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*_: object, **__: object) -> None:
        raise OSError("读不了")

    warned: list[str] = []
    monkeypatch.setattr(lineage_runtime, "get_store", lambda: SimpleNamespace(rows=fail))
    monkeypatch.setattr(task_issues, "warn", lambda step, subject, reason, **_: warned.append(subject))
    meta = SimpleNamespace(id=1, variant="", number="VT-003")
    assert await image.lift_exclusions(meta) is None  # type: ignore[arg-type]
    assert warned == ["VT-003"]


def test_unreadable_actor_snapshot_is_skipped() -> None:
    assert actor_field._parse_snapshot("site", {"name": []}) is None


@pytest.mark.parametrize("row_id", [0, -3, 10**9, 10**9 + 7])
def test_combined_row_id_out_of_range_is_rejected(row_id: int) -> None:
    with pytest.raises(ValueError, match="超出组合编码范围"):
        unresolved._encode(1, row_id)


def test_q401_unreadable_actor_snapshot_leaves_a_log() -> None:
    """Q401 (G04c-08): 快照读不出不计票时要留记录."""
    with capture_logs() as logs:
        assert actor_field._parse_snapshot("site", {"name": []}) is None
    assert [entry["log_level"] for entry in logs] == ["warning"]


@pytest.mark.asyncio
async def test_q400_identity_rejudge_names_the_unreadable_site(repo: Repository) -> None:
    """Q400 (G04c-13): 快照解析失败不报成「库里没有快照」."""
    meta = await repo.upsert_metadata("VT-013", raw={"javdb": {"runtime": "不是数字"}})
    assert meta.id is not None
    row = IdentityReview(
        media_file_id=1,
        metadata_id=meta.id,
        status=IdentityReviewStatus.PENDING,
        differences=[{"field": "title", "site": "javdb"}],
        difference_reasons=["other"],
    )
    verdict = await IdentityRejudger(repo, HotSettings())._judge_site_doubt(row)
    assert verdict is not None and "没有" not in verdict[1]
