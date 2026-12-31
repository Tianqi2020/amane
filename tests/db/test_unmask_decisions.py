"""unmask_decisions 只追加: 相同判定不重写, 改判时旧行补 superseded_at / superseded_by, 撤销只标取代; 当前判定的分组."""

from typing import TYPE_CHECKING

import pytest
from sqlmodel import select

from amane.aggregate.unmask import SpanDecision, original_sha256
from amane.db.models import UnmaskDecision
from amane.db.repos import UnmaskDecisionInput, decisions_by_field
from amane.db.repos.unmask import REVOKED, record_code_version, source_payload_sha256
from amane.enums import MetadataField, UnmaskDecisionAction

if TYPE_CHECKING:
    from amane.db.repository import Repository

A = UnmaskDecisionAction
SHA = original_sha256("女子●生とJ●")


async def _meta(repo: Repository) -> int:
    meta = await repo.upsert_metadata("MIDV-123", title="女子●生とJ●")
    assert meta.id is not None
    return meta.id


def _fill(fill: str | None, action: A | None = A.FILL, note: str | None = None) -> UnmaskDecisionInput:
    return UnmaskDecisionInput(
        field=MetadataField.TITLE,
        original_sha256=SHA,
        start=6,
        masked="●",
        action=action,
        fill=fill,
        source="dmm",
        source_payload_sha256="p" * 64,
        note=note,
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_decision_written_once_and_kept_when_same(repo: Repository) -> None:
    meta_id = await _meta(repo)
    written, revoked = await repo.record_unmask_decisions(meta_id, [_fill("K")])
    again, _ = await repo.record_unmask_decisions(meta_id, [_fill("K")])

    assert (len(written), revoked, again) == (1, 0, [])
    [row] = await repo.list_unmask_decisions(meta_id)
    assert (row.action, row.fill, row.decided_by, row.source, row.code_version) == (
        A.FILL,
        "K",
        "unknown",
        "dmm",
        record_code_version(),
    )
    assert row.superseded_at is None and row.superseded_by is None


@pytest.mark.asyncio(loop_scope="function")
async def test_changed_decision_supersedes_with_pointer(repo: Repository) -> None:
    meta_id = await _meta(repo)
    [first], _ = await repo.record_unmask_decisions(meta_id, [_fill("K")])
    [second], _ = await repo.record_unmask_decisions(meta_id, [_fill(None, A.KEEP_MASKED, note="定不下")])

    [current] = await repo.list_unmask_decisions(meta_id)
    assert current.id == second.id
    assert (current.action, current.fill, current.note) == (A.KEEP_MASKED, None, "定不下")
    async with repo._session() as session:  # 测试直接看已取代的行
        old = await session.get(UnmaskDecision, first.id)
    assert old is not None and old.superseded_at is not None and old.superseded_by == second.id


@pytest.mark.asyncio(loop_scope="function")
async def test_revoke_only_supersedes(repo: Repository) -> None:
    meta_id = await _meta(repo)
    await repo.record_unmask_decisions(meta_id, [_fill("K")])
    written, revoked = await repo.record_unmask_decisions(meta_id, [_fill(None, None)])
    nothing, revoked_again = await repo.record_unmask_decisions(meta_id, [_fill(None, None)])

    assert (written, revoked, nothing, revoked_again) == ([], 1, [], 0)
    assert await repo.list_unmask_decisions(meta_id) == []
    async with repo._session() as session:
        [old] = (await session.exec(select(UnmaskDecision))).all()
    assert old.superseded_at is not None and old.superseded_by == REVOKED == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_fill_dropped_unless_action_is_fill(repo: Repository) -> None:
    meta_id = await _meta(repo)
    [row], _ = await repo.record_unmask_decisions(meta_id, [_fill("K", A.KEEP_MASKED)])
    assert row.fill is None


@pytest.mark.asyncio(loop_scope="function")
async def test_decisions_by_field_splits_text_and_tags(repo: Repository) -> None:
    meta_id = await _meta(repo)
    tag = UnmaskDecisionInput(
        field=MetadataField.TAGS, original_sha256="", start=-1, masked="ne", action=A.SKIP_CATEGORY
    )
    await repo.record_unmask_decisions(meta_id, [_fill("K"), tag])

    text, tags = decisions_by_field(await repo.list_unmask_decisions(meta_id))
    assert text == {(MetadataField.TITLE, SHA): {(6, "●"): SpanDecision(A.FILL, "K")}}
    assert tags == {"ne": SpanDecision(A.SKIP_CATEGORY)}


def test_source_payload_sha256_ignores_marks_and_key_order() -> None:
    plain = source_payload_sha256({"title": "痴漢電車", "tags": ["a"]})
    assert plain == source_payload_sha256({"tags": ["a"], "title": "痴漢電車", "_stale": {"x": 1}})
    assert plain != source_payload_sha256({"title": "痴●電車", "tags": ["a"]})
    assert len(plain) == 64


def test_source_payload_sha256_matches_raw_archive_without_marks() -> None:
    """与第一层归档同一口径: 快照没带标记时等于归档行的 payload_sha256."""
    from amane.db.raw_archive import payload_sha256

    snapshot = {"title": "痴漢電車", "tags": ["a"]}
    assert source_payload_sha256(snapshot) == payload_sha256(snapshot)
