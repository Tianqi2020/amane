"""(12-21 审计) 自动重跑里「要模型」的片: 模型可用时补一次带模型的重算 (只翻译字段、不沿用上次结果), 不可用不排, 有退避与上限."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from structlog.testing import capture_logs

from amane.config import HotSettings
from amane.db.models import TaskStatus, TaskType
from amane.enums import MetadataField
from amane.lineage import recompute as store_api
from amane.llm.availability import Pause, translation_gate
from amane.scheduler.auto_model_rerun import BACKOFF_BASE_SECONDS, MAX_ATTEMPTS, AutoModelRerun
from amane.scheduler.retry_counts import RetryCounts, RetryState

if TYPE_CHECKING:
    from amane.db.repository import Repository


class _Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


def _rerun(repo: Repository, *, configured: bool = True, clock: _Clock | None = None) -> AutoModelRerun:
    """补的是翻译: 看的是翻译模型 (``hot.llm``), 与旧 NFO 裁决用的模型 (``nfo_import``) 无关."""
    return _with(repo, _hot(configured=configured), clock)


def _hot(*, configured: bool = True, english_model: str = "") -> HotSettings:
    hot = HotSettings()
    hot.nfo_import.llm_enabled = not configured  # 故意与翻译模型相反: 判断错对象时用例会失败
    hot.nfo_import.api_key = "" if configured else "k"
    hot.llm.enabled = configured
    hot.llm.api_key = "k" if configured else ""
    hot.llm.english_model = english_model
    return hot


def _with(repo: Repository, hot: HotSettings, clock: _Clock | None = None) -> AutoModelRerun:
    return AutoModelRerun(repo, lambda: hot, lambda: object(), clock or _Clock())  # type: ignore[arg-type, return-value]


@pytest.fixture
def pending_unmask() -> list[int]:
    return []


@pytest.fixture(autouse=True)
def pending_translate(monkeypatch: pytest.MonkeyPatch, pending_unmask: list[int]) -> list[int]:
    ids = [1, 2]

    async def fake(_store: Any, prefix: str) -> set[int]:
        assert prefix in ("translate", "adjudicate:unmask")
        return set(ids if prefix == "translate" else pending_unmask)

    monkeypatch.setattr(store_api, "needs_model_movie_ids", fake)
    return ids


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("llm_enabled", "api_key", "unmask", "queued"),
    [(True, "k", True, True), (False, "k", True, False), (True, "", True, False), (True, "k", False, False)],
)
async def test_unmask_pending_films_wait_for_the_adjudication_model_only(
    repo: Repository,
    pending_translate: list[int],
    pending_unmask: list[int],
    llm_enabled: bool,
    api_key: str,
    unmask: bool,
    queued: bool,
) -> None:
    pending_translate.clear()
    pending_unmask.append(3)
    hot = _hot(configured=False)  # 翻译模型没配: 打码还原不看它
    hot.nfo_import.llm_enabled = llm_enabled
    hot.nfo_import.api_key = api_key
    hot.unmask.enabled = unmask

    assert (await _with(repo, hot).tick() is not None) is queued
    assert [t.payload["fields"] for t in await _recomputes(repo)] == ([["translation"]] if queued else [])


async def _recomputes(repo: Repository) -> list:
    return await repo.find_tasks(task_types=[TaskType.RECOMPUTE])


@pytest.mark.asyncio
async def test_queues_a_model_recompute_for_the_translation_pending_films(repo: Repository) -> None:
    assert await _rerun(repo).tick() is not None
    [task] = await _recomputes(repo)
    payload = task.payload
    assert payload["allow_model_calls"] is True and payload["adopt_differs"] is True
    assert payload["fields"] == ["translation"] and payload["reuse_cache"] is False
    assert (payload["scope"], payload["metadata_ids"]) == ("metadata_ids", [1, 2])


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


@pytest.mark.asyncio
async def test_waits_when_plot_is_not_in_the_translated_fields(repo: Repository) -> None:
    hot = _hot()
    hot.llm.translate_fields = [f for f in hot.llm.translate_fields if f is not MetadataField.PLOT]
    assert await _with(repo, hot).tick() is None


async def _films(repo: Repository, pending: list[int], plot: str) -> None:
    ids = [(await repo.upsert_metadata(number=f"AAA-00{i}", plot=plot)).id for i in (1, 2)]
    pending[:] = [i for i in ids if i is not None]


def _warnings(logs: Any) -> list:
    return [entry for entry in logs if "english_model" in entry["event"]]


@pytest.mark.asyncio
async def test_missing_english_model_is_reported_once_and_only_for_romanized_originals(
    repo: Repository, pending_translate: list[int]
) -> None:
    await _films(repo, pending_translate, "日本語のあらすじ。")
    with capture_logs() as logs:
        await _with(repo, _hot()).tick()
    assert _warnings(logs) == []  # 原文是日文: 与英译模型无关

    await _films(repo, pending_translate, "An office worker stays late and meets someone.")
    rerun = _with(repo, _hot())
    with capture_logs() as logs:
        for _ in range(3):
            await rerun.tick()
    assert [entry["romanized"] for entry in _warnings(logs)] == [2]  # 每 10 分钟查一次, 只提示一次
    with capture_logs() as logs:
        await _with(repo, _hot(english_model="m")).tick()
    assert _warnings(logs) == []


@pytest.mark.asyncio
async def test_attempt_limit_survives_restart(repo: Repository, pending_translate: list[int], tmp_path: Path) -> None:
    """(fork) 次数存盘; 出现上次没见过的片才重新计数."""
    path = tmp_path / "retry_counts.json"
    RetryCounts(path).set("model_rerun", RetryState(MAX_ATTEMPTS, 0.0, (1, 2)))

    def restarted() -> AutoModelRerun:
        return AutoModelRerun(repo, _hot, lambda: object(), _Clock(), counts=RetryCounts(path))  # type: ignore[arg-type, return-value]

    assert await restarted().tick() is None
    pending_translate.append(3)
    assert await restarted().tick() is not None
    assert RetryCounts(path).get("model_rerun").count == 1


def _both_models() -> HotSettings:
    hot = _hot()
    hot.unmask.enabled = True
    hot.nfo_import.llm_enabled = True
    hot.nfo_import.api_key = "k"
    return hot


@pytest.mark.asyncio
@pytest.mark.parametrize(("down", "expected"), [("unmask", [1, 2]), ("translate", [3])])
async def test_films_needing_the_unavailable_model_are_left_alone(
    repo: Repository, pending_unmask: list[int], down: str, expected: list[int]
) -> None:
    """翻译暂时用不了: 要译文的片整部不带; 裁决模型没配置则不挡译文."""
    pending_unmask.extend([2, 3])
    hot = _both_models()
    gate = translation_gate()
    if down == "unmask":
        hot.nfo_import.llm_enabled = False
    else:
        gate.supervised = True
        gate.set(Pause.MODEL_MISSING)
    try:
        assert await _with(repo, hot).tick() is not None
    finally:
        gate.clear()
        gate.supervised = False
    [task] = await _recomputes(repo)
    assert task.payload["metadata_ids"] == expected


@pytest.mark.asyncio
async def test_each_model_counts_its_own_attempts(repo: Repository, pending_unmask: list[int], tmp_path: Path) -> None:
    pending_unmask.append(3)
    path = tmp_path / "retry_counts.json"
    RetryCounts(path).set("model_rerun", RetryState(MAX_ATTEMPTS, 0.0, (1, 2)))
    rerun = AutoModelRerun(repo, _both_models, lambda: object(), _Clock(), counts=RetryCounts(path))  # type: ignore[arg-type, return-value]

    assert await rerun.tick() is not None

    [task] = await _recomputes(repo)
    assert task.payload["metadata_ids"] == [3]
    assert RetryCounts(path).get("model_rerun").count == MAX_ATTEMPTS
    assert RetryCounts(path).get("model_rerun_unmask").count == 1


@pytest.mark.asyncio
async def test_unmask_attempts_restart_when_the_adjudication_models_change(
    repo: Repository, pending_translate: list[int], pending_unmask: list[int], tmp_path: Path
) -> None:
    """(fork, Q539) 次数用尽后换了裁决型号或备用设置 (含装上带备用的新版) 再补一次."""
    pending_translate.clear()
    pending_unmask.append(7)
    path = tmp_path / "retry_counts.json"
    hot = _both_models()

    def restarted() -> AutoModelRerun:
        return AutoModelRerun(repo, lambda: hot, lambda: object(), _Clock(), counts=RetryCounts(path))  # type: ignore[arg-type, return-value]

    RetryCounts(path).set("model_rerun_unmask", RetryState(MAX_ATTEMPTS, 0.0, (7,)))  # 旧版存的: 没记设置
    assert await restarted().tick() is not None
    state = RetryCounts(path).get("model_rerun_unmask")
    assert state.count == 1 and "claude-sonnet-5-5" in state.settings

    RetryCounts(path).set("model_rerun_unmask", replace(state, count=MAX_ATTEMPTS))
    for task in await repo.find_tasks(task_types=[TaskType.RECOMPUTE]):
        assert task.id is not None
        await repo.delete_task(task.id)
    assert await restarted().tick() is None
    hot.unmask.fallback_model = ""
    assert await restarted().tick() is not None


def _adopt(number: str, run_id: str) -> dict[str, object]:
    return {"number": number, "offline": True, "no_organize": True, "adopt_run_id": run_id}


async def _running_task(repo: Repository) -> int:
    task = await repo.create_task(TaskType.RECOMPUTE, {})
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == task.id and task.id is not None
    return task.id


@pytest.mark.asyncio
async def test_a_film_with_a_queued_adopt_scrape_is_not_queued_again(repo: Repository) -> None:
    """Q337: 两组重算都要采用同一部片时只排一次; 在排队的不做完, 补模型重算也不开始."""
    first = await _running_task(repo)
    (one,) = await repo.complete_task_with_followups(first, {}, [("adopt:1", TaskType.SCRAPE, _adopt("AB-1", "r1"), 0)])
    assert await _rerun(repo).tick() is None  # 上一组的采用还没做完

    second = await repo.create_task(TaskType.RECOMPUTE, {})
    claimed = await repo.claim_next_task(only_types=[TaskType.RECOMPUTE])
    assert claimed is not None and claimed.id is not None and claimed.id == second.id
    children = await repo.complete_task_with_followups(
        claimed.id,
        {},
        [
            ("adopt:1", TaskType.SCRAPE, _adopt("AB-1", "r2"), 5),
            ("adopt:2", TaskType.SCRAPE, _adopt("AB-2", "r2"), 0),
        ],
    )

    assert children[0].id == one.id and children[1].id != one.id
    scrapes = await repo.find_tasks(task_types=[TaskType.SCRAPE], statuses=[TaskStatus.QUEUED])
    assert sorted(t.payload["number"] for t in scrapes) == ["AB-1", "AB-2"]
