"""常驻服务: 排队的先后, 什么时候让出显卡, 出了问题怎么停. 转码本身由假的代替."""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
from structlog.testing import capture_logs

from amane.app.alerts import AlertBoard
from amane.concurrency import detached
from amane.concurrency.detached import Stalled
from amane.config import HotSettings
from amane.config.manager import NfoLlmProvider
from amane.db.cloud115_models import Cloud115Job, Cloud115JobKind, Cloud115JobStatus
from amane.db.models import TaskStatus, TaskType
from amane.db.transcode_models import (
    TranscodeJob,
    TranscodeOrigin,
    TranscodeProblem,
    TranscodeStatus,
    TranscodeStep,
    TranscodeVerdict,
)
from amane.library.presence import RootState
from amane.llm.local_turn import local_model_turn
from amane.transcode import process, runner
from amane.transcode import service as service_module
from amane.transcode.compare import Outcome, library_score
from amane.transcode.encoder import Tools
from amane.transcode.gpu import GpuTurn
from amane.transcode.intake import TAKEN_FOLDER
from amane.transcode.process import ToolFailed
from amane.transcode.records import Compared, TranscodePlan, TranscodeTrouble, plan_of
from amane.transcode.runner import Hung, Progress, Source, Transcoder
from amane.transcode.service import WORK_FOLDER, TranscodePhase, TranscodeService, TranscodeStop, in_hours
from amane.transcode.sources import fetched_jobs

from .conftest import Unkillable, stuck_stat

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable, MutableMapping

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

_GB = 1024**3


class FakeOllama:
    def __init__(self) -> None:
        self.models: list[str] | None = []
        self.unloaded: list[str] = []

    async def loaded_models(self) -> list[str] | None:
        return self.models

    async def unload(self, model: str) -> None:
        self.unloaded.append(model)
        self.models = []


@dataclass
class Work:
    """假的转码: 记下做了哪些, 可以停在途中或失败."""

    done: list[str] = field(default_factory=list)
    started: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    fails: dict[str, Exception] = field(default_factory=dict)
    given: dict[str, object] = field(default_factory=dict)
    """服务造 ``Transcoder`` 时另外给的参数."""

    def make(self, *, repo: Repository, work: Path, progress: Progress, tools: Tools, **rest: object) -> Transcoder:
        outer = self
        outer.given = rest

        class Fake(Transcoder):
            async def run(self, job: TranscodeJob) -> TranscodeJob:
                work.mkdir(parents=True, exist_ok=True)
                (work / "000000000.chunk").write_bytes(b"x")
                outer.started.set()
                await outer.release.wait()
                if (error := outer.fails.pop(Path(job.source).stem, None)) is not None:
                    raise error
                outer.done.append(Path(job.source).stem)
                return await repo.change_transcode_job(job.id or 0, step=TranscodeStep.PLACED, output_size=1)

        config, output = HotSettings().transcode, work.parents[1]
        return Fake(repo=repo, tools=tools, config=config, output=output, work=work, progress=progress)


class Counted(TranscodeService):
    """记着检查过几遍, 测试据此等它, 不靠固定的时间."""

    rounds = 0

    async def _step(self) -> bool:
        try:
            return await super()._step()
        finally:
            self.rounds += 1


@dataclass
class Bench:
    repo: Repository
    hot: HotSettings
    service: Counted
    work: Work
    ollama: FakeOllama
    alerts: AlertBoard
    output: Path
    memory: list[int]
    now: list[datetime]
    model_clock: list[float]

    async def add(self, *names: str) -> list[TranscodeJob]:
        jobs = [
            TranscodeJob(
                origin=TranscodeOrigin.PICKED, number=name, source=f"/in/{name}.mp4", source_size=1, source_mtime_ns=1
            )
            for name in names
        ]
        return await self.service.add(jobs)

    async def status(self, job: TranscodeJob) -> TranscodeJob:
        row = await self.repo.transcode_job(job.id or 0)
        assert row is not None
        return row

    async def until(self, check: Callable[[], object], what: str) -> None:
        for _ in range(2000):
            if check():
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"没有等到: {what}")

    async def looked(self) -> None:
        """等它再从头到尾检查一遍. 正在转码时等不到."""
        wanted = self.service.rounds + 2  # 正在检查的那一遍可能已经过了要看的地方
        self.service.wake()
        await self.until(lambda: self.service.rounds >= wanted, "再检查一遍")

    async def settled(self, job: TranscodeJob, status: TranscodeStatus) -> TranscodeJob:
        for _ in range(2000):
            row = await self.status(job)
            if row.status == status:
                return row
            await asyncio.sleep(0.01)
        raise AssertionError(f"状态是 {row.status} ({row.detail}), 不是 {status}")


@pytest_asyncio.fixture(loop_scope="function")
async def bench(repo: Repository, tmp_path: Path, model_clock: list[float]):
    output = tmp_path / "out"
    output.mkdir()
    hot = HotSettings.model_validate(
        {"transcode": {"output_folder": str(output)}, "llm": {"enabled": True, "base_url": "http://127.0.0.1:1/v1"}}
    )
    ollama, work, alerts = FakeOllama(), Work(), AlertBoard()
    memory, now = [64 * _GB], [datetime(2026, 1, 1, 12, tzinfo=UTC)]

    async def tools() -> Tools:
        return Tools(Path("ffmpeg"), Path("ffprobe"))

    service = Counted(
        repo,
        lambda: hot,
        tmp_path,
        alerts=alerts,
        gpu=GpuTurn(repo, lambda: hot, ollama_factory=lambda _url: ollama),
        find_tools=tools,
        make_transcoder=work.make,
        memory=lambda: memory[0],
        clock=lambda: now[0],
        poll=0.02,
        look_every=0.02,
    )
    service.start()
    yield Bench(repo, hot, service, work, ollama, alerts, output, memory, now, model_clock)
    await service.aclose()


async def test_does_them_one_by_one_the_urgent_first(bench: Bench) -> None:
    first, second, third = await bench.add("AAA-001", "BBB-002", "CCC-003")
    await bench.work.started.wait()
    await bench.repo.top_transcode_job(third.id or 0)
    bench.work.release.set()
    for job in (first, second, third):
        row = await bench.settled(job, TranscodeStatus.DONE)
        assert (row.step, row.verdict) == (TranscodeStep.FINISHED, TranscodeVerdict.ABSENT)
    assert bench.work.done == ["AAA-001", "CCC-003", "BBB-002"]
    assert not list((bench.output / WORK_FOLDER).iterdir())
    await bench.until(lambda: bench.service.phase is TranscodePhase.IDLE, "空闲")


async def test_yields_to_a_model_request_and_continues(bench: Bench) -> None:
    [job] = await bench.add("AAA-001")
    await bench.work.started.wait()
    sent: list[bool] = []
    answered = asyncio.Event()

    async def request() -> None:
        async with local_model_turn().using():
            sent.append(bench.service.busy)
            await answered.wait()

    asking = asyncio.create_task(request())
    await bench.until(lambda: sent, "请求发出")
    assert sent == [False], "转码停下以后请求才发出去"
    await bench.until(lambda: bench.service.phase is TranscodePhase.GPU_BUSY, "让出显卡")
    assert (await bench.status(job)).status == TranscodeStatus.WORKING
    assert (bench.output / WORK_FOLDER / str(job.id) / "000000000.chunk").exists(), "做了一半的要留着"

    bench.ollama.models = ["big"]
    bench.work.release.set()
    await bench.looked()
    assert bench.work.done == []
    answered.set()
    await asking
    await bench.looked()
    assert bench.work.done == [], "刚用过, 再等一会"
    bench.model_clock[0] += 181
    await bench.settled(job, TranscodeStatus.DONE)
    assert bench.ollama.unloaded == ["big"], "轮到转码时先卸载翻译模型"
    await bench.until(lambda: not local_model_turn().taken, "做完以后归还显卡")  # 先记下做完, 再归还


@pytest.mark.parametrize("running", [False, True], ids=["排队", "在跑"])
@pytest.mark.parametrize("kind", [TaskType.SCRAPE, TaskType.ACTOR_SCRAPE])
async def test_does_not_wait_for_tasks_that_are_not_using_the_model(
    bench: Bench, kind: TaskType, running: bool
) -> None:
    await bench.repo.create_task(kind, {})
    if running:
        assert await bench.repo.claim_next_task() is not None
    bench.work.release.set()
    [job] = await bench.add("AAA-001")
    await bench.settled(job, TranscodeStatus.DONE)
    assert bench.work.given["library_score"] is library_score


_LOCAL = "http://127.0.0.1:11434/v1"
_ONLINE = "https://model.example/v1"


@pytest.mark.parametrize(
    ("allowed", "llm", "nfo", "yields"),
    [
        (True, (True, _LOCAL), None, True),
        (False, (True, _LOCAL), None, False),
        (True, (True, _ONLINE), None, False),
        (True, (False, _LOCAL), None, False),
        (True, (False, _ONLINE), (True, "api", _LOCAL), True),
        (True, (False, _ONLINE), (True, "claude_cli", _LOCAL), False),
        (True, (False, _ONLINE), (True, "api", _ONLINE), False),
    ],
    ids=["本机翻译", "不许调模型", "在线翻译", "翻译关着", "本机裁决", "裁决走命令行", "在线裁决"],
)
async def test_yields_to_a_recompute_that_calls_a_local_model(
    bench: Bench, allowed: bool, llm: tuple[bool, str], nfo: tuple[bool, str, str] | None, yields: bool
) -> None:
    bench.hot.llm.enabled, bench.hot.llm.base_url = llm
    if nfo is not None:
        bench.hot.nfo_import.llm_enabled = nfo[0]
        bench.hot.nfo_import.provider = NfoLlmProvider(nfo[1])
        bench.hot.nfo_import.base_url = nfo[2]
    await bench.repo.create_task(TaskType.RECOMPUTE, {"allow_model_calls": allowed})
    assert await bench.repo.claim_next_task() is not None
    bench.work.release.set()
    [job] = await bench.add("AAA-001")
    if yields:
        await bench.until(lambda: bench.service.phase is TranscodePhase.GPU_BUSY, "等重算")
        assert (await bench.status(job)).status == TranscodeStatus.PENDING
    else:
        await bench.settled(job, TranscodeStatus.DONE)


async def test_a_local_request_counts_even_with_translation_off(bench: Bench) -> None:
    bench.hot.llm.enabled = False
    async with local_model_turn().using():
        assert await bench.service.gpu.taken()


@pytest.mark.parametrize("how", ["pauses", "cancels"])
async def test_stopped_while_the_gpu_was_being_cleared(bench: Bench, monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    claim = bench.service.gpu.claim
    claimed, go_on = asyncio.Event(), asyncio.Event()

    async def slow() -> bool:
        taken = await claim()
        claimed.set()
        await go_on.wait()
        return taken

    monkeypatch.setattr(bench.service.gpu, "claim", slow)
    [job] = await bench.add("AAA-001")
    await asyncio.wait_for(claimed.wait(), 5)
    if how == "pauses":
        await bench.service.pause()
    else:
        assert await bench.service.cancel(job.id or 0)
    go_on.set()
    await bench.until(lambda: not local_model_turn().taken, "归还显卡")
    await bench.looked()
    assert not bench.work.started.is_set()
    expected = TranscodeStatus.PENDING if how == "pauses" else TranscodeStatus.CANCELED
    assert (await bench.status(job)).status == expected


async def test_gives_the_gpu_back_when_the_model_cannot_be_unloaded(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refuses(_model: str) -> None:
        raise OSError("拒绝")

    await bench.service.aclose()
    monkeypatch.setattr(bench.ollama, "unload", refuses)
    bench.ollama.models = ["big"]
    assert not await bench.service.gpu.claim()
    assert not local_model_turn().taken


@pytest.mark.parametrize("how", ["closes", "pauses", "fails"])
async def test_gives_the_gpu_back_however_it_stops(bench: Bench, how: str) -> None:
    if how == "fails":
        bench.work.fails["AAA-001"] = RuntimeError("bug")
    [job] = await bench.add("AAA-001")
    await bench.work.started.wait()
    assert local_model_turn().taken
    if how == "closes":
        await bench.service.aclose()
    elif how == "pauses":
        await bench.service.pause()
    else:
        bench.work.release.set()
        await bench.until(lambda: bench.alerts.items(), "告警")
    # 暂停在转码停下时就返回, 归还紧随其后
    await bench.until(lambda: not local_model_turn().taken, "归还显卡")
    assert (await bench.status(job)).status == TranscodeStatus.WORKING


@pytest.mark.parametrize("status", [TaskStatus.QUEUED, TaskStatus.RUNNING])
async def test_running_upscales_take_the_gpu(bench: Bench, status: TaskStatus) -> None:
    await bench.repo.create_task(TaskType.UPSCALE, {})
    if status is TaskStatus.RUNNING:
        assert await bench.repo.claim_next_task() is not None
    bench.work.release.set()
    [job] = await bench.add("AAA-001")
    if status is TaskStatus.QUEUED:
        await bench.settled(job, TranscodeStatus.DONE)
    else:
        await bench.until(lambda: bench.service.phase is TranscodePhase.GPU_BUSY, "等超分")
        assert (await bench.status(job)).status == TranscodeStatus.PENDING


async def test_waits_for_hours_and_memory(bench: Bench) -> None:
    bench.hot.transcode.hours_start, bench.hot.transcode.hours_end = 1, 8
    bench.work.release.set()
    [job] = await bench.add("AAA-001")
    await bench.until(lambda: bench.service.phase is TranscodePhase.OFF_HOURS, "等到时段")
    bench.memory[0] = 2 * _GB
    bench.now[0] = datetime(2026, 1, 2, 3, tzinfo=UTC)
    await bench.until(lambda: bench.service.phase is TranscodePhase.LOW_MEMORY, "等内存")
    bench.hot.transcode.min_free_memory_gb = 1
    await bench.settled(job, TranscodeStatus.DONE)


@pytest.mark.parametrize(
    ("hour", "start", "end", "expected"),
    [(0, 0, 0, True), (5, 5, 5, True), (1, 1, 8, True), (8, 1, 8, False), (23, 22, 6, True), (6, 22, 6, False)],
)
async def test_hours(hour: int, start: int, end: int, expected: bool) -> None:
    assert in_hours(datetime(2026, 1, 1, hour, tzinfo=UTC), start, end) is expected


async def test_pause_survives_a_restart_and_cancel_removes_the_files(bench: Bench) -> None:
    [job] = await bench.add("AAA-001")
    await bench.work.started.wait()
    await bench.service.pause()
    assert not bench.service.busy and (await bench.repo.transcode_state()).paused
    assert await bench.service.cancel(job.id or 0)
    assert (await bench.status(job)).status == TranscodeStatus.CANCELED
    assert not (bench.output / WORK_FOLDER / str(job.id)).exists()
    assert not await bench.service.cancel(job.id or 0)
    await bench.service.resume()
    bench.work.release.set()
    await bench.until(lambda: bench.service.phase is TranscodePhase.IDLE, "空闲")
    assert bench.work.done == []
    assert await bench.service.retry(job.id or 0)
    await bench.settled(job, TranscodeStatus.DONE)


async def test_records_why_one_did_not_work_and_goes_on(bench: Bench) -> None:
    bench.work.fails = {"BBB-002": TranscodeTrouble(TranscodeProblem.MISMATCH, "少了 3 帧")}
    broken, fine = await bench.add("BBB-002", "DDD-004")
    bench.work.release.set()
    await bench.settled(fine, TranscodeStatus.DONE)
    broken = await bench.status(broken)
    assert (broken.status, broken.detail) == (TranscodeStatus.PROBLEM, "少了 3 帧")


@pytest.mark.parametrize("case", ["fine", "no_restart", "source_changed", "output_changed", "replaced"])
async def test_a_finished_one_starts_over(bench: Bench, tmp_path: Path, case: str) -> None:
    source, output = tmp_path / "AAA-001.mkv", bench.output / "AAA-001" / "AAA-001.mkv"
    output.parent.mkdir()
    source.write_bytes(b"original")
    output.write_bytes(b"small")
    row = TranscodeJob(
        origin=TranscodeOrigin.PICKED,
        status=TranscodeStatus.DONE,
        step=TranscodeStep.FINISHED,
        number="AAA-001",
        source=str(source),
        source_size=8 if case != "source_changed" else 9,
        source_mtime_ns=source.stat().st_mtime_ns,
        output=str(output),
        output_size=5 if case != "output_changed" else 6,
        verdict=TranscodeVerdict.WORSE,
        replaced_at=datetime.now(UTC) if case == "replaced" else None,
        plan=TranscodePlan(cq=27, scores=[93.0], trials=[]).model_dump(mode="json"),
    )
    await bench.service.pause()
    [job] = await bench.repo.add_transcode_jobs([row])
    with capture_logs() as logs:
        assert await bench.service.retry(job.id or 0, restart=case != "no_restart") is (case == "fine")
    job = await bench.status(job)
    assert output.exists() is (case != "fine")
    assert _removed_copies(logs) == ([(job.id, str(output), 5, "retry_from_scratch")] if case == "fine" else [])
    if case == "fine":
        assert (job.status, job.step, job.output, job.verdict) == ("pending", "new", None, None)
        assert plan_of(job).score is None
    else:
        assert (job.status, job.verdict) == ("done", "worse")


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (OSError(28, "硬盘满了"), TranscodeStop.DISK_FULL),
        (RuntimeError("bug"), TranscodeStop.FAILED),
        (TranscodeTrouble(TranscodeProblem.ENCODE_FAILED, "no gpu"), TranscodeStop.NO_ENCODER),
    ],
)
async def test_a_shared_problem_stops_everything(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, error: Exception, reason: TranscodeStop
) -> None:
    async def broken(_ffmpeg: Path) -> None:
        raise ToolFailed("No capable devices found")

    monkeypatch.setattr(service_module, "try_out", broken)
    bench.work.fails["AAA-001"] = error
    bench.work.release.set()
    [first, second] = await bench.add("AAA-001", "BBB-002")
    await bench.until(lambda: bench.alerts.items(), "告警")
    state = await bench.repo.transcode_state()
    assert state.paused and state.stopped == reason.value and state.error
    assert (await bench.status(first)).status == TranscodeStatus.WORKING, "问题解决后接着做"
    assert (await bench.status(second)).status == TranscodeStatus.PENDING

    await bench.service.resume()
    await bench.settled(second, TranscodeStatus.DONE)
    assert not bench.alerts.items()


async def test_the_output_folder_must_be_outside_libraries(bench: Bench) -> None:
    library = bench.output.parent
    await bench.repo.create_library("lib", str(library))
    await bench.add("AAA-001")
    await bench.until(lambda: bench.alerts.items(), "告警")
    state = await bench.repo.transcode_state()
    assert state.stopped == TranscodeStop.BAD_FOLDER.value and "媒体库" in (state.error or "")


async def test_nothing_happens_without_a_folder(bench: Bench) -> None:
    bench.hot.transcode.output_folder = ""
    [job] = await bench.add("AAA-001")
    await bench.until(lambda: bench.service.phase is TranscodePhase.NO_FOLDER, "没有文件夹")
    assert (await bench.status(job)).status == TranscodeStatus.PENDING
    assert not (await bench.repo.transcode_state()).paused


@pytest.mark.parametrize(
    ("auto", "asked", "transcoded", "queued"),
    [(False, False, False, 0), (False, True, False, 1), (True, False, False, 1), (True, True, True, 0)],
)
async def test_fetched_originals_queue_themselves_once(
    bench: Bench, tmp_path: Path, auto: bool, asked: bool, transcoded: bool, queued: int
) -> None:
    video, subtitle = tmp_path / "AAA-001.mp4", tmp_path / "AAA-001.srt"
    for path in (video, subtitle):
        path.write_bytes(b"12345")
    files = [{"name": path.name, "size": 5, "sha1": "AB" * 20, "local_path": str(path)} for path in (video, subtitle)]
    plan: dict[str, object] = {"files": files, "version": "DMM", "transcoded": transcoded, "transcode": asked}
    row = await bench.repo.cloud115_add_job(
        Cloud115Job(kind=Cloud115JobKind.FETCH, number="AAA-001", match_key="aaa1", plan=plan)
    )
    await bench.repo.cloud115_change_job(row.id or 0, status=Cloud115JobStatus.DONE)
    bench.hot.transcode.auto_fetched = auto
    if queued:
        await bench.until(bench.work.started.is_set, "排队并开始转")
    else:
        await bench.looked()
    jobs, total = await bench.repo.query_transcode_jobs(list(TranscodeStatus))
    assert total == queued
    if jobs:
        [job] = jobs
        assert (job.source, job.number, job.version, job.source_sha1) == (str(video), "AAA-001", "DMM", "AB" * 20)
        await bench.service.cancel(job.id or 0)
        await bench.looked()
        assert (await bench.repo.query_transcode_jobs(list(TranscodeStatus)))[1] == 1, "取消了的不再排"


@pytest.mark.parametrize(
    ("changes", "kept", "dropped"),
    [
        ({"uploaded_at": datetime(2026, 1, 1, tzinfo=UTC)}, b"new", True),
        ({}, b"new", False),
        ({"uploaded_at": datetime(2026, 1, 1, tzinfo=UTC)}, b"other film", False),
        ({"uploaded_at": datetime(2026, 1, 1, tzinfo=UTC)}, None, False),
    ],
)
async def test_the_copy_goes_after_upload_when_the_library_has_it(
    bench: Bench, tmp_path: Path, changes: dict[str, datetime], kept: bytes | None, dropped: bool
) -> None:
    """片库里的不在或大小不同时, 输出文件夹里的留着."""
    row, output = await _replaced(bench, tmp_path, kept)
    with capture_logs() as logs:
        if changes:
            await bench.repo.change_transcode_job(row.id or 0, uploaded_at=changes["uploaded_at"])

        if dropped:
            await bench.until(lambda: not output.parent.exists(), "删掉输出文件夹里的那一份")
        await bench.looked()

    assert output.exists() is not dropped
    assert _removed_copies(logs) == ([(row.id, str(output), 3, "uploaded_to_115")] if dropped else [])
    assert ((await bench.status(row)).output is None) is dropped


@pytest.mark.parametrize(("replaced", "dropped"), [(True, True), (False, False)])
async def test_the_copy_can_be_dropped_without_uploading(
    bench: Bench, tmp_path: Path, replaced: bool, dropped: bool
) -> None:
    row, output = await _replaced(bench, tmp_path, b"new", replaced=replaced)
    with capture_logs() as logs:
        assert await bench.service.drop_output(row.id or 0) is dropped
    assert _removed_copies(logs) == ([(row.id, str(output), 3, "user_drop_output")] if dropped else [])
    assert output.exists() is not dropped
    assert await bench.service.drop_output(row.id or 0) is False
    assert await bench.service.drop_output(999) is False


def _removed_copies(logs: list[MutableMapping[str, Any]]) -> list[tuple[int, str, int, str]]:
    """删掉转好的一份时记的行 (Q488): 任务、文件、大小、原因."""
    return [(r["job"], r["path"], r["bytes"], r["reason"]) for r in logs if r["event"] == "transcoded copy removed"]


async def _replaced(
    bench: Bench, tmp_path: Path, kept: bytes | None, *, replaced: bool = True
) -> tuple[TranscodeJob, Path]:
    """换进片库的一件: 转好的内容是 ``new``, 片库里现在是 ``kept``."""
    library = await bench.repo.create_library("lib", str(tmp_path / "lib"))
    path = tmp_path / "lib" / "ABC-1.mp4"
    path.parent.mkdir()
    if kept is not None:
        path.write_bytes(kept)
    media = await bench.repo.create_media_file(library.id or 0, path=str(path), size=3)
    output = bench.output / "ABC-1" / "ABC-1.mp4"
    output.parent.mkdir()
    output.write_bytes(b"new")
    await bench.service.aclose()  # 不停的话, 这一件改成已完成之前可能先被它拿去转, 就一直等着放行
    [row] = await bench.add("ABC-1")
    row = await bench.repo.change_transcode_job(
        row.id or 0,
        status=TranscodeStatus.DONE,
        output=str(output),
        output_size=3,
        media_file_id=media.id,
        replaced_at=datetime(2026, 1, 1, tzinfo=UTC) if replaced else None,
    )
    bench.service.start()
    return row, output


async def test_never_replaces_by_itself(bench: Bench, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """自动的开关全部打开、结论是更好时, 片库里的文件也不动, 也不排替换的任务."""
    keep = tmp_path / "keep"
    keep.mkdir()
    settings = bench.hot.transcode
    settings.replaced_folder = str(keep)
    settings.auto_fetched = settings.take_repacked = settings.upload_replaced = True
    library = await bench.repo.create_library("lib", str(tmp_path / "lib"))
    film = tmp_path / "lib" / "AAA-001.mp4"
    film.parent.mkdir()
    film.write_bytes(b"old")
    media = await bench.repo.create_media_file(library.id or 0, path=str(film), size=3)

    async def better(*_: object) -> Outcome:
        return Outcome(TranscodeVerdict.BETTER, media.id, Compared(path=str(film), size=3))

    monkeypatch.setattr(service_module, "compare", better)
    bench.work.release.set()
    [job] = await bench.add("AAA-001")
    row = await bench.settled(job, TranscodeStatus.DONE)
    await bench.looked()
    row = await bench.status(row)
    assert (row.verdict, row.replaced_at) == (TranscodeVerdict.BETTER, None)
    assert await bench.repo.list_tasks() == []
    assert film.read_bytes() == b"old" and list(keep.iterdir()) == []


async def test_only_the_user_facing_route_asks_for_a_replacement() -> None:
    source = Path(service_module.__file__).parents[1]
    using = {
        path.relative_to(source).as_posix()
        for path in source.rglob("*.py")
        if "TranscodeReplacePayload(" in (text := path.read_text("utf-8")) or "Replacer(" in text
    }
    assert using == {
        "api/routes/transcode.py",
        "handlers/models.py",  # 定义
        "handlers/transcode.py",
        "transcode/follow.py",  # 只接着做点过替换的
    }


async def test_canceling_gives_back_the_repacked_original(bench: Bench, tmp_path: Path) -> None:
    source = tmp_path / TAKEN_FOLDER / "5" / "ABC-1.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"x")
    job = TranscodeJob(
        origin=TranscodeOrigin.REPACK, source=str(source), source_size=1, source_mtime_ns=1, original_id=5
    )
    [row] = await bench.service.add([job])
    assert await bench.service.cancel(row.id or 0)
    assert not source.parent.exists()


# --- 盘没有响应 ---


def _real(bench: Bench) -> None:
    """换回真的 ``Transcoder``: 读原档的那一步不用 ffmpeg 就能走到."""
    bench.service._make_transcoder = Transcoder
    bench.work.release.set()


def _repacked(folder: Path, **changes: object) -> TranscodeJob:
    source = folder / TAKEN_FOLDER / "1" / "AAA-001.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"original")
    values: dict[str, object] = {
        "origin": TranscodeOrigin.REPACK,
        "number": "AAA-001",
        "original_id": 1,
        "source": str(source),
        "source_size": 8,
        "source_mtime_ns": source.stat().st_mtime_ns,
    }
    return TranscodeJob.model_validate(values | changes)


async def test_a_source_that_does_not_answer_is_not_gone(
    bench: Bench, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hang: threading.Event
) -> None:
    await bench.service.pause()
    row = _repacked(tmp_path / "taken")
    source = Path(row.source)
    monkeypatch.setattr(detached, "_THERE_S", 0.3)
    stuck_stat(monkeypatch, source, hang)
    _real(bench)
    [job] = await bench.service.add([row])
    await bench.service.resume()

    job = await bench.settled(job, TranscodeStatus.WAITING)

    assert job.problem == TranscodeProblem.NO_RESPONSE and job.wait_until is not None
    hang.set()
    assert source.read_bytes() == b"original", "等着的一件原档要留着"


async def test_hashing_that_makes_no_progress_waits(
    bench: Bench, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hang: threading.Event
) -> None:
    await bench.service.pause()
    [job] = await bench.add("AAA-001")
    monkeypatch.setattr(runner, "_READ_PATIENCE_S", 0.3)
    monkeypatch.setattr(detached, "_LEAVE_S", 0.2)
    monkeypatch.setattr(runner, "sha1_of", lambda *_: hang.wait())
    transcoder = Transcoder(
        repo=bench.repo,
        tools=Tools(Path("ffmpeg"), Path("ffprobe")),
        config=bench.hot.transcode,
        output=bench.output,
        work=bench.output / "w",
    )
    source = Source(tmp_path / "AAA-001.mp4", None, None)  # type: ignore[arg-type]  # 算 SHA-1 在读它们之前
    with pytest.raises(Stalled):
        await transcoder._choose(job, source)


async def test_waits_for_a_drive_then_does_the_next_one(bench: Bench) -> None:
    bench.work.fails = {"AAA-001": Stalled(Path("x"))}
    stuck, fine = await bench.add("AAA-001", "BBB-002")
    bench.work.release.set()
    await bench.settled(fine, TranscodeStatus.DONE)
    stuck = await bench.status(stuck)
    assert (stuck.status, stuck.problem) == (TranscodeStatus.WAITING, TranscodeProblem.NO_RESPONSE)
    assert (bench.output / WORK_FOLDER / str(stuck.id) / "000000000.chunk").exists(), "编好的各段留着"
    assert not (await bench.repo.transcode_state()).paused


async def test_closes_in_time_with_a_program_that_cannot_be_ended(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, hang: threading.Event
) -> None:
    proc = Unkillable(hang)
    monkeypatch.setattr(process.subprocess, "Popen", proc)
    monkeypatch.setattr(process, "_LEAVE_S", 0.2)

    class Running(Transcoder):
        async def run(self, job: TranscodeJob) -> TranscodeJob:
            await process.run_tool(["ffmpeg"])
            return job

    bench.service._make_transcoder = Running
    await bench.add("AAA-001")
    await bench.until(lambda: bench.service.busy, "开始转")
    await asyncio.sleep(0.2)
    await asyncio.wait_for(bench.service.aclose(), 8)
    assert proc.killed.is_set() and not hang.is_set()


@pytest.mark.parametrize("action", ["recompare", "retry", "drop_output"])
async def test_an_unanswered_look_changes_and_deletes_nothing(
    bench: Bench, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hang: threading.Event, action: str
) -> None:
    await bench.service.pause()
    source, output = tmp_path / "AAA-001.mkv", bench.output / "AAA-001.mkv"
    source.write_bytes(b"original")
    output.write_bytes(b"small")
    library = tmp_path / "lib"
    library.mkdir()
    (library / "AAA-001.mkv").write_bytes(b"small")
    row = await bench.repo.create_library("lib", str(library))
    film = await bench.repo.upsert_metadata("AAA-001")
    media = await bench.repo.create_media_file(
        row.id or 0, path=str(library / "AAA-001.mkv"), size=5, metadata_id=film.id
    )
    values: dict[str, object] = {
        "origin": TranscodeOrigin.PICKED,
        "status": TranscodeStatus.DONE,
        "number": "AAA-001",
        "source": str(source),
        "source_size": 8,
        "source_mtime_ns": source.stat().st_mtime_ns,
        "output": str(output),
        "output_size": 5,
        "media_file_id": media.id,
        "replaced_at": datetime.now(UTC) if action == "drop_output" else None,
    }
    monkeypatch.setattr(detached, "_THERE_S", 0.3)
    stuck_stat(monkeypatch, library / "AAA-001.mkv" if action == "drop_output" else source, hang)
    [job] = await bench.repo.add_transcode_jobs([TranscodeJob.model_validate(values)])
    if action == "drop_output":
        assert not await bench.service.drop_output(job.id or 0)
    elif action == "recompare":
        with pytest.raises(Stalled):
            await bench.service.recompare(job.id or 0)
    else:
        with pytest.raises(Stalled):
            await bench.service.retry(job.id or 0, restart=True)
    hang.set()
    now = await bench.status(job)
    assert (now.status, now.output) == (TranscodeStatus.DONE, str(output))
    assert output.read_bytes() == b"small"


async def test_an_unanswered_output_folder_is_waited_for(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, hang: threading.Event
) -> None:
    async def silent(*_: object) -> Path:
        raise Stalled(bench.output)

    monkeypatch.setattr(service_module, "outside_libraries", silent)
    [job] = await bench.add("AAA-001")
    await bench.until(lambda: bench.service.phase is TranscodePhase.NO_RESPONSE, "等盘")
    assert not (await bench.repo.transcode_state()).paused
    assert (await bench.status(job)).status == TranscodeStatus.PENDING


async def _left_for_transcoding(bench: Bench, tmp_path: Path) -> tuple[TranscodeJob, Path, Path]:
    """重新打包留下的一份原档, 片库里有这部片."""
    library = await bench.repo.create_library("lib", str(tmp_path / "lib"))
    film = tmp_path / "lib" / "AAA-001.mp4"
    film.parent.mkdir()
    film.write_bytes(b"old")
    meta = await bench.repo.upsert_metadata("AAA-001")
    await bench.repo.create_media_file(library.id or 0, path=str(film), size=3, metadata_id=meta.id)
    source = tmp_path / TAKEN_FOLDER / "5" / "AAA-001.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"x")
    job = TranscodeJob(
        origin=TranscodeOrigin.REPACK,
        number="AAA-001",
        source=str(source),
        source_size=1,
        source_mtime_ns=source.stat().st_mtime_ns,
        original_id=5,
    )
    [job] = await bench.service.add([job])
    return job, source, film


@pytest.mark.parametrize("fails", ["stalls", "errors"])
async def test_a_library_drive_that_cannot_be_read_is_compared_later(
    bench: Bench, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    """比较时读不到片库的盘, 不能下结论: 一下结论重新打包留下的原档就删了."""

    async def broken(_self: Transcoder, _job: TranscodeJob) -> Source:
        if fails == "stalls":
            raise Stalled(tmp_path / "lib")
        raise TranscodeTrouble(TranscodeProblem.UNREADABLE, "网络错误")

    monkeypatch.setattr(Transcoder, "open", broken)
    if fails == "errors":
        monkeypatch.setattr(runner, "probe_root", lambda _root: RootState.UNREACHABLE)
    bench.work.release.set()
    job, source, _ = await _left_for_transcoding(bench, tmp_path)

    row = await bench.settled(job, TranscodeStatus.WAITING)

    assert (row.problem, row.step, row.verdict) == (TranscodeProblem.NO_RESPONSE, TranscodeStep.PLACED, None)
    assert source.exists()


async def test_a_program_that_keeps_hanging_becomes_a_problem(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """显卡卡死: 盘有回应, 连续三次以后不再自己重来."""

    async def fine(_ffmpeg: Path) -> None:
        return None

    monkeypatch.setattr(service_module, "try_out", fine)
    bench.work.release.set()
    bench.work.fails["AAA-001"] = Hung(Path("/in/AAA-001.mp4"))
    [job] = await bench.add("AAA-001")
    for hangs in (1, 2, 3):
        await bench.until(lambda: not bench.work.fails, "做过一次")
        status = TranscodeStatus.PROBLEM if hangs == 3 else TranscodeStatus.WAITING
        row = await bench.settled(job, status)
        assert plan_of(row).hangs == hangs
        if hangs < 3:
            bench.work.fails["AAA-001"] = Hung(Path("/in/AAA-001.mp4"))
            await bench.repo.change_transcode_job(job.id or 0, wait_until=None, status=TranscodeStatus.PENDING)
            bench.service.wake()
    assert row.problem == TranscodeProblem.ENCODE_FAILED
    await bench.service.pause()
    assert await bench.service.retry(job.id or 0)
    assert plan_of(await bench.status(job)).hangs == 0


@pytest.mark.parametrize("changed", [False, True])
async def test_retrying_keeps_what_is_known_about_an_unchanged_original(
    bench: Bench, tmp_path: Path, changed: bool
) -> None:
    source = tmp_path / "AAA-001.mkv"
    source.write_bytes(b"original")
    await bench.service.pause()
    [job] = await bench.repo.add_transcode_jobs(
        [
            TranscodeJob(
                origin=TranscodeOrigin.FOLDER,
                status=TranscodeStatus.PROBLEM,
                problem=TranscodeProblem.GONE,
                number="AAA-001",
                source=str(source),
                source_size=8,
                source_mtime_ns=source.stat().st_mtime_ns - changed,
                source_sha1="AB" * 20,
                version="DMM",
            )
        ]
    )
    assert await bench.service.retry(job.id or 0)
    row = await bench.status(job)
    assert (row.source_sha1, row.version) == ((None, None) if changed else ("AB" * 20, "DMM"))


async def test_starting_up_removes_what_finished_ones_left(bench: Bench) -> None:
    await bench.service.pause()
    await bench.service.aclose()
    canceled, pending = await bench.add("AAA-001", "BBB-002")
    await bench.repo.change_transcode_job(canceled.id or 0, status=TranscodeStatus.CANCELED)
    root = bench.output / WORK_FOLDER
    folders = [root / str(canceled.id), root / str(pending.id), root / "999"]
    for folder in folders:
        folder.mkdir(parents=True)
        (folder / "000000000.chunk").write_bytes(b"x")

    bench.service.start()

    await bench.until(lambda: not folders[0].exists(), "删掉取消了的")
    await bench.looked()
    assert folders[1].exists() and folders[2].exists(), "没做完的与认不出的不动"


async def test_every_fetched_file_is_looked_at_on_its_own(
    bench: Bench, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """一个盘上的文件多时, 合起来的时间超过限时也要都排上."""
    await bench.service.aclose()
    videos = [tmp_path / f"AAA-00{n}.mp4" for n in range(1, 6)]
    for path in videos:
        path.write_bytes(b"12345")
    files = [{"name": path.name, "size": 5, "sha1": "AB" * 20, "local_path": str(path)} for path in videos]
    plan: dict[str, object] = {"files": files, "version": "DMM", "transcode": True}
    row = await bench.repo.cloud115_add_job(
        Cloud115Job(kind=Cloud115JobKind.FETCH, number="AAA-001", match_key="aaa1", plan=plan)
    )
    await bench.repo.cloud115_change_job(row.id or 0, status=Cloud115JobStatus.DONE)
    real = Path.stat

    def stat(self: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if self.suffix == ".mp4":
            time.sleep(0.15)
        return real(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(detached, "_THERE_S", 0.6)
    assert len(await fetched_jobs(bench.repo, bench.hot)) == 5


@pytest.mark.parametrize(("step", "kept"), [(TranscodeStep.PLACED, True), (TranscodeStep.ENCODED, False)])
async def test_a_converted_one_that_only_lacks_the_comparison_keeps_the_original(
    bench: Bench, tmp_path: Path, step: TranscodeStep, kept: bool
) -> None:
    await bench.service.pause()
    job, source, _ = await _left_for_transcoding(bench, tmp_path)
    job = await bench.repo.change_transcode_job(
        job.id or 0, status=TranscodeStatus.PROBLEM, problem=TranscodeProblem.ENCODE_FAILED, step=step
    )
    await bench.service.intake.release(job)
    assert source.exists() is kept


# --- 取消与状态写入交错 ---


async def test_a_cancel_just_before_it_starts_stays_canceled(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """服务读完这一件、还没开始转时点了取消: 不开始转, 状态保持已取消."""
    real = bench.repo.transcode_job
    canceled = asyncio.Event()

    async def read_then_cancel(job_id: int) -> TranscodeJob | None:
        monkeypatch.setattr(bench.repo, "transcode_job", real)
        row = await real(job_id)
        assert await bench.service.cancel(job_id)
        canceled.set()
        return row  # 取消之前读到的

    monkeypatch.setattr(bench.repo, "transcode_job", read_then_cancel)
    [job] = await bench.add("AAA-001")
    await canceled.wait()
    bench.work.release.set()
    await bench.looked()
    assert (await bench.status(job)).status == TranscodeStatus.CANCELED
    assert not bench.work.started.is_set() and bench.work.done == []
    assert not local_model_turn().taken


async def test_a_cancel_is_not_overwritten_by_the_result(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """取消已经记下、还没停住时刚好转完: 状态保持已取消."""
    [job] = await bench.add("AAA-001")
    await bench.work.started.wait()
    real = bench.service._halt

    async def finishes_first() -> None:
        monkeypatch.setattr(bench.service, "_halt", real)
        task = bench.service._task
        assert task is not None
        bench.work.release.set()
        await asyncio.wait({task})

    monkeypatch.setattr(bench.service, "_halt", finishes_first)
    assert await bench.service.cancel(job.id or 0)
    await bench.looked()
    assert (await bench.status(job)).status == TranscodeStatus.CANCELED


async def test_a_finished_one_is_not_canceled_by_a_stale_read(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """取消读到「转码中」以后这一件转完了: 取消不成, 状态保持完成."""
    [job] = await bench.add("AAA-001")
    await bench.work.started.wait()
    real = bench.repo.transcode_job

    async def read_then_finish(job_id: int) -> TranscodeJob | None:
        monkeypatch.setattr(bench.repo, "transcode_job", real)
        row = await real(job_id)
        bench.work.release.set()
        await bench.settled(job, TranscodeStatus.DONE)
        return row

    monkeypatch.setattr(bench.repo, "transcode_job", read_then_finish)
    assert not await bench.service.cancel(job.id or 0)
    assert (await bench.status(job)).status == TranscodeStatus.DONE


@pytest.mark.asyncio
async def test_recompare_logs_the_previous_verdict(bench: Bench, tmp_path: Path) -> None:
    """(fork, Q491) 重比清掉结论前, 改前的结论记进日志."""
    source = tmp_path / "AAA-001.mp4"
    source.write_bytes(b"original")
    values = {
        "origin": TranscodeOrigin.PICKED,
        "number": "AAA-001",
        "status": TranscodeStatus.DONE,
        "source": str(source),
        "source_size": 8,
        "source_mtime_ns": source.stat().st_mtime_ns,
        "output": str(tmp_path / "AAA-001.mkv"),
        "output_size": 5,
        "verdict": TranscodeVerdict.WORSE,
        "plan": TranscodePlan(cq=27, scores=[93.0], trials=[]).model_dump(mode="json"),
    }
    [job] = await bench.repo.add_transcode_jobs([TranscodeJob.model_validate(values)])

    with capture_logs() as logs:
        assert await bench.service.recompare(job.id or 0)

    [asked] = [log for log in logs if log["event"] == "transcode recompare requested"]
    assert (asked["job"], asked["previous_verdict"]) == (job.id, TranscodeVerdict.WORSE)
