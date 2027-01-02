"""115 云下载: 离线任务交出去、还没记下就取消."""

import asyncio
from collections.abc import AsyncGenerator, Sequence
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio

from amane import failures
from amane.api.routes.cloud115_jobs import job_item
from amane.app.alerts import AlertBoard
from amane.cloud115.api import LoginLost, Rejected, Throttled, Unreachable
from amane.cloud115.classify import match_key
from amane.cloud115.cloud_download.api import AddedLink, AddOutcome
from amane.cloud115.cloud_download.board import CloudTaskBoard
from amane.cloud115.cloud_download.links import content_key, film_link_sets
from amane.cloud115.jobs import cloud as cloud_jobs
from amane.cloud115.jobs.cloud import _CloudDownload, _see_through, drop_canceled
from amane.cloud115.jobs.records import CloudProgress, JobPlan, plan_of
from amane.cloud115.versions import Versions
from amane.db.cloud115_models import Cloud115Job, Cloud115JobKind, Cloud115JobProblem, Cloud115JobStatus
from amane.enums import ForumSource
from tests.cloud115.jobs.bench import JobBench
from tests.cloud115.jobs.links import ed2k, magnet
from tests.cloud115.jobs.test_cloud import _rush
from tests.cloud115.repack.bench import VIDEO

pytestmark = pytest.mark.asyncio(loop_scope="function")

_ALERT = "background_failure:cloud115_cancel"
_MAYBE = "background_failure:cloud115_maybe"
_LOST = "background_failure:cloud115_lost"
_CD1, _CD2 = ed2k("ABC-123-cd1.mp4"), ed2k("ABC-123-cd2.mp4")
_K1, _K2 = content_key(_CD1), content_key(_CD2)


@pytest_asyncio.fixture
async def alerts(bench: JobBench) -> AsyncGenerator[AlertBoard]:
    failures.bind(bench.alerts)
    yield bench.alerts
    failures.bind(None)


def _told(alerts: AlertBoard, key: str = _ALERT) -> str:
    return "".join(alert.params.get("details", "") for alert in alerts.items() if alert.key == key)


class Held:
    """第一次交链接: 115 处理完以后应答压着不回; ``error``: 放开时抛它 (``received`` = 115 收没收下)."""

    def __init__(
        self,
        bench: JobBench,
        monkeypatch: pytest.MonkeyPatch,
        *,
        error: Exception | None = None,
        received: bool = True,
    ) -> None:
        self.sent, self.reply = asyncio.Event(), asyncio.Event()
        self.calls = 0
        self.job_id = 0
        self.task: asyncio.Task[None] | None = None
        self.bench = bench
        real = bench.links.add

        async def add(urls: Sequence[str], folder_id: str) -> Any:
            self.calls += 1
            if self.calls > 1:
                return await real(urls, folder_id)
            answer = await real(urls, folder_id) if received else []
            self.sent.set()
            await self.reply.wait()
            if error is not None:
                raise error
            return answer

        monkeypatch.setattr(bench.links, "add", add)

    async def start(self, *links: tuple[ForumSource, str]) -> None:
        for _, url in links:
            self.bench.links.slow.add(content_key(url))
        await self.bench.post("ABC-123", "ABC-123", *links)
        await self.bench.scan()
        job = await self.bench.queue_download("ABC-123")
        assert job.id is not None
        self.job_id = job.id
        self.bench.service.start()
        async with asyncio.timeout(20):
            await self.sent.wait()
        self.task = self.bench.service._running[job.id].task

    async def reply_after(self, action: asyncio.Task[Any]) -> Any:
        """等取消真的送到这一件的任务上, 再放开应答."""
        assert self.task is not None
        async with asyncio.timeout(20):
            while not self.task.cancelling():
                await asyncio.sleep(0.01)
            self.reply.set()
            return await action

    async def cancel(self) -> None:
        assert await self.reply_after(asyncio.create_task(self.bench.service.cancel(self.job_id)))

    async def dropped(self) -> Cloud115Job:
        """等下一轮 ``drop_canceled`` 处理完."""
        async with asyncio.timeout(20):
            while True:
                row = await self.bench.repo.cloud115_job(self.job_id)
                assert row is not None
                if row.problem is None:
                    return row
                await asyncio.sleep(0.01)


async def _already_on_115(bench: JobBench, url: str, *, ours_before: bool) -> None:
    """115 上早就有这个链接的任务; ``ours_before``: 以前做完的件记着是我们交的."""
    await bench.links.add([url], bench.cloud.add("/我的/"))
    bench.links.added.clear()
    if not ours_before:
        return
    plan = JobPlan(cloud=CloudProgress(ours=[content_key(url)], checked=True)).model_dump(mode="json")
    done = await bench.repo.cloud115_add_job(
        Cloud115Job(kind=Cloud115JobKind.CLOUD, number="ABC-123", match_key=match_key("ABC-123"), plan=plan)
    )
    assert done.id is not None
    await bench.repo.cloud115_change_job(done.id, status=Cloud115JobStatus.DONE)


def _progress(job: Cloud115Job) -> CloudProgress:
    cloud = plan_of(job).cloud
    assert cloud is not None
    return cloud


async def test_canceling_between_add_and_save_still_cancels_the_task_on_115(
    bench: JobBench, alerts: AlertBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = magnet("slow")
    held = Held(bench, monkeypatch)
    await held.start((ForumSource.MAGNET, link))

    await held.cancel()
    row = await held.dropped()

    assert row.status == Cloud115JobStatus.CANCELED
    assert bench.links.canceled == [content_key(link)] and content_key(link) not in bench.links.tasks
    assert row.detail is None and _told(alerts) == ""


async def test_a_lost_reply_is_not_guessed_but_told(
    bench: JobBench, alerts: AlertBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """应答没回来就认不出是哪个任务: 不撤, 把原因记在这一件上."""
    link = magnet("lost")
    held = Held(bench, monkeypatch, error=Unreachable("timed out"))
    await held.start((ForumSource.MAGNET, link))

    await held.cancel()
    row = await held.dropped()

    assert bench.links.canceled == [] and content_key(link) in bench.links.tasks
    assert row.detail is not None and row.detail.count("没收到应答") == 1
    assert "没收到应答" in _told(alerts, _LOST) and _told(alerts) == ""


@pytest.mark.parametrize("error", [Rejected("不收"), LoginLost("掉线"), Throttled("太频繁")])
async def test_a_refused_submission_has_nothing_to_drop(
    bench: JobBench, alerts: AlertBoard, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    held = Held(bench, monkeypatch, error=error, received=False)
    await held.start((ForumSource.MAGNET, magnet("no")))

    await held.cancel()
    row = await held.dropped()

    assert (bench.links.canceled, row.detail, _told(alerts)) == ([], None, "")


@pytest.mark.parametrize("ours_before", [True, False])
async def test_only_what_115_newly_accepted_is_canceled(
    bench: JobBench, alerts: AlertBoard, monkeypatch: pytest.MonkeyPatch, ours_before: bool
) -> None:
    """一组两条, 一条 115 上早就有: 只撤新收下的; 早就有而以前记着是我们交过的 (编号相同不算数), 要说一声."""
    await _already_on_115(bench, _CD1, ours_before=ours_before)
    held = Held(bench, monkeypatch)
    await held.start((ForumSource.ED2K_115_VIDEO, _CD1), (ForumSource.ED2K_115_VIDEO, _CD2))

    await held.cancel()
    row = await held.dropped()

    assert bench.links.canceled == [_K2] and _K1 in bench.links.tasks
    assert _told(alerts) == "" and _progress(row).sent is None
    if ours_before:
        assert row.detail is not None and "请到 115 自己确认" in row.detail and _K1 in row.detail
        assert _K1 in _told(alerts, _MAYBE) and _K2 not in _told(alerts, _MAYBE)
    else:
        assert (row.detail, _told(alerts, _MAYBE)) == (None, "")


async def test_links_that_need_verification_still_drop_what_was_accepted(
    bench: JobBench, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.links.outcomes[_K2] = AddedLink("", AddOutcome.REFUSED, None, "验证账号", 911)
    held = Held(bench, monkeypatch)
    await held.start((ForumSource.ED2K_115_VIDEO, _CD1), (ForumSource.ED2K_115_VIDEO, _CD2))

    await held.cancel()
    await held.dropped()

    assert bench.links.canceled == [_K1]


async def test_resuming_a_job_right_after_cancel_still_follows_every_link(
    bench: JobBench, alerts: AlertBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """取消后、撤任务那一轮之前点「接着做」: 两条链接都要接着跟踪."""

    async def later(*_args: object) -> None:
        return None

    monkeypatch.setattr("amane.cloud115.jobs.service.drop_canceled", later)
    await _already_on_115(bench, _CD1, ours_before=False)
    held = Held(bench, monkeypatch)
    await held.start((ForumSource.ED2K_115_VIDEO, _CD1), (ForumSource.ED2K_115_VIDEO, _CD2))
    await held.cancel()

    assert await bench.service.retry(held.job_id)
    row = await bench.repo.cloud115_job(held.job_id)
    assert row is not None
    row = await bench.settled(row)

    assert row.status == Cloud115JobStatus.WAITING
    cloud = _progress(row)
    assert sorted(cloud.hashes) == sorted([_K1, _K2]) and cloud.ours == [_K2]
    assert (held.calls, bench.links.canceled, _told(alerts)) == (1, [], "")


@pytest.mark.parametrize("how", ["pause", "close"])
async def test_stopping_during_a_submission_keeps_the_record(
    bench: JobBench, alerts: AlertBoard, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """暂停或程序退出不是取消: 应答照样记下, 继续后不重交、不撤."""
    await _already_on_115(bench, _CD1, ours_before=True)
    held = Held(bench, monkeypatch)
    await held.start((ForumSource.ED2K_115_VIDEO, _CD1), (ForumSource.ED2K_115_VIDEO, _CD2))

    stopping = bench.service.pause() if how == "pause" else bench.service.aclose()
    await held.reply_after(asyncio.create_task(stopping))
    row = await bench.repo.cloud115_job(held.job_id)
    assert row is not None
    cloud = _progress(row)
    assert (sorted(cloud.hashes), cloud.ours, cloud.maybe) == (sorted([_K1, _K2]), [_K2], [_K1])
    assert cloud.uncanceled == "" and cloud.sent is None and cloud.checked

    if how == "pause":
        await bench.service.resume()
    else:
        bench.service = bench.make()
    row = await bench.settled(row)

    assert row.status == Cloud115JobStatus.WAITING
    assert (held.calls, bench.links.canceled, _told(alerts)) == (1, [], "")


@pytest.mark.parametrize("lost", [False, True])
async def test_changing_post_during_a_submission_raises_no_cancel_alert(
    bench: JobBench, alerts: AlertBoard, monkeypatch: pytest.MonkeyPatch, lost: bool
) -> None:
    first, second = magnet("first"), magnet("second")
    held = Held(bench, monkeypatch, error=Unreachable("timed out") if lost else None)
    bench.links.slow.add(content_key(second))
    await held.start((ForumSource.MAGNET, first))
    await bench.post("ABC-123", "ABC-123 720p", (ForumSource.MAGNET, second))

    moved = await held.reply_after(asyncio.create_task(bench.service.another_post(held.job_id)))
    assert moved is not None
    row = await bench.settled(moved)

    assert row.status == Cloud115JobStatus.WAITING
    assert bench.links.canceled == ([] if lost else [content_key(first)])
    assert _told(alerts) == ""


async def test_an_error_while_tidying_up_does_not_stop_all_transfers(
    bench: JobBench, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_args: object) -> None:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(_CloudDownload, "_canceled_while_sending", broken)
    held = Held(bench, monkeypatch)
    await held.start((ForumSource.MAGNET, magnet("broken")))

    await held.cancel()
    row = await held.dropped()

    assert row.status == Cloud115JobStatus.CANCELED
    assert (await bench.repo.cloud115_job_state()).stopped is None


# --- 认不准是谁交的 ---


@pytest.mark.parametrize("end", ["cancel", "stall"])
@pytest.mark.parametrize("first", ["folder", "refused", "reply_lost", "reply_lost_ours"])
async def test_a_task_of_unknown_owner_is_never_canceled(
    bench: JobBench, alerts: AlertBoard, monkeypatch: pytest.MonkeyPatch, first: str, end: str
) -> None:
    """第一次没成 (建文件夹被拒 / 115 明说不收 / 应答丢了), 重交时 115 说已有: 取消或一天没进度都不撤它.

    请求可能真的到了 115 的 (应答丢了) 要告诉用户; 根本没交出去的, 那个任务只能是他原来的, 不打扰.
    """
    link = magnet("unknown")
    key = content_key(link)
    if first != "reply_lost_ours":
        await _already_on_115(bench, link, ours_before=False)
    bench.links.slow.add(key)
    failed: list[str] = []
    real_add = bench.links.add

    async def add(urls: Sequence[str], folder_id: str) -> Any:
        if failed:
            return await real_add(urls, folder_id)
        failed.append(first)
        if first == "refused":
            raise Rejected("不收")
        await real_add(urls, folder_id)
        raise Unreachable("timed out")

    if first == "folder":
        real_folder = cloud_jobs.cloud_folder

        async def folder_refused_once(ctx: Any, path: str) -> str:
            if failed:
                return await real_folder(ctx, path)
            failed.append(first)
            raise Rejected("建不了")

        monkeypatch.setattr(cloud_jobs, "cloud_folder", folder_refused_once)
    else:
        monkeypatch.setattr(bench.links, "add", add)
    await bench.post("ABC-123", "ABC-123", (ForumSource.MAGNET, link))
    await bench.scan()
    job = await bench.queue_download("ABC-123")
    assert job.id is not None
    if first.startswith("reply_lost"):
        bench.service.start()
        async with asyncio.timeout(20):
            while not bench.service.offline:
                await asyncio.sleep(0.01)
        await bench.service.resume()
    else:
        assert (await bench.settled(job)).status == Cloud115JobStatus.PROBLEM
        assert await bench.service.retry(job.id)
    row = await bench.settled(job)
    lost = first.startswith("reply_lost")
    assert row.status == Cloud115JobStatus.WAITING
    cloud = _progress(row)
    assert (cloud.hashes, cloud.ours, cloud.maybe) == ([key], [], [key] if lost else [])

    if end == "cancel":
        assert await bench.service.cancel(job.id)
        async with asyncio.timeout(20):
            while (row := await bench.repo.cloud115_job(job.id)) is not None and row.problem is not None:
                await asyncio.sleep(0.01)
    else:
        row = await _rush(bench, row, changed_at=datetime.now(UTC) - timedelta(hours=25))
        assert row.problem == Cloud115JobProblem.LINKS_FAILED

    assert row is not None and _progress(row).maybe == []
    assert bench.links.canceled == [] and key in bench.links.tasks
    told, notes = _told(alerts, _MAYBE), _progress(row).notes
    if lost:
        assert "ABC-123" in told and key in told
        assert len(notes) == 1 and key in notes[0] and "请到 115 自己确认" in notes[0]
        item = job_item(row, None, Versions((), {}))
        assert item.detail is not None and notes[0] in item.detail and item.detail.count(notes[0]) == 1
    else:
        assert (told, notes) == ("", [])


async def test_a_lost_reply_is_remembered_through_a_refused_resubmission(
    bench: JobBench, alerts: AlertBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """应答丢了, 重交被风控拒, 再重交 115 说已有: 仍是认不准, 不当成原来就没交过."""
    link = magnet("twice")
    key = content_key(link)
    bench.links.slow.add(key)
    calls: list[int] = []
    real_add = bench.links.add

    async def add(urls: Sequence[str], folder_id: str) -> Any:
        calls.append(1)
        if len(calls) == 1:
            await real_add(urls, folder_id)
            raise Unreachable("timed out")
        if len(calls) == 2:
            raise Throttled("太频繁")
        return await real_add(urls, folder_id)

    monkeypatch.setattr(bench.links, "add", add)
    await bench.post("ABC-123", "ABC-123", (ForumSource.MAGNET, link))
    await bench.scan()
    job = await bench.queue_download("ABC-123")
    bench.service.start()
    async with asyncio.timeout(20):
        while not bench.service.offline:
            await asyncio.sleep(0.01)
    await bench.service.resume()
    async with asyncio.timeout(20):
        while (await bench.repo.cloud115_job_state()).stopped is None:
            await asyncio.sleep(0.01)
    await bench.service.resume()
    row = await bench.settled(job)

    cloud = _progress(row)
    assert (len(calls), cloud.ours, cloud.maybe, cloud.sent) == (3, [], [key], None)


async def test_giving_up_without_a_reply_tells_the_post_and_link(bench: JobBench, alerts: AlertBoard) -> None:
    link = magnet("silent")
    await bench.post("ABC-123", "ABC-123 4K", (ForumSource.MAGNET, link))
    plan = JobPlan(cloud=CloudProgress(sent=(await _key_of(bench)), title="ABC-123 4K"))
    job_id = await _canceled_plan(bench, plan)

    row = await _drop(bench, job_id)

    told = _told(alerts, _LOST)
    assert "没收到应答" in told and "ABC-123 4K" in told and link[:60] in told
    assert row.detail is not None and link in row.detail
    assert _progress(row).sent is not None and link in _progress(row).notes[0]


async def _key_of(bench: JobBench) -> str:
    (links,) = await film_link_sets(bench.repo, bench.hot.forum, "ABC-123")
    return links.key


# --- drop_canceled ---


async def _canceled_job(bench: JobBench, *ours: str, uncanceled: str = "", checked: bool = True) -> int:
    progress = CloudProgress(hashes=list(ours), ours=list(ours), uncanceled=uncanceled, checked=checked)
    return await _canceled_plan(bench, JobPlan(cloud=progress))


async def _canceled_plan(bench: JobBench, plan: JobPlan) -> int:
    job = await bench.repo.cloud115_add_job(
        Cloud115Job(
            kind=Cloud115JobKind.CLOUD,
            number="ABC-123",
            match_key=match_key("ABC-123"),
            plan=plan.model_dump(mode="json"),
        )
    )
    assert job.id is not None
    await bench.repo.cloud115_change_job(
        job.id, status=Cloud115JobStatus.CANCELED, problem=Cloud115JobProblem.CLOUD_RUNNING
    )
    return job.id


async def _drop(bench: JobBench, job_id: int) -> Cloud115Job:
    connection: Any = SimpleNamespace(cloud=bench.links)
    await drop_canceled(bench.repo, bench.hot.forum, connection, CloudTaskBoard())
    row = await bench.repo.cloud115_job(job_id)
    assert row is not None
    return row


def _refusing(bench: JobBench, monkeypatch: pytest.MonkeyPatch, *errors: Exception) -> list[list[str]]:
    """撤任务时依次抛 ``errors``, 抛完照常撤. 返回每次要撤的编号."""
    asked: list[list[str]] = []
    left = list(errors)
    real = bench.links.cancel

    async def cancel(info_hashes: Sequence[str]) -> None:
        asked.append(list(info_hashes))
        if left:
            raise left.pop(0)
        await real(info_hashes)

    monkeypatch.setattr(bench.links, "cancel", cancel)
    return asked


async def test_an_unreachable_115_is_tried_again_next_round(
    bench: JobBench, alerts: AlertBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    await bench.links.add([_CD1], bench.cloud.add("/我的/"))
    job_id = await _canceled_job(bench, _K1, uncanceled="旧原因")
    _refusing(bench, monkeypatch, Unreachable("断网"))

    with pytest.raises(Unreachable):
        await _drop(bench, job_id)
    row = await bench.repo.cloud115_job(job_id)
    assert row is not None and row.detail is not None and "旧原因" in row.detail and "断网" in row.detail
    assert row.problem == Cloud115JobProblem.CLOUD_RUNNING and _progress(row).ours == [_K1]

    row = await _drop(bench, job_id)

    assert (row.problem, row.detail, bench.links.canceled) == (None, "旧原因", [_K1])


async def test_a_task_still_there_after_a_refusal_is_canceled_once_more(
    bench: JobBench, alerts: AlertBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """整批里有一个早没了被拒: 还在的那个再撤一次."""
    await bench.links.add([_CD1], bench.cloud.add("/我的/"))
    job_id = await _canceled_job(bench, _K1, _K2)
    asked = _refusing(bench, monkeypatch, Rejected("没有这个任务"))

    row = await _drop(bench, job_id)

    assert asked == [[_K1, _K2], [_K1]]
    assert (row.problem, row.detail, _told(alerts)) == (None, None, "")
    assert _K1 not in bench.links.tasks


async def test_a_task_that_cannot_be_canceled_is_told_with_both_reasons(
    bench: JobBench, alerts: AlertBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    await bench.links.add([_CD1], bench.cloud.add("/我的/"))
    job_id = await _canceled_job(bench, _K1, uncanceled="旧原因")
    asked = _refusing(bench, monkeypatch, Rejected("不让撤"), Rejected("还是不让"))

    row = await _drop(bench, job_id)

    assert len(asked) == 2 and row.problem is None
    assert row.detail is not None and "旧原因" in row.detail and "拒绝撤掉" in row.detail and _K1 in row.detail
    assert "拒绝撤掉" in _told(alerts)


async def test_a_task_already_gone_is_not_told(
    bench: JobBench, alerts: AlertBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = await _canceled_job(bench, _K1)
    asked = _refusing(bench, monkeypatch, Rejected("没有这个任务"))

    row = await _drop(bench, job_id)

    assert (len(asked), row.problem, row.detail, _told(alerts)) == (1, None, None, "")


async def test_an_old_record_of_ours_is_never_canceled_when_canceled(bench: JobBench, alerts: AlertBoard) -> None:
    """按旧规则记的「我们的」不可信: 只告诉用户. 编号多时告警写个数, 件上写全."""
    await bench.links.add([_CD1], bench.cloud.add("/我的/"))
    keys = [_K1, *(f"{n:040x}" for n in range(1, 6))]
    job_id = await _canceled_job(bench, *keys, checked=False)

    row = await _drop(bench, job_id)

    assert bench.links.canceled == [] and _K1 in bench.links.tasks
    assert "等 6 个" in _told(alerts, _MAYBE)
    assert row.detail is not None and all(key in row.detail for key in keys)
    assert all(key in _progress(row).notes[0] for key in keys)


async def test_an_old_record_of_ours_is_never_canceled_when_given_up(bench: JobBench, alerts: AlertBoard) -> None:
    link = magnet("old")
    key = content_key(link)
    bench.links.slow.add(key)
    await bench.post("ABC-123", "ABC-123", (ForumSource.MAGNET, link))
    await bench.scan()
    job = await bench.download("ABC-123")
    assert _progress(job).ours == [key]

    row = await _rush(bench, job, checked=False, changed_at=datetime.now(UTC) - timedelta(hours=25))

    assert row.problem == Cloud115JobProblem.LINKS_FAILED
    assert bench.links.canceled == [] and key in bench.links.tasks
    assert key in _told(alerts, _MAYBE) and "24 小时没有进度" in _progress(row).notes[0]


# --- 广告只清我们交的任务下到的 ---

_JUNK = "background_failure:cloud115_junk"
_WITH_AD = {"ABC-123/ABC-123.mp4": VIDEO, "ABC-123/最新地址.url": b"2"}


@pytest.mark.parametrize("owner", ["ours", "maybe", "old"])
async def test_junk_is_only_cleared_from_tasks_we_handed_over(bench: JobBench, alerts: AlertBoard, owner: str) -> None:
    link = magnet("ad")
    key = content_key(link)
    bench.links.slow.add(key)
    await bench.post("ABC-123", "ABC-123", (ForumSource.MAGNET, link))
    await bench.scan()
    job = await bench.download("ABC-123")
    bench.links.slow.discard(key)
    bench.links.seed(link, _WITH_AD)
    bench.service._board.forget()
    changes: dict[str, object] = {"maybe": {"ours": [], "maybe": [key]}, "old": {"checked": False}}.get(owner, {})

    row = await _rush(bench, job, **changes)

    assert row.status == Cloud115JobStatus.DONE
    removed = [node.name for _, node, _ in bench.cloud.recycle]
    if owner == "ours":
        assert removed == ["最新地址.url"] and _told(alerts, _JUNK) == ""
    else:
        assert removed == [] and "没清广告" in _told(alerts, _JUNK)
        assert "最新地址.url" in _progress(row).notes[-1]


async def test_junk_stays_in_a_task_that_was_already_on_115(bench: JobBench, alerts: AlertBoard) -> None:
    link = magnet("theirs")
    bench.links.seed(link, _WITH_AD)
    await bench.links.add([link], bench.cloud.add("/我的/"))
    await bench.post("ABC-123", "ABC-123", (ForumSource.MAGNET, link))
    await bench.scan()

    row = await bench.download("ABC-123")

    assert row.status == Cloud115JobStatus.DONE
    assert bench.cloud.recycle == [] and "没清广告" in _told(alerts, _JUNK)


# --- _see_through ---


async def test_see_through_finishes_the_work_before_cancellation_takes_effect() -> None:
    release, done = asyncio.Event(), []

    async def work() -> None:
        await release.wait()
        done.append(True)

    outer = asyncio.create_task(_see_through(work()))
    for _ in range(2):  # 连着取消两次也一样
        await asyncio.sleep(0.01)
        outer.cancel()
    await asyncio.sleep(0.01)
    assert not outer.done()
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await outer
    assert done == [True]


async def test_see_through_still_raises_cancelled_when_the_work_fails() -> None:
    release = asyncio.Event()

    async def work() -> None:
        await release.wait()
        raise RuntimeError("boom")

    outer = asyncio.create_task(_see_through(work()))
    await asyncio.sleep(0.01)
    outer.cancel()
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await outer
