"""任务分组 HTTP: 各入口建组、列表 / 详情 / 总览 / 组内任务、按组清除."""

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import update
from sqlmodel import col

from amane.app.resume import restart_unfinished, snapshot_unfinished
from amane.db import RoutineType
from amane.db.models import Task, TaskGroupKind, TaskStatus, TaskType
from amane.db.repo_types import _utcnow
from amane.db.repos.nfo_reviews import ReadjudicateFile
from amane.parsing import ContentType
from amane.scheduler.cron import CronScheduler

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _group_of(repo: Repository, task_id: int):
    task = await repo.get_task(task_id)
    assert task is not None and task.group_id is not None
    group = await repo.get_task_group(task.group_id)
    assert group is not None
    return group


async def _set(repo: Repository, task_id: int, **values: object) -> None:
    async with repo._write_session() as session:
        await session.exec(update(Task).where(col(Task.id) == task_id).values(**values))
        await session.commit()


class TestEntryPoints:
    async def test_single_scrape_is_loose(self, client: AsyncClient, repo: Repository, stop_worker: None) -> None:
        resp = await client.post("tasks", json={"type": "scrape", "number": "ABC-123"})
        assert resp.status_code == 202
        assert (await _group_of(repo, resp.json()["id"])).kind is TaskGroupKind.LOOSE

    async def test_scan_submission_builds_a_scan_group(
        self, client: AsyncClient, seed_library: Repository, stop_worker: None
    ) -> None:
        resp = await client.post("tasks", json={"type": "refresh", "library_id": 1})
        assert resp.status_code == 202, resp.text
        group = await _group_of(seed_library, resp.json()["id"])
        assert group.kind is TaskGroupKind.SCAN
        assert group.title == "default" and group.params["library_id"] == 1

    async def test_library_creation_scan_builds_a_scan_group(
        self, client: AsyncClient, repo: Repository, stop_worker: None, tmp_path
    ) -> None:
        folder = tmp_path / "files" / "lib"
        folder.mkdir(parents=True)
        resp = await client.post("libraries", json={"name": "fresh", "path": str(folder), "scan": True})
        assert resp.status_code in (200, 201), resp.text
        tasks = await repo.list_tasks(task_types=[TaskType.REFRESH])
        assert len(tasks) == 1
        group = await _group_of(repo, tasks[0].id or 0)
        assert group.kind is TaskGroupKind.SCAN and group.title == "fresh"

    async def test_batch_submit_is_one_group(self, client: AsyncClient, repo: Repository, stop_worker: None) -> None:
        resp = await client.post(
            "tasks/batch/submit",
            json={"submissions": [{"type": "scrape", "number": f"BAT-{i}"} for i in range(3)]},
        )
        assert resp.status_code == 202
        groups = {(await _group_of(repo, i)).id for i in resp.json()["task_ids"]}
        assert len(groups) == 1
        group = await repo.get_task_group(groups.pop() or 0)
        assert group is not None and group.kind is TaskGroupKind.BATCH_SUBMIT

    async def test_batch_submit_without_valid_items_builds_no_group(
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ) -> None:
        await client.post("tasks/batch/submit", json={"submissions": [{"type": "scrape", "media_id": 999_999}]})
        groups, total = await repo.list_task_groups()
        assert total == 0 and groups == []

    async def test_two_batches_are_two_groups(self, client: AsyncClient, repo: Repository, stop_worker: None) -> None:
        a = (
            await client.post("tasks/batch/submit", json={"submissions": [{"type": "scrape", "number": "TWO-1"}]})
        ).json()
        b = (
            await client.post("tasks/batch/submit", json={"submissions": [{"type": "scrape", "number": "TWO-2"}]})
        ).json()
        assert (await _group_of(repo, a["task_ids"][0])).id != (await _group_of(repo, b["task_ids"][0])).id

    async def test_retranslate_builds_a_group(
        self, client: AsyncClient, repo: Repository, stop_worker: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def untranslated(**_: object) -> list[ReadjudicateFile]:
            return [
                ReadjudicateFile(11, 1, "TRA-001", ContentType.CENSORED),
                ReadjudicateFile(12, 1, "TRA-002", ContentType.CENSORED),
            ]

        monkeypatch.setattr(repo, "list_untranslated_plot_files", untranslated)
        dry = (await client.post("tasks/retranslate", json={"dry_run": True})).json()
        assert dry["matched"] == 2 and (await repo.list_task_groups())[1] == 0  # 预览不建组
        body = (await client.post("tasks/retranslate", json={})).json()
        assert body["submitted"] == 2
        groups = {(await _group_of(repo, i)).id for i in body["task_ids"]}
        assert len(groups) == 1
        group = await repo.get_task_group(groups.pop() or 0)
        assert group is not None and group.kind is TaskGroupKind.RETRANSLATE

    async def test_readjudicate_builds_a_group(
        self, client: AsyncClient, repo: Repository, stop_worker: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def unadjudicated(**_: object) -> list[ReadjudicateFile]:
            return [ReadjudicateFile(21, 1, "ADJ-001", ContentType.CENSORED)]

        monkeypatch.setattr(repo, "list_unadjudicated_files", unadjudicated)
        body = (await client.post("nfo-reviews/readjudicate", json={})).json()
        group = await _group_of(repo, body["task_ids"][0])
        assert group.kind is TaskGroupKind.READJUDICATE

    async def test_metadata_batch_scrape_builds_a_group(
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ) -> None:
        meta = await repo.upsert_metadata("MBS-001", title="x")
        assert meta.id is not None
        body = (await client.post("metadata/batch/scrape", json={"ids": [meta.id]})).json()
        group = await _group_of(repo, body["task_ids"][0])
        assert group.kind is TaskGroupKind.BATCH_SUBMIT and group.params["source"] == "metadata_batch_scrape"

    async def test_retry_builds_a_group(self, client: AsyncClient, repo: Repository, stop_worker: None) -> None:
        task = await repo.create_task(TaskType.CLEANUP, {})
        await _set(repo, task.id or 0, status=TaskStatus.FAILED, finished_at=_utcnow())
        body = (await client.post("tasks/batch", json={"action": "retry", "task_ids": [task.id]})).json()
        assert body["submitted"] == 1
        group = await _group_of(repo, body["task_ids"][0])
        assert group.kind is TaskGroupKind.RETRY

    async def test_resume_restart_builds_a_group(self, repo: Repository) -> None:
        scrape = await repo.create_task(TaskType.SCRAPE, {"number": "RES-001"})
        scope = await snapshot_unfinished(repo)
        outcome = await restart_unfinished(repo, scope)
        assert outcome.resubmitted_scrapes == 1
        fresh = [t for t in await repo.list_tasks(task_types=[TaskType.SCRAPE]) if t.status is TaskStatus.QUEUED]
        assert len(fresh) == 1 and fresh[0].id != scrape.id
        assert (await _group_of(repo, fresh[0].id or 0)).kind is TaskGroupKind.RESUME

    async def test_each_schedule_run_is_its_own_group(self, repo: Repository) -> None:
        schedule = await repo.create_schedule(
            cron="0 3 * * *",
            task_type=RoutineType.SEMANTIC_INDEX,
            payload={"type": "semantic_index"},
            next_run=datetime.now(UTC) - timedelta(minutes=1),
        )
        assert schedule.id is not None
        await CronScheduler(repo)._tick()
        await repo.update_schedule(schedule.id, next_run=datetime.now(UTC) - timedelta(minutes=1))
        await CronScheduler(repo)._tick()
        tasks = await repo.list_tasks(task_types=[TaskType.SEMANTIC_INDEX])
        assert len(tasks) == 2
        groups = [await _group_of(repo, t.id or 0) for t in tasks]
        assert groups[0].id != groups[1].id
        assert all(g.kind is TaskGroupKind.SCHEDULE and g.params["schedule_id"] == schedule.id for g in groups)


class TestGroupApi:
    async def _batch(self, client: AsyncClient, n: int = 4) -> tuple[int, list[int]]:
        body = (
            await client.post(
                "tasks/batch/submit", json={"submissions": [{"type": "scrape", "number": f"GRP-{i}"} for i in range(n)]}
            )
        ).json()
        groups = (await client.get("task-groups")).json()["items"]
        return groups[0]["id"], body["task_ids"]

    async def test_list_detail_and_counts(self, client: AsyncClient, repo: Repository, stop_worker: None) -> None:
        gid, ids = await self._batch(client, 4)
        await _set(repo, ids[0], status=TaskStatus.DONE, finished_at=_utcnow())
        await _set(repo, ids[1], status=TaskStatus.FAILED, finished_at=_utcnow())
        await _set(repo, ids[2], status=TaskStatus.RUNNING)

        listing = (await client.get("task-groups")).json()
        assert listing["total"] == 1 and listing["worker_paused"] is False
        row = listing["items"][0]
        assert row["id"] == gid and row["kind"] == "batch_submit" and row["total"] == 4
        assert row["counts"] == {"queued": 1, "running": 1, "done": 1, "failed": 1}
        assert row["percent"] == 50 and row["status"] == "active"
        assert row["phases"]["scrape"] == row["counts"] and row["phases"]["organize"]["queued"] == 0
        assert row["organize_waiting"] is False

        detail = (await client.get(f"task-groups/{gid}")).json()
        assert detail["counts"] == row["counts"]
        assert (await client.get("task-groups/99999")).status_code == 404

    async def test_group_tasks_paging_and_filters(
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ) -> None:
        gid, ids = await self._batch(client, 5)
        await _set(repo, ids[0], status=TaskStatus.DONE, finished_at=_utcnow())
        page = (await client.get(f"task-groups/{gid}/tasks", params={"limit": 2})).json()
        assert page["total"] == 5 and len(page["items"]) == 2
        assert all(item["type"] == "scrape" for item in page["items"])
        done = (await client.get(f"task-groups/{gid}/tasks", params={"status": "done"})).json()
        assert [item["id"] for item in done["items"]] == [ids[0]]
        none = (await client.get(f"task-groups/{gid}/tasks", params={"phase": "organize"})).json()
        assert none["total"] == 0
        assert (await client.get("task-groups/99999/tasks")).status_code == 404

    async def test_overview_and_organize_waiting_when_worker_paused(
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ) -> None:
        gid, _ = await self._batch(client, 2)
        await repo.create_task(TaskType.ORGANIZE, {"library_id": 1}, group_id=gid)
        overview = (await client.get("task-groups/overview")).json()
        assert (overview["scrape"], overview["organize"], overview["actor"], overview["active_groups"]) == (2, 1, 0, 1)
        assert (await client.get(f"task-groups/{gid}")).json()["organize_waiting"] is False
        await client.post("tasks/worker/pause")
        paused = (await client.get(f"task-groups/{gid}")).json()
        assert paused["organize_waiting"] is True
        assert (await client.get("task-groups")).json()["worker_paused"] is True

    async def test_status_filter(self, client: AsyncClient, repo: Repository, stop_worker: None) -> None:
        gid, ids = await self._batch(client, 1)
        await _set(repo, ids[0], status=TaskStatus.DONE, finished_at=_utcnow())
        finished = (await client.get("task-groups", params={"status": "finished"})).json()
        assert [g["id"] for g in finished["items"]] == [gid]
        # 读列表时缓存状态已校正.
        assert (await client.get("task-groups", params={"status": "active"})).json()["total"] == 0

    async def test_clear_only_removes_fully_finished_groups(
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ) -> None:
        finished_gid, finished_ids = await self._batch(client, 2)
        for task_id in finished_ids:
            await _set(repo, task_id, status=TaskStatus.DONE, finished_at=_utcnow())
        mixed = (
            await client.post(
                "tasks/batch/submit", json={"submissions": [{"type": "scrape", "number": f"MIX-{i}"} for i in range(2)]}
            )
        ).json()
        await _set(repo, mixed["task_ids"][0], status=TaskStatus.DONE, finished_at=_utcnow())
        failing = (
            await client.post("tasks/batch/submit", json={"submissions": [{"type": "scrape", "number": "FAILING-1"}]})
        ).json()
        await _set(repo, failing["task_ids"][0], status=TaskStatus.FAILED, finished_at=_utcnow())

        res = (await client.post("task-groups/clear", json={})).json()
        assert res == {"cleared": 1, "skipped": 2, "deleted_tasks": 2}
        assert await repo.get_task_group(finished_gid) is None
        assert await repo.get_task(finished_ids[0]) is None
        assert await repo.get_task(mixed["task_ids"][0]) is not None
        assert await repo.get_task(failing["task_ids"][0]) is not None

        res = (await client.post("task-groups/clear", json={"include_failed": True})).json()
        assert res["cleared"] == 1 and res["skipped"] == 1

    async def test_clear_respects_the_group_selection(
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ) -> None:
        gid_a, ids_a = await self._batch(client, 1)
        await _set(repo, ids_a[0], status=TaskStatus.DONE, finished_at=_utcnow())
        task_b = (
            await client.post("tasks/batch/submit", json={"submissions": [{"type": "scrape", "number": "SEL-B"}]})
        ).json()["task_ids"][0]
        await _set(repo, task_b, status=TaskStatus.DONE, finished_at=_utcnow())
        res = (await client.post("task-groups/clear", json={"group_ids": [gid_a]})).json()
        assert res["cleared"] == 1 and await repo.get_task(task_b) is not None
