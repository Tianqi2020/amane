"""启动时对上次没做完的任务的处置: ask / continue / restart 策略与 continue / restart / discard 决定."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi import FastAPI
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy import update
from sqlmodel import col

from amane.api.app import create_app
from amane.api.routes import API_PREFIX
from amane.app.resume import restart_unfinished, snapshot_unfinished, summarize_unfinished
from amane.config import HotSettings
from amane.db.models import MediaFileStatus, Task, TaskStatus, TaskType, is_cancel_error
from amane.db.repository import Repository
from amane.scheduler.worker import AsyncWorker
from tests.api.conftest import as_script, make_app, ui_headers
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
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url=f"http://test{API_PREFIX}/", headers=await ui_headers(app)
        ) as client:
            yield app, client
    finally:
        await ctx.__aexit__(None, None, None)


async def _seed(repo: Repository, root: Path) -> dict[str, int]:
    """上次运行留下的现场: 已整理落盘 / 刮完没整理 / 排队刮削 / 演员刮削 / 整库整理 / 一个被打断在运行中的刮削."""
    lib = await repo.create_library(name="lib", path=str(root))
    assert lib.id is not None
    ids: dict[str, int] = {}
    for key in ("done", "scraped", "queued", "running", "review"):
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
    # scraped: 刮削已完成并派生出排队的整理 (TaskLink 上有 SCRAPE 父任务); 先前整理记录里只有冲突, 没落盘.
    conflicted = await repo.create_task(TaskType.ORGANIZE, {"library_id": lib.id, "media_file_ids": [ids["scraped"]]})
    assert conflicted.id is not None
    await finish_task(
        repo,
        conflicted.id,
        {"type": "organize", "organized": 0, "misfit": 0, "skipped": 0, "conflicted": 1, "failed": 0},
    )
    parent = await repo.create_task(
        TaskType.SCRAPE,
        {"number": "SCRAPED-001", "media_file_id": ids["scraped"], "legacy_nfo": True},
        priority=3,
    )
    assert parent.id is not None
    async with repo._session() as session:
        await session.exec(update(Task).where(col(Task.id) == parent.id).values(status=TaskStatus.RUNNING))
        await session.commit()
    await repo.complete_task_with_followups(
        parent.id,
        None,
        [("organize:x", TaskType.ORGANIZE, {"library_id": lib.id, "media_file_ids": [ids["scraped"]]}, -1)],
    )
    # review: 审核页提交的整理, 没有父刮削, 重新开始时原样重提.
    await repo.create_task(TaskType.ORGANIZE, {"library_id": lib.id, "media_file_ids": [ids["review"]]})
    # 其他类型: 任何处置都不动它.
    await repo.create_task(TaskType.CLEANUP, {"x": 1})
    # queued: 同一文件两条排队刮削, 后者 (id 更大) 的载荷生效, 优先级取最大.
    await repo.create_task(TaskType.SCRAPE, {"number": "QUEUED-001", "media_file_id": ids["queued"]}, priority=7)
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
    async def test_ask_counts_every_queued_type(self, tmp_path: Path):
        """(fork, Q617) 停着的不只这四类: 其它类型单独数, 挡住的类型不算."""
        async with _restarted(tmp_path, "ask", seed=False) as (app, _client, _):
            repo: Repository = app.state.runtime.repo
            await repo.create_task(TaskType.UPSCALE, {})
            await repo.create_task(TaskType.CLEANUP, {})
            scope = await snapshot_unfinished(repo)
            summary = await summarize_unfinished(repo, scope, [TaskType.CLEANUP])
            assert summary.others == {TaskType.UPSCALE: 1}
            assert summary.total == 1

    @pytest.mark.asyncio(loop_scope="function")
    async def test_ask_pauses_and_reports(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask") as (app, client, _):
            runtime = app.state.runtime
            assert runtime.worker.is_paused is True
            assert runtime.resume_pending is True
            status = (await client.get("tasks/resume")).json()
            assert status["pending"] is True
            # 排队刮削 3 个 (done / queued / running 放回队列), 整理 4 个 (done / scraped / 整库 + ...)
            assert status["scrape"] == 4
            assert status["organize"] == 4
            assert status["actor_scrape"] == 1
            assert status["root_task_ids"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_startup_worker_gets_max_parked(self, tmp_path: Path):
        """(fork) 启动时建的第一个 worker 也要带工作位软让位上限 (之前漏传, 默认 0 = 不生效)."""
        async with _restarted(tmp_path, "continue", seed=False) as (app, _client, _):
            runtime = app.state.runtime
            expected = runtime.config.hot.worker.effective_max_parked
            assert expected > 0 and runtime.worker._parks.max_parked == expected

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
                "others": {},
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
            cancelled = [t for t in await _tasks(app.state.runtime.repo) if is_cancel_error(t.error)]
            assert cancelled  # 旧任务已取消 (新任务可能已被 worker 认领, 不看)


class TestDecision:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_restarting_an_unfinished_organize_needs_the_user(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask") as (app, client, _):
            as_script(client)
            body = {"action": "restart"}
            refused = await client.post("tasks/resume", json=body, headers={"X-Amane-Operator": "sync-script"})
            assert refused.status_code == 403
            assert app.state.runtime.resume_pending is True
            said = {"X-Amane-Operator": "sync-script", "X-Amane-Approval": quote("好的, 重新提交")}
            approved = await client.post("tasks/resume", json=body, headers=said)
            assert approved.status_code == 200, approved.text
            assert app.state.runtime.resume_pending is False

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
    async def test_discard_only_resume_types_and_snapshot(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask") as (app, client, _):
            repo: Repository = app.state.runtime.repo
            # 启动之后新提交的 (快照之外) 不碰.
            late_scrape = await repo.create_task(TaskType.SCRAPE, {"number": "LATE-001"})
            resp = await client.post("tasks/resume", json={"action": "discard"})
            assert resp.status_code == 200
            assert resp.json()["cancelled"] == 9
            still = await repo.find_tasks(statuses=[TaskStatus.QUEUED])
            assert {t.type for t in still} == {TaskType.CLEANUP, TaskType.SCRAPE}
            assert {t.id for t in still if t.type is TaskType.SCRAPE} == {late_scrape.id}
            assert app.state.runtime.resume_pending is False

    @pytest.mark.asyncio(loop_scope="function")
    async def test_get_has_no_side_effect(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask") as (app, client, _):
            repo: Repository = app.state.runtime.repo
            await repo.fail_queued_tasks(
                error="x", task_types=[TaskType.SCRAPE, TaskType.ORGANIZE, TaskType.ACTOR_SCRAPE]
            )
            status = (await client.get("tasks/resume")).json()
            assert status["pending"] is True
            assert status["scrape"] == 0
            assert app.state.runtime.worker.is_paused is True

    @pytest.mark.asyncio(loop_scope="function")
    async def test_concurrent_decisions_run_once(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask") as (_, client, _):
            first, second = await asyncio.gather(
                client.post("tasks/resume", json={"action": "restart"}),
                client.post("tasks/resume", json={"action": "restart"}),
            )
            assert sorted([first.status_code, second.status_code]) == [200, 409]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_restart_rescrapes_only_unorganized(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask") as (app, client, ids):
            repo: Repository = app.state.runtime.repo
            old_max = max(t.id or 0 for t in await _tasks(repo))
            late_scrape = await repo.create_task(TaskType.SCRAPE, {"number": "LATE-001"})
            resp = await client.post("tasks/resume", json={"action": "restart"})
            assert resp.status_code == 200
            body = resp.json()
            # 取消: 刮削 4 + 整理 4; 演员刮削不取消, 其他类型与快照之外的不动.
            assert body["cancelled"] == 8
            assert body["kept_organized"] == 1
            assert body["resubmitted_scrapes"] == 4
            assert body["resubmitted_organizes"] == 2
            assert app.state.runtime.resume_pending is False

            tasks = await _tasks(repo)
            late_id = late_scrape.id or 0
            new = [t for t in tasks if (t.id or 0) > late_id]
            scrapes = [t for t in new if t.type is TaskType.SCRAPE]
            by_file = {t.payload["media_file_id"]: t for t in scrapes}
            # 排队中的刮削一律重提 (含已落盘的 "done": 手动重刮); 多条合一; 派生整理按父刮削重刮.
            assert len(scrapes) == 4
            assert set(by_file) == {ids["done"], ids["queued"], ids["running"], ids["scraped"]}
            for task in scrapes:
                assert task.status is TaskStatus.QUEUED
                assert sorted(task.payload["use_cache"]) == ["trans"]
            # 同一文件多条: 后者的载荷, 优先级取最大.
            assert by_file[ids["queued"]].payload["legacy_nfo"] is True
            assert by_file[ids["queued"]].priority == 7
            # 由刮削派生的整理: 按父刮削的载荷重刮.
            assert by_file[ids["scraped"]].payload["number"] == "SCRAPED-001"
            assert by_file[ids["scraped"]].payload["legacy_nfo"] is True
            assert by_file[ids["scraped"]].priority == 3
            # 没有父刮削的整理 (审核页) 与整库整理原样重提, 后者排在重刮之后.
            organizes = [t for t in new if t.type is TaskType.ORGANIZE]
            assert len(organizes) == 2
            assert {t.priority for t in organizes} == {0, -1}
            assert any(t.payload.get("media_file_ids") == [ids["review"]] for t in organizes)
            assert {t.type for t in new} == {TaskType.SCRAPE, TaskType.ORGANIZE}
            queued_after = {t.type for t in tasks if t.status is TaskStatus.QUEUED and (t.id or 0) <= old_max}
            assert queued_after == {TaskType.ACTOR_SCRAPE, TaskType.CLEANUP}
            assert sum(is_cancel_error(t.error) for t in tasks) == 8
            assert (await repo.get_task(late_scrape.id)).status is TaskStatus.QUEUED  # type: ignore[union-attr]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_restart_skips_files_covered_by_resubmitted_refresh(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask", seed=False) as (app, _client, _):
            repo: Repository = app.state.runtime.repo
            root = tmp_path / "files"
            lib = await repo.create_library(name="r", path=str(root))
            assert lib.id is not None
            pending = await repo.create_media_file(lib.id, path=str(root / "sub" / "PEND-001.mp4"))
            outside = await repo.create_media_file(lib.id, path=str(root / "other" / "OUT-001.mp4"))
            scraped = await repo.create_media_file(lib.id, path=str(root / "SCR-001.mp4"))
            assert pending.id is not None and outside.id is not None and scraped.id is not None
            await repo.update_media_file(scraped.id, status=MediaFileStatus.SCRAPED)
            # 子目录刷新: 刷新派生刮削按库与状态取文件, 不按路径过滤, 目录外同库的 pending 文件也在范围内.
            await repo.create_task(TaskType.REFRESH, {"library_id": lib.id, "path": str(root / "sub")})
            for media, number in ((pending, "PEND-001"), (outside, "OUT-001"), (scraped, "SCR-001")):
                await repo.create_task(TaskType.SCRAPE, {"number": number, "media_file_id": media.id})
            scope = await snapshot_unfinished(repo)
            outcome = await restart_unfinished(repo, scope)
            assert outcome.resubmitted_refreshes == 1
            assert outcome.resubmitted_scrapes == 1
            new = [t for t in await _tasks(repo) if (t.id or 0) > max(scope)]
            assert [t.payload["media_file_id"] for t in new if t.type is TaskType.SCRAPE] == [scraped.id]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_restart_rescrapes_file_whose_new_organize_never_finished(self, tmp_path: Path):
        """已落盘的影片被重刮后, 新的整理没跑完就中断: 新元数据没写进磁盘, 按未落盘处理."""
        async with _restarted(tmp_path, "ask", seed=False) as (app, _client, _):
            repo: Repository = app.state.runtime.repo
            root = tmp_path / "files"
            lib = await repo.create_library(name="r", path=str(root))
            assert lib.id is not None
            media = await repo.create_media_file(lib.id, path=str(root / "AA-001.mp4"))
            assert media.id is not None
            result = {"type": "organize", "organized": 1, "misfit": 0, "skipped": 0, "conflicted": 0, "failed": 0}
            organize = await repo.create_task(TaskType.ORGANIZE, {"library_id": lib.id, "media_file_ids": [media.id]})
            assert organize.id is not None
            await finish_task(repo, organize.id, result)
            assert await repo.organized_media_file_ids([media]) == {media.id}
            # 手动重刮: 刮削完成 (晚于整理), 派生的新整理排队中.
            rescrape = await repo.create_task(
                TaskType.SCRAPE, {"number": "AA-001", "media_file_id": media.id, "legacy_nfo": True}
            )
            assert rescrape.id is not None
            async with repo._session() as session:
                await session.exec(update(Task).where(col(Task.id) == rescrape.id).values(status=TaskStatus.RUNNING))
                await session.commit()
            await repo.complete_task_with_followups(
                rescrape.id,
                None,
                [("organize:x", TaskType.ORGANIZE, {"library_id": lib.id, "media_file_ids": [media.id]}, -1)],
            )
            assert await repo.organized_media_file_ids([media]) == set()
            scope = await snapshot_unfinished(repo)
            outcome = await restart_unfinished(repo, scope)
            assert outcome.kept_organized == 0
            assert outcome.resubmitted_scrapes == 1
            new = [t for t in await _tasks(repo) if (t.id or 0) > max(scope) and t.type is TaskType.SCRAPE]
            assert len(new) == 1
            assert new[0].payload["legacy_nfo"] is True
            assert sorted(new[0].payload["use_cache"]) == ["trans"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_restart_keeps_queued_manual_rescrape_of_organized_file(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask", seed=False) as (app, _client, _):
            repo: Repository = app.state.runtime.repo
            root = tmp_path / "files"
            lib = await repo.create_library(name="r", path=str(root))
            assert lib.id is not None
            media = await repo.create_media_file(lib.id, path=str(root / "BB-001.mp4"))
            assert media.id is not None
            result = {"type": "organize", "organized": 1, "misfit": 0, "skipped": 0, "conflicted": 0, "failed": 0}
            organize = await repo.create_task(TaskType.ORGANIZE, {"library_id": lib.id, "media_file_ids": [media.id]})
            assert organize.id is not None
            await finish_task(repo, organize.id, result)
            await repo.create_task(TaskType.SCRAPE, {"number": "BB-001", "media_file_id": media.id})
            scope = await snapshot_unfinished(repo)
            outcome = await restart_unfinished(repo, scope)
            assert outcome.resubmitted_scrapes == 1
            assert outcome.cancelled == 1

    @pytest.mark.asyncio(loop_scope="function")
    async def test_restart_failure_midway_cancels_new_tasks(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        async with _restarted(tmp_path, "ask") as (app, _client, _):
            repo: Repository = app.state.runtime.repo
            scope = await snapshot_unfinished(repo)
            real = repo.create_tasks
            calls = 0

            async def flaky(task_type, payloads, priority=0, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise RuntimeError("boom")
                return await real(task_type, payloads, priority=priority, **kwargs)

            monkeypatch.setattr(repo, "create_tasks", flaky)
            with pytest.raises(RuntimeError):
                await restart_unfinished(repo, scope)
            monkeypatch.undo()
            queued = {t.id for t in await repo.find_tasks(statuses=[TaskStatus.QUEUED])}  # (Q617) 快照含各类型
            assert scope <= queued
            assert queued - scope == set()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_restart_policy_failure_falls_back_to_ask(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        async def boom(*args: object, **kwargs: object) -> None:
            raise RuntimeError("boom")

        monkeypatch.setattr("amane.app.bootstrap.restart_unfinished", boom)
        async with _restarted(tmp_path, "restart") as (app, _client, _):
            assert app.state.runtime.resume_pending is True
            assert app.state.runtime.worker.is_paused is True


class TestOrganizedRecord:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_undo_and_reused_id_invalidate_old_records(
        self, client: AsyncClient, repo: Repository, seed_library: Repository, stop_worker: None
    ):
        result = {"type": "organize", "organized": 1, "misfit": 0, "skipped": 0, "conflicted": 0, "failed": 0}
        # 记录先于文件存在 (文件 id 被删后复用): 不算这个文件已落盘.
        ghost = await repo.create_task(TaskType.ORGANIZE, {"library_id": 1, "media_file_ids": [1]})
        assert ghost.id is not None
        await finish_task(repo, ghost.id, result)
        reused = await repo.create_media_file(1, path="/x/AA-001.mp4")
        assert reused.id == 1
        assert await repo.organized_media_file_ids([reused]) == set()

        # 记录晚于文件: 算落盘.
        real = await repo.create_task(TaskType.ORGANIZE, {"library_id": 1, "media_file_ids": [1]})
        assert real.id is not None
        await finish_task(repo, real.id, result)
        assert await repo.organized_media_file_ids([reused]) == {1}

        # 之后做过一次测试模式撤回: 落盘被还原, 记录作废.
        undo = await repo.create_task(TaskType.TEST_MODE_UNDO, {})
        assert undo.id is not None
        await finish_task(repo, undo.id, {"type": "test_mode_undo"})
        assert await repo.organized_media_file_ids([reused]) == set()

    @pytest.mark.asyncio(loop_scope="function")
    async def test_unknown_action_rejected(self, tmp_path: Path):
        async with _restarted(tmp_path, "ask") as (_, client, _):
            assert (await client.post("tasks/resume", json={"action": "nope"})).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_hold_release_endpoints_persist(tmp_path: Path):
    """hold / release 改的就是 config.worker.held_types: 落盘, 与 PATCH /config 一致, 重启后仍在."""
    first = make_app(_hot("ask"), tmp_path / "data", tmp_path / "logs", tmp_path / "files")
    async with _lifespan(first) as (_, client):
        assert (await client.get("tasks/worker")).json()["held_types"] == []
        resp = await client.post("tasks/worker/hold", json={"types": ["organize", "actor_scrape"]})
        assert resp.json()["held_types"] == ["organize", "actor_scrape"]
        resp = await client.post("tasks/worker/hold", json={"types": ["organize"]})  # 幂等
        assert resp.json()["held_types"] == ["organize", "actor_scrape"]
        assert (await client.get("config")).json()["worker"]["held_types"] == ["organize", "actor_scrape"]
        assert (await client.post("tasks/worker/hold", json={"types": []})).status_code == 422
    async with _lifespan(create_app()) as (_, client):  # 重启
        assert (await client.get("tasks/worker")).json()["held_types"] == ["organize", "actor_scrape"]
        resp = await client.post("tasks/worker/release", json={"types": ["organize"]})
        assert resp.json()["held_types"] == ["actor_scrape"]
        patched = await client.patch("config", json={"worker": {"held_types": []}})
        assert patched.json()["worker"]["held_types"] == []
        assert (await client.get("tasks/worker")).json()["held_types"] == []
    async with _lifespan(create_app()) as (_, client):
        assert (await client.get("tasks/worker")).json()["held_types"] == []
