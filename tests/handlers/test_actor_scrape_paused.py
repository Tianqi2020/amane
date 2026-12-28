"""来源被失败暂停 (``browser_paused``) 时, 已认领的演员单站任务放回队列, 不算失败."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import update
from sqlmodel import col, select

from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorMetadata, XsListActorCrawler
from amane.db.models import Task, TaskStatus, TaskType
from amane.enums import SiteName
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.protocol import TaskHandler, TaskResult
from amane.net.errors import BROWSER_PAUSED_DETAIL, FailureReason, SourceError
from amane.net.http import RateLimiters
from amane.net.proxy_pool import ExitHealth, ExitRouter
from amane.scheduler.worker import AsyncWorker
from tests.handlers.test_actor_scrape import _actor_id, _FakeActorCrawler, _FakeFactory
from tests.scheduler.test_worker import recv, stop_worker

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


class _Failing:
    def __init__(self, detail: str) -> None:
        self.detail = detail

    async def fetch(self, name: str) -> ActorMetadata | None:
        raise SourceError(FailureReason.CLOUDFLARE_CHALLENGE, detail=self.detail)


async def _run_one(repo: Repository, tmp_path: Path, crawlers: dict, only_sites: list[str]) -> tuple[int, Task]:
    actor_id = await _actor_id(repo, "Alice")
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.MINNANO], image_sites=[SiteName.GFRIENDS], download_images=False
        )
    )
    handler = ActorScrapeHandler(repo, _FakeFactory(crawlers), AsyncMock(), hot, web_client=None)
    task = await repo.create_task(
        TaskType.ACTOR_SCRAPE, {"actor_id": actor_id, "only_sites": only_sites, "no_organize": True}, priority=-4
    )
    worker = AsyncWorker(
        repo=repo, handlers={TaskType.ACTOR_SCRAPE: handler}, concurrency=1, poll_interval=0.05, log_dir=tmp_path
    )
    worker.start()
    try:
        await recv(worker, 1)
    finally:
        await stop_worker(worker)
    stored = await repo.get_task(task.id or 0)
    assert stored is not None
    return actor_id, stored


async def test_paused_source_puts_the_task_back_without_failure(repo: Repository, tmp_path: Path) -> None:
    actor_id, task = await _run_one(repo, tmp_path, {"minnano": _Failing(BROWSER_PAUSED_DETAIL)}, ["minnano"])
    assert task.status is TaskStatus.QUEUED and task.priority == -4
    state = (task.result or {})["_transient"]
    assert state["count"] == 0 and state["not_before"] > time.time()
    assert not await repo.actor_site_retry_state()
    actor = await repo.get_actor(actor_id)
    assert actor is not None and "minnano" not in (actor.raw or {})
    assert await repo.claim_next_task() is None  # 暂停期间不认领

    async with repo._write_session() as session:  # 暂停结束
        await session.exec(
            update(Task).where(col(Task.id) == task.id).values(result={"_transient": {"count": 0, "not_before": 0}})
        )
        await session.commit()
    again = await repo.claim_next_task()
    assert again is not None and again.id == task.id


async def test_other_failures_still_count(repo: Repository, tmp_path: Path) -> None:
    actor_id, task = await _run_one(repo, tmp_path, {"minnano": _Failing("scripted")}, ["minnano"])
    assert task.status in (TaskStatus.DONE, TaskStatus.FAILED)
    assert (actor_id, "minnano") in await repo.actor_site_retry_state()


async def test_other_sites_finish_and_paused_site_is_queued_again(repo: Repository, tmp_path: Path) -> None:
    gfriends = _FakeActorCrawler({"Alice": ActorMetadata(name="Alice", image_urls=["https://img.example/a.jpg"])})
    crawlers = {"minnano": _Failing(BROWSER_PAUSED_DETAIL), "gfriends": gfriends}
    actor_id, task = await _run_one(repo, tmp_path, crawlers, ["minnano", "gfriends"])
    assert task.status is TaskStatus.DONE
    assert [v[0] for v in (await repo.actor_site_retry_state()).values()] == [0]  # 记着, 不算重试次数
    async with repo._session() as session:
        queued = (await session.exec(select(Task).where(col(Task.status) == TaskStatus.QUEUED))).all()
    [followup] = [t for t in queued if t.type == TaskType.ACTOR_SCRAPE]
    assert followup.payload["actor_id"] == actor_id and followup.payload["only_sites"] == ["minnano"]


async def test_held_sites_stay_queued_unless_there_is_other_work(repo: Repository) -> None:
    plain = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 1, "only_sites": ["xslist"]})
    merged = await repo.create_task(
        TaskType.ACTOR_SCRAPE, {"actor_id": 2, "only_sites": ["xslist"], "reparse_sites": ["minnano"]}
    )
    first = await repo.claim_next_task(skip_actor_sites=["xslist"])
    assert first is not None and first.id == merged.id
    assert await repo.claim_next_task(skip_actor_sites=["xslist"]) is None
    released = await repo.claim_next_task()
    assert released is not None and released.id == plain.id


async def test_site_wide_pause_puts_the_task_back(repo: Repository, tmp_path: Path) -> None:
    """几个 IP 接连被限而整站暂停: 引起暂停的请求 (429) 与之后的请求一样, 任务放回队列."""
    health = ExitHealth()
    health.pause_host("www.minnano-av.com", 600, ("minnano", "minnano_film"))
    router = ExitRouter({}, health, RateLimiters(default_rate=100))
    crawler = _Failing("HTTP 429")
    crawler.client = SimpleNamespace(web_client=SimpleNamespace(exit_router=router))  # type: ignore[attr-defined]
    actor_id, task = await _run_one(repo, tmp_path, {"minnano": crawler}, ["minnano"])
    assert task.status is TaskStatus.QUEUED
    assert (task.result or {})["_transient"]["not_before"] > time.time() + 500  # 按剩下的暂停时间
    assert not await repo.actor_site_retry_state()
    actor = await repo.get_actor(actor_id)
    assert actor is not None and "minnano" not in (actor.raw or {})


async def test_a_real_miss_during_a_site_wide_pause_is_still_recorded(repo: Repository, tmp_path: Path) -> None:
    health = ExitHealth()
    health.pause_host("www.minnano-av.com", 600, ("minnano", "minnano_film"))
    router = ExitRouter({}, health, RateLimiters(default_rate=100))

    class _Missing:
        client = SimpleNamespace(web_client=SimpleNamespace(exit_router=router))

        async def fetch(self, name: str) -> ActorMetadata | None:
            raise SourceError(FailureReason.NOT_FOUND, detail=name)

    _, task = await _run_one(repo, tmp_path, {"minnano": _Missing()}, ["minnano"])
    assert task.status is not TaskStatus.QUEUED


async def test_site_limit_leaves_the_rest_queued(repo: Repository) -> None:
    async def add(actor_id: int, sites: list[str], **extra: object) -> int:
        payload = {"actor_id": actor_id, "only_sites": sites, **extra}
        return (await repo.create_task(TaskType.ACTOR_SCRAPE, payload)).id or 0

    async def claim(skip_actor_sites: tuple[str, ...] = ()) -> int | None:
        task = await repo.claim_next_task(actor_site_limits={"xslist": 2}, skip_actor_sites=skip_actor_sites)
        return task.id if task is not None else None

    first, second, third = [await add(i, ["xslist"]) for i in range(3)]
    assert [await claim(), await claim()] == [first, second]
    assert await claim() is None  # 到上限: 留队
    multi = await add(3, ["xslist", "minnano"])
    merged = await add(4, ["xslist"], reparse_sites=["minnano"])
    assert [await claim(), await claim()] == [multi, merged]  # 点了多个站 / 还有别的事: 不挡
    other = await add(5, ["minnano"])
    assert await claim(skip_actor_sites=("minnano",)) is None  # 与暂停条件同时生效, 两个条件各挡各的
    stored = await repo.get_task(third)
    assert stored is not None and stored.status is TaskStatus.QUEUED
    await repo.complete_task(first, {})
    assert await claim() == third  # 名额空出来立刻认领下一个
    assert await claim() == other  # 别的站不受上限影响
    assert await claim() is None


async def test_worker_runs_few_xslist_only_tasks_at_once(repo: Repository) -> None:
    active = 0
    peak = 0

    class _Handler(TaskHandler):
        payload_type = dict

        def __init__(self) -> None: ...

        async def handle(self, payload: dict) -> TaskResult:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.05)
            active -= 1
            return TaskResult(success=True, result={})

    for i in range(5):
        await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": i, "only_sites": ["xslist"]})
    worker = AsyncWorker(repo=repo, handlers={TaskType.ACTOR_SCRAPE: _Handler()}, concurrency=5, poll_interval=0.02)
    worker.start()
    try:
        await recv(worker, 5)
    finally:
        await stop_worker(worker)
    assert peak == XsListActorCrawler.profile().max_running_actor_tasks == 2
