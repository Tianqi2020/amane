"""(fork) 订阅源入队、定时任务、查重重判、中断告警、部分重试、结果判定出错时不丢东西."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, ClassVar, cast

import pytest

from amane import failures, task_outcome
from amane.app.alerts import AlertBoard
from amane.config import HotSettings
from amane.db.models import (
    FacetDedupReview,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
    RoutineType,
    Task,
    TaskStatus,
    TaskType,
)
from amane.handlers.facet_dedup import MODEL_FAILED_REASON
from amane.handlers.protocol import FollowupTask, RetryPlan, TaskHandler, TaskResult
from amane.llm.availability import Pause, translation_gate
from amane.llm.facet_dedup import NfoLlmProvider
from amane.net.errors import RequestFailure
from amane.scheduler.auto_dedup_retry import AutoDedupRetry
from amane.scheduler.cron import CronScheduler
from amane.scheduler.feeds import FeedService
from amane.scheduler.interrupted import alert_interrupted
from amane.scheduler.worker import SHUTDOWN_ERROR, AsyncWorker
from amane.task_warnings import from_result
from tests.helpers import LOAD_TOLERANT_TIMEOUT

if TYPE_CHECKING:
    from collections.abc import Iterator

    from amane.db.repository import Repository

_RSS = b"""<?xml version="1.0"?>
<rss version="2.0"><channel><title>T</title>
<item><guid>a</guid><title>MIDV-123 one</title></item>
<item><guid>b</guid><title>SSIS-456 two</title></item>
</channel></rss>"""


class _Resp:
    status_code = 200
    content = _RSS
    headers: ClassVar[dict[str, str]] = {}


class _Web:
    async def request(self, method: str, url: str, **kwargs: object) -> _Resp | RequestFailure:
        return _Resp()


@pytest.fixture
def board() -> Iterator[AlertBoard]:
    alerts = AlertBoard()
    failures.bind(alerts)
    yield alerts
    failures.bind(None)


async def _broken(*args: object, **kwargs: object) -> Any:
    raise RuntimeError("boom")


@pytest.mark.asyncio(loop_scope="function")
async def test_feed_items_are_not_kept_when_enqueue_fails(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    feed = await repo.create_feed(name="t", url="https://example.com/rss.xml")
    assert feed.id is not None
    service = FeedService(repo, cast("Any", _Web()))
    with monkeypatch.context() as broken:
        broken.setattr("amane.db.repos.feeds._insert_tasks", _broken)
        with pytest.raises(RuntimeError):
            await service.poll_one(feed.id)
    assert (await repo.list_feed_items(feed.id, state="all"))[1] == 0

    await service.poll_one(feed.id)

    scrapes = await repo.list_tasks(task_types=[TaskType.SCRAPE])
    assert sorted(t.payload["number"] for t in scrapes) == ["MIDV-123", "SSIS-456"]
    assert (await repo.list_feed_items(feed.id, state="all"))[1] == 2


async def _due_schedule(repo: Repository) -> int:
    schedule = await repo.create_schedule(
        cron="0 3 * * *",
        task_type=RoutineType.SEMANTIC_INDEX,
        payload={"type": "semantic_index"},
        next_run=datetime.now(UTC) - timedelta(minutes=1),
    )
    assert schedule.id is not None
    return schedule.id


@pytest.mark.asyncio(loop_scope="function")
async def test_schedule_does_not_run_twice_when_recording_the_run_fails(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, board: AlertBoard
) -> None:
    await _due_schedule(repo)
    real = repo.update_schedule

    async def fail_last_run(schedule_id: int, **fields: Any) -> Any:
        if "last_run" in fields:
            raise RuntimeError("database is locked")
        return await real(schedule_id, **fields)

    monkeypatch.setattr(repo, "update_schedule", fail_last_run)
    cron = CronScheduler(repo)
    await cron._tick()
    await cron._tick()

    assert len(await repo.list_tasks(task_types=[TaskType.SEMANTIC_INDEX])) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_schedule_runs_again_when_creating_the_task_failed(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, board: AlertBoard
) -> None:
    await _due_schedule(repo)
    cron = CronScheduler(repo)
    with monkeypatch.context() as broken:
        broken.setattr(repo, "create_task_in_new_group", _broken)
        await cron._tick()
    await cron._tick()

    assert len(await repo.list_tasks(task_types=[TaskType.SEMANTIC_INDEX])) == 1


def _review(reason: str, at: datetime) -> FacetDedupReview:
    return FacetDedupReview(
        kind=FacetKind.STUDIO,
        names=["甲社", "甲社 B"],
        counts={"甲社": 1, "甲社 B": 1},
        reason=reason,
        source=FacetDedupSource.RULE,
        status=FacetDedupStatus.PENDING,
        created_at=at,
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_model_failed_row_behind_many_newer_rows_is_retried(repo: Repository) -> None:
    now = datetime.now(UTC)
    async with repo._write_session() as session:
        session.add(_review(MODEL_FAILED_REASON, now - timedelta(days=1)))
        session.add_all([_review("需要人工确认", now) for _ in range(501)])
        await session.commit()
    hot = HotSettings()
    hot.nfo_import.llm_enabled, hot.nfo_import.api_key = True, "k"

    assert await AutoDedupRetry(repo, lambda: hot).tick() == 1


@pytest.mark.parametrize(
    ("provider", "base_url", "model", "pause", "waits"),
    [
        (NfoLlmProvider.CLAUDE_CLI, "http://127.0.0.1:11434", "m", Pause.SERVICE_DOWN, False),
        (NfoLlmProvider.API, "https://api.example.com/v1", "m", Pause.SERVICE_DOWN, False),
        (NfoLlmProvider.API, "http://localhost:11434/v1", "other", Pause.SERVICE_DOWN, True),
        (NfoLlmProvider.API, "http://localhost:11434/v1", "other", Pause.MODEL_MISSING, False),
        (NfoLlmProvider.API, "http://localhost:11434/v1", "m", Pause.MODEL_MISSING, True),
    ],
)
def test_dedup_retry_follows_the_translation_gate_only_on_the_same_service(
    repo: Repository, provider: NfoLlmProvider, base_url: str, model: str, pause: Pause, waits: bool
) -> None:
    hot = HotSettings()
    hot.llm.base_url, hot.llm.model = "http://127.0.0.1:11434/v1", "m"
    hot.nfo_import.provider, hot.nfo_import.base_url, hot.nfo_import.model = provider, base_url, model
    gate = translation_gate()
    gate.supervised = True
    gate.set(pause)
    try:
        assert AutoDedupRetry(repo, lambda: hot).waits_for_translation_backend() is waits
    finally:
        gate.clear()
        gate.supervised = False


@pytest.mark.asyncio(loop_scope="function")
async def test_interrupted_task_behind_many_newer_failures_is_alerted(repo: Repository, board: AlertBoard) -> None:
    now = datetime.now(UTC)

    def failed(error: str, at: datetime) -> Task:
        return Task(
            type=TaskType.SCRAPE,
            payload={},
            status=TaskStatus.FAILED,
            error=error,
            created_at=at,
            finished_at=at,
        )

    async with repo._write_session() as session:
        session.add(failed(SHUTDOWN_ERROR, now - timedelta(hours=1)))
        session.add(failed(SHUTDOWN_ERROR, now - timedelta(days=30)))  # 太早的不告警
        session.add_all([failed("没找到", now) for _ in range(1001)])
        await session.commit()

    assert await alert_interrupted(repo) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_unqueued_partial_retry_is_said_out_loud(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, board: AlertBoard
) -> None:
    await repo.create_task(TaskType.SCRAPE, {"number": "PRW-001"})
    task = await repo.claim_next_task()
    assert task is not None and task.id is not None
    worker = AsyncWorker(repo=repo, handlers={})
    result: TaskResult[Any] = TaskResult(success=True, retry=RetryPlan("连不上", {"number": "PRW-001"}, items=1))
    plan, tried = worker._partial_retry(task, result)
    assert plan is not None
    await repo.complete_task(task.id, result.as_dict() or {})
    monkeypatch.setattr(repo, "create_retry_task", _broken)

    await worker._queue_partial_retry(task, plan, tried)

    stored = await repo.get_task(task.id)
    assert stored is not None
    [warning] = from_result(stored.result)
    assert "稍后自动" not in warning.reason and "自动重试没排上" in warning.reason
    assert len(board.items()) == 1


class _OddResultHandler(TaskHandler):
    """结果字段形状和判定规则预期的不一样, 另带一个后继."""

    def __init__(self) -> None:
        super().__init__(dict, dict)

    async def handle(self, payload: dict) -> TaskResult:
        return TaskResult(
            success=True,
            result={"unreadable": "不是数字"},
            followups=[FollowupTask(key="next", task_type=TaskType.CLEANUP, payload={}, priority=0)],
        )


@pytest.mark.asyncio(loop_scope="function")
async def test_result_judging_error_keeps_the_task_and_its_followups(repo: Repository) -> None:
    created = await repo.create_task(TaskType.VIDEO_INFO_BACKFILL, {})
    assert created.id is not None
    worker = AsyncWorker(repo=repo, handlers={TaskType.VIDEO_INFO_BACKFILL: _OddResultHandler()}, poll_interval=0.05)
    worker.start()
    try:
        async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
            while await worker._done_queue.get() != created.id:
                pass
    finally:
        worker.retire()
        await worker.wait_stopped()
        await worker.shutdown_active()

    done = await repo.get_task(created.id)
    assert done is not None and done.status == TaskStatus.DONE
    assert [w.step for w in from_result(done.result)] == ["结果核对"]
    assert await repo.list_tasks(task_types=[TaskType.CLEANUP])


def test_judge_keeps_the_result_when_counting_raises() -> None:
    result: TaskResult[Any] = TaskResult(success=True, result={"unreadable": "x"})
    judged = task_outcome.judge(TaskType.VIDEO_INFO_BACKFILL, {}, result)
    assert judged.success and judged.warnings
