"""任务记录器留在内存里的响应正文有上限 (Q436). 只从记录器记一次请求的入口进."""

from pathlib import Path

from amane.config import HotSettings
from amane.db.models import Task, TaskStatus, TaskType
from amane.observability.recorder import Recorder


def test_response_bodies_held_by_a_task_are_capped(tmp_path: Path) -> None:
    """(Q436) 记下共 300 MB 的正文后, 内存里留着的不超过默认上限 256 MB."""
    task = Task(id=42, type=TaskType.SCRAPE, status=TaskStatus.RUNNING, payload={"number": "ABC-1"}, priority=0)
    rec = Recorder.begin(tmp_path, task, HotSettings())
    body = b"a" * (5 * 1024 * 1024)  # 同一个对象反复记, 实际只占 5 MB
    try:
        for index in range(60):
            rec.record_http(
                method="GET",
                url=f"https://example.com/{index}",
                status=200,
                error=None,
                content_type="text/html",
                body=body,
                elapsed_ms=1,
            )

        assert sum(len(item.body or b"") for item in rec._exchanges) <= 256 * 1024 * 1024
    finally:
        rec.close()
