"""声纹服务: 先取谁、什么时候取、和谁比、结果怎么交出去. 取声音由假的代替, 比较是真的."""

import asyncio
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
import pytest
import pytest_asyncio

from amane import failures
from amane.app.alerts import AlertBoard
from amane.compilation.avbase import AvbaseWork, WorkRef
from amane.compilation.kinds import LinkLevel, SoundPhase, SoundScope
from amane.compilation.numbers import number_key
from amane.compilation.service import load_library, recompute
from amane.compilation.sound import service as service_module
from amane.compilation.sound.extract import ReadStalled
from amane.compilation.sound.match import Heard
from amane.compilation.sound.prints import RATE, NoSound, SoundPrint
from amane.compilation.sound.service import SoundService
from amane.config import HotSettings
from amane.crawlers.models import SeriesWork
from amane.db.models import SeriesKindSource, SeriesWorkKind, TaskType
from amane.db.repos import WorkKindUpdate
from amane.db.transcode_models import TranscodeJob, TranscodeOrigin, TranscodeStatus
from amane.dependencies.programs import ProgramError
from amane.handlers.compilation_sync import CompilationSyncHandler, CompilationSyncPayload
from amane.transcode.process import ToolFailed
from tests.helpers import LOAD_TOLERANT_TIMEOUT

from .voices import print_of, voice

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

_GB = 1024**3
_FIRST, _SECOND = voice(11, 360), voice(12, 360)
SOUNDS = {
    "ABF-001": print_of(_FIRST),
    "ABF-002": print_of(_SECOND),
    "ABF-003": print_of(voice(13, 360)),
    "BEST-100": print_of(np.concatenate([_FIRST[20 * RATE :], _SECOND[: 330 * RATE]])),
}


@dataclass
class Desk:
    repo: Repository
    hot: HotSettings
    service: SoundService
    folder: Path
    taken: list[str]
    fails: dict[str, Exception]
    hour: list[int]
    memory: list[int]
    library: int = 0
    ids: dict[str, int] = field(default_factory=dict)
    media: dict[str, int] = field(default_factory=dict)

    async def film(self, number: str, *, minutes: float | None = 6, suffix: str = ".mp4", **values: Any) -> int:
        base = {"release": "2020-01-01", "runtime": 120, "studio": "Prestige", "actors": ["演員"]}
        await self.repo.upsert_metadata(number, **(base | values))
        found = await self.repo.get_metadata_by_number(number)
        assert found is not None and found.id is not None
        self.ids[number] = found.id
        path = self.folder / f"{number}{suffix}"
        path.write_bytes(b"x")
        seconds = minutes * 60 if minutes is not None else None
        media = await self.repo.create_media_file(
            self.library, path=str(path), number=number, metadata_id=found.id, duration=seconds, size=1
        )
        self.media[number] = media.id or 0
        return found.id

    async def judge(self, compilation: str, *sources: str) -> None:
        work = AvbaseWork(compilation, "", children=tuple(WorkRef(item) for item in sources))
        await recompute(self.repo, await load_library(self.repo), [work])

    async def run(self, rounds: int = 30) -> None:
        """一直做到没有马上要做的."""
        for _ in range(rounds):
            if not await self.service.step():
                return
        raise AssertionError("一直做不完")

    async def heard(self) -> dict[tuple[str, str], bool]:
        found = await self.service.store.results()
        return {(self.number(r.compilation_key), self.number(r.source_key)): r.matched for r in found}

    async def reasons(self) -> dict[str, str]:
        return {
            self.number(film): failure.reason for (film, _), failure in (await self.service.store.failures()).items()
        }

    def number(self, key: str) -> str:
        return next(number for number in self.ids if number_key(number) == key)


@pytest_asyncio.fixture(loop_scope="function")
async def desk(repo: Repository, tmp_path: Path) -> AsyncGenerator[Desk]:
    folder = tmp_path / "films"
    folder.mkdir()
    taken: list[str] = []
    fails: dict[str, Exception] = {}
    hour, memory = [3], [64 * _GB]
    hot = HotSettings.model_validate({"compilation": {"sound_hours_start": 2, "sound_hours_end": 8}})

    async def ffmpeg() -> Path:
        if (error := fails.get("ffmpeg")) is not None:
            raise error
        return Path("ffmpeg")

    async def take(_ffmpeg: Path, video: Path) -> SoundPrint:
        taken.append(video.stem)
        if (error := fails.get(video.stem)) is not None:
            raise error
        return SOUNDS[video.stem]

    service = SoundService(
        repo,
        lambda: hot,
        tmp_path,
        find_ffmpeg=ffmpeg,
        take=take,
        memory=lambda: memory[0],
        clock=lambda: datetime(2026, 1, 1, hour[0], tzinfo=UTC),
        poll=0.01,
    )
    library = await repo.create_library("片库", str(folder))
    yield Desk(repo, hot, service, folder, taken, fails, hour, memory, library.id or 0)
    await service.aclose()


async def _selection(desk: Desk) -> None:
    """一部名单里只写了 ABF-001 的合集; ABF-002 同演员, 名单漏了; ABF-003 与它无关."""
    await desk.film("ABF-001")
    await desk.film("ABF-002")
    await desk.film("ABF-003", actors=["別人"], studio="別社")
    await desk.film("BEST-100", minutes=670 / 60, release="2021-01-01", runtime=240)
    await desk.judge("BEST-100", "ABF-001", "ABF-900")


async def test_takes_and_compares_only_what_a_compilation_needs(desk: Desk) -> None:
    await _selection(desk)
    await desk.run()
    assert desk.taken == ["BEST-100", "ABF-001", "ABF-002"], "合集在前, 名单里的在推测的之前, 无关的不取"
    assert await desk.heard() == {("BEST-100", "ABF-001"): True, ("BEST-100", "ABF-002"): True}
    assert (await desk.service.status()).phase is SoundPhase.IDLE

    # 比完让合集重算一次, 只排一次
    tasks = await desk.repo.list_tasks(task_types=[TaskType.COMPILATION_SYNC])
    assert [task.payload for task in tasks] == [{"online": False}]
    await desk.run()
    assert len(desk.taken) == 3 and len(await desk.repo.list_tasks(task_types=[TaskType.COMPILATION_SYNC])) == 1


async def test_results_wait_for_a_running_recompute(desk: Desk) -> None:
    await _selection(desk)
    await desk.repo.create_task(TaskType.COMPILATION_SYNC, {"online": True})
    running = await desk.repo.claim_next_task()
    assert running is not None
    await desk.run()
    store = desk.service.store
    mark = await store.unjudged()
    assert mark is not None
    await desk.repo.complete_task(running.id or 0, {})
    await desk.run()
    await desk.run()
    assert len(await desk.repo.list_tasks(task_types=[TaskType.COMPILATION_SYNC])) == 2, "同一批结果只排一次"

    await store.put_pair("a", "b", Heard())
    await store.judged(mark)
    assert await store.unjudged() is not None, "重算期间又有新结果, 还要再算"


async def test_library_waits_for_its_hours_but_the_user_does_not(desk: Desk) -> None:
    await _selection(desk)
    desk.hour[0] = 12
    await desk.run()
    status = await desk.service.status()
    assert (desk.taken, status.phase, status.waiting) == ([], SoundPhase.OFF_HOURS, 3)
    assert await desk.service.recheck(desk.ids["BEST-100"])
    assert await desk.service.asked("best-100") and (await desk.service.status()).asked == 1
    await desk.run()
    assert len(desk.taken) == 3 and await desk.service.asked("BEST-100"), "结果还没写进合集, 不算核对完"
    handler = CompilationSyncHandler(desk.repo, desk.hot, None, data_dir=desk.folder.parent)  # type: ignore[arg-type]
    assert (await handler.handle(CompilationSyncPayload(online=False))).success
    links = (await desk.repo.compilation_view(desk.ids["BEST-100"])).sources
    assert {link.source_number: link.level for link in links} == {
        "ABF-001": LinkLevel.CONFIRMED,
        "ABF-002": LinkLevel.CONFIRMED,
    }
    await desk.run()
    assert not await desk.service.asked("BEST-100")
    assert not await desk.service.recheck(9999)


@pytest.mark.parametrize(
    ("change", "taken", "phase"),
    [
        pytest.param({"enabled": False}, 0, SoundPhase.OFF, id="整个功能关着"),
        pytest.param({"sound_fill": SoundScope.OFF}, 0, SoundPhase.IDLE, id="不补取片库"),
        pytest.param({"sound_fill": SoundScope.ALL}, 4, SoundPhase.IDLE, id="全部补取"),
    ],
)
async def test_settings_decide_what_is_taken(
    desk: Desk, change: dict[str, object], taken: int, phase: SoundPhase
) -> None:
    await _selection(desk)
    desk.hot.compilation = desk.hot.compilation.model_copy(update=change)
    await desk.run()
    assert (len(desk.taken), (await desk.service.status()).phase) == (taken, phase)


async def test_comparing_can_be_off_while_taking(desk: Desk) -> None:
    await _selection(desk)
    desk.hot.compilation = desk.hot.compilation.model_copy(update={"sound_find": False})
    await desk.run()
    assert len(desk.taken) == 3 and await desk.heard() == {}
    await desk.service.recheck(desk.ids["BEST-100"])
    await desk.run()
    assert len(await desk.heard()) == 2, "用户点了就比"


async def test_transcoded_files_are_taken_at_any_hour(desk: Desk) -> None:
    desk.hour[0] = 12
    out = desk.folder / "ABF-002.mp4"
    out.write_bytes(b"x")
    job = TranscodeJob(
        origin=TranscodeOrigin.PICKED, number="ABF-002", source="/in/a.mp4", source_size=1, source_mtime_ns=1
    )
    [job] = await desk.repo.add_transcode_jobs([job])
    await desk.run()
    assert desk.taken == []
    await desk.repo.change_transcode_job(job.id or 0, status=TranscodeStatus.DONE, output=str(out), output_size=1)
    desk.hot.compilation = desk.hot.compilation.model_copy(update={"sound_take": False})
    await desk.run()
    assert desk.taken == [], "开关关着时不取"
    desk.hot.compilation = desk.hot.compilation.model_copy(update={"sound_take": True})
    await desk.run()
    await desk.run()
    assert desk.taken == ["ABF-002"]


async def test_failures_are_not_repeated_until_asked(desk: Desk) -> None:
    await _selection(desk)
    desk.fails |= {"ABF-001": ToolFailed("文件坏了"), "ABF-002": NoSound("没有声音")}
    await desk.run()
    await desk.run()
    assert sorted(desk.taken) == ["ABF-001", "ABF-002", "BEST-100"] and await desk.heard() == {}
    reasons = await desk.reasons()
    assert reasons == {"ABF-001": "文件坏了", "ABF-002": "没有声音"}
    desk.fails.clear()
    await desk.service.recheck(desk.ids["BEST-100"])
    await desk.run()
    assert len(desk.taken) == 5 and all((await desk.heard()).values())


async def test_half_read_and_unreadable_files_are_failures(desk: Desk) -> None:
    await desk.film("ABF-001", minutes=60)  # 声音只有 6 分钟
    await desk.film("ABF-002", suffix=".iso")
    await desk.film("BEST-100", release="2021-01-01", minutes=None)
    await desk.judge("BEST-100", "ABF-001", "ABF-002")
    await desk.run()
    reasons = await desk.reasons()
    assert reasons.keys() == {"ABF-001", "ABF-002"}
    assert "只读到 6 分钟" in reasons["ABF-001"] and "光盘镜像" in reasons["ABF-002"]
    assert desk.taken == ["BEST-100", "ABF-001"]


async def test_a_replaced_video_is_taken_again(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service_module, "_READ_EVERY_S", 0.0)
    await _selection(desk)
    await desk.run()
    await desk.repo.update_media_file(desk.media["ABF-001"], duration=1200.0)
    await desk.run()
    assert desk.taken[3:] == ["ABF-001"]


@pytest.mark.parametrize("trouble", ["missing", "memory", "ffmpeg"])
async def test_waits_without_recording_a_failure(desk: Desk, trouble: str) -> None:
    await _selection(desk)
    phase = SoundPhase.IDLE
    if trouble == "missing":
        for path in desk.folder.iterdir():
            path.unlink()
    elif trouble == "memory":
        desk.memory[0], phase = _GB, SoundPhase.LOW_MEMORY
    else:
        desk.fails["ffmpeg"], phase = ProgramError("没有 ffmpeg"), SoundPhase.NO_FFMPEG
    await desk.run()
    assert desk.taken == [] and await desk.service.store.failures() == {}
    assert (await desk.service.status()).phase is phase


async def test_a_stalled_disk_waits_and_the_film_goes_last(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    await _selection(desk)
    desk.fails["BEST-100"] = ReadStalled()
    await desk.run()
    assert desk.taken == ["BEST-100"], "同一个盘上的先不读"
    assert await desk.service.store.failures() == {}
    assert (await desk.service.status()).phase is SoundPhase.STALLED

    monkeypatch.setattr(service_module, "_PAUSE", timedelta())
    monkeypatch.setattr(desk.service, "_stalled", {})
    await desk.run()
    assert desk.taken == ["BEST-100", "ABF-001", "ABF-002"], "卡住的那部不挡住后面的"

    desk.fails.clear()
    await desk.service.recheck(desk.ids["BEST-100"])
    await desk.run()
    assert desk.taken[3:] == ["BEST-100"], "用户要求核对时马上再读"


async def test_runs_in_the_background_and_stops_cleanly(desk: Desk) -> None:
    await _selection(desk)
    release = asyncio.Event()
    began = asyncio.Event()
    taken: list[str] = []

    async def slow(_ffmpeg: Path, video: Path) -> SoundPrint:
        taken.append(video.stem)
        began.set()
        await release.wait()
        return SOUNDS[video.stem]

    async def ffmpeg() -> Path:
        return Path("ffmpeg")

    hour: Callable[[], datetime] = lambda: datetime(2026, 1, 1, 3, tzinfo=UTC)  # noqa: E731
    service = SoundService(
        desk.repo, lambda: desk.hot, desk.folder.parent, find_ffmpeg=ffmpeg, take=slow, clock=hour, poll=0.01
    )
    service.start()
    try:
        await asyncio.wait_for(began.wait(), 10)
        assert service.busy and (await service.status()).number == "BEST-100"
    finally:
        await asyncio.wait_for(service.aclose(), 10)
    assert taken == ["BEST-100"]


async def test_a_step_that_keeps_failing_reaches_the_alert_board(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork, Q422) 比对连着出错进告警栏, 做成一轮自动撤掉."""
    board = AlertBoard()
    failures.bind(board)
    broken = [True]

    async def step() -> bool:
        if broken[0]:
            raise OSError("sound db locked")
        return False

    monkeypatch.setattr(desk.service, "step", step)
    desk.service.start()
    try:
        async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
            while not board.items():
                await asyncio.sleep(0.01)
        assert [a.key for a in board.items()] == ["background_failure:compilation_sound"]
        assert (await desk.service.status()).phase is not SoundPhase.IDLE  # 不显示成「空闲」
        broken[0] = False
        async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
            while board.items():
                await asyncio.sleep(0.01)
    finally:
        await desk.service.aclose()
        failures.bind(None)


async def test_missing_largest_file_falls_back_and_missing_all_keeps_the_request(desk: Desk) -> None:
    """(Q611) 最大那份不在就换在的那份; 一份都不在时用户的核对不记做完, 原因看得到."""
    await _selection(desk)
    gone = desk.folder / "gone" / "ABF-001.mp4"
    await desk.repo.create_media_file(
        desk.library, path=str(gone), number="ABF-001", metadata_id=desk.ids["ABF-001"], duration=360.0, size=10**9
    )
    (desk.folder / "ABF-002.mp4").unlink()

    assert await desk.service.recheck(desk.ids["BEST-100"])
    await desk.run()
    handler = CompilationSyncHandler(desk.repo, desk.hot, None, data_dir=desk.folder.parent)  # type: ignore[arg-type]
    assert (await handler.handle(CompilationSyncPayload(online=False))).success
    await desk.run()

    assert "ABF-001" in desk.taken and "ABF-002" not in desk.taken
    assert await desk.service.asked("BEST-100")
    assert [(film, part) for film, part, _ in desk.service.waiting_for_files()] == [(number_key("ABF-002"), 0)]


async def test_look_includes_reissue_pairs_from_catalogs(desk: Desk) -> None:
    later = await desk.film("ABF-002", release="2021-01-01", series="系列甲")
    earlier = await desk.film("ABF-001")
    ref = next(r for r in await desk.repo.list_series_without_catalog() if r.name == "系列甲")
    catalog = await desk.repo.link_series_catalog(ref.id, "100", "系列甲")
    assert catalog.id is not None
    await desk.repo.apply_series_works(catalog.id, [SeriesWork(number="ABF-002", title="題", release="2021-01-01")])
    [row] = await desk.repo.list_series_catalog_works(catalog.id)
    assert row.id is not None
    await desk.repo.apply_series_work_kinds(
        [WorkKindUpdate(row.id, SeriesWorkKind.REISSUE, SeriesKindSource.RULE, "r", "ABF-001", 1)]
    )
    known = await desk.service._look([])
    assert [(entry.film.id, [item.id for item in entry.linked]) for entry in known.candidates] == [(later, [earlier])]
    assert known.candidates[0].film.file_seconds == 360
