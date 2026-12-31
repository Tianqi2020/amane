"""冲突审核「重审」接口: 预估只读、确认执行须带 token、预估过期 409、日志与撤销; 任务处理器跑通且不排整理."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlmodel import col, select

from amane.config import HotSettings
from amane.db.models import ImageReviewKind, ImageReviewResolution, ImageReviewStatus, TaskType
from amane.db.repos import ImageFinding
from amane.handlers import NfoFieldSyncPayload, ReviewRejudgeHandler, ReviewRejudgePayload
from amane.reviews.rejudge.protocol import RejudgeKind
from tests.reviews.rejudge.test_facet_dedup import _hot as dedup_hot
from tests.reviews.rejudge.test_facet_dedup import _pending_pair as pending_pair
from tests.reviews.rejudge.test_facet_dedup import preview as dedup_preview
from tests.reviews.rejudge.test_facet_dedup import run as dedup_run

if TYPE_CHECKING:
    from httpx import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _low_res_review(repo: Repository) -> int:
    meta = await repo.upsert_metadata("API-1", thumb_urls=["http://x/a.jpg"])
    assert meta.id is not None
    cand = {"url": "http://x/a.jpg", "site": "s", "role": "primary", "width": 800, "height": 500, "distance": 0}
    await repo.replace_image_reviews(
        meta.id,
        [ImageFinding(ImageReviewKind.LOW_RESOLUTION, "r", [cand])],
        checked=[ImageReviewKind.LOW_RESOLUTION],
    )
    rows, _ = await repo.page_image_reviews(metadata_id=meta.id)
    assert rows[0].review.id is not None
    return rows[0].review.id


async def test_preview_is_read_only_and_execution_needs_confirmation(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    review_id = await _low_res_review(repo)
    res = await client.post("reviews/image/rejudge", json={})
    assert res.status_code == 200
    body = res.json()
    assert body["task_id"] is None
    preview = body["preview"]
    assert preview["total"] == 1 and preview["counts"]["withdraw"] == 1
    assert preview["samples"]["withdraw"][0]["id"] == review_id
    row = await repo.get_image_review(review_id)
    assert row is not None and row.status is ImageReviewStatus.PENDING

    # 没确认 / 没 token: 不执行
    bad = await client.post("reviews/image/rejudge", json={"dry_run": False})
    assert bad.status_code == 422
    stale = await client.post(
        "reviews/image/rejudge", json={"dry_run": False, "confirm": True, "token": "not-the-token"}
    )
    assert stale.status_code == 409
    assert await repo.list_tasks(task_types=[TaskType.REVIEW_REJUDGE], limit=5) == []

    done = await client.post(
        "reviews/image/rejudge", json={"dry_run": False, "confirm": True, "token": preview["token"]}
    )
    assert done.status_code == 200 and done.json()["task_id"] is not None
    [task] = await repo.list_tasks(task_types=[TaskType.REVIEW_REJUDGE], limit=5)
    assert task.payload["kind"] == "image"
    assert task.priority == 1  # 用户手动发起的管理类任务比普通刮削 (0) 高一级 (Q224)

    # 任务处理器 (worker 已停, 直接跑): 写库并记日志
    handler = ReviewRejudgeHandler(repo, HotSettings())
    result = await handler.handle(ReviewRejudgePayload(kind=RejudgeKind.IMAGE, token=preview["token"]))
    assert result.success and result.result is not None
    assert result.result.applied == {"withdraw": 1} and not result.result.stale
    assert await repo.list_tasks(task_types=[TaskType.ORGANIZE, TaskType.NFO_FIELD_SYNC], limit=5) == []

    log = (await client.get("reviews/rejudge-log", params={"kind": "image"})).json()
    assert log["total"] == 1 and log["items"][0]["row_id"] == review_id
    # (fork) 列表页按页批量查: row_ids 只回这些行
    for ids, total in (([review_id, 999], 1), ([999], 0)):
        batch = await client.get("reviews/rejudge-log", params={"kind": "image", "row_ids": ids})
        assert batch.json()["total"] == total
    undo = await client.post(f"reviews/rejudge-log/{log['items'][0]['id']}/undo")
    assert undo.status_code == 200 and undo.json()["undone_at"] is not None
    row = await repo.get_image_review(review_id)
    assert row is not None and (row.status, row.resolution) == (ImageReviewStatus.PENDING, None)
    again = await client.post(f"reviews/rejudge-log/{log['items'][0]['id']}/undo")
    assert again.status_code == 409
    assert (await client.post("reviews/rejudge-log/999/undo")).status_code == 404


async def test_handler_reports_stale_without_writing(repo: Repository) -> None:
    review_id = await _low_res_review(repo)
    handler = ReviewRejudgeHandler(repo, HotSettings())
    result = await handler.handle(ReviewRejudgePayload(kind=RejudgeKind.IMAGE, token="stale"))
    assert result.success and result.result is not None and result.result.stale
    row = await repo.get_image_review(review_id)
    assert row is not None and row.resolution is not ImageReviewResolution.CLEARED


async def test_unknown_kind_is_rejected(client: AsyncClient) -> None:
    res = await client.post("reviews/not_a_kind/rejudge", json={})
    assert res.status_code == 422


async def test_undo_whole_task_newest_first(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    from amane.reviews.rejudge import service
    from amane.reviews.rejudge.protocol import RejudgeContext, RejudgeScope
    from amane.reviews.rejudge.registry import build_rejudger

    review_id = await _low_res_review(repo)
    hot = HotSettings()
    rejudger = build_rejudger(RejudgeKind.IMAGE, repo, hot)
    assert rejudger is not None
    res = await service.run(rejudger, RejudgeContext(repo=repo, hot=hot, task_id=7), RejudgeScope())
    assert res.applied == {"withdraw": 1}
    row = await repo.get_image_review(review_id)
    assert row is not None and row.status is not ImageReviewStatus.PENDING
    out = await client.post("reviews/rejudge-log/undo", params={"task_id": 7})
    assert out.status_code == 200
    assert out.json() == {"task_id": 7, "undone": 1, "failed": []}
    row = await repo.get_image_review(review_id)
    assert row is not None and row.status is ImageReviewStatus.PENDING
    again = await client.post("reviews/rejudge-log/undo", params={"task_id": 7})
    assert again.json()["undone"] == 0


async def test_undo_image_rejudge_by_film_restores_every_row(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """同一部片的封面重审按组撤: 两行的日志一起撤, 都回到待审; 没有日志的片撤 0 条."""
    from amane.reviews.rejudge import service
    from amane.reviews.rejudge.protocol import RejudgeContext, RejudgeScope
    from amane.reviews.rejudge.registry import build_rejudger

    meta = await repo.upsert_metadata("API-2", thumb_urls=["http://x/a.jpg", "http://x/b.jpg"])
    assert meta.id is not None
    ok = {"url": "http://x/a.jpg", "site": "s", "role": "primary", "width": 800, "height": 500, "distance": 0}
    other = {"url": "http://x/b.jpg", "site": "s", "role": "other", "width": 800, "height": 500, "distance": 3}
    kinds = [ImageReviewKind.LOW_RESOLUTION, ImageReviewKind.COVER_MISMATCH]
    await repo.replace_image_reviews(
        meta.id,
        [
            ImageFinding(ImageReviewKind.LOW_RESOLUTION, "r", [ok]),
            ImageFinding(ImageReviewKind.COVER_MISMATCH, "r", [ok, other]),
        ],
        checked=kinds,
    )
    hot = HotSettings()
    rejudger = build_rejudger(RejudgeKind.IMAGE, repo, hot)
    assert rejudger is not None
    res = await service.run(rejudger, RejudgeContext(repo=repo, hot=hot, task_id=9), RejudgeScope())
    assert res.applied == {"withdraw": 2}
    group = (await client.get("reviews/images/groups", params={"pending": False})).json()["items"][0]
    assert group["rejudge_undoable"] is True and len(group["issues"]) == 2
    out = await client.post("reviews/rejudge-log/undo-image-film", params={"metadata_id": meta.id})
    assert out.json() == {"metadata_id": meta.id, "undone": 2, "failed": []}
    rows, _ = await repo.page_image_reviews(metadata_id=meta.id)
    assert {r.review.status for r in rows} == {ImageReviewStatus.PENDING}
    again = await client.post("reviews/rejudge-log/undo-image-film", params={"metadata_id": meta.id})
    assert again.json()["undone"] == 0


async def test_execute_only_checks_row_digest_not_a_full_rejudge(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    from unittest.mock import patch

    from amane.reviews.rejudge.image import ImageRejudger

    await _low_res_review(repo)
    preview = (await client.post("reviews/image/rejudge", json={})).json()["preview"]
    with patch.object(ImageRejudger, "judge_all", side_effect=AssertionError("请求里不该重判")):
        done = await client.post(
            "reviews/image/rejudge", json={"dry_run": False, "confirm": True, "token": preview["token"]}
        )
    assert done.status_code == 200 and done.json()["task_id"] is not None


async def test_large_preview_runs_as_a_read_only_task(
    client: AsyncClient, repo: Repository, stop_worker: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """预估超时转成任务: 接口只返回任务 id, 任务结果带预估, 不写库; 同一载荷排队重跑 (任务页重试) 结果相同."""
    from amane.api.routes import review_rejudge

    review_id = await _low_res_review(repo)
    monkeypatch.setattr(review_rejudge, "ASYNC_PREVIEW_SECONDS", 0)
    res = await client.post("reviews/image/rejudge", json={})
    body = res.json()
    assert res.status_code == 200 and body["preview"] is None and body["task_id"] is None
    [task] = await repo.list_tasks(task_types=[TaskType.REVIEW_REJUDGE], limit=5)
    assert task.id == body["preview_task_id"] and task.payload["dry_run"] is True
    assert task.priority == 1  # (Q224)

    result = await ReviewRejudgeHandler(repo, HotSettings()).handle(ReviewRejudgePayload.model_validate(task.payload))
    assert result.success and result.result is not None and result.result.preview is not None
    preview = result.result.preview
    assert preview.total == 1 and preview.counts["withdraw"] == 1 and preview.samples["withdraw"][0].id == review_id
    assert result.result.applied == {}
    row = await repo.get_image_review(review_id)
    assert row is not None and row.status is ImageReviewStatus.PENDING
    # 任务里预估出的 token 与同步预估的一致, 可直接用来确认执行
    monkeypatch.setattr(review_rejudge, "ASYNC_PREVIEW_SECONDS", 60)
    sync = (await client.post("reviews/image/rejudge", json={})).json()["preview"]
    assert sync["token"] == preview.token


async def test_undo_actor_field_auto_restores_actor_value_too(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """演员字段待审自动采用多数: 撤销时审核行与演员的值一并还原; 演员值之后又被改过则 409、什么都不动."""
    from amane.db.models import ActorFieldReviewKind
    from amane.db.repos.actor_field_reviews import ActorFieldReviewDraft
    from amane.reviews.rejudge import service
    from amane.reviews.rejudge.protocol import RejudgeContext, RejudgeScope
    from amane.reviews.rejudge.registry import build_rejudger

    await repo.upsert_metadata("RJ-U", actors=["甲"])
    [actor] = await repo.get_actors_by_names(["甲"])
    assert actor.id is not None
    actor.birthday = "1980-01-01"
    actor.raw = {s: {"name": "x"} for s in ("minnano", "javstash", "av_league")}
    await repo.save_actor(actor)
    await repo.replace_actor_field_reviews(
        actor.id,
        [
            ActorFieldReviewDraft(
                "birthday",
                ActorFieldReviewKind.CONFLICT,
                {"1980-01-01": ["minnano"], "1990-05-05": ["javstash", "av_league"]},
                "1980-01-01",
                "冲突",
            )
        ],
    )
    hot = HotSettings()
    rejudger = build_rejudger(RejudgeKind.ACTOR_FIELD, repo, hot)
    assert rejudger is not None
    res = await service.run(rejudger, RejudgeContext(repo=repo, hot=hot, task_id=9), RejudgeScope())
    assert res.applied == {"auto": 1}
    after = await repo.get_actor(actor.id)
    assert after is not None and after.birthday == "1990-05-05"
    log = (await client.get("reviews/rejudge-log", params={"kind": "actor_field"})).json()
    entry = log["items"][0]
    assert entry["follow_ups"][0]["undo"] == "actor_corrections"

    # 演员值在重审之后又被人改过: 409, 审核行与演员都不动
    after.birthday = "1999-09-09"
    await repo.save_actor(after)
    blocked = await client.post(f"reviews/rejudge-log/{entry['id']}/undo")
    assert blocked.status_code == 409
    assert (await repo.list_actor_field_reviews(actor_id=actor.id))[0].status.value == "resolved"

    still = await repo.get_actor(actor.id)
    assert still is not None and still.birthday == "1999-09-09"  # 失败时演员值没被动

    # 审核行在重审之后被重开: 撤销 409, 演员值同样不变 (不再是先还原演员、后因行不一致失败)
    async with repo._write_session() as session:
        from amane.db.models import ActorFieldReview, ActorFieldReviewStatus

        db_row = (await session.exec(select(ActorFieldReview).where(col(ActorFieldReview.actor_id) == actor.id))).one()
        db_row.status = ActorFieldReviewStatus.PENDING
        db_row.resolution = None
        session.add(db_row)
        await session.commit()
    after.birthday = "1990-05-05"
    await repo.save_actor(after)
    reopened = await client.post(f"reviews/rejudge-log/{entry['id']}/undo")
    assert reopened.status_code == 409
    unchanged = await repo.get_actor(actor.id)
    assert unchanged is not None and unchanged.birthday == "1990-05-05"
    async with repo._write_session() as session:
        db_row = (await session.exec(select(ActorFieldReview).where(col(ActorFieldReview.actor_id) == actor.id))).one()
        db_row.status = ActorFieldReviewStatus.RESOLVED
        db_row.resolution = "auto_majority"
        session.add(db_row)
        await session.commit()
    ok = await client.post(f"reviews/rejudge-log/{entry['id']}/undo")
    assert ok.status_code == 200 and ok.json()["undone_at"] is not None
    restored = await repo.get_actor(actor.id)
    assert restored is not None and restored.birthday == "1980-01-01"
    assert (await repo.list_actor_field_reviews(actor_id=actor.id))[0].status.value == "pending"


async def test_undoing_an_auto_merge_follows_into_nfo(client: AsyncClient, repo: Repository) -> None:
    """(fork) 撤销重审做的自动合并后, 排 NFO 同步把名字改回去."""
    hot = dedup_hot()
    _a, _b, row = await pending_pair(repo)
    await repo.upsert_metadata("B-1", actors=["乙"])
    await repo.upsert_metadata("B-2", actors=["乙"])
    token = (await dedup_preview(repo, RejudgeKind.FACET_DEDUP, hot)).token
    await dedup_run(repo, RejudgeKind.FACET_DEDUP, hot, token=token)
    [entry] = (await repo.list_rejudge_log(kind="facet_dedup", row_id=row))[0]

    response = await client.post(f"reviews/rejudge-log/{entry.id}/undo")

    assert response.status_code == 200, response.text
    tasks = await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC])
    renames = [r for t in tasks for r in NfoFieldSyncPayload.model_validate(t.payload).renames]
    assert [(r.old, r.new) for r in renames] == [("甲", "乙")]


async def test_film_undo_skips_entries_undone_meanwhile(
    client: AsyncClient, repo: Repository, stop_worker: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """列出日志之后别的请求先撤掉了: 跳过, 不算失败."""
    review_id = await _low_res_review(repo)
    preview = (await client.post("reviews/image/rejudge", json={})).json()["preview"]
    done = await client.post(
        "reviews/image/rejudge", json={"dry_run": False, "confirm": True, "token": preview["token"]}
    )
    handler = ReviewRejudgeHandler(repo, HotSettings())
    task = await repo.get_task(done.json()["task_id"])
    assert task is not None
    await handler.handle(ReviewRejudgePayload.model_validate(task.payload))
    rows, _ = await repo.page_image_reviews()
    film = next(r.review.metadata_id for r in rows if r.review.id == review_id)
    listing = repo.list_rejudge_log

    async def list_then_undo(**kwargs: Any) -> Any:
        found, total = await listing(**kwargs)
        for entry in found:
            await client.post(f"reviews/rejudge-log/{entry.id}/undo")
        return found, total

    monkeypatch.setattr(repo, "list_rejudge_log", list_then_undo)
    out = await client.post("reviews/rejudge-log/undo-image-film", params={"metadata_id": film})

    assert out.json() == {"metadata_id": film, "undone": 0, "failed": []}
