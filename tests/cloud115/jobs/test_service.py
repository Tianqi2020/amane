"""排队: 先后、暂停与继续、取消、自动排弃置包、自己停下与接着做."""

from __future__ import annotations

import asyncio
import errno
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
from structlog.testing import capture_logs

from amane.cloud115.api import LoginLost
from amane.cloud115.jobs.records import JobContext, JobTrouble, JobWaits
from amane.cloud115.session_store import load_session
from amane.cloud115.stops import Cloud115PauseReason, local_limit
from amane.db.cloud115_models import Cloud115Job, Cloud115JobKind, Cloud115JobProblem, Cloud115JobStatus

from .bench import until

if TYPE_CHECKING:
    from .bench import JobBench
    from .conftest import Film

pytestmark = pytest.mark.asyncio(loop_scope="function")


class Work:
    """记下做了哪几件; ``hold`` 时停在里面等放行."""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.stopped: list[str] = []
        self.errors: dict[str, list[Exception]] = {}
        self.go = asyncio.Event()
        self.go.set()

    async def __call__(self, job: Cloud115Job, ctx: JobContext) -> None:
        self.started.append(job.number)
        ctx.work.mkdir(parents=True, exist_ok=True)
        (ctx.work / "半截").write_bytes(b"1")
        if waiting := self.errors.get(job.number):
            raise waiting.pop(0)
        try:
            await self.go.wait()
        except asyncio.CancelledError:
            self.stopped.append(job.number)
            raise


@pytest_asyncio.fixture
async def work(bench: JobBench) -> Work:
    made = Work()
    bench.service = bench.make(workers=dict.fromkeys(Cloud115JobKind, made))
    await bench.scan()
    return made


async def _add(bench: JobBench, number: str, kind: Cloud115JobKind = Cloud115JobKind.FETCH) -> Cloud115Job:
    return await bench.service.add(Cloud115Job(kind=kind, number=number, match_key=number))


async def _status(bench: JobBench, job: Cloud115Job) -> Cloud115JobStatus:
    row = await bench.repo.cloud115_job(job.id or 0)
    assert row is not None
    return row.status


async def test_what_the_user_asked_for_goes_first(bench: JobBench, work: Work) -> None:
    for index in range(6):
        await _add(bench, f"UP-00{index}", Cloud115JobKind.UPLOAD)
    await _add(bench, "GET-001")
    await _add(bench, "BACK-001", Cloud115JobKind.UNDISCARD)

    bench.service.start()
    await until(lambda: len(work.started) == 8)

    assert work.started[:4] == ["BACK-001", "GET-001", "UP-000", "UP-001"]


async def test_the_same_thing_is_queued_once(bench: JobBench, work: Work) -> None:
    first, again = await _add(bench, "ABC-001"), await _add(bench, "ABC-001")
    other = await _add(bench, "ABC-001", Cloud115JobKind.UPLOAD)
    assert first.id == again.id != other.id

    assert (await bench.settled(first)).status == Cloud115JobStatus.DONE
    assert (await _add(bench, "ABC-001")).id not in (first.id, other.id)


async def test_pause_keeps_the_work_and_resume_goes_on(bench: JobBench, work: Work) -> None:
    work.go.clear()
    job = await _add(bench, "ABC-001")
    bench.service.start()
    await until(lambda: work.started)

    await bench.service.pause()

    assert work.stopped == ["ABC-001"]
    assert await _status(bench, job) == Cloud115JobStatus.WORKING
    assert (bench.data_dir / "amane-transfer" / str(job.id) / "半截").is_file()
    await bench.service.aclose()
    bench.service = bench.make(workers=dict.fromkeys(Cloud115JobKind, work))  # 重启后还是停着
    bench.service.start()
    await asyncio.sleep(0.05)
    assert work.started == ["ABC-001"]
    work.go.set()
    await bench.service.resume()
    assert (await bench.settled(job)).status == Cloud115JobStatus.DONE
    await until(lambda: not (bench.data_dir / "amane-transfer" / str(job.id)).exists())


async def test_canceled_jobs_stop_and_leave_nothing(bench: JobBench, work: Work) -> None:
    work.go.clear()
    job, other = await _add(bench, "ABC-001"), await _add(bench, "ABC-002")
    bench.service.start()
    await until(lambda: len(work.started) == 2)
    assert job.id is not None

    assert await bench.service.cancel(job.id)

    assert work.stopped == ["ABC-001"]
    assert not (bench.data_dir / "amane-transfer" / str(job.id)).exists()
    assert not await bench.service.cancel(job.id)
    work.go.set()
    assert (await bench.settled(other)).status == Cloud115JobStatus.DONE
    assert await _status(bench, job) == Cloud115JobStatus.CANCELED
    with capture_logs() as logs:
        assert await bench.service.retry(job.id)
    [line] = [r for r in logs if r["event"] == "cloud115 job retry requested"]
    assert (line["job"], line["previous_status"]) == (job.id, Cloud115JobStatus.CANCELED)
    assert (await bench.settled(job)).status == Cloud115JobStatus.DONE
    assert not await bench.service.retry(job.id)


async def test_waiting_jobs_come_back_by_themselves(bench: JobBench, work: Work) -> None:
    work.errors["ABC-001"] = [JobWaits(Cloud115JobProblem.BUSY, "等一下", minutes=0)]
    work.errors["ABC-002"] = [JobTrouble(Cloud115JobProblem.GONE, "没了")]
    waits, stuck = await _add(bench, "ABC-001"), await _add(bench, "ABC-002")

    bench.service.start()
    await until(lambda: work.started.count("ABC-001") == 2)

    assert (await bench.settled(waits)).status == Cloud115JobStatus.DONE
    row = await bench.settled(stuck)
    assert (row.status, row.problem, row.detail) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.GONE, "没了")
    assert work.started.count("ABC-002") == 1


@pytest.mark.parametrize(
    ("error", "reason", "logged_in"),
    [(LoginLost("登录过期"), "login_lost", False), (RuntimeError("坏了"), "failed", True)],
)
async def test_trouble_with_115_stops_everything_until_the_user_goes_on(
    bench: JobBench, work: Work, error: Exception, reason: str, logged_in: bool
) -> None:
    work.errors["ABC-001"] = [error]
    job = await _add(bench, "ABC-001")

    assert (await bench.settled(job)).status == Cloud115JobStatus.WORKING

    state = await bench.repo.cloud115_job_state()
    assert (state.paused, state.stopped) == (True, reason)
    assert [alert.key for alert in bench.alerts.items()] == ["cloud115_transfer_stopped"]
    assert (load_session(bench.data_dir) is not None) is logged_in
    bench.login()
    await bench.service.resume()
    assert (await bench.settled(job)).status == Cloud115JobStatus.DONE
    assert list(bench.alerts.items()) == []


async def test_nothing_runs_while_115_is_being_scanned(bench: JobBench, work: Work) -> None:
    work.go.clear()
    job = await _add(bench, "ABC-001")
    bench.service.start()
    await until(lambda: work.started)

    async with bench.hub.quiet():
        assert work.stopped == ["ABC-001"]
        await _add(bench, "ABC-002")
        await asyncio.sleep(0.05)
        assert work.started == ["ABC-001"]
        work.go.set()

    assert (await bench.settled(job)).status == Cloud115JobStatus.DONE


async def test_discards_are_queued_once_when_the_setting_is_on(film: Film) -> None:
    bench = film.bench
    await film.discard()
    bench.service.start()
    await asyncio.sleep(0.05)
    assert await bench.repo.cloud115_job_counts() == {}

    bench.change(upload_discards=True)
    await until(lambda: len(bench.on_cloud()) == 3)
    await until(lambda: not bench.service.live)
    assert await bench.repo.cloud115_job_counts() == {Cloud115JobStatus.DONE: 1}

    await asyncio.sleep(0.05)
    assert await bench.repo.cloud115_job_counts() == {Cloud115JobStatus.DONE: 1}


async def test_a_canceled_discard_is_not_queued_again_until_discarded_anew(film: Film) -> None:
    bench = film.bench
    await film.discard()
    job = await bench.queue_upload(film.id)
    assert job.id is not None and await bench.service.cancel(job.id)
    bench.change(upload_discards=True)

    bench.service.start()
    await asyncio.sleep(0.05)

    assert await bench.repo.cloud115_job_counts() == {Cloud115JobStatus.CANCELED: 1}


async def test_stopping_by_itself_is_logged_once(bench: JobBench, work: Work) -> None:
    work.errors["ABC-001"] = [LoginLost("登录过期")]
    job = await _add(bench, "ABC-001")

    with capture_logs() as logs:
        await bench.settled(job)
        await asyncio.sleep(0.1)  # 停着的几轮不再记

    [stopped] = [entry for entry in logs if entry["event"] == "cloud115 transfers stopped"]
    assert (stopped["log_level"], stopped["reason"], stopped["detail"]) == ("warning", "login_lost", "登录过期")


async def test_nothing_is_logged_when_the_user_already_paused(bench: JobBench) -> None:
    await bench.service.pause()

    with capture_logs() as logs:
        await bench.service._stop(Cloud115PauseReason.FAILED, "x")

    assert logs == []


async def test_a_busy_file_only_delays_its_own_job(bench: JobBench, work: Work) -> None:
    work.errors["ABC-001"] = [PermissionError(13, "拒绝访问", "占着的.mp4")]
    job = await _add(bench, "ABC-001")
    other = await _add(bench, "ABC-002")

    job = await bench.settled(job)

    assert (job.status, job.problem) == (Cloud115JobStatus.WAITING, Cloud115JobProblem.NO_FOLDER)
    assert "占着的.mp4" in (job.detail or "") and job.wait_until is not None
    assert (await bench.settled(other)).status == Cloud115JobStatus.DONE
    assert not (await bench.repo.cloud115_job_state()).paused


@pytest.mark.parametrize(
    "error",
    [OSError(errno.EINVAL, "参数错误", "坏掉的.mp4"), FileNotFoundError(errno.ENOENT, "找不到文件", "坏掉的.mp4")],
    ids=["读写错误", "文件没了"],
)
async def test_any_file_error_only_delays_its_own_job(bench: JobBench, work: Work, error: OSError) -> None:
    work.errors["ABC-001"] = [error]
    job = await _add(bench, "ABC-001")
    other = await _add(bench, "ABC-002")

    job = await bench.settled(job)

    assert (job.status, job.problem) == (Cloud115JobStatus.WAITING, Cloud115JobProblem.NO_FOLDER), job.detail
    assert "坏掉的.mp4" in (job.detail or "") and job.wait_until is not None
    assert (await bench.settled(other)).status == Cloud115JobStatus.DONE
    assert not (await bench.repo.cloud115_job_state()).paused


def _busy() -> PermissionError:
    return PermissionError(13, "拒绝访问", "占着的.mp4")


async def _blocked_long_ago(bench: JobBench) -> Cloud115Job:
    """挡住过一次、记下的时刻是一天多以前, 现在停在等待."""
    job = await bench.settled(await _add(bench, "ABC-001"))
    assert job.id is not None and job.status == Cloud115JobStatus.WAITING
    long_ago = (datetime.now(UTC) - timedelta(hours=25)).isoformat()
    return await bench.repo.cloud115_change_job(job.id, plan={**job.plan, "blocked_since": long_ago})


async def _again(bench: JobBench, work: Work, job: Cloud115Job) -> Cloud115Job:
    """等待到点, 再做一次."""
    assert job.id is not None
    before = len(work.started)
    await bench.repo.cloud115_change_job(job.id, wait_until=datetime.now(UTC) - timedelta(seconds=1))
    bench.service.wake()
    await until(lambda: len(work.started) > before)
    return await bench.settled(job)


async def test_a_file_that_stays_blocked_becomes_a_problem(bench: JobBench, work: Work) -> None:
    work.errors["ABC-001"] = [_busy() for _ in range(3)]
    job = await _blocked_long_ago(bench)

    job = await _again(bench, work, job)  # 停机一天后: 试得不够多, 还不放弃
    assert job.status == Cloud115JobStatus.WAITING
    job = await _again(bench, work, job)

    assert (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.NO_FOLDER)
    assert job.plan["blocked_since"] is None
    assert not list(bench.data_dir.rglob("半截"))


async def test_retrying_starts_the_blocked_time_over(bench: JobBench, work: Work) -> None:
    work.errors["ABC-001"] = [_busy() for _ in range(2)]
    job = await _blocked_long_ago(bench)
    assert job.id is not None and await bench.service.cancel(job.id)

    assert await bench.service.retry(job.id)
    job = await bench.settled(job)

    assert job.status == Cloud115JobStatus.WAITING
    since = datetime.fromisoformat(str(job.plan["blocked_since"]))
    assert datetime.now(UTC) - since < timedelta(hours=1)


async def test_another_problem_clears_the_blocked_time(bench: JobBench, work: Work) -> None:
    work.errors["ABC-001"] = [_busy(), JobTrouble(Cloud115JobProblem.GONE, "没了")]
    job = await _blocked_long_ago(bench)

    job = await _again(bench, work, job)

    assert (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.GONE)
    assert job.plan["blocked_since"] is None


async def test_files_vanishing_while_counting_space_are_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "amane-transfer"
    work.mkdir()
    (work / "gone").write_bytes(b"1")
    real = Path.is_file

    def vanishing(path: Path) -> bool:
        found = real(path)
        if path.name == "gone":
            path.unlink()
        return found

    monkeypatch.setattr(Path, "is_file", vanishing)

    assert local_limit(work, 100) == 100
