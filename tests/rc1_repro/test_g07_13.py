"""RC1 G07-13: 打包时的 ``PermissionError`` / 磁盘满不是「坏压缩包」."""

import errno
from typing import Any

import pytest

from amane.cloud115.jobs import pack_upload
from amane.db.cloud115_models import Cloud115JobProblem, Cloud115JobStatus
from tests.cloud115.jobs.conftest import Film, film  # noqa: F401
from tests.cloud115.repack.bench import KEY

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _repack_that_raises(
    film: Film,  # noqa: F811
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
    film: Film,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hit = await _repack_that_raises(film, monkeypatch, PermissionError(errno.EACCES, "被占用", "ABC-123.rar"))

    job = await film.bench.upload(film.id)

    assert hit
    assert (job.status, job.problem) != (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.BAD_ARCHIVE), job.detail
    assert job.status == Cloud115JobStatus.WAITING, (job.status, job.problem, job.detail)


async def test_a_full_disk_while_packing_is_not_a_bad_archive(
    film: Film,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hit = await _repack_that_raises(film, monkeypatch, OSError(errno.ENOSPC, "磁盘满了"))

    job = await film.bench.upload(film.id)

    assert hit
    assert job.problem != Cloud115JobProblem.BAD_ARCHIVE, (job.status, job.problem, job.detail)
