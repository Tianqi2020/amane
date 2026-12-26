"""(fork) 演员刮削沿用期限内的「没有」; 每站取到就写第一层, 被打断的任务按任务号接着做."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlmodel import col, update

from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorFetcher, ActorMetadata
from amane.db.models import Actor, FacetKind, TaskType
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload, CacheKind
from amane.sources import SOURCES_DB_NAME, SourcesStore
from amane.sources import runtime as sources_runtime

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from amane.db.repository import Repository

_NAME = "虚构花子"


class _Crawler:
    def __init__(self, hit: ActorMetadata | None = None, *, gate: asyncio.Event | None = None) -> None:
        self.hit = hit
        self.gate = gate
        self.calls = 0

    async def fetch(self, name: str) -> ActorMetadata | None:
        self.calls += 1
        if self.gate is not None:
            await self.gate.wait()
        return self.hit.model_copy(deep=True) if self.hit is not None else None


class _Factory:
    def __init__(self, crawlers: dict[str, _Crawler]) -> None:
        self._crawlers = crawlers

    async def get_actor_crawlers(self, names: Iterable[str]) -> dict[str, ActorFetcher]:
        return {n: self._crawlers[n] for n in names if n in self._crawlers}


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncIterator[SourcesStore]:
    found = SourcesStore(tmp_path / SOURCES_DB_NAME)
    previous = sources_runtime.get_store()
    sources_runtime.set_store(found)
    yield found
    sources_runtime.set_store(previous)
    await found.close()


def _handler(repo: Repository, minnano: _Crawler, gfriends: _Crawler) -> ActorScrapeHandler:
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.MINNANO], image_sites=[SiteName.GFRIENDS], download_images=False
        )
    )
    factory = _Factory({"minnano": minnano, "gfriends": gfriends})
    return ActorScrapeHandler(repo, factory, AsyncMock(), hot, web_client=None)


def _avatar() -> ActorMetadata:
    return ActorMetadata(name=_NAME, image_urls=["https://img.example/a.jpg"])


async def _actor(repo: Repository) -> int:
    await repo.upsert_metadata(number="KM-001", actors=[_NAME])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = next(a.id for a in actors if a.name == _NAME)
    assert actor_id is not None
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.gender = ActorGender.FEMALE
    await repo.save_actor(actor)
    return actor_id


async def _rows(store: SourcesStore, table: str) -> list[str]:
    conn = await store.connection()
    async with conn.execute(f"SELECT site_key FROM {table} ORDER BY id") as cur:
        return [str(row[0]) for row in await cur.fetchall()]


@pytest.mark.asyncio
async def test_second_scrape_skips_sites_that_said_no(repo: Repository, store: SourcesStore) -> None:
    actor_id = await _actor(repo)
    minnano, gfriends = _Crawler(), _Crawler(_avatar())
    handler = _handler(repo, minnano, gfriends)
    assert (await handler.handle(ActorScrapePayload(actor_id=actor_id))).success
    first = minnano.calls

    again = await handler.handle(ActorScrapePayload(actor_id=actor_id))

    assert again.success and again.result is not None
    assert first == 1 and minnano.calls == 1
    assert await _rows(store, "fetch_attempts") == ["minnano"]  # 沿用的不记新行: 期限从真问那次算


@pytest.mark.parametrize("case", ["alias", "recheck", "refresh", "only_changed", "no_cache"])
@pytest.mark.asyncio
async def test_asked_again_when(repo: Repository, store: SourcesStore, case: str) -> None:
    actor_id = await _actor(repo)
    minnano, gfriends = _Crawler(), _Crawler(_avatar())
    handler = _handler(repo, minnano, gfriends)
    assert (await handler.handle(ActorScrapePayload(actor_id=actor_id))).success
    assert minnano.calls == 1
    if case == "alias":
        actor = await repo.get_actor(actor_id)
        assert actor is not None
        await repo.save_actor(actor, aliases=["虚构别名"])
    payload = ActorScrapePayload(
        actor_id=actor_id,
        use_cache=set() if case == "no_cache" else {CacheKind.metadata},
        recheck_misses=case == "recheck",
        refresh_sites=["minnano"] if case == "refresh" else [],
        only_changed=case == "only_changed",
    )

    assert (await handler.handle(payload)).success

    assert minnano.calls > 1


async def _interrupt(handler: ActorScrapeHandler, store: SourcesStore, actor_id: int) -> None:
    """跑到 minnano 已写进第一层、gfriends 还卡着时取消 (等于重启打断)."""
    running = asyncio.create_task(handler.handle(ActorScrapePayload(actor_id=actor_id)))
    async with asyncio.timeout(10):
        # 同一连接看得到未提交的行: 写锁放开了才算落盘
        while not (await _rows(store, "snapshots")) or store.write_lock.locked():
            await asyncio.sleep(0.01)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running


@pytest.mark.asyncio
async def test_answers_are_saved_as_each_site_finishes(repo: Repository, store: SourcesStore) -> None:
    actor_id = await _actor(repo)
    minnano = _Crawler(ActorMetadata(name=_NAME, birthday="1990-01-02"))
    await _interrupt(_handler(repo, minnano, _Crawler(gate=asyncio.Event())), store, actor_id)

    assert await _rows(store, "snapshots") == ["minnano"]


@pytest.mark.parametrize("same_task", [True, False])
@pytest.mark.asyncio
async def test_interrupted_task_reuses_its_own_answers(
    repo: Repository, store: SourcesStore, monkeypatch: pytest.MonkeyPatch, same_task: bool
) -> None:
    actor_id = await _actor(repo)
    first = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": actor_id})
    monkeypatch.setattr("amane.handlers.actor_scrape.get_task_id", lambda: first.id)
    minnano = _Crawler(ActorMetadata(name=_NAME, birthday="1990-01-02"))
    gfriends = _Crawler(_avatar(), gate=asyncio.Event())
    handler = _handler(repo, minnano, gfriends)
    await _interrupt(handler, store, actor_id)
    gfriends.gate = None
    if not same_task:  # 换了任务号: 照常按缓存规则 (库里还没有快照, 重新请求)
        second = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": actor_id + 1})
        monkeypatch.setattr("amane.handlers.actor_scrape.get_task_id", lambda: second.id)

    result = await handler.handle(ActorScrapePayload(actor_id=actor_id))

    assert result.success
    assert minnano.calls == (1 if same_task else 2)
    actor = await repo.get_actor(actor_id)
    assert actor is not None and set(actor.raw) == {"minnano", "gfriends"}
    if same_task:
        assert await _rows(store, "snapshots") == ["minnano", "gfriends"]
        conn = await store.connection()
        async with conn.execute("SELECT count(*) FROM snapshot_seen") as cur:
            row = await cur.fetchone()
        assert row is not None and int(row[0]) == 0  # 沿用的不重复写第一层
        assert await _rows(store, "fetch_attempts") == []


@pytest.mark.parametrize("same_task", [True, False])
@pytest.mark.asyncio
async def test_new_page_of_interrupted_task_beats_the_expired_snapshot(
    repo: Repository, store: SourcesStore, monkeypatch: pytest.MonkeyPatch, same_task: bool
) -> None:
    """库里快照已过期, 新页写进第一层后任务被打断: 同一任务直接用新页, 别的任务照过期重新请求."""
    actor_id = await _actor(repo)
    old = datetime.now(UTC) - timedelta(days=40)
    stale = {"minnano": {"name": _NAME, "birthday": "1980-01-01", "fetched_at": old.isoformat()}}
    async with repo._write_session() as session:
        await session.exec(update(Actor).where(col(Actor.id) == actor_id).values(raw=stale, last_scraped_at=old))
        await session.commit()
    first = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": actor_id})
    monkeypatch.setattr("amane.handlers.actor_scrape.get_task_id", lambda: first.id)
    minnano = _Crawler(ActorMetadata(name=_NAME, birthday="1990-01-02"))
    gfriends = _Crawler(_avatar(), gate=asyncio.Event())
    handler = _handler(repo, minnano, gfriends)
    await _interrupt(handler, store, actor_id)
    assert minnano.calls == 1
    gfriends.gate = None
    if not same_task:
        second = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": actor_id + 1})
        monkeypatch.setattr("amane.handlers.actor_scrape.get_task_id", lambda: second.id)

    assert (await handler.handle(ActorScrapePayload(actor_id=actor_id))).success

    assert minnano.calls == (1 if same_task else 2)
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.raw is not None
    assert actor.raw["minnano"]["birthday"] == "1990-01-02"


@pytest.mark.asyncio
async def test_manual_rescrape_merged_into_interrupted_task_asks_again(
    repo: Repository, store: SourcesStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    actor_id = await _actor(repo)
    first = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": actor_id})
    monkeypatch.setattr("amane.handlers.actor_scrape.get_task_id", lambda: first.id)
    minnano = _Crawler(ActorMetadata(name=_NAME, birthday="1990-01-02"))
    gfriends = _Crawler(_avatar(), gate=asyncio.Event())
    handler = _handler(repo, minnano, gfriends)
    await _interrupt(handler, store, actor_id)
    gfriends.gate = None
    await asyncio.sleep(1.1)  # 时刻只记到秒
    [merged] = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": actor_id, "recheck_misses": True}])
    assert merged.id == first.id
    stored = await repo.get_task(merged.id or 0)
    assert stored is not None

    assert (await handler.handle(ActorScrapePayload.model_validate(stored.payload))).success

    assert minnano.calls == 2
