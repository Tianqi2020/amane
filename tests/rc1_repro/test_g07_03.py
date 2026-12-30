"""RC1 G07-03: 115 云下载交了离线任务、还没记下就被取消."""

import asyncio
from collections.abc import Sequence
from typing import Any

import pytest

from amane.cloud115.cloud_download.links import content_key
from amane.db.cloud115_models import Cloud115JobStatus
from amane.enums import ForumSource
from tests.cloud115.jobs.bench import JobBench
from tests.cloud115.jobs.conftest import bench  # noqa: F401
from tests.cloud115.jobs.links import magnet

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_canceling_between_add_and_save_still_cancels_the_task_on_115(
    bench: JobBench,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = magnet("slow")
    bench.links.slow.add(content_key(link))
    await bench.post("ABC-123", "ABC-123", (ForumSource.MAGNET, link))
    await bench.scan()

    received, reply = asyncio.Event(), asyncio.Event()
    real = bench.links.add

    async def add(urls: Sequence[str], folder_id: str) -> Any:
        answer = await real(urls, folder_id)  # 115 已经收下任务
        received.set()
        await reply.wait()  # 应答还在路上
        return answer

    monkeypatch.setattr(bench.links, "add", add)
    job = await bench.queue_download("ABC-123")
    assert job.id is not None
    bench.service.start()
    async with asyncio.timeout(20):
        await received.wait()
    assert content_key(link) in bench.links.tasks

    cancel = asyncio.create_task(bench.service.cancel(job.id))
    await asyncio.sleep(0.05)
    reply.set()
    async with asyncio.timeout(20):
        assert await cancel
        while True:  # 等下一轮 drop_canceled 处理完这一件 (problem 清空)
            row = await bench.repo.cloud115_job(job.id)
            assert row is not None
            if row.problem is None:
                break
            await asyncio.sleep(0.01)

    assert row.status == Cloud115JobStatus.CANCELED
    assert content_key(link) not in bench.links.tasks, f"115 上的离线任务还在; 取消过的: {bench.links.canceled}"
