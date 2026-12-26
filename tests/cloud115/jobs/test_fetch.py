"""取回本机: 挑哪一份、解开什么、放在哪, 不覆盖, 中断后接着做."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.cloud115.api import Rejected, Unreachable
from amane.cloud115.classify import match_key
from amane.cloud115.jobs import local
from amane.cloud115.jobs.copies import copies_of, together
from amane.cloud115.jobs.records import plan_of
from amane.cloud115.repack.table import refresh_originals
from amane.config.manager import Cloud115Grade, Cloud115Source, DiscardConfig
from amane.db.cloud115_models import Cloud115JobProblem, Cloud115JobStatus, Cloud115OriginalStatus
from amane.db.repos.processing_holds import HoldEntry

from ..repack.bench import KEY, VIDEO, archive, sha1_of
from .bench import until

if TYPE_CHECKING:
    from .bench import JobBench

pytestmark = pytest.mark.asyncio(loop_scope="function")


def _home(bench: JobBench) -> Path:
    return Path(bench.hot.cloud115.fetch_folder)


def _placed(bench: JobBench) -> dict[str, bytes]:
    home = _home(bench)
    return {path.relative_to(home).as_posix(): path.read_bytes() for path in home.rglob("*") if path.is_file()}


@pytest.mark.parametrize(
    ("name", "content", "expected"),
    [
        ("ABC-123.mp4", VIDEO, {"ABC-123/ABC-123.mp4"}),
        # 文件名里没有番号: 片库会认不出, 换成番号, 字幕跟着换.
        (
            "ABC-123.rar",
            archive({"正片.mp4": VIDEO, "正片.zh.srt": b"1"}),
            {"ABC-123/ABC-123.mp4", "ABC-123/ABC-123.zh.srt"},
        ),
        # 外壳文件夹去掉, 广告不要, 里层的结构照旧.
        (
            "ABC-123.rar",
            archive({"abc-123/abc-123.mp4": VIDEO, "abc-123/花絮/a.jpg": b"2", "abc-123/最新地址.url": b"3"}),
            {"ABC-123/abc-123.mp4", "ABC-123/花絮/a.jpg"},
        ),
        ("ABC-123.rar", archive({"abc-123.mp4": VIDEO}, KEY.password), {"ABC-123/abc-123.mp4"}),
    ],
)
async def test_films_arrive_named_and_unpacked(bench: JobBench, name: str, content: bytes, expected: set[str]) -> None:
    file_id = bench.courier.put(f"/片/DMM/{name}", content)
    await bench.scan()

    job = await bench.fetch("ABC-123", file_id)

    assert (job.status, job.detail) == (Cloud115JobStatus.DONE, None)
    assert set(_placed(bench)) == expected
    plan = plan_of(job)
    assert (plan.version, plan.transcoded, plan.verified) == ("DMM", False, True)
    [video] = [item for item in plan.files if item.name.endswith(".mp4")]
    assert video.sha1 == sha1_of(VIDEO) and video.local_path is not None and Path(video.local_path).is_file()
    assert set(bench.cloud.tree()) == {f"/片/DMM/{name}"}
    assert not any((bench.data_dir / "amane-transfer").iterdir())


async def test_discs_of_one_source_are_one_choice_and_arrive_together(bench: JobBench) -> None:
    ids = [
        bench.courier.put(f"/片/DMM/ABC-123-CD{cd}.rar", archive({"正片.mp4": VIDEO + bytes([cd])})) for cd in (1, 2)
    ]
    other = bench.courier.put("/片/IKOA/ABC-123.mp4", VIDEO)
    bench.change(folder_rules=[])
    await bench.scan()

    options = together(await copies_of(bench.repo, bench.hot.cloud115, match_key("ABC-123")))

    assert [[copy.id for copy in option] for option in options] == [ids, [other]]
    assert (await bench.fetch("ABC-123", *reversed(ids))).status == Cloud115JobStatus.DONE
    assert set(_placed(bench)) == {"ABC-123/ABC-123-CD1.mp4", "ABC-123/ABC-123-CD2.mp4"}


async def test_choices_list_better_sources_first(bench: JobBench) -> None:
    words = {"official": "丙官方", "shared": "乙分享", "cleaned": "甲去水印"}
    sources = [Cloud115Source(name=name, words=[name], grade=Cloud115Grade(grade)) for grade, name in words.items()]
    bench.change(sources=[*reversed(sources)], folder_rules=[])
    for name in ("甲去水印", "乙分享", "丙官方", "看不出来源"):
        bench.courier.put(f"/片/{name}/ABC-123.mp4", VIDEO + name.encode())
    await bench.scan()

    found = await copies_of(bench.repo, bench.hot.cloud115, match_key("ABC-123"))

    assert [copy.version.name if copy.version else None for copy in found] == [*words.values(), None]


async def test_later_transcodes_come_first_and_their_number_is_noted(bench: JobBench) -> None:
    ids = [bench.courier.put(f"/片/DMM-NAS版/ABC-123-DMM-NAS版-v{n:02d}.mp4", VIDEO + bytes([n])) for n in (0, 2)]
    bench.change(folder_rules=[])
    await bench.scan()

    found = await copies_of(bench.repo, bench.hot.cloud115, match_key("ABC-123"))

    assert [copy.id for copy in found] == ids[::-1]
    job = await bench.fetch("ABC-123", ids[1])
    assert job.status == Cloud115JobStatus.DONE, job.detail
    assert (plan_of(job).transcoded, plan_of(job).generation) == (True, 2)


async def test_split_archives_need_every_part(bench: JobBench) -> None:
    first = bench.courier.put("/片/DMM/ABC-123.part1.rar", archive({"abc-123.mp4": VIDEO}))
    bench.courier.put("/片/DMM/ABC-123.part3.rar", b"3")
    await bench.scan()

    job = await bench.fetch("ABC-123", first)

    assert (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.BAD_ARCHIVE)
    assert "第 2 卷" in (job.detail or "")
    assert bench.courier.downloads == 0


@pytest.mark.parametrize(
    ("content", "problem", "said"),
    [
        (archive({"abc-123.mp4": VIDEO}, "别的密码"), Cloud115JobProblem.WRONG_PASSWORD, "密码都打不开"),
        (archive({"def-456.mp4": VIDEO}), Cloud115JobProblem.NUMBER_MISMATCH, "DEF-456"),
        (b"not a rar", Cloud115JobProblem.BAD_ARCHIVE, "不是 rar"),
    ],
)
async def test_what_is_inside_must_fit(bench: JobBench, content: bytes, problem: Cloud115JobProblem, said: str) -> None:
    file_id = bench.courier.put("/片/DMM/ABC-123.rar", content)
    await bench.scan()

    job = await bench.fetch("ABC-123", file_id)

    assert (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, problem)
    assert said in (job.detail or "")
    assert _placed(bench) == {}
    assert not any((bench.data_dir / "amane-transfer").iterdir())


async def test_number_given_by_the_user_wins_over_the_names_inside(bench: JobBench) -> None:
    file_id = bench.courier.put("/片/DMM/ABC-123.rar", archive({"def-456.mp4": VIDEO}))
    await bench.scan()
    await bench.repo.cloud115_annotate(file_id, manual_number="ABC-123")

    job = await bench.fetch("ABC-123", file_id)

    assert job.status == Cloud115JobStatus.DONE, job.detail
    assert set(_placed(bench)) == {"ABC-123/ABC-123.mp4"}


async def test_existing_files_are_never_overwritten(bench: JobBench) -> None:
    file_id = bench.courier.put("/片/DMM/ABC-123.rar", archive({"abc-123.mp4": VIDEO, "abc-123.srt": b"1"}))
    await bench.scan()
    mine = _home(bench) / "ABC-123" / "abc-123.mp4"
    mine.parent.mkdir()
    mine.write_bytes(b"mine")

    job = await bench.fetch("ABC-123", file_id)

    assert (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.TARGET_TAKEN)
    assert _placed(bench) == {"ABC-123/abc-123.mp4": b"mine"}
    mine.write_bytes(VIDEO)  # 内容相同的算已经放好了
    assert job.id is not None and await bench.service.retry(job.id)
    assert (await bench.settled(job)).status == Cloud115JobStatus.DONE
    assert set(_placed(bench)) == {"ABC-123/abc-123.mp4", "ABC-123/abc-123.srt"}


async def test_subtitles_come_before_the_video(bench: JobBench, monkeypatch: pytest.MonkeyPatch) -> None:
    inside = {"abc-123.mp4": VIDEO, "abc-123.srt": b"1", "封面.jpg": b"2"}
    file_id = bench.courier.put("/片/DMM/ABC-123.rar", archive(inside))
    await bench.scan()
    order: list[str] = []
    move = local.fsops.staged_move

    def noted(source: Path, dest: Path) -> None:
        order.append(dest.suffix)
        if dest.suffix == ".mp4" and len(order) == 3:
            raise OSError("盘掉线了")
        move(source, dest)

    monkeypatch.setattr(local.fsops, "staged_move", noted)
    job = await bench.fetch("ABC-123", file_id)

    assert order == [".srt", ".jpg", ".mp4"]
    assert (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.NO_FOLDER)
    # 放到一半的重试: 已经放好的不动, 其余补上.
    assert job.id is not None and await bench.service.retry(job.id)
    assert (await bench.settled(job)).status == Cloud115JobStatus.DONE
    assert _placed(bench) == {f"ABC-123/{name}": body for name, body in inside.items()}


async def test_repacked_originals_open_with_the_registered_key(bench: JobBench) -> None:
    """排队期间后台重新打包过: 旧文件没了, 换成新包; 包里我们附的清单不放到本机."""
    old = bench.courier.put("/片/DMM/ABC-123.mp4", VIDEO)
    await bench.scan()
    await refresh_originals(bench.repo, bench.hot.cloud115)
    [row] = await bench.repo.cloud115_next_originals(10)
    assert row.id is not None
    await bench.repo.cloud115_change_original(row.id, status=Cloud115OriginalStatus.WORKING)

    job = await bench.fetch("ABC-123", old)

    assert (job.status, job.problem) == (Cloud115JobStatus.WAITING, Cloud115JobProblem.BUSY)
    extra = {"MD5SUMS": b"x", "amane-original.json": b"{}", "amane-mediainfo.txt": b"i"}
    files = {"abc-123.mp4": VIDEO, **extra}
    sums = "".join(f"{sha1_of(body)} {len(body)} {name}\n" for name, body in files.items()).encode()
    new = bench.courier.put("/片/DMM/新/ABC-123-DMM-原版.rar", archive({**files, "SHA1SUMS": sums}, KEY.password))
    await bench.cloud.delete(old)
    await bench.scan()
    await bench.repo.cloud115_change_original(
        row.id, status=Cloud115OriginalStatus.VERIFIED, remote_id=new, key_id=KEY.id
    )
    # 设置里只剩钥匙表, 当前密码换过了
    config = DiscardConfig(rar_path=bench.hot.discard.rar_path, password="后来的", keys=[KEY])
    bench.hot = bench.hot.model_copy(update={"discard": config})
    assert job.id is not None and await bench.service.retry(job.id)
    job = await bench.settled(job)

    assert job.status == Cloud115JobStatus.DONE, job.detail
    assert _placed(bench) == {"ABC-123/abc-123.mp4": VIDEO}


async def test_held_films_wait_and_nothing_is_downloaded(bench: JobBench) -> None:
    file_id = bench.courier.put("/片/DMM/ABC-123.mp4", VIDEO)
    await bench.scan()
    await bench.repo.add_processing_holds([HoldEntry("ABC-123")])

    job = await bench.fetch("ABC-123", file_id)

    assert (job.status, job.problem) == (Cloud115JobStatus.WAITING, Cloud115JobProblem.HELD)
    assert bench.courier.downloads == 0


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"fetch_folder": ""}, Cloud115JobProblem.NO_FOLDER),
        ({"fetch_folder": "/没有这个文件夹"}, Cloud115JobProblem.NO_FOLDER),
    ],
)
async def test_folder_must_be_set(bench: JobBench, change: dict[str, object], problem: Cloud115JobProblem) -> None:
    file_id = bench.courier.put("/片/DMM/ABC-123.mp4", VIDEO)
    await bench.scan()
    bench.change(**change)

    job = await bench.fetch("ABC-123", file_id)

    assert (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, problem)


async def test_gone_and_unknown_files_are_reported(bench: JobBench) -> None:
    file_id = bench.courier.put("/片/DMM/ABC-123.mp4", VIDEO)
    await bench.scan()
    bench.courier.fail["download"] = [Rejected("文件不存在")] * 3

    job = await bench.fetch("ABC-123", file_id)
    assert (job.status, job.problem, job.detail) == (
        Cloud115JobStatus.PROBLEM,
        Cloud115JobProblem.GONE,
        "文件不存在",
    )
    job = await bench.fetch("ABC-124", file_id)
    assert (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.GONE)


async def test_interrupted_downloads_go_on(bench: JobBench) -> None:
    first = bench.courier.put("/片/DMM/ABC-123.part1.rar", archive({"abc-123.mp4": VIDEO}))
    bench.courier.put("/片/DMM/ABC-123.part2.rar", b"2")
    await bench.scan()
    bench.courier.fail["download"] = [Unreachable("断了")]
    pending = await bench.queue_fetch("ABC-123", first)
    bench.service.start()
    await until(lambda: bench.service.offline)

    await bench.service.resume()

    assert (await bench.settled(pending)).status == Cloud115JobStatus.DONE
    assert set(_placed(bench)) == {"ABC-123/abc-123.mp4"}


async def test_not_enough_temporary_space(bench: JobBench, monkeypatch: pytest.MonkeyPatch) -> None:
    file_id = bench.courier.put("/片/DMM/ABC-123.mp4", VIDEO)
    await bench.scan()
    usage = shutil.disk_usage(bench.data_dir)
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: usage._replace(free=5 * 1024**3 + 10))

    job = await bench.fetch("ABC-123", file_id)

    assert (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.NO_SPACE)


@pytest.mark.parametrize("busy", [".srt", ".mp4"])
async def test_busy_files_are_placed_later_without_downloading_again(
    bench: JobBench, monkeypatch: pytest.MonkeyPatch, busy: str
) -> None:
    inside = {"abc-123.mp4": VIDEO, "abc-123.srt": b"1"}
    file_id = bench.courier.put("/片/DMM/ABC-123.rar", archive(inside))
    await bench.scan()
    move = local.fsops.staged_move
    blocked = [busy]

    def occupied(source: Path, dest: Path) -> None:
        if dest.suffix in blocked:
            blocked.clear()
            raise PermissionError(13, "另一个程序正在使用此文件", str(source), None, str(dest))
        move(source, dest)

    monkeypatch.setattr(local.fsops, "staged_move", occupied)
    job = await bench.fetch("ABC-123", file_id)

    assert (job.status, job.problem) == (Cloud115JobStatus.WAITING, Cloud115JobProblem.NO_FOLDER)
    assert f"abc-123{busy}" in (job.detail or "")
    assert not (await bench.repo.cloud115_job_state()).paused
    downloads = bench.courier.downloads
    assert job.id is not None and await bench.service.retry(job.id)
    job = await bench.settled(job)

    assert job.status == Cloud115JobStatus.DONE, job.detail
    assert bench.courier.downloads == downloads
    assert _placed(bench) == {f"ABC-123/{name}": body for name, body in inside.items()}


async def test_a_file_put_there_while_waiting_is_not_overwritten(
    bench: JobBench, monkeypatch: pytest.MonkeyPatch
) -> None:
    file_id = bench.courier.put("/片/DMM/ABC-123.mp4", VIDEO)
    await bench.scan()
    move = local.fsops.staged_move

    def occupied(source: Path, dest: Path) -> None:
        raise PermissionError(13, "拒绝访问", str(dest))

    monkeypatch.setattr(local.fsops, "staged_move", occupied)
    job = await bench.fetch("ABC-123", file_id)
    assert job.id is not None and job.status == Cloud115JobStatus.WAITING
    monkeypatch.setattr(local.fsops, "staged_move", move)
    mine = _home(bench) / "ABC-123" / "ABC-123.mp4"
    mine.write_bytes(b"mine")

    assert await bench.service.retry(job.id)
    job = await bench.settled(job)

    assert (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.TARGET_TAKEN)
    assert mine.read_bytes() == b"mine"
