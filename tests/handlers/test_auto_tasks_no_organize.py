"""自动排出的任务都带 ``no_organize``: 整理只由用户本人发起."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from amane.config import HotSettings
from amane.db.models import Actor, TaskType
from amane.db.repo_types import WriteMode
from amane.handlers.actor_enqueue import sweep_unscraped_actors
from amane.handlers.actor_refresh import ActorRefreshPayload, queue_actor_refresh
from amane.handlers.rescrape import RescrapeHandler
from amane.handlers.scrape import ScrapeHandler

if TYPE_CHECKING:
    from amane.db.repository import Repository


def _hot(repo: Repository) -> HotSettings:
    hot = HotSettings()
    hot.actor_scraping.auto_scrape = True
    repo.set_actor_scrape_gate(lambda: True)
    return hot


async def _payloads(repo: Repository) -> list[dict]:
    return [t.payload for t in await repo.list_tasks(task_types=(TaskType.ACTOR_SCRAPE,), limit=100)]


async def _add_actor(repo: Repository, name: str) -> int:
    async with repo._write_session() as session:
        actor = Actor(name=name)
        session.add(actor)
        await session.flush()
        session.info.pop("created_actor_ids", None)
        await session.commit()
    assert actor.id is not None
    return actor.id


@pytest.mark.asyncio
async def test_new_actor_scrape_does_not_organize(repo: Repository) -> None:
    _hot(repo)
    meta = await repo.upsert_metadata("ABC-001", title="t")
    assert meta.id is not None
    await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, actors=["月島花"])
    assert [p["no_organize"] for p in await _payloads(repo)] == [True]


@pytest.mark.asyncio
async def test_startup_sweep_does_not_organize(repo: Repository) -> None:
    hot = _hot(repo)
    await _add_actor(repo, "月島花")
    assert await sweep_unscraped_actors(repo, hot) == 1
    assert [p["no_organize"] for p in await _payloads(repo)] == [True]


@pytest.mark.asyncio
async def test_scheduled_actor_refresh_does_not_organize(repo: Repository) -> None:
    await _add_actor(repo, "月島花")
    assert await queue_actor_refresh(repo, ActorRefreshPayload(only_with_works=False), group_id=None) == 1
    assert [p["no_organize"] for p in await _payloads(repo)] == [True]


@pytest.mark.asyncio
async def test_rescrape_followups_do_not_organize(repo: Repository) -> None:
    await _add_actor(repo, "月島花")
    await repo.upsert_metadata("ABC-001", title="t")
    handler = RescrapeHandler(repo)
    films, _ = await handler._metadata_followups(10, None)
    actors = await handler._actor_followups(10, None)
    assert [f.payload["no_organize"] for f in [*films, *actors]] == [True, True]


@pytest.mark.asyncio
async def test_scrape_actor_followups_inherit_no_organize(repo: Repository) -> None:
    hot = _hot(repo)
    await _add_actor(repo, "月島花")
    handler = ScrapeHandler(repo=repo, factory=AsyncMock(), resource_store=AsyncMock(), pipeline_config=hot)
    for no_organize in (True, False):
        (followup,) = await handler._actor_scrape_followups(["月島花"], no_organize=no_organize)
        assert followup.payload.get("no_organize", False) is no_organize
