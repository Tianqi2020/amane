"""云下载: 交哪个帖子、等多久换下一个、下好后留什么, 以及取消、换位置."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import pytest

from amane.cloud115.api import Rejected, Unreachable
from amane.cloud115.classify import match_key
from amane.cloud115.cloud_download.api import AddedLink, AddOutcome
from amane.cloud115.cloud_download.links import content_key
from amane.cloud115.jobs.cloud_move import cloud_left_behind
from amane.cloud115.jobs.records import plan_of
from amane.db.cloud115_models import Cloud115Job, Cloud115JobKind, Cloud115JobProblem, Cloud115JobStatus
from amane.db.repos.processing_holds import HoldEntry
from amane.enums import ForumSource

from ..repack.bench import VIDEO, archive
from .bench import until
from .links import ed2k, magnet

if TYPE_CHECKING:
    from collections.abc import Mapping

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


async def test_a_film_deleted_from_115_can_be_downloaded_again(bench: JobBench) -> None:
    url = bench.links.seed(magnet("a"), FILM)
    await bench.post("ABC-123", "ABC-123", (M, url))
    await bench.scan()
    await bench.download("ABC-123")
    await _fetched(bench)
    await bench.cloud.delete(next(node.id for node in bench.cloud.nodes.values() if node.name == "ABC-123"))

    failed = await bench.download("ABC-123")
    assert failed.problem == Cloud115JobProblem.LINKS_FAILED
    assert bench.links.canceled == [content_key(url)]  # 上次是我们交的, 能取消

    assert (await bench.download("ABC-123")).status == Cloud115JobStatus.DONE
    assert f"{FOLDER}/ABC-123/ABC-123.mp4" in bench.on_cloud()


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


async def test_a_held_film_is_neither_submitted_nor_moved(bench: JobBench) -> None:
    await bench.post("ABC-123", "ABC-123", (M, bench.links.seed(magnet("a"), FILM)))
    await bench.scan()
    await bench.repo.add_processing_holds([HoldEntry("ABC-123")])

    job = await bench.download("ABC-123")

    assert (job.status, job.problem) == (Cloud115JobStatus.WAITING, Cloud115JobProblem.HELD)
    assert not bench.links.added and bench.on_cloud() == set()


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
