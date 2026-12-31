"""云下载: 交哪个帖子、等多久换下一个、下好后留什么, 以及取消、换位置."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Literal, cast
from unittest.mock import AsyncMock

import pytest

from amane.cloud115.api import Rejected, Throttled, Unreachable
from amane.cloud115.classify import match_key
from amane.cloud115.cloud_download.api import AddedLink, AddOutcome
from amane.cloud115.cloud_download.links import content_key
from amane.cloud115.jobs import service as job_service
from amane.cloud115.jobs.cloud import _CloudDownload
from amane.cloud115.jobs.cloud_move import cloud_left_behind
from amane.cloud115.jobs.records import CloudProgress, JobPlan, TaskSnapshot, blocked_token, plan_of
from amane.db.cloud115_models import (
    Cloud115Job,
    Cloud115JobKind,
    Cloud115JobProblem,
    Cloud115JobStatus,
    Cloud115OpKind,
)
from amane.enums import ForumSource

from ..repack.bench import VIDEO, archive
from .bench import until
from .links import ed2k, magnet

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from amane.cloud115.cloud_download.api import CloudTask

    from .bench import JobBench

pytestmark = pytest.mark.asyncio(loop_scope="function")

FILM = {"ABC-123/ABC-123.mp4": VIDEO}
FOLDER = "/云下载/Amane/ABC-123"
M, V, A = ForumSource.MAGNET, ForumSource.ED2K_115_VIDEO, ForumSource.ED2K_115_ARCHIVE


async def _fetched(bench: JobBench) -> Cloud115Job:
    """云下载好以后自动排的那一件取回, 等它做完."""
    job = (await bench.repo.cloud115_last_jobs([match_key("ABC-123")], [Cloud115JobKind.FETCH]))[match_key("ABC-123")]
    return await bench.settled(job)


def _home(bench: JobBench) -> set[str]:
    home = Path(bench.hot.cloud115.fetch_folder)
    return {path.relative_to(home).as_posix() for path in home.rglob("*") if path.is_file()}


async def _rush(bench: JobBench, job: Cloud115Job, **progress: object) -> Cloud115Job:
    """不等了, 现在就再看一次; ``progress``: 顺便改掉记下的进度."""
    assert job.id is not None
    row = await bench.repo.cloud115_job(job.id)
    assert row is not None
    plan = plan_of(row)
    assert plan.cloud is not None
    plan.cloud = plan.cloud.model_copy(update=progress)
    await bench.repo.cloud115_change_job(
        job.id, status=Cloud115JobStatus.PENDING, wait_until=None, plan=plan.model_dump(mode="json")
    )
    bench.service.wake()
    return await bench.settled(row)


async def test_the_best_post_is_downloaded_and_brought_home(bench: JobBench) -> None:
    ad = {
        "ABC-123/ABC-123.mp4": VIDEO,
        "ABC-123/ABC-123.srt": b"1",
        "ABC-123/最新地址.url": b"2",
        "ABC-123/封面.jpg": b"3",
    }
    good = bench.links.seed(magnet("good"), ad)
    await bench.post("ABC-123", "ABC-123 720p", (M, magnet("small")))
    await bench.post("ABC-123", "ABC-123 4K", (M, good), (ForumSource.FICHIER, "https://example.com/a"))
    await bench.scan()

    job = await bench.download("ABC-123")
    fetched = await _fetched(bench)

    assert (job.status, job.problem, job.size) == (Cloud115JobStatus.DONE, None, len(VIDEO) + 1)
    assert bench.links.added == [(good,)]
    # 广告进回收站, 图片留在 115 上.
    assert bench.on_cloud() == {f"{FOLDER}/ABC-123/{name}" for name in ("ABC-123.mp4", "ABC-123.srt", "封面.jpg")}
    assert [node.name for _, node, _ in bench.cloud.recycle] == ["最新地址.url"]
    assert (fetched.status, fetched.detail) == (Cloud115JobStatus.DONE, None)
    assert _home(bench) == {"ABC-123/ABC-123.mp4", "ABC-123/ABC-123.srt"}
    plan = plan_of(fetched)
    assert (plan.version, plan.verified) == (None, False)
    # 云下载的文件夹不盘点: 归档与删副本都碰不到.
    await bench.scan()
    assert await bench.repo.cloud115_for_keys([match_key("ABC-123")]) == []


async def test_every_volume_of_a_post_is_handed_over_together_and_opened_with_its_password(bench: JobBench) -> None:
    packed = archive({"正片.mp4": VIDEO}, "论坛密码")
    first, second = ed2k("ABC-123 1080p.part1.rar", 7), ed2k("ABC-123 1080p.part2.rar", 8)
    bench.links.seed(first, {"ABC-123.part1.rar": packed})
    bench.links.seed(second, {"ABC-123.part2.rar": b"2"})
    await bench.post("ABC-123", "ABC-123", (A, first), (A, second), (A, ed2k("ABC-123 720p.rar")), password="论坛密码")
    await bench.scan()

    job = await bench.download("ABC-123")
    fetched = await _fetched(bench)

    assert job.status == Cloud115JobStatus.DONE
    assert bench.links.added == [(first, second)]
    assert (fetched.status, fetched.detail) == (Cloud115JobStatus.DONE, None)
    assert _home(bench) == {"ABC-123/ABC-123.mp4"}


async def test_a_link_that_fails_gives_way_to_the_next_post(bench: JobBench) -> None:
    dead, empty, good = magnet("dead"), magnet("empty"), bench.links.seed(magnet("good"), FILM)
    bench.links.dead.add(content_key(dead))
    bench.links.seed(empty, {"说明.txt": b"1"})
    bad = magnet("bad")
    bench.links.outcomes[content_key(bad)] = AddedLink(bad, AddOutcome.BAD_LINK, None, "链接不对", 10004)
    for quality, url in (("8K", dead), ("4K", empty), ("1080p", bad), ("720p", good)):
        await bench.post("ABC-123", f"ABC-123 {quality}", (M, url))
    await bench.scan()

    job = await bench.download("ABC-123")

    assert job.status == Cloud115JobStatus.DONE
    assert [url for (url,) in bench.links.added] == [dead, empty, bad, good]
    cloud = plan_of(job).cloud
    assert cloud is not None
    assert [text.split(": ")[1] for text in cloud.failures] == ["115 下载失败", "下好的里面没有影片", "链接不对"]
    assert bench.links.canceled == [content_key(dead), content_key(empty)]
    assert f"{FOLDER}/说明.txt" in bench.on_cloud()  # 换链接不删已经下到的


async def test_when_every_link_failed_retrying_starts_over(bench: JobBench) -> None:
    dead = magnet("dead")
    bench.links.dead.add(content_key(dead))
    await bench.post("ABC-123", "ABC-123 4K", (M, dead))
    await bench.scan()

    job = await bench.download("ABC-123")
    assert (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.LINKS_FAILED)
    assert job.detail is not None and "ABC-123 4K: 115 下载失败" in job.detail

    bench.links.dead.clear()
    bench.links.seed(dead, FILM)
    assert job.id is not None and await bench.service.retry(job.id)
    assert (await bench.settled(job)).status == Cloud115JobStatus.DONE


@pytest.mark.parametrize(
    "links", [(), ((ForumSource.FICHIER, "https://example.com/a"), (ForumSource.SUBTITLE, "a.srt"))]
)
async def test_without_a_usable_link_it_says_so(bench: JobBench, links: tuple[tuple[ForumSource, str], ...]) -> None:
    if links:
        await bench.post("ABC-123", "ABC-123", *links)
    await bench.scan()

    job = await bench.download("ABC-123")

    assert (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.NO_LINKS)
    assert not bench.links.added


@pytest.mark.parametrize(("idle", "minutes"), [(0, 1), (30, 3), (120, 10)])
async def test_it_looks_less_often_while_nothing_moves(bench: JobBench, idle: int, minutes: int) -> None:
    slow = magnet("slow")
    bench.links.slow.add(content_key(slow))
    await bench.post("ABC-123", "ABC-123", (M, slow))
    await bench.scan()

    job = await bench.download("ABC-123")
    assert (job.status, job.problem, job.detail) == (
        Cloud115JobStatus.WAITING,
        Cloud115JobProblem.CLOUD_RUNNING,
        "40%",
    )

    job = await _rush(bench, job, changed_at=datetime.now(UTC) - timedelta(minutes=idle))

    assert job.wait_until is not None
    wait = job.wait_until.replace(tzinfo=UTC) - datetime.now(UTC)
    assert timedelta(minutes=minutes) - timedelta(seconds=20) < wait <= timedelta(minutes=minutes)
    assert len(bench.links.added) == 1


@pytest.mark.parametrize(
    ("gone", "since", "reason"),
    [
        (False, timedelta(hours=25), "24 小时没有进度"),
        (True, timedelta(minutes=11), "任务在 115 上被删掉了"),
    ],
)
async def test_a_stuck_or_deleted_task_gives_way(bench: JobBench, gone: bool, since: timedelta, reason: str) -> None:
    slow, good = magnet("slow"), bench.links.seed(magnet("good"), FILM)
    bench.links.slow.add(content_key(slow))
    await bench.post("ABC-123", "ABC-123 4K", (M, slow))
    await bench.post("ABC-123", "ABC-123 720p", (M, good))
    await bench.scan()
    job = await bench.download("ABC-123")
    if gone:
        bench.links.tasks.clear()
        await bench.service.aclose()  # 列表的缓存跟着服务一起没了
        bench.service = bench.make()

    job = await _rush(bench, job, changed_at=datetime.now(UTC) - since)

    assert job.status == Cloud115JobStatus.DONE
    cloud = plan_of(job).cloud
    assert cloud is not None and cloud.failures == [f"ABC-123 4K: {reason}"]


async def test_a_task_already_on_115_is_used_but_never_canceled(bench: JobBench) -> None:
    """用户自己交过同一个链接: 用它的结果; 换帖子时不去取消他的任务."""
    mine = magnet("mine")
    folder = bench.cloud.add("/我的/")
    await bench.links.add([mine], folder)
    bench.links.added.clear()
    bench.links.slow.add(content_key(mine))
    good = bench.links.seed(magnet("good"), FILM)
    await bench.post("ABC-123", "ABC-123 4K", (M, mine))
    await bench.post("ABC-123", "ABC-123 720p", (M, good))
    await bench.scan()
    job = await bench.download("ABC-123")
    assert job.status == Cloud115JobStatus.WAITING and job.id is not None

    moved = await bench.service.another_post(job.id)

    assert moved is not None and (await bench.settled(moved)).status == Cloud115JobStatus.DONE
    assert bench.links.canceled == [] and content_key(mine) in bench.links.tasks
    assert [url for (url,) in bench.links.added] == [mine, good]


@pytest.mark.parametrize("result", ["none", "folder", "unknown"])
@pytest.mark.parametrize("files", [FILM, {"ABC-123.mp4": VIDEO}])
async def test_the_result_is_found_by_name_when_115_gives_no_usable_id(
    bench: JobBench, result: Literal["none", "folder", "unknown"], files: Mapping[str, bytes]
) -> None:
    bench.links.result = result
    await bench.post("ABC-123", "ABC-123", (M, bench.links.seed(magnet("a"), files)))
    await bench.scan()

    job = await bench.download("ABC-123")

    assert (job.status, job.detail) == (Cloud115JobStatus.DONE, None)
    assert [row.name for row in plan_of(job).cloud_files or []] == ["ABC-123.mp4"]


async def test_asking_again_keeps_the_progress(bench: JobBench) -> None:
    slow = magnet("slow")
    bench.links.slow.add(content_key(slow))
    await bench.post("ABC-123", "ABC-123", (M, slow))
    await bench.scan()
    job = await bench.download("ABC-123")

    again = await bench.download("ABC-123")

    assert (again.id, again.status, len(bench.links.added)) == (job.id, Cloud115JobStatus.WAITING, 1)


async def _deleted_from_115(bench: JobBench) -> str:
    """下好、取回以后在网盘上删掉这部片: 旧离线任务还在列表里, 挡住重下. 返回链接."""
    url = bench.links.seed(magnet("a"), FILM)
    await bench.post("ABC-123", "ABC-123", (M, url))
    await bench.scan()
    await bench.download("ABC-123")
    await _fetched(bench)
    await bench.cloud.delete(next(node.id for node in bench.cloud.nodes.values() if node.name == "ABC-123"))
    return url


async def _confirm(bench: JobBench, job: Cloud115Job) -> Cloud115Job:
    cloud = plan_of(job).cloud
    assert cloud is not None and job.id is not None
    assert await bench.service.replace_old_task(job.id, blocked_token(cloud.blocked))
    return await bench.settled(job)


def _asked(job: Cloud115Job) -> None:
    assert (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.OLD_TASK)


async def test_a_film_deleted_from_115_is_downloaded_again_once_confirmed(bench: JobBench) -> None:
    url = await _deleted_from_115(bench)
    key = content_key(url)

    waiting = await bench.download("ABC-123")

    _asked(waiting)
    assert waiting.detail is not None and key in waiting.detail and "在本程序的文件夹" in waiting.detail
    assert bench.links.canceled == [] and key in bench.links.tasks
    cloud = plan_of(waiting).cloud
    assert cloud is not None and [task.info_hash for item in cloud.blocked for task in item.tasks] == [key]
    assert waiting.id is not None
    assert not await bench.service.replace_old_task(waiting.id, "看到的不是这几条")

    done = await _confirm(bench, waiting)

    assert (done.status, bench.links.canceled) == (Cloud115JobStatus.DONE, [key])
    assert f"{FOLDER}/ABC-123/ABC-123.mp4" in bench.on_cloud()
    (record,) = await bench.repo.cloud115_ops(0)
    assert (record.kind, record.file_id, record.path_before) == (Cloud115OpKind.CANCEL_TASK, key, url)
    notes = plan_of(done).cloud
    assert notes is not None and notes.blocked == [] and "已撤掉" in notes.notes[-1]


async def test_confirming_after_the_old_task_is_gone_just_sends_the_links_again(bench: JobBench) -> None:
    url = await _deleted_from_115(bench)
    waiting = await bench.download("ABC-123")
    del bench.links.tasks[content_key(url)]

    done = await _confirm(bench, waiting)

    assert (done.status, bench.links.canceled) == (Cloud115JobStatus.DONE, [])


async def test_a_task_that_changed_since_it_was_shown_is_not_canceled(bench: JobBench) -> None:
    """用户删了又自己加了同一个链接: 确认的不是这一条, 重新问."""
    key = content_key(await _deleted_from_115(bench))
    waiting = await bench.download("ABC-123")
    bench.links.tasks[key] = replace(bench.links.tasks[key], added_at=datetime(2030, 1, 1, tzinfo=UTC))

    again = await _confirm(bench, waiting)

    _asked(again)
    assert again.detail is not None and "有变化" in again.detail and bench.links.canceled == []
    assert (await _confirm(bench, again)).status == Cloud115JobStatus.DONE


async def test_a_task_another_transfer_is_using_is_not_canceled(bench: JobBench) -> None:
    key = content_key(await _deleted_from_115(bench))
    waiting = await bench.download("ABC-123")
    plan = JobPlan(cloud=CloudProgress(hashes=[key])).model_dump(mode="json")
    await bench.repo.cloud115_add_job(  # 直接建成停着的: 建成排队再改, 中间会被传输服务拿去做
        Cloud115Job(
            kind=Cloud115JobKind.CLOUD,
            number="XYZ-001",
            match_key=match_key("XYZ-001"),
            plan=plan,
            status=Cloud115JobStatus.PROBLEM,
        )
    )

    again = await _confirm(bench, waiting)

    _asked(again)
    assert again.detail is not None and "XYZ-001" in again.detail and bench.links.canceled == []


async def test_being_throttled_while_canceling_keeps_the_confirmation(
    bench: JobBench, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = content_key(await _deleted_from_115(bench))
    waiting = await bench.download("ABC-123")
    real = bench.links.cancel
    refused: list[str] = []

    async def cancel(info_hashes: Sequence[str]) -> None:
        if not refused:
            refused.append("风控")
            raise Throttled("太频繁")
        await real(info_hashes)

    monkeypatch.setattr(bench.links, "cancel", cancel)
    stopped = await _confirm(bench, waiting)
    cloud = plan_of(stopped).cloud
    assert cloud is not None and cloud.confirmed_at is not None and bench.links.canceled == []

    await bench.service.resume()

    assert (await bench.settled(stopped)).status == Cloud115JobStatus.DONE and bench.links.canceled == [key]


@pytest.mark.parametrize("auto", [False, True])
async def test_a_blocking_old_task_is_replaced_only_when_allowed(bench: JobBench, auto: bool) -> None:
    bench.change(replace_blocking_tasks=auto)
    url = await _deleted_from_115(bench)

    job = await bench.download("ABC-123")

    if auto:
        assert (job.status, bench.links.canceled) == (Cloud115JobStatus.DONE, [content_key(url)])
        assert len(await bench.repo.cloud115_ops(0)) == 1
    else:
        _asked(job)
        assert bench.links.canceled == []


async def test_the_setting_also_replaces_a_task_the_user_added_and_keeps_its_files(
    bench: JobBench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """挡路的按任务编号认, 不论是谁交的; 只撤任务, 网盘上的文件一个不删."""
    bench.change(replace_blocking_tasks=True)
    mine = magnet("mine")
    await bench.links.add([mine], bench.cloud.add("/我的/"))
    bench.cloud.add("/我的/留着.mp4", size=5)
    bench.links.dead.add(content_key(mine))
    real = bench.links.cancel

    async def cancel(info_hashes: Sequence[str]) -> None:
        await real(info_hashes)
        bench.links.dead.clear()
        bench.links.seed(mine, FILM)

    monkeypatch.setattr(bench.links, "cancel", cancel)
    await bench.post("ABC-123", "ABC-123", (M, mine))
    await bench.scan()

    job = await bench.download("ABC-123")

    assert (job.status, bench.links.canceled) == (Cloud115JobStatus.DONE, [content_key(mine)])
    assert "/我的/留着.mp4" in bench.on_cloud() and bench.cloud.recycle == []


async def test_an_old_task_is_not_replaced_automatically_twice(
    bench: JobBench, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.change(replace_blocking_tasks=True)
    mine = magnet("mine")
    await bench.links.add([mine], bench.cloud.add("/我的/"))
    bench.links.dead.add(content_key(mine))
    asked: list[list[str]] = []

    async def cancel(info_hashes: Sequence[str]) -> None:
        asked.append(list(info_hashes))  # 115 应了, 任务却还在

    monkeypatch.setattr(bench.links, "cancel", cancel)
    await bench.post("ABC-123", "ABC-123", (M, mine))
    await bench.scan()

    job = await bench.download("ABC-123")

    _asked(job)
    assert asked == [[content_key(mine)]] and job.detail is not None and "仍说已在下载列表" in job.detail


async def test_a_blocking_task_that_cannot_be_identified_is_left_alone(bench: JobBench) -> None:
    bench.change(replace_blocking_tasks=True)
    url = magnet("unknown")
    bench.links.outcomes[content_key(url)] = AddedLink(url, AddOutcome.EXISTS, None, "任务已存在", 10008)
    await bench.post("ABC-123", "ABC-123", (M, url))
    await bench.scan()

    job = await bench.download("ABC-123")

    _asked(job)
    assert job.detail is not None and "认不出是哪一条" in job.detail and bench.links.canceled == []
    cloud = plan_of(job).cloud
    assert cloud is not None and cloud.blocked == []


@pytest.mark.parametrize("auto", [False, True])
async def test_the_next_link_is_not_tried_when_an_old_task_blocks(bench: JobBench, auto: bool) -> None:
    """第一组最合用户要求: 不换下一组, 撤 (或等确认后撤) 完仍交这一组."""
    url = await _deleted_from_115(bench)
    other = bench.links.seed(magnet("b"), FILM)
    await bench.post("ABC-123", "ABC-123 again", (M, other))  # 清晰度同样没标: 按入库顺序排在原来那组后面
    bench.change(replace_blocking_tasks=auto)

    job = await bench.download("ABC-123")

    if not auto:
        _asked(job)
        assert bench.links.canceled == []
        job = await _confirm(bench, job)
    assert (job.status, bench.links.canceled) == (Cloud115JobStatus.DONE, [content_key(url)])
    assert bench.links.added[-1] == (url,) and (other,) not in bench.links.added


async def test_another_post_leaves_the_old_task_and_takes_the_next_link(bench: JobBench) -> None:
    key = content_key(await _deleted_from_115(bench))
    other = bench.links.seed(magnet("b"), FILM)
    await bench.post("ABC-123", "ABC-123 again", (M, other))  # 清晰度同样没标: 按入库顺序排在原来那组后面
    waiting = await bench.download("ABC-123")

    moved = await bench.service.another_post(waiting.id or 0)

    assert moved is not None and (await bench.settled(moved)).status == Cloud115JobStatus.DONE
    assert bench.links.canceled == [] and key in bench.links.tasks and bench.links.added[-1] == (other,)


@pytest.mark.parametrize("changed", [False, True])
async def test_turning_the_setting_on_also_covers_what_is_waiting(bench: JobBench, changed: bool) -> None:
    """开关打开后停着的件也按开关办; 撤前重读列表, 任务变了不撤、继续等用户点."""
    key = content_key(await _deleted_from_115(bench))
    waiting = await bench.download("ABC-123")
    if changed:
        bench.links.tasks[key] = replace(bench.links.tasks[key], added_at=datetime(2030, 1, 1, tzinfo=UTC))

    bench.change(replace_blocking_tasks=True)
    bench.service.wake()

    async def settled() -> Cloud115Job:
        async with asyncio.timeout(30):
            while True:
                row = await bench.repo.cloud115_job(waiting.id or 0)
                assert row is not None
                if row.status == Cloud115JobStatus.DONE or "有变化" in (row.detail or ""):
                    return row
                await asyncio.sleep(0.02)

    row = await settled()

    if changed:
        _asked(row)
        assert bench.links.canceled == []
        assert (await _confirm(bench, row)).status == Cloud115JobStatus.DONE
    else:
        assert (row.status, bench.links.canceled) == (Cloud115JobStatus.DONE, [key])


async def test_a_film_waiting_for_the_user_does_not_hold_up_the_others(bench: JobBench) -> None:
    """一部停在等确认: 别的片照常交链接、等 115 下载、取回, 不占名额, 传输不停."""
    old = await _deleted_from_115(bench)
    stuck = await bench.download("ABC-123")
    _asked(stuck)
    numbers = [f"DEF-{n}" for n in range(101, 106)]  # 比同时做的名额多
    links = {number: magnet(number) for number in numbers}
    for number, link in links.items():
        bench.links.slow.add(content_key(link))
        await bench.post(number, number, (M, link))
    await bench.scan()

    jobs = [await bench.queue_download(number) for number in numbers]
    waiting = [await bench.settled(job) for job in jobs]

    assert [job.status for job in waiting] == [Cloud115JobStatus.WAITING] * len(numbers)  # 合用一份任务列表在等

    for number, link in links.items():
        bench.links.slow.discard(content_key(link))
        bench.links.seed(link, {f"{number}/{number}.mp4": VIDEO})
    bench.service._board.forget()
    done = [await _rush(bench, job) for job in waiting]

    assert [job.status for job in done] == [Cloud115JobStatus.DONE] * len(numbers)
    for number in numbers:
        fetch = await bench.repo.cloud115_last_jobs([match_key(number)], [Cloud115JobKind.FETCH])
        assert (await bench.settled(fetch[match_key(number)])).status == Cloud115JobStatus.DONE
    assert {f"{number}/{number}.mp4" for number in numbers} <= _home(bench)
    row = await bench.repo.cloud115_job(stuck.id or 0)
    assert row is not None
    _asked(row)
    assert not (await bench.repo.cloud115_job_state()).paused
    assert bench.links.canceled == [] and content_key(old) in bench.links.tasks


@pytest.mark.parametrize(("code", "problem"), [(10010, Cloud115JobProblem.NO_QUOTA), (911, None)])
async def test_what_the_next_link_cannot_fix_stops(
    bench: JobBench, code: int, problem: Cloud115JobProblem | None
) -> None:
    """配额用完、要先验证账号: 换一个帖子也没用."""
    url = magnet("a")
    outcome = AddOutcome.NO_QUOTA if code == 10010 else AddOutcome.REFUSED
    bench.links.outcomes[content_key(url)] = AddedLink(url, outcome, None, "不行", code)
    await bench.post("ABC-123", "ABC-123 4K", (M, url))
    await bench.post("ABC-123", "ABC-123 720p", (M, magnet("b")))
    await bench.scan()

    job = await bench.download("ABC-123")

    assert job.problem == problem and bench.links.added == [(url,)]
    assert (await bench.repo.cloud115_job_state()).paused == (problem is None)
    cloud = plan_of(job).cloud
    assert cloud is not None and (cloud.current, cloud.tried) == (None, [])


@pytest.mark.parametrize(
    ("left", "space", "problem"),
    [
        (1, None, Cloud115JobProblem.NO_QUOTA),
        (10, (100, 99), Cloud115JobProblem.NO_SPACE),
    ],
)
async def test_nothing_is_submitted_without_quota_or_room(
    bench: JobBench, left: int, space: tuple[int, int] | None, problem: Cloud115JobProblem
) -> None:
    await bench.post("ABC-123", "ABC-123", (V, ed2k("ABC-123-CD1.mp4")), (V, ed2k("ABC-123-CD2.mp4")))
    await bench.scan()
    bench.links.left, bench.cloud.space = left, space

    job = await bench.download("ABC-123")

    assert (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, problem)
    assert not bench.links.added


async def test_number_without_the_series_code_is_taken(bench: JobBench) -> None:
    await bench.post("300ABCD-123", "300ABCD-123", (M, bench.links.seed(magnet("a"), {"合集/ABCD-123.mp4": VIDEO})))
    await bench.scan()

    job = await bench.download("300ABCD-123")

    assert (job.status, job.problem) == (Cloud115JobStatus.DONE, None)


OTHER: Mapping[str, bytes] = {"合集/XYZ-789.mp4": VIDEO}
BOTH: Mapping[str, bytes] = {"合集/ABC-123.mp4": VIDEO, "合集/XYZ-789.mp4": VIDEO + b"2"}


@pytest.mark.parametrize(("files", "home"), [(OTHER, {"ABC-123/ABC-123.mp4"}), (BOTH, {"ABC-123/ABC-123.mp4"})])
async def test_another_number_stops_until_the_user_accepts(
    bench: JobBench, files: Mapping[str, bytes], home: set[str]
) -> None:
    await bench.post("ABC-123", "ABC-123", (M, bench.links.seed(magnet("a"), files)))
    await bench.scan()

    job = await bench.download("ABC-123")

    assert (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.NUMBER_MISMATCH)
    assert job.detail is not None and "XYZ-789" in job.detail and job.id is not None
    assert await bench.service.accept(job.id)
    assert (await bench.settled(job)).status == Cloud115JobStatus.DONE
    assert (await _fetched(bench)).status == Cloud115JobStatus.DONE
    assert _home(bench) == home
    assert not await bench.service.accept(job.id)  # 已经做完


async def test_without_a_folder_at_home_the_film_stays_on_115_until_asked(bench: JobBench) -> None:
    home = bench.hot.cloud115.fetch_folder
    bench.change(fetch_folder="")
    await bench.post("ABC-123", "ABC-123", (M, bench.links.seed(magnet("a"), FILM)))
    await bench.scan()

    job = await bench.download("ABC-123")
    assert job.status == Cloud115JobStatus.DONE and job.id is not None
    assert not await bench.repo.cloud115_last_jobs([job.match_key], [Cloud115JobKind.FETCH])

    bench.change(fetch_folder=home)
    fetching = await bench.service.fetch_cloud(job.id)
    assert fetching is not None
    fetched = await bench.settled(fetching)
    assert fetched.status == Cloud115JobStatus.DONE, await bench.why()
    assert _home(bench) == {"ABC-123/ABC-123.mp4"}


async def test_a_folder_set_just_before_asking_is_used(bench: JobBench) -> None:
    """正在挑下一件时用户填好文件夹、点了取回: 不能还按没填时的设置做."""
    home, service = bench.hot.cloud115.fetch_folder, bench.service
    bench.change(fetch_folder="")
    await bench.post("ABC-123", "ABC-123", (M, bench.links.seed(magnet("a"), FILM)))
    await bench.scan()
    pick, key = service._next_in_turn, match_key("ABC-123")

    async def ask_first() -> Cloud115Job | None:
        done = (await bench.repo.cloud115_last_jobs([key], [Cloud115JobKind.CLOUD]))[key]
        if done.status == Cloud115JobStatus.DONE and done.id is not None and not bench.hot.cloud115.fetch_folder:
            bench.change(fetch_folder=home)
            await service.fetch_cloud(done.id)
        return await pick()

    service._next_in_turn = ask_first  # type: ignore[method-assign]
    await bench.download("ABC-123")
    async with asyncio.timeout(20):
        while key not in await bench.repo.cloud115_last_jobs([key], [Cloud115JobKind.FETCH]):
            await asyncio.sleep(0.01)

    fetched = await _fetched(bench)
    assert (fetched.status, fetched.detail) == (Cloud115JobStatus.DONE, None)


async def test_a_wrong_password_can_be_answered_with_another_post(bench: JobBench) -> None:
    locked = bench.links.seed(ed2k("ABC-123 4K.rar"), {"ABC-123.rar": archive({"a.mp4": VIDEO}, "谁也不知道")})
    await bench.post("ABC-123", "ABC-123 4K", (A, locked), password="写错了")
    await bench.post("ABC-123", "ABC-123 720p", (M, bench.links.seed(magnet("good"), FILM)))
    await bench.scan()
    await bench.download("ABC-123")
    fetched = await _fetched(bench)
    assert (fetched.status, fetched.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.WRONG_PASSWORD)
    assert fetched.id is not None and f"{FOLDER}/ABC-123.rar" in bench.on_cloud()

    again = await bench.service.another_post(fetched.id)

    assert again is not None and again.kind == Cloud115JobKind.CLOUD
    assert (await bench.settled(again)).status == Cloud115JobStatus.DONE
    assert (await _fetched(bench)).status == Cloud115JobStatus.DONE
    assert _home(bench) == {"ABC-123/ABC-123.mp4"}


async def test_canceling_takes_our_task_off_115(bench: JobBench) -> None:
    slow = magnet("slow")
    bench.links.slow.add(content_key(slow))
    await bench.post("ABC-123", "ABC-123", (M, slow))
    await bench.scan()
    job = await bench.download("ABC-123")
    assert job.id is not None

    assert await bench.service.cancel(job.id)
    await until(lambda: bench.links.canceled)

    row = await bench.repo.cloud115_job(job.id)
    assert row is not None and row.status == Cloud115JobStatus.CANCELED
    assert bench.links.canceled == [content_key(slow)]
    assert not await bench.service.cancel(job.id)


async def test_a_cancel_made_while_paused_reaches_115_later(bench: JobBench) -> None:
    slow = magnet("slow")
    bench.links.slow.add(content_key(slow))
    await bench.post("ABC-123", "ABC-123", (M, slow))
    await bench.scan()
    job = await bench.download("ABC-123")
    assert job.id is not None
    await bench.service.pause()

    assert await bench.service.cancel(job.id)
    row = await bench.repo.cloud115_job(job.id)
    assert row is not None
    assert (row.status, row.problem) == (Cloud115JobStatus.CANCELED, Cloud115JobProblem.CLOUD_RUNNING)

    await bench.service.resume()
    await until(lambda: bench.links.canceled)
    assert bench.links.canceled == [content_key(slow)]


async def test_a_refusal_stops_only_this_film_and_an_outage_waits(bench: JobBench) -> None:
    await bench.post("ABC-123", "ABC-123", (M, bench.links.seed(magnet("a"), FILM)))
    await bench.scan()
    bench.cloud.fail["mkdir"] = Rejected("不行")
    job = await bench.download("ABC-123")
    assert (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.REJECTED)
    assert not (await bench.repo.cloud115_job_state()).paused

    bench.cloud.fail["mkdir"] = Unreachable("断网")
    assert job.id is not None and await bench.service.retry(job.id)
    await until(lambda: bench.service.offline)
    await bench.service.resume()
    assert (await bench.settled(job)).status == Cloud115JobStatus.DONE


async def _move(bench: JobBench, to: str) -> Cloud115Job:
    bench.change(cloud_folder=to)
    return await bench.settled(
        await bench.service.add(
            Cloud115Job(kind=Cloud115JobKind.CLOUD_MOVE, number="ABC-123", match_key=match_key("ABC-123"))
        )
    )


async def test_downloaded_films_follow_the_cloud_folder(bench: JobBench) -> None:
    await bench.post("ABC-123", "ABC-123", (M, bench.links.seed(magnet("a"), FILM)))
    await bench.scan()
    job = await bench.download("ABC-123")
    await _fetched(bench)
    downloads = bench.courier.downloads
    [left] = await cloud_left_behind(bench.repo, "/别处/新的")
    assert (left.job.id, left.size) == (job.id, len(VIDEO))

    moved = await _move(bench, "/别处/新的")

    assert (moved.status, moved.size) == (Cloud115JobStatus.DONE, len(VIDEO))
    assert bench.on_cloud() == {"/别处/新的/ABC-123/ABC-123/ABC-123.mp4"}
    assert await cloud_left_behind(bench.repo, "/别处/新的") == []
    assert bench.courier.downloads == downloads
    # 再搬回去: 那里还有东西时合并进去, 不覆盖.
    bench.cloud.add(f"{FOLDER}/说明.txt", size=1)
    back = await _move(bench, "/云下载/Amane")
    assert back.status == Cloud115JobStatus.DONE
    assert bench.on_cloud() == {f"{FOLDER}/说明.txt", f"{FOLDER}/ABC-123/ABC-123.mp4"}
    assert "/别处/新的/ABC-123" not in bench.cloud.dirs()
    assert not bench.cloud.overwritten


async def test_moving_never_overwrites_and_forgets_what_the_user_deleted(bench: JobBench) -> None:
    await bench.post("ABC-123", "ABC-123", (M, bench.links.seed(magnet("a"), FILM)))
    await bench.scan()
    await bench.download("ABC-123")
    await _fetched(bench)
    bench.cloud.add("/别处/ABC-123/abc-123/别的.mp4", size=1)

    taken = await _move(bench, "/别处")
    assert (taken.status, taken.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.TARGET_TAKEN)
    assert f"{FOLDER}/ABC-123/ABC-123.mp4" in bench.on_cloud()

    for path in (FOLDER, "/别处/ABC-123"):
        await bench.cloud.delete(
            next(node.id for node in bench.cloud.nodes.values() if bench.cloud.path_of(node.id) == path)
        )
    again = await _move(bench, "/别处")
    assert (again.status, again.size) == (Cloud115JobStatus.DONE, 0)
    assert await cloud_left_behind(bench.repo, "/哪里都不是") == []


async def test_a_move_killed_before_it_was_noted_is_settled(bench: JobBench, monkeypatch: pytest.MonkeyPatch) -> None:
    await bench.post("ABC-123", "ABC-123", (M, bench.links.seed(magnet("a"), FILM)))
    await bench.scan()
    await bench.download("ABC-123")
    await _fetched(bench)
    real = bench.cloud.move
    calls: list[str] = []

    async def lost(file_id: str, to_dir_id: str) -> None:
        await real(file_id, to_dir_id)
        calls.append(file_id)
        if len(calls) == 1:
            raise Unreachable("Timeout")  # 做成了, 应答没回来: 记账停在「将做」

    monkeypatch.setattr(bench.cloud, "move", lost)
    bench.change(cloud_folder="/别处")
    job = await bench.service.add(
        Cloud115Job(kind=Cloud115JobKind.CLOUD_MOVE, number="ABC-123", match_key=match_key("ABC-123"))
    )
    bench.service.start()
    await until(lambda: bench.service.offline)
    assert len(await bench.repo.cloud115_pending_ops()) == 1

    await bench.service.resume()
    again = await bench.settled(job)

    assert again.status == Cloud115JobStatus.DONE
    assert await bench.repo.cloud115_pending_ops() == []


@pytest.mark.parametrize("auto", [True, False], ids=["auto", "confirmed"])
async def test_a_cancel_whose_reply_is_lost_is_still_recorded(
    bench: JobBench, monkeypatch: pytest.MonkeyPatch, auto: bool
) -> None:
    """(fork) 115 撤成了、应答丢了: 恢复后补 1 条记录, 照原来那一组重交."""
    url = await _deleted_from_115(bench)
    key = content_key(url)
    cancel = bench.links.cancel
    lost: list[bool] = []

    async def cancel_then_time_out(info_hashes: Sequence[str]) -> None:
        await cancel(info_hashes)
        if not lost:
            lost.append(True)
            raise Unreachable("Timeout")

    monkeypatch.setattr(bench.links, "cancel", cancel_then_time_out)
    monkeypatch.setattr(job_service, "_OFFLINE_WAIT_S", 0.0)  # 断线后马上接着做
    if auto:
        bench.change(replace_blocking_tasks=True)
        done = await bench.download("ABC-123")
    else:
        done = await _confirm(bench, await bench.download("ABC-123"))

    assert lost and done.status == Cloud115JobStatus.DONE
    (record,) = await bench.repo.cloud115_ops(0)
    assert (record.file_id, record.path_before) == (key, url)
    assert [link for links in bench.links.added for link in links][-1:] == [url]
    after = plan_of(done).cloud
    assert after is not None and after.cancelling is None and after.tried == []
    assert "已撤掉" in after.notes[-1]


async def test_a_task_without_a_save_folder_is_never_canceled_unasked(bench: JobBench) -> None:
    """(fork) 115 没给保存位置, 认不出它的文件在哪: 设置开着也停下问."""
    key = content_key(await _deleted_from_115(bench))
    bench.links.tasks[key] = replace(bench.links.tasks[key], folder_id=None)
    bench.change(replace_blocking_tasks=True)

    waiting = await bench.download("ABC-123")

    _asked(waiting)
    assert waiting.detail is not None and "没给这条任务的保存位置" in waiting.detail
    assert bench.links.canceled == [] and key in bench.links.tasks


async def test_a_cancel_115_confirmed_is_recorded_even_if_the_list_lags(
    bench: JobBench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork) 115 回了撤成功, 马上读的列表还带着那条: 照回复记账."""
    key = content_key(await _deleted_from_115(bench))
    waiting = await bench.download("ABC-123")

    async def cancel_listed_late(info_hashes: Sequence[str]) -> None:
        bench.links.canceled += info_hashes

    monkeypatch.setattr(bench.links, "cancel", cancel_listed_late)
    await _confirm(bench, waiting)

    (record,) = await bench.repo.cloud115_ops(0)
    assert record.file_id == key and "撤后列表仍在" in (record.error or "")


async def test_a_refused_cancel_is_not_recorded(bench: JobBench, monkeypatch: pytest.MonkeyPatch) -> None:
    await _deleted_from_115(bench)
    waiting = await bench.download("ABC-123")
    monkeypatch.setattr(bench.links, "cancel", AsyncMock(side_effect=Rejected("不让撤")))

    refused = await _confirm(bench, waiting)

    assert refused.problem == Cloud115JobProblem.REJECTED
    assert await bench.repo.cloud115_ops(0) == []


async def test_a_lost_cancel_is_recorded_on_the_next_run_even_with_the_setting_off(
    bench: JobBench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork) 应答丢了、之后设置又关了: 下一轮开头按记下的补账."""
    key = content_key(await _deleted_from_115(bench))
    cancel = bench.links.cancel

    async def cancel_then_time_out(info_hashes: Sequence[str]) -> None:
        await cancel(info_hashes)
        bench.change(replace_blocking_tasks=False)
        raise Unreachable("Timeout")

    monkeypatch.setattr(bench.links, "cancel", cancel_then_time_out)
    monkeypatch.setattr(job_service, "_OFFLINE_WAIT_S", 0.0)
    bench.change(replace_blocking_tasks=True)

    done = await bench.download("ABC-123")

    assert done.status == Cloud115JobStatus.DONE
    (record,) = await bench.repo.cloud115_ops(0)
    assert record.file_id == key


async def test_files_of_a_task_added_again_are_not_ours_to_delete() -> None:
    """(fork) 删掉后又加的同一个链接: 加入时间对不上, 它下到的文件不删."""
    mark = TaskSnapshot(info_hash="h", added_at=datetime(2026, 1, 1, tzinfo=UTC), folder_id="1")
    owner = cast("_CloudDownload", SimpleNamespace(_state=CloudProgress(marks={"h": mark})))
    now = SimpleNamespace(info_hash="h", added_at=datetime(2026, 2, 1, tzinfo=UTC), folder_id="1")
    same = SimpleNamespace(info_hash="h", added_at=mark.added_at, folder_id="1")

    assert _CloudDownload._not_ours(owner, cast("CloudTask", now), ["h"])
    assert not _CloudDownload._not_ours(owner, cast("CloudTask", same), ["h"])
