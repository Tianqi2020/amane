"""用户原有的 115 任务下到的广告不删, 只告警 (Q498). 只从提交云下载这一件的入口进."""

from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio

from amane import failures
from amane.app.alerts import AlertBoard
from amane.db.cloud115_models import Cloud115JobStatus
from amane.enums import ForumSource
from tests.cloud115.jobs.bench import JobBench
from tests.cloud115.jobs.links import magnet
from tests.cloud115.repack.bench import VIDEO

pytestmark = pytest.mark.asyncio(loop_scope="function")


@pytest_asyncio.fixture
async def alerts(bench: JobBench) -> AsyncGenerator[AlertBoard]:
    failures.bind(bench.alerts)
    yield bench.alerts
    failures.bind(None)


async def test_ads_stay_in_a_task_the_user_already_had(bench: JobBench, alerts: AlertBoard) -> None:
    """(Q498) 115 回「已存在」(任务是用户原有的): 广告不进回收站, 告警里说没清."""
    link = magnet("theirs")
    bench.links.seed(link, {"ABC-123/ABC-123.mp4": VIDEO, "ABC-123/最新地址.url": b"2"})
    await bench.links.add([link], bench.cloud.add("/我的/"))
    await bench.post("ABC-123", "ABC-123", (ForumSource.MAGNET, link))
    await bench.scan()

    row = await bench.download("ABC-123")

    assert row.status == Cloud115JobStatus.DONE
    assert bench.cloud.recycle == []
    assert "没清广告" in "".join(alert.params.get("details", "") for alert in alerts.items())
