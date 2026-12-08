"""启动时对上次没做完的任务的处置: ask / continue / restart 策略与 continue / restart / discard 决定."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy import update
from sqlmodel import col

from amane.api.app import create_app
from amane.api.routes import API_PREFIX
from amane.config import HotSettings
from amane.db.models import Task, TaskStatus, TaskType
from amane.db.repository import Repository
from amane.scheduler.worker import CANCEL_ERROR, AsyncWorker
from tests.api.conftest import make_app
from tests.helpers import finish_task


@pytest.fixture(autouse=True)
def _no_claiming(monkeypatch: pytest.MonkeyPatch) -> None:
    """worker 不开认领循环: 恢复后的排队任务会真的去联网刮削, 这里只看库与暂停状态."""
    monkeypatch.setattr(AsyncWorker, "start", lambda self: None)


def _hot(policy: str) -> HotSettings:
    hot = HotSettings()
    return hot.model_copy(update={"worker": hot.worker.model_copy(update={"resume_on_start": policy})})


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[tuple[FastAPI, AsyncClient]]:
    ctx = app.router.lifespan_context(app)
    await ctx.__aenter__()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url=f"http://test{API_PREFIX}/") as client:
            yield app, client
    finally:
        await ctx.__aexit__(None, None, None)


async def _seed(repo: Repository, root: Path) -> dict[str, int]:
    """上次运行留下的现场: 已整理落盘 / 刮完没整理 / 排队刮削 / 演员刮削 / 整库整理 / 一个被打断在运行中的刮削."""
    lib = await repo.create_library(name="lib", path=str(root))
    assert lib.id is not None
    ids: dict[str, int] = {}
    for key in ("done", "scraped", "queued", "running", "organized_queued"):
        media = await repo.create_media_file(lib.id, path=str(root / f"{key.upper().replace('_', '')}-001.mp4"))
        assert media.id is not None
        ids[key] = media.id
    # done: 早先的整理已把它落盘.
    organize_done = await repo.create_task(TaskType.ORGANIZE, {"library_id": lib.id, "media_file_ids": [ids["done"]]})
    assert organize_done.id is not None
    await finish_task(
        repo,
        organize_done.id,
        {"type": "organize", "organized": 1, "misfit": 0, "skipped": 0, "conflicted": 0, "failed": 0},
    )
    # 同一文件再来一次排队整理 + 排队刮削 (强制重刮): 已落盘, 重新开始时不重刮.
    await repo.create_task(TaskType.ORGANIZE, {"library_id": lib.id, "media_file_ids": [ids["done"]]})
    await repo.create_task(TaskType.SCRAPE, {"number": "DONE-001", "media_file_id": ids["done"]})
    # scraped: 只有排队的整理 (整理记录里只有冲突, 没落盘).
    conflicted = await repo.create_task(TaskType.ORGANIZE, {"library_id": lib.id, "media_file_ids": [ids["scraped"]]})
    assert conflicted.id is not None
    await finish_task(
        repo,
        conflicted.id,
        {"type": "organize", "organized": 0, "misfit": 0, "skipped": 0, "conflicted": 1, "failed": 0},
    )
    await repo.create_task(TaskType.ORGANIZE, {"library_id": lib.id, "media_file_ids": [ids["scraped"]]})
    # queued: 排队刮削, 带旧 NFO 选项与全部缓存.
    await repo.create_task(
        TaskType.SCRAPE,
        {
            "number": "QUEUED-001",
            "media_file_id": ids["queued"],
            "use_cache": ["metadata", "trans"],
            "legacy_nfo": True,
        },
        priority=5,
    )
    # running: 被打断时正在刮削 -> 启动清扫放回队列.
    running = await repo.create_task(TaskType.SCRAPE, {"number": "RUNNING-001", "media_file_id": ids["running"]})
    assert running.id is not None
    async with repo._session() as session:
        await session.exec(update(Task).where(col(Task.id) == running.id).values(status=TaskStatus.RUNNING))
        await session.commit()
    await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 9})
    await repo.create_task(TaskType.ORGANIZE, {"library_id": lib.id, "path": str(root)})
    return ids


async def _tasks(repo: Repository) -> list[Task]:
    return sorted(await repo.find_tasks(), key=lambda t: t.id or 0)


@asynccontextmanager
async def _restarted(
    tmp_path: Path, policy: str, *, seed: bool = True
) -> AsyncIterator[tuple[FastAPI, AsyncClient, dict]]:
    """先跑一轮 (默认策略, 无任务时不暂停) 播种并正常退出, 再按 ``policy`` 重启同一份数据."""
    data_dir, log_dir, files_dir = tmp_path / "data", tmp_path / "logs", tmp_path / "files"
    first = make_app(_hot(policy), data_dir, log_dir, files_dir)
    ids: dict[str, int] = {}
    async with _lifespan(first) as (app1, _):
        assert app1.state.runtime.worker.is_paused is False
        await app1.state.runtime.stop_workers(closing=False)
        if seed:
            ids = await _seed(app1.state.runtime.repo, files_dir)
    async with _lifespan(create_app()) as (app, client):
        yield app, client, ids


class TestStartup:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_ask_pauses_and_reports(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask") as (app, client, _):
            runtime = app.state.runtime
            assert runtime.worker.is_paused is True
            assert runtime.resume_pending is True
            status = (await client.get("tasks/resume")).json()
            assert status["pending"] is True
            # 排队刮削 3 个 (done / queued / running 放回队列), 整理 4 个 (done / scraped / 整库 + ...)
            assert status["scrape"] == 3
            assert status["organize"] == 3
            assert status["actor_scrape"] == 1
            assert status["root_task_ids"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_continue_policy_does_not_pause(self, tmp_path: Path):
        async with _restarted(tmp_path, "continue") as (app, client, _):
            assert app.state.runtime.worker.is_paused is False
            assert app.state.runtime.resume_pending is False
            assert (await client.get("tasks/resume")).json() == {
                "pending": False,
                "scrape": 0,
                "organize": 0,
                "actor_scrape": 0,
                "refresh": 0,
                "root_task_ids": [],
            }

    @pytest.mark.asyncio(loop_scope="function")
    async def test_nothing_unfinished_does_not_pause(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask", seed=False) as (app, client, _):
            assert app.state.runtime.worker.is_paused is False
            assert (await client.get("tasks/resume")).json()["pending"] is False
            assert (await client.post("tasks/resume", json={"action": "continue"})).status_code == 409

    @pytest.mark.asyncio(loop_scope="function")
    async def test_restart_policy_restarts_without_asking(self, tmp_path: Path):
        async with _restarted(tmp_path, "restart") as (app, _client, _):
            assert app.state.runtime.resume_pending is False
            assert app.state.runtime.worker.is_paused is False
            cancelled = [t for t in await _tasks(app.state.runtime.repo) if t.error == CANCEL_ERROR]
            assert cancelled  # 旧任务已取消 (新任务可能已被 worker 认领, 不看)


class TestDecision:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_plain_worker_resume_clears_pending(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask") as (app, client, _):
            resumed = await client.post("tasks/worker/resume")
            assert resumed.json()["paused"] is False
            assert app.state.runtime.resume_pending is False
            assert (await client.get("tasks/resume")).json()["pending"] is False

    @pytest.mark.asyncio(loop_scope="function")
    async def test_continue(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask") as (app, client, _):
            repo: Repository = app.state.runtime.repo
            before = [(t.id, t.status) for t in await _tasks(repo)]
            resp = await client.post("tasks/resume", json={"action": "continue"})
            assert resp.status_code == 200
            assert resp.json()["cancelled"] == 0
            assert app.state.runtime.resume_pending is False
            assert [(t.id, t.status) for t in await _tasks(repo)] == before

    @pytest.mark.asyncio(loop_scope="function")
    async def test_discard_cancels_everything(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask") as (app, client, _):
            repo: Repository = app.state.runtime.repo
            resp = await client.post("tasks/resume", json={"action": "discard"})
            assert resp.status_code == 200
            assert resp.json()["cancelled"] == 7
            assert await repo.find_tasks(statuses=[TaskStatus.QUEUED]) == []
            assert app.state.runtime.resume_pending is False

    @pytest.mark.asyncio(loop_scope="function")
    async def test_restart_rescrapes_only_unorganized(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask") as (app, client, ids):
            repo: Repository = app.state.runtime.repo
            old_max = max(t.id or 0 for t in await _tasks(repo))
            resp = await client.post("tasks/resume", json={"action": "restart"})
            assert resp.status_code == 200
            body = resp.json()
            assert body["cancelled"] == 7
            assert body["kept_organized"] == 1
            assert body["dropped_organize"] == 1
            assert body["resubmitted_scrapes"] == 3
            assert app.state.runtime.resume_pending is False

            tasks = await _tasks(repo)
            new = [t for t in tasks if (t.id or 0) > old_max]
            assert {t.type for t in new} == {TaskType.SCRAPE}
            by_file = {t.payload["media_file_id"]: t for t in new}
            # 已落盘的 "done" 不重刮; 其余三个 (排队刮削 / 被打断 / 刮完没整理) 各一条.
            assert set(by_file) == {ids["queued"], ids["running"], ids["scraped"]}
            for task in new:
                assert task.status is TaskStatus.QUEUED
                assert sorted(task.payload["use_cache"]) == ["trans"]
            # 按原任务: 旧 NFO 选项与优先级保留; 没有原任务的 (刮完没整理) 走默认.
            assert by_file[ids["queued"]].payload["legacy_nfo"] is True
            assert by_file[ids["queued"]].priority == 5
            assert by_file[ids["scraped"]].payload["number"] == "SCRAPED-001"
            assert not by_file[ids["scraped"]].payload.get("legacy_nfo")
            # 旧的排队任务全部取消; 早先 DONE 的整理记录原样.
            for task in tasks:
                if (task.id or 0) <= old_max:
                    assert task.status in (TaskStatus.DONE, TaskStatus.FAILED)
            assert sum(t.error == CANCEL_ERROR for t in tasks) == 7

    @pytest.mark.asyncio(loop_scope="function")
    async def test_unknown_action_rejected(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask") as (_, client, _):
            assert (await client.post("tasks/resume", json={"action": "nope"})).status_code == 422
