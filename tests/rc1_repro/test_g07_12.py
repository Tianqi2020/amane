"""RC1 G07-12: 读清单时非网络类的单部失败, 任务结果要带 ``stopped``."""

from typing import Any

import pytest

from amane.javlibrary_sync.executor import SyncExecutor
from amane.net.errors import FailureReason, SourceError
from tests.javlibrary_sync.test_executor import Clock, _cfg
from tests.javlibrary_sync.test_gateway import BASE, FakeClient, _gateway

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_a_list_page_failing_for_a_non_network_reason_ends_as_stopped(repo: Any) -> None:
    client = FakeClient()
    url = f"{BASE}/cn/mv_owned.php?page=1"
    client.pages[url] = SourceError(FailureReason.HTTP_ERROR, url=url)
    clock = Clock()
    executor = SyncExecutor(repo, _gateway(client), _cfg(), sleep=clock.sleep, uniform=clock.uniform)

    report = await executor.run()  # 现在这里直接抛 ItemFailed

    assert report.stopped is not None
