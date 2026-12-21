"""(fork, 12-21 审计 P2) 分类规则登记的自动重跑: 启动时排一组不调模型的任务, 全部做完才记已重跑, 与影片重算互斥."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.db.models import Metadata, TaskGroupKind, TaskStatus, TaskType
from amane.handlers.facet_rule_rerun import FacetRuleRerun, plan_tasks
from amane.handlers.models import RecomputePayload
from amane.lineage.recompute import needs_model_movie_ids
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


async def _actor(repo: Repository, name: str = "虚构演员") -> int:
    from amane.db.models import Actor

    async with repo._write_session() as session:
        row = Actor(name=name)
        session.add(row)
        await session.commit()
        await session.refresh(row)
        assert row.id is not None
        return row.id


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
    assert await rerun.queue() is None  # 影片登记还没重跑 (启动时 queue_rule_rerun 先排): 演员与分类都等
    assert await repo.count_tasks(task_types=[TaskType.ACTOR_SCRAPE, TaskType.FACET_DEDUP]) == 0
    await mark_rerun(lineage, ["M1"], run_id="r", task_id=None)
    actor_group = await rerun.queue()
    assert actor_group is not None
    tasks = await repo.find_tasks(group_id=actor_group)
    assert [t.type for t in tasks] == [TaskType.ACTOR_SCRAPE] and tasks[0].payload["offline"] is True
    assert await rerun.queue() is None  # 演员没跑完: 分类等
    assert await repo.count_tasks(task_types=[TaskType.FACET_DEDUP]) == 0
    await _finish_all(repo, actor_group)
    await rerun.on_groups([actor_group])
    assert await rerun_rule_ids(lineage) == {"M1", "A1"}
    facet_tasks = await repo.find_tasks(task_types=[TaskType.FACET_DEDUP])
    assert len(facet_tasks) == 6  # 演员记完后接着排分类


@pytest.mark.asyncio
async def test_failed_actor_group_blocks_facets_this_run_and_is_not_requeued(
    repo: Repository, lineage: LineageStore
) -> None:
    await _movie(repo)
    await _actor(repo)
    rerun = _rerun(repo, lineage, _actor_change("A1"), _facet("F1", "dedup"))
    group = await rerun.queue()
    assert group is not None
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id is not None
    await repo.fail_task(claimed.id, error="boom")
    await rerun.on_groups([group])
    assert await rerun_rule_ids(lineage) == set()
    assert await repo.count_tasks(task_types=[TaskType.ACTOR_SCRAPE]) == 1  # 不在同一次运行里反复重排
    assert await repo.count_tasks(task_types=[TaskType.FACET_DEDUP]) == 0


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
