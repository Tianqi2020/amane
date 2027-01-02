"""转码成品上传: 什么时候排队, 传到哪, 出错后接着做."""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.cloud115.api import Rejected, Unreachable
from amane.cloud115.classify import match_key
from amane.cloud115.jobs.records import CloudFile, JobFile, JobPlan, plan_of
from amane.config.manager import DiscardConfig
from amane.db.cloud115_models import Cloud115Job, Cloud115JobKind, Cloud115JobProblem, Cloud115JobStatus
from amane.db.transcode_models import (
    SavedFile,
    TranscodeJob,
    TranscodeOrigin,
    TranscodeStatus,
    TranscodeStep,
    TurnStage,
)
from amane.library.pack_io import MEDIA_NAME
from amane.transcode.records import turn_of
from amane.transcode.turn import clear_local

from ..repack.bench import KEY, VIDEO

if TYPE_CHECKING:
    from .bench import JobBench

FOLDER = "/原档/未分类/ABC/ABC-123"
TAIL = "1080P-30fps.rar"

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _replaced(bench: JobBench, folder: Path, name: str = "ABC-123", **changes: object) -> TranscodeJob:
    """转好并换进片库的一份, 本机还留着."""
    output = folder / "转好的" / "ABC-123" / f"{name}.mp4"
    output.parent.mkdir(parents=True, exist_ok=True)
    body = VIDEO + name.encode()
    output.write_bytes(body)
    values: dict[str, object] = {
        "origin": TranscodeOrigin.PICKED,
        "status": TranscodeStatus.DONE,
        "step": TranscodeStep.FINISHED,
        "number": "ABC-123",
        "match_key": match_key("ABC-123"),
        "source": f"/in/{name}.mkv",
        "source_size": 9,
        "source_mtime_ns": 1,
        "version": "DMM",
        "output": str(output),
        "output_size": len(body),
        "output_sha1": hashlib.sha1(body, usedforsecurity=False).hexdigest().upper(),
        "replaced_at": datetime.now(UTC),
    }
    [job] = await bench.repo.add_transcode_jobs([TranscodeJob.model_validate(values | changes)])
    return job


async def _queue(bench: JobBench) -> Cloud115Job:
    await bench.scan()
    kind = Cloud115JobKind.TRANSCODED
    return await bench.service.add(Cloud115Job(kind=kind, number="ABC-123", match_key=match_key("ABC-123")))


async def _now(bench: JobBench, job: TranscodeJob) -> TranscodeJob:
    row = await bench.repo.transcode_job(job.id or 0)
    assert row is not None
    return row


def _auto(bench: JobBench) -> None:
    transcode = bench.hot.transcode.model_copy(update={"upload_replaced": True})
    bench.hot = bench.hot.model_copy(update={"transcode": transcode})


@pytest.mark.parametrize(
    ("version", "folder", "indexed"), [("DMM", "DMM-NAS版", "DMM"), (None, "NAS版", None), ("没有这个", "NAS版", None)]
)
async def test_goes_to_the_transcoded_folder_of_its_source(
    bench: JobBench, tmp_path: Path, version: str | None, folder: str, indexed: str | None
) -> None:
    made = await _replaced(bench, tmp_path, version=version)

    job = await bench.settled(await _queue(bench))

    assert (job.status, job.problem, job.detail) == (Cloud115JobStatus.DONE, None, None)
    name = f"{FOLDER}/{folder}/ABC-123-{folder}-v01-{TAIL}"
    assert bench.on_cloud() == {name}
    [node] = [i for i in bench.cloud.nodes if bench.cloud.path_of(i) == name]
    packed = json.loads(bench.courier.content[node])
    assert packed["password"] == KEY.password
    assert bytes.fromhex(packed["files"]["ABC-123.mp4"]) == VIDEO + b"ABC-123" and MEDIA_NAME in packed["files"]
    marks = await bench.repo.cloud115_marks([node])
    assert (marks[node].version if node in marks else None) == indexed
    [pack] = await bench.repo.list_discard_packs()
    assert (pack.remote_path, pack.retired_at) == (name, None)
    assert (await _now(bench, made)).uploaded_at is not None
    assert not list((tmp_path / "bench").rglob("*.rar"))


@pytest.mark.parametrize(
    ("fetched", "verified", "root"),
    [
        ("AB" * 20, False, "未核实"),
        ("ab" * 20, False, "未核实"),
        ("AB" * 20, True, "未分类"),
        ("CD" * 20, False, "未分类"),
    ],
    ids=["取回时没核实过", "不分大小写", "取回时核实过", "取回的是另一份"],
)
async def test_an_unverified_original_stays_unverified(
    bench: JobBench, tmp_path: Path, fetched: str, verified: bool, root: str
) -> None:
    plan = JobPlan(files=[JobFile(name="ABC-123.mkv", size=9, sha1=fetched)], version="DMM", verified=verified)
    row = Cloud115Job(kind=Cloud115JobKind.FETCH, number="ABC-123", match_key=match_key("ABC-123"))
    row.plan, row.status = plan.model_dump(mode="json"), Cloud115JobStatus.DONE
    await bench.repo.cloud115_add_job(row)
    await _replaced(bench, tmp_path, source_sha1="AB" * 20)

    job = await bench.settled(await _queue(bench))

    assert (job.status, job.problem, job.detail) == (Cloud115JobStatus.DONE, None, None)
    assert bench.on_cloud() == {f"/原档/{root}/ABC/ABC-123/DMM-NAS版/ABC-123-DMM-NAS版-v01-{TAIL}"}


async def test_each_transcode_sent_gets_the_next_number(bench: JobBench, tmp_path: Path) -> None:
    await _replaced(bench, tmp_path)
    assert (await bench.settled(await _queue(bench))).status == Cloud115JobStatus.DONE
    await _replaced(bench, tmp_path, "ABC-123-again")
    assert (await bench.settled(await _queue(bench))).status == Cloud115JobStatus.DONE

    assert bench.on_cloud() == {f"{FOLDER}/DMM-NAS版/ABC-123-DMM-NAS版-v0{n}-{TAIL}" for n in (1, 2)}


async def test_numbers_are_kept_and_never_given_twice(bench: JobBench, tmp_path: Path) -> None:
    """按换进过片库或传过 115 的先后数, 各光盘、各区分值分开; 换回、重做都不会用到给过的号."""
    repo = bench.repo

    async def number(job: TranscodeJob) -> int:
        return await repo.transcode_generation(job.id or 0)

    first = await _replaced(bench, tmp_path, "a")
    unused = await _replaced(bench, tmp_path, "b", replaced_at=None)
    third = await _replaced(bench, tmp_path, "c")
    disc = await _replaced(bench, tmp_path, "d", cd=2)
    other = await _replaced(bench, tmp_path, "e", variant="乙")
    assert [await number(job) for job in (first, third, disc, other)] == [1, 2, 1, 1]
    assert await number(unused) == 3

    await repo.change_transcode_job(first.id or 0, replaced_at=None)
    assert await number(first) == 1
    after = await _replaced(bench, tmp_path, "f")
    assert await number(after) == 4
    await repo.change_transcode_job(first.id or 0, output_sha1="AB" * 20)
    assert await number(first) == 5


async def test_queues_itself_once_for_each_replacement(bench: JobBench, tmp_path: Path) -> None:
    first = await _replaced(bench, tmp_path, "ABC-123-CD1", cd=1)
    await bench.scan()
    bench.service.start()
    await asyncio.sleep(0.1)
    assert await bench.repo.cloud115_jobs_asked(Cloud115JobKind.TRANSCODED) == {}

    _auto(bench)
    await _sent(bench, first)
    second = await _replaced(bench, tmp_path, "ABC-123-CD2", cd=2)
    await _sent(bench, second)

    names = {f"{FOLDER}/DMM-NAS版/ABC-123-CD{cd}-DMM-NAS版-v01-{TAIL}" for cd in (1, 2)}
    assert bench.on_cloud() == names and bench.courier.uploads == 2


async def _sent(bench: JobBench, job: TranscodeJob) -> None:
    for _ in range(1000):
        if (await _now(bench, job)).uploaded_at is not None:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("没有传")


async def test_a_canceled_upload_is_not_queued_again(bench: JobBench, tmp_path: Path) -> None:
    await _replaced(bench, tmp_path)
    job = await _queue(bench)
    assert await bench.service.cancel(job.id or 0)
    _auto(bench)
    bench.service.start()

    await asyncio.sleep(0.1)

    assert bench.on_cloud() == set() and bench.courier.uploads == 0


@pytest.mark.parametrize(
    ("case", "problem"),
    [
        ("gone", Cloud115JobProblem.PACK_MISSING),
        ("changed", Cloud115JobProblem.PACK_MISSING),
        ("password", Cloud115JobProblem.NO_PASSWORD),
        ("space", Cloud115JobProblem.NO_SPACE),
    ],
)
async def test_stops_before_sending(
    bench: JobBench, tmp_path: Path, case: str, problem: Cloud115JobProblem, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = await _replaced(bench, tmp_path)
    output = tmp_path / "转好的" / "ABC-123" / "ABC-123.mp4"
    if case == "gone":
        output.unlink()
    elif case == "changed":
        output.write_bytes(b"other")
    elif case == "password":
        discard = DiscardConfig(rar_path=bench.hot.discard.rar_path)
        bench.hot = bench.hot.model_copy(update={"discard": discard})
    elif case == "space":
        monkeypatch.setattr("amane.cloud115.jobs.service.local_limit", lambda *_: 10)

    job = await bench.settled(await _queue(bench))

    assert job.problem == problem, job.detail
    assert bench.on_cloud() == set() and (await _now(bench, made)).uploaded_at is None
    assert [pack for pack in await bench.repo.list_discard_packs() if pack.retired_at is None] == []


async def test_a_retry_sends_only_what_is_left(bench: JobBench, tmp_path: Path) -> None:
    """两张光盘, 第二张的文件一时不在: 重试时第一张不重传."""
    first = await _replaced(bench, tmp_path, "ABC-123-CD1", cd=1)
    second = await _replaced(bench, tmp_path, "ABC-123-CD2", cd=2)
    output = Path(second.output or "")
    away = output.rename(tmp_path / "away.mp4")

    job = await bench.settled(await _queue(bench))

    assert (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.PACK_MISSING)
    assert (await _now(bench, first)).uploaded_at is not None and (await _now(bench, second)).uploaded_at is None
    away.rename(output)
    assert await bench.service.retry(job.id or 0)
    job = await bench.settled(job)
    assert job.status == Cloud115JobStatus.DONE, job.detail
    assert (await _now(bench, second)).uploaded_at is not None
    assert bench.courier.uploads == 2 and len(bench.on_cloud()) == 2 and len(plan_of(job).files) == 2


async def test_a_refused_pack_gives_its_key_back(bench: JobBench, tmp_path: Path) -> None:
    """没传成的包删掉, 登记也退役, 不然删不掉那把钥匙."""
    await _replaced(bench, tmp_path)
    bench.courier.fail["upload"] = [Rejected("不收")]

    job = await bench.settled(await _queue(bench))

    assert (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.REJECTED)
    [pack] = await bench.repo.list_discard_packs()
    assert pack.retired_at is not None and not list((tmp_path / "bench").rglob("*.rar"))
    assert await bench.service.retry(job.id or 0)
    assert (await bench.settled(job)).status == Cloud115JobStatus.DONE


async def _swappable(
    bench: JobBench, tmp_path: Path, source: str = "/in/ABC-123.mkv"
) -> tuple[TranscodeJob, Path, Path]:
    """片库里一部片, 旧的影片与 NFO 已经存到本机 (``SAVED``). 返回这一件、片库里的影片与 NFO."""
    folder = tmp_path / "lib" / "ABC-123"
    folder.mkdir(parents=True)
    video, nfo = folder / "ABC-123.mp4", folder / "ABC-123.nfo"
    video.write_bytes(VIDEO + b"old")
    nfo.write_bytes(b"old nfo")
    library = await bench.repo.create_library("lib", str(folder.parent))
    film = await bench.repo.upsert_metadata("ABC-123")
    media = await bench.repo.create_media_file(library.id or 0, path=str(video), size=1, metadata_id=film.id)
    row = await _replaced(bench, tmp_path, media_file_id=media.id, replaced_at=None, source=source)
    keep = tmp_path / "keep" / "ABC-123"
    keep.mkdir(parents=True)
    saved: list[SavedFile] = []
    for original in (video, nfo):
        copy = keep / original.name
        copy.write_bytes(original.read_bytes())
        sha1 = hashlib.sha1(original.read_bytes(), usedforsecurity=False).hexdigest().upper()
        saved.append(
            SavedFile(
                name=original.name,
                path=str(copy),
                size=copy.stat().st_size,
                sha1=sha1,
                mtime_ns=1,
                video=original == video,
            )
        )
    await bench.repo.change_transcode_turn(row.id or 0, frm=None, stage=TurnStage.SAVED, folder=str(keep), files=saved)
    return row, video, nfo


def _write_new(row: TranscodeJob, video: Path, nfo: Path) -> None:
    """当作换进了片库、写好了新内容."""
    video.write_bytes(Path(row.output or "").read_bytes())
    nfo.write_bytes(b"new nfo")


async def test_sends_the_old_one_then_the_new_one_and_confirms(bench: JobBench, tmp_path: Path) -> None:
    row, video, nfo = await _swappable(bench, tmp_path)

    job = await bench.settled(await _queue(bench))

    assert (job.status, job.problem, job.detail) == (Cloud115JobStatus.DONE, None, None)
    turn = turn_of(await _now(bench, row))
    assert turn.stage == TurnStage.ARCHIVED and turn.old is not None and turn.old.extras is not None
    assert "v00" in turn.old.video.path and turn.old.extras.path.endswith(".data")
    assert {turn.old.video.path, turn.old.extras.path} <= bench.on_cloud()

    _write_new(row, video, nfo)
    await bench.repo.change_transcode_turn(row.id or 0, frm=None, stage=TurnStage.WRITTEN)
    job = await bench.settled(await _queue(bench))

    assert (job.status, job.problem, job.detail) == (Cloud115JobStatus.DONE, None, None)
    turn = turn_of(await _now(bench, row))
    assert turn.stage == TurnStage.CONFIRMED and turn.new is not None and turn.new.extras is not None
    assert "v01" in turn.new.video.path
    assert len(bench.on_cloud()) == 4


async def test_a_failed_transfer_is_told_once_and_retried_on_request(bench: JobBench, tmp_path: Path) -> None:
    _auto(bench)
    row = await _replaced(bench, tmp_path, replaced_at=None)
    keep = tmp_path / "keep"
    keep.mkdir()
    gone = SavedFile(name="ABC-123.mp4", path=str(keep / "no.mp4"), size=3, sha1="AB" * 20, mtime_ns=1, video=True)
    await bench.repo.change_transcode_turn(
        row.id or 0, frm=None, stage=TurnStage.SAVED, folder=str(keep), files=[gone], moved_at=datetime.now(UTC)
    )

    job = await bench.settled(await _queue(bench))

    assert job.status == Cloud115JobStatus.PROBLEM
    turn = turn_of(await _now(bench, row))
    assert turn.stage == TurnStage.SAVED and "传到 115 没成" in turn.problem
    await bench.service._queue_transcoded()
    assert turn_of(await _now(bench, row)).asked_at == turn.asked_at, "有问题的不自动再排"

    await bench.repo.change_transcode_turn(row.id or 0, frm=None, problem="", moved_at=datetime.now(UTC))
    await bench.service._queue_transcoded()
    assert turn_of(await _now(bench, row)).asked_at not in (None, turn.asked_at)


@pytest.mark.parametrize("lost", ["old", "new"])
async def test_nothing_is_cleared_until_everything_is_on_115(bench: JobBench, tmp_path: Path, lost: str) -> None:
    """云下载取回的原视频 (只记了 ``cloud_files``): 不在了什么都不删; 放回去、又缺一个包, 「接着做」只补传那个."""
    apart = tmp_path / "originals"
    source = apart / "ABC-123" / "ABC-123.mkv"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"original!")
    transcode = bench.hot.transcode.model_copy(update={"source_folder": str(apart)})
    bench.hot = bench.hot.model_copy(update={"transcode": transcode})
    row, video, nfo = await _swappable(bench, tmp_path, source=str(source))
    original = bench.courier.put("/云下载/ABC-123/ABC-123.mkv", b"original!")
    node = bench.cloud.nodes[original]
    path = bench.cloud.path_of(original)
    on_115 = CloudFile(id=original, parent_id=node.parent_id, name=node.name, path=path, size=9)
    plan = JobPlan(files=[JobFile(name=source.name, size=9, local_path=str(source))], cloud_files=[on_115])
    record = Cloud115Job(kind=Cloud115JobKind.FETCH, number="ABC-123", match_key=match_key("ABC-123"))
    record.plan, record.status = plan.model_dump(mode="json"), Cloud115JobStatus.DONE
    await bench.repo.cloud115_add_job(record)
    _write_new(row, video, nfo)
    await bench.repo.change_transcode_turn(row.id or 0, frm=None, stage=TurnStage.WRITTEN)
    await bench.cloud.delete(original)
    local = [tmp_path / "keep" / "ABC-123" / "ABC-123.mp4", Path(row.output or ""), source]

    job = await bench.settled(await _queue(bench))

    assert job.status == Cloud115JobStatus.DONE, job.detail
    await clear_local(bench.repo, await _now(bench, row), bench.hot)
    turn = turn_of(await _now(bench, row))
    assert turn.stage == TurnStage.WRITTEN and "原视频" in turn.problem
    assert all(item.exists() for item in local)

    await bench.cloud.restore(f"rb{original}")
    packs = turn.old if lost == "old" else turn.new
    assert packs is not None and packs.extras is not None
    await bench.cloud.delete(packs.extras.id)
    sent = bench.courier.uploads
    await bench.repo.change_transcode_turn(row.id or 0, frm=None, problem="", moved_at=datetime.now(UTC))
    job = await bench.settled(await _queue(bench))

    assert job.status == Cloud115JobStatus.DONE, job.detail
    assert bench.courier.uploads == sent + 1
    turn = turn_of(await _now(bench, row))
    assert turn.stage == TurnStage.CONFIRMED and turn.old is not None and turn.new is not None
    on_cloud = [pack.path for made in (turn.old, turn.new) for pack in (made.video, made.extras) if pack]
    assert len(set(on_cloud)) == 4 and set(on_cloud) <= bench.on_cloud()

    await clear_local(bench.repo, await _now(bench, row), bench.hot)

    assert turn_of(await _now(bench, row)).stage == TurnStage.CLEARED
    assert not any(item.exists() for item in local)
    assert video.read_bytes() == VIDEO + b"ABC-123" and nfo.read_bytes() == b"new nfo"


async def test_an_interrupted_upload_sends_only_the_missing_pack(
    bench: JobBench, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """视频包传了、内容包没传就断了: 重跑只传内容包; 两个都传完以后再跑不重传."""
    row, _, _ = await _swappable(bench, tmp_path)
    real, broken = bench.courier.upload, [True]

    async def upload(path: Path, *, folder_id: str, name: str, sha1: str) -> object:
        if name.endswith(".data") and broken[0]:
            broken[0] = False
            raise Rejected("不收")
        return await real(path, folder_id=folder_id, name=name, sha1=sha1)

    monkeypatch.setattr(bench.courier, "upload", upload)

    job = await bench.settled(await _queue(bench))

    assert job.status == Cloud115JobStatus.PROBLEM
    turn = turn_of(await _now(bench, row))
    assert turn.stage == TurnStage.SAVED and turn.old is not None and turn.old.extras is None
    assert bench.courier.uploads == 1 and bench.on_cloud() == {turn.old.video.path}

    assert await bench.service.retry(job.id or 0)
    job = await bench.settled(job)

    assert job.status == Cloud115JobStatus.DONE, job.detail
    done = turn_of(await _now(bench, row))
    assert done.stage == TurnStage.ARCHIVED and done.old is not None and done.old.extras is not None
    assert done.old.video == turn.old.video
    both = {done.old.video.path, done.old.extras.path}
    assert bench.courier.uploads == 2 and bench.on_cloud() == both

    await bench.repo.change_transcode_turn(row.id or 0, frm=None, stage=TurnStage.SAVED)
    job = await bench.settled(await _queue(bench))

    assert job.status == Cloud115JobStatus.DONE, job.detail
    assert turn_of(await _now(bench, row)).stage == TurnStage.ARCHIVED
    assert bench.courier.uploads == 2 and bench.on_cloud() == both


async def test_cancel_leaves_no_gap_for_a_new_transfer(
    bench: JobBench, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(Q556) 取消做到一半时服务正好在排自动上传: 件上还没记原因, 也不能再排一件."""
    row, _video, _nfo = await _swappable(bench, tmp_path)
    job = await _queue(bench)
    _auto(bench)
    others: list[asyncio.Task[None]] = []
    drop = bench.service._drop_files

    async def drop_while_the_loop_looks(job_id: int) -> None:
        others.append(asyncio.create_task(bench.service._queue_transcoded()))
        await asyncio.sleep(0.2)
        await drop(job_id)

    monkeypatch.setattr(bench.service, "_drop_files", drop_while_the_loop_looks)
    assert await bench.service.cancel(job.id or 0)
    await asyncio.gather(*others)

    live = (await bench.repo.cloud115_live_jobs([job.match_key])).get(job.match_key, [])
    assert live == []
    assert "已取消" in turn_of(await _now(bench, row)).problem


async def test_a_server_error_from_115_shows_on_the_job(
    bench: JobBench, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(Q556) 115 回 5xx 时还是等一会儿再试, 但这一件不能一直显示「进行中」."""
    await _replaced(bench, tmp_path)
    job = await _queue(bench)

    async def refuse(*_: object) -> None:
        raise Unreachable("115 服务端出错", code=500)

    monkeypatch.setattr(bench.service, "_work", refuse)
    bench.service.start()
    for _ in range(500):
        row = await bench.repo.cloud115_job(job.id or 0)
        assert row is not None
        if row.status == Cloud115JobStatus.WAITING:
            break
        await asyncio.sleep(0.01)
    assert row.status == Cloud115JobStatus.WAITING
    assert row.detail is not None and "500" in row.detail and row.wait_until is not None
