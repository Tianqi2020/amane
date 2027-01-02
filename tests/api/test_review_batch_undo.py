"""(fork, Q592) 审核决定能撤销: 大模型建议批量确认 (共演 / 演员来源 / 分类重名) 按批撤销, 共演单条撤销, 重复审核撤销后审核项退回待处理."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import text

from amane.db.models import (
    ActorFieldReviewKind,
    FacetDedupSource,
    FacetKind,
    ImageReviewKind,
    Metadata,
    ReviewSuggestionKind,
    Studio,
    TaskStatus,
    TaskType,
)
from amane.db.repo_types import FacetGroupDraft
from amane.db.repos.actor_field_reviews import ActorFieldReviewDraft, ActorIdentityDraft
from amane.db.repos.image_reviews import ImageFinding
from amane.db.repos.review_suggestions import SuggestionDraft
from tests.api.test_duplicate_reviews import NUMBER, _seed, _trashed

if TYPE_CHECKING:
    from pathlib import Path

    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

_IGNORED = frozenset({"updated_at", "operator"})  # 记账列: 放回时记放回的时间和操作者


async def _rows(repo: Repository, sql: str) -> list[dict[str, Any]]:
    async with repo._session() as session:
        found = await (await session.connection()).execute(text(sql))
        return [{k: v for k, v in row.items() if k not in _IGNORED} for row in found.mappings()]


async def _snapshot(repo: Repository, *tables: str) -> dict[str, list[dict[str, Any]]]:
    return {table: await _rows(repo, f"SELECT * FROM {table} ORDER BY id") for table in tables}


async def _restore_batch(client: AsyncClient, batch: str) -> dict[str, Any]:
    response = await client.post(f"undo/batch/{batch}/restore")
    assert response.status_code == 200
    got = response.json()
    assert got["missing"] == [] and got["skipped"] == [], got
    return got


def _entry(name: str) -> dict:
    return {
        "name": name,
        "status": "pending",
        "reason": "single_source",
        "sources": ["javdb"],
        "groups": ["javdb"],
        "written": {"javdb": name},
    }


async def _costars(repo: Repository, number: str, names: list[str]) -> int:
    meta = await repo.upsert_metadata(number=number, title="t", actors=["主演"])
    assert meta.id is not None
    await repo.replace_costar_records(meta.id, [_entry(n) for n in names])
    return meta.id


async def test_costar_batch_confirm_is_undone_as_one_batch(client: AsyncClient, repo: Repository) -> None:
    meta_id = await _costars(repo, "BU-001", ["甲", "乙"])
    await repo.put_review_suggestions(
        ReviewSuggestionKind.COSTAR,
        [SuggestionDraft(meta_id, "甲", "adopt", 0.95, "r"), SuggestionDraft(meta_id, "乙", "reject", 0.95, "r")],
    )
    before = await _snapshot(repo, "costar_records", "metadata")
    items = (await client.get("review-suggestions/costar/batch")).json()["items"]
    picks = [{"ref_id": i["ref_id"], "choice": i["choice"]} for i in items]
    response = await client.post("review-suggestions/costar/batch-confirm", json={"items": picks})
    assert len(response.json()["done"]) == 2
    batch = response.headers["x-undo-batch"]

    await _restore_batch(client, batch)

    assert await _snapshot(repo, "costar_records", "metadata") == before
    pending = (await client.get("costars", params={"status": "pending"})).json()
    assert {i["name"] for i in pending["items"]} == {"甲", "乙"}


async def test_costar_group_decision_is_undone_as_one_batch(client: AsyncClient, repo: Repository) -> None:
    first = await _costars(repo, "BU-002", ["甲"])
    second = await _costars(repo, "BU-003", ["甲"])
    before = await _snapshot(repo, "costar_records")
    ids = [(await repo.list_costar_records(m))[0].id for m in (first, second)]
    response = await client.post("costars/groups/decide", json={"name": "甲", "action": "revoke", "record_ids": ids})
    assert response.json()["records"] == 2

    await _restore_batch(client, response.headers["x-undo-batch"])

    assert await _snapshot(repo, "costar_records") == before


@pytest.mark.parametrize("action", ["adopt", "revoke"])
async def test_single_costar_decision_goes_back_to_pending(
    client: AsyncClient, repo: Repository, stop_worker: None, action: str
) -> None:
    meta_id = await _costars(repo, "BU-004", ["甲"])
    before = await _snapshot(repo, "costar_records", "metadata")
    [row] = await repo.list_costar_records(meta_id)
    assert (await client.post(f"costars/{row.id}/{action}")).status_code == 200
    records, _ = await repo.list_undo_records(kind="review_costar")
    assert len(records) == 1 and records[0].entity_id == meta_id

    assert (await client.post(f"undo/{records[0].id}/restore")).status_code == 200

    assert await _snapshot(repo, "costar_records", "metadata") == before


async def test_undone_adoption_recomputes_the_film_that_already_got_the_name(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    meta_id = await _costars(repo, "BU-005", ["甲"])
    [row] = await repo.list_costar_records(meta_id)
    assert (await client.post(f"costars/{row.id}/adopt")).status_code == 200
    await repo.upsert_metadata(number="BU-005", actors=["主演", "甲"])  # 采纳后的重算把他补进了名单
    await _drop_queued_scrapes(repo)  # 那条重算已经跑完
    queued = len(await repo.list_tasks(task_types=[TaskType.SCRAPE]))
    [record], _ = await repo.list_undo_records(kind="review_costar")

    assert (await client.post(f"undo/{record.id}/restore")).status_code == 200

    assert len(await repo.list_tasks(task_types=[TaskType.SCRAPE])) == queued + 1


async def test_costar_revoke_by_name_and_unrevoke_are_undoable(client: AsyncClient, repo: Repository) -> None:
    meta_id = await _costars(repo, "BU-006", ["甲"])
    before = await _snapshot(repo, "costar_records")
    assert (await client.post(f"metadata/{meta_id}/costars/revoke", json={"name": "甲"})).status_code == 200
    revoked = await _snapshot(repo, "costar_records")
    [row] = await repo.list_costar_records(meta_id)
    assert (await client.post(f"costars/{row.id}/unrevoke")).status_code == 200
    records, _ = await repo.list_undo_records(kind="review_costar")
    assert len(records) == 2  # 新的在前

    assert (await client.post(f"undo/{records[0].id}/restore")).status_code == 200
    assert await _snapshot(repo, "costar_records") == revoked
    assert (await client.post(f"undo/{records[1].id}/restore")).status_code == 200
    assert await _snapshot(repo, "costar_records") == before


async def _source_review(repo: Repository, name: str) -> int:
    await repo.upsert_metadata(f"BU-{name}", actors=[name])
    [actor] = await repo.get_actors_by_names([name])
    assert actor.id is not None
    await repo.replace_actor_identity_records(
        actor.id, [ActorIdentityDraft("minnano", "none", "unverified", 0, 0, "没有作品证据", {}, None)]
    )
    await repo.replace_actor_field_reviews(
        actor.id,
        [
            ActorFieldReviewDraft(
                "source:minnano", ActorFieldReviewKind.UNVERIFIED, {"x": ["minnano"]}, None, "没有作品证据"
            )
        ],
    )
    return actor.id


async def test_actor_source_batch_confirm_is_undone_as_one_batch(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    same, other = await _source_review(repo, "甲"), await _source_review(repo, "乙")
    await repo.put_review_suggestions(
        ReviewSuggestionKind.ACTOR_SOURCE,
        [
            SuggestionDraft(same, "source:minnano", "same", 0.95, "r"),
            SuggestionDraft(other, "source:minnano", "other", 0.95, "r"),
        ],
    )
    tables = ("actor_field_reviews", "actor_identity_records", "actors")
    before = await _snapshot(repo, *tables)
    items = (await client.get("review-suggestions/actor_source/batch")).json()["items"]
    picks = [{"ref_id": i["ref_id"], "choice": i["choice"]} for i in items]
    response = await client.post("review-suggestions/actor_source/batch-confirm", json={"items": picks})
    assert len(response.json()["done"]) == 2
    assert await _snapshot(repo, *tables) != before

    async with repo._write_session() as session:  # 确认时排的那条合并已经跑完
        await (await session.connection()).execute(text("UPDATE tasks SET status = 'DONE'"))
        await session.commit()

    await _restore_batch(client, response.headers["x-undo-batch"])

    assert await _snapshot(repo, *tables) == before
    queued = await repo.list_tasks(task_types=[TaskType.ACTOR_SCRAPE])
    [again] = [t.payload for t in queued if t.payload.get("offline")]
    assert again["actor_id"] == same  # 撤掉「是同一人」: 按缓存重算这位演员


async def test_facet_dedup_batch_confirm_is_undone_as_one_batch(client: AsyncClient, repo: Repository) -> None:
    names = ["甲社", "甲社 ", "乙社", "乙 社"]
    async with repo._write_session() as session:
        for index, name in enumerate(names):
            session.add(Studio(name=name))
            session.add(Metadata(number=f"BU-1{index}", studio=name))
        await session.commit()
    drafts = [
        FacetGroupDraft(
            kind=FacetKind.STUDIO,
            names=group,
            suggested_canonical=group[0],
            confidence=0.95,
            reason="r",
            source=FacetDedupSource.LLM,
        )
        for group in (names[:2], names[2:])
    ]
    await repo.replace_pending_facet_dedup(FacetKind.STUDIO, [(d, dict.fromkeys(d.names, 1)) for d in drafts])

    async def state() -> list[Any]:
        return [
            await _rows(repo, "SELECT name FROM studios ORDER BY name"),
            await _rows(repo, "SELECT number, studio FROM metadata ORDER BY number"),
            await _rows(repo, "SELECT id, status FROM facet_dedup_reviews ORDER BY id"),
            await _rows(repo, "SELECT * FROM facet_rules ORDER BY id"),
        ]

    before = await state()
    items = (await client.get("facet-dedup-reviews/batch-suggestions")).json()["items"]
    picks = [{k: i[k] for k in ("id", "names", "suggested_canonical")} for i in items]
    response = await client.post("facet-dedup-reviews/batch-confirm", json={"items": picks})
    assert len(response.json()["merged"]) == 2

    await _restore_batch(client, response.headers["x-undo-batch"])

    assert await state() == before


@pytest.mark.parametrize("action", ["keep_old", "replace"])
async def test_undoing_a_duplicate_decision_reopens_the_review(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None, action: str
) -> None:
    seed = await _seed(repo, tmp_path)
    videos = (seed.old, seed.new)
    before = await _snapshot(repo, "duplicate_reviews", "media_files")
    assert (await client.post(seed.url, json={"action": action})).status_code == 200
    assert (await _snapshot(repo, "duplicate_reviews"))["duplicate_reviews"][0]["status"] == "RESOLVED"
    [record], _ = await repo.list_undo_records(kind="media_delete")

    got = (await client.post(f"undo/{record.id}/restore")).json()

    assert got["missing"] == [] and got["skipped"] == [], got
    assert all(v.exists() for v in videos) and _trashed(seed.root) == []
    assert await _snapshot(repo, "duplicate_reviews", "media_files") == before


async def test_undoing_keep_both_reopens_the_review(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    seed = await _seed(repo, tmp_path)
    before = await _snapshot(repo, "duplicate_reviews", "media_files")
    assert (await client.post(seed.url, json={"action": "keep_both"})).status_code == 200
    [record], _ = await repo.list_undo_records(kind="review_duplicate")

    got = (await client.post(f"undo/{record.id}/restore")).json()

    assert got["missing"] == [] and got["skipped"] == [], got
    assert await _snapshot(repo, "duplicate_reviews", "media_files") == before
    [review] = await _rows(repo, "SELECT status, approved_other_ids FROM duplicate_reviews")
    assert review["status"] == "PENDING" and review["approved_other_ids"] in (None, "null")


async def test_duplicate_review_stays_resolved_when_the_file_cannot_come_back(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    seed = await _seed(repo, tmp_path)
    assert (await client.post(seed.url, json={"action": "keep_old"})).status_code == 200
    stored = next(p for p in (seed.root / ".amane_trash").rglob(f"{NUMBER} a.mp4"))
    stored.rename(tmp_path / "elsewhere.mp4")
    [record], _ = await repo.list_undo_records(kind="media_delete")

    assert (await client.post(f"undo/{record.id}/restore")).status_code == 200

    [review] = await _rows(repo, "SELECT status, resolution FROM duplicate_reviews")
    assert review == {"status": "RESOLVED", "resolution": "KEEP_OLD"}


async def _drop_queued_scrapes(repo: Repository) -> None:
    for task in await repo.list_tasks(statuses=[TaskStatus.QUEUED], task_types=[TaskType.SCRAPE]):
        assert task.id is not None and await repo.delete_task(task.id)


async def test_undone_adoption_recomputes_even_when_the_list_spells_the_name_differently(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """(fork) 名单里写的是实体展示名, 和共演记录上的来源写法不同: 照样排重算; 同一部片两条先后撤销只排一条."""
    meta_id = await _costars(repo, "BU-007", ["甲", "乙"])
    for row in await repo.list_costar_records(meta_id):
        assert (await client.post(f"costars/{row.id}/adopt")).status_code == 200
    await repo.upsert_metadata(number="BU-007", actors=["主演", "甲展示名", "乙展示名"])
    await _drop_queued_scrapes(repo)  # 采纳时排的那几条当作已经跑完
    queued = len(await repo.list_tasks(task_types=[TaskType.SCRAPE]))
    records, _ = await repo.list_undo_records(kind="review_costar")

    for record in records:
        assert (await client.post(f"undo/{record.id}/restore")).status_code == 200

    assert len(await repo.list_tasks(task_types=[TaskType.SCRAPE])) == queued + 1


async def test_cover_group_keep_can_be_undone(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    """(fork, Q592) 界面上按组处理封面待审也进修改记录, 撤销后回到待审."""
    meta = await repo.upsert_metadata("GRP-1", thumb_urls=["http://x/a.jpg"])
    assert meta.id is not None
    kind = ImageReviewKind.LOW_RESOLUTION
    await repo.replace_image_reviews(meta.id, [ImageFinding(kind, "r", [{"url": "http://x/a.jpg"}])], checked=[kind])

    res = await client.post(f"reviews/images/groups/{meta.id}/resolve", json={"action": "keep"})
    assert res.status_code == 200
    records, _ = await repo.list_undo_records(kind="review_cover", limit=1)
    assert records, "没有修改记录"
    assert await repo.restore_undo(records[0].id or 0) is not None

    assert len(await repo.pending_image_reviews(meta.id)) == 1


async def test_organize_checklist_is_read_only(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    """(fork, Q124) 整理前后的待办在程序里是一份只读清单."""
    before = (await repo.list_undo_records(limit=1))[1]
    res = await client.get("reviews/organize-checklist")
    assert res.status_code == 200
    items = {item["key"]: item for item in res.json()["items"]}
    assert {"actor_push", "facet_auto_merge", "facet_sync_nfo", "log_level", "schedules", "emby_backup"} <= set(items)
    assert items["emby_backup"]["done"] is None
    assert items["log_level"]["done"] is True
    assert (await repo.list_undo_records(limit=1))[1] == before
