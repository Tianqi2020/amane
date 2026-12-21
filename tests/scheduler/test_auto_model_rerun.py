"""(12-21 审计) 自动重跑里「要模型」的片: 模型可用时补一次带模型的重算 (只翻译字段、不沿用上次结果), 不可用不排, 有退避与上限."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane.config import HotSettings
from amane.db.models import TaskType
from amane.lineage import recompute as store_api
from amane.llm.availability import Pause, translation_gate
from amane.scheduler.auto_model_rerun import BACKOFF_BASE_SECONDS, MAX_ATTEMPTS, AutoModelRerun

if TYPE_CHECKING:
    from amane.db.repository import Repository


class _Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


def _rerun(repo: Repository, *, configured: bool = True, clock: _Clock | None = None) -> AutoModelRerun:
    hot = HotSettings()
    hot.nfo_import.llm_enabled = configured
    hot.nfo_import.api_key = "k" if configured else ""
    return AutoModelRerun(repo, lambda: hot, lambda: object(), clock or _Clock())  # type: ignore[arg-type, return-value]


@pytest.fixture(autouse=True)
def pending_translate(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    ids = [1, 2]

    async def fake(_store: Any, prefix: str) -> set[int]:
        assert prefix == "translate"
        return set(ids)

    monkeypatch.setattr(store_api, "needs_model_movie_ids", fake)
    return ids


async def _recomputes(repo: Repository) -> list:
    return await repo.find_tasks(task_types=[TaskType.RECOMPUTE])


@pytest.mark.asyncio
async def test_queues_a_model_recompute_for_the_translation_pending_films(repo: Repository) -> None:
    assert await _rerun(repo).tick() is not None
    [task] = await _recomputes(repo)
    payload = task.payload
    assert payload["allow_model_calls"] is True and payload["adopt_differs"] is True
    assert payload["fields"] == ["translation"] and payload["reuse_cache"] is False


@pytest.mark.asyncio
async def test_nothing_pending_or_model_unavailable_queues_nothing(
    repo: Repository, pending_translate: list[int]
) -> None:
    assert await _rerun(repo, configured=False).tick() is None
    gate = translation_gate()
    gate.supervised = True
    gate.set(Pause.MODEL_MISSING)
    try:
        assert await _rerun(repo).tick() is None
    finally:
        gate.clear()
        gate.supervised = False
    pending_translate.clear()
    assert await _rerun(repo).tick() is None
    assert await _recomputes(repo) == []


@pytest.mark.asyncio
async def test_backoff_and_attempt_limit(repo: Repository) -> None:
    clock = _Clock()
    rerun = _rerun(repo, clock=clock)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        assert await rerun.tick() is not None
        for task in await _recomputes(repo):
            assert task.id is not None
            await repo.delete_task(task.id)
        assert await rerun.tick() is None  # 退避中
        clock.now += BACKOFF_BASE_SECONDS * 2 ** (attempt - 1) + 1
    assert await rerun.tick() is None  # 次数用完
