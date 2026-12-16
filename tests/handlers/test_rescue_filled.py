"""兜底站失败行: 想补的字段已被别的站补齐的标成已解决, 计数与筛选只算仍缺的; 可按 resolved_by 撤销."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.repos.rescue_failures import RescueOutcome
from amane.handlers.rescue_failures import FILLED_ELSEWHERE, resolve_filled_elsewhere, revert_filled_elsewhere

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _failed(repo: Repository, number: str, wanted: tuple[str, ...], **fields: object) -> tuple[int, int]:
    meta = await repo.upsert_metadata(number, **fields)  # type: ignore[arg-type]
    assert meta.id is not None
    await repo.record_rescue_outcomes(
        meta.id, None, [RescueOutcome("javlibrary", "failed", "fetch_timeout", wanted)], fault_threshold=99
    )
    return meta.id, len(await repo.unresolved_rescue_failures(metadata_ids=[meta.id]))


async def test_filled_rows_resolved_and_revertable(repo: Repository) -> None:
    filled, _ = await _failed(repo, "FIL-001", ("plot",), plot="有简介")
    missing, _ = await _failed(repo, "FIL-002", ("plot",))
    nowanted, _ = await _failed(repo, "FIL-003", ())
    assert len(await repo.unresolved_rescue_failures()) == 3

    assert await resolve_filled_elsewhere(repo) == 1
    left = {r.metadata_id for r in await repo.unresolved_rescue_failures()}
    assert left == {missing, nowanted}
    assert filled not in left

    assert await resolve_filled_elsewhere(repo) == 0  # 再跑不重复
    assert await revert_filled_elsewhere(repo) == 1
    assert len(await repo.unresolved_rescue_failures()) == 3
    assert FILLED_ELSEWHERE == "filled_elsewhere"


async def test_per_movie_run_touches_only_that_movie(repo: Repository) -> None:
    a, _ = await _failed(repo, "FIL-011", ("plot",), plot="x")
    b, _ = await _failed(repo, "FIL-012", ("plot",), plot="y")
    assert await resolve_filled_elsewhere(repo, [a]) == 1
    assert {r.metadata_id for r in await repo.unresolved_rescue_failures()} == {b}


async def test_task_badge_counts_only_still_missing(repo: Repository) -> None:
    from amane.db.models import TaskType

    ids = {}
    for number, plot in (("FIL-021", "有简介"), ("FIL-022", None)):
        meta = await repo.upsert_metadata(number, **({"plot": plot} if plot else {}))
        task = await repo.create_task(TaskType.SCRAPE, {"number": number})
        assert meta.id is not None and task.id is not None
        await repo.record_rescue_outcomes(
            meta.id, task.id, [RescueOutcome("javlibrary", "failed", "fetch_timeout", ("plot",))], fault_threshold=99
        )
        ids[number] = task.id
    assert await repo.rescue_failed_task_ids(list(ids.values())) == set(ids.values())
    await resolve_filled_elsewhere(repo)
    assert await repo.rescue_failed_task_ids(list(ids.values())) == {ids["FIL-022"]}
