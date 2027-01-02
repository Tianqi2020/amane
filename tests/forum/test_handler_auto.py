"""FORUM_SEARCH 处理器与定时循环: 开关、中断原因翻成任务结果、登录状态与告警、每天北京时间 0:10 入队."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
import structlog

from amane.config import ForumConfig, HotSettings
from amane.db.models import TaskType
from amane.db.repos import TrackingRow
from amane.downloads.service import DownloadService
from amane.enums import ForumWindowMode
from amane.forum.auto import ForumAuto, next_run_at
from amane.forum.errors import StopReason
from amane.forum.hub import ForumHub
from amane.forum.offscreen import launch_blocker
from amane.forum.plan import BEIJING, ORIGIN_MANUAL
from amane.forum.state import LoginStatus
from amane.handlers.forum_search import ForumSearchHandler
from amane.handlers.models import ForumSearchPayload
from tests.forum.test_executor import BOARD, LENIENT, FakeGateway, Post

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository


class _Config:
    def __init__(self, hot: HotSettings) -> None:
        self.hot = hot


def _hot(*, enabled: bool = True) -> HotSettings:
    hot = HotSettings()
    hot.forum = ForumConfig(enabled=enabled, **LENIENT)
    return hot


def _handler(
    repo: Repository, tmp_path: Path, gateway: FakeGateway, *, enabled: bool = True
) -> tuple[ForumSearchHandler, ForumHub]:
    hub = ForumHub(tmp_path)
    hot = _hot(enabled=enabled)
    handler = ForumSearchHandler(
        repo,
        hot,
        hub,
        data_dir=tmp_path,
        gateway_factory=lambda _cfg: gateway,
        reconcile=DownloadService(repo, lambda: hot.forum).reconcile,
    )
    return handler, hub


async def _add(repo: Repository, number: str) -> None:
    now = datetime.now(UTC)
    await repo.forum_tracking_save(
        [TrackingRow(number, ORIGIN_MANUAL, None, now, now - timedelta(minutes=1), stop_after=now + timedelta(days=9))]
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_disabled_never_touches_the_site(repo: Repository, tmp_path: Path) -> None:
    gateway = FakeGateway()
    handler, _ = _handler(repo, tmp_path, gateway, enabled=False)
    await _add(repo, "AAA-001")
    res = await handler.handle(ForumSearchPayload())
    assert res.success and res.result is not None and res.result.skipped
    assert gateway.searches == [] and not gateway.closed


@pytest.mark.asyncio(loop_scope="function")
async def test_successful_run_reports_result_and_marks_working(repo: Repository, tmp_path: Path) -> None:
    gateway = FakeGateway({"SSIS-961": [("r1", Post("SSIS-961"))]})
    handler, hub = _handler(repo, tmp_path, gateway)
    await _add(repo, "SSIS-961")
    res = await handler.handle(ForumSearchPayload())
    assert res.success and res.result is not None
    assert (res.result.searched, res.result.downloaded, res.result.links) == (1, 1, 1)
    assert res.result.found_numbers == ["SSIS-961"] and res.result.boards[0].board_id == BOARD
    assert gateway.closed and hub.state.get().status is LoginStatus.LOGGED_IN


@pytest.mark.parametrize(
    ("reason", "status"),
    [(StopReason.LOGIN_REQUIRED, LoginStatus.LOGGED_OUT), (StopReason.CHALLENGE_REQUIRED, LoginStatus.NEEDS_VERIFY)],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_login_or_challenge_stop_fails_task_and_records_state(
    repo: Repository, tmp_path: Path, reason: StopReason, status: LoginStatus
) -> None:
    gateway = FakeGateway(stop_on_search=reason)
    handler, hub = _handler(repo, tmp_path, gateway)
    await _add(repo, "AAA-001")
    res = await handler.handle(ForumSearchPayload())
    assert not res.success and res.result is not None and res.result.stopped == reason.value
    assert res.error and "论坛" in res.error
    assert hub.state.get().status is status and gateway.closed


@pytest.mark.asyncio(loop_scope="function")
async def test_browser_busy_is_a_skip_not_a_failure(repo: Repository, tmp_path: Path) -> None:
    gateway = FakeGateway(stop_on_search=StopReason.BROWSER_BUSY)
    handler, _ = _handler(repo, tmp_path, gateway)
    await _add(repo, "AAA-001")
    res = await handler.handle(ForumSearchPayload())
    assert res.success and res.result is not None and res.result.skipped


@pytest.mark.asyncio(loop_scope="function")
async def test_payload_numbers_search_exactly_those(repo: Repository, tmp_path: Path) -> None:
    gateway = FakeGateway({"SSIS-961": [("r1", Post("SSIS-961"))]})
    handler, _ = _handler(repo, tmp_path, gateway)
    res = await handler.handle(ForumSearchPayload(numbers=["ssis-961"]))
    assert res.success and gateway.searches == ["SSIS-961"]


@pytest.mark.asyncio(loop_scope="function")
async def test_failure_result_keeps_partial_progress(repo: Repository, tmp_path: Path) -> None:
    handler, _ = _handler(repo, tmp_path, FakeGateway())
    assert handler.failure_result(ForumSearchPayload()) is None
    await handler.handle(ForumSearchPayload())
    assert handler.failure_result(ForumSearchPayload()) is not None


def test_default_cron_is_beijing_0010() -> None:
    cron = ForumConfig().cron
    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)  # 北京 20:00
    nxt = next_run_at(cron, now)
    assert nxt.astimezone(BEIJING) == datetime(2026, 12, 17, 0, 10, tzinfo=BEIJING)
    early = datetime(2026, 12, 15, 16, 5, tzinfo=UTC)  # 北京 00:05
    assert next_run_at(cron, early).astimezone(BEIJING) == datetime(2026, 12, 16, 0, 10, tzinfo=BEIJING)
    assert next_run_at(cron, next_run_at(cron, early)).astimezone(BEIJING) == datetime(
        2026, 12, 17, 0, 10, tzinfo=BEIJING
    )


def test_cron_setting_is_validated() -> None:
    with pytest.raises(ValueError, match="cron"):
        ForumConfig(cron="not a cron")
    assert ForumConfig(cron=" 30 3 * * * ").cron == "30 3 * * *"


async def _tasks(repo: Repository) -> list[Any]:
    return await repo.list_tasks(task_types=[TaskType.FORUM_SEARCH], limit=10)


@pytest.mark.asyncio(loop_scope="function")
async def test_auto_queues_once_at_the_moment_and_not_twice(repo: Repository) -> None:
    auto = ForumAuto(repo, _Config(_hot()))  # type: ignore[arg-type]
    t0 = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    assert await auto.tick(t0) is None
    assert await auto.tick(t0 + timedelta(hours=1)) is None
    due = await auto.tick(t0 + timedelta(hours=12))
    assert due is not None and [t.id for t in await _tasks(repo)] == [due]
    assert await auto.tick(t0 + timedelta(hours=12, minutes=1)) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_auto_disabled_never_queues_and_skips_active(repo: Repository) -> None:
    t0 = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    off = ForumAuto(repo, _Config(_hot(enabled=False)))  # type: ignore[arg-type]
    await off.tick(t0)
    assert await off.tick(t0 + timedelta(days=2)) is None and await _tasks(repo) == []
    await repo.create_task_if_none_active(TaskType.FORUM_SEARCH, ForumSearchPayload())
    on = ForumAuto(repo, _Config(_hot()))  # type: ignore[arg-type]
    await on.tick(t0)
    assert await on.tick(t0 + timedelta(days=2)) is None
    assert len(await _tasks(repo)) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_auto_follows_the_cron_setting_in_utc(repo: Repository) -> None:
    hot = _hot()
    hot.forum = ForumConfig(enabled=True, cron="0 3 * * *")
    auto = ForumAuto(repo, _Config(hot))  # type: ignore[arg-type]
    t0 = datetime(2026, 12, 16, 1, 0, tzinfo=UTC)
    assert await auto.tick(t0) is None
    assert await auto.tick(t0 + timedelta(hours=1)) is None  # UTC 02:00, 还没到 03:00
    queued = await auto.tick(t0 + timedelta(hours=2, minutes=1))
    assert queued is not None
    # 改了 cron 马上按新值重算, 不在旧的触发点入队
    hot.forum = ForumConfig(enabled=True, cron="0 20 * * *")
    assert await auto.tick(t0 + timedelta(hours=3)) is None
    assert await auto.tick(t0 + timedelta(days=1, hours=2)) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_browser_busy_result_shows_skipped_and_stopped_reason(repo: Repository, tmp_path: Path) -> None:
    handler, _ = _handler(repo, tmp_path, FakeGateway(stop_on_search=StopReason.BROWSER_BUSY))
    await _add(repo, "AAA-001")
    res = await handler.handle(ForumSearchPayload())
    assert res.result is not None and res.result.stopped == "browser_busy" and res.result.skipped


@pytest.mark.asyncio(loop_scope="function")
async def test_zero_daily_limit_skips_without_any_request(repo: Repository, tmp_path: Path) -> None:
    gateway = FakeGateway({"AAA-001": [("r1", Post("AAA-001"))]})
    hot = HotSettings()
    hot.forum = ForumConfig(enabled=True, **LENIENT, daily_limit_per_board=0)
    hub = ForumHub(tmp_path)
    handler = ForumSearchHandler(
        repo,
        hot,
        hub,
        data_dir=tmp_path,
        gateway_factory=lambda _cfg: gateway,
        reconcile=DownloadService(repo, lambda: hot.forum).reconcile,
    )
    await _add(repo, "AAA-001")
    res = await handler.handle(ForumSearchPayload())
    assert res.success and res.result is not None and res.result.skipped
    assert gateway.searches == [] and gateway.downloads == []
    row = await repo.forum_tracking_get("AAA-001")
    assert row is not None and row.last_searched_at is None  # 追踪项原样保留, 不会每天重搜 90 天


@pytest.mark.asyncio(loop_scope="function")
async def test_user_active_is_a_postponement_not_a_failure_and_schedules_a_retry(
    repo: Repository, tmp_path: Path
) -> None:
    handler, hub = _handler(repo, tmp_path, FakeGateway(stop_on_search=StopReason.USER_ACTIVE))
    await _add(repo, "AAA-001")
    before = datetime.now(UTC)
    res = await handler.handle(ForumSearchPayload())
    assert res.success and res.error is None and res.result is not None
    assert res.result.stopped == "user_active" and res.result.skipped and "推迟" in res.result.skipped
    assert hub.retry_at is not None and timedelta(minutes=14) < hub.retry_at - before <= timedelta(minutes=16)
    assert hub.state.get().status is not LoginStatus.NEEDS_VERIFY  # 不当成人机验证没过
    row = await repo.forum_tracking_get("AAA-001")
    assert row is not None and row.last_searched_at is None  # 没搜过, 追踪项原样


@pytest.mark.asyncio(loop_scope="function")
async def test_a_normal_run_clears_a_pending_retry(repo: Repository, tmp_path: Path) -> None:
    handler, hub = _handler(repo, tmp_path, FakeGateway())
    hub.defer_retry()
    await handler.handle(ForumSearchPayload())
    assert hub.retry_at is None


@pytest.mark.asyncio(loop_scope="function")
async def test_auto_retries_a_postponed_run_after_fifteen_minutes_until_next_cron(
    repo: Repository, tmp_path: Path
) -> None:
    hub = ForumHub(tmp_path)
    auto = ForumAuto(repo, _Config(_hot()), hub, lambda _cfg: None)  # type: ignore[arg-type]
    t0 = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)  # 下一次定时是 16:10 UTC
    assert await auto.tick(t0) is None
    assert await auto.tick(t0 + timedelta(minutes=30)) is None  # 没有推迟记录: 不入队
    hub.defer_retry(t0 + timedelta(minutes=30))  # 12:30 推迟, 12:45 重试
    assert await auto.tick(t0 + timedelta(minutes=44)) is None
    retried = await auto.tick(t0 + timedelta(minutes=46))
    assert retried is not None and hub.retry_at is None and [t.id for t in await _tasks(repo)] == [retried]
    assert await auto.tick(t0 + timedelta(minutes=47)) is None  # 重试只入队一次


@pytest.mark.asyncio(loop_scope="function")
async def test_pending_retry_is_replaced_by_the_next_scheduled_run(repo: Repository, tmp_path: Path) -> None:
    hub = ForumHub(tmp_path)
    auto = ForumAuto(repo, _Config(_hot()), hub, lambda _cfg: None)  # type: ignore[arg-type]
    t0 = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    await auto.tick(t0)
    hub.defer_retry(datetime(2026, 12, 16, 16, 5, tzinfo=UTC))  # 16:20 才重试, 但 16:10 的定时先到
    scheduled = await auto.tick(datetime(2026, 12, 16, 16, 11, tzinfo=UTC))
    assert scheduled is not None and hub.retry_at is None  # 定时入队, 重试作废
    off = ForumAuto(repo, _Config(_hot(enabled=False)), hub, lambda _cfg: None)  # type: ignore[arg-type]
    hub.defer_retry()
    await off.tick(t0)
    assert hub.retry_at is None  # 总开关关了也作废


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_is_pushed_back_not_queued_while_still_unsuitable(repo: Repository, tmp_path: Path) -> None:
    hub = ForumHub(tmp_path)
    verdict: dict[str, StopReason | None] = {"reason": StopReason.USER_ACTIVE}
    auto = ForumAuto(repo, _Config(_hot()), hub, lambda _cfg: verdict["reason"])  # type: ignore[arg-type]
    t0 = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    await auto.tick(t0)
    hub.defer_retry(t0)  # 12:15 重试
    assert await auto.tick(t0 + timedelta(minutes=16)) is None  # 到点了但用户还在用电脑: 不建任务
    assert await _tasks(repo) == []
    assert hub.retry_at == t0 + timedelta(minutes=31)  # 往后推 15 分钟
    verdict["reason"] = None
    queued = await auto.tick(t0 + timedelta(minutes=32))
    assert queued is not None and hub.retry_at is None


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_time_is_kept_when_enqueue_is_refused(repo: Repository, tmp_path: Path) -> None:
    hub = ForumHub(tmp_path)
    auto = ForumAuto(repo, _Config(_hot()), hub, lambda _cfg: None)  # type: ignore[arg-type]
    t0 = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    await auto.tick(t0)
    await repo.create_task_if_none_active(TaskType.FORUM_SEARCH, ForumSearchPayload())  # 已有论坛任务在排队
    hub.defer_retry(t0)
    assert await auto.tick(t0 + timedelta(minutes=16)) is None
    assert hub.retry_at is not None  # 没入队成功: 重试时刻保留


@pytest.mark.asyncio(loop_scope="function")
async def test_screen_locked_is_postponed_like_user_active(repo: Repository, tmp_path: Path) -> None:
    handler, hub = _handler(repo, tmp_path, FakeGateway(stop_on_search=StopReason.SCREEN_LOCKED))
    await _add(repo, "AAA-001")
    res = await handler.handle(ForumSearchPayload())
    assert res.success and res.result is not None and res.result.stopped == "screen_locked"
    assert res.result.skipped and "锁定" in res.result.skipped and hub.retry_at is not None


def test_continuous_deferral_beyond_24_hours_logs_one_warning(tmp_path: Path) -> None:
    from structlog.testing import capture_logs

    hub = ForumHub(tmp_path)
    t0 = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    with capture_logs() as logs:
        hub.defer_retry(t0)
        hub.defer_retry(t0 + timedelta(hours=23, minutes=45))
        assert not [e for e in logs if e["log_level"] == "warning"]
        hub.defer_retry(t0 + timedelta(hours=24))
        hub.defer_retry(t0 + timedelta(hours=24, minutes=15))
    assert len([e for e in logs if e["log_level"] == "warning"]) == 1  # 只记一次
    hub.clear_deferral()
    assert hub.retry_at is None and hub.deferred_since is None
    with capture_logs() as logs:
        hub.defer_retry(t0 + timedelta(days=3))  # 中间有过一次没被推迟的运行: 重新计时
        hub.defer_retry(t0 + timedelta(days=3, hours=1))
    assert not [e for e in logs if e["log_level"] == "warning"]


@pytest.mark.asyncio(loop_scope="function")
async def test_cron_does_not_reset_the_continuous_deferral_clock(repo: Repository, tmp_path: Path) -> None:
    """定时到点 / 重试入队只作废重试时刻, 不清连续推迟的计时: 每天被推迟的会话 24 小时后照样记 warning."""
    from structlog.testing import capture_logs

    hub = ForumHub(tmp_path)
    auto = ForumAuto(repo, _Config(_hot()), hub, lambda _cfg: None)  # type: ignore[arg-type]
    t0 = datetime(2026, 12, 16, 16, 15, tzinfo=UTC)
    assert await auto.tick(t0 - timedelta(hours=1)) is None  # 记下一次定时 16:10
    with capture_logs() as logs:
        hub.defer_retry(t0)
        assert await auto.tick(t0 + timedelta(hours=23, minutes=56)) is not None  # 次日 16:11 定时入队
        assert hub.retry_at is None and hub.deferred_since == t0
        hub.defer_retry(t0 + timedelta(hours=24))  # 那次任务又被推迟
    assert len([e for e in logs if e["log_level"] == "warning"]) == 1


def _events(logs: Sequence[Mapping[str, Any]], text: str) -> list[Mapping[str, Any]]:
    return [entry for entry in logs if text in str(entry["event"])]


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_time_survives_a_restart(tmp_path: Path) -> None:
    """推迟后的重试时刻与连续推迟的起点落在 forum-state.json, 重启 (新建 hub) 后读回; 已过期的照常交给下一次 tick."""
    t0 = datetime(2026, 12, 17, 18, 49, tzinfo=UTC)
    hub = ForumHub(tmp_path)
    hub.mark_logged_in()
    hub.defer_retry(t0)
    restarted = ForumHub(tmp_path)
    assert restarted.retry_at == t0 + timedelta(minutes=15)
    assert restarted.deferred_since == t0
    assert restarted.state.get().status is LoginStatus.LOGGED_IN  # 登录状态不受影响
    restarted.state.mark(LoginStatus.LOGGED_OUT)
    assert ForumHub(tmp_path).retry_at == t0 + timedelta(minutes=15)  # 改登录状态不丢重试
    restarted.clear_deferral("test")
    assert ForumHub(tmp_path).retry_at is None and ForumHub(tmp_path).deferred_since is None


@pytest.mark.asyncio(loop_scope="function")
async def test_an_expired_retry_read_back_after_restart_is_handled_by_the_next_tick(
    repo: Repository, tmp_path: Path
) -> None:
    t0 = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    ForumHub(tmp_path).defer_retry(t0)  # 上一个进程推迟的, 12:15 重试
    hub = ForumHub(tmp_path)
    auto = ForumAuto(repo, _Config(_hot()), hub, lambda _cfg: None)  # type: ignore[arg-type]
    assert await auto.tick(t0 + timedelta(minutes=20)) is None  # 重启后的第一次 tick 只排下一次定时
    retried = await auto.tick(t0 + timedelta(minutes=21))
    assert retried is not None and hub.retry_at is None


@pytest.mark.asyncio(loop_scope="function")
async def test_postpone_retry_and_clear_reasons_are_logged(repo: Repository, tmp_path: Path) -> None:
    hub = ForumHub(tmp_path)
    t0 = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    auto = ForumAuto(repo, _Config(_hot()), hub, lambda _cfg: None)  # type: ignore[arg-type]
    await auto.tick(t0)
    with structlog.testing.capture_logs() as logs:
        hub.defer_retry(t0 + timedelta(minutes=30))
        await auto.tick(t0 + timedelta(minutes=46))  # 到点重试 -> 入队成功
    postponed = _events(logs, "postponed")[0]
    assert postponed["reason"] == "user_active" and postponed["retry_at"].startswith("2026-12-17T12:45")
    assert _events(logs, "retry due")
    dropped = _events(logs, "retry dropped")[0]
    assert dropped["reason"] == "enqueued"

    off = ForumAuto(repo, _Config(_hot(enabled=False)), hub, lambda _cfg: None)  # type: ignore[arg-type]
    hub.defer_retry(t0)
    with structlog.testing.capture_logs() as logs:
        await off.tick(t0)
    assert _events(logs, "deferral cleared")[0]["reason"] == "disabled"
    assert not _events(logs, "deferral cleared")[1:]

    hub.defer_retry(datetime(2026, 12, 17, 16, 5, tzinfo=UTC))
    again = ForumAuto(repo, _Config(_hot()), hub, lambda _cfg: None)  # type: ignore[arg-type]
    await again.tick(t0)
    with structlog.testing.capture_logs() as logs:
        await again.tick(datetime(2026, 12, 17, 16, 11, tzinfo=UTC))
    assert _events(logs, "retry dropped")[0]["reason"] == "superseded_by_schedule"


@pytest.mark.asyncio(loop_scope="function")
async def test_handler_clearing_the_retry_logs_why(repo: Repository, tmp_path: Path) -> None:
    handler, hub = _handler(repo, tmp_path, FakeGateway())
    hub.defer_retry()
    with structlog.testing.capture_logs() as logs:
        await handler.handle(ForumSearchPayload())
    assert _events(logs, "deferral cleared")[0]["reason"] == "handler_not_postponed"


@pytest.mark.asyncio(loop_scope="function")
async def test_days_of_downtime_do_not_resume_the_old_retry_or_warn(repo: Repository, tmp_path: Path) -> None:
    """停机好几天后重启: 读回的重试早已被之后的定时取代, 不补跑; 连续推迟的计时也重算, 不报「超过 24 小时」."""
    t0 = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    ForumHub(tmp_path).defer_retry(t0)
    hub = ForumHub(tmp_path)
    auto = ForumAuto(repo, _Config(_hot()), hub, lambda _cfg: None)  # type: ignore[arg-type]
    now = t0 + timedelta(days=3)
    with structlog.testing.capture_logs() as logs:
        assert await auto.tick(now) is None
        assert await auto.tick(now + timedelta(minutes=1)) is None  # 之后也不补跑
        hub.defer_retry(now + timedelta(minutes=2))  # 重新推迟时从现在起算
    assert hub.retry_at is not None and hub.deferred_since == now + timedelta(minutes=2)
    assert not [entry for entry in logs if entry["log_level"] == "warning"]
    assert _events(logs, "retry dropped")[0]["reason"] == "superseded_by_schedule"
    assert _events(logs, "timer reset")[0]["reason"] == "stale_after_restart"
    assert await _tasks(repo) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_a_retry_whose_schedule_already_passed_is_superseded_not_resumed(
    repo: Repository, tmp_path: Path
) -> None:
    """推迟在 16:05 (16:20 重试), 16:10 的定时到过了, 进程 16:30 才起来: 重试作废 (定时那次已由当时的进程处理)."""
    ForumHub(tmp_path).defer_retry(datetime(2026, 12, 16, 16, 5, tzinfo=UTC))
    hub = ForumHub(tmp_path)
    auto = ForumAuto(repo, _Config(_hot()), hub, lambda _cfg: None)  # type: ignore[arg-type]
    with structlog.testing.capture_logs() as logs:
        assert await auto.tick(datetime(2026, 12, 16, 16, 30, tzinfo=UTC)) is None
        assert await auto.tick(datetime(2026, 12, 16, 16, 31, tzinfo=UTC)) is None
    assert hub.retry_at is None
    assert _events(logs, "retry dropped")[0]["reason"] == "superseded_by_schedule"
    assert await _tasks(repo) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_a_short_restart_before_the_next_schedule_still_retries(repo: Repository, tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    ForumHub(tmp_path).defer_retry(t0)  # 12:15 重试, 下一次定时 16:10
    hub = ForumHub(tmp_path)
    auto = ForumAuto(repo, _Config(_hot()), hub, lambda _cfg: None)  # type: ignore[arg-type]
    assert await auto.tick(t0 + timedelta(minutes=10)) is None
    assert hub.retry_at == t0 + timedelta(minutes=15) and hub.deferred_since == t0  # 没被清掉
    assert await auto.tick(t0 + timedelta(minutes=16)) is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_a_short_restart_keeps_both_values_after_days_of_deferral(repo: Repository, tmp_path: Path) -> None:
    """D1 16:10 推迟、D2 16:10 定时又推迟 (retry 16:25, since 是 D1): D2 16:23 重启, 两个值都还在."""
    d1 = datetime(2026, 12, 15, 16, 10, 30, tzinfo=UTC)
    d2 = datetime(2026, 12, 16, 16, 10, 40, tzinfo=UTC)
    first = ForumHub(tmp_path)
    first.defer_retry(d1)
    first.defer_retry(d2)
    hub = ForumHub(tmp_path)
    auto = ForumAuto(repo, _Config(_hot()), hub, lambda _cfg: None)  # type: ignore[arg-type]
    await auto.tick(datetime(2026, 12, 16, 16, 23, tzinfo=UTC))
    assert hub.retry_at == d2 + timedelta(minutes=15) and hub.deferred_since == d1


@pytest.mark.asyncio(loop_scope="function")
async def test_daily_restarts_do_not_hide_the_24_hour_warning(repo: Repository, tmp_path: Path) -> None:
    """每天重启一次 (停机很短): 连续推迟的计时不被重启清掉, 过了 24 小时 warning 照常出现."""
    t0 = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    ForumHub(tmp_path).defer_retry(t0)
    day = timedelta(days=1)
    for n in (1, 2):
        # 前一天的重试 (retry_at) 刚推迟过: 重启发生在它之后不久
        ForumHub(tmp_path).defer_retry(t0 + n * day - timedelta(minutes=5))
        hub = ForumHub(tmp_path)
        auto = ForumAuto(repo, _Config(_hot()), hub, lambda _cfg: None)  # type: ignore[arg-type]
        await auto.tick(t0 + n * day)
        assert hub.deferred_since == t0
    with structlog.testing.capture_logs() as logs:
        hub.defer_retry(t0 + 2 * day + timedelta(minutes=10))
    assert [entry for entry in logs if entry["log_level"] == "warning"]


@pytest.mark.asyncio
async def test_auto_keeps_the_session_alive(repo: Repository, tmp_path: Path) -> None:
    """Q588: 登录着且超过设定时间没用过论坛时排一次续登录任务; 0 = 不续; 没登录不续."""
    hub = ForumHub(tmp_path)
    hot = _hot()
    hot.forum.cron = "0 0 1 1 *"
    auto = ForumAuto(repo, _Config(hot), hub, lambda _cfg: None)  # type: ignore[arg-type]
    now = datetime(2026, 3, 2, 12, tzinfo=UTC)
    assert await auto.tick(now) is None  # 没登录过
    hub.state.mark_logged_in(now.timestamp())
    assert await auto.tick(now + timedelta(hours=11)) is None
    hot.forum.keepalive_hours = 0
    assert await auto.tick(now + timedelta(hours=13)) is None
    hot.forum.keepalive_hours = 12
    assert await auto.tick(now + timedelta(hours=13)) is not None
    assert [t.payload["keepalive"] for t in await _tasks(repo)] == [True]


@pytest.mark.asyncio
async def test_keepalive_run_only_opens_the_member_page(repo: Repository, tmp_path: Path) -> None:
    calls: list[str] = []

    class Gateway:
        async def fetch_wallet(self) -> None:
            calls.append("wallet")

        async def aclose(self) -> None:
            calls.append("close")

    handler, hub = _handler(repo, tmp_path, Gateway())  # type: ignore[arg-type]
    result = await handler.handle(ForumSearchPayload(keepalive=True))

    assert result.success and calls == ["wallet", "close"]
    assert hub.state.get().visited_at is not None


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("mode", [ForumWindowMode.OFFSCREEN, ForumWindowMode.VISIBLE])
async def test_keepalive_waits_until_the_user_has_left(repo: Repository, tmp_path: Path, mode: ForumWindowMode) -> None:
    """Q588: 搜索默认不等离开电脑, 续登录要等够 ``keepalive_idle_minutes``; 重试间隔按设置."""
    hub = ForumHub(tmp_path)
    hot = _hot()
    hot.forum.cron = "0 0 1 1 *"
    hot.forum.window_mode = mode
    assert hot.forum.idle_minutes == 0
    idle = 0.0

    def blocker(cfg: ForumConfig) -> StopReason | None:
        return launch_blocker(
            cfg.window_mode, cfg.idle_minutes, platform="win32", idle_seconds=lambda: idle, state=lambda: "ok"
        )

    auto = ForumAuto(repo, _Config(hot), hub, blocker)  # type: ignore[arg-type]
    now = datetime(2026, 3, 2, 12, tzinfo=UTC)
    assert await auto.tick(now) is None
    hub.state.mark_logged_in(now.timestamp())
    later = now + timedelta(hours=25)
    idle = 9 * 60
    assert await auto.tick(later) is None and not await _tasks(repo)
    idle = 10 * 60
    assert await auto.tick(later) is not None
    for task in await _tasks(repo):
        await repo.delete_task(task.id)
    hot.forum.keepalive_retry_minutes = 30
    assert await auto.tick(later + timedelta(minutes=29)) is None
    assert await auto.tick(later + timedelta(minutes=30)) is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_keepalive_browser_checks_idle_time_again(repo: Repository, tmp_path: Path) -> None:
    """Q588: 任务开跑时按续登录的离开时长开浏览器 (排队期间用户可能回来了)."""
    seen: list[ForumConfig] = []
    hot = _hot()
    hot.forum.window_mode = ForumWindowMode.VISIBLE

    def factory(cfg: ForumConfig) -> FakeGateway:
        seen.append(cfg)
        return FakeGateway()

    handler = ForumSearchHandler(
        repo,
        hot,
        ForumHub(tmp_path),
        data_dir=tmp_path,
        gateway_factory=factory,
        reconcile=DownloadService(repo, lambda: hot.forum).reconcile,
    )
    await handler.handle(ForumSearchPayload(keepalive=True))

    assert [(c.idle_minutes, c.window_mode) for c in seen] == [(10, ForumWindowMode.OFFSCREEN)]


async def _queue_keepalive(repo: Repository, hot: HotSettings, hub: ForumHub) -> tuple[ForumAuto, datetime]:
    """定时 04:00; 前一天登录过, 03:00 先排上一条续登录."""
    hot.forum.cron = "0 4 * * *"
    auto = ForumAuto(repo, _Config(hot), hub, lambda _cfg: None)  # type: ignore[arg-type]
    hub.state.mark_logged_in(datetime(2026, 3, 1, 1, tzinfo=UTC).timestamp())
    assert await auto.tick(datetime(2026, 3, 2, 3, tzinfo=UTC)) is not None
    assert [t.payload["keepalive"] for t in await _tasks(repo)] == [True]
    return auto, datetime(2026, 3, 2, 4, 1, tzinfo=UTC)


@pytest.mark.asyncio(loop_scope="function")
async def test_scheduled_search_replaces_a_queued_keepalive(repo: Repository, tmp_path: Path) -> None:
    hot = _hot()
    auto, due = await _queue_keepalive(repo, hot, ForumHub(tmp_path))
    hot.worker.held_types = [TaskType.FORUM_SEARCH]  # 排上之后才扣住
    assert await auto.tick(due) is not None
    assert [t.payload["keepalive"] for t in await _tasks(repo)] == [False]


@pytest.mark.asyncio(loop_scope="function")
async def test_scheduled_search_waits_behind_a_running_keepalive(repo: Repository, tmp_path: Path) -> None:
    auto, due = await _queue_keepalive(repo, _hot(), ForumHub(tmp_path))
    assert await repo.claim_next_task() is not None
    assert await auto.tick(due) is not None
    assert sorted((t.status, t.payload["keepalive"]) for t in await _tasks(repo)) == [
        ("queued", False),
        ("running", True),
    ]


@pytest.mark.asyncio(loop_scope="function")
async def test_no_keepalive_while_forum_tasks_are_held(repo: Repository, tmp_path: Path) -> None:
    hub = ForumHub(tmp_path)
    hot = _hot()
    hot.forum.cron = "0 4 * * *"
    hot.worker.held_types = [TaskType.FORUM_SEARCH]
    auto = ForumAuto(repo, _Config(hot), hub, lambda _cfg: None)  # type: ignore[arg-type]
    hub.state.mark_logged_in(datetime(2026, 3, 1, 1, tzinfo=UTC).timestamp())
    assert await auto.tick(datetime(2026, 3, 2, 3, tzinfo=UTC)) is None and not await _tasks(repo)


@pytest.mark.asyncio(loop_scope="function")
async def test_local_cron_fires_at_local_time(repo: Repository, tmp_path: Path) -> None:
    """Q583 ④: ``cron_local`` 开时 04:00 是本机的 04:00."""
    hot = _hot()
    hot.forum.cron = "0 4 * * *"
    hot.forum.cron_local = True
    auto = ForumAuto(repo, _Config(hot), ForumHub(tmp_path), lambda _cfg: None)  # type: ignore[arg-type]
    now = datetime(2026, 3, 2, 12, tzinfo=UTC)
    due = next_run_at(hot.forum.cron, now, True)
    assert (due.astimezone().hour, due.astimezone().minute) == (4, 0)
    assert await auto.tick(now) is None
    assert await auto.tick(due - timedelta(seconds=1)) is None
    assert await auto.tick(due) is not None
