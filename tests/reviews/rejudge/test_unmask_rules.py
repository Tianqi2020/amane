"""打码还原待审重审: 新规则 (紧挨字放宽、同片证据) 离线判出存量, 写库可撤销."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.aggregate.unmask import load_lexicon
from amane.db.models import UnmaskRecord
from amane.enums import MetadataField
from amane.reviews.rejudge.protocol import RejudgeKind, RejudgeOutcome

from .helpers import assert_no_forbidden_tasks, outcome_of, preview, run

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


async def _pending_record(repo: Repository, metadata_id: int, field: MetadataField, original: str) -> int:
    async with repo._write_session() as session:
        row = UnmaskRecord(
            metadata_id=metadata_id,
            field=field,
            original=original,
            restored=original,
            pending=1,
            lexicon_version=load_lexicon().version,
        )
        session.add(row)
        await session.commit()
        await session.refresh(row)
        assert row.id is not None
        return row.id


async def test_orphan_rule_relaxed_resolves_and_is_undoable(repo: Repository) -> None:
    """「次々●す」: 紧挨的 々 不算汉字, 唯一候选「犯」直接定; 标题写进库、旧记录被取代、可撤销."""
    meta = await repo.upsert_metadata("UR-1", title="次々●す")
    assert meta.id is not None
    row_id = await _pending_record(repo, meta.id, MetadataField.TITLE, "次々●す")

    p = await preview(repo, RejudgeKind.UNMASK)
    assert outcome_of(p, row_id) is RejudgeOutcome.AUTO
    result = await run(repo, RejudgeKind.UNMASK, token=p.token)
    assert result.applied == {"auto": 1}

    after = await repo.get_metadata(meta.id)
    assert after is not None and after.title == "次々犯す"
    current = await repo.list_unmask_records(meta.id)
    assert [(r.pending, r.restored) for r in current] == [(0, "次々犯す")]
    assert current[0].id != row_id
    await assert_no_forbidden_tasks(repo)

    [entry] = (await repo.list_rejudge_log(kind="unmask"))[0]
    await repo.undo_unmask_rejudge(entry.id)  # type: ignore[arg-type]
    back = await repo.get_metadata(meta.id)
    assert back is not None and back.title == "次々●す"
    current = await repo.list_unmask_records(meta.id)
    assert [r.id for r in current] == [row_id]


async def test_same_film_evidence_resolves_ambiguous(repo: Repository) -> None:
    """「●さの残る笑顔」幼 / 犯: 同片另一来源的简介里有「幼さの残る」, 按它填并记来源."""
    meta = await repo.upsert_metadata(
        "UR-2",
        title="●さの残る笑顔",
        raw={"dmm": {"plot": "彼女の幼さの残る笑顔が素敵"}},
    )
    assert meta.id is not None
    row_id = await _pending_record(repo, meta.id, MetadataField.TITLE, "●さの残る笑顔")
    p = await preview(repo, RejudgeKind.UNMASK)
    assert outcome_of(p, row_id) is RejudgeOutcome.AUTO
    await run(repo, RejudgeKind.UNMASK, token=p.token)
    after = await repo.get_metadata(meta.id)
    assert after is not None and after.title == "幼さの残る笑顔"
    [record] = await repo.list_unmask_records(meta.id)
    [span] = record.spans
    assert span["method"] == "evidence" and span["sources"] == {"dmm.plot": "幼"}


async def test_still_ambiguous_is_counted_as_needs_model(repo: Repository) -> None:
    meta = await repo.upsert_metadata("UR-3", title="●さの残る笑顔")
    assert meta.id is not None
    row_id = await _pending_record(repo, meta.id, MetadataField.TITLE, "●さの残る笑顔")
    p = await preview(repo, RejudgeKind.UNMASK)
    assert outcome_of(p, row_id) is RejudgeOutcome.NEEDS_MODEL
    result = await run(repo, RejudgeKind.UNMASK, token=p.token)
    assert result.applied == {}
    after = await repo.get_metadata(meta.id)
    assert after is not None and after.title == "●さの残る笑顔"  # 重审不调大模型, 不改库


async def test_plot_or_changed_value_needs_rescrape(repo: Repository) -> None:
    """简介入库的是译文: 离线判出了也要重刮才写; 标题已被改过也不覆盖."""
    meta = await repo.upsert_metadata("UR-4", title="别的标题", plot="译文")
    assert meta.id is not None
    plot_id = await _pending_record(repo, meta.id, MetadataField.PLOT, "次々●す")
    title_id = await _pending_record(repo, meta.id, MetadataField.TITLE, "次々●す")
    p = await preview(repo, RejudgeKind.UNMASK)
    assert outcome_of(p, plot_id) is RejudgeOutcome.NEEDS_RESCRAPE
    assert outcome_of(p, title_id) is RejudgeOutcome.NEEDS_RESCRAPE
    result = await run(repo, RejudgeKind.UNMASK, token=p.token)
    assert result.applied == {}
