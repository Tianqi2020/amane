"""(fork) 启动时剩下的几处调用出错也不挡启动; 「再试一次」看现在的执行器有没有在跑."""

from pathlib import Path

import pytest
from starlette.testclient import TestClient

from amane.app.runtime import AppRuntime
from amane.config.manager import HotSettings
from amane.db import Repository
from tests.api.conftest import make_app


def _client(tmp_path: Path) -> TestClient:
    app = make_app(HotSettings(), tmp_path / "data", tmp_path / "logs", tmp_path / "files")
    return TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))


@pytest.mark.parametrize("name", ["check_undo_records", "recover_processing_image_reviews"])
def test_boots_when_a_startup_read_fails(name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_args: object) -> None:
        raise OSError("database is locked")

    monkeypatch.setattr(Repository, name, broken)
    with _client(tmp_path) as client:
        assert client.get("/api/tasks/worker").status_code == 200


def test_retry_of_interrupted_step_sees_tasks_on_the_current_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    async def broken_once(*_args: object, **_kwargs: object) -> tuple[int, int]:
        calls.append(1)
        if len(calls) == 1:
            raise OSError("database is locked")
        return 0, 0

    monkeypatch.setattr(Repository, "recover_interrupted_tasks", broken_once)
    with _client(tmp_path) as client:
        monkeypatch.setattr(AppRuntime, "running_task_count", property(lambda _self: 1))
        before = len(calls)
        response = client.post("/api/system/startup-steps/interrupted_tasks/retry")
        assert response.status_code == 409 and "有任务正在跑" in response.text, response.text
        assert len(calls) == before  # 关停时还会再收拾一次, 要在里面查
