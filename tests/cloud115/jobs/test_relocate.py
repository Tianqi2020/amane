"""换了取回文件夹: 只搬还没入库的, 断了接着搬, 不覆盖."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.cloud115.classify import match_key
from amane.cloud115.jobs.records import plan_of
from amane.cloud115.jobs.relocate import left_behind
from amane.db.cloud115_models import Cloud115Job, Cloud115JobKind, Cloud115JobProblem, Cloud115JobStatus
from amane.db.repos.processing_holds import HoldEntry

from ..repack.bench import VIDEO, archive

if TYPE_CHECKING:
    from .bench import JobBench

pytestmark = pytest.mark.asyncio(loop_scope="function")

FILES = {"ABC-123/ABC-123.mp4", "ABC-123/花絮/a.jpg"}


def _files(root: Path) -> set[str]:
    return {path.relative_to(root).as_posix() for path in root.rglob("*")}


async def _fetched(bench: JobBench) -> tuple[Path, Path]:
    """取回一部片, 再把文件夹换成 ``新``. 返回旧、新两个文件夹."""
    old = Path(bench.hot.cloud115.fetch_folder)
    new = old.with_name("新")
    new.mkdir()
    file_id = bench.courier.put("/片/DMM/ABC-123.rar", archive({"ABC-123.mp4": VIDEO, "花絮/a.jpg": b"2"}))
    await bench.scan()
    assert (await bench.fetch("ABC-123", file_id)).status == Cloud115JobStatus.DONE
    bench.change(fetch_folder=str(new))
    return old, new


async def _move(bench: JobBench) -> Cloud115Job:
    job = Cloud115Job(kind=Cloud115JobKind.RELOCATE, number="ABC-123", match_key=match_key("ABC-123"))
    return await bench.settled(await bench.service.add(job))


async def test_fetched_films_follow_the_folder(bench: JobBench) -> None:
    old, new = await _fetched(bench)
    [left] = await left_behind(bench.repo, str(new))
    assert {item.name for item in left.files} == {"ABC-123.mp4", "a.jpg"} and left.size == len(VIDEO) + 1

    job = await _move(bench)

    assert (job.status, job.detail, job.size) == (Cloud115JobStatus.DONE, None, len(VIDEO) + 1)
    assert _files(new) == {"ABC-123", "ABC-123/花絮", *FILES} and _files(old) == set()
    assert await left_behind(bench.repo, str(new)) == []
    [fetched] = await bench.repo.cloud115_done_jobs(match_key("ABC-123"), Cloud115JobKind.FETCH)
    assert {item.local_path for item in plan_of(fetched).files} == {str(new / name) for name in FILES}


async def test_imported_films_belong_to_the_library(bench: JobBench) -> None:
    old, new = await _fetched(bench)
    library = await bench.repo.create_library(name="库", path=str(old))
    assert library.id is not None
    await bench.repo.create_media_file(library.id, path=str(old / "ABC-123" / "ABC-123.mp4"), number="ABC-123")

    assert await left_behind(bench.repo, str(new)) == []
    assert (await _move(bench)).status == Cloud115JobStatus.DONE
    assert _files(new) == set() and _files(old) > FILES


async def test_goes_on_after_an_interruption(bench: JobBench) -> None:
    """一个已经搬完, 一个断在复制之后、原文件还没删."""
    old, new = await _fetched(bench)
    (new / "ABC-123" / "花絮").mkdir(parents=True)
    (old / "ABC-123" / "花絮" / "a.jpg").rename(new / "ABC-123" / "花絮" / "a.jpg")
    shutil.copyfile(old / "ABC-123" / "ABC-123.mp4", new / "ABC-123" / "ABC-123.mp4")

    assert (await _move(bench)).status == Cloud115JobStatus.DONE

    assert _files(new) > FILES and not any(path.is_file() for path in old.rglob("*"))
    assert await left_behind(bench.repo, str(new)) == []


async def test_never_overwrites(bench: JobBench) -> None:
    old, new = await _fetched(bench)
    (new / "ABC-123").mkdir()
    (new / "ABC-123" / "ABC-123.mp4").write_bytes(b"other")

    job = await _move(bench)

    assert (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.TARGET_TAKEN)
    assert (new / "ABC-123" / "ABC-123.mp4").read_bytes() == b"other" and _files(old) > FILES


async def test_held_films_stay(bench: JobBench) -> None:
    old, _ = await _fetched(bench)
    await bench.repo.add_processing_holds([HoldEntry("ABC-123")])

    job = await _move(bench)

    assert (job.status, job.problem) == (Cloud115JobStatus.WAITING, Cloud115JobProblem.HELD)
    assert _files(old) > FILES
