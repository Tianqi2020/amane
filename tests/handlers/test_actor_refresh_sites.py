"""``ActorScrapePayload.refresh_sites``: 点名的站即使库里快照有效也先请求一次 (请求不到退回旧快照), 入队合并时不被吞掉; avbase 署名补齐按演员记完成."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from sqlmodel import col, select

from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorFetcher, ActorMetadata
from amane.crawlers.block import FailureReason
from amane.db.models import FacetKind, Task, TaskType
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.actor_site_backfill import avbase_credit_mark, queue_avbase_credit_backfill
from amane.handlers.models import ActorScrapePayload
from amane.net.errors import SourceError

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

_OLD = {"name": "甲", "aliases": ["乙"]}


class _Crawler:
    def __init__(self, meta: ActorMetadata | None = None, *, fail: bool = False) -> None:
        self._meta = meta
        self._fail = fail
        self.calls: list[str] = []

    async def fetch(self, name: str) -> ActorMetadata | None:
        self.calls.append(name)
        if self._fail:
            raise SourceError(FailureReason.NETWORK, detail="scripted")
        return self._meta


class _Factory:
    def __init__(self, crawlers: dict[str, ActorFetcher]) -> None:
        self._crawlers = crawlers

    async def get_actor_crawlers(self, names: Iterable[str]) -> dict[str, ActorFetcher]:
        return {n: self._crawlers[n] for n in names if n in self._crawlers}


def _hot() -> HotSettings:
    return HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.AVBASE], image_sites=[], download_images=False, cache_max_age_days=0
        )
    )


async def _actor(repo: Repository, name: str = "甲") -> int:
    await repo.upsert_metadata(number=f"RS-{name}", actors=[name])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = next(a.id for a in actors if a.name == name)
    assert actor_id is not None
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.gender = ActorGender.FEMALE
    actor.raw = {"avbase": dict(_OLD)}
    await repo.save_actor(actor)
    return actor_id


async def _run(repo: Repository, crawler: _Crawler, payload: ActorScrapePayload) -> None:
    handler = ActorScrapeHandler(repo, _Factory({"avbase": crawler}), AsyncMock(), _hot(), web_client=None)
    assert (await handler.handle(payload)).success


async def test_refresh_site_requests_even_when_the_snapshot_is_valid(repo: Repository) -> None:
    actor_id = await _actor(repo)
    fresh = ActorMetadata(name="甲", aliases=["乙"], current_name="乙", current_name_basis="依据")
    crawler = _Crawler(fresh)
    await _run(repo, crawler, ActorScrapePayload(actor_id=actor_id, only_sites=["avbase"], refresh_sites=["avbase"]))
    assert crawler.calls  # 缓存有效也请求了
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.raw["avbase"]["current_name_basis"] == "依据"
    assert avbase_credit_mark(actor_id) in await repo.list_backfilled_sites()  # 补齐了才记


async def test_without_refresh_sites_a_valid_snapshot_is_reused(repo: Repository) -> None:
    actor_id = await _actor(repo)
    crawler = _Crawler(ActorMetadata(name="甲", current_name_basis="依据"))
    await _run(repo, crawler, ActorScrapePayload(actor_id=actor_id, only_sites=["avbase"]))
    assert crawler.calls == []


async def test_refresh_failure_falls_back_to_the_old_snapshot_and_is_not_marked(repo: Repository) -> None:
    actor_id = await _actor(repo)
    crawler = _Crawler(fail=True)
    await _run(repo, crawler, ActorScrapePayload(actor_id=actor_id, only_sites=["avbase"], refresh_sites=["avbase"]))
    assert crawler.calls
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.raw["avbase"]["name"] == "甲"  # 旧快照没丢
    assert "current_name_basis" not in saved.raw["avbase"]
    assert avbase_credit_mark(actor_id) not in await repo.list_backfilled_sites()  # 失败的下次启动还会再排


async def _queued(repo: Repository) -> list[Task]:
    async with repo._session() as session:
        return list((await session.exec(select(Task).where(col(Task.type) == TaskType.ACTOR_SCRAPE))).all())


async def test_refresh_sites_survive_merging_with_a_queued_named_site_task(repo: Repository) -> None:
    actor_id = await _actor(repo)
    await repo.create_tasks(
        TaskType.ACTOR_SCRAPE, [ActorScrapePayload(actor_id=actor_id, only_sites=["av_league"], no_organize=True)]
    )
    await repo.create_tasks(
        TaskType.ACTOR_SCRAPE,
        [ActorScrapePayload(actor_id=actor_id, only_sites=["avbase"], refresh_sites=["avbase"], no_organize=True)],
    )
    [task] = await _queued(repo)
    assert set(task.payload["only_sites"]) == {"av_league", "avbase"}
    assert task.payload["refresh_sites"] == ["avbase"]


async def test_refresh_sites_are_added_to_a_queued_full_scrape(repo: Repository) -> None:
    actor_id = await _actor(repo)
    await repo.create_tasks(TaskType.ACTOR_SCRAPE, [ActorScrapePayload(actor_id=actor_id)])
    await repo.create_tasks(
        TaskType.ACTOR_SCRAPE,
        [ActorScrapePayload(actor_id=actor_id, only_sites=["avbase"], refresh_sites=["avbase"], no_organize=True)],
    )
    [task] = await _queued(repo)
    assert not task.payload.get("only_sites")  # 完整刮削不降级
    assert task.payload["refresh_sites"] == ["avbase"]


async def test_refresh_sites_survive_a_monthly_check_being_replaced(repo: Repository) -> None:
    actor_id = await _actor(repo)
    await repo.create_tasks(TaskType.ACTOR_SCRAPE, [ActorScrapePayload(actor_id=actor_id, only_changed=True)])
    await repo.create_tasks(
        TaskType.ACTOR_SCRAPE,
        [ActorScrapePayload(actor_id=actor_id, only_sites=["avbase"], refresh_sites=["avbase"], no_organize=True)],
    )
    [task] = await _queued(repo)
    assert task.payload["refresh_sites"] == ["avbase"]
    assert "avbase" in (task.payload.get("only_sites") or ["avbase"])


async def test_credit_backfill_queues_refresh_and_skips_done_and_single_name_actors(repo: Repository) -> None:
    changed = await _actor(repo, "甲")  # 有别名
    hot = _hot()
    await _single(repo, "丙")  # 只有一个名義, 展示名就是主名: 补了也不会改名
    ids = await queue_avbase_credit_backfill(repo, hot)
    assert ids == 1
    [task] = await _queued(repo)
    assert task.payload["actor_id"] == changed
    assert task.payload["only_sites"] == ["avbase"] and task.payload["refresh_sites"] == ["avbase"]
    assert not await repo.list_backfilled_sites()  # 排队不记
    # 补齐前每次启动都会再排 (合并为同一条); 补齐后才不再排
    assert await queue_avbase_credit_backfill(repo, hot) == 1
    await repo.record_site_backfill(avbase_credit_mark(changed), origin="backfill", actors=1, now=datetime.now(UTC))
    assert await queue_avbase_credit_backfill(repo, hot) == 0


async def _single(repo: Repository, name: str) -> int:
    await repo.upsert_metadata(number=f"RS-{name}", actors=[name])
    [actor] = await repo.get_actors_by_names([name])
    actor.raw = {"avbase": {"name": name}}
    saved = await repo.save_actor(actor)
    assert saved is not None and saved.id is not None
    return saved.id
