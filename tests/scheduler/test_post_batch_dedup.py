"""批量刮削全部结束后自动排分类查重 (台账 Q210): 触发条件、只排一次、不回到被触发的分组."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import delete, event, update
from sqlmodel import col, select

from amane.config import HotSettings
from amane.db.models import FacetKind, Series, Task, TaskGroupKind, TaskStatus, TaskType
from amane.handlers.models import FacetDedupPayload, ScrapePayload
from amane.scheduler.post_batch_dedup import DETERMINISTIC_KINDS, MIN_BATCH_TASKS, PostBatchDedup, chain_after

if TYPE_CHECKING:
    from collections.abc import Sequence

    from amane.db.models import TaskGroup
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

_AUTO_TYPES = {TaskType.FACET_DEDUP, TaskType.ACTOR_DUP_MERGE}
_AUTO_COUNT = 3 + len(DETERMINISTIC_KINDS)
"""导演查重、演员查重、演员站点 id 核对, 加系列 / 制作商 / 发行商 / 标签各一个确定性查重."""


async def _batch(
    repo: Repository, n: int, *, kind: TaskGroupKind = TaskGroupKind.BATCH_SUBMIT
) -> tuple[TaskGroup, list[Task]]:
    group = await repo.create_task_group(kind, "", {})
    tasks = await repo.create_tasks(
        TaskType.SCRAPE, [ScrapePayload(number=f"AUTO-{i}") for i in range(n)], group_id=group.id
    )
    return group, tasks


async def _finish(repo: Repository, tasks: list[Task], *, upto: int | None = None) -> None:
    """按入队顺序认领并完成前 ``upto`` 条 (缺省全部)."""
    for _ in tasks[:upto]:
        claimed = await repo.claim_next_task()
        assert claimed is not None
        assert claimed.id is not None
        await repo.complete_task(claimed.id, {})


async def _auto_tasks(repo: Repository) -> list[Task]:
    return [t for t in await repo.find_tasks() if t.type in _AUTO_TYPES]


def _dedup(repo: Repository, *, enabled: bool = True) -> PostBatchDedup:
    hot = HotSettings()
    hot.facet_dedup.auto_after_batch = enabled
    return PostBatchDedup(repo, lambda: hot)


async def test_finished_batch_queues_director_actor_dedup_and_site_id_merge(repo: Repository) -> None:
    group, tasks = await _batch(repo, MIN_BATCH_TASKS)
    await _finish(repo, tasks)
    assert group.id is not None
    await _dedup(repo).on_groups([group.id])
    queued = await _auto_tasks(repo)
    assert [
        (
            t.type,
            t.payload.get("kind"),
            t.payload.get("name_check"),
            t.payload.get("auto_only_key"),
            t.payload.get("deterministic_only"),
            t.payload.get("dry_run"),
        )
        for t in queued
    ] == [
        # 人名分类只合并比对键相同的 (auto_only_key): 不调大模型, 打码还原与规则候选进待审
        (TaskType.FACET_DEDUP, "director", True, True, False, None),
        (TaskType.FACET_DEDUP, "actor", False, True, False, None),
        (TaskType.ACTOR_DUP_MERGE, None, None, None, None, False),
        # (12-21) 系列 / 制作商 / 发行商 / 标签: 不靠大模型的自动合并照做 (deterministic_only), 原先只能手动查重
        (TaskType.FACET_DEDUP, "series", True, False, True, None),
        (TaskType.FACET_DEDUP, "studio", True, False, True, None),
        (TaskType.FACET_DEDUP, "publisher", True, False, True, None),
        (TaskType.FACET_DEDUP, "tag", True, False, True, None),
    ]
    # 自动查重进「零散任务」组, 不回到被触发的分组 (否则它们做完又触发, 无限循环).
    assert all(t.group_id != group.id for t in queued)
    fresh = await repo.get_task_group(group.id)
    assert fresh is not None
    assert fresh.params["post_dedup"] is True


async def test_each_group_triggers_once(repo: Repository) -> None:
    group, tasks = await _batch(repo, MIN_BATCH_TASKS)
    await _finish(repo, tasks)
    assert group.id is not None
    dedup = _dedup(repo)
    await dedup.on_groups([group.id])
    first = len(await _auto_tasks(repo))
    for task in await _auto_tasks(repo):
        assert task.id is not None
        await repo.delete_task(task.id)
    await dedup.on_groups([group.id])
    assert first == _AUTO_COUNT
    assert await _auto_tasks(repo) == []


async def test_group_still_running_does_not_trigger(repo: Repository) -> None:
    group, tasks = await _batch(repo, MIN_BATCH_TASKS)
    await _finish(repo, tasks, upto=MIN_BATCH_TASKS - 1)
    assert group.id is not None
    await _dedup(repo).on_groups([group.id])
    assert await _auto_tasks(repo) == []
    # 没做完的分组不写标记: 全部做完后仍能触发.
    await _finish(repo, tasks[-1:])
    await _dedup(repo).on_groups([group.id])
    assert len(await _auto_tasks(repo)) == _AUTO_COUNT


async def test_small_group_does_not_trigger(repo: Repository) -> None:
    group, tasks = await _batch(repo, MIN_BATCH_TASKS - 1)
    await _finish(repo, tasks)
    assert group.id is not None
    await _dedup(repo).on_groups([group.id])
    assert await _auto_tasks(repo) == []


async def test_switch_off_does_not_trigger(repo: Repository) -> None:
    group, tasks = await _batch(repo, MIN_BATCH_TASKS)
    await _finish(repo, tasks)
    assert group.id is not None
    await _dedup(repo, enabled=False).on_groups([group.id])
    assert await _auto_tasks(repo) == []
    fresh = await repo.get_task_group(group.id)
    assert fresh is not None
    assert "post_dedup" not in fresh.params


async def test_already_queued_same_task_is_not_duplicated(repo: Repository) -> None:
    first_group, first = await _batch(repo, MIN_BATCH_TASKS)
    await _finish(repo, first)
    second_group, second = await _batch(repo, MIN_BATCH_TASKS)
    await _finish(repo, second)
    assert first_group.id is not None
    assert second_group.id is not None
    dedup = _dedup(repo)
    await dedup.on_groups([first_group.id])
    await dedup.on_groups([second_group.id])
    assert len(await _auto_tasks(repo)) == _AUTO_COUNT
    assert all(t.status == TaskStatus.QUEUED for t in await _auto_tasks(repo))


async def test_loose_group_never_triggers(repo: Repository) -> None:
    tasks = await repo.create_tasks(
        TaskType.SCRAPE, [ScrapePayload(number=f"LOOSE-{i}") for i in range(MIN_BATCH_TASKS)]
    )
    await _finish(repo, tasks)
    assert tasks[0].group_id is not None
    await _dedup(repo).on_groups([tasks[0].group_id])
    assert await _auto_tasks(repo) == []


async def test_held_type_task_in_group_does_not_block_trigger(repo: Repository) -> None:
    """开了自动整理的库: 分组里搁置的 ORGANIZE 永远不会被认领, 不能拿它判「没做完」."""
    group, tasks = await _batch(repo, MIN_BATCH_TASKS)
    await _finish(repo, tasks)
    assert group.id is not None
    await repo.create_tasks(TaskType.ORGANIZE, [ScrapePayload(number="HELD-1")], group_id=group.id)  # pyright: ignore[reportArgumentType]
    plain = _dedup(repo)
    await plain.on_groups([group.id])
    assert await _auto_tasks(repo) == []  # 没搁置时: 还有排队任务, 不触发
    hot = HotSettings()
    hot.worker.held_types = [TaskType.ORGANIZE]
    await PostBatchDedup(repo, lambda: hot).on_groups([group.id])
    assert len(await _auto_tasks(repo)) == _AUTO_COUNT


async def test_actor_scrape_does_not_count_toward_a_batch(repo: Repository) -> None:
    group = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT, "", {})
    tasks = await repo.create_tasks(
        TaskType.ACTOR_SCRAPE,
        [ScrapePayload(number=f"ACT-{i}") for i in range(MIN_BATCH_TASKS)],  # pyright: ignore[reportArgumentType]
        group_id=group.id,
    )
    await _finish(repo, tasks)
    assert group.id is not None
    await _dedup(repo).on_groups([group.id])
    assert await _auto_tasks(repo) == []


async def test_retranslate_group_never_triggers(repo: Repository) -> None:
    group, tasks = await _batch(repo, MIN_BATCH_TASKS, kind=TaskGroupKind.RETRANSLATE)
    await _finish(repo, tasks)
    assert group.id is not None
    await _dedup(repo).on_groups([group.id])
    assert await _auto_tasks(repo) == []


async def test_recompute_group_adopted_scrapes_trigger_once(repo: Repository) -> None:
    """(12-21 审计 P1) 启动自动重算采用出来的离线刮削沿用 RECOMPUTE 组: 做完且够一批时也排确定性查重, 每组只排一次."""
    group = await repo.create_task_group(TaskGroupKind.RECOMPUTE, "", {"source": "rule_rerun"})
    assert group.id is not None
    # 重算本身 (RECOMPUTE 任务) 不算刮削, 也不能让分组「没做完」之后永远挂着: 它做完以后只剩采用后继.
    recompute = await repo.create_tasks(TaskType.RECOMPUTE, [ScrapePayload(number="RC-0")], group_id=group.id)  # pyright: ignore[reportArgumentType]
    await _finish(repo, recompute)
    dedup = _dedup(repo)
    await dedup.on_groups([group.id])
    assert await _auto_tasks(repo) == []  # 还没有采用后继: 不触发
    adopted = await repo.create_tasks(
        TaskType.SCRAPE,
        [ScrapePayload(number=f"RC-{i}", offline=True) for i in range(MIN_BATCH_TASKS)],
        group_id=group.id,
    )
    await dedup.on_groups([group.id])
    assert await _auto_tasks(repo) == []  # 采用后继没做完
    await _finish(repo, adopted)
    await dedup.on_groups([group.id])
    assert len(await _auto_tasks(repo)) == _AUTO_COUNT
    fresh = await repo.get_task_group(group.id)
    assert fresh is not None
    assert fresh.params["post_dedup"] is True
    for task in await _auto_tasks(repo):
        assert task.id is not None
        await repo.delete_task(task.id)
    await dedup.on_groups([group.id])
    assert await _auto_tasks(repo) == []


async def test_recompute_group_without_adoption_never_triggers(repo: Repository) -> None:
    group = await repo.create_task_group(TaskGroupKind.RECOMPUTE, "", {})
    assert group.id is not None
    recompute = await repo.create_tasks(TaskType.RECOMPUTE, [ScrapePayload(number="RC-0")], group_id=group.id)  # pyright: ignore[reportArgumentType]
    await _finish(repo, recompute)
    await _dedup(repo).on_groups([group.id])
    assert await _auto_tasks(repo) == []


async def test_waits_for_running_scrapes_then_triggers_on_next_notification(repo: Repository) -> None:
    """全局还有刮削在排队 / 运行: 不写标记 (分组留着), 下一次任何通知时补上."""
    group, tasks = await _batch(repo, MIN_BATCH_TASKS)
    await _finish(repo, tasks)
    other, other_tasks = await _batch(repo, 1)
    assert group.id is not None
    assert other.id is not None
    dedup = _dedup(repo)
    await dedup.on_groups([group.id])
    assert await _auto_tasks(repo) == []
    fresh = await repo.get_task_group(group.id)
    assert fresh is not None
    assert "post_dedup" not in fresh.params
    await _finish(repo, other_tasks)  # 别的刮削做完了, 它的分组通知到来 (没有别的分组满足条件)
    await dedup.on_groups([other.id])
    assert len(await _auto_tasks(repo)) == _AUTO_COUNT
    fresh = await repo.get_task_group(group.id)
    assert fresh is not None
    assert fresh.params["post_dedup"] is True


async def test_deferred_group_is_marked_in_the_db_and_survives_a_restart(repo: Repository) -> None:
    """推迟的分组把「待查重」标记写进分组参数; 换一个全新的实例 (重启) 启动时扫一遍就补触发, 并去掉标记 (PR 226 遗留)."""
    group, tasks = await _batch(repo, MIN_BATCH_TASKS)
    await _finish(repo, tasks)
    other, other_tasks = await _batch(repo, 1)
    assert group.id is not None
    await _dedup(repo).on_groups([group.id])
    assert await _auto_tasks(repo) == []
    marked = await repo.get_task_group(group.id)
    assert marked is not None
    assert marked.params["post_dedup_pending"] is True and "post_dedup" not in marked.params
    assert await repo.pending_post_dedup_groups() == [group.id]

    # 重启: 内存里什么都没有; 全局还有刮削时启动扫一遍仍不排, 标记保留
    restarted = _dedup(repo)
    await restarted.resume()
    assert await _auto_tasks(repo) == []
    assert await repo.pending_post_dedup_groups() == [group.id]

    await _finish(repo, other_tasks)  # 刮削做完后重启: 启动时补触发
    await _dedup(repo).resume()
    assert len(await _auto_tasks(repo)) == _AUTO_COUNT
    done = await repo.get_task_group(group.id)
    assert done is not None
    assert done.params == {"post_dedup": True}  # 待查重标记已去掉, 只留已排过的标记
    assert await repo.pending_post_dedup_groups() == []
    del other


async def test_pending_mark_is_ignored_when_the_switch_is_off(repo: Repository) -> None:
    group, tasks = await _batch(repo, MIN_BATCH_TASKS)
    await _finish(repo, tasks)
    await _batch(repo, 1)
    assert group.id is not None
    await _dedup(repo).on_groups([group.id])
    await _dedup(repo, enabled=False).resume()
    assert await _auto_tasks(repo) == []


async def test_pending_mark_is_cleared_when_the_group_stops_qualifying(repo: Repository) -> None:
    """分组先因全局还有刮削而推迟 (写了标记), 之后又有任务排进该分组: 既不满足也不是只差全局刮削 -> 去掉旧标记."""
    group, tasks = await _batch(repo, MIN_BATCH_TASKS)
    await _finish(repo, tasks)
    await _batch(repo, 1)  # 别的分组的刮削还在排队: 全局忙
    assert group.id is not None
    await _dedup(repo).on_groups([group.id])
    assert await repo.pending_post_dedup_groups() == [group.id]
    await repo.create_tasks(TaskType.SCRAPE, [ScrapePayload(number="AUTO-LATE")], group_id=group.id)
    await _dedup(repo).on_groups([group.id])
    assert await repo.pending_post_dedup_groups() == []
    fresh = await repo.get_task_group(group.id)
    assert fresh is not None
    assert "post_dedup_pending" not in fresh.params and "post_dedup" not in fresh.params


async def test_pending_group_scan_is_limited_newest_first(repo: Repository) -> None:
    ids: list[int] = []
    for _ in range(3):
        group, tasks = await _batch(repo, MIN_BATCH_TASKS)
        await _finish(repo, tasks)
        assert group.id is not None
        ids.append(group.id)
    await _batch(repo, 1)
    for gid in ids:
        await _dedup(repo).on_groups([gid])
    assert await repo.pending_post_dedup_groups(limit=2) == [ids[2], ids[1]]


async def _new_series(repo: Repository, number: str, series: str) -> None:
    await repo.upsert_metadata(number, series=series)


async def test_kinds_already_checked_after_the_batch_are_not_checked_again(repo: Repository) -> None:
    """这批刮削做完之后已经有同类查重排上 / 查过 (规则重跑的分类步骤): 不再各查一遍; 只补没人查的."""
    group, tasks = await _batch(repo, MIN_BATCH_TASKS)
    await _finish(repo, tasks)
    others = [
        FacetDedupPayload(kind=FacetKind.SERIES, deterministic_only=True),
        FacetDedupPayload(kind=FacetKind.DIRECTOR, name_check=False, auto_only_key=True),
        FacetDedupPayload(kind=FacetKind.TAG, deterministic_only=True),
    ]
    rerun = await repo.create_tasks(TaskType.FACET_DEDUP, others)
    done, failed = await repo.claim_next_task(), await repo.claim_next_task()
    assert done is not None and done.id is not None and failed is not None and failed.id is not None
    await repo.complete_task(done.id, {})
    await repo.fail_task(failed.id, error="x")  # 没查成的不算
    assert group.id is not None
    await _dedup(repo).on_groups([group.id])
    known = {t.id for t in rerun}
    added = {(t.type, t.payload.get("kind")) for t in await _auto_tasks(repo) if t.id not in known}
    checked = {(t.type, t.payload.get("kind")) for t in rerun if t.id != failed.id}
    everything = {(t, p.get("kind")) for t, p in _dedup(repo).wanted()}
    assert added == everything - checked


async def test_waits_for_the_rule_rerun_chain_and_then_only_adds_what_it_left(repo: Repository) -> None:
    """规则重跑还没走完 (演员、分类还在后面): 批量查重与兜底查重都先等, 标记写在库里; 走完了再补."""
    group, tasks = await _batch(repo, MIN_BATCH_TASKS)
    await _finish(repo, tasks)
    await _new_series(repo, "AAA-001", "虚構系列甲")
    chain = [True]

    async def underway() -> bool:
        return chain[0]

    hot = HotSettings()
    dedup = PostBatchDedup(repo, lambda: hot, underway)
    assert group.id is not None
    await dedup.on_groups([group.id])
    assert await _auto_tasks(repo) == [] and await repo.pending_post_dedup_groups() == [group.id]
    chain[0] = False
    await dedup.on_groups([])
    assert len(await _auto_tasks(repo)) == _AUTO_COUNT
    assert await repo.pending_post_dedup_groups() == []


async def test_nothing_is_queued_while_shutting_down_but_the_batch_is_remembered(repo: Repository) -> None:
    """关闭时被取消的任务也会发分组通知: 不接着往下排, 够一批的记成待查重, 启动时补."""
    group, tasks = await _batch(repo, MIN_BATCH_TASKS)
    await _finish(repo, tasks)
    assert group.id is not None
    dedup = _dedup(repo)
    refreshed: list[int] = []
    closing = [True]

    async def refresh(group_ids: Sequence[int]) -> None:
        refreshed.extend(group_ids)

    settled = chain_after(refresh, dedup.on_groups, closing=lambda: closing[0], on_closing=dedup.defer)
    await settled([group.id])
    assert refreshed == [group.id]
    assert await _auto_tasks(repo) == [] and await repo.pending_post_dedup_groups() == [group.id]
    closing[0] = False
    await dedup.resume()
    assert len(await _auto_tasks(repo)) == _AUTO_COUNT


async def test_a_dedup_from_before_the_batch_finished_does_not_count(repo: Repository) -> None:
    group, tasks = await _batch(repo, MIN_BATCH_TASKS)
    (early,) = await repo.create_tasks(
        TaskType.FACET_DEDUP, [FacetDedupPayload(kind=FacetKind.SERIES, deterministic_only=True)], priority=5
    )
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == early.id and early.id is not None
    await repo.complete_task(early.id, {})
    await _finish(repo, tasks)
    assert group.id is not None
    await _dedup(repo).on_groups([group.id])
    assert len(await _auto_tasks(repo)) == _AUTO_COUNT + 1


async def _ago(repo: Repository, task_id: int, **delta: float) -> None:
    """把一条查重任务的创建 / 开始时刻往前挪."""
    at = datetime.now(UTC) - timedelta(**delta)
    async with repo._write_session() as session:
        await session.exec(update(Task).where(col(Task.id) == task_id).values(created_at=at, started_at=at))
        await session.commit()


async def _sweep_and_finish(repo: Repository) -> list[Task]:
    """兜底查重排一次并做完, 返回排的任务."""
    ids = await _dedup(repo).sweep_idle()
    tasks = [t for t in await _auto_tasks(repo) if t.id in ids]
    await _finish(repo, tasks)
    return tasks


@pytest.mark.asyncio
async def test_idle_sweep_queues_dedup_only_for_kinds_with_new_entities(repo: Repository) -> None:
    """(12-21 审计 P3) 零散刮削新建了系列实体: 空闲时只排系列的确定性查重; 查过之后没有新实体就不再排."""
    assert await _dedup(repo).sweep_idle() == []  # 空库
    await _new_series(repo, "AAA-001", "虚構系列甲")
    (task,) = await _sweep_and_finish(repo)
    assert (task.type, task.payload.get("kind"), task.payload.get("deterministic_only")) == (
        TaskType.FACET_DEDUP,
        "series",
        True,
    )
    assert task.id is not None
    async with repo._write_session() as session:  # 冷却过了, 但系列是查重开始之前建的
        await session.exec(update(Series).values(created_at=datetime.now(UTC) - timedelta(hours=3)))
        await session.commit()
    await _ago(repo, task.id, hours=2)
    assert await _dedup(repo).sweep_idle() == []


@pytest.mark.asyncio
async def test_idle_sweep_notices_a_new_entity_that_reuses_the_highest_id(repo: Repository) -> None:
    """(整批审查 建议改 3) 合并删掉了 id 最大的实体, SQLite 会把那个 id 再发给下一个新建的: 看建立时间, 不看最大 id.
    判断全在库里: 每次都是新的实例 (改设置重建 worker、重启), 不靠内存里的基线."""
    await _new_series(repo, "AAA-001", "虚構系列甲")
    (task,) = await _sweep_and_finish(repo)
    assert task.id is not None
    await _ago(repo, task.id, hours=2)
    async with repo._write_session() as session:
        old = (await session.exec(select(Series))).one()
        old_id = old.id
        await session.exec(delete(Series))
        session.add(Series(id=old_id, name="虚構系列乙"))
        await session.commit()
    assert len(await _dedup(repo).sweep_idle()) == 1


@pytest.mark.asyncio
async def test_idle_sweep_waits_for_running_scrapes_has_a_cooldown_and_never_duplicates(repo: Repository) -> None:
    await _new_series(repo, "AAA-001", "虚構系列甲")
    busy = await repo.create_tasks(TaskType.SCRAPE, [ScrapePayload(number="BUSY-1")])
    assert await _dedup(repo).sweep_idle() == []  # 刮削还在跑: 先不查
    await _finish(repo, busy)
    (first,) = await _dedup(repo).sweep_idle()
    await _new_series(repo, "AAA-002", "虚構系列乙")
    assert await _dedup(repo).sweep_idle() == []  # 冷却中 (换了实例也认)
    await _ago(repo, first, hours=2)
    assert await _dedup(repo).sweep_idle() == []  # 上一条同载荷的查重还在排队: 不重复排
    assert len(await _auto_tasks(repo)) == 1


@pytest.mark.asyncio
async def test_idle_sweep_runs_again_after_an_interrupted_dedup(repo: Repository) -> None:
    """查重被重启打断 (标失败): 那次不算查过, 冷却过后再排."""
    await _new_series(repo, "AAA-001", "虚構系列甲")
    (first,) = await _dedup(repo).sweep_idle()
    assert await repo.claim_next_task() is not None
    await repo.fail_task(first, error="重启")
    assert await _dedup(repo).sweep_idle() == []
    await _ago(repo, first, hours=2)
    assert len(await _dedup(repo).sweep_idle()) == 1


@pytest.mark.asyncio
async def test_idle_sweep_respects_the_switch(repo: Repository) -> None:
    dedup = _dedup(repo, enabled=False)
    await dedup.sweep_idle()
    await _new_series(repo, "AAA-001", "虚構系列甲")
    assert await dedup.sweep_idle() == []
    assert await _auto_tasks(repo) == []


async def test_busy_check_skips_the_type_index(repo: Repository) -> None:
    """(fork, Q44) 「全局还有没有刮削在跑」按状态找: 按类型找要扫过全部刮削历史, 而每个任务做完都查一次."""
    statements: list[str] = []
    group, tasks = await _batch(repo, MIN_BATCH_TASKS)
    await _finish(repo, tasks)
    assert group.id is not None

    def on(conn: object, cursor: object, statement: str, *_: object) -> None:
        statements.append(statement)

    event.listen(repo._engine.sync_engine, "before_cursor_execute", on)
    await _dedup(repo).on_groups([group.id])
    busy = [s for s in statements if re.search(r"tasks\.type\)? IN \(\?, \?\)\s+AND tasks\.status IN", s)]
    assert busy
    assert all("(+ tasks.type)" in s for s in busy)
