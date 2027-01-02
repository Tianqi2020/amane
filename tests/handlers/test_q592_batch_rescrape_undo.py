"""(fork, Q592 ⑤) 批量重刮改了影片字段, 能按批放回; 各站快照 (第一层) 不动."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.handlers import ScrapePayload
from amane.handlers.rule_rerun import adopt_followups
from amane.lineage import recompute as store_api
from tests.handlers.test_auto_organize import _handler
from tests.handlers.test_rule_rerun import _movie, lineage  # noqa: F401

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.lineage.store import LineageStore

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _films(repo: Repository) -> dict[str, tuple[object, ...]]:
    out: dict[str, tuple[object, ...]] = {}
    for number in ("MIDV-123",):
        meta = await repo.get_metadata_by_number(number)
        assert meta is not None
        out[number] = (meta.title, meta.studio, meta.actors, meta.field_sources)
    return out


async def test_batch_rescrape_can_be_restored_as_one_batch(repo: Repository) -> None:
    await repo.upsert_metadata(
        "MIDV-123", title="旧题名", studio="旧片商", actors=["甲子"], field_sources={"title": "dmm", "studio": "dmm"}
    )
    before = await _films(repo)

    payload = ScrapePayload.model_validate({"number": "MIDV-123", "undo_batch": "b1", "no_organize": True})
    result = await _handler(repo).handle(payload)
    assert result.success is True
    assert await _films(repo) != before
    raw = (await repo.get_metadata_by_number("MIDV-123")).raw  # pyright: ignore[reportOptionalMemberAccess]

    restored = await repo.restore_undo_batch("b1")

    assert restored is not None, "这一批没有修改记录"
    assert await _films(repo) == before
    assert (await repo.get_metadata_by_number("MIDV-123")).raw == raw  # pyright: ignore[reportOptionalMemberAccess]


async def test_rule_rerun_adoptions_share_one_batch(repo: Repository, lineage: LineageStore) -> None:
    ids = [await _movie(repo, number) for number in ("AAA-001", "AAA-002")]
    rows = [
        {
            **store_api.result_row(run_id="r1", metadata_id=i, number="X", variant="", status="differs"),
            "changed_fields": store_api._j(["tags"]),
            "detail": store_api.pack_detail({"tags": {"stored": ["a"], "candidate": ["b"]}}),
        }
        for i in ids
    ]
    await store_api.save_results(lineage, rows)

    followups, _ = await adopt_followups(repo, lineage, "r1")

    batches = {f.payload.get("undo_batch") for f in followups}
    assert len(followups) == 2 and len(batches) == 1 and None not in batches, batches
