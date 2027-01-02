"""后台运行: 几份同时做、限量、断网等待、登录失效与连续被拒时停下、停下时不丢进度."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from amane.cloud115.api import Cloud115Error, LoginLost, StopReason, Throttled, Unreachable
from amane.cloud115.budget import SpaceBudget
from amane.cloud115.repack import runner as module
from amane.cloud115.repack.runner import RepackReport, RepackRunner, RunnerLimits
from amane.db.cloud115_models import Cloud115OriginalProblem, Cloud115OriginalStatus
from amane.db.repos.cloud115_originals import OriginalSeed
from tests.helpers import LOAD_TOLERANT_TIMEOUT, wait_until

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from amane.db.cloud115_models import Cloud115Original
    from amane.db.repository import Repository

type Outcome = Cloud115OriginalStatus | Cloud115OriginalProblem | Exception


async def _seed(repo: Repository, count: int, versions: Sequence[str] = ()) -> None:
    await repo.cloud115_sync_originals(
        [
            OriginalSeed(
                source_id=str(index),
                number=f"ABC-{index:03d}",
                match_key=f"abc{index:03d}",
                cd=None,
                version=versions[index - 1] if versions else "DMM",
                version_folder="DMM-原版",
                origin=f"/片/{index}.rar",
                path=f"/片/{index}.rar",
                size=1,
                packing="rar",
                sources=[],
            )
            for index in range(1, count + 1)
        ]
    )


class FakeRepacker:
    """按给定的结果依次应答每一份; 没给的都算做成."""

    def __init__(self, repo: Repository, outcomes: dict[int, list[Outcome]] | None = None) -> None:
        self.repo = repo
        self.outcomes = outcomes or {}
        self.calls: list[int] = []
        self.busy = self.peak = 0
        self.block: asyncio.Event | None = None

    async def process(self, original_id: int) -> Cloud115Original:
        self.calls.append(original_id)
        self.busy += 1
        self.peak = max(self.peak, self.busy)
        try:
            await self.repo.cloud115_change_original(original_id, status=Cloud115OriginalStatus.WORKING)
            await (self.block.wait() if self.block is not None else asyncio.sleep(0))
            outcome = queue.pop(0) if (queue := self.outcomes.get(original_id)) else Cloud115OriginalStatus.VERIFIED
            if isinstance(outcome, Exception):
                raise outcome
            if isinstance(outcome, Cloud115OriginalProblem):
                return await self.repo.cloud115_change_original(
                    original_id, status=Cloud115OriginalStatus.PROBLEM, problem=outcome
                )
            return await self.repo.cloud115_change_original(
                original_id, status=outcome, pack_size=100, uploaded_at=datetime.now(UTC)
            )
        finally:
            self.busy -= 1


def _runner(
    repo: Repository,
    repacker: FakeRepacker,
    *,
    parallel: int = 3,
    daily: int = 0,
    count: int | None = None,
    levels: Mapping[str, int] | None = None,
    blocked: Callable[[], Awaitable[bool]] | None = None,
) -> RepackRunner:
    async def tune() -> None:
        pass

    async def progress(_report: RepackReport, _busy: int) -> None:
        pass

    async def sleep(_seconds: float) -> None:
        await asyncio.sleep(0)

    limits = RunnerLimits(parallel=parallel, daily_bytes=daily, count=count, levels=levels or {})
    return RepackRunner(
        repo,
        repacker,  # type: ignore[arg-type]
        limits,
        tune=tune,
        progress=progress,
        blocked=blocked,
        sleep=sleep,
    )


async def _statuses(repo: Repository) -> dict[Cloud115OriginalStatus, int]:
    return (await repo.cloud115_original_totals()).counts


@pytest.mark.asyncio
async def test_everything_is_done_in_parallel(repo: Repository) -> None:
    await _seed(repo, 7)
    repacker = FakeRepacker(repo, {2: [Cloud115OriginalProblem.NO_VIDEO]})
    report = await _runner(repo, repacker).run()
    assert sorted(repacker.calls) == list(range(1, 8)) and repacker.peak == 3
    assert report.done == {Cloud115OriginalStatus.VERIFIED: 6, Cloud115OriginalStatus.PROBLEM: 1}
    assert (report.uploaded, report.stopped) == (600, None)
    assert report.problems == {Cloud115OriginalProblem.NO_VIDEO: 1}


@pytest.mark.asyncio
async def test_trial_run_stops_after_a_few(repo: Repository) -> None:
    await _seed(repo, 7)
    repacker = FakeRepacker(repo, {1: [Cloud115OriginalProblem.NO_VIDEO]})
    report = await _runner(repo, repacker, count=3).run()
    assert report.done.total() == 3 and (await _statuses(repo))[Cloud115OriginalStatus.PENDING] == 4


@pytest.mark.parametrize(
    ("error", "stopped"),
    [
        pytest.param(LoginLost("登录失效"), StopReason.LOGIN_LOST, id="登录失效"),
        pytest.param(Throttled("太频繁"), StopReason.THROTTLED, id="风控"),
    ],
)
@pytest.mark.asyncio
async def test_account_trouble_stops_everything(repo: Repository, error: Cloud115Error, stopped: StopReason) -> None:
    await _seed(repo, 9)
    repacker = FakeRepacker(repo, {1: [error]})
    report = await _runner(repo, repacker).run()
    assert report.stopped is stopped and len(repacker.calls) <= 5
    assert (await _statuses(repo))[Cloud115OriginalStatus.WORKING] >= 1


@pytest.mark.asyncio
async def test_five_refusals_in_a_row_stop(repo: Repository) -> None:
    await _seed(repo, 12)
    refused = {index: [Cloud115OriginalProblem.BAD_DOWNLOAD] for index in range(1, 13)}
    report = await _runner(repo, FakeRepacker(repo, refused), parallel=1).run()  # type: ignore[arg-type]
    assert report.stopped is StopReason.TOO_MANY_REJECTED
    assert report.done == {Cloud115OriginalStatus.PROBLEM: module.MAX_REFUSED}


@pytest.fixture
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "OFFLINE_WAIT_S", 0.02)
    monkeypatch.setattr(module, "_CAP_CHECK_S", 0.02)


@pytest.mark.usefixtures("no_waiting")
@pytest.mark.asyncio
async def test_offline_waits_then_continues(repo: Repository) -> None:
    await _seed(repo, 3)
    repacker = FakeRepacker(repo, {1: [Unreachable("断网"), Unreachable("断网")]})
    report = await _runner(repo, repacker, count=3).run()
    assert report.stopped is None and report.done == {Cloud115OriginalStatus.VERIFIED: 3}


@pytest.mark.usefixtures("no_waiting")
@pytest.mark.asyncio
async def test_offline_too_long_stops(repo: Repository) -> None:
    await _seed(repo, 1)
    offline: list[Outcome] = [Unreachable("断网") for _ in range(50)]
    repacker = FakeRepacker(repo, {1: offline})
    report = await _runner(repo, repacker).run()
    assert report.stopped is StopReason.UNREACHABLE and len(repacker.calls) == module.OFFLINE_TRIES + 1


@pytest.mark.usefixtures("no_waiting")
@pytest.mark.asyncio
async def test_daily_cap_waits(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    await _seed(repo, 4)
    repacker = FakeRepacker(repo)
    task = asyncio.create_task(_runner(repo, repacker, parallel=1, daily=200).run())
    for _ in range(2000):  # (fork) 机器忙时 0.3 秒不一定够做完两个
        if len(repacker.calls) == 2:
            break
        await asyncio.sleep(0.005)
    await asyncio.sleep(0.1)
    assert len(repacker.calls) == 2 and not task.done()

    async def nothing(_since: datetime) -> int:
        return 0

    monkeypatch.setattr(repo, "cloud115_uploaded_since", nothing)
    assert (await asyncio.wait_for(task, LOAD_TOLERANT_TIMEOUT)).done == {Cloud115OriginalStatus.VERIFIED: 4}


@pytest.mark.usefixtures("no_waiting")
@pytest.mark.asyncio
async def test_waits_while_transcoding_is_behind(repo: Repository) -> None:
    await _seed(repo, 3)
    repacker = FakeRepacker(repo)

    async def blocked() -> bool:
        return len(repacker.calls) == 2

    runner = _runner(repo, repacker, parallel=1, blocked=blocked)
    task = asyncio.create_task(runner.run())
    for _ in range(2000):
        if runner.blocked:
            break
        await asyncio.sleep(0.005)
    assert len(repacker.calls) == 2 and runner.blocked and not task.done()

    repacker.calls.clear()
    assert (await asyncio.wait_for(task, 5)).done == {Cloud115OriginalStatus.VERIFIED: 3}
    assert not runner.blocked


@pytest.mark.asyncio
async def test_better_sources_go_first(repo: Repository) -> None:
    await _seed(repo, 4, versions=["去水印", "登记表里没有的", "官方", "官方"])
    waiting = await repo.cloud115_next_originals(9)
    assert [row.version for row in waiting] == ["去水印", "登记表里没有的", "官方", "官方"]  # 没给级别时按番号
    # 做了一半的不等级别高的
    await repo.cloud115_change_original(waiting[1].id or 0, status=Cloud115OriginalStatus.WORKING)
    repacker = FakeRepacker(repo)

    await _runner(repo, repacker, parallel=1, levels={"官方": 0, "去水印": 2}).run()

    assert repacker.calls == [waiting[i].id for i in (1, 2, 3, 0)]


@pytest.mark.asyncio
async def test_cancel_keeps_unfinished_rows(repo: Repository) -> None:
    await _seed(repo, 5)
    repacker = FakeRepacker(repo)
    repacker.block = asyncio.Event()
    task = asyncio.create_task(_runner(repo, repacker).run())

    async def three_working() -> bool:
        assert not task.done(), task.result()
        return (await _statuses(repo)).get(Cloud115OriginalStatus.WORKING) == 3

    await wait_until(three_working)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert repacker.busy == 0
    assert await _statuses(repo) == {Cloud115OriginalStatus.WORKING: 3, Cloud115OriginalStatus.PENDING: 2}
    assert [row.status for row in await repo.cloud115_next_originals(3)] == [Cloud115OriginalStatus.WORKING] * 3


@pytest.mark.asyncio
async def test_unexpected_failure_is_not_swallowed(repo: Repository) -> None:
    await _seed(repo, 3)
    with pytest.raises(OSError, match="磁盘满"):
        await _runner(repo, FakeRepacker(repo, {1: [OSError("磁盘满")]})).run()


@pytest.mark.parametrize(
    ("first", "sizes", "started"),
    [
        pytest.param(60, [50, 10], [], id="大的排前面时小的不插队"),
        pytest.param(60, [40, 10], [40], id="放得下的先走"),
    ],
)
@pytest.mark.asyncio
async def test_space_is_first_come_first_served(first: int, sizes: list[int], started: list[int]) -> None:
    budget = SpaceBudget(100)
    entered: list[int] = []

    async def use(size: int, until: asyncio.Event) -> None:
        async with budget.reserve(size):
            entered.append(size)
            await until.wait()

    done = asyncio.Event()
    make: Callable[[int], asyncio.Task[None]] = lambda size: asyncio.create_task(use(size, done))  # noqa: E731
    async with budget.reserve(first) as share:
        tasks = [make(size) for size in sizes]
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert entered == started
        share.shrink(10)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert entered == sizes
    done.set()
    await asyncio.gather(*tasks)
    assert budget.used == 0
    with pytest.raises(ValueError, match="名额"):
        async with budget.reserve(101):
            pass


@pytest.mark.asyncio
async def test_file_in_use_skips_only_that_one(repo: Repository) -> None:
    """(fork, Q253) Windows 上文件或文件夹正被别的程序占用 (拒绝访问): 只让这一份这次跳过, 别的照做, 服务不停."""
    await _seed(repo, 3)
    repacker = FakeRepacker(repo, {1: [PermissionError(13, "拒绝访问")]})
    failure: BaseException | None = None
    try:
        report = await _runner(repo, repacker).run()
    except PermissionError as exc:
        failure, report = exc, RepackReport()
    assert failure is None
    assert repacker.calls.count(1) == 1
    assert report.done == {Cloud115OriginalStatus.VERIFIED: 2}
    assert (report.in_use, report.stopped) == (1, None)
