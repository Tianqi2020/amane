"""打包时文件被占用、磁盘满不是「坏压缩包」."""

from __future__ import annotations

import asyncio
import errno
from typing import TYPE_CHECKING, Any

import pytest

from amane.cloud115.jobs import pack_upload
from amane.cloud115.stops import Cloud115PauseReason
from amane.db.cloud115_models import Cloud115JobProblem, Cloud115JobStatus

from ..repack.bench import KEY

if TYPE_CHECKING:
    from .conftest import Film

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _repack_that_raises(
    film: Film,
    monkeypatch: pytest.MonkeyPatch,
    error: OSError,
) -> list[bool]:
    """没加密的旧包传之前要重新打包; 打包那一步抛 ``error``."""
    film.key(None)
    await film.discard()
    film.key(KEY)
    hit: list[bool] = []

    async def pack_files(*_: Any, **__: Any) -> None:
        hit.append(True)
        raise error

    monkeypatch.setattr(pack_upload, "pack_files", pack_files)
    return hit


async def test_a_file_in_use_while_packing_waits_and_retries(
    film: Film,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hit = await _repack_that_raises(film, monkeypatch, PermissionError(errno.EACCES, "被占用", "ABC-123.rar"))

    job = await film.bench.upload(film.id)

    assert hit
    assert (job.status, job.problem) != (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.BAD_ARCHIVE), job.detail
    assert job.status == Cloud115JobStatus.WAITING, (job.status, job.problem, job.detail)


async def test_a_full_disk_while_packing_is_not_a_bad_archive(
    film: Film,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hit = await _repack_that_raises(film, monkeypatch, OSError(errno.ENOSPC, "磁盘满了"))
    monkeypatch.setattr(film.bench.service._backoff, "next_wait", lambda _: None)  # 不等退避

    job = await film.bench.upload(film.id)

    assert hit
    assert job.problem != Cloud115JobProblem.BAD_ARCHIVE, (job.status, job.problem, job.detail)
    for _ in range(100):
        if (stopped := (await film.bench.repo.cloud115_job_state()).stopped) is not None:
            break
        await asyncio.sleep(0.05)
    assert stopped == Cloud115PauseReason.DISK_FULL.value
