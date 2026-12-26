"""(fork, 12-21 审计 P2) 分类规则登记的自动重跑: 启动时排一组不调模型的任务, 全部做完才记已重跑, 与影片重算互斥."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.db.models import Metadata, TaskGroupKind, TaskStatus, TaskType
from amane.handlers.actor_site_backfill import BACKFILL_PRIORITY
from amane.handlers.facet_rule_rerun import ACTOR_RERUN_SOURCE, FacetRuleRerun, plan_tasks
from amane.handlers.models import RecomputePayload
from amane.handlers.rule_targets import ACTOR_TARGETS
from amane.lineage.recompute import needs_model_movie_ids, result_row, save_results
from amane.lineage.rule_changes import RULE_CHANGES, RuleChange
from amane.lineage.rule_changes_facet import FACET_RULES, PLANS
from amane.lineage.rule_reruns import mark_rerun, rerun_rule_ids
from amane.lineage.store import LineageStore

if TYPE_CHECKING:
    from amane.db.repository import Repository

_AT = datetime(2026, 12, 20, tzinfo=UTC)


def _facet(rule_id: str, *plans: str) -> RuleChange:
    return RuleChange(
        id=rule_id,
        title="t",
        effective_at=_AT,
        commit="",
        subject="facet",
        rerun_task=TaskType.FACET_DEDUP,
        plans=plans,
    )


@pytest_asyncio.fixture
async def lineage(tmp_path: Path) -> AsyncGenerator[LineageStore]:
    store = LineageStore(tmp_path / "lineage.db")
    await store.connection()
    yield store
    await store.close()


async def _movie(repo: Repository, number: str = "AAA-001") -> None:
    async with repo._write_session() as session:
        session.add(Metadata(number=number))
        await session.commit()


def _rerun(repo: Repository, lineage: LineageStore | None, *changes: RuleChange) -> FacetRuleRerun:
    return FacetRuleRerun(repo, lambda: lineage, changes)


def test_registry_is_consistent() -> None:
    ids = [c.id for c in RULE_CHANGES]
    assert len(ids) == len(set(ids))
    facet = [c for c in RULE_CHANGES if c.subject == "facet"]
    assert len(facet) == len(FACET_RULES)
    assert all(set(c.plans) <= set(PLANS) for c in facet)
    assert [c.effective_at for c in facet] == sorted(c.effective_at for c in facet)
    assert any(c.plans for c in facet)  # 至少有一条真要重跑的 (PR 350 与本批)


@pytest.mark.asyncio
async def test_plan_tasks_never_call_the_model() -> None:
    tasks = [t for plan in PLANS for t in plan_tasks(plan)]
    kinds = {(t.type, t.payload.get("kind")) for t in tasks if t.type is TaskType.FACET_DEDUP}
    assert {k for _, k in kinds} == {"series", "studio", "publisher", "tag", "director", "actor"}
    for task in tasks:
        if task.type is TaskType.FACET_DEDUP:
            assert task.payload.get("deterministic_only") or task.payload.get("auto_only_key")
        if task.type is TaskType.GENRE_CANONICALIZE:
            assert task.payload["use_llm"] is False
        if task.type is TaskType.SERIES_REFRESH:
            assert task.payload["reclassify"] is True and task.payload["use_llm"] is False
    assert {t.type for t in tasks} == {
        TaskType.FACET_DEDUP,
        TaskType.FACET_NAMES_SYNC,
        TaskType.GENRE_CANONICALIZE,
        TaskType.SERIES_REFRESH,
    }


@pytest.mark.asyncio
async def test_verified_history_is_marked_without_tasks_and_pending_ones_queue_one_group(
    repo: Repository, lineage: LineageStore
) -> None:
    await _movie(repo)
    changes = (_facet("H1"), _facet("N1", "dedup", "genre"), _facet("N2", "dedup", "names_sync"))
    rerun = _rerun(repo, lineage, *changes)
    group_id = await rerun.queue()
    assert group_id is not None
    group = await repo.get_task_group(group_id)
    assert group is not None and group.kind is TaskGroupKind.SYSTEM
    assert group.params["rule_change_ids"] == ["N1", "N2"]
    tasks = await repo.find_tasks(group_id=group_id)
    # 方案并集, 同一方案只排一次: dedup 六个 + genre + names_sync
    assert sorted(str(t.type) for t in tasks) == sorted(
        [str(TaskType.FACET_DEDUP)] * 6 + [str(TaskType.GENRE_CANONICALIZE), str(TaskType.FACET_NAMES_SYNC)]
    )
    assert all(t.status is TaskStatus.QUEUED for t in tasks)
    assert await rerun_rule_ids(lineage) == {"H1"}  # 历史项标已核对; 要重跑的跑完才记
    assert await rerun.queue() is None  # 这一组还没做完: 不重排


@pytest.mark.asyncio
async def test_marks_only_when_every_task_of_the_group_is_done_and_never_requeues_afterwards(
    repo: Repository, lineage: LineageStore
) -> None:
    await _movie(repo)
    rerun = _rerun(repo, lineage, _facet("N1", "dedup"))
    group_id = await rerun.queue()
    assert group_id is not None
    tasks = await repo.find_tasks(group_id=group_id)
    for task in tasks[:-1]:
        claimed = await repo.claim_next_task()
        assert claimed is not None and claimed.id is not None
        await repo.complete_task(claimed.id, {})
    await rerun.on_groups([group_id])
    assert await rerun_rule_ids(lineage) == set()  # 还有没做完的
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id is not None
    await repo.complete_task(claimed.id, {})
    await rerun.on_groups([group_id])
    assert await rerun_rule_ids(lineage) == {"N1"}
    assert await rerun.queue() is None
    assert len(await repo.find_tasks(group_id=group_id)) == len(tasks)


@pytest.mark.asyncio
async def test_failed_task_is_not_marked_and_next_start_queues_again(repo: Repository, lineage: LineageStore) -> None:
    await _movie(repo)
    rerun = _rerun(repo, lineage, _facet("N1", "dedup"))
    group_id = await rerun.queue()
    assert group_id is not None
    for index in range(len(await repo.find_tasks(group_id=group_id))):
        claimed = await repo.claim_next_task()
        assert claimed is not None and claimed.id is not None
        if index == 0:
            await repo.fail_task(claimed.id, error="boom")
        else:
            await repo.complete_task(claimed.id, {})
    await rerun.on_groups([group_id])
    assert await rerun_rule_ids(lineage) == set()
    again = await _rerun(repo, lineage, _facet("N1", "dedup")).queue()  # 下次启动
    assert again is not None and again != group_id


@pytest.mark.asyncio
async def test_waits_while_a_movie_recompute_is_active_then_queues_when_it_settles(
    repo: Repository, lineage: LineageStore
) -> None:
    await _movie(repo)
    group = await repo.create_task_group(TaskGroupKind.RECOMPUTE, "", {})
    recompute = await repo.create_task_if_none_active(
        TaskType.RECOMPUTE, RecomputePayload(scope="all"), group_id=group.id
    )
    assert recompute is not None and recompute.id is not None
    rerun = _rerun(repo, lineage, _facet("N1", "dedup"))
    assert await rerun.queue() is None  # 影片重算在排队: 这次不排
    assert await repo.count_tasks(task_types=[TaskType.FACET_DEDUP]) == 0
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id is not None
    await repo.complete_task(claimed.id, {})
    assert group.id is not None
    await rerun.on_groups([group.id])  # 重算结束的分组通知: 补排
    assert await repo.count_tasks(task_types=[TaskType.FACET_DEDUP]) == 6


@pytest.mark.asyncio
async def test_empty_library_marks_pending_without_tasks_and_missing_lineage_does_nothing(
    repo: Repository, lineage: LineageStore
) -> None:
    assert await _rerun(repo, None, _facet("N1", "dedup")).queue() is None
    assert await _rerun(repo, lineage, _facet("N1", "dedup")).queue() is None
    assert await rerun_rule_ids(lineage) == {"N1"}
    assert await repo.count_tasks(task_types=[TaskType.FACET_DEDUP]) == 0


@pytest.mark.asyncio
async def test_manual_adopt_of_an_unrelated_group_is_ignored(repo: Repository, lineage: LineageStore) -> None:
    await _movie(repo)
    rerun = _rerun(repo, lineage, _facet("N1", "dedup"))
    other = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT, "", {})
    assert other.id is not None
    await mark_rerun(lineage, [], run_id="", task_id=None)
    await rerun.on_groups([other.id, 99999])
    assert await rerun_rule_ids(lineage) == set()


def _actor_change(rule_id: str) -> RuleChange:
    return RuleChange(
        id=rule_id, title="t", effective_at=_AT, commit="", subject="actor", rerun_task=TaskType.ACTOR_SCRAPE
    )


def _movie_change(rule_id: str) -> RuleChange:
    return RuleChange(id=rule_id, title="t", effective_at=_AT, commit="", subject="movie", rerun_task=TaskType.SCRAPE)


async def _actor(repo: Repository, name: str = "虚构演员", *, snapshot: bool = True, at: datetime | None = None) -> int:
    """``snapshot``: 有资料站快照 (离线重算只处理得了这种); ``at``: 上次处理的时刻."""
    from amane.db.models import Actor

    raw = {"minnano": {"name": name}} if snapshot else {"sougouwiki": {"name": name}}
    async with repo._write_session() as session:
        row = Actor(name=name, raw=raw, last_scraped_at=at)
        session.add(row)
        await session.commit()
        await session.refresh(row)
        assert row.id is not None
        return row.id


@pytest.mark.asyncio
async def test_actors_the_old_version_touched_after_the_registered_time_are_rerun_too(
    repo: Repository, lineage: LineageStore
) -> None:
    """登记的生效时刻早于换上新版的时刻: 两者之间被旧版处理过的演员也要重算; 之后重启仍按第一次见到登记的时刻, 不重来."""
    late = await _actor(repo, "虚构演员甲", at=_AT + timedelta(hours=6))
    boot = _AT + timedelta(days=1)
    rerun = FacetRuleRerun(repo, lambda: lineage, (_actor_change("A1"),), started_at=boot)
    group = await rerun.queue()
    assert group is not None
    assert [t.payload["actor_id"] for t in await repo.find_tasks(group_id=group)] == [late]
    done_by_new = await _actor(repo, "虚构演员乙", at=boot + timedelta(minutes=5))
    await _finish_all(repo, group)  # 做完但没盖章: 按任务结果认, 不再排
    again = FacetRuleRerun(repo, lambda: lineage, (_actor_change("A1"),), started_at=boot + timedelta(days=1))
    assert await again.queue() is None
    assert await rerun_rule_ids(lineage) == {"A1"}
    assert done_by_new not in {t.payload["actor_id"] for t in await repo.find_tasks(task_types=[TaskType.ACTOR_SCRAPE])}


async def _finish_all(repo: Repository, group_id: int) -> None:
    for _ in await repo.find_tasks(group_id=group_id):
        claimed = await repo.claim_next_task()
        assert claimed is not None and claimed.id is not None
        await repo.complete_task(claimed.id, {})


@pytest.mark.asyncio
async def test_order_is_movie_then_actor_then_facet(repo: Repository, lineage: LineageStore) -> None:
    await _movie(repo)
    await _actor(repo)
    changes = (_movie_change("M1"), _actor_change("A1"), _facet("F1", "dedup"))
    rerun = _rerun(repo, lineage, *changes)
    assert await rerun.queue() is None  # 影片登记还没重跑: 只排影片重算, 演员与分类都等
    (recompute,) = await repo.find_tasks(task_types=[TaskType.RECOMPUTE])
    assert recompute.payload["rule_change_ids"] == ["M1"]
    assert await repo.count_tasks(task_types=[TaskType.ACTOR_SCRAPE, TaskType.FACET_DEDUP]) == 0
    assert recompute.group_id is not None
    await _finish_all(repo, recompute.group_id)
    assert await rerun_rule_ids(lineage) == set()
    await rerun.on_groups([recompute.group_id])
    assert await rerun_rule_ids(lineage) == {"M1"}
    (actor_task,) = await repo.find_tasks(task_types=[TaskType.ACTOR_SCRAPE])
    actor_group = actor_task.group_id
    assert actor_group is not None
    tasks = await repo.find_tasks(group_id=actor_group)
    assert [t.type for t in tasks] == [TaskType.ACTOR_SCRAPE] and tasks[0].payload["offline"] is True
    assert tasks[0].priority == BACKFILL_PRIORITY  # 不挡住站点失败重试
    assert await rerun.queue() is None  # 演员没跑完: 分类等
    assert await repo.count_tasks(task_types=[TaskType.FACET_DEDUP]) == 0
    await _finish_all(repo, actor_group)
    await rerun.on_groups([actor_group])
    assert await rerun_rule_ids(lineage) == {"M1", "A1"}
    facet_tasks = await repo.find_tasks(task_types=[TaskType.FACET_DEDUP])
    assert len(facet_tasks) == 6  # 演员记完后接着排分类


async def _run_actors(repo: Repository, group_id: int, failing: set[int]) -> None:
    """跑完一组演员任务; ``failing`` 里的演员失败 (不盖处理时刻), 其余成功并盖章 (同 ``ActorScrapeHandler``)."""
    for _ in await repo.find_tasks(group_id=group_id, statuses=[TaskStatus.QUEUED]):
        claimed = await repo.claim_next_task()
        assert claimed is not None and claimed.id is not None
        actor_id = int(claimed.payload["actor_id"])
        if actor_id in failing:
            await repo.fail_task(claimed.id, error="boom")
        else:
            await repo.mark_actor_scraped(actor_id)
            await repo.complete_task(claimed.id, {})


@pytest.mark.asyncio
async def test_a_few_failed_actors_are_recorded_and_do_not_hold_up_facets(
    repo: Repository, lineage: LineageStore
) -> None:
    """(整批审查 必须改 4) 一条演员任务失败: 照样记已重跑、列出失败的人, 分类接着排; 下次启动不再全体重排."""
    await _movie(repo)
    bad = await _actor(repo, "虚构演员乙")
    for name in ("虚构演员甲", "虚构演员丙"):
        await _actor(repo, name)
    rerun = _rerun(repo, lineage, _actor_change("A1"), _facet("F1", "dedup"))
    group = await rerun.queue()
    assert group is not None and len(await repo.find_tasks(group_id=group)) == 3
    await _run_actors(repo, group, {bad})
    await rerun.on_groups([group])
    assert await rerun_rule_ids(lineage) == {"A1"}
    row = await repo.get_task_group(group)
    assert row is not None and row.params["failed_actors"] == [{"id": bad, "name": "虚构演员乙"}]
    assert await repo.count_tasks(task_types=[TaskType.FACET_DEDUP]) == 6
    restarted = _rerun(repo, lineage, _actor_change("A1"), _facet("F1", "dedup"))
    await restarted.queue()
    assert await repo.count_tasks(task_types=[TaskType.ACTOR_SCRAPE]) == 3


@pytest.mark.asyncio
async def test_when_most_actors_fail_facets_go_on_and_the_next_start_retries_only_those(
    repo: Repository, lineage: LineageStore
) -> None:
    await _movie(repo)
    ids = [await _actor(repo, f"虚构演员{i}") for i in range(12)]
    waits = RuleChange(
        id="M1", title="t", effective_at=_AT, commit="", subject="movie", rerun_task=TaskType.SCRAPE, after=("A1",)
    )
    changes = (_actor_change("A1"), waits, _facet("F1", "dedup"))
    rerun = _rerun(repo, lineage, *changes)
    group = await rerun.queue()
    assert group is not None
    await _run_actors(repo, group, set(ids[2:]))
    await rerun.on_groups([group])
    assert await rerun_rule_ids(lineage) == set()  # 不是个别失败: 不记
    facets = await repo.find_tasks(task_types=[TaskType.FACET_DEDUP])
    assert len(facets) == 6  # 也不挡住分类
    assert await repo.count_tasks(task_types=[TaskType.RECOMPUTE]) == 0
    await rerun.on_groups([group])
    assert await repo.count_tasks(task_types=[TaskType.ACTOR_SCRAPE]) == 12  # 同一次运行里不反复重排
    assert facets[0].group_id is not None
    await _finish_all(repo, facets[0].group_id)
    await rerun.on_groups([facets[0].group_id])
    again = await _rerun(repo, lineage, *changes).queue()  # 下次启动
    assert again is not None and again != group
    retried = await repo.find_tasks(group_id=again)
    assert sorted(int(t.payload["actor_id"]) for t in retried) == ids[2:]
    await _run_actors(repo, again, set())
    await _rerun(repo, lineage, *changes).on_groups([again])
    assert await rerun_rule_ids(lineage) == {"A1", "F1"}
    # (审查第 3 轮) 等演员的影片登记: 演员没记完之前不排 (上面一直没有重算), 记完才排
    [recompute] = await repo.find_tasks(task_types=[TaskType.RECOMPUTE])
    assert recompute.payload["rule_change_ids"] == ["M1"]
    assert await repo.count_tasks(task_types=[TaskType.FACET_DEDUP]) == 6


@pytest.mark.asyncio
async def test_only_actors_processed_before_the_rule_with_a_profile_snapshot_are_queued(
    repo: Repository, lineage: LineageStore
) -> None:
    """只排处理时刻早于规则生效的; 没有资料站快照的离线重算处理不了, 不排、也不让「还有没跑完的」一直成立."""
    await _movie(repo)
    never = await _actor(repo, "没处理过的")
    old = await _actor(repo, "旧的", at=_AT - timedelta(days=1))
    await _actor(repo, "已按新规则处理的", at=_AT + timedelta(hours=1))
    await _actor(repo, "没有资料站快照的", snapshot=False)
    changes = (_actor_change("A1"), _facet("F1", "dedup"))
    rerun = FacetRuleRerun(repo, lambda: lineage, changes, started_at=_AT)  # 换上新版的时刻
    group = await rerun.queue()
    assert group is not None
    tasks = await repo.find_tasks(group_id=group)
    assert sorted(int(t.payload["actor_id"]) for t in tasks) == [never, old]
    await _run_actors(repo, group, set())
    await rerun.on_groups([group])
    assert await rerun_rule_ids(lineage) == {"A1"}
    assert await repo.count_tasks(task_types=[TaskType.FACET_DEDUP]) == 6


@pytest.mark.asyncio
async def test_no_actor_to_process_marks_and_goes_straight_to_facets(repo: Repository, lineage: LineageStore) -> None:
    await _movie(repo)
    await _actor(repo, "没有资料站快照的", snapshot=False)
    rerun = _rerun(repo, lineage, _actor_change("A1"), _facet("F1", "dedup"))
    group = await rerun.queue()
    assert await rerun_rule_ids(lineage) == {"A1"}
    assert await repo.count_tasks(task_types=[TaskType.ACTOR_SCRAPE]) == 0
    assert group is not None and len(await repo.find_tasks(group_id=group, task_types=[TaskType.FACET_DEDUP])) == 6


@pytest.mark.asyncio
async def test_an_actor_already_queued_elsewhere_is_waited_for(repo: Repository, lineage: LineageStore) -> None:
    """演员已有别处排的刮削: 入队层会复用那条, 不在本组里; 等它跑完再收尾, 没跑成就补排."""
    await _movie(repo)
    shared, own = await _actor(repo, "甲"), await _actor(repo, "乙")
    other = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT, "", {})
    await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": shared}], priority=-5, group_id=other.id)
    rerun = _rerun(repo, lineage, _actor_change("A1"))
    group = await rerun.queue()
    assert group is not None
    assert [int(t.payload["actor_id"]) for t in await repo.find_tasks(group_id=group)] == [own]
    await _run_actors(repo, group, set())
    await rerun.on_groups([group])
    assert await rerun_rule_ids(lineage) == set()  # 甲还在别的组里排队
    assert other.id is not None
    await _run_actors(repo, other.id, {shared})
    await rerun.on_groups([other.id])
    retried = await repo.find_tasks(task_types=[TaskType.ACTOR_SCRAPE], statuses=[TaskStatus.QUEUED])
    assert [int(t.payload["actor_id"]) for t in retried] == [shared]


@pytest.mark.asyncio
async def test_rebuilding_the_worker_while_the_recompute_runs_loses_nothing(
    repo: Repository, lineage: LineageStore
) -> None:
    """(整批审查 必须改 3) 影片重算期间改设置会重建 worker, 钩子换成新的实例: 推迟的演员与分类照样在重算结束后排上."""
    await _movie(repo)
    await _actor(repo)
    changes = (_movie_change("M1"), _actor_change("A1"), _facet("F1", "dedup"))
    await _rerun(repo, lineage, *changes).queue()
    (recompute,) = await repo.find_tasks(task_types=[TaskType.RECOMPUTE])
    assert recompute.group_id is not None
    await _finish_all(repo, recompute.group_id)
    await _rerun(repo, lineage, *changes).on_groups([recompute.group_id])  # 新实例
    (actor_task,) = await repo.find_tasks(task_types=[TaskType.ACTOR_SCRAPE])
    assert actor_task.group_id is not None
    await _run_actors(repo, actor_task.group_id, set())
    await _rerun(repo, lineage, *changes).on_groups([actor_task.group_id])  # 又换一次
    assert await repo.count_tasks(task_types=[TaskType.FACET_DEDUP]) == 6


@pytest.mark.asyncio
async def test_restart_right_after_a_group_finished_records_it_without_running_it_again(
    repo: Repository, lineage: LineageStore
) -> None:
    """(整批审查 建议改 2) 任务刚全部做完、分组通知还没到就重启: 启动时直接补记, 不整组重跑."""
    await _movie(repo)
    await _actor(repo)
    changes = (_movie_change("M1"), _actor_change("A1"), _facet("F1", "dedup"))
    await _rerun(repo, lineage, *changes).queue()
    (recompute,) = await repo.find_tasks(task_types=[TaskType.RECOMPUTE])
    assert recompute.group_id is not None
    await _finish_all(repo, recompute.group_id)
    actor_group = await _rerun(repo, lineage, *changes).queue()  # 重启: 通知没到
    assert await rerun_rule_ids(lineage) == {"M1"} and actor_group is not None
    await _finish_all(repo, actor_group)  # 没盖处理时刻 (处理器跳过的): 任务做完了就不再排
    facet_group = await _rerun(repo, lineage, *changes).queue()
    assert await rerun_rule_ids(lineage) == {"M1", "A1"} and facet_group is not None
    await _finish_all(repo, facet_group)
    assert await _rerun(repo, lineage, *changes).queue() is None
    assert await rerun_rule_ids(lineage) == {"M1", "A1", "F1"}
    counts = [await repo.count_tasks(task_types=[t]) for t in (TaskType.RECOMPUTE, TaskType.ACTOR_SCRAPE)]
    assert counts == [1, 1] and await repo.count_tasks(task_types=[TaskType.FACET_DEDUP]) == 6


@pytest.mark.asyncio
async def test_movie_rerun_waits_for_a_running_recompute_and_is_queued_when_it_ends(
    repo: Repository, lineage: LineageStore
) -> None:
    """(整批审查 建议改 6) 启动时已有用户手动的重算在排队: 它结束的分组通知里就补排影片重跑, 不等下次启动."""
    await _movie(repo)
    group = await repo.create_task_group(TaskGroupKind.RECOMPUTE, "", {})
    manual = await repo.create_task_if_none_active(TaskType.RECOMPUTE, RecomputePayload(scope="all"), group_id=group.id)
    assert manual is not None and group.id is not None
    rerun = _rerun(repo, lineage, _movie_change("M1"))
    await rerun.queue()
    assert await repo.count_tasks(task_types=[TaskType.RECOMPUTE]) == 1
    await _finish_all(repo, group.id)
    await rerun.on_groups([group.id])
    queued = await repo.find_tasks(task_types=[TaskType.RECOMPUTE], statuses=[TaskStatus.QUEUED])
    assert [t.payload["rule_change_ids"] for t in queued] == [["M1"]]
    assert await rerun_rule_ids(lineage) == set()  # 手动那次没有替登记重跑, 不能拿它记


@pytest.mark.asyncio
async def test_failed_movie_recompute_waits_for_the_next_start_and_continues_the_same_run(
    repo: Repository, lineage: LineageStore
) -> None:
    """重算被打断 / 取消: 同一次运行里不反复重排; 下次启动从它记下的位置接着做 (规则与代码都没变时), 不从头再算."""
    from amane.lineage import recompute as store_api

    await _movie(repo)
    changes = (_movie_change("M1"), _facet("F1", "dedup"))
    rerun = _rerun(repo, lineage, *changes)
    await rerun.queue()
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id is not None and claimed.group_id is not None
    await store_api.save_run(
        lineage,
        run_id="run1",
        scope="all",
        params={"rule_change_ids": ["M1"]},
        state="interrupted",
        total=10,
        done=4,
        counts={"done": 4},
        last_id=4,
        task_id=claimed.id,
    )
    await repo.fail_task(claimed.id, error="重启")
    await rerun.on_groups([claimed.group_id])
    assert await repo.count_tasks(task_types=[TaskType.RECOMPUTE]) == 1
    assert await repo.count_tasks(task_types=[TaskType.FACET_DEDUP]) == 0
    await _rerun(repo, lineage, *changes).queue()  # 下次启动
    (again,) = await repo.find_tasks(task_types=[TaskType.RECOMPUTE], statuses=[TaskStatus.QUEUED])
    assert again.payload["run_id"] == "run1" and again.payload["rule_change_ids"] == ["M1"]


@pytest.mark.asyncio
async def test_next_start_after_a_facet_failure_runs_only_what_is_missing(
    repo: Repository, lineage: LineageStore
) -> None:
    await _movie(repo)
    changes = (_facet("N1", "dedup"),)
    group_id = await _rerun(repo, lineage, *changes).queue()
    assert group_id is not None
    failed: dict | None = None
    for index in range(6):
        claimed = await repo.claim_next_task()
        assert claimed is not None and claimed.id is not None
        if index == 2:
            failed = claimed.payload
            await repo.fail_task(claimed.id, error="boom")
        else:
            await repo.complete_task(claimed.id, {})
    rebuilt = FacetRuleRerun(repo, lambda: lineage, changes, started_at=datetime(2026, 1, 1, tzinfo=UTC))
    await rebuilt.on_groups([group_id])  # 改设置重建的 worker 沿用程序启动的时刻: 本次运行里失败的不重排
    assert await repo.count_tasks(task_types=[TaskType.FACET_DEDUP]) == 6
    again = await _rerun(repo, lineage, *changes).queue()
    assert again is not None
    assert [t.payload for t in await repo.find_tasks(group_id=again)] == [failed]
    await _finish_all(repo, again)
    await _rerun(repo, lineage, *changes).on_groups([again])
    assert await rerun_rule_ids(lineage) == {"N1"}


@pytest.mark.asyncio
async def test_facets_interrupted_by_a_restart_are_queued_again_after_the_leftover_one(
    repo: Repository, lineage: LineageStore
) -> None:
    """分类做到一半重启: 在跑的标成失败, 还在排队的照常做. 启动时因为「还有在排队的」不能补, 等它做完的通知一到就要补, 不等下一次启动."""
    await _movie(repo)
    changes = (_facet("N1", "dedup"),)
    group = await _rerun(repo, lineage, *changes).queue()
    assert group is not None
    for _ in range(5):
        claimed = await repo.claim_next_task()
        assert claimed is not None
    await repo.recover_interrupted_tasks([TaskType.SCRAPE])
    restarted = _rerun(repo, lineage, *changes)
    assert await restarted.queue() is None  # 还有一条在排队
    leftover = await repo.claim_next_task()
    assert leftover is not None and leftover.id is not None
    await repo.complete_task(leftover.id, {})
    await restarted.on_groups([group])
    (again,) = {t.group_id for t in await repo.find_tasks(statuses=[TaskStatus.QUEUED])}
    assert again is not None and again != group
    assert len(await repo.find_tasks(group_id=again)) == 5
    await _finish_all(repo, again)
    await restarted.on_groups([again])
    assert await rerun_rule_ids(lineage) == {"N1"}


@pytest.mark.asyncio
async def test_group_notifications_never_load_whole_groups(
    repo: Repository, lineage: LineageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(整批审查 建议改 7) 通知很频繁 (每 1.5 秒一次): 演员在跑时只数数, 不把几千条任务读出来."""
    await _movie(repo)
    await _actor(repo)
    rerun = _rerun(repo, lineage, _actor_change("A1"), _facet("F1", "dedup"))
    group = await rerun.queue()
    assert group is not None

    async def forbidden(*_args: object, **_kwargs: object) -> list:
        raise AssertionError("分组通知里不读整组任务")

    monkeypatch.setattr(repo, "find_tasks", forbidden)
    monkeypatch.setattr(repo, "stale_actor_ids", forbidden)
    await rerun.on_groups([group])


@pytest.mark.asyncio
async def test_underway_pushes_the_chain_on_before_saying_it_is_over(repo: Repository, lineage: LineageStore) -> None:
    """别的钩子 (批量查重、过期检查) 问「重跑走完没有」: 没有在跑的就先往下排一步, 不会夹在两步之间误以为走完了."""
    await _movie(repo)
    await _actor(repo)
    rerun = _rerun(repo, lineage, _movie_change("M1"), _actor_change("A1"), _facet("F1", "dedup"))
    await rerun.queue()
    for task_type in (TaskType.RECOMPUTE, TaskType.ACTOR_SCRAPE, TaskType.FACET_DEDUP):
        assert await rerun.underway() is True
        tasks = await repo.find_tasks(task_types=[task_type], statuses=[TaskStatus.QUEUED])
        assert tasks and tasks[0].group_id is not None
        await _finish_all(repo, tasks[0].group_id)
    assert await rerun.underway() is False
    assert await rerun_rule_ids(lineage) == {"M1", "A1", "F1"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "trailing", [TaskType.ACTOR_OVERVIEW_TRANSLATE, TaskType.ACTOR_PUSH, TaskType.OUTPUTS_STALE_CHECK]
)
async def test_trailing_tasks_of_actors_do_not_hold_up_facets(
    repo: Repository, lineage: LineageStore, trailing: TaskType
) -> None:
    """演员重算带出来的收尾任务沿用同一个分组, 可能排几个小时或被扣住: 演员做完就接着排分类, 不等它们."""
    await _movie(repo)
    actor_id = await _actor(repo)
    rerun = _rerun(repo, lineage, _actor_change("A1"), _facet("F1", "dedup"))
    group = await rerun.queue()
    assert group is not None
    task = await repo.claim_next_task()
    assert task is not None and task.id is not None
    assert await repo.rerun_active([ACTOR_RERUN_SOURCE])
    await repo.complete_task_with_followups(task.id, {}, [("tail", trailing, {"actor_ids": [actor_id]}, -2)])
    (tail,) = await repo.find_tasks(task_types=[trailing])
    assert tail.group_id == group and tail.status is TaskStatus.QUEUED
    await rerun.on_groups([group])
    assert await rerun_rule_ids(lineage) == {"A1"}
    assert await repo.count_tasks(task_types=[TaskType.FACET_DEDUP]) == 6


@pytest.mark.asyncio
async def test_two_hooks_at_once_queue_one_facet_group(repo: Repository, lineage: LineageStore) -> None:
    """重建 worker 时新旧两个钩子可能同时收到通知: 判断与建组在同一个写事务里, 只建出一组."""
    await _movie(repo)
    changes = (_facet("F1", "dedup"),)
    await asyncio.gather(*(_rerun(repo, lineage, *changes).on_groups([]) for _ in range(4)))
    assert await repo.count_tasks(task_types=[TaskType.FACET_DEDUP]) == 6


@pytest.mark.asyncio
async def test_startup_queue_does_not_create_a_missing_lineage_db(repo: Repository, tmp_path: Path) -> None:
    """第二层没建过时按「没有记录」处理, 启动时的判断不去建 lineage.db (清理接口靠它不存在返回 503)."""
    store = LineageStore(tmp_path / "missing" / "lineage.db")
    (tmp_path / "missing").mkdir()
    try:
        assert await FacetRuleRerun(repo, lambda: store).queue() is None
        assert await rerun_rule_ids(store) == set()
        assert await needs_model_movie_ids(store, "translate") == set()
        assert not (tmp_path / "missing" / "lineage.db").exists()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_needs_model_label_counts_even_when_the_row_also_differs(tmp_path: Path) -> None:
    """(fork) 挑要翻译的片看标签: 同一部还有别的差异时状态是 differs, 不能被漏掉."""
    store = LineageStore(tmp_path / "lineage.db")
    try:
        await store.connection()
        rows = [
            result_row(run_id="r", metadata_id=1, number="A-1", variant="", status="differs"),
            result_row(run_id="r", metadata_id=2, number="A-2", variant="", status="same"),
        ]
        rows[0]["needs_model"] = '["translate:plot"]'
        await save_results(store, rows)
        assert await needs_model_movie_ids(store, "translate") == {1}
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_affected_only_refetch_goes_to_the_picked_actors_and_is_waited_for(
    repo: Repository, lineage: LineageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """只算受影响的登记带补取: 只给挑中的人补取站; 另排的联网刮削没做完, 不记已重跑."""
    await _movie(repo)
    picked, other = await _actor(repo, "甲"), await _actor(repo, "乙")

    async def only_picked(_repo: Repository, actor_ids: Sequence[int]) -> set[int]:
        return {picked} & set(actor_ids)

    monkeypatch.setitem(ACTOR_TARGETS, "R1", only_picked)
    narrowed = replace(_actor_change("R1"), affected_only=True, refetch=("sougouwiki",))
    rerun = _rerun(repo, lineage, narrowed, _actor_change("A1"))
    group = await rerun.queue()
    assert group is not None
    tasks = await repo.find_tasks(group_id=group)
    wanted = {int(t.payload["actor_id"]): t.payload.get("refetch_sites", []) for t in tasks}
    assert wanted == {picked: ["sougouwiki"], other: []}
    await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": picked, "only_sites": ["sougouwiki"]}], priority=-9)
    await _run_actors(repo, group, set())
    await rerun.on_groups([group])
    assert await rerun_rule_ids(lineage) == set()
    for task in await repo.find_tasks(task_types=[TaskType.ACTOR_SCRAPE], statuses=[TaskStatus.QUEUED]):
        claimed = await repo.claim_next_task()
        assert claimed is not None and claimed.id is not None, task
        await repo.complete_task(claimed.id, {})
    await rerun.on_groups([group])
    assert await rerun_rule_ids(lineage) == {"R1", "A1"}


@pytest.mark.asyncio
async def test_refetch_goes_to_an_actor_already_queued_elsewhere(
    repo: Repository, lineage: LineageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """别处排着、不含要补取站的刮削做完 (盖了时间) 后, 补取照样提交; 等待只看会问那个站的任务."""
    await _movie(repo)
    picked = await _actor(repo, "甲")

    async def only_picked(_repo: Repository, actor_ids: Sequence[int]) -> set[int]:
        return {picked} & set(actor_ids)

    monkeypatch.setitem(ACTOR_TARGETS, "R1", only_picked)
    await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": picked, "only_sites": ["javdb"]}], priority=-9)
    assert await repo.actor_ids_fetching(["sougouwiki"]) == set()

    rerun = _rerun(repo, lineage, replace(_actor_change("R1"), affected_only=True, refetch=("sougouwiki",)))
    await rerun.queue()
    assert await rerun_rule_ids(lineage) == set()
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id is not None
    await repo.complete_task(claimed.id, {})
    actor = await repo.get_actor(picked)
    assert actor is not None
    actor.last_scraped_at = datetime.now(UTC)
    await repo.save_actor(actor)

    await rerun.queue()

    queued = await repo.find_tasks(task_types=[TaskType.ACTOR_SCRAPE], statuses=[TaskStatus.QUEUED])
    assert any("sougouwiki" in (t.payload.get("refetch_sites") or []) for t in queued)
    assert await repo.actor_ids_fetching(["sougouwiki"]) == {picked}
