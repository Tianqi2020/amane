"""新建演员的所有入口都在同一写事务里排 ACTOR_SCRAPE; 刮削路径由任务后继排, 不重复; 启动兜底扫描."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select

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
        recreated = (await session.exec(select(Actor.id).where(Actor.name == "三上 悠亜"))).scalars().all()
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
