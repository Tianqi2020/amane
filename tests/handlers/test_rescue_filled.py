"""兜底站失败行: 想补的字段已被别的站补齐的标成已解决, 计数与筛选只算仍缺的; 可按 resolved_by 撤销."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from structlog.testing import capture_logs

from amane.config import HotSettings, ScrapingConfig
from amane.db.repos.rescue_failures import RescueOutcome
from amane.handlers.rescue_failures import FILLED_ELSEWHERE, resolve_filled_elsewhere, revert_filled_elsewhere

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

HOT = HotSettings()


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

    assert await resolve_filled_elsewhere(repo, HOT) == 1
    left = {r.metadata_id for r in await repo.unresolved_rescue_failures()}
    assert left == {missing, nowanted}
    assert filled not in left

    assert await resolve_filled_elsewhere(repo, HOT) == 0  # 再跑不重复
    with capture_logs() as logs:
        assert await revert_filled_elsewhere(repo) == 1
    [reopened] = [r for r in logs if r["event"] == "rescue failures reopened"]
    assert reopened["count"] == 1 and len(reopened["ids"]) == 1
    assert len(await repo.unresolved_rescue_failures()) == 3
    assert FILLED_ELSEWHERE == "filled_elsewhere"


async def test_per_movie_run_touches_only_that_movie(repo: Repository) -> None:
    a, _ = await _failed(repo, "FIL-011", ("plot",), plot="x")
    b, _ = await _failed(repo, "FIL-012", ("plot",), plot="y")
    assert await resolve_filled_elsewhere(repo, HOT, [a]) == 1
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
    await resolve_filled_elsewhere(repo, HOT)
    assert await repo.rescue_failed_task_ids(list(ids.values())) == {ids["FIL-022"]}


async def test_costar_only_rows_are_skipped_and_the_switch_turns_it_off(repo: Repository) -> None:
    meta = await repo.upsert_metadata("FIL-031", plot="有简介")
    other = await repo.upsert_metadata("FIL-032", plot="有简介")
    assert meta.id is not None and other.id is not None
    await repo.record_rescue_outcomes(
        meta.id,
        None,
        [RescueOutcome("javlibrary", "failed", "fetch_timeout", ("plot",), costar_only=True)],
        fault_threshold=99,
    )
    await repo.record_rescue_outcomes(
        other.id, None, [RescueOutcome("javlibrary", "failed", "fetch_timeout", ("plot",))], fault_threshold=99
    )
    off = HotSettings(scraping=ScrapingConfig(rescue_resolve_filled=False))
    assert await resolve_filled_elsewhere(repo, off) == 0  # 开关关: 不动
    assert await resolve_filled_elsewhere(repo, HOT) == 1  # 共演缺口行不动, 只结案另一行
    assert {r.metadata_id for r in await repo.unresolved_rescue_failures()} == {meta.id}
