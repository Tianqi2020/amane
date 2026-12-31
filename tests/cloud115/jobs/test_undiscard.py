"""撤销弃置而包只在 115 上: 取回来, 再提交撤销任务."""

from __future__ import annotations

import asyncio
import shutil
from typing import TYPE_CHECKING, Any

import pytest

from amane.cloud115.api import Rejected
from amane.cloud115.apply import Applier
from amane.cloud115.classify import Classifier, match_key
from amane.cloud115.plan import Cloud115PlanKind
from amane.cloud115.scope import Scope
from amane.db.cloud115_models import Cloud115Job, Cloud115JobKind, Cloud115JobProblem, Cloud115JobStatus
from amane.enums import TaskType
from amane.handlers.cloud115 import current_plan

from ...handlers.test_discard_internal import _restore
from ..repack.bench import VIDEO

if TYPE_CHECKING:
    from .conftest import Film

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _undiscard(film: Film) -> Cloud115Job:
    job = Cloud115Job(
        kind=Cloud115JobKind.UNDISCARD, number="ABC-123", match_key=match_key("ABC-123"), metadata_id=film.id
    )
    return await film.bench.settled(await film.bench.service.add(job))


async def _uploaded(film: Film) -> None:
    await film.discard()
    assert (await film.bench.upload(film.id)).status == Cloud115JobStatus.DONE


async def test_packs_come_back_and_the_film_is_restored(film: Film) -> None:
    await _uploaded(film)
    shutil.rmtree(film.case.root / "已上传")

    job = await _undiscard(film)

    assert job.status == Cloud115JobStatus.DONE, job.detail
    # 元数据包撤销时用不上, 不下载.
    assert film.local() == {f"已上传/lib/ABC-123/ABC-123.{kind}" for kind in ("rar", "internal")}
    [task] = await film.bench.repo.find_tasks(statuses=None, task_types=[TaskType.DISCARD_RESTORE])
    assert task.payload["metadata_id"] == film.id
    back = await _restore(film.case, film.store)
    assert back.success is True and back.result is not None and back.result.notes == []
    assert film.case.videos[0].read_bytes() == VIDEO


async def test_packs_renamed_to_add_a_number_still_come_back(film: Film) -> None:
    """早先传的包名没有版本号: 补 v00 只改名, 弃置记录的位置跟着改, 撤销照旧取得回来; 改名能撤销."""
    await _uploaded(film)
    bench, cfg = film.bench, film.bench.hot.cloud115
    packs = await bench.packs("ABC-123")
    file_id, named = packs["video"].remote_id or "", packs["video"].remote_path or ""
    old = named.replace("-v00", "")
    await bench.cloud.rename(file_id, old.rsplit("/", 1)[-1])
    await bench.scan()

    async def applier(batch: int) -> Applier:
        latest = await bench.repo.cloud115_latest_scan(finished=True)
        assert latest is not None and latest.id is not None
        return Applier(
            bench.cloud,
            bench.repo,
            Classifier.from_config(cfg),
            batch=batch,
            scan_id=latest.id,
            scope=Scope.from_config(cfg),
            step_limit=None,
            page_size=99,
            read_only=lambda _: False,
        )

    async def where() -> tuple[str, str | None]:
        pack = (await bench.packs("ABC-123"))["video"]
        assert pack.remote_id == file_id
        return bench.cloud.path_of(file_id), pack.remote_path

    plan = await current_plan(bench.repo, cfg, await bench.repo.cloud115_library_films())
    await (await applier(7)).run(*plan.selected({Cloud115PlanKind.NUMBER_PACKS}))
    assert await where() == (named, named)
    await (await applier(8)).undo(7)
    assert await where() == (old, old)
    await (await applier(9)).run(*plan.selected({Cloud115PlanKind.NUMBER_PACKS}))
    shutil.rmtree(film.case.root / "已上传")

    assert (await _undiscard(film)).status == Cloud115JobStatus.DONE

    assert (await _restore(film.case, film.store)).success is True


async def test_packs_still_here_are_not_downloaded(film: Film) -> None:
    await _uploaded(film)
    (film.case.root / "已上传/lib/ABC-123/ABC-123.internal").unlink()

    assert (await _undiscard(film)).status == Cloud115JobStatus.DONE

    assert film.bench.courier.downloads == 1


@pytest.mark.parametrize("outcome", ["done", "failed", "queued"])
async def test_interrupted_after_submitting_keeps_the_one_task(
    film: Film, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """撤销任务交了、还没记下任务号就断了: 续跑后这一件记成功, 不再交第二个."""
    await _uploaded(film)
    shutil.rmtree(film.case.root / "已上传")
    repo = film.bench.repo
    real = repo.cloud115_change_job
    cut: list[bool] = []

    async def cut_before_recording(job_id: int, **changes: Any) -> Cloud115Job:
        if cut or not changes.get("plan", {}).get("task_id"):
            return await real(job_id, **changes)
        cut.append(True)
        if outcome != "queued":
            task = await repo.claim_next_task(only_types=[TaskType.DISCARD_RESTORE])
            assert task is not None and task.id is not None
            if outcome == "done":
                assert (await _restore(film.case, film.store)).success is True
                assert await repo.complete_task(task.id)
            else:
                assert await repo.fail_task(task.id, "中断")
        raise asyncio.CancelledError

    monkeypatch.setattr(repo, "cloud115_change_job", cut_before_recording)

    job = await _undiscard(film)

    assert cut
    assert (job.status, job.problem) == (Cloud115JobStatus.DONE, None), job.detail
    [task] = await repo.find_tasks(statuses=None, task_types=[TaskType.DISCARD_RESTORE])
    assert job.plan["task_id"] == task.id


async def test_nothing_to_fetch_queues_no_restore(film: Film) -> None:
    """包都在本机: 什么都没取, 不代为放回片库."""
    await _uploaded(film)

    job = await _undiscard(film)

    assert (job.status, job.problem) == (Cloud115JobStatus.CANCELED, Cloud115JobProblem.NOTHING_TO_FETCH)
    assert film.bench.courier.downloads == 0
    assert not await film.bench.repo.find_tasks(statuses=None, task_types=[TaskType.DISCARD_RESTORE])


async def test_missing_everywhere_and_refused(film: Film) -> None:
    await film.discard()
    film.pack.unlink()
    job = await _undiscard(film)
    assert (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.PACK_MISSING)
    assert "ABC-123.rar" in (job.detail or "")


async def test_nothing_is_submitted_when_the_download_fails(film: Film) -> None:
    await _uploaded(film)
    shutil.rmtree(film.case.root / "已上传")
    film.bench.courier.fail["download"] = [Rejected("文件不存在")] * 3

    job = await _undiscard(film)

    assert (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.GONE)
    assert await film.bench.repo.find_tasks(statuses=None, task_types=[TaskType.DISCARD_RESTORE]) == []
