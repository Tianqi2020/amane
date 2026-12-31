"""新增 / 新启用的演员资料站对存量演员补抓: 只排还没有该站快照的演员, 每站只自动补一次, 老站只记基线, 没配置好的站先不记."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from sqlmodel import col, select

from amane.aggregate.models import FetchAttempt
from amane.config import HotSettings
from amane.config.manager import ACTOR_PROFILE_SITES
from amane.crawlers.actor.base import ActorCrawler
from amane.crawlers.actor.registry import actor_registry
from amane.db.models import Actor, Task, TaskType
from amane.handlers import backfill_run
from amane.handlers.actor_retry import PRIORITY, requeue_workless_xslist
from amane.handlers.actor_site_backfill import (
    BACKFILL_PRIORITY,
    BASELINE_SITES,
    KEYED_SITES,
    SITE_BACKFILL_PRIORITY,
    align_site_backfill_priority,
    idle_mark,
    queue_actor_gap_backfill,
    queue_actor_idle_backfill,
    queue_site_backfill,
    sync_new_profile_sites,
)
from amane.handlers.models import ActorScrapePayload
from amane.handlers.online_check import PRIORITY as PRIORITY_BACKFILL
from amane.sources import SOURCES_DB_NAME, SourcesStore
from amane.sources import runtime as sources_runtime
from amane.sources.actor_answers import encode_asked

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


@pytest.fixture(autouse=True)
def _no_backfill_file() -> None:
    """同一进程里启动过整个应用的用例会把存盘位置留在它 (已删掉的) 临时目录上."""
    backfill_run.configure(None)


async def _actor(repo: Repository, name: str, raw: dict[str, dict[str, object]], *, works: bool = True) -> int:
    if works:
        await repo.upsert_metadata(number=f"BF-{name}", actors=[name])
        [actor] = await repo.get_actors_by_names([name])
    else:
        async with repo._write_session() as session:  # 没有作品的演员
            session.add(Actor(name=name))
            await session.commit()
        [actor] = await repo.get_actors_by_names([name])
    actor.raw = raw
    saved = await repo.save_actor(actor)
    assert saved is not None and saved.id is not None
    return saved.id


async def _queued(repo: Repository) -> list[Task]:
    async with repo._session() as session:
        return list((await session.exec(select(Task).where(col(Task.type) == TaskType.ACTOR_SCRAPE))).all())


class _Crawlers:
    def __init__(self, missing_config: set[str] = frozenset()) -> None:  # type: ignore[assignment]
        self.missing_config = missing_config

    async def get_actor_crawlers(self, names: object) -> dict[str, object]:
        out: dict[str, object] = {}
        for name in names:  # type: ignore[attr-defined]
            reason = "缺密钥" if name in self.missing_config else None
            out[name] = type("C", (), {"not_configured_reason": lambda self, reason=reason: reason})()
        return out


async def test_queue_only_actors_without_the_site_snapshot(repo: Repository) -> None:
    missing = await _actor(repo, "甲", {"minnano": {"name": "甲"}})
    await _actor(repo, "乙", {"av_league": {"name": "乙"}})  # 已有这个站的快照 (哪怕是没找到的空快照): 不排
    result = await queue_site_backfill(repo, ["av_league"])
    assert result == {"av_league": 1}
    [task] = await _queued(repo)
    assert task.payload["actor_id"] == missing and task.payload["only_sites"] == ["av_league"]
    assert (
        task.payload["no_organize"] is True and task.priority == SITE_BACKFILL_PRIORITY < BACKFILL_PRIORITY < PRIORITY
    )


async def test_offline_recompute_is_claimed_before_site_backfill(repo: Repository) -> None:
    await _actor(repo, "甲", {"minnano": {"name": "甲"}})
    await queue_site_backfill(repo, ["av_league"])
    recompute = await repo.create_task(
        TaskType.ACTOR_SCRAPE, {"actor_id": 9001, "offline": True}, priority=BACKFILL_PRIORITY
    )
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == recompute.id


async def test_recompute_is_queued_beside_a_waiting_site_backfill(repo: Repository) -> None:
    """离线重算不并进排着的单站补抓 (那条可能排很久): 另排一条, 补抓那条的内容与优先级不变."""
    actor_id = await _actor(repo, "甲", {"minnano": {"name": "甲"}})
    await queue_site_backfill(repo, ["av_league"])
    [before] = await _queued(repo)
    [recompute] = await repo.create_tasks(
        TaskType.ACTOR_SCRAPE,
        [{"actor_id": actor_id, "offline": True, "reparse_sites": ["minnano"]}],
        priority=BACKFILL_PRIORITY,
    )
    queued = {task.id: task for task in await _queued(repo)}
    assert len(queued) == 2 and recompute.id != before.id and recompute.priority == BACKFILL_PRIORITY
    assert queued[before.id].payload == before.payload and queued[before.id].priority == before.priority
    assert queued[recompute.id].payload["reparse_sites"] == ["minnano"]
    assert not queued[recompute.id].payload.get("only_sites")


async def test_startup_lowers_only_plain_queued_site_backfills_once(repo: Repository) -> None:
    async def add(actor_id: int, priority: int = BACKFILL_PRIORITY, **extra: object) -> int:
        payload = ActorScrapePayload.model_validate(
            {"actor_id": actor_id, "only_sites": ["xslist"], "no_organize": True, **extra}
        )
        task = await repo.create_task(TaskType.ACTOR_SCRAPE, payload, priority=priority)
        assert task.id is not None
        return task.id

    running = await add(1)
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == running
    plain = await add(2)
    kept = {
        running: BACKFILL_PRIORITY,
        await add(3, reparse_sites=["minnano"]): BACKFILL_PRIORITY,
        await add(4, refetch_sites=["minnano"]): BACKFILL_PRIORITY,
        await add(5, refresh_sites=["xslist"]): BACKFILL_PRIORITY,
        await add(6, offline=True): BACKFILL_PRIORITY,
        await add(7, recheck=1): BACKFILL_PRIORITY,
        await add(8, no_organize=False): BACKFILL_PRIORITY,
        await add(9, only_sites=[]): BACKFILL_PRIORITY,
        await add(10, priority=-2): -2,
    }

    assert await align_site_backfill_priority(repo) == 1
    by_id = {t.id: t.priority for t in await _queued(repo)}
    assert by_id == {**kept, plain: SITE_BACKFILL_PRIORITY}
    # 只做成一次: 之后被重算提回 BACKFILL_PRIORITY 的纯补抓形状不再降
    later = await add(11)
    assert await align_site_backfill_priority(repo) == 0
    assert {t.id: t.priority for t in await _queued(repo)}[later] == BACKFILL_PRIORITY


async def test_site_backfill_skips_known_misses(repo: Repository, tmp_path: Path) -> None:
    missed = await _actor(repo, "甲", {})
    renamed = await _actor(repo, "乙", {})
    await _actor(repo, "丙", {})  # 没问过
    store = SourcesStore(tmp_path / SOURCES_DB_NAME)
    previous = sources_runtime.get_store()
    sources_runtime.set_store(store)
    try:
        for actor_id, name in ((missed, "甲"), (renamed, "乙")):
            note = encode_asked({f"name:{name}"})
            attempt = FetchAttempt("av_league", "miss", datetime.now(UTC), reason="not_found", note=note)
            await store.record_observations(
                subject_kind="actor", subject_key=str(actor_id), actor_id=actor_id, observations=[], attempts=[attempt]
            )
        actor = await repo.get_actor(renamed)
        assert actor is not None
        await repo.save_actor(actor, aliases=["新别名"])

        assert await queue_site_backfill(repo, ["av_league"]) == {"av_league": 2}
    finally:
        sources_runtime.set_store(previous)
        await store.close()
    assert missed not in {t.payload["actor_id"] for t in await _queued(repo)}


async def test_actors_without_works_are_skipped_by_default(repo: Repository) -> None:
    await _actor(repo, "丙", {}, works=False)
    assert await queue_site_backfill(repo, ["av_league"]) == {"av_league": 0}
    assert await queue_site_backfill(repo, ["av_league"], only_with_works=False) == {"av_league": 1}


async def test_automatic_backfill_asks_xslist_for_actors_without_works(repo: Repository) -> None:
    workless = await _actor(repo, "丙", {}, works=False)
    queued = await sync_new_profile_sites(repo, HotSettings())
    assert queued["xslist"] == 1 and queued["av_league"] == 0
    [task] = await _queued(repo)
    assert task.payload["actor_id"] == workless and task.payload["only_sites"] == ["xslist"]


async def test_workless_actors_missed_earlier_are_queued_for_xslist_once(repo: Repository) -> None:
    missing = await _actor(repo, "丙", {}, works=False)
    await _actor(repo, "丁", {"xslist": {"name": "丁"}}, works=False)
    noted = await _actor(repo, "戊", {}, works=False)
    await _actor(repo, "甲", {})  # 有作品的归原来的存量补抓
    await repo.note_actor_sites_never_fetched({(noted, "xslist"): datetime.now(UTC)})
    async with repo._write_session() as session:  # 建演员时自动排的刮削
        for task in (await session.exec(select(Task))).all():
            await session.delete(task)
        await session.commit()
    hot = HotSettings()

    assert await requeue_workless_xslist(repo, hot) == 1
    [task] = await _queued(repo)
    assert task.payload["actor_id"] == missing and task.payload["only_sites"] == ["xslist"]
    assert task.priority == SITE_BACKFILL_PRIORITY
    assert (await repo.actor_site_retry_counts()) == {(noted, "xslist"): 0}
    assert await requeue_workless_xslist(repo, hot) == 0


async def test_new_site_is_backfilled_once_and_baseline_sites_are_not(repo: Repository) -> None:
    await _actor(repo, "甲", {"minnano": {"name": "甲"}})
    hot = HotSettings()
    first = await sync_new_profile_sites(repo, hot)
    assert "av_league" in first and first["av_league"] == 1 and not (set(first) & BASELINE_SITES)
    # 同一演员的几个站由入队层并成一条 (only_sites 取并集)
    assert {site for t in await _queued(repo) for site in t.payload["only_sites"]} == {
        site for site, count in first.items() if count
    }  # dmm 只补记过女优编号的演员, 这里没有
    assert first["dmm"] == 0
    # 第二次: 都已记录, 不再排
    before = len(await _queued(repo))
    assert await sync_new_profile_sites(repo, hot) == {}
    assert len(await _queued(repo)) == before


async def test_keyed_site_recorded_as_baseline_by_older_versions_is_backfilled_once(repo: Repository) -> None:
    """要密钥的站曾被当成老站记了基线, 存量从没请求过: 那条记录不作数, 补一次后改记 ``backfill``."""
    actor_id = await _actor(repo, "甲", {"minnano": {"name": "甲"}})
    hot, now = HotSettings(), datetime.now(UTC)
    for site in ("stashdb", "minnano"):
        await repo.record_site_backfill(site, origin="baseline", actors=0, now=now)
    waiting = await sync_new_profile_sites(repo, hot, _Crawlers(set(KEYED_SITES)))  # type: ignore[arg-type]
    assert not set(waiting) & KEYED_SITES  # 没填密钥: 不补也不改记录
    assert (await repo.site_backfill_origins())["stashdb"] == "baseline"
    queued = await sync_new_profile_sites(repo, hot, _Crawlers())  # type: ignore[arg-type]
    assert queued["stashdb"] == 1 and "minnano" not in queued
    [task] = await _queued(repo)
    assert task.payload["actor_id"] == actor_id and "stashdb" in task.payload["only_sites"]
    origins = await repo.site_backfill_origins()
    assert origins["stashdb"] == "backfill" and origins["minnano"] == "baseline"
    assert await sync_new_profile_sites(repo, hot, _Crawlers()) == {}  # type: ignore[arg-type]


async def test_keyed_sites_are_exactly_those_that_can_be_unconfigured() -> None:
    keyed = {
        str(site)
        for site in ACTOR_PROFILE_SITES
        if (cls := actor_registry.get(site)) is not None
        and cls.not_configured_reason is not ActorCrawler.not_configured_reason
    }
    assert keyed == {str(s) for s in KEYED_SITES}


async def test_disabled_site_is_backfilled_when_it_gets_enabled_later(repo: Repository) -> None:
    await _actor(repo, "甲", {"minnano": {"name": "甲"}})
    hot = HotSettings()
    without = HotSettings.model_validate(
        {"actor_scraping": {"profile_sites": [s for s in hot.actor_scraping.profile_sites if str(s) != "av_league"]}}
    )
    first = await sync_new_profile_sites(repo, without)
    assert "av_league" not in first
    assert "av_league" in await sync_new_profile_sites(repo, hot)  # 启用后补一次


async def test_site_missing_its_config_waits_and_is_not_recorded(repo: Repository) -> None:
    await _actor(repo, "甲", {"minnano": {"name": "甲"}})
    hot = HotSettings()
    first = await sync_new_profile_sites(repo, hot, _Crawlers({"av_league"}))  # type: ignore[arg-type]
    assert "av_league" not in first
    assert "av_league" not in await repo.list_backfilled_sites()
    later = await sync_new_profile_sites(repo, hot, _Crawlers())  # type: ignore[arg-type]
    assert "av_league" in later  # 配好之后补


async def test_auto_scrape_off_does_nothing(repo: Repository) -> None:
    await _actor(repo, "甲", {})
    off = HotSettings.model_validate({"actor_scraping": {"auto_scrape": False}})
    assert await sync_new_profile_sites(repo, off) == {}
    assert await repo.list_backfilled_sites() == set()


async def test_one_actor_missing_two_sites_gets_one_task_with_both(repo: Repository) -> None:
    await _actor(repo, "甲", {"minnano": {"name": "甲"}})
    assert await queue_site_backfill(repo, ["av_league", "wikidata"]) == {"av_league": 1, "wikidata": 1}
    [task] = await _queued(repo)
    assert task.payload["only_sites"] == ["av_league", "wikidata"]


async def test_second_named_site_task_for_a_queued_actor_is_merged_not_dropped(repo: Repository) -> None:
    """已排队的点名站任务 (例如失败重试) 再来一条点名别的站的补抓: 站取并集."""
    actor_id = await _actor(repo, "甲", {"minnano": {"name": "甲"}})
    from amane.handlers.models import ActorScrapePayload

    await repo.create_tasks(TaskType.ACTOR_SCRAPE, [ActorScrapePayload(actor_id=actor_id, only_sites=["javdb"])])
    await queue_site_backfill(repo, ["av_league"])
    [task] = await _queued(repo)
    assert task.payload["only_sites"] == ["javdb", "av_league"]


async def test_id_only_site_backfills_only_actors_with_a_recorded_site_id(repo: Repository) -> None:
    from amane.db.models import ActorSiteId

    with_id = await _actor(repo, "甲", {"minnano": {"name": "甲"}})
    await _actor(repo, "乙", {"minnano": {"name": "乙"}})
    async with repo._write_session() as session:
        now = datetime.now(UTC)
        session.add(
            ActorSiteId(
                actor_id=with_id,
                site="dmm",
                site_person_id="1001",
                name="甲",
                films=1,
                first_seen_at=now,
                last_seen_at=now,
            )
        )
        await session.commit()

    assert await queue_site_backfill(repo, ["dmm"]) == {"dmm": 1}
    [task] = await _queued(repo)
    assert task.payload["actor_id"] == with_id and task.payload["only_sites"] == ["dmm"]


async def test_avbase_credit_backfill_queues_only_old_snapshots_that_could_rename(repo: Repository) -> None:
    """avbase 快照缺 current_name_basis 且有多个名義 / 展示名不是主名的存量由程序排 avbase 重刮补齐; 已有署名依据的、没有 avbase 快照的、只有一个名義的不排."""
    from amane.handlers.actor_site_backfill import avbase_credit_mark, queue_avbase_credit_backfill

    old = await _actor(repo, "甲", {"avbase": {"name": "甲", "aliases": ["甲甲"]}})
    await _actor(repo, "乙", {"avbase": {"name": "乙", "current_name_basis": "avbase 作品表第 1 页没有原创单体作品"}})
    await _actor(repo, "丙", {"minnano": {"name": "丙"}})
    await _actor(repo, "丁", {"avbase": {"name": "丁"}})  # 只有一个名義, 展示名就是主名
    renamed = await _actor(repo, "戊", {"avbase": {"name": "戊戊"}})  # 展示名不是主名
    basis: dict[str, object] = {"name": "己己", "current_name_basis": "依据"}
    uncredited = await _actor(repo, "己", {"avbase": basis})  # 有依据, 没有作品署名
    await _actor(repo, "庚", {"avbase": {**basis, "name": "庚庚", "credited_names": {"庚": "2025-01-01"}}})
    checked = await _actor(repo, "辛", {"avbase": {**basis, "name": "辛辛"}})  # 页面确实没有署名, 取过了
    now = datetime.now(UTC)
    await repo.record_site_backfill(avbase_credit_mark(checked), origin="backfill", actors=1, now=now)
    await repo.record_site_backfill(f"avbase_credit_basis_actor:{uncredited}", origin="backfill", actors=1, now=now)
    hot = HotSettings()
    assert await queue_avbase_credit_backfill(repo, hot) == 3  # 旧标记不挡
    tasks = {t.payload["actor_id"]: t for t in await _queued(repo)}
    assert set(tasks) == {old, renamed, uncredited}
    assert all(
        t.payload["only_sites"] == ["avbase"] and t.payload["refresh_sites"] == ["avbase"] for t in tasks.values()
    )
    assert await queue_avbase_credit_backfill(repo, hot) == 3  # 排队不记: 没补齐的下次启动还会再排 (入队层并成同一条)
    assert len(await _queued(repo)) == 3


async def test_avbase_credit_backfill_waits_when_avbase_or_auto_scrape_is_off(repo: Repository) -> None:
    from amane.handlers.actor_site_backfill import queue_avbase_credit_backfill

    await _actor(repo, "甲", {"avbase": {"name": "甲", "aliases": ["乙"]}})
    off = HotSettings.model_validate({"actor_scraping": {"auto_scrape": False}})
    assert await queue_avbase_credit_backfill(repo, off) == 0
    assert not await repo.list_backfilled_sites()  # 不记: 之后打开再补


async def test_actor_gaps_ask_only_unasked_sites_once_and_dmm_last(repo: Repository) -> None:
    actor = await _actor(repo, "丁", {"minnano": {"name": "丁"}})
    hot = HotSettings.model_validate(
        {
            "actor_scraping": {"profile_sites": ["minnano", "av_league", "dmm"]},
            "scraping": {"online_backfill": True},
        }
    )
    assert await queue_actor_gap_backfill(repo, hot) == 1
    [task] = await _queued(repo)
    assert task.payload["actor_id"] == actor
    assert task.payload["only_sites"] == ["av_league", "gfriends"]  # 缺头像时图片站也问
    assert task.payload["backfill"] is True and task.priority == PRIORITY_BACKFILL
    await repo.fail_queued_tasks(error="结束")
    assert await queue_actor_gap_backfill(repo, hot) == 0  # 每站只问一次; dmm 没有女优编号
    off = HotSettings.model_validate({"scraping": {"online_backfill": False}})
    assert await queue_actor_gap_backfill(repo, off) == 0


def _idle_hot(actor_scraping: dict[str, object] | None = None) -> HotSettings:
    """缺项补问开关开着的设置."""
    return HotSettings.model_validate({"actor_scraping": actor_scraping or {}, "scraping": {"online_backfill": True}})


async def test_idle_backfill_asks_the_on_demand_sites_once_at_lowest_priority(repo: Repository) -> None:
    """缺 javdb / avwiki_perfect 快照的排进同一条任务; 有快照的站不重问; 每站只排一次."""
    both = await _actor(repo, "甲", {"minnano": {"name": "甲"}})
    one = await _actor(repo, "乙", {"javdb": {"name": "乙"}})
    await _actor(repo, "丙", {"javdb": {"name": "丙"}, "avwiki_perfect": {"name": "丙"}})
    hot = _idle_hot()
    assert await queue_actor_idle_backfill(repo, hot) == 2
    tasks = {t.payload["actor_id"]: t for t in await _queued(repo)}
    assert tasks[both].payload["only_sites"] == ["javdb", "avwiki_perfect"]
    assert tasks[one].payload["only_sites"] == ["avwiki_perfect"]
    for task in tasks.values():
        assert task.priority == SITE_BACKFILL_PRIORITY
        assert task.payload["no_organize"] is True and task.payload["backfill"] is True
    await repo.fail_queued_tasks(error="结束")
    assert await queue_actor_idle_backfill(repo, hot) == 0


async def test_idle_backfill_requests_count_against_the_daily_share(repo: Repository, tmp_path: Path) -> None:
    """发起人填了每天份额时, 空闲补抓的任务带上它: javdb 的请求计进补问份额并受它限制."""
    actor = await _actor(repo, "甲", {"minnano": {"name": "甲"}})
    # 先指到自己的目录: 别的测试启动应用时会把状态文件指到它的临时目录, 那个目录此时可能已经没了.
    backfill_run.configure(tmp_path)
    try:
        backfill_run.start(40)
        assert await queue_actor_idle_backfill(repo, _idle_hot()) == 1
    finally:
        backfill_run.stop()
        backfill_run.configure(None)
    [task] = await _queued(repo)
    payload = ActorScrapePayload.model_validate(task.payload)
    assert payload.actor_id == actor and payload.daily_share == {"javdb": 40}


@pytest.mark.parametrize(
    ("task_type", "priority", "queued"),
    [
        (TaskType.SCRAPE, 0, 0),
        (TaskType.ACTOR_SCRAPE, -1, 0),
        (TaskType.SCRAPE, -3, 1),
        (TaskType.ACTOR_SCRAPE, -2, 1),
    ],
)
async def test_idle_backfill_waits_for_normal_scrapes(
    repo: Repository, task_type: TaskType, priority: int, queued: int
) -> None:
    await _actor(repo, "甲", {})
    payload: dict[str, object] = {"actor_id": 9001} if task_type is TaskType.ACTOR_SCRAPE else {"number": "BF-9"}
    await repo.create_task(task_type, payload, priority=priority)
    assert await queue_actor_idle_backfill(repo, _idle_hot()) == queued


async def test_idle_backfill_skips_answered_retrying_and_busy_actors(repo: Repository, tmp_path: Path) -> None:
    """答过「没有」的站、在失败重试里的站、已有任务在排队的演员不排; 请求出错 (不是「没有」) 的照排."""
    missed = await _actor(repo, "甲", {"avwiki_perfect": {"name": "甲"}})
    retrying = await _actor(repo, "乙", {"avwiki_perfect": {"name": "乙"}})
    errored = await _actor(repo, "丙", {"avwiki_perfect": {"name": "丙"}})
    busy = await _actor(repo, "丁", {"avwiki_perfect": {"name": "丁"}})
    await repo.note_actor_sites_never_fetched({(retrying, "javdb"): datetime.now(UTC)})
    await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": busy, "offline": True}, priority=BACKFILL_PRIORITY)
    store = SourcesStore(tmp_path / SOURCES_DB_NAME)
    try:
        for actor, outcome, reason in ((missed, "miss", "not_found"), (errored, "error", "timeout")):
            note = encode_asked({"name:x"})
            attempt = FetchAttempt("javdb", outcome, datetime.now(UTC), reason=reason, note=note)
            await store.record_observations(
                subject_kind="actor", subject_key=str(actor), actor_id=actor, observations=[], attempts=[attempt]
            )
        assert await queue_actor_idle_backfill(repo, _idle_hot(), store=store) == 1
    finally:
        await store.close()
    assert {t.payload["actor_id"] for t in await _queued(repo)} == {errored, busy}


async def test_idle_backfill_respects_switches(repo: Repository) -> None:
    await _actor(repo, "甲", {})
    assert await queue_actor_idle_backfill(repo, HotSettings()) == 0  # 缺项补问开关默认关
    assert await queue_actor_idle_backfill(repo, _idle_hot({"auto_scrape": False})) == 0
    assert await queue_actor_idle_backfill(repo, _idle_hot({"profile_sites": ["minnano"]})) == 0
    assert not await _queued(repo)
    assert await queue_actor_idle_backfill(repo, _idle_hot()) == 1


async def test_forgotten_idle_marks_let_the_actor_be_queued_again(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲", {})
    assert await queue_actor_idle_backfill(repo, _idle_hot()) == 1
    await repo.fail_queued_tasks(error="结束")
    await repo.forget_site_backfills([idle_mark(actor_id, "javdb")])
    assert await queue_actor_idle_backfill(repo, _idle_hot()) == 1
    assert [t.payload["only_sites"] for t in await _queued(repo)][-1] == ["javdb"]
