"""演员站点请求失败后按理由定期重排: 冷却过后排只请求该站的演员刮削, 每位演员每站最多 3 次 (落库), 队列忙 / 暂停时不排."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlmodel import col, select

from amane.config import ActorScrapingConfig, HotSettings
from amane.db.models import Task, TaskType
from amane.handlers import actor_retry
from amane.handlers.actor_retry import (
    BATCH,
    MAX_RETRIES,
    MAX_WAITING,
    PRIORITY,
    ActorRetryScheduler,
    schedule_actor_retries,
)
from amane.handlers.actor_site_backfill import queue_site_backfill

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
    assert task.payload["own_retry"] is True  # (fork)
    assert (await repo.actor_site_retry_counts())[(actor_id, "javdb")] == 1


async def test_still_cooling_and_non_request_reasons_are_skipped(repo: Repository) -> None:
    await _actor(repo, "甲", {"javdb": _stale("age_verification", 3)})  # 24 小时冷却内
    await _actor(repo, "乙", {"javdb": _stale("not_found", 24 * 30)})  # 页面没有这个人: 不是请求问题
    assert await schedule_actor_retries(repo, HotSettings(), now=NOW) == 0
    assert await _queued(repo) == []


async def _drop_tasks(repo: Repository) -> None:
    """模拟排出的任务已经跑完 (从队列里拿掉)."""
    async with repo._write_session() as session:
        for task in (await session.exec(select(Task).where(col(Task.type) == TaskType.ACTOR_SCRAPE))).all():
            await session.delete(task)
        await session.commit()


async def test_retries_become_weekly_once_the_quick_ones_are_used_up(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲", {"javdb": _stale("timeout", 5)})
    stamp = NOW
    for _ in range(MAX_RETRIES):
        assert await schedule_actor_retries(repo, HotSettings(), now=stamp) == 1
        await _drop_tasks(repo)  # 上一条已跑完
        stamp += timedelta(hours=30)  # 退避与失败冷却都已过
    last = stamp - timedelta(hours=30)
    for week in (1, 2):
        due = last + timedelta(days=7)
        assert await schedule_actor_retries(repo, HotSettings(), now=due - timedelta(minutes=1)) == 0
        assert await schedule_actor_retries(repo, HotSettings(), now=due) == 1
        await _drop_tasks(repo)
        assert (await repo.actor_site_retry_counts())[(actor_id, "javdb")] == MAX_RETRIES + week
        last = due


@pytest.mark.parametrize("reason", ["not_found", "no_usable_metadata"])
async def test_an_answered_nothing_is_not_retried_weekly(repo: Repository, reason: str) -> None:
    actor_id = await _actor(repo, "甲", {"javdb": _stale(reason, 24 * 30)})
    for _ in range(MAX_RETRIES):
        await repo.mark_actor_sites_retried([(actor_id, "javdb")], now=NOW - timedelta(days=30))
    assert await schedule_actor_retries(repo, HotSettings(), now=NOW) == 0
    assert await _queued(repo) == []


async def test_polling_does_not_bump_count_while_task_waits_in_queue(repo: Repository) -> None:
    """B4: 排出的任务还没跑时, 之后每轮 (10 分钟一次) 都不再排、不加次数."""
    actor_id = await _actor(repo, "甲", {"javdb": _stale("timeout", 5)})
    assert await schedule_actor_retries(repo, HotSettings(), now=NOW) == 1
    for minutes in (10, 20, 30, 600):
        assert await schedule_actor_retries(repo, HotSettings(), now=NOW + timedelta(minutes=minutes)) == 0
    assert (await repo.actor_site_retry_counts())[(actor_id, "javdb")] == 1
    assert len(await _queued(repo)) == 1


async def test_backoff_holds_the_next_retry_until_it_is_due(repo: Repository) -> None:
    """B4: 任务跑完后, 第一次排过要等 1 小时, 第二次排过要等 6 小时才再排."""
    actor_id = await _actor(repo, "甲", {"javdb": _stale("age_verification", 25)})
    assert await schedule_actor_retries(repo, HotSettings(), now=NOW) == 1
    await _drop_tasks(repo)
    # 快照的失败冷却已过 (24 小时前就失败), 只剩退避挡着
    assert await schedule_actor_retries(repo, HotSettings(), now=NOW + timedelta(minutes=59)) == 0
    assert await schedule_actor_retries(repo, HotSettings(), now=NOW + timedelta(hours=1, minutes=1)) == 1
    await _drop_tasks(repo)
    second = NOW + timedelta(hours=1, minutes=1)
    assert await schedule_actor_retries(repo, HotSettings(), now=second + timedelta(hours=5, minutes=59)) == 0
    assert await schedule_actor_retries(repo, HotSettings(), now=second + timedelta(hours=6, minutes=1)) == 1
    assert (await repo.actor_site_retry_counts())[(actor_id, "javdb")] == 3


async def test_several_due_sites_of_one_actor_become_one_task(repo: Repository) -> None:
    """B4: 同一演员多个站同时到期, 合成一条 only_sites=[...]; 每站各自计一次; 不补排整理."""
    actor_id = await _actor(
        repo, "甲", {"javdb": _stale("timeout", 5), "minnano": _stale("age_verification", 25), "ok": {"name": "甲"}}
    )
    assert await schedule_actor_retries(repo, HotSettings(), now=NOW) == 1
    [task] = await _queued(repo)
    assert task.payload["actor_id"] == actor_id
    assert task.payload["only_sites"] == ["javdb", "minnano"]
    assert task.payload["no_organize"] is True
    counts = await repo.actor_site_retry_counts()
    assert counts[(actor_id, "javdb")] == 1 and counts[(actor_id, "minnano")] == 1


async def test_actor_with_active_scrape_is_not_retried_or_counted(repo: Repository) -> None:
    """B4: 同一演员已有排队中的演员刮削 (哪怕是别人排的) 时不排、不计次数."""
    actor_id = await _actor(repo, "甲", {"javdb": _stale("timeout", 5)})
    await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": actor_id}, priority=0)
    assert await schedule_actor_retries(repo, HotSettings(), now=NOW) == 0
    assert await repo.actor_site_retry_counts() == {}
    [task] = await _queued(repo)
    assert task.payload == {"actor_id": actor_id}


@pytest.mark.parametrize("running", [False, True], ids=["重算在排队", "重算在运行"])
async def test_queued_offline_recompute_does_not_hold_back_the_retry(repo: Repository, running: bool) -> None:
    """规则更新后全部演员都排着离线重算: 站点重试照常排, 不改动重算那条; 正在重算的这一轮不排."""
    actor_id = await _actor(repo, "甲", {"javdb": _stale("timeout", 5)})
    offline = {"actor_id": actor_id, "offline": True, "no_organize": True}
    recompute = await repo.create_task(TaskType.ACTOR_SCRAPE, dict(offline), priority=PRIORITY - 1)
    if running:
        assert await repo.claim_next_task() is not None
    assert await schedule_actor_retries(repo, HotSettings(), now=NOW) == (0 if running else 1)
    tasks = {task.id: task.payload for task in await repo.list_tasks(limit=10)}
    assert tasks.pop(recompute.id) == offline
    assert [payload["only_sites"] for payload in tasks.values()] == ([] if running else [["javdb"]])
    assert len(await repo.actor_site_retry_counts()) == len(tasks)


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


async def test_unavailable_site_is_neither_queued_nor_counted(repo: Repository) -> None:
    """整站暂停时排了也发不出请求, 只会消耗次数; 同一演员的其它站照常排."""
    await _actor(repo, "甲", {"av_league": _stale("rate_limited", 48), "minnano": _stale("timeout", 48)})
    await _actor(repo, "乙", {"av_league": _stale("rate_limited", 48)})
    assert await schedule_actor_retries(repo, HotSettings(), now=NOW, unavailable={"av_league"}) == 1
    assert [task.payload["only_sites"] for task in await _queued(repo)] == [["minnano"]]
    assert {site for _, site in await repo.actor_site_retry_counts()} == {"minnano"}
    held = ActorRetryScheduler(repo, HotSettings, unavailable_sites=lambda: {"av_league"})
    assert await held.tick() == 0


async def test_running_scrapes_count_as_unfinished(repo: Repository) -> None:
    """等待限速的任务也在运行中: 只计算排队的会一轮一轮越积越多."""
    for index in range(BATCH + 1):
        await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 1000 + index})
    while await repo.claim_next_task() is not None:
        pass
    await _actor(repo, "甲", {"javdb": _stale("timeout", 48)})
    assert await ActorRetryScheduler(repo, HotSettings).tick() == 0


async def test_backfill_of_another_site_does_not_hold_retries_back(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """一次存量补抓有几千个: 重试照常排, 并且先被认领; 还排着补抓的演员这一轮不排."""

    async def no_more_backfill(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(actor_retry, "sync_new_profile_sites", no_more_backfill)
    for index in range(BATCH + 1):
        await _actor(repo, f"演员{index}", {"av_league": _stale("rate_limited", 48)})
    await queue_site_backfill(repo, ["tmdb"], only_with_works=False)
    failed = await _actor(repo, "甲", {"av_league": _stale("rate_limited", 48)})
    assert await ActorRetryScheduler(repo, HotSettings).tick() == 1
    first = await repo.claim_next_task()
    assert first is not None and (first.payload["actor_id"], first.payload["only_sites"]) == (failed, ["av_league"])


@pytest.mark.parametrize(
    ("surfshark", "waiting", "expected"),
    [
        pytest.param({}, 20, BATCH, id="没有启用节点"),
        pytest.param({}, 21, 0, id="没有启用节点且队列忙"),
        pytest.param({"enabled": True, "total_multiple": 1.5}, 30, 30, id="按合计上限放大"),
        pytest.param({"enabled": True, "total_multiple": 1.5}, 31, 0, id="放大后队列忙"),
        pytest.param({"enabled": True, "sites": ["archive"]}, 20, BATCH, id="节点不用于这个来源"),
        pytest.param({"enabled": True, "total_multiple": 10}, 120, MAX_WAITING - 120, id="合计不超过上限"),
        pytest.param({"enabled": True, "total_multiple": 10}, MAX_WAITING, 0, id="达到上限"),
    ],
)
async def test_round_size_follows_the_total_rate_of_surfshark_nodes(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, surfshark: dict[str, object], waiting: int, expected: int
) -> None:
    for index in range(35):
        await _actor(repo, f"演员{index}", {"av_league": _stale("rate_limited", 24 * 365 * 9)})

    async def count(*_a: object, **_k: object) -> int:
        return waiting

    async def no_backfill(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(repo, "count_tasks", count)
    monkeypatch.setattr(actor_retry, "sync_new_profile_sites", no_backfill)
    hot = HotSettings.model_validate({"network": {"surfshark": surfshark}})
    assert await ActorRetryScheduler(repo, lambda: hot).tick() == expected


async def test_exhausted_retry_interval_is_a_setting(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲", {"javdb": _stale("timeout", 5)})
    for _ in range(MAX_RETRIES):
        await repo.mark_actor_sites_retried([(actor_id, "javdb")], now=NOW - timedelta(days=3))
    assert await schedule_actor_retries(repo, HotSettings(), now=NOW) == 0  # 默认 7 天
    hot = HotSettings(actor_scraping=ActorScrapingConfig(retry_exhausted_days=2))
    assert await schedule_actor_retries(repo, hot, now=NOW) == 1
