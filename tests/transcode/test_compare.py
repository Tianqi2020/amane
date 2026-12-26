"""与片库里现有的一份比: 对应到哪个文件, 帧对不齐怎么办, 比不了时说明原因."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.concurrency.detached import Stalled
from amane.config.manager import TranscodeConfig
from amane.db.models import MediaFile
from amane.db.repos import HoldEntry
from amane.db.transcode_models import TranscodeJob, TranscodeOrigin, TranscodeVerdict
from amane.library.presence import RootState
from amane.transcode import compare as comparing
from amane.transcode import runner
from amane.transcode.compare import compare, copy_of, judge, library_score
from amane.transcode.encoder import Tools
from amane.transcode.records import TranscodePlan, TranscodeWaits
from amane.transcode.runner import Source, Transcoder

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


@pytest.mark.parametrize(
    ("old", "new", "old_size", "new_size", "verdict"),
    [
        (90.0, 92.0, 100, 300, TranscodeVerdict.BETTER),
        (90.0, 90.2, 100, 80, TranscodeVerdict.SMALLER),
        (90.0, 89.8, 100, 80, TranscodeVerdict.SMALLER),
        (90.0, 90.2, 100, 99, TranscodeVerdict.WORSE),
        (92.0, 90.0, 100, 50, TranscodeVerdict.WORSE),
        (92.0, None, 100, 50, TranscodeVerdict.UNKNOWN),
        (92.0, 95.0, 100, None, TranscodeVerdict.UNKNOWN),
    ],
)
async def test_judge(
    old: float, new: float | None, old_size: int, new_size: int | None, verdict: TranscodeVerdict
) -> None:
    assert judge(old, new, old_size, new_size) is verdict


@pytest.mark.parametrize(
    ("cd", "expected"), [(None, "/lib/ABC-123.mp4"), (2, "/lib/ABC-123-cd2.mp4"), (3, None)], ids=str
)
async def test_the_copy_of_the_same_part(cd: int | None, expected: str | None) -> None:
    sizes = {"ABC-123.mp4": 9, "ABC-123.old.mp4": 5, "ABC-123-cd1.mp4": 50, "ABC-123-cd2.mp4": 40}
    copies = [MediaFile(library_id=1, path=f"/lib/{name}", path_key="", size=size) for name, size in sizes.items()]
    job = TranscodeJob(origin=TranscodeOrigin.PICKED, source="/in/a.mp4", source_size=1, source_mtime_ns=1, cd=cd)
    found = copy_of(job, copies)
    assert (found.path if found is not None else None) == expected


def _make(tools: Tools, film: Path, target: Path, *options: str) -> Path:
    target.parent.mkdir(exist_ok=True)
    codec = ["-map", "0:v", "-c:v", "libx264", "-crf", "12", "-preset", "veryfast"]
    subprocess.run([tools.ffmpeg, "-v", "error", "-i", film, *codec, *options, target], check=True)
    return target


@pytest.mark.parametrize(
    ("options", "verdict", "note"),
    [
        (("-vf", "trim=start_frame=1,setpts=PTS-STARTPTS"), TranscodeVerdict.WORSE, ""),
        (("-vf", "scale=240:-2"), TranscodeVerdict.BETTER, ""),
        (("-t", "6"), TranscodeVerdict.UNKNOWN, "时长差 6 秒"),
        (None, TranscodeVerdict.UNKNOWN, "ABC-123.mp4"),
    ],
    ids=["开头少一帧", "缩小过", "剪短过", "坏文件"],
)
async def test_scores_both_against_the_original(
    repo: Repository,
    tools: Tools,
    film: Path,
    tmp_path: Path,
    options: tuple[str, ...] | None,
    verdict: TranscodeVerdict,
    note: str,
) -> None:
    path = tmp_path / "lib" / "ABC-123.mp4"
    if options is None:
        path.parent.mkdir()
        path.write_bytes(b"broken")
    else:
        _make(tools, film, path, *options)
    media = await _in_library(repo, path)
    outcome = await compare(_job(film), _transcoder(repo, tools, tmp_path))
    assert (outcome.verdict, outcome.media_file_id) == (verdict, media.id), outcome.compared
    assert outcome.compared is not None and outcome.compared.path == str(path)
    assert note in outcome.compared.note
    if verdict is not TranscodeVerdict.UNKNOWN:
        old = outcome.compared.old_score
        assert old is not None and outcome.compared.new_score == 80
        assert 0 < old < 80 if verdict is TranscodeVerdict.BETTER else old > 80


@pytest.mark.parametrize(
    ("options", "scored"),
    [(("-vf", "scale=240:-2"), True), (("-t", "6"), False), (None, False)],
    ids=["缩小过", "剪短过", "坏文件"],
)
async def test_the_library_copy_is_scored_on_its_own(
    repo: Repository, tools: Tools, film: Path, tmp_path: Path, options: tuple[str, ...] | None, scored: bool
) -> None:
    path = tmp_path / "lib" / "ABC-123.mp4"
    if options is None:
        path.parent.mkdir()
        path.write_bytes(b"broken")
    else:
        _make(tools, film, path, *options)
    await _in_library(repo, path)
    found = await library_score(_job(film), _transcoder(repo, tools, tmp_path))
    assert (found is not None and 0 < found.score <= 100) is scored


async def test_a_known_score_is_used_until_the_copy_changes(
    repo: Repository, tools: Tools, film: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _make(tools, film, tmp_path / "lib" / "ABC-123.mp4", "-vf", "scale=240:-2")
    await _in_library(repo, path)
    measured: list[Path] = []

    async def measure(_job: TranscodeJob, path: Path, _transcoder: Transcoder) -> tuple[None, float]:
        measured.append(path)
        return None, 90.0

    monkeypatch.setattr(comparing, "_measure", measure)
    transcoder = _transcoder(repo, tools, tmp_path)
    job = _job(film)
    found = await library_score(job, transcoder)
    assert found is not None
    job.plan = TranscodePlan(library=found).model_dump(mode="json")
    assert await library_score(job, transcoder) == found and len(measured) == 1
    os.utime(path, ns=(found.mtime_ns + 10**9, found.mtime_ns + 10**9))
    changed = await library_score(job, transcoder)
    assert changed is not None and changed.mtime_ns != found.mtime_ns and len(measured) == 2


async def test_no_library_copy_no_score(repo: Repository, tools: Tools, film: Path, tmp_path: Path) -> None:
    transcoder = _transcoder(repo, tools, tmp_path)
    assert await library_score(_job(film), transcoder) is None
    await _in_library(repo, film)
    assert await library_score(_job(film), transcoder) is None, "就是原档自己"


async def test_a_disconnected_library_is_not_a_missing_copy(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "a.mp4"
    source.write_bytes(b"x")
    await _in_library(repo, tmp_path / "lib" / "ABC-123.mp4")

    async def fails(_self: Transcoder, _job: TranscodeJob) -> Source:
        raise OSError(59, "网络错误")

    monkeypatch.setattr(Transcoder, "open", fails)
    monkeypatch.setattr(runner, "probe_root", lambda _root: RootState.UNREACHABLE)
    with pytest.raises(Stalled):
        await library_score(_job(source), _transcoder(repo, Tools(Path("ffmpeg"), Path("ffprobe")), tmp_path))


async def test_nothing_to_compare_with(repo: Repository, tools: Tools, film: Path, tmp_path: Path) -> None:
    transcoder = _transcoder(repo, tools, tmp_path)
    assert (await compare(_job(film), transcoder)).verdict is TranscodeVerdict.ABSENT
    await _in_library(repo, film)
    assert (await compare(_job(film), transcoder)).verdict is TranscodeVerdict.ORIGINAL


async def test_held_films_are_left_alone(repo: Repository, tools: Tools, film: Path, tmp_path: Path) -> None:
    await _in_library(repo, tmp_path / "ABC-123.mp4")
    await repo.add_processing_holds([HoldEntry("ABC-123")])
    with pytest.raises(TranscodeWaits):
        await compare(_job(film), _transcoder(repo, tools, tmp_path))


async def _in_library(repo: Repository, path: Path) -> MediaFile:
    library = await repo.create_library("lib", str(path.parent))
    metadata = await repo.upsert_metadata("ABC-123")
    return await repo.create_media_file(library.id or 0, path=str(path), size=1, metadata_id=metadata.id)


def _job(film: Path) -> TranscodeJob:
    stat = film.stat()
    return TranscodeJob(
        origin=TranscodeOrigin.PICKED,
        number="ABC-123",
        source=str(film),
        source_size=stat.st_size,
        source_mtime_ns=stat.st_mtime_ns,
        output_size=1000,
        plan=TranscodePlan(scores=[79, 81]).model_dump(mode="json"),
    )


def _transcoder(repo: Repository, tools: Tools, tmp_path: Path) -> Transcoder:
    config = TranscodeConfig(hardware_decode=False, score_threads=2)
    return Transcoder(repo=repo, tools=tools, config=config, output=tmp_path, work=tmp_path / "work", window_s=0.4)
