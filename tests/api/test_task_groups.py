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
        body = (await client.post("tasks/retranslate", json={"confirm_all": True})).json()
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
        # (fork) 克隆放回原任务所在的请求组, 不再另建 RETRY 组
        assert (await _group_of(repo, body["task_ids"][0])).id == (await _group_of(repo, task.id or 0)).id

    async def test_resume_restart_builds_a_group(self, repo: Repository, stop_worker: None) -> None:
        # 不停 worker 时, 重新提交的 scrape 会被后台 worker 抢先领走 (Windows CI 偶发 0 == 1)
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
        # 应用自带的后台 cron 循环也可能在此期间先触发一次 (时序, CI 上出现过 3 个), 故不数个数, 只要每次运行各自成组.
        assert len(tasks) >= 2
        groups = [await _group_of(repo, t.id or 0) for t in tasks]
        assert len({g.id for g in groups}) == len(groups)
        assert all(g.kind is TaskGroupKind.SCHEDULE and g.params["schedule_id"] == schedule.id for g in groups)


class TestSubmitGroups:
    async def test_post_tasks_builds_a_submit_group_per_request(
        self, client: AsyncClient, seed_library: Repository, stop_worker: None
    ) -> None:
        repo = seed_library
        first = (await client.post("tasks", json={"type": "cleanup"})).json()["id"]
        second = (await client.post("tasks", json={"type": "cleanup"})).json()["id"]
        a, b = await _group_of(repo, first), await _group_of(repo, second)
        assert a.id != b.id
        assert a.kind is TaskGroupKind.SUBMIT and a.params["task_type"] == "cleanup"

    async def test_library_level_submissions_carry_the_library_name(
        self, client: AsyncClient, seed_library: Repository, stop_worker: None
    ) -> None:
        resp = await client.post("tasks", json={"type": "organize", "library_id": 1})
        assert resp.status_code == 202, resp.text
        group = await _group_of(seed_library, resp.json()["id"])
        assert group.kind is TaskGroupKind.SUBMIT and group.title == "default"
        assert group.params == {"task_type": "organize", "library_id": 1}

    async def test_single_actor_scrape_stays_loose(
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ) -> None:
        await repo.upsert_metadata(number="ACT-1", actors=["Hanako"])
        actors = (await client.get("facets/actor")).json()["items"]
        actor_id = next(a["id"] for a in actors if a["name"] == "Hanako")
        resp = await client.post("tasks", json={"type": "actor_scrape", "actor_id": actor_id})
        assert (await _group_of(repo, resp.json()["id"])).kind is TaskGroupKind.LOOSE


class TestFeedAndReviewRetryGroups:
    async def test_each_feed_check_builds_a_schedule_group(self, repo: Repository) -> None:
        from tests.scheduler.test_feeds import RSS_TWO_ITEMS, FakeResp, FakeWeb, _service

        feed = await repo.create_feed(name="rss", url="https://example.com/rss.xml")
        assert feed.id is not None
        await _service(repo, FakeWeb(FakeResp(200, RSS_TWO_ITEMS))).poll_one(feed.id)
        tasks = await repo.list_tasks(task_types=[TaskType.SCRAPE])
        assert len(tasks) == 1
        group = await _group_of(repo, tasks[0].id or 0)
        assert group.kind is TaskGroupKind.SCHEDULE and group.title == "rss" and group.params["feed_id"] == feed.id


class TestReviewWaiting:
    async def test_pending_reviews_are_counted_per_group_and_release_returns_to_the_group(
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ) -> None:
        from amane.db.models import IdentityVerdict
        from amane.db.task_group_context import current_group_id

        library = await repo.create_library(name="lib", path="/lib", auto_organize=True)
        meta = await repo.upsert_metadata("AIAV-001", title="x")
        assert library.id is not None and meta.id is not None
        media = await repo.create_media_file(
            library.id, path="/lib/AIAV-001.mp4", metadata_id=meta.id, number="AIAV-001"
        )
        assert media.id is not None
        group = await repo.create_task_group(TaskGroupKind.SCAN, "lib")
        token = current_group_id.set(group.id)  # 整理任务在 worker 里运行时的上下文
        try:
            review = await repo.hold_identity(
                media.id,
                meta.id,
                verdict=IdentityVerdict.NO,
                confidence=0.8,
                reason="r",
                file_duration=1.0,
                difference_reasons=[],
                differences=[],
            )
        finally:
            current_group_id.reset(token)
        assert review.group_id == group.id
        await repo.create_task(TaskType.ORGANIZE, {"library_id": library.id}, group_id=group.id)

        assert (await client.get(f"task-groups/{group.id}")).json()["awaiting_review"] == 1
        listed = (await client.get("task-groups")).json()["items"]
        assert next(g for g in listed if g["id"] == group.id)["awaiting_review"] == 1

        resp = await client.post(f"identity-reviews/{review.id}/resolve", json={"action": "same"})
        assert resp.status_code == 200, resp.text
        released = await _group_of(repo, resp.json()["organize_task_ids"][0])
        assert released.id == group.id  # 放行后建的整理回到原组
        assert (await client.get(f"task-groups/{group.id}")).json()["awaiting_review"] == 0

    async def test_release_falls_back_when_the_group_is_gone(self, repo: Repository) -> None:
        task = await repo.create_task(TaskType.ORGANIZE, {"library_id": 1}, group_id=987654)
        assert (await _group_of(repo, task.id or 0)).kind is TaskGroupKind.LOOSE


class TestClearReasonsAndCancel:
    async def test_clear_reports_why_tasks_were_kept(
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ) -> None:
        group = await repo.create_task_group(TaskGroupKind.SCAN, "p")
        gid = group.id or 0
        parent = await repo.create_task(TaskType.REFRESH, {"library_id": 1}, group_id=gid)
        await repo.claim_next_task()
        [child] = await repo.complete_task_with_followups(
            parent.id or 0, None, [("k", TaskType.SCRAPE, {"number": "K-1"}, 0)]
        )
        queued = await repo.create_task(TaskType.CLEANUP, {}, group_id=gid)
        res = (await client.post("task-groups/clear", json={"group_ids": [gid]})).json()
        # 父任务已完成, 但后续还在排队: 因后续未完成留下; 另一个排队任务因状态不符留下.
        assert (res["deleted_tasks"], res["cleared"], res["skipped"]) == (0, 0, 1)
        assert res["skipped_pending_descendants"] == 1 and res["skipped_status"] == 2
        assert res["groups"][0]["group_id"] == gid
        await _set(repo, child.id or 0, status=TaskStatus.FAILED, error="boom", finished_at=_utcnow())
        await _set(repo, queued.id or 0, status=TaskStatus.DONE, finished_at=_utcnow())
        res = (await client.post("task-groups/clear", json={"group_ids": [gid]})).json()
        assert res["deleted_tasks"] == 1 and res["skipped_failed_descendants"] == 1 and res["skipped_status"] == 1

    async def test_done_descendants_in_another_group_are_not_counted_as_failed(
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ) -> None:
        mine = await repo.create_task_group(TaskGroupKind.SCAN, "mine")
        other = await repo.create_task_group(TaskGroupKind.SCAN, "other")
        parent = await repo.create_task(TaskType.REFRESH, {"library_id": 1}, group_id=mine.id)
        await repo.claim_next_task()
        [child] = await repo.complete_task_with_followups(
            parent.id or 0, None, [("k", TaskType.SCRAPE, {"number": "G-1"}, 0)]
        )
        await _set(repo, child.id or 0, status=TaskStatus.DONE, finished_at=_utcnow(), group_id=other.id)
        res = (await client.post("task-groups/clear", json={"group_ids": [mine.id]})).json()
        # 留下的父任务只因后续在组外而保留, 请求已结束: 归档而不是算「仍有任务留下」.
        assert res["deleted_tasks"] == 0 and res["skipped"] == 0 and res["archived"] == 1
        assert res["skipped_failed_descendants"] == 0 and res["skipped_pending_descendants"] == 0
        assert res["skipped_other_group_descendants"] == 1
        assert res["groups"][0]["skipped_other_group_descendants"] == 1

    async def test_clearing_a_loose_day_group_counts_and_removes_it(
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ) -> None:
        task = await repo.create_task(TaskType.CLEANUP, {})
        await _set(repo, task.id or 0, status=TaskStatus.DONE, finished_at=_utcnow())
        res = (await client.post("task-groups/clear", json={"group_ids": [task.group_id]})).json()
        assert (res["deleted_tasks"], res["cleared"]) == (1, 1)
        assert res["groups"][0]["removed"] is True
        assert await repo.get_task_group(task.group_id or 0) is None

    @pytest.mark.usefixtures("retain_nothing")
    async def test_batch_delete_only_prunes_groups_it_touched(
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ) -> None:
        fresh = await repo.create_task_group(TaskGroupKind.SUBMIT, "just created")  # 任务还没入队的新组
        gid, ids = await TestGroupApi._batch(TestGroupApi(), client, 1)  # type: ignore[arg-type]
        await _set(repo, ids[0], status=TaskStatus.DONE, finished_at=_utcnow())
        res = (await client.post("tasks/batch", json={"action": "delete", "task_ids": ids})).json()
        assert res["affected"] == 1
        assert await repo.get_task_group(gid) is None
        assert await repo.get_task_group(fresh.id or 0) is not None

    @pytest.mark.usefixtures("retain_nothing")
    async def test_cancelled_tasks_are_counted_apart_and_cancel_marks_the_group(
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ) -> None:
        marked: list[list[int]] = []
        repo.set_group_notifier(marked.append)
        gid, ids = await TestGroupApi._batch(TestGroupApi(), client, 2)  # type: ignore[arg-type]
        assert marked and gid in marked[-1]  # 入队路径通知
        marked.clear()
        resp = await client.post("tasks/batch", json={"action": "cancel", "task_ids": [ids[0]]})
        assert resp.status_code == 200
        assert marked == [[gid]]  # 取消排队路径通知
        row = (await client.get(f"task-groups/{gid}")).json()
        assert row["counts"]["cancelled"] == 1 and row["counts"]["failed"] == 0
        # 已取消的算已结束, 清除时一并清掉.
        await _set(repo, ids[1], status=TaskStatus.DONE, finished_at=_utcnow())
        res = (await client.post("task-groups/clear", json={"group_ids": [gid]})).json()
        assert res["cleared"] == 1 and res["deleted_tasks"] == 2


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
        assert row["counts"] == {"queued": 1, "running": 1, "done": 1, "failed": 1, "cancelled": 0, "retried": 0}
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

    async def test_active_types_and_cancel_one_type_of_a_group(  # (fork)
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ) -> None:
        gid, ids = await self._batch(client, 3)
        _, other_ids = await self._batch(client, 1)
        await _set(repo, ids[0], status=TaskStatus.RUNNING)
        await _set(repo, ids[1], status=TaskStatus.DONE, finished_at=_utcnow())
        organize = await repo.create_task(TaskType.ORGANIZE, {"library_id": 1}, group_id=gid)
        await repo.create_task(TaskType.ORGANIZE, {"library_id": 1}, group_id=gid)
        detail = (await client.get(f"task-groups/{gid}")).json()
        assert detail["active_types"] == [
            {"type": "organize", "queued": 2, "running": 0},
            {"type": "scrape", "queued": 1, "running": 1},
        ]
        listed = next(g for g in (await client.get("task-groups")).json()["items"] if g["id"] == gid)
        assert listed["active_types"] == detail["active_types"]

        resp = await client.post("tasks/batch", json={"action": "cancel", "group_id": gid, "type": ["organize"]})
        assert resp.status_code == 200 and resp.json()["affected"] == 2
        after = (await client.get(f"task-groups/{gid}")).json()
        assert after["active_types"] == [{"type": "scrape", "queued": 1, "running": 1}]
        assert after["counts"]["cancelled"] == 2
        cancelled = await repo.get_task(organize.id or 0)
        assert cancelled is not None and cancelled.status == TaskStatus.FAILED
        untouched = await repo.get_task(other_ids[0])  # 别的请求不动
        assert untouched is not None and untouched.status == TaskStatus.QUEUED

        rest = await client.post("tasks/batch", json={"action": "cancel", "group_id": gid})
        assert rest.json()["affected"] == 2
        final = (await client.get(f"task-groups/{gid}")).json()
        assert final["active_types"] == [] and final["status"] == "finished"

    @pytest.mark.parametrize(
        ("body", "detail"),
        [
            ({"action": "cancel", "task_ids": [1], "group_id": 1}, "指定了任务就不能再指定任务组"),
            ({"action": "delete", "task_ids": [1], "include_descendants": True}, "include_descendants"),
            ({"action": "cancel", "status": ["queued"], "include_descendants": True}, "include_descendants"),
            ({"action": "cancel", "include_descendants": True}, "include_descendants"),
            ({"action": "cancel", "group_id": "abc"}, "group_id"),
        ],
    )
    async def test_cancel_scope_rejects_bad_combinations(  # (fork)
        self, client: AsyncClient, stop_worker: None, body: dict[str, object], detail: str
    ) -> None:
        resp = await client.post("tasks/batch", json=body)
        assert resp.status_code == 422
        assert detail in resp.text

    async def test_unknown_group_cancels_nothing(  # (fork)
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ) -> None:
        _, ids = await self._batch(client, 1)
        resp = await client.post("tasks/batch", json={"action": "cancel", "group_id": 99999})
        assert resp.status_code == 200 and resp.json()["affected"] == 0
        task = await repo.get_task(ids[0])
        assert task is not None and task.status == TaskStatus.QUEUED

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

    async def test_organize_waiting_when_the_organize_gate_holds_it(
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ) -> None:
        gid, _ = await self._batch(client, 1)
        await repo.create_task(TaskType.ORGANIZE, {"library_id": 1}, group_id=gid)
        assert (await client.get(f"task-groups/{gid}")).json()["organize_waiting"] is False
        assert (await client.post("tasks/worker/hold", json={"types": ["organize"]})).status_code == 200
        assert (await client.get(f"task-groups/{gid}")).json()["organize_waiting"] is True
        assert (await client.get("task-groups")).json()["items"][0]["organize_waiting"] is True

    async def test_status_filter(self, client: AsyncClient, repo: Repository, stop_worker: None) -> None:
        gid, ids = await self._batch(client, 1)
        await _set(repo, ids[0], status=TaskStatus.DONE, finished_at=_utcnow())
        finished = (await client.get("task-groups", params={"status": "finished"})).json()
        assert [g["id"] for g in finished["items"]] == [gid]
        # 读列表时缓存状态已校正.
        assert (await client.get("task-groups", params={"status": "active"})).json()["total"] == 0

    @pytest.mark.usefixtures("retain_nothing")
    async def test_clear_only_removes_fully_finished_groups(
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ) -> None:
        """Q512: 不带分组 id 回 422, 取清单之后新出现的请求不被清."""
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

        assert (await client.post("task-groups/clear", json={})).status_code == 422
        listed = (await client.get("task-groups/clear/scope")).json()["group_ids"]
        res = (await client.post("task-groups/clear", json={"group_ids": listed})).json()
        # 按任务清: 完成的清掉 (3 个), 失败 / 排队的留下, 清空的组 (1 个) 连组行一起删.
        assert (res["cleared"], res["skipped"], res["deleted_tasks"]) == (1, 2, 3)
        assert res["skipped_status"] == 2  # 混合组里排队的 1 个 + 失败组里失败的 1 个
        assert await repo.get_task_group(finished_gid) is None
        assert await repo.get_task(finished_ids[0]) is None
        assert await repo.get_task(mixed["task_ids"][0]) is None
        assert await repo.get_task(mixed["task_ids"][1]) is not None
        assert await repo.get_task(failing["task_ids"][0]) is not None

        listed = (await client.get("task-groups/clear/scope")).json()["group_ids"]
        later_gid, later_ids = await self._batch(client, 1)  # (fork) 取清单之后新出现的请求
        await _set(repo, later_ids[0], status=TaskStatus.DONE, finished_at=_utcnow())
        body = {"group_ids": listed, "include_failed": True}
        res = (await client.post("task-groups/clear", json=body)).json()
        assert await repo.get_task_group(later_gid) is not None
        assert res["cleared"] == 1 and res["skipped"] == 1 and res["deleted_tasks"] == 1

    @pytest.mark.usefixtures("retain_nothing")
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


async def test_group_tasks_can_be_narrowed_to_warnings(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    resp = await client.post(
        "tasks/batch/submit", json={"submissions": [{"type": "scrape", "number": f"WRN-{i}"} for i in range(2)]}
    )
    bad, fine = resp.json()["task_ids"]
    await _set(repo, bad, status=TaskStatus.DONE, result={"_warnings": [{"step": "s", "reason": "r"}]})
    await _set(repo, fine, status=TaskStatus.DONE, result={})
    group_id = (await _group_of(repo, bad)).id
    only = await client.get(f"task-groups/{group_id}/tasks", params={"has_warnings": True})
    assert [item["id"] for item in only.json()["items"]] == [bad]
    assert only.json()["total"] == 1
    everything = await client.get(f"task-groups/{group_id}/tasks")
    assert everything.json()["total"] == 2
