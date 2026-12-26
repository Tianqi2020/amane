"""新建演员的所有入口都在同一写事务里排 ACTOR_SCRAPE; 刮削路径由任务后继排, 不重复; 启动兜底扫描."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlmodel import select

from amane.config import HotSettings
from amane.db.models import (
    Actor,
    FacetKind,
    Metadata,
    MetadataActor,
    NfoFieldReview,
    NfoReviewStatus,
    TaskStatus,
    TaskType,
)
from amane.db.repo_types import WriteMode
from amane.enums import MetadataField
from amane.handlers.actor_enqueue import sweep_unscraped_actors

if TYPE_CHECKING:
    from amane.db.repository import Repository


def _gate(repo: Repository, *, on: bool = True) -> HotSettings:
    hot = HotSettings()
    hot.actor_scraping.auto_scrape = on
    repo.set_actor_scrape_gate(lambda: hot.actor_scraping.auto_scrape)
    return hot


async def _tasks(repo: Repository, *statuses: TaskStatus):
    return await repo.list_tasks(statuses=statuses or None, task_types=(TaskType.ACTOR_SCRAPE,), limit=500)


async def _queued_actor_ids(repo: Repository) -> set[int]:
    return {int(t.payload["actor_id"]) for t in await _tasks(repo, TaskStatus.QUEUED)}


async def _actor_id(repo: Repository, name: str) -> int:
    actor = (await repo.get_actors_by_names([name]))[0]
    assert actor.id is not None
    return actor.id


@pytest.mark.asyncio
async def test_upsert_with_actors_does_not_enqueue(repo: Repository) -> None:
    """刮削路径 (upsert_metadata) 不触发入队: 由刮削任务的后继统一排, 否则同一演员排两次."""
    _gate(repo)
    await repo.upsert_metadata("ABC-000", title="t", actors=["刮削演员"])
    assert await _queued_actor_ids(repo) == set()


@pytest.mark.asyncio
async def test_manual_edit_creating_actor_enqueues_scrape(repo: Repository) -> None:
    _gate(repo)
    meta = await repo.upsert_metadata("ABC-001", title="t")
    assert meta.id is not None
    await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, actors=["月島花"])
    assert await _queued_actor_ids(repo) == {await _actor_id(repo, "月島花")}
    # 演员已存在: 再改不新建、不重复入队.
    await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, actors=["月島花"], title="t2")
    assert len(await _tasks(repo)) == 1


@pytest.mark.asyncio
async def test_review_retry_settle_creating_actor_enqueues_scrape(repo: Repository) -> None:
    _gate(repo)
    meta = await repo.upsert_metadata("ABC-002", title="t")
    assert meta.id is not None
    await repo.replace_nfo_reviews(
        meta.id,
        [
            NfoFieldReview(
                metadata_id=0,
                field=MetadataField.ACTORS,
                status=NfoReviewStatus.PENDING,
                nfo_value=["愛那あい"],
                online_value=["愛那あい"],
            )
        ],
    )
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id, limit=10)
    review_id = rows[0].review.id
    assert review_id is not None
    settled = await repo.settle_nfo_review(
        review_id,
        metadata_id=meta.id,
        status=NfoReviewStatus.LLM,
        choice=None,
        confidence=0.9,
        reason="r",
        updates={"actors": ["愛那あい"]},
    )
    assert settled is not None
    assert await _queued_actor_ids(repo) == {await _actor_id(repo, "愛那あい")}


@pytest.mark.asyncio
async def test_auto_scrape_off_enqueues_nothing(repo: Repository) -> None:
    _gate(repo, on=False)
    meta = await repo.upsert_metadata("ABC-003", title="t")
    assert meta.id is not None
    await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, actors=["月島花"])
    assert await _tasks(repo) == []


@pytest.mark.asyncio
async def test_no_gate_enqueues_nothing(repo: Repository) -> None:
    meta = await repo.upsert_metadata("ABC-004", title="t")
    assert meta.id is not None
    await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, actors=["月島花"])
    assert await _tasks(repo) == []


@pytest.mark.asyncio
async def test_enqueue_failure_fails_the_whole_write(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    """入队与写入同一事务: 入队抛错时演员行也不落库 (不会留下没排上任务的新演员)."""
    _gate(repo)
    meta = await repo.upsert_metadata("ABC-005", title="t")
    assert meta.id is not None

    async def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("enqueue boom")

    monkeypatch.setattr("amane.db.repos.tasks._insert_tasks", boom)
    with pytest.raises(RuntimeError, match="enqueue boom"):
        await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, actors=["月島花"])
    assert await repo.get_actors_by_names(["月島花"]) == []
    assert await _tasks(repo) == []


@pytest.mark.asyncio
async def test_rollback_after_enqueue_removes_the_task(repo: Repository) -> None:
    _gate(repo)
    with pytest.raises(RuntimeError, match="later failure"):
        async with repo._write_session() as session:
            session.add(Actor(name="回滚演员"))
            await session.commit()  # 提交前钩子在这一步排任务; 下面的异常发生在提交之后, 不应影响
            raise RuntimeError("later failure")
    # 提交已完成: 演员与任务都在.
    assert await _queued_actor_ids(repo) == {await _actor_id(repo, "回滚演员")}

    with pytest.raises(RuntimeError, match="before commit"):
        async with repo._write_session() as session:
            session.add(Actor(name="未提交演员"))
            await session.flush()
            raise RuntimeError("before commit")
    assert await repo.get_actors_by_names(["未提交演员"]) == []
    assert len(await _tasks(repo)) == 1


@pytest.mark.asyncio
async def test_already_queued_actor_is_not_enqueued_twice(repo: Repository) -> None:
    _gate(repo)
    async with repo._write_session() as session:
        actor = Actor(name="已排队")
        session.add(actor)
        await session.commit()
        actor_id = actor.id
    assert actor_id is not None
    # 同一 actor_id 的 queued 任务已存在: 再次经入队钩子 (模拟同事务的重复记录) 只复用.
    async with repo._write_session() as session:
        session.info["created_actor_ids"] = {actor_id}
        await session.commit()
    assert len(await _tasks(repo)) == 1


@pytest.mark.asyncio
async def test_undo_merge_recreated_actor_is_enqueued(repo: Repository) -> None:
    """合并撤销重建被并掉的演员 (_restore_source_actors) 也会排任务."""
    from amane.db.models import FacetDedupStatus
    from tests.db.test_facet_dedup_reviews import _draft

    async with repo._write_session() as session:
        main, spaced = Actor(name="三上悠亜"), Actor(name="三上 悠亜")
        session.add_all([main, spaced])
        await session.flush()
        assert main.id is not None and spaced.id is not None
        film = Metadata(number="ACT-1", actors=["三上悠亜", "三上 悠亜"])
        session.add(film)
        await session.flush()
        assert film.id is not None
        session.add_all(
            [
                MetadataActor(metadata_id=film.id, actor_id=main.id, position=0),
                MetadataActor(metadata_id=film.id, actor_id=spaced.id, position=1),
            ]
        )
        await session.commit()
    draft = _draft(FacetKind.ACTOR, ["三上悠亜", "三上 悠亜"])
    merged = await repo.merge_facet_group(
        FacetKind.ACTOR, draft.names, "三上悠亜", review=(draft, FacetDedupStatus.AUTO_MERGED)
    )
    assert merged is not None and merged.review.id is not None
    _gate(repo)  # 撤销前才开: 只看撤销重建出来的演员
    assert await _tasks(repo) == []
    assert await repo.undo_facet_group(merged.review.id) is not None
    async with repo._session() as session:
        recreated = list((await session.exec(select(Actor.id).where(Actor.name == "三上 悠亜"))).all())
    assert len(recreated) == 1
    assert await _queued_actor_ids(repo) == {recreated[0]}


@pytest.mark.asyncio
async def test_startup_sweep_enqueues_actors_without_snapshots_or_tasks(repo: Repository) -> None:
    hot = HotSettings()
    async with repo._write_session() as session:
        session.add_all(
            [
                Actor(name="没快照"),
                Actor(name="只有艺名核对", raw={"sougouwiki": {"name": "x"}}),
                Actor(name="已刮过", raw={"minnano": {"name": "x"}}),
                Actor(name="排过任务"),
            ]
        )
        await session.commit()
    done_id = await _actor_id(repo, "排过任务")
    await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": done_id})

    assert await sweep_unscraped_actors(repo, hot) == 2
    assert await _queued_actor_ids(repo) == {
        done_id,
        await _actor_id(repo, "没快照"),
        await _actor_id(repo, "只有艺名核对"),
    }
    # 开关关着不扫.
    hot.actor_scraping.auto_scrape = False
    assert await sweep_unscraped_actors(repo, hot) == 0


@pytest.mark.asyncio
async def test_sweep_requeues_old_failures_only(repo: Repository) -> None:
    """只有 FAILED 任务的演员: 最后一次失败超过 7 天才重排; 有 DONE / QUEUED 的不排."""
    from amane.db.repo_types import _utcnow
    from amane.handlers.actor_enqueue import FAILED_RETRY_AFTER

    async with repo._write_session() as session:
        session.add_all([Actor(name="旧失败"), Actor(name="新失败"), Actor(name="完成过"), Actor(name="排队中")])
        await session.commit()
    ids = {n: await _actor_id(repo, n) for n in ("旧失败", "新失败", "完成过", "排队中")}
    for name, status, age in (
        ("旧失败", TaskStatus.FAILED, FAILED_RETRY_AFTER + timedelta(days=1)),
        ("新失败", TaskStatus.FAILED, timedelta(days=1)),
        ("完成过", TaskStatus.DONE, timedelta(days=30)),
        ("排队中", TaskStatus.QUEUED, timedelta(0)),
    ):
        task = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": ids[name]})
        async with repo._write_session() as session:
            row = await session.get(type(task), task.id)
            assert row is not None
            row.status = status
            row.finished_at = _utcnow() - age if status is not TaskStatus.QUEUED else None
            session.add(row)
            await session.commit()

    assert await sweep_unscraped_actors(repo, HotSettings()) == 1
    queued = {int(t.payload["actor_id"]) for t in await _tasks(repo, TaskStatus.QUEUED)}
    assert queued == {ids["旧失败"], ids["排队中"]}


@pytest.mark.asyncio
async def test_two_commits_in_one_session_both_enqueue(repo: Repository) -> None:
    _gate(repo)
    async with repo._write_session() as session:
        a = Actor(name="第一次")
        session.add(a)
        await session.commit()
        b = Actor(name="第二次")
        session.add(b)
        await session.commit()
    assert await _queued_actor_ids(repo) == {await _actor_id(repo, "第一次"), await _actor_id(repo, "第二次")}


@pytest.mark.asyncio
async def test_rolled_back_actor_is_not_enqueued(repo: Repository) -> None:
    _gate(repo)
    async with repo._write_session() as session:
        session.add(Actor(name="被回滚"))
        await session.flush()
        await session.rollback()
        session.add(Actor(name="留下的"))
        await session.commit()
    assert await repo.get_actors_by_names(["被回滚"]) == []
    assert await _queued_actor_ids(repo) == {await _actor_id(repo, "留下的")}


@pytest.mark.asyncio
async def test_cancel_during_precommit_flush_still_commits(repo: Repository) -> None:
    """取消落在提交的 flush 阶段: 提交 (含入队) 仍完成, 取消随后才送达 (Q85)."""
    import asyncio

    from sqlalchemy.ext.asyncio import AsyncSession

    _gate(repo)
    in_flush = asyncio.Event()
    release = asyncio.Event()
    real_flush = AsyncSession.flush

    async def slow_flush(self: AsyncSession, *args: object, **kwargs: object) -> None:
        in_flush.set()
        await release.wait()
        await real_flush(self, *args, **kwargs)  # type: ignore[arg-type]

    async def writer() -> None:
        async with repo._write_session() as session:
            session.add(Actor(name="取消中"))
            await session.commit()

    from unittest.mock import patch

    with patch.object(AsyncSession, "flush", slow_flush):
        task = asyncio.create_task(writer())
        await in_flush.wait()
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert await _queued_actor_ids(repo) == {await _actor_id(repo, "取消中")}


@pytest.mark.asyncio
async def test_placeholder_named_actors_are_never_enqueued(repo: Repository) -> None:
    """Q236: 名字是占位符 (``-`` / ``---`` / ``[[]]``) 的演员, 新建入口 / 启动兜底 / 影片后继都不排演员刮削."""
    from amane.handlers.actor_enqueue import actors_needing_scrape

    hot = _gate(repo)
    async with repo._write_session() as session:
        session.add_all([Actor(name="-"), Actor(name="---"), Actor(name="[[]]"), Actor(name="真人")])
        await session.commit()
    real = await _actor_id(repo, "真人")
    assert await _queued_actor_ids(repo) == {real}  # 新建入口 (提交前钩子) 只给真人排, 占位名的没排
    assert await sweep_unscraped_actors(repo, hot) == 0  # 兜底扫描也不排占位名的 (真人已排过)
    actors = await repo.get_actors_by_names(["-", "---", "[[]]", "真人"])
    assert actors_needing_scrape(hot, actors) == [real]
    # 新建入口 (提交前钩子)
    await repo.upsert_metadata("PH-001", actors=["-"])
    await repo.add_actor_alias(real, "别号")  # 任一写事务照常提交
    assert await _queued_actor_ids(repo) == {real}


@pytest.mark.asyncio
async def test_recently_scraped_empty_actor_is_not_requeued_by_film_followups(repo: Repository) -> None:
    """Q234: 所有站都没资料的演员刮完仍没有快照, 7 天内不再被影片后继排一次 (每部带他的影片刮完都排会重复刮几百次); 超过 7 天才可再排."""
    from datetime import UTC, datetime, timedelta

    from amane.handlers.actor_enqueue import FAILED_RETRY_AFTER, actors_needing_scrape

    hot = _gate(repo)
    now = datetime.now(UTC)
    async with repo._write_session() as session:
        session.add_all(
            [
                Actor(name="刚刮过", last_scraped_at=now - timedelta(hours=3)),
                Actor(name="很久前", last_scraped_at=now - FAILED_RETRY_AFTER - timedelta(days=1)),
                Actor(name="没刮过"),
            ]
        )
        await session.commit()
    actors = await repo.get_actors_by_names(["刚刮过", "很久前", "没刮过"])
    ids = {a.name: a.id for a in actors}
    assert sorted(actors_needing_scrape(hot, actors, now=now)) == sorted([ids["很久前"], ids["没刮过"]])  # type: ignore[type-var]


@pytest.mark.asyncio
async def test_startup_sweep_skips_placeholder_named_actors(repo: Repository) -> None:
    """Q236: 开关关着时建出来的占位名演员, 之后开了开关的启动兜底扫描也不给它们排."""
    hot = HotSettings()
    hot.actor_scraping.auto_scrape = True
    async with repo._write_session() as session:  # 没挂开关: 提交前钩子不排
        session.add_all([Actor(name="-"), Actor(name="＊＊＊"), Actor(name="另一个真人")])
        await session.commit()
    assert await sweep_unscraped_actors(repo, hot) == 1
    assert await _queued_actor_ids(repo) == {await _actor_id(repo, "另一个真人")}


@pytest.mark.parametrize(
    ("days", "failed", "queued"),
    [
        pytest.param(3, False, False, id="任务记录清掉了但刚刮过"),
        pytest.param(31, False, True, id="超过期限"),
        pytest.param(8, True, True, id="失败满7天照排"),
    ],
)
@pytest.mark.asyncio
async def test_startup_sweep_skips_recently_scraped(repo: Repository, days: int, failed: bool, queued: bool) -> None:
    at = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=days)
    async with repo._write_session() as session:
        session.add(Actor(name="刮过的人", last_scraped_at=at))
        await session.commit()
    actor_id = await _actor_id(repo, "刮过的人")
    if failed:
        task = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": actor_id})
        async with repo._write_session() as session:
            row = await session.get(type(task), task.id)
            assert row is not None
            row.status, row.finished_at = TaskStatus.FAILED, at
            session.add(row)
            await session.commit()

    assert await sweep_unscraped_actors(repo, HotSettings()) == int(queued)
