"""「加入下载」的 JavLibrary 想要写入: 假站点 + 真实片库. 间隔用可注入的睡眠与随机数, 不真等."""

import contextlib
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from amane.config import ForumConfig, JavlibrarySyncConfig
from amane.db.repos import DownloadRow
from amane.db.repository import Repository
from amane.downloads.service import DownloadService
from amane.javlibrary_sync.errors import ItemFailed, StopReason, SyncStopped
from amane.javlibrary_sync.gateway import HttpGateway
from amane.javlibrary_sync.parse import DetailState, SearchHit
from amane.javlibrary_sync.plan import StateKind
from amane.javlibrary_sync.want import ITEM_BACKOFF, MAX_ATTEMPTS, STOP_BACKOFF, WantExecutor

from .test_gateway import FakeClient

pytestmark = pytest.mark.asyncio(loop_scope="function")

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


def _code(number: str) -> str:
    return f"jav{number.lower().replace('-', '')}"


class FakeSite:
    """站点上有的片 (番号 -> 是否已想要); ``write`` 改状态. ``wrong_page`` 让某个番号的详情页显示成别的番号."""

    def __init__(self, films: dict[str, bool] | None = None) -> None:
        self.films = dict(films or {})
        self.wrong_page: set[str] = set()
        self.calls: list[tuple[Any, ...]] = []
        self.writes: list[tuple[str, bool]] = []
        self.ignore_writes = False
        self.stop_on_write: SyncStopped | None = None
        self.fail_detail: ItemFailed | None = None
        self.on_write: Any = None
        self.on_detail: Any = None

    def _detail(self, number: str) -> DetailState:
        shown = "ZZZ-999" if number in self.wrong_page else number
        return DetailState(_code(number), f"aj-{number}", shown, self.films[number], False, False)

    async def fetch_detail(self, video_code: str) -> DetailState:
        self.calls.append(("detail", video_code))
        if self.fail_detail is not None:
            raise self.fail_detail
        number = next((n for n in self.films if _code(n) == video_code), None)
        if self.on_detail is not None:
            await self.on_detail(number)
        if number is None:
            raise ItemFailed("parse_error")
        return self._detail(number)

    async def search(self, number: str) -> SearchHit:
        self.calls.append(("search", number))
        if self.on_detail is not None:
            await self.on_detail(number)
        if number not in self.films:
            return SearchHit()
        return SearchHit(detail=self._detail(number))

    async def write(
        self, kind: StateKind, ajax_id: str, *, add: bool, video_code: str | None = None, confirm: Any = None
    ) -> bool:
        assert kind is StateKind.WANTED
        number = ajax_id.removeprefix("aj-")
        if confirm is not None and not await confirm():
            return False
        self.calls.append(("write", number, add))
        if self.stop_on_write is not None:
            raise self.stop_on_write
        if self.on_write is not None:
            await self.on_write(number)
        self.writes.append((number, add))
        if not self.ignore_writes:
            self.films[number] = add
        return True

    @asynccontextmanager
    async def film_segment(self) -> AsyncGenerator[None]:
        self.calls.append(("segment-open",))
        yield
        self.calls.append(("segment-close",))


class Clock:
    def __init__(self) -> None:
        self.slept: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)

    def uniform(self, low: float, high: float) -> float:
        return high


async def _pending(repo: Repository, number: str, state: str = "pending_add", **kw: Any) -> None:
    status = kw.pop("status", "active")
    await repo.download_save(DownloadRow(number=number, status=status, jl_state=state, **kw), NOW)


def _executor(repo: Repository, site: FakeSite, clock: Clock, **kw: Any) -> WantExecutor:
    return WantExecutor(
        repo,
        site,  # type: ignore[arg-type]
        JavlibrarySyncConfig(interval_min_s=15, interval_max_s=30),
        sleep=clock.sleep,
        uniform=clock.uniform,
        now=lambda: NOW,
        **kw,
    )


async def _state(repo: Repository, number: str) -> DownloadRow:
    row = await repo.download_get(number)
    assert row is not None
    return row


async def test_add_searches_then_writes_want_and_records_added(repo: Repository) -> None:
    await _pending(repo, "ABC-001")
    site = FakeSite({"ABC-001": False})

    report = await _executor(repo, site, Clock()).run()

    assert site.writes == [("ABC-001", True)]
    row = await _state(repo, "ABC-001")
    assert (row.jl_state, row.jl_video_code, row.jl_attempts) == ("added", _code("ABC-001"), 0)
    assert (report.added, report.failed) == (1, 0)
    assert site.calls[0] == ("segment-open",) and site.calls[-1] == ("segment-close",)  # 一部片在同一个独占段里


async def test_page_already_wanted_is_preexisting_and_nothing_is_written(repo: Repository) -> None:
    await _pending(repo, "ABC-001")
    site = FakeSite({"ABC-001": True})

    report = await _executor(repo, site, Clock()).run()

    assert site.writes == []
    assert (await _state(repo, "ABC-001")).jl_state == "preexisting" and report.preexisting == 1


async def test_film_not_on_the_site_is_not_on_site_and_retried_in_a_week(repo: Repository) -> None:
    await _pending(repo, "ABC-001")

    report = await _executor(repo, FakeSite({}), Clock()).run()

    row = await _state(repo, "ABC-001")
    assert row.jl_state == "not_on_site" and row.jl_next_at == NOW + timedelta(days=7) and report.not_on_site == 1


async def test_not_on_site_is_checked_again_after_a_week_and_written_once_the_film_appears(repo: Repository) -> None:
    await _pending(repo, "ABC-001")
    clock = [NOW]
    site = FakeSite({})

    def executor() -> WantExecutor:
        return WantExecutor(
            repo,
            site,  # type: ignore[arg-type]
            JavlibrarySyncConfig(interval_min_s=15, interval_max_s=30),
            sleep=Clock().sleep,
            uniform=Clock().uniform,
            now=lambda: clock[0],
        )

    await executor().run()
    assert (await _state(repo, "ABC-001")).jl_state == "not_on_site"

    clock[0] = NOW + timedelta(days=6)  # 还没到复查时间: 不动
    assert (await executor().run()).due == 0
    assert (await _state(repo, "ABC-001")).jl_state == "not_on_site"

    site.films["ABC-001"] = False  # 一周后站上有这部片了
    clock[0] = NOW + timedelta(days=7, minutes=1)
    assert await repo.download_jl_due({"pending_add", "pending_remove"}, clock[0])  # 自动排任务的判断也看得见它
    report = await executor().run()

    assert site.writes == [("ABC-001", True)] and report.added == 1
    assert (await _state(repo, "ABC-001")).jl_state == "added"


async def test_not_on_site_of_a_canceled_request_is_not_checked_again(repo: Repository) -> None:
    await _pending(repo, "ABC-001", "not_on_site", status="canceled", jl_next_at=NOW - timedelta(days=1))
    assert await repo.download_jl_due({"pending_add", "pending_remove"}, NOW) == []


async def test_page_number_mismatch_is_recorded_and_never_written(repo: Repository) -> None:
    await _pending(repo, "ABC-001")
    site = FakeSite({"ABC-001": False})
    site.wrong_page.add("ABC-001")

    report = await _executor(repo, site, Clock()).run()

    assert site.writes == []
    row = await _state(repo, "ABC-001")
    assert row.jl_state == "pending_add" and row.jl_error == "number_mismatch" and row.jl_attempts == 1
    assert row.jl_next_at == NOW + ITEM_BACKOFF[0] and report.failures == {"number_mismatch": 1}


async def test_known_video_code_from_the_ledger_skips_the_search(repo: Repository) -> None:
    await _pending(repo, "ABC-001", jl_video_code=_code("ABC-001"))
    site = FakeSite({"ABC-001": False})

    await _executor(repo, site, Clock()).run()

    assert not [c for c in site.calls if c[0] == "search"]


async def test_item_failure_backs_off_1h_6h_24h_then_fails_after_five(repo: Repository) -> None:
    await _pending(repo, "ABC-001", jl_video_code=_code("ABC-001"))
    site = FakeSite({"ABC-001": False})
    site.fail_detail = ItemFailed("http_500")
    expected = [ITEM_BACKOFF[0], ITEM_BACKOFF[1], ITEM_BACKOFF[2], ITEM_BACKOFF[2]]
    for attempt in range(1, MAX_ATTEMPTS):
        await _executor(repo, site, Clock()).run()
        row = await _state(repo, "ABC-001")
        assert (
            row.jl_state == "pending_add"
            and row.jl_attempts == attempt
            and row.jl_next_at == NOW + expected[attempt - 1]
        )
        await repo.download_update("ABC-001", NOW, jl_next_at=None)  # 让它再到期

    await _executor(repo, site, Clock()).run()

    row = await _state(repo, "ABC-001")
    assert row.jl_state == "failed" and row.jl_error == "http_500" and row.jl_attempts == MAX_ATTEMPTS


@pytest.mark.parametrize(
    "stop", [StopReason.LOGIN_LOST, StopReason.SITE_BLOCKED, StopReason.BUDGET_EXHAUSTED, StopReason.SOLVER_UNAVAILABLE]
)
async def test_site_level_stop_does_not_count_against_the_film(repo: Repository, stop: StopReason) -> None:
    await _pending(repo, "ABC-001", jl_video_code=_code("ABC-001"))
    await _pending(repo, "ABC-002", jl_video_code=_code("ABC-002"))
    site = FakeSite({"ABC-001": False, "ABC-002": False})
    site.stop_on_write = SyncStopped(stop)

    report = await _executor(repo, site, Clock()).run()

    assert report.stopped is stop
    first = await _state(repo, "ABC-001")
    assert (first.jl_state, first.jl_attempts, first.jl_error) == ("pending_add", 0, stop.value)
    assert first.jl_next_at == NOW + STOP_BACKOFF
    assert (await _state(repo, "ABC-002")).jl_state == "pending_add"  # 整个任务停在当前位置, 后面的没动
    assert site.calls.count(("write", "ABC-002", True)) == 0


async def test_cancelled_while_writing_turns_into_a_removal(repo: Repository) -> None:
    await _pending(repo, "ABC-001")
    site = FakeSite({"ABC-001": False})

    async def cancel_mid_write(number: str) -> None:
        await repo.download_update(number, NOW, status="canceled")  # 写入过程中用户取消 (jl_state 仍是 writing)

    site.on_write = cancel_mid_write

    await _executor(repo, site, Clock()).run()

    row = await _state(repo, "ABC-001")
    assert site.writes == [("ABC-001", True)]
    assert (row.status, row.jl_state) == ("canceled", "pending_remove")  # 刚写的想要要撤


async def test_removal_writes_off_and_drops_the_local_wanted_row(repo: Repository) -> None:
    await repo.javlibrary_wanted_replace([("ABC-001", _code("ABC-001"))])
    await _pending(repo, "ABC-001", "pending_remove", status="canceled", jl_video_code=_code("ABC-001"))
    site = FakeSite({"ABC-001": True})

    report = await _executor(repo, site, Clock()).run()

    assert site.writes == [("ABC-001", False)] and report.removed == 1
    assert (await _state(repo, "ABC-001")).jl_state == "removed"
    _, total = await repo.javlibrary_wanted_list(limit=10)
    assert total == 0


async def test_removal_when_the_want_is_already_gone_writes_nothing(repo: Repository) -> None:
    await _pending(repo, "ABC-001", "pending_remove", status="canceled", jl_video_code=_code("ABC-001"))
    site = FakeSite({"ABC-001": False})

    await _executor(repo, site, Clock()).run()

    assert site.writes == [] and (await _state(repo, "ABC-001")).jl_state == "removed"


async def test_readded_while_removing_goes_back_to_pending_add(repo: Repository) -> None:
    await _pending(repo, "ABC-001", "pending_remove", status="canceled", jl_video_code=_code("ABC-001"))
    site = FakeSite({"ABC-001": True})

    async def readd(number: str) -> None:
        await repo.download_update(number, NOW, status="active")  # 撤的过程中又被加回来

    site.on_write = readd

    await _executor(repo, site, Clock()).run()

    assert (await _state(repo, "ABC-001")).jl_state == "pending_add"  # 想要没了, 重新写


async def test_first_write_is_verified_on_the_detail_page_and_unchanged_stops(repo: Repository) -> None:
    await _pending(repo, "ABC-001", jl_video_code=_code("ABC-001"))
    site = FakeSite({"ABC-001": False})
    site.ignore_writes = True  # 写接口「成功」, 页面按钮却没变

    report = await _executor(repo, site, Clock()).run()

    assert report.stopped is StopReason.WRITE_UNVERIFIED
    row = await _state(repo, "ABC-001")
    assert row.jl_state == "pending_add"  # 没落成 added


async def test_add_interrupted_after_the_write_was_sent_counts_the_page_want_as_ours(repo: Repository) -> None:
    """加到一半重启: 写请求已发出 (intent add_sent) -> 恢复后页面已是想要算我们写的 (added), 取消下载时要撤."""
    await _pending(repo, "ABC-001", "writing", jl_intent="add_sent", jl_video_code=_code("ABC-001"))
    site = FakeSite({"ABC-001": True})  # 上次写成功了但进程挂了

    report = await _executor(repo, site, Clock()).run()

    assert site.writes == [] and report.added == 1 and report.preexisting == 0
    row = await _state(repo, "ABC-001")
    assert (row.jl_state, row.jl_intent) == ("added", None)


async def test_add_interrupted_before_the_write_was_sent_is_a_plain_pending_add(repo: Repository) -> None:
    """页面本来就有想要 (写请求没发出过): 不是我们写的, 取消时不撤."""
    await _pending(repo, "ABC-001", "writing", jl_intent="add", jl_video_code=_code("ABC-001"))
    site = FakeSite({"ABC-001": True})

    await _executor(repo, site, Clock()).run()

    assert site.writes == []
    assert (await _state(repo, "ABC-001")).jl_state == "preexisting"


async def test_remove_interrupted_resumes_as_a_removal_and_never_rewrites_the_want(repo: Repository) -> None:
    """撤到一半重启: 恢复成 pending_remove (不是 pending_add): 页面仍想要就撤掉, 页面已撤掉就记 removed, 不会多写一次又撤."""
    await _pending(repo, "ABC-001", "writing", jl_intent="remove", status="canceled", jl_video_code=_code("ABC-001"))
    await _pending(repo, "ABC-002", "writing", jl_intent="remove", status="canceled", jl_video_code=_code("ABC-002"))
    site = FakeSite({"ABC-001": True, "ABC-002": False})

    report = await _executor(repo, site, Clock()).run()

    assert site.writes == [("ABC-001", False)]  # 只撤页面仍想要的那部; 没有任何「加」
    assert report.removed == 1 and report.added == 0  # 页面已撤掉的那部本次没写, 不计入撤掉
    assert (await _state(repo, "ABC-001")).jl_state == "removed"
    assert (await _state(repo, "ABC-002")).jl_state == "removed"


async def test_task_cancelled_mid_write_does_not_leave_the_row_in_writing(repo: Repository) -> None:
    """任务被取消 (关停): 行退回待办, 写请求已发出的加标 add_resume, 下一轮页面已想要就算我们写的."""
    import asyncio

    await _pending(repo, "ABC-001", jl_video_code=_code("ABC-001"))
    site = FakeSite({"ABC-001": False})

    async def stall(_: str) -> None:
        raise asyncio.CancelledError

    site.on_write = stall
    with pytest.raises(asyncio.CancelledError):
        await _executor(repo, site, Clock()).run()
    row = await _state(repo, "ABC-001")
    assert (row.jl_state, row.jl_intent) == ("pending_add", "add_resume")

    site.on_write = None
    site.films["ABC-001"] = True  # 写请求其实已经生效
    await _executor(repo, site, Clock()).run()
    assert (await _state(repo, "ABC-001")).jl_state == "added"


async def test_resumed_add_that_cancels_before_settling_is_removed(repo: Repository) -> None:
    """恢复出来的待加 (add_resume) 在用户取消下载时要撤; 本来就想要的 (preexisting) 取消时不撤."""
    from amane.config import ForumConfig
    from amane.downloads.service import DownloadService

    await _pending(repo, "ABC-001", "pending_add", jl_intent="add_resume")
    await _pending(repo, "ABC-002", "preexisting")
    service = DownloadService(repo, lambda: ForumConfig())
    await service.cancel(["ABC-001", "ABC-002"])

    assert (await _state(repo, "ABC-001")).jl_state == "pending_remove"
    assert (await _state(repo, "ABC-002")).jl_state == "preexisting"


async def test_films_are_paced_with_the_configured_interval_and_first_does_not_wait(repo: Repository) -> None:
    for number in ("ABC-001", "ABC-002", "ABC-003"):
        await _pending(repo, number, jl_video_code=_code(number))
    site = FakeSite({"ABC-001": False, "ABC-002": False, "ABC-003": False})
    clock = Clock()

    await _executor(repo, site, clock).run()

    assert clock.slept.count(30) == 2  # 三部之间两次间隔 (取上限 30)


async def test_not_yet_due_items_are_left_alone(repo: Repository) -> None:
    await _pending(repo, "ABC-001", jl_next_at=NOW + timedelta(hours=1))
    site = FakeSite({"ABC-001": False})

    report = await _executor(repo, site, Clock()).run()

    assert report.due == 0 and site.calls == []


async def test_unrecognized_search_page_is_a_retryable_failure_not_missing_from_the_site(repo: Repository) -> None:
    await _pending(repo, "ABC-001")
    client = FakeClient()
    client.pages["https://jl.example/cn/vl_searchbyid.php?keyword=ABC-001"] = "<html><body>Error</body></html>"
    gateway = HttpGateway(client, "https://jl.example")  # type: ignore[arg-type]

    report = await _executor(repo, gateway, Clock()).run()  # type: ignore[arg-type]

    row = await _state(repo, "ABC-001")
    assert (row.jl_state, row.jl_error, row.jl_attempts) == ("pending_add", "page_unrecognized", 1)
    assert row.jl_next_at == NOW + ITEM_BACKOFF[0]
    assert (report.not_on_site, report.failures) == (0, {"page_unrecognized": 1})


# --- Q355: 退回待办要看请求现在的状态, 整行不覆盖, 计数只数真写的 ---


async def _cancel(repo: Repository, number: str) -> None:
    await DownloadService(repo, ForumConfig, now=lambda: NOW).cancel([number])


async def _readd(repo: Repository, number: str) -> None:
    await DownloadService(repo, ForumConfig, now=lambda: NOW).add([number])


@pytest.mark.parametrize("failure", [ItemFailed("timeout"), SyncStopped(StopReason.SITE_BLOCKED), RuntimeError("x")])
async def test_add_canceled_before_the_write_is_not_queued_again(repo: Repository, failure: Exception) -> None:
    await _pending(repo, "ABC-001")
    site = FakeSite({"ABC-001": False})

    async def cancel_then_fail(_: str) -> None:
        await _cancel(repo, "ABC-001")
        raise failure

    site.on_detail = cancel_then_fail
    with contextlib.suppress(RuntimeError):
        await _executor(repo, site, Clock()).run()

    row = await _state(repo, "ABC-001")
    assert (row.status, row.jl_state) == ("canceled", "none")


async def test_add_canceled_after_the_write_was_sent_queues_a_removal(repo: Repository) -> None:
    await _pending(repo, "ABC-001")
    site = FakeSite({"ABC-001": False})

    async def cancel_then_stop(_: str) -> None:
        await _cancel(repo, "ABC-001")
        raise SyncStopped(StopReason.UNREACHABLE)

    site.on_write = cancel_then_stop
    await _executor(repo, site, Clock()).run()

    row = await _state(repo, "ABC-001")
    assert (row.status, row.jl_state, row.jl_intent) == ("canceled", "pending_remove", None)


async def test_removal_readded_and_failed_goes_back_to_adding_as_ours(repo: Repository) -> None:
    await _pending(repo, "ABC-001", "pending_remove", status="canceled")
    site = FakeSite({"ABC-001": True})

    async def readd_then_fail(_: str) -> None:
        await _readd(repo, "ABC-001")
        raise ItemFailed("timeout")

    site.on_detail = readd_then_fail
    await _executor(repo, site, Clock()).run()

    row = await _state(repo, "ABC-001")
    assert (row.status, row.jl_state, row.jl_intent) == ("active", "pending_add", "add_resume")
    assert site.writes == []


async def test_add_canceled_while_reading_the_page_is_never_written(repo: Repository) -> None:
    await _pending(repo, "ABC-001")
    site = FakeSite({"ABC-001": False})

    async def cancel(_: str) -> None:
        await _cancel(repo, "ABC-001")

    site.on_detail = cancel
    report = await _executor(repo, site, Clock()).run()

    assert site.writes == [] and report.added == 0
    row = await _state(repo, "ABC-001")
    assert (row.status, row.jl_state) == ("canceled", "none")


@pytest.mark.parametrize(
    ("status", "intent", "expected"),
    [
        ("canceled", "add", ("none", None)),
        ("canceled", "add_sent", ("pending_remove", None)),
        ("active", "remove", ("pending_add", "add_resume")),
    ],
)
async def test_restart_recovery_follows_the_current_request(
    repo: Repository, status: str, intent: str, expected: tuple[str, str | None]
) -> None:
    await _pending(repo, "ABC-001", "writing", status=status, jl_intent=intent)

    await repo.download_jl_reset_writing(NOW)

    row = await _state(repo, "ABC-001")
    assert (row.jl_state, row.jl_intent) == expected


async def test_canceled_request_left_pending_add_is_never_written(repo: Repository) -> None:
    await _pending(repo, "ABC-001", status="canceled")
    site = FakeSite({"ABC-001": False})

    await _executor(repo, site, Clock()).run()

    assert site.writes == []


async def test_cancel_landing_while_settling_still_queues_the_removal(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _pending(repo, "ABC-001")
    site = FakeSite({"ABC-001": False})
    original = repo.download_get
    armed = False

    async def get(number: str) -> DownloadRow | None:
        nonlocal armed
        row = await original(number)
        if armed and site.writes:
            armed = False
            await _cancel(repo, number)
        return row

    async def arm(_: str) -> None:
        nonlocal armed
        armed = True

    site.on_write = arm
    monkeypatch.setattr(repo, "download_get", get)
    await _executor(repo, site, Clock()).run()

    row = await _state(repo, "ABC-001")
    assert (row.status, row.jl_state) == ("canceled", "pending_remove")


@pytest.mark.parametrize("films", [{"ABC-001": False}, {}])
async def test_removal_that_wrote_nothing_is_not_counted(repo: Repository, films: dict[str, bool]) -> None:
    await _pending(repo, "ABC-001", "pending_remove", status="canceled")

    report = await _executor(repo, FakeSite(films), Clock()).run()

    assert report.removed == 0
    assert (await _state(repo, "ABC-001")).jl_state == "removed"
