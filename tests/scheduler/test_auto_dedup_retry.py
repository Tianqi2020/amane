"""(12-21 审计 P7) 查重待审因大模型请求失败而挂着: 模型可用时自动重判, 有退避与次数上限, 不碰人判过的."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.models import FacetDedupReview, FacetDedupSource, FacetDedupStatus, FacetKind, TaskType
from amane.handlers.facet_dedup import MODEL_FAILED_REASON
from amane.llm.availability import Pause, translation_gate
from amane.scheduler.auto_dedup_retry import BACKOFF_BASE_SECONDS, MAX_ATTEMPTS, AutoDedupRetry
from amane.scheduler.retry_counts import RetryCounts, RetryState

if TYPE_CHECKING:
    from amane.db.repository import Repository


async def _review(
    repo: Repository, kind: FacetKind, reason: str, status: FacetDedupStatus = FacetDedupStatus.PENDING
) -> None:
    async with repo._write_session() as session:
        session.add(
            FacetDedupReview(
                kind=kind,
                names=["甲社", "甲社 B"],
                counts={"甲社": 1, "甲社 B": 1},
                reason=reason,
                source=FacetDedupSource.RULE,
                status=status,
            )
        )
        await session.commit()


class _Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


def _retry(repo: Repository, *, configured: bool = True, clock: _Clock | None = None) -> AutoDedupRetry:
    hot = HotSettings()
    hot.nfo_import.llm_enabled = configured
    hot.nfo_import.api_key = "k" if configured else ""
    return AutoDedupRetry(repo, lambda: hot, clock or _Clock())


async def _dedup_tasks(repo: Repository) -> list:
    return await repo.find_tasks(task_types=[TaskType.FACET_DEDUP])


@pytest.mark.asyncio
async def test_queues_a_full_dedup_for_the_kind_with_model_failed_pending_rows(repo: Repository) -> None:
    await _review(repo, FacetKind.STUDIO, MODEL_FAILED_REASON)
    await _review(repo, FacetKind.TAG, "名字相近, 没有送大模型, 需要人工确认")  # 别的待审理由不碰
    await _review(repo, FacetKind.PUBLISHER, MODEL_FAILED_REASON, FacetDedupStatus.REJECTED)  # 人判过的不碰
    assert await _retry(repo).tick() == 1
    [task] = await _dedup_tasks(repo)
    assert task.payload["kind"] == "studio" and not task.payload.get("deterministic_only")


@pytest.mark.asyncio
async def test_waits_when_the_model_is_not_configured_or_the_backend_is_down(repo: Repository) -> None:
    await _review(repo, FacetKind.STUDIO, MODEL_FAILED_REASON)
    assert await _retry(repo, configured=False).tick() == 0
    hot = HotSettings()
    hot.nfo_import.llm_enabled, hot.nfo_import.api_key = True, "k"
    hot.nfo_import.base_url = hot.llm.base_url  # 查重和翻译是同一个服务
    gate = translation_gate()
    gate.supervised = True
    gate.set(Pause.SERVICE_DOWN)
    try:
        assert await AutoDedupRetry(repo, lambda: hot, _Clock()).tick() == 0
    finally:
        gate.clear()
        gate.supervised = False
    assert await _dedup_tasks(repo) == []


@pytest.mark.asyncio
async def test_backoff_and_attempt_limit(repo: Repository) -> None:
    await _review(repo, FacetKind.STUDIO, MODEL_FAILED_REASON)
    clock = _Clock()
    retry = _retry(repo, clock=clock)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        assert await retry.tick() == 1
        for task in await _dedup_tasks(repo):
            assert task.id is not None
            await repo.delete_task(task.id)
        assert await retry.tick() == 0  # 退避中
        clock.now += BACKOFF_BASE_SECONDS * 2 ** (attempt - 1) + 1
    assert await retry.tick() == 0  # 次数用完, 留给人工


@pytest.mark.asyncio
async def test_attempt_limit_survives_restart(repo: Repository, tmp_path: Path) -> None:
    """(fork) 次数存盘: 换一个进程 (同一个状态文件) 不从零开始."""
    await _review(repo, FacetKind.STUDIO, MODEL_FAILED_REASON)
    path = tmp_path / "retry_counts.json"
    hot = HotSettings()
    hot.nfo_import.llm_enabled, hot.nfo_import.api_key = True, "k"
    RetryCounts(path).set("dedup:studio", RetryState(MAX_ATTEMPTS, 0.0))
    assert await AutoDedupRetry(repo, lambda: hot, _Clock(), counts=RetryCounts(path)).tick() == 0
    assert await _dedup_tasks(repo) == []
