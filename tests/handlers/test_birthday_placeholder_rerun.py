"""生日占位统计变了时, 快照命中变动写法的演员排离线重算; 整库演员批次开始前统计标成过期."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from amane.aggregate.birthday_precision import KIND_DAY, KIND_MONTH_DAY, PlaceholderEntry
from amane.config import ActorScrapingConfig
from amane.db.models import Actor, TaskType
from amane.handlers.actor_refresh import ActorRefreshPayload, queue_actor_refresh
from amane.handlers.birthday_placeholders import actors_hit, load_placeholder_table, recompute_placeholders
from amane.handlers.models import ActorScrapePayload

if TYPE_CHECKING:
    from amane.db.repository import Repository

_CFG = ActorScrapingConfig(
    birthday_placeholder_detect=True,
    birthday_placeholder_cross_check=False,
    birthday_placeholder_min_sample=40,
    birthday_placeholder_min_count=8,
    birthday_placeholder_manual=[],
)


@pytest.mark.parametrize(
    ("by_site", "hit"),
    [
        pytest.param({"wikidata": "1990-11-30"}, True, id="month-day-placeholder"),
        pytest.param({"avbase": "1990-04-30"}, True, id="day-placeholder"),
        pytest.param({"wikidata": "1990-11-29"}, False, id="other-date"),
        pytest.param({"minnano": "1990-11-30"}, True, id="month-day-on-another-site"),
        pytest.param({"minnano": "1990-04-30"}, False, id="day-placeholder-on-another-site"),
        pytest.param({"wikidata": "1990-00-00"}, False, id="year-only-is-not-a-full-date"),
        pytest.param({"wikidata": "not-a-date"}, False, id="unreadable"),
        pytest.param({}, False, id="no-birthday"),
    ],
)
def test_actors_hit_matches_changed_writings_per_site(by_site: dict[str, str], hit: bool) -> None:
    keys = {("wikidata", KIND_MONTH_DAY, "11-30"), ("avbase", KIND_DAY, "30")}
    assert actors_hit({7: by_site}, keys) == ([7] if hit else [])


def _spread(i: int) -> str:
    return f"{1970 + i % 30}-{1 + i % 12:02d}-{1 + i % 27:02d}"


async def _seed(repo: Repository, *, wikidata_1130: int) -> dict[str, int]:
    """wikidata 有 60 个分散的生日加 ``wikidata_1130`` 个 11-30; 另有一位只有 minnano 的 11-30."""
    actors = [Actor(name=f"散{i}", raw={"wikidata": {"name": f"散{i}", "birthday": _spread(i)}}) for i in range(60)]
    actors += [
        Actor(name=f"占{i}", raw={"wikidata": {"name": f"占{i}", "birthday": f"{1980 + i}-11-30"}})
        for i in range(wikidata_1130)
    ]
    actors.append(Actor(name="别站", raw={"minnano": {"name": "别站", "birthday": "1985-11-30"}}))
    async with repo._write_session() as session:
        session.add_all(actors)
        await session.commit()
        for actor in actors:
            await session.refresh(actor)
    return {a.name: a.id or 0 for a in actors}


async def _requeued(repo: Repository) -> list[int]:
    tasks = await repo.list_tasks(task_types=[TaskType.ACTOR_SCRAPE], limit=1000)
    payloads = [ActorScrapePayload.model_validate(t.payload) for t in tasks]
    assert all(p.offline and p.no_organize for p in payloads)
    return sorted(p.actor_id for p in payloads)


@pytest.mark.asyncio(loop_scope="function")
async def test_changed_table_requeues_hit_actors_only(repo: Repository) -> None:
    ids = await _seed(repo, wikidata_1130=12)
    await repo.replace_birthday_placeholders([PlaceholderEntry("minnano", KIND_MONTH_DAY, "11-30", 40, 400, 1.0)])

    entries = await recompute_placeholders(repo, _CFG)

    assert ("wikidata", KIND_MONTH_DAY, "11-30") in {(e.site, e.kind, e.value) for e in entries}
    # minnano 那条这次没统计出来 (样本不够) 也算变动: 只有 minnano 快照的那位一并重跑
    assert await _requeued(repo) == sorted([*(ids[f"占{i}"] for i in range(12)), ids["别站"]])


@pytest.mark.asyncio(loop_scope="function")
async def test_unchanged_or_first_table_requeues_nobody(repo: Repository) -> None:
    await _seed(repo, wikidata_1130=12)
    await recompute_placeholders(repo, _CFG)  # 第一次统计: 没有上一份
    assert await _requeued(repo) == []
    await recompute_placeholders(repo, _CFG)  # 与上一份相同
    assert await _requeued(repo) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_batch_expires_the_table_so_it_is_recomputed(repo: Repository) -> None:
    ids = await _seed(repo, wikidata_1130=12)
    await repo.replace_birthday_placeholders([])  # 统计时 wikidata 还没有样本
    fresh = await load_placeholder_table(repo, _CFG)
    assert fresh.demote("wikidata", "1990-11-30") == "1990-11-30"  # 还在缓存天数内: 沿用旧表

    await queue_actor_refresh(repo, ActorRefreshPayload(only_with_works=False), group_id=None, offline=True)
    _, stamp = await repo.list_birthday_placeholders()
    assert stamp is not None and stamp < datetime(2000, 1, 1, tzinfo=UTC)

    table = await load_placeholder_table(repo, _CFG)  # 这一批第一个演员查表: 按当前快照重算
    assert table.demote("wikidata", "1990-11-30") == "1990-00-00"
    assert await _requeued(repo) == sorted(ids.values())  # 这一批每位一条, 重算排的并进同一条


@pytest.mark.asyncio(loop_scope="function")
async def test_expire_without_a_table_is_a_no_op(repo: Repository) -> None:
    await repo.expire_birthday_placeholders()
    assert await repo.list_birthday_placeholders() == ([], None)


@pytest.mark.asyncio(loop_scope="function")
async def test_table_and_tasks_are_written_together(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    """(审查第 3 轮) 排任务失败 (或中途被杀) 时新表也不落库: 下次重算仍看得出变了, 照样排."""
    from amane.db.repos import birthday_placeholders as module

    await _seed(repo, wikidata_1130=0)
    await recompute_placeholders(repo, _CFG)
    await _seed_more(repo)
    before, _ = await repo.list_birthday_placeholders()

    async def broken(*_args: object) -> None:
        raise RuntimeError("造的失败")

    with monkeypatch.context() as patch:
        patch.setattr(module, "_insert_tasks", broken)
        with pytest.raises(RuntimeError, match="造的失败"):
            await recompute_placeholders(repo, _CFG)
    assert (await repo.list_birthday_placeholders())[0] == before
    await recompute_placeholders(repo, _CFG)
    assert await repo.count_tasks(task_types=[TaskType.ACTOR_SCRAPE])


async def _seed_more(repo: Repository) -> None:
    async with repo._write_session() as session:
        session.add_all(
            Actor(name=f"新{i}", raw={"wikidata": {"name": f"新{i}", "birthday": f"{1980 + i}-11-30"}})
            for i in range(12)
        )
        await session.commit()
