"""定时循环与任务处理器: 到点入队 / 关闭不入队 / 关闭不跑 / 中断原因翻成任务结果."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from amane.config import HotSettings
from amane.crawlers.sites.javlibrary import JavLibraryCrawler
from amane.db.models import TaskType
from amane.db.repository import Repository
from amane.handlers.javlibrary_sync import JavlibrarySyncHandler
from amane.handlers.models import JavlibrarySyncPayload
from amane.javlibrary_sync import executor as executor_module
from amane.javlibrary_sync.auto import JavlibrarySyncAuto
from amane.javlibrary_sync.errors import StopReason

pytestmark = pytest.mark.asyncio(loop_scope="function")

T0 = datetime(2026, 12, 13, 10, 0, tzinfo=UTC)


class _Config:
    """``ConfigManager`` 的最小替身: 只提供 ``hot``."""

    def __init__(self, hot: HotSettings) -> None:
        self.hot = hot


def _hot(*, enabled: bool = True, cron: str = "0 4 * * *") -> HotSettings:
    hot = HotSettings()
    hot.javlibrary_sync.enabled = enabled
    hot.javlibrary_sync.cron = cron
    return hot


async def _tasks(repo: Repository) -> list[Any]:
    return await repo.list_tasks(task_types=[TaskType.JAVLIBRARY_SYNC], limit=10)


async def test_tick_queues_once_at_the_cron_moment_and_not_twice(repo: Repository) -> None:
    auto = JavlibrarySyncAuto(repo, _Config(_hot()))  # type: ignore[arg-type]

    assert await auto.tick(T0) is None  # 首次只算下一个时刻
    assert await auto.tick(T0 + timedelta(minutes=30)) is None
    assert await _tasks(repo) == []
    due = await auto.tick(T0 + timedelta(days=1))  # 越过了次日 04:00
    assert due is not None
    assert [t.id for t in await _tasks(repo)] == [due]
    assert await auto.tick(T0 + timedelta(days=1, minutes=1)) is None  # 已排下一个时刻, 不重复


async def test_tick_skips_when_a_task_is_already_active(repo: Repository) -> None:
    await repo.create_task_if_none_active(TaskType.JAVLIBRARY_SYNC, JavlibrarySyncPayload())
    auto = JavlibrarySyncAuto(repo, _Config(_hot()))  # type: ignore[arg-type]
    await auto.tick(T0)

    assert await auto.tick(T0 + timedelta(days=2)) is None
    assert len(await _tasks(repo)) == 1


async def test_tick_disabled_never_queues_and_cron_change_recomputes(repo: Repository) -> None:
    hot = _hot(enabled=False)
    auto = JavlibrarySyncAuto(repo, _Config(hot))  # type: ignore[arg-type]

    assert await auto.tick(T0 + timedelta(days=9)) is None
    hot.javlibrary_sync.enabled = True
    await auto.tick(T0)  # 开启后从此刻起算
    hot.javlibrary_sync.cron = "0 5 * * *"
    assert await auto.tick(T0 + timedelta(days=3)) is None  # 改了 cron: 重算, 不立刻补跑
    assert await _tasks(repo) == []


class _Factory:
    def __init__(self, crawler: object) -> None:
        self._crawler = crawler

    async def get(self, key: str) -> object:
        return self._crawler


async def test_handler_disabled_does_nothing(repo: Repository) -> None:
    handler = JavlibrarySyncHandler(repo, _hot(enabled=False), _Factory(None))  # type: ignore[arg-type]

    outcome = await handler.handle(JavlibrarySyncPayload())

    assert outcome.success and outcome.result is not None and outcome.result.skipped


async def test_handler_without_site_fails_clearly(repo: Repository) -> None:
    handler = JavlibrarySyncHandler(repo, _hot(), _Factory(None))  # type: ignore[arg-type]

    outcome = await handler.handle(JavlibrarySyncPayload())

    assert not outcome.success and outcome.error


@pytest.mark.parametrize(
    ("stop", "success"),
    [
        (None, True),
        (StopReason.BUDGET_EXHAUSTED, True),
        (StopReason.PARAMS_UNVERIFIED, True),
        (StopReason.DISABLED, True),
        (StopReason.TOO_MANY_FAILURES, False),
        (StopReason.SITE_BLOCKED, False),
        (StopReason.WRITE_UNVERIFIED, False),
        (StopReason.DELETE_SPIKE, False),
        (StopReason.LOGIN_LOST, False),
        (StopReason.WRITE_REJECTED, False),
        (StopReason.SOLVER_UNAVAILABLE, False),
        (StopReason.ACCOUNT_SUSPENDED, False),
        (StopReason.PAGE_UNRECOGNIZED, False),
    ],
)
async def test_handler_maps_stop_reason_to_task_outcome(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, stop: StopReason | None, success: bool
) -> None:
    class _Executor:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.report = executor_module.SyncReport()

        async def run(self) -> executor_module.SyncReport:
            self.report.stopped = stop
            self.report.added = 3
            return self.report

    monkeypatch.setattr("amane.handlers.javlibrary_sync.SyncExecutor", _Executor)
    handler = JavlibrarySyncHandler(repo, _hot(), _Factory(JavLibraryCrawler(object())))  # type: ignore[arg-type]

    outcome = await handler.handle(JavlibrarySyncPayload())

    assert outcome.success is success
    assert outcome.result is not None and outcome.result.added == 3
    assert outcome.result.stopped == (stop.value if stop else None)
    assert bool(outcome.error) is (not success)
    assert handler.failure_result(JavlibrarySyncPayload()) is not None
