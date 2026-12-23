"""撤销弃置而包只在 115 上: 取回来, 再提交撤销任务."""

from __future__ import annotations

import shutil
from typing import TYPE_CHECKING

import pytest

from amane.cloud115.api import Rejected
from amane.cloud115.classify import match_key
from amane.db.cloud115_models import Cloud115Job, Cloud115JobKind, Cloud115JobProblem, Cloud115JobStatus
from amane.enums import TaskType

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


async def test_packs_still_here_are_not_downloaded(film: Film) -> None:
    await _uploaded(film)
    (film.case.root / "已上传/lib/ABC-123/ABC-123.internal").unlink()

    assert (await _undiscard(film)).status == Cloud115JobStatus.DONE

    assert film.bench.courier.downloads == 1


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
