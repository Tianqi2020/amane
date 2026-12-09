"""新建演员的入口 (审核重试、手动改演员) 都会排 ACTOR_SCRAPE; 刮削路径由任务后继排, 不重复."""

from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.models import NfoFieldReview, NfoReviewStatus, TaskStatus, TaskType
from amane.db.repo_types import WriteMode
from amane.enums import MetadataField
from amane.handlers.actor_enqueue import make_actor_created_hook

if TYPE_CHECKING:
    from amane.db.repository import Repository


def _hook(repo: "Repository", hot: HotSettings) -> None:
    repo.set_actor_created_hook(make_actor_created_hook(repo, lambda: hot))


async def _queued_actor_ids(repo: "Repository") -> set[int]:
    tasks = await repo.list_tasks(statuses=(TaskStatus.QUEUED,), task_types=(TaskType.ACTOR_SCRAPE,), limit=100)
    return {int(t.payload["actor_id"]) for t in tasks}


@pytest.mark.asyncio
async def test_manual_edit_creating_actor_enqueues_scrape(repo: "Repository") -> None:
    _hook(repo, HotSettings())
    meta = await repo.upsert_metadata("ABC-001", title="t")  # 刮削路径: 不由钩子入队
    assert meta.id is not None
    assert await _queued_actor_ids(repo) == set()
    await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, actors=["月島花"])
    actor = (await repo.get_actors_by_names(["月島花"]))[0]
    assert await _queued_actor_ids(repo) == {actor.id}
    # 再改一次 (演员已存在) 不再新建, 不重复入队.
    await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, actors=["月島花"], title="t2")
    assert len(await repo.list_tasks(task_types=(TaskType.ACTOR_SCRAPE,), limit=100)) == 1


@pytest.mark.asyncio
async def test_review_retry_settle_creating_actor_enqueues_scrape(repo: "Repository") -> None:
    _hook(repo, HotSettings())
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
    actor = (await repo.get_actors_by_names(["愛那あい"]))[0]
    assert await _queued_actor_ids(repo) == {actor.id}


@pytest.mark.asyncio
async def test_auto_scrape_off_enqueues_nothing(repo: "Repository") -> None:
    hot = HotSettings()
    hot.actor_scraping.auto_scrape = False
    _hook(repo, hot)
    meta = await repo.upsert_metadata("ABC-003", title="t")
    assert meta.id is not None
    await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, actors=["月島花"])
    assert await _queued_actor_ids(repo) == set()
