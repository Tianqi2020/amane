"""(fork, Q592) 撤销共演「采纳」: 按缓存重算真跑一遍, 补进名单的人退出来."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.api.routes.undo import _follow_reviews
from amane.db.models import CostarStatus, TaskStatus, TaskType
from amane.handlers.models import ScrapePayload
from tests.handlers.test_offline_adopt_fixes import NUMBER, _adopt, _handler, _online, lineage

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.lineage.store import LineageStore
    from amane.media import ResourceStore

pytestmark = pytest.mark.asyncio(loop_scope="function")
__all__ = ["lineage"]
NAME = "追加共演"


async def test_undone_adoption_leaves_the_list_after_the_offline_recompute(
    repo: Repository, resource_store: ResourceStore, lineage: LineageStore
) -> None:
    async def run(payload: ScrapePayload) -> list[str]:
        result = await _handler(repo, resource_store, "p", None).handle(payload)
        assert result.success, result.error
        meta = await repo.get_metadata_by_number(NUMBER, "")
        assert meta is not None
        return list(meta.actors)

    before = await run(_online())
    meta = await repo.get_metadata_by_number(NUMBER, "")
    assert meta is not None and meta.id is not None
    entry = {"name": NAME, "status": "pending", "reason": "single_source", "sources": ["dmm"], "groups": ["dmm"]}
    await repo.replace_costar_records(meta.id, [{**entry, "written": {"dmm": NAME}}])
    [row] = await repo.list_costar_records(meta.id)
    assert row.id is not None
    await repo.set_costar_decision(row.id, CostarStatus.ADOPTED)
    assert NAME in await run(_adopt())

    [record], _ = await repo.list_undo_records(kind="review_costar")
    assert record.id is not None
    restored = await repo.restore_undo(record.id)
    assert restored is not None
    await _follow_reviews(repo, restored)
    [task] = await repo.list_tasks(statuses=[TaskStatus.QUEUED], task_types=[TaskType.SCRAPE])

    assert await run(ScrapePayload.model_validate(task.payload)) == before
