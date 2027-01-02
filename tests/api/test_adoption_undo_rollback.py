"""(fork, Q592) 撤销演员资料来源的「是同一人」: 合并任务真跑过之后撤销并按缓存重算, 演员资料回到确认前.

并进来的别名按演员查「还没放回的确认」记下 (``facets._recording_aliases``), 不靠任务载荷带批次号: 哪条任务来并、
同一批有几位、确认被挡下、先后两次确认, 都要撤得回.
"""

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
    Task,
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

SECOND = SiteName.XSLIST
"""两个站先后确认的用例里的第二个站."""


class _Crawler:
    def __init__(self, site: str) -> None:
        self._site = site

    async def fetch(self, name: str) -> ActorMetadata:
        page = _PAGE_NAMES.get(name, "丙丁")  # 页面主名与库里的演员都不同: 没有作品证据, 留作来源待审
        if self._site == SECOND:  # 主名与 minnano 页不同: 不借已确认的那一页的主名放行, 只靠自己的确认
            return ActorMetadata(name="庚辛", aliases=[f"{name}别名二"])
        return ActorMetadata(name=page, aliases=[f"{name}旧名"], height=160, birthday="1999-03-04", overview="页面简介")


_PAGE_NAMES = {"甲": "丙丁", "乙": "戊己"}


class _Factory:
    async def get_actor_crawlers(self, names: Iterable[str]) -> dict[str, _Crawler]:
        return {n: _Crawler(n) for n in names if n in (SiteName.MINNANO, SECOND)}


async def _run(repo: Repository, payload: ActorScrapePayload, *, two_sites: bool = False) -> None:
    sites = [SiteName.MINNANO, SECOND] if two_sites else [SiteName.MINNANO]
    hot = HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=sites, image_sites=[], download_images=False, javdb_mode="always"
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


async def _held_actor(repo: Repository, name: str = "甲", prefix: str = "AAA", *, two_sites: bool = False) -> int:
    """建一位演员并联网刮一次: 假页面的作品与库里零重合, 站点留作「来源待审」."""
    for n in (1, 2, 3):
        await repo.upsert_metadata(number=f"{prefix}-00{n}", actors=[name], release="2020-03-01")
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor = await repo.get_actor(next(a.id for a in actors if a.name == name and a.id is not None))
    assert actor is not None and actor.id is not None
    actor.gender = ActorGender.FEMALE
    await repo.save_actor(actor)
    await _run(repo, ActorScrapePayload(actor_id=actor.id, use_cache=set()), two_sites=two_sites)
    return actor.id


async def _review(repo: Repository, actor_id: int, site: str = SiteName.MINNANO) -> int:
    [review] = [r for r in await repo.list_actor_field_reviews(actor_id=actor_id) if r.field == f"source:{site}"]
    assert review.id is not None
    return review.id


async def _set_review(repo: Repository, review_id: int, **values: object) -> None:
    async with repo._write_session() as session:
        await session.exec(update(ActorFieldReview).where(col(ActorFieldReview.id) == review_id).values(**values))
        await session.commit()


async def _take(repo: Repository, actor_id: int, *, offline: bool) -> ActorScrapePayload:
    """取出排着的那条演员刮削 (下面直接跑处理器)."""
    tasks = await repo.list_tasks(task_types=[TaskType.ACTOR_SCRAPE])
    [task] = [
        t
        for t in tasks
        if t.status == TaskStatus.QUEUED
        and t.payload.get("actor_id") == actor_id
        and bool(t.payload.get("offline")) is offline
    ]
    assert task.id is not None
    assert await repo.delete_task(task.id)
    return ActorScrapePayload.model_validate(task.payload)


async def _batch_confirm(client: AsyncClient, repo: Repository, actor_ids: list[int]) -> str:
    """建议批量确认「是同一人」(只收待处理的行), 返回这一批的批次号."""
    for actor_id in actor_ids:
        await _set_review(repo, await _review(repo, actor_id), status=ActorFieldReviewStatus.PENDING, resolution=None)
    await repo.put_review_suggestions(
        ReviewSuggestionKind.ACTOR_SOURCE,
        [SuggestionDraft(actor_id, "source:minnano", "same", 0.95, "r") for actor_id in actor_ids],
    )
    items = (await client.get("review-suggestions/actor_source/batch")).json()["items"]
    response = await client.post(
        "review-suggestions/actor_source/batch-confirm",
        json={"items": [{"ref_id": item["ref_id"], "choice": item["choice"]} for item in items]},
    )
    assert len(response.json()["done"]) == len(actor_ids), response.text
    return response.headers["x-undo-batch"]


async def _adoption_id(repo: Repository, actor_id: int, site: str = SiteName.MINNANO) -> int:
    records, _ = await repo.list_undo_records(kind="review_actor", entity_id=actor_id, limit=200)
    [record] = [r for r in records if r.action == "adopt" and r.title.endswith(site) and r.restored_at is None]
    assert record.id is not None
    return record.id


async def _undo(client: AsyncClient, repo: Repository, actor_id: int, site: str = SiteName.MINNANO) -> dict[str, Any]:
    """界面上点那一条「是同一人」的「放回」."""
    response = await client.post(f"undo/{await _adoption_id(repo, actor_id, site)}/restore")
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("how", ["batch", "single", "merged", "offline_first", "only_sites"])
async def test_undone_adoption_rolls_back_the_merged_profile(
    client: AsyncClient, repo: Repository, stop_worker: None, how: str
) -> None:
    """确认排的合并由哪条任务来跑都一样记: 并进排着的普通刮削、别的任务 (离线重算) 先跑先并、排着的补抓被换成完整刮削."""
    actor_id = await _held_actor(repo)
    review_id = await _review(repo, actor_id)
    if how == "merged":  # 已经排着一条普通的刮削: 确认排的那条并进去
        await repo.create_task(TaskType.ACTOR_SCRAPE, ActorScrapePayload(actor_id=actor_id))
    if how == "only_sites":  # 已经排着一条只补 minnano 的补抓: 被确认排的完整刮削换掉载荷
        await repo.create_task(TaskType.ACTOR_SCRAPE, ActorScrapePayload(actor_id=actor_id, only_sites=["minnano"]))
    before = await _state(repo, actor_id)
    assert before["actor"]["height"] is None and before["aliases"] == []

    if how == "batch":
        batch = await _batch_confirm(client, repo, [actor_id])
    else:
        assert (await client.post(f"reviews/actor-field/{review_id}/adopt")).status_code == 200
    queued = [t for t in await repo.list_tasks(task_types=[TaskType.ACTOR_SCRAPE]) if t.status == TaskStatus.QUEUED]
    assert all("undo_batch" not in t.payload for t in queued)  # 载荷里不再带批次号
    if how == "offline_first":  # 确认排的合并还没跑, 别的任务 (另一位的改动连带的离线重算等) 先跑、先把别名并进来
        await _run(repo, ActorScrapePayload(actor_id=actor_id, offline=True, no_organize=True))
        assert "甲旧名" in (await _state(repo, actor_id))["aliases"]
    await _run(repo, await _take(repo, actor_id, offline=False))
    merged = await _state(repo, actor_id)
    assert merged["actor"]["height"] == 160 and "甲旧名" in merged["aliases"]

    undone = (
        (await client.post(f"undo/batch/{batch}/restore")).json()
        if how == "batch"
        else await _undo(client, repo, actor_id)
    )
    # 合并任务重新核过身份, 只有核对时间这一列「之后又改过」
    assert {s["column"] for s in undone["skipped"]} <= {"assessed_at"}, undone
    assert undone["missing"] == [], undone
    await _run(repo, await _take(repo, actor_id, offline=True))

    assert await _state(repo, actor_id) == before


async def test_undoing_one_actor_of_a_batch_keeps_recording_the_others(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """建议批量确认把两位记在同一批: 只放回其中一位, 另一位之后才跑的合并照样记下, 之后照样撤得回."""
    first = await _held_actor(repo, "甲", "AAA")
    second = await _held_actor(repo, "乙", "BBB")
    before = {actor_id: await _state(repo, actor_id) for actor_id in (first, second)}
    await _batch_confirm(client, repo, [first, second])

    await _run(repo, await _take(repo, first, offline=False))
    await _undo(client, repo, first)  # 乙的合并这时还排着
    await _run(repo, await _take(repo, first, offline=True))
    await _run(repo, await _take(repo, second, offline=False))
    assert "乙旧名" in (await _state(repo, second))["aliases"]

    await _undo(client, repo, second)
    await _run(repo, await _take(repo, second, offline=True))
    assert await _state(repo, first) == before[first]
    assert await _state(repo, second) == before[second]


@pytest.mark.parametrize("merged_first", [False, True])
async def test_blocked_adoption_restore_leaves_the_aliases_and_keeps_recording(
    client: AsyncClient, repo: Repository, stop_worker: None, merged_first: bool
) -> None:
    """确认那条被挡下 (审核行之后又改过) 时: 已并进的别名不退, 之后才跑的合并照样记; 挡的原因没了再放回, 一起退干净."""
    actor_id = await _held_actor(repo)
    review_id = await _review(repo, actor_id)
    before = await _state(repo, actor_id)
    assert (await client.post(f"reviews/actor-field/{review_id}/adopt")).status_code == 200
    if merged_first:
        await _run(repo, await _take(repo, actor_id, offline=False))
    await _set_review(repo, review_id, resolution="kept")  # 挡下: 确认写进去的结论之后又改过

    blocked = await _undo(client, repo, actor_id)
    assert blocked["skipped"] and any("没有退回" in note for note in blocked["notes"]), blocked
    if merged_first:
        assert "甲旧名" in (await _state(repo, actor_id))["aliases"]  # 确认还在: 别名不退
    else:
        await _run(repo, await _take(repo, actor_id, offline=False))

    await _set_review(repo, review_id, resolution="adopted")
    undone = await _undo(client, repo, actor_id)
    assert undone["missing"] == [], undone
    await _run(repo, await _take(repo, actor_id, offline=True))
    assert await _state(repo, actor_id) == before


async def test_adoption_is_not_restored_while_the_actor_is_being_scraped(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """演员刮削在跑时不放回确认: 它开跑时读的判定里这个站还是采用的, 跑完会把采用写回去、并进别名 (撤销就白做了)."""
    actor_id = await _held_actor(repo)
    review_id = await _review(repo, actor_id)
    before = await _state(repo, actor_id)
    assert (await client.post(f"reviews/actor-field/{review_id}/adopt")).status_code == 200
    running = await repo.claim_next_task(only_types=[TaskType.ACTOR_SCRAPE])
    assert running is not None and running.payload["actor_id"] == actor_id
    adoption = await _adoption_id(repo, actor_id)

    refused = await client.post(f"undo/{adoption}/restore")
    assert refused.status_code == 409 and "正在刮削" in refused.json()["detail"], refused.text
    [record] = [r for r in (await repo.list_undo_records(kind="review_actor"))[0] if r.id == adoption]
    assert record.restored_at is None and record.batch
    whole = (await client.post(f"undo/batch/{record.batch}/restore")).json()
    assert any("正在刮削" in note for note in whole["notes"]), whole

    assert running.id is not None
    await _run(repo, ActorScrapePayload.model_validate(running.payload))
    async with repo._write_session() as session:
        await session.exec(update(Task).where(col(Task.id) == running.id).values(status=TaskStatus.DONE))
        await session.commit()
    await _undo(client, repo, actor_id)
    await _run(repo, await _take(repo, actor_id, offline=True))
    assert await _state(repo, actor_id) == before


@pytest.mark.parametrize("older_first", [True, False])
async def test_two_adoptions_of_one_actor_undo_in_either_order(
    client: AsyncClient, repo: Repository, stop_worker: None, older_first: bool
) -> None:
    """同一位演员先后确认两个站 (两个批次): 第二次合并改过别名以后, 先撤哪一个都撤得回, 另一个站的别名由重算补回."""
    actor_id = await _held_actor(repo, two_sites=True)
    before = await _state(repo, actor_id)
    for site in (SiteName.MINNANO, SECOND):
        review_id = await _review(repo, actor_id, site)
        # 第一次合并的重算会把另一个站的待审结掉 (不再冲突): 当作之后又提了出来
        await _set_review(repo, review_id, status=ActorFieldReviewStatus.PENDING, resolution=None)
        response = await client.post(f"reviews/actor-field/{review_id}/adopt")
        assert response.status_code == 200, response.text
        await _run(repo, await _take(repo, actor_id, offline=False), two_sites=True)
    assert {"甲旧名", "甲别名二"} <= set((await _state(repo, actor_id))["aliases"])

    first, then = (SiteName.MINNANO, SECOND) if older_first else (SECOND, SiteName.MINNANO)
    await _undo(client, repo, actor_id, first)
    await _run(repo, await _take(repo, actor_id, offline=True), two_sites=True)
    kept = {SiteName.MINNANO: "甲旧名", SECOND: "甲别名二"}
    aliases = (await _state(repo, actor_id))["aliases"]
    assert kept[then] in aliases and kept[first] not in aliases, aliases

    await _undo(client, repo, actor_id, then)
    await _run(repo, await _take(repo, actor_id, offline=True), two_sites=True)
    assert await _state(repo, actor_id) == before
    # 确认都放回以后再刮, 别名变化不再记进修改记录
    await _run(repo, ActorScrapePayload(actor_id=actor_id, use_cache=set()), two_sites=True)
    records, _ = await repo.list_undo_records(kind="review_actor", entity_id=actor_id, restored=False, limit=200)
    assert [r.title for r in records if r.action == "aliases"] == []


async def _running_scrape(repo: Repository, actor_id: int) -> None:
    await repo.create_task(TaskType.ACTOR_SCRAPE, ActorScrapePayload(actor_id=actor_id))
    running = await repo.claim_next_task(only_types=[TaskType.ACTOR_SCRAPE])
    assert running is not None and running.payload["actor_id"] == actor_id


async def test_adoption_is_refused_while_the_actor_is_being_scraped(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """在跑的刮削按开跑时读的判定整份写回: 这时确认会被冲掉, 单条确认回 409、什么都不改."""
    actor_id = await _held_actor(repo)
    review_id = await _review(repo, actor_id)
    await _set_review(repo, review_id, status=ActorFieldReviewStatus.PENDING, resolution=None)
    await _running_scrape(repo, actor_id)
    before = await _state(repo, actor_id)

    refused = await client.post(f"reviews/actor-field/{review_id}/adopt")

    assert refused.status_code == 409 and "正在刮削" in refused.json()["detail"], refused.text
    assert await _state(repo, actor_id) == before
    [review] = [r for r in await repo.list_actor_field_reviews(actor_id=actor_id) if r.id == review_id]
    assert review.status is ActorFieldReviewStatus.PENDING


async def test_batch_confirm_skips_only_the_actor_being_scraped(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    busy = await _held_actor(repo)
    idle = await _held_actor(repo, "乙", "BBB")
    ids = [await _review(repo, busy), await _review(repo, idle)]
    for review_id in ids:
        await _set_review(repo, review_id, status=ActorFieldReviewStatus.PENDING, resolution=None)
    await repo.put_review_suggestions(
        ReviewSuggestionKind.ACTOR_SOURCE,
        [SuggestionDraft(actor_id, "source:minnano", "same", 0.95, "r") for actor_id in (busy, idle)],
    )
    items = (await client.get("review-suggestions/actor_source/batch")).json()["items"]
    await _running_scrape(repo, busy)

    response = await client.post(
        "review-suggestions/actor_source/batch-confirm",
        json={"items": [{"ref_id": item["ref_id"], "choice": item["choice"]} for item in items]},
    )

    body = response.json()
    assert body["done"] == [ids[1]], response.text
    assert list(body["failed"]) == [str(ids[0])] and "正在刮削" in body["failed"][str(ids[0])]


async def test_keep_current_value_is_refused_while_the_actor_is_being_scraped(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """「保留现值」写下的依据也会被在跑的刮削整份写回冲掉."""
    actor_id = await _held_actor(repo)
    await repo.update_actor(actor_id, birthday="1999-01-01")
    review_id = await _review(repo, actor_id)
    await _set_review(repo, review_id, field="birthday", status=ActorFieldReviewStatus.PENDING, resolution=None)
    await _running_scrape(repo, actor_id)

    refused = await client.post(f"reviews/actor-field/{review_id}/resolve")

    assert refused.status_code == 409 and "正在刮削" in refused.json()["detail"], refused.text
    [review] = [r for r in await repo.list_actor_field_reviews(actor_id=actor_id) if r.id == review_id]
    assert review.status is ActorFieldReviewStatus.PENDING
