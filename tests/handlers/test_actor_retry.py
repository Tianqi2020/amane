"""演员站点请求失败后按理由定期重排: 冷却过后排只请求该站的演员刮削, 每位演员每站最多 3 次 (落库), 队列忙 / 暂停时不排."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlmodel import col, select

from amane.config import HotSettings
from amane.db.models import Task, TaskType
from amane.handlers.actor_retry import MAX_RETRIES, ActorRetryScheduler, schedule_actor_retries

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


def _stale(reason: str, hours_ago: float) -> dict[str, object]:
    tried = (NOW - timedelta(hours=hours_ago)).isoformat()
    return {"name": "甲", "_stale": {"at": tried, "tried_at": tried, "reason": reason}}


async def _actor(repo: Repository, name: str, raw: dict[str, dict[str, object]]) -> int:
    await repo.upsert_metadata(number=f"RT-{name}", actors=[name])
    [actor] = await repo.get_actors_by_names([name])
    actor.raw = raw
    saved = await repo.save_actor(actor)
    assert saved is not None and saved.id is not None
    return saved.id


async def _queued(repo: Repository) -> list[Task]:
    async with repo._session() as session:
        return list((await session.exec(select(Task).where(col(Task.type) == TaskType.ACTOR_SCRAPE))).all())


async def test_cooled_down_failure_queues_a_single_site_scrape_and_counts(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲", {"javdb": _stale("age_verification", 25), "minnano": {"name": "甲"}})
    assert await schedule_actor_retries(repo, HotSettings(), now=NOW) == 1
    [task] = await _queued(repo)
    assert task.payload["actor_id"] == actor_id and task.payload["only_sites"] == ["javdb"] and task.priority == -2
    assert (await repo.actor_site_retry_counts())[(actor_id, "javdb")] == 1


async def test_still_cooling_and_non_request_reasons_are_skipped(repo: Repository) -> None:
    await _actor(repo, "甲", {"javdb": _stale("age_verification", 3)})  # 24 小时冷却内
    await _actor(repo, "乙", {"javdb": _stale("not_found", 24 * 30)})  # 页面没有这个人: 不是请求问题
    assert await schedule_actor_retries(repo, HotSettings(), now=NOW) == 0
    assert await _queued(repo) == []


async def test_at_most_three_retries_per_actor_site(repo: Repository) -> None:
    await _actor(repo, "甲", {"javdb": _stale("timeout", 5)})
    for _ in range(MAX_RETRIES):
        assert await schedule_actor_retries(repo, HotSettings(), now=NOW) == 1
    assert await schedule_actor_retries(repo, HotSettings(), now=NOW) == 0


async def test_count_is_cleared_once_the_site_no_longer_fails(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲", {"javdb": _stale("timeout", 5)})
    await schedule_actor_retries(repo, HotSettings(), now=NOW)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.raw = {"javdb": {"name": "甲"}}
    await repo.save_actor(actor)
    await schedule_actor_retries(repo, HotSettings(), now=NOW)
    assert await repo.actor_site_retry_counts() == {}


async def test_tick_does_nothing_when_paused_or_queue_is_busy(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _actor(repo, "甲", {"javdb": _stale("timeout", 5)})
    assert await ActorRetryScheduler(repo, HotSettings, lambda: True).tick() == 0

    async def busy(*_a: object, **_k: object) -> int:
        return 21

    monkeypatch.setattr(repo, "count_tasks", busy)
    assert await ActorRetryScheduler(repo, HotSettings).tick() == 0
    assert await _queued(repo) == []
