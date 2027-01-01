"""(fork, Q592) 撤销演员资料来源的「是同一人」: 合并任务真跑过之后撤销并按缓存重算, 演员资料回到确认前."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from sqlmodel import col, update

from amane.config import ActorScrapingConfig, HotSettings
from amane.crawlers.actor import ActorMetadata
from amane.db.models import (
    ActorFieldReview,
    ActorFieldReviewStatus,
    FacetKind,
    ReviewSuggestionKind,
    TaskStatus,
    TaskType,
)
from amane.db.repos.review_suggestions import SuggestionDraft
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload

if TYPE_CHECKING:
    from collections.abc import Iterable

    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


class _Crawler:
    def __init__(self, meta: ActorMetadata) -> None:
        self._meta = meta

    async def fetch(self, name: str) -> ActorMetadata:
        return self._meta


class _Factory:
    async def get_actor_crawlers(self, names: Iterable[str]) -> dict[str, _Crawler]:
        page = ActorMetadata(name="丙丁", aliases=["甲旧名"], height=160, birthday="1999-03-04", overview="页面简介")
        return {n: _Crawler(page) for n in names if n == str(SiteName.MINNANO)}


async def _run(repo: Repository, payload: ActorScrapePayload) -> None:
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.MINNANO], image_sites=[], download_images=False, javdb_mode="always"
        )
    )
    handler = ActorScrapeHandler(repo, _Factory(), AsyncMock(), hot, web_client=None)
    result = await handler.handle(payload)
    assert result.success, result.error


async def _state(repo: Repository, actor_id: int) -> dict[str, Any]:
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    kept = actor.model_dump(exclude={"updated_at", "last_scraped_at", "raw", "operator"})
    return {"actor": kept, "aliases": sorted(await repo.get_actor_aliases(actor_id))}


async def _held_actor(repo: Repository) -> tuple[int, int]:
    for number in ("AAA-001", "AAA-002", "AAA-003"):
        await repo.upsert_metadata(number=number, actors=["甲"], release="2020-03-01")
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor = await repo.get_actor(next(a.id for a in actors if a.name == "甲" and a.id is not None))
    assert actor is not None and actor.id is not None
    actor.gender = ActorGender.FEMALE
    await repo.save_actor(actor)
    await _run(repo, ActorScrapePayload(actor_id=actor.id, use_cache=set()))
    [review] = [r for r in await repo.list_actor_field_reviews(actor_id=actor.id) if r.field == "source:minnano"]
    assert review.id is not None
    return actor.id, review.id


async def _queued(repo: Repository, *, offline: bool) -> ActorScrapePayload:
    tasks = await repo.list_tasks(task_types=[TaskType.ACTOR_SCRAPE])
    [task] = [t for t in tasks if t.status == TaskStatus.QUEUED and bool(t.payload.get("offline")) is offline]
    assert task.id is not None
    assert await repo.delete_task(task.id)  # 下面直接跑处理器
    return ActorScrapePayload.model_validate(task.payload)


@pytest.mark.parametrize("how", ["batch", "single", "merged"])
async def test_undone_adoption_rolls_back_the_merged_profile(
    client: AsyncClient, repo: Repository, stop_worker: None, how: str
) -> None:
    actor_id, review_id = await _held_actor(repo)
    if how == "batch":  # 批量确认只收待处理的行
        async with repo._write_session() as session:
            await session.exec(
                update(ActorFieldReview)
                .where(col(ActorFieldReview.id) == review_id)
                .values(status=ActorFieldReviewStatus.PENDING, resolution=None)
            )
            await session.commit()
    if how == "merged":  # 已经排着一条普通的刮削: 确认排的那条并进去, 批次号要跟着
        await repo.create_task(TaskType.ACTOR_SCRAPE, ActorScrapePayload(actor_id=actor_id))
    before = await _state(repo, actor_id)
    assert before["actor"]["height"] is None and before["aliases"] == []

    if how == "batch":
        await repo.put_review_suggestions(
            ReviewSuggestionKind.ACTOR_SOURCE,
            [SuggestionDraft(actor_id, "source:minnano", "same", 0.95, "r")],
        )
        [item] = (await client.get("review-suggestions/actor_source/batch")).json()["items"]
        response = await client.post(
            "review-suggestions/actor_source/batch-confirm",
            json={"items": [{"ref_id": item["ref_id"], "choice": item["choice"]}]},
        )
        assert len(response.json()["done"]) == 1, response.text
        batch = response.headers["x-undo-batch"]
    else:
        assert (await client.post(f"reviews/actor-field/{review_id}/adopt")).status_code == 200
    [task] = [t for t in await repo.list_tasks(task_types=[TaskType.ACTOR_SCRAPE]) if t.status == TaskStatus.QUEUED]
    assert task.payload.get("undo_batch")
    await _run(repo, await _queued(repo, offline=False))
    merged = await _state(repo, actor_id)
    assert merged["actor"]["height"] == 160 and "甲旧名" in merged["aliases"]

    if how == "batch":
        undone = await client.post(f"undo/batch/{batch}/restore")
    else:
        records, _ = await repo.list_undo_records(kind="review_actor")
        record = records[-1]  # 新的在前: 最早那条是确认本身
        undone = await client.post(f"undo/{record.id}/restore")
    assert undone.status_code == 200, undone.text
    # 合并任务重新核过身份, 只有核对时间这一列「之后又改过」
    assert {s["column"] for s in undone.json()["skipped"]} <= {"assessed_at"}, undone.text
    assert undone.json()["missing"] == [], undone.text
    await _run(repo, await _queued(repo, offline=True))

    assert await _state(repo, actor_id) == before
