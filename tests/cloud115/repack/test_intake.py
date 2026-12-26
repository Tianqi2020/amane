"""重新打包时把解开的原档留给转码: 留哪一份, 占满了就等, 用完就删, 中断后不丢不重."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.cloud115 import stops
from amane.cloud115.api import Unreachable
from amane.cloud115.repack.records import PackedFile
from amane.config import HotSettings
from amane.db.cloud115_models import Cloud115OriginalStatus
from amane.db.repos.cloud115_originals import OriginalSeed
from amane.db.transcode_models import TranscodeJob, TranscodeOrigin, TranscodeProblem, TranscodeStatus
from amane.transcode import intake as intake_module
from amane.transcode.intake import TAKEN_FOLDER, Intake

from .bench import CONFIG, TARGET, VIDEO, Bench, archive

if TYPE_CHECKING:
    from amane.db.cloud115_models import Cloud115Original
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

_GB = 1024**3


class Shelf:
    def __init__(self, repo: Repository, root: Path) -> None:
        self.repo = repo
        self.work = root / "amane-repack"
        self.work.mkdir()
        self.taken = root / TAKEN_FOLDER
        self.hot = HotSettings(cloud115=CONFIG.model_copy(update={"repack_folder": str(root)}))
        self.change(take_repacked=True, output_folder="/out")
        self.intake = Intake(repo, lambda: self.hot, root)

    def change(self, **transcode: object) -> None:
        self.hot = self.hot.model_copy(update={"transcode": self.hot.transcode.model_copy(update=transcode)})

    async def film(self, *names: str, number: str = "ABC-001", duration: float | None = None) -> None:
        library = await self.repo.create_library("lib", "/lib")
        film = await self.repo.upsert_metadata(number)
        for name in names:
            await self.repo.create_media_file(
                library.id or 0, path=f"/lib/{name}", size=5, metadata_id=film.id, duration=duration
            )

    async def seeds(self, *rows: tuple[str, int | None, Cloud115OriginalStatus]) -> list[Cloud115Original]:
        """同一番号的几份原档: 来源, 高度, 状态."""
        await self.repo.cloud115_sync_originals(
            [
                OriginalSeed(
                    source_id=str(index),
                    number="ABC-001",
                    match_key="abc-1",
                    cd=None,
                    version=version,
                    version_folder=f"{version}-原版",
                    origin=f"/片/{index}.rar",
                    path=f"/片/{index}.rar",
                    size=1,
                    packing="rar",
                    sources=[],
                )
                for index, (version, _, _) in enumerate(rows)
            ]
        )
        found = {row.source_id: row for row in await self.repo.cloud115_film_originals("abc-1")}
        contents = [_video("ABC-001.mp4").model_dump(mode="json")]
        return [
            await self.repo.cloud115_change_original(
                found[str(index)].id or 0, status=status, height=height, contents=contents
            )
            for index, (_, height, status) in enumerate(rows)
        ]

    async def take(self, row: Cloud115Original) -> bool:
        files = self.work / str(row.id) / "files"
        for item in row.contents:
            path = files / str(item["folder"]) / str(item["name"])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"video")
        taken = await self.intake.take(row, files, self.work)
        assert files.exists() is not taken
        return taken

    async def jobs(self) -> list[TranscodeJob]:
        return (await self.repo.query_transcode_jobs(list(TranscodeStatus)))[0]

    def folders(self) -> set[str]:
        return {path.name for path in self.taken.iterdir()} if self.taken.is_dir() else set()


def _video(name: str, *, size: int = 5, seconds: float | None = 60.0, folder: str = "") -> PackedFile:
    return PackedFile(name=name, folder=folder, size=size, sha1="AB", md5="cd", duration_s=seconds)


@pytest_asyncio.fixture(loop_scope="function")
async def shelf(repo: Repository, tmp_path: Path) -> Shelf:
    root = tmp_path / "临时"
    root.mkdir()
    return Shelf(repo, root)


@pytest.fixture
def bench(shelf: Shelf, fake_rar: str, holds_ready: None) -> Bench:
    made = Bench(shelf.repo, fake_rar, shelf.work)
    made.intake = shelf.intake
    made.courier.put("/片/ABC-001.rar", archive({"正片/ABC-001.mp4": VIDEO, "花絮.txt": b"x"}))
    return made


async def test_the_unpacked_original_is_queued(shelf: Shelf, bench: Bench) -> None:
    await shelf.film("ABC-001.mp4")
    await bench.scan()

    row = await bench.process(await bench.only())

    assert row.status == Cloud115OriginalStatus.VERIFIED and bench.files() == {TARGET.replace("未分类", "单集")}
    [job] = await shelf.jobs()
    source = shelf.taken / str(row.id) / "正片" / "ABC-001.mp4"
    assert (job.origin, job.number, job.version, job.original_id) == (TranscodeOrigin.REPACK, "ABC-001", "DMM", row.id)
    assert job.source == str(source) and source.read_bytes() == VIDEO
    assert (job.source_size, job.source_mtime_ns) == (len(VIDEO), source.stat().st_mtime_ns)
    [video] = [item for item in row.contents if item["name"] == "ABC-001.mp4"]
    assert job.source_sha1 == video["sha1"] and job.match_key == row.match_key
    assert not (shelf.work / str(row.id)).exists()


async def test_interruptions_neither_lose_nor_repeat_it(
    shelf: Shelf, bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    await shelf.film("ABC-001.mp4")
    await bench.scan()
    row = await bench.only()
    take = shelf.intake.take

    async def crash(*_: object) -> bool:
        raise Unreachable("程序退出")

    monkeypatch.setattr(shelf.intake, "take", crash)
    with pytest.raises(Unreachable):
        await bench.process(row)
    assert await shelf.jobs() == []

    monkeypatch.setattr(shelf.intake, "take", take)
    bench.courier.fail["upload"] = [Unreachable("断网")]
    with pytest.raises(Unreachable):
        await bench.process(row)
    row = await bench.process(row)

    assert row.status == Cloud115OriginalStatus.VERIFIED and bench.courier.downloads == 1
    assert len(await shelf.jobs()) == 1 and shelf.folders() == {str(row.id)}


VERIFIED, PENDING, PROBLEM = (
    Cloud115OriginalStatus.VERIFIED,
    Cloud115OriginalStatus.PENDING,
    Cloud115OriginalStatus.PROBLEM,
)


@pytest.mark.parametrize(
    ("rows", "taken"),
    [
        ([("DMM", 1080, VERIFIED)], [True]),
        ([("DMM", 1080, VERIFIED), ("IKOA", 1080, VERIFIED)], [True, False]),
        ([("JavBus", 1080, VERIFIED), ("DMM", None, PENDING)], [False, True]),
        ([("JavBus", 1080, VERIFIED), ("DMM", None, PROBLEM)], [True, True]),
        ([("DMM", 1080, VERIFIED), ("DMM", 2160, PENDING)], [False, True]),
        ([("DMM", 2160, VERIFIED), ("DMM", None, PENDING)], [True, False]),
        ([("没登记的", 2160, VERIFIED), ("IKOA", 720, VERIFIED)], [False, True]),
    ],
)
async def test_only_the_best_original_of_a_film(
    shelf: Shelf, rows: list[tuple[str, int | None, Cloud115OriginalStatus]], taken: list[bool]
) -> None:
    await shelf.film("ABC-001.mp4")
    assert [await shelf.take(row) for row in await shelf.seeds(*rows)] == taken


async def test_a_better_one_found_later_is_taken_too(shelf: Shelf) -> None:
    """先做的那份打开才知道是 1080p, 后来又打开一份 4K."""
    await shelf.film("ABC-001.mp4")
    first, second = await shelf.seeds(("DMM", 1080, VERIFIED), ("DMM", None, PENDING))
    assert await shelf.take(first)
    second = await shelf.repo.cloud115_change_original(second.id or 0, height=2160)
    assert await shelf.take(second)
    assert len(await shelf.jobs()) == 2


@pytest.mark.parametrize(
    ("status", "origin", "taken"),
    [
        (TranscodeStatus.DONE, TranscodeOrigin.FOLDER, False),
        (TranscodeStatus.PENDING, TranscodeOrigin.FOLDER, False),
        (TranscodeStatus.CANCELED, TranscodeOrigin.FOLDER, True),
        (TranscodeStatus.CANCELED, TranscodeOrigin.REPACK, False),
    ],
)
async def test_what_was_transcoded_or_canceled_is_not_taken(
    shelf: Shelf, status: TranscodeStatus, origin: TranscodeOrigin, taken: bool
) -> None:
    await shelf.film("ABC-001.mp4")
    [row] = await shelf.seeds(("DMM", 1080, VERIFIED))
    job = TranscodeJob(
        origin=origin, status=status, match_key="abc-1", source="/in/a.mp4", source_size=1, source_mtime_ns=1
    )
    job.version = "DMM"
    job.original_id = row.id if origin is TranscodeOrigin.REPACK else None
    await shelf.repo.add_transcode_jobs([job])

    assert await shelf.take(row) is taken


async def test_a_transcoded_special_does_not_block_the_film(shelf: Shelf) -> None:
    await shelf.film("ABC-001.mp4")
    [row] = await shelf.seeds(("DMM", 1080, VERIFIED))
    job = TranscodeJob(
        origin=TranscodeOrigin.FOLDER,
        status=TranscodeStatus.DONE,
        match_key="abc-1",
        cd=-100,
        version="DMM",
        source="/in/sp.mp4",
        source_size=1,
        source_mtime_ns=1,
    )
    await shelf.repo.add_transcode_jobs([job])

    assert await shelf.take(row)


@pytest.mark.parametrize(
    ("copies", "inside", "chosen"),
    [
        ([], [_video("ABC-001.mp4")], []),
        (["ABC-001.mp4"], [_video("ABC-001.iso")], []),
        (["ABC-001.mp4"], [_video("ABC-001.mp4", seconds=90)], []),
        (["ABC-001.mp4"], [_video("ABC-001.mp4", seconds=None)], ["ABC-001.mp4"]),
        (["ABC-001.mp4"], [_video("花絮.mp4", size=1), _video("ABC-001.mp4")], ["ABC-001.mp4"]),
        (
            ["ABC-001-CD1.mp4", "ABC-001-CD2.mp4"],
            [_video("ABC-001-CD1.mp4", folder="a"), _video("ABC-001-CD2.mp4", folder="b"), _video("花絮.mp4")],
            ["a/ABC-001-CD1.mp4", "b/ABC-001-CD2.mp4"],
        ),
        (["ABC-001-CD1.mp4", "ABC-001-CD2.mp4"], [_video("ABC-001.mp4")], []),
    ],
)
async def test_takes_the_videos_the_library_has(
    shelf: Shelf, copies: list[str], inside: list[PackedFile], chosen: list[str]
) -> None:
    await shelf.film(*copies, duration=60.0)
    [row] = await shelf.seeds(("DMM", 1080, VERIFIED))
    row = await shelf.repo.cloud115_change_original(
        row.id or 0, contents=[item.model_dump(mode="json") for item in inside]
    )

    assert await shelf.take(row) is bool(chosen)

    home = shelf.taken / str(row.id)
    assert sorted(job.source for job in await shelf.jobs()) == [str(home / name) for name in chosen]
    left = {path.relative_to(home).as_posix() for path in home.rglob("*") if path.is_file()}
    assert left == set(chosen), "不转的视频不留着占地方"


@pytest.mark.parametrize("setting", [{"take_repacked": False}, {"output_folder": ""}])
async def test_switched_off(shelf: Shelf, setting: dict[str, object]) -> None:
    await shelf.film("ABC-001.mp4")
    [row] = await shelf.seeds(("DMM", 1080, VERIFIED))
    shelf.change(**setting)
    assert await shelf.take(row) is False and shelf.folders() == set()


async def test_a_folder_that_cannot_be_moved_is_not_taken(shelf: Shelf, monkeypatch: pytest.MonkeyPatch) -> None:
    await shelf.film("ABC-001.mp4")
    [row] = await shelf.seeds(("DMM", 1080, VERIFIED))

    def busy(*_: object) -> list[int]:
        raise PermissionError("被别的程序占用")

    monkeypatch.setattr(intake_module, "_move", busy)
    assert await shelf.take(row) is False and await shelf.jobs() == []


@pytest.mark.parametrize(
    ("size", "free", "full"),
    [(0, 0, False), (10 * _GB - 1, 500 * _GB, False), (10 * _GB, 500 * _GB, True), (1, 50 * _GB, True)],
)
async def test_waits_when_full(shelf: Shelf, monkeypatch: pytest.MonkeyPatch, size: int, free: int, full: bool) -> None:
    """占到上限要等; 硬盘剩下的不够重新打包用也要等, 什么都没留时等也没用."""
    shelf.change(take_max_gb=10)
    if size:
        await shelf.repo.add_transcode_jobs([_kept(1, size)])
    monkeypatch.setattr(intake_module.shutil, "disk_usage", lambda _: _Usage(free))
    spare = 50 * _GB - stops.KEEP_FREE + 1

    assert await shelf.intake.full(shelf.work, spare) is full
    shelf.change(take_max_gb=20)
    assert await shelf.intake.full(shelf.work, spare) is (free == 50 * _GB), "上限调大以后只看硬盘"
    shelf.change(take_repacked=False)
    assert await shelf.intake.full(shelf.work, spare) is False


class _Usage:
    def __init__(self, free: int) -> None:
        self.free = free


def _kept(original_id: int, size: int = 1, name: str = "a.mp4", root: Path = Path("/临时")) -> TranscodeJob:
    source = root / str(original_id) / name
    job = TranscodeJob(origin=TranscodeOrigin.REPACK, source=str(source), source_size=size, source_mtime_ns=1)
    job.original_id = original_id
    return job


@pytest.mark.parametrize(
    ("status", "problem", "gone"),
    [
        (TranscodeStatus.DONE, None, True),
        (TranscodeStatus.SKIPPED, TranscodeProblem.SMALL_SAVING, True),
        (TranscodeStatus.CANCELED, None, True),
        (TranscodeStatus.PROBLEM, TranscodeProblem.UNSUPPORTED, True),
        (TranscodeStatus.PROBLEM, TranscodeProblem.TARGET_TAKEN, False),
        (TranscodeStatus.WAITING, TranscodeProblem.HELD, False),
    ],
)
async def test_files_go_when_nothing_needs_them(
    shelf: Shelf, status: TranscodeStatus, problem: TranscodeProblem | None, gone: bool
) -> None:
    """一份里有两集时, 两集都用完才删."""
    for name in ("a.mp4", "b.mp4"):
        path = shelf.taken / "7" / "正片" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    jobs = [_kept(7, name=f"正片/{name}", root=shelf.taken) for name in ("a.mp4", "b.mp4")]
    first, second = await shelf.repo.add_transcode_jobs(jobs)

    first = await shelf.repo.change_transcode_job(first.id or 0, status=TranscodeStatus.DONE)
    await shelf.intake.release(first)
    assert shelf.folders() == {"7"}
    second = await shelf.repo.change_transcode_job(second.id or 0, status=status, problem=problem)
    await shelf.intake.release(second)

    assert shelf.folders() == (set() if gone else {"7"})


async def test_other_sources_are_never_deleted(shelf: Shelf, tmp_path: Path) -> None:
    source = tmp_path / TAKEN_FOLDER / "1" / "a.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"x")
    job = TranscodeJob(origin=TranscodeOrigin.PICKED, source=str(source), source_size=1, source_mtime_ns=1)
    [job] = await shelf.repo.add_transcode_jobs([job])
    await shelf.intake.release(await shelf.repo.change_transcode_job(job.id or 0, status=TranscodeStatus.DONE))
    assert source.exists()


async def test_leftovers_go_at_startup(shelf: Shelf) -> None:
    for name in ("1", "2", "用户的"):
        (shelf.taken / name).mkdir(parents=True)
    await shelf.repo.add_transcode_jobs([_kept(1)])
    await shelf.intake.tidy()
    assert shelf.folders() == {"1", "用户的"}
