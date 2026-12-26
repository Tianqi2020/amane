"""只补某一站的刮削任务: 站点不可用时留队不出队; 补抓开跑前该站已有新的成功结果就跳过; 批量提交按「该站该号已 ok」判重."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update
from sqlmodel import col

from amane.api.support.site_dedupe import recent_ok_indexes
from amane.db.models import Task, TaskStatus, TaskType
from amane.db.repository import Repository
from amane.handlers import ScrapePayload
from amane.handlers.protocol import TaskHandler, TaskResult
from amane.net.site_session import SiteSession
from amane.scheduler.site_hold import SiteHolds, holds_from_result, session_unavailable
from amane.scheduler.worker import AsyncWorker
from tests.helpers import LOAD_TOLERANT_TIMEOUT
from tests.scheduler.test_worker import Tracker, recv, stop_worker

ASYNC = pytest.mark.asyncio(loop_scope="function")


def _scrape(number: str, *sites: str, fresh: bool = True) -> dict[str, object]:
    return ScrapePayload(
        number=number, only_sites=list(sites), fresh_sites=list(sites) if fresh else [], no_organize=True
    ).model_dump(mode="json")


async def _finish_ok(repo: Repository, number: str, site: str, *, at: datetime) -> None:
    """造一个已完成的刮削任务: 该站结果 ok, 完成时间为 ``at``."""
    task = await repo.create_task(TaskType.SCRAPE, {"number": number})
    async with repo._write_session() as session:
        await session.exec(
            update(Task)
            .where(col(Task.id) == task.id)
            .values(
                status=TaskStatus.DONE,
                result={"outcomes": [{"site": site, "outcome": "ok"}, {"site": "dmm", "outcome": "cache_hit"}]},
                finished_at=at,
            )
        )
        await session.commit()


@ASYNC
class TestClaimSkipsBlockedSites:
    async def test_single_site_tasks_stay_queued_while_the_site_is_blocked(self, repo: Repository) -> None:
        held = await repo.create_task(TaskType.SCRAPE, _scrape("AAA-001", "javlibrary"))
        other_site = await repo.create_task(TaskType.SCRAPE, _scrape("AAA-002", "javdb"))
        both = await repo.create_task(TaskType.SCRAPE, _scrape("AAA-003", "javlibrary", "javdb"))
        whole = await repo.create_task(TaskType.SCRAPE, {"number": "AAA-004"})
        blocked = ["javlibrary"]
        got = [(await repo.claim_next_task(skip_only_sites=blocked)) for _ in range(5)]
        claimed = [t.id for t in got if t is not None]
        assert claimed == [other_site.id, both.id, whole.id]  # 只限 javlibrary 的那条留在队里
        fresh = await repo.get_task(held.id or 0)
        assert fresh is not None and fresh.status is TaskStatus.QUEUED
        again = await repo.claim_next_task()  # 站点恢复后照常出队
        assert again is not None and again.id == held.id

    async def test_other_task_types_are_never_held(self, repo: Repository) -> None:
        task = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 1, "only_sites": ["javlibrary"]})
        claimed = await repo.claim_next_task(skip_only_sites=["javlibrary"])
        assert claimed is not None and claimed.id == task.id


@ASYNC
class TestWorkerHold:
    async def test_worker_leaves_blocked_site_tasks_and_runs_them_after_recovery(self, repo: Repository) -> None:
        tracker = Tracker()

        class _Ok(TaskHandler):
            payload_type = dict

            def __init__(self) -> None:
                pass

            async def handle(self, payload: dict):
                tracker.calls.append(payload)
                return TaskResult(success=True, result={})

        blocked = {"javlibrary"}
        worker = AsyncWorker(
            repo=repo,
            handlers={TaskType.SCRAPE: _Ok()},
            poll_interval=0.05,
            unavailable_sites=lambda: set(blocked),
        )
        parked = await repo.create_task(TaskType.SCRAPE, _scrape("BBB-001", "javlibrary"))
        await repo.create_task(TaskType.SCRAPE, {"number": "BBB-002"})
        worker.start()
        try:
            await recv(worker, 1)
            await asyncio.sleep(0.3)
            assert [c["number"] for c in tracker.calls] == ["BBB-002"]
            row = await repo.get_task(parked.id or 0)
            assert row is not None and row.status is TaskStatus.QUEUED
            blocked.clear()  # 站点恢复
            await recv(worker, 1)
            assert [c["number"] for c in tracker.calls] == ["BBB-002", "BBB-001"]
        finally:
            await stop_worker(worker)

    async def test_deferred_result_holds_the_site_for_a_while(self, repo: Repository) -> None:
        """一个任务结果里记着「浏览器通道暂停」(没发请求): 同站的其余单站任务暂缓出队, 不一个接一个撞同一堵墙."""

        class _Deferred(TaskHandler):
            payload_type = dict

            def __init__(self) -> None:
                self.calls: list[str] = []

            async def handle(self, payload: dict):
                self.calls.append(str(payload["number"]))
                return TaskResult(
                    success=True,
                    result={
                        "outcomes": [
                            {
                                "site": "javlibrary",
                                "outcome": "failed",
                                "reason": "cloudflare_challenge",
                                "detail": "browser_paused",
                            }
                        ]
                    },
                )

        handler = _Deferred()
        worker = AsyncWorker(repo=repo, handlers={TaskType.SCRAPE: handler}, poll_interval=0.05)
        for index in range(4):
            await repo.create_task(TaskType.SCRAPE, _scrape(f"CCC-00{index}", "javlibrary"))
        worker.start()
        try:
            await recv(worker, 1)
            await asyncio.sleep(0.4)
            async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):  # 已出队的做完再数, 免得数到认领了还没进处理器的
                while worker.occupied_count:
                    await asyncio.sleep(0.01)
            # 并发槽位里最多已有少数几条在第一条结果回来前就出了队; 其余的留在队里, 不会 4 条全撞一遍
            assert handler.calls[0] == "CCC-000" and len(handler.calls) < 4
            queued = await repo.count_tasks([TaskStatus.QUEUED], [TaskType.SCRAPE])
            assert queued == 4 - len(handler.calls) and queued >= 1
        finally:
            await stop_worker(worker)


class TestSitePrimitives:
    def test_session_unavailable_follows_the_gate_without_taking_the_probe(self) -> None:
        session = SiteSession("javlibrary")
        assert session_unavailable(session, 100.0) is False
        session.suspended_until = 200.0
        assert session_unavailable(session, 100.0) is True
        assert session_unavailable(session, 300.0) is False  # 停用到期: 放一个任务去做探测
        assert session.probing_since is None  # 只读判断不占探测位
        session.probing_since = 290.0
        assert session_unavailable(session, 300.0) is True  # 探测在途
        clean = SiteSession("javdb")
        clean.hourly_limit = 2
        clean.hits = [90.0, 95.0]
        assert session_unavailable(clean, 100.0) is True  # 预算用完

    def test_holds_from_result_only_for_requests_that_were_not_sent(self) -> None:
        result = {
            "outcomes": [
                {"site": "javlibrary", "outcome": "failed", "detail": "browser_paused"},
                {"site": "javdb", "outcome": "failed", "detail": "http 500"},
                {"site": "dmm", "outcome": "cache_hit"},
                {"site": "r18dev:jp", "outcome": "failed", "detail": "corner_cooldown: retry in 120s"},
            ]
        }
        assert set(holds_from_result(result)) == {"javlibrary", "r18dev"}
        assert holds_from_result(None) == {}

    def test_site_holds_expire(self) -> None:
        now = [0.0]
        holds = SiteHolds(clock=lambda: now[0])
        holds.hold({"javlibrary": 10.0})
        assert holds.active() == {"javlibrary"}
        now[0] = 11.0
        assert holds.active() == frozenset()


@ASYNC
class TestPreflightAndDedupe:
    async def test_scrape_ok_numbers_only_counts_real_fetches_after_the_cutoff(self, repo: Repository) -> None:
        now = datetime.now(UTC)
        await _finish_ok(repo, "ddd-001", "javlibrary", at=now - timedelta(hours=1))
        await _finish_ok(repo, "DDD-002", "javlibrary", at=now - timedelta(days=3))  # 太早
        await _finish_ok(repo, "DDD-003", "javdb", at=now - timedelta(hours=1))  # 别的站
        found = await repo.list_site_ok_numbers(
            "javlibrary", ["DDD-001", "DDD-002", "DDD-003", "DDD-004"], now - timedelta(hours=24)
        )
        assert found == {"DDD-001"}

    async def test_batch_dedupe_drops_numbers_already_ok_for_that_site(self, repo: Repository) -> None:
        now = datetime.now(UTC)
        await _finish_ok(repo, "EEE-001", "javlibrary", at=now - timedelta(hours=2))
        payloads = [
            ScrapePayload(number="EEE-001", only_sites=["javlibrary"], fresh_sites=["javlibrary"]),
            ScrapePayload(number="EEE-002", only_sites=["javlibrary"], fresh_sites=["javlibrary"]),
            ScrapePayload(number="EEE-001"),  # 整部重刮不受影响
            ScrapePayload(number="EEE-001", only_sites=["javdb"], fresh_sites=["javdb"]),  # 别的站没 ok 过
        ]
        assert await recent_ok_indexes(repo, payloads) == {0}

    async def test_preflight_skips_when_a_newer_result_exists(self, repo: Repository) -> None:
        from amane.handlers.scrape import ScrapeHandler

        handler = ScrapeHandler.__new__(ScrapeHandler)  # 只测开跑前检查, 不需要整条管线的依赖
        handler._store_repo = repo  # type: ignore[attr-defined]
        created = datetime.now(UTC) - timedelta(minutes=30)
        await _finish_ok(repo, "FFF-001", "javlibrary", at=datetime.now(UTC) - timedelta(minutes=5))
        payload = ScrapePayload(number="FFF-001", only_sites=["javlibrary"], fresh_sites=["javlibrary"])
        skipped = await handler.preflight(payload, created)
        assert skipped is not None and skipped.success
        assert skipped.as_dict() is not None and (skipped.as_dict() or {}).get("skipped") == "fresh_result_exists"
        # 结果比任务创建时间旧 / 整部刮削 / 挂着文件: 照常跑
        later = datetime.now(UTC)
        assert await handler.preflight(payload, later) is None
        assert await handler.preflight(ScrapePayload(number="FFF-001"), created) is None
        assert await handler.preflight(payload.model_copy(update={"media_file_id": 5}), created) is None
