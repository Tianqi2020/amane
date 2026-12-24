"""/nfo-reviews: 列出判定记录与人工选定取值."""

from typing import TYPE_CHECKING

import pytest

from amane.db.models import IdentityResolution, IdentityVerdict, NfoFieldReview, NfoReviewStatus, TaskType
from amane.enums import BLOCKED_FAILURE_REASON, MetadataField

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


async def _seed(repo: Repository) -> tuple[int, dict[MetadataField, int]]:
    meta = await repo.upsert_metadata("ABC-123", title="中文标题", tags=["巨乳"], runtime=120)
    assert meta.id is not None
    await repo.replace_nfo_reviews(
        meta.id,
        [
            NfoFieldReview(
                metadata_id=0,
                field=MetadataField.TITLE,
                status=NfoReviewStatus.PENDING,
                nfo_value="中文标题",
                online_value="日本語",
                evidence={"dmm": "日本語"},
            ),
            NfoFieldReview(
                metadata_id=0,
                field=MetadataField.TAGS,
                status=NfoReviewStatus.PENDING,
                nfo_value=["巨乳"],
                online_value=["单体作品"],
            ),
            NfoFieldReview(
                metadata_id=0,
                field=MetadataField.RUNTIME,
                status=NfoReviewStatus.LLM,
                nfo_value=120,
                online_value=110,
                confidence=0.9,
                reason="多站一致",
            ),
        ],
    )
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id, limit=10)
    return meta.id, {row.review.field: row.review.id for row in rows if row.review.id is not None}


@pytest.mark.asyncio(loop_scope="function")
async def test_list_and_resolve(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    metadata_id, ids = await _seed(repo)
    library = await repo.create_library(name="auto", path="/lib", auto_organize=True)
    assert library.id is not None
    media = await repo.create_media_file(library_id=library.id, path="/lib/ABC-123.mp4", metadata_id=metadata_id)

    pending = (await client.get("nfo-reviews", params={"status": "pending"})).json()
    assert pending["total"] == 2
    assert {item["field"] for item in pending["items"]} == {"title", "tags"}
    assert pending["items"][0]["number"] == "ABC-123"

    # 合并: 网上值在前; 手动写入随之锁定字段; 自动整理的库入队整理以重写 NFO.
    resp = await client.post(f"nfo-reviews/{ids[MetadataField.TAGS]}/resolve", json={"choice": "union"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["review"]["status"] == "manual"
    assert len(body["organize_task_ids"]) == 1
    task = await repo.get_task(body["organize_task_ids"][0])
    assert task is not None and task.type is TaskType.ORGANIZE
    assert task.payload["media_file_ids"] == [media.id]
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None
    assert meta.tags == ["单体作品", "巨乳"]
    assert "tags" in meta.locked_fields

    resp = await client.post(
        f"nfo-reviews/{ids[MetadataField.TITLE]}/resolve", json={"choice": "custom", "value": "人工标题"}
    )
    assert resp.status_code == 200
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.title == "人工标题"

    # 已由大模型判定的记录也可以改判.
    resp = await client.post(f"nfo-reviews/{ids[MetadataField.RUNTIME]}/resolve", json={"choice": "online"})
    assert resp.status_code == 200
    meta = await repo.get_metadata(metadata_id)
    assert meta is not None and meta.runtime == 110

    assert (await client.get("nfo-reviews", params={"status": "pending"})).json()["total"] == 0
    assert (await client.get("nfo-reviews")).json()["total"] == 3


@pytest.mark.asyncio(loop_scope="function")
async def test_resolve_rejects_invalid(client: AsyncClient, repo: Repository) -> None:
    _, ids = await _seed(repo)
    cases = [
        (999999, {"choice": "nfo"}, 404),
        (ids[MetadataField.TITLE], {"choice": "custom"}, 422),
        (ids[MetadataField.TITLE], {"choice": "nfo", "value": "x"}, 422),
        (ids[MetadataField.TITLE], {"choice": "maybe"}, 422),
        # 单值字段不能合并.
        (ids[MetadataField.TITLE], {"choice": "union"}, 422),
        # 自填值的类型须与字段一致.
        (ids[MetadataField.RUNTIME], {"choice": "custom", "value": "两小时"}, 422),
        (ids[MetadataField.TAGS], {"choice": "custom", "value": "巨乳"}, 422),
    ]
    for review_id, body, status in cases:
        resp = await client.post(f"nfo-reviews/{review_id}/resolve", json=body)
        assert resp.status_code == status, (review_id, body, resp.text)

    assert (await client.get("nfo-reviews", params={"status": "bogus"})).status_code == 422
    assert (await client.get("nfo-reviews", params={"limit": 0})).status_code == 422
    # 失败的请求不改动记录.
    assert (await client.get("nfo-reviews", params={"status": "pending"})).json()["total"] == 2


def _review(
    field: MetadataField, status: NfoReviewStatus, *, confidence: float | None = None, reason: str = ""
) -> NfoFieldReview:
    return NfoFieldReview(
        metadata_id=0,
        field=field,
        status=status,
        nfo_value="a",
        online_value="b",
        confidence=confidence,
        reason=reason,
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_readjudicate_selects_only_unadjudicated(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    library = await repo.create_library(name="lib", path="/lib")
    other = await repo.create_library(name="other", path="/other")
    assert library.id is not None and other.id is not None

    async def make(number: str, lib_id: int, reviews: list[NfoFieldReview]) -> int:
        meta = await repo.upsert_metadata(number, title=number)
        assert meta.id is not None
        media = await repo.create_media_file(library_id=lib_id, path=f"/x/{number}.mp4", metadata_id=meta.id)
        assert media.id is not None
        if reviews:
            await repo.replace_nfo_reviews(meta.id, reviews)
        return media.id

    P, F = NfoReviewStatus.PENDING, MetadataField
    failed = await make("FAIL-001", library.id, [_review(F.TITLE, P)])  # 未经大模型: 选中
    other_lib = await make("FAIL-002", other.id, [_review(F.TITLE, P)])  # 选中 (只在不限库时)
    await make("LOWC-001", library.id, [_review(F.TITLE, P, confidence=None, reason="证据不足")])  # 大模型判无法判断
    await make("LOWC-002", library.id, [_review(F.TITLE, P, confidence=0.4)])  # 把握低
    blocked = _review(F.TITLE, P, confidence=None, reason=BLOCKED_FAILURE_REASON)  # (fork) 被内容审核拦截: 不再反复选
    await make("BLOCK-001", library.id, [blocked])
    await make("DONE-001", library.id, [_review(F.TITLE, NfoReviewStatus.MANUAL)])  # 人工已处理
    await make("DONE-002", library.id, [_review(F.TITLE, NfoReviewStatus.LLM, confidence=0.9, reason="ok")])
    unavailable = await make("IDEN-001", library.id, [])
    undecided_failed = await make("IDEN-002", library.id, [])
    undecided_llm = await make("IDEN-003", library.id, [])
    no_verdict = await make("IDEN-004", library.id, [])
    resolved = await make("IDEN-005", library.id, [])

    async def hold(media_id: int, number: str, verdict: IdentityVerdict, **kw: object) -> None:
        meta = await repo.get_metadata_by_number(number)
        assert meta is not None and meta.id is not None
        await repo.hold_identity(
            media_id,
            meta.id,
            verdict=verdict,
            confidence=kw.get("confidence"),  # type: ignore[arg-type]
            reason=str(kw.get("reason", "")),
            file_duration=None,
            difference_reasons=[],
            differences=[],
        )

    await hold(unavailable, "IDEN-001", IdentityVerdict.UNAVAILABLE)
    await hold(undecided_failed, "IDEN-002", IdentityVerdict.UNDECIDED)
    await hold(undecided_llm, "IDEN-003", IdentityVerdict.UNDECIDED, reason="信息不足")
    await hold(no_verdict, "IDEN-004", IdentityVerdict.NO, confidence=0.9, reason="不是")
    await hold(resolved, "IDEN-005", IdentityVerdict.UNAVAILABLE)
    review = await repo.get_identity_review_by_media(resolved)
    assert review is not None and review.id is not None
    await repo.resolve_identity(review.id, IdentityResolution.CONFIRMED)

    dry = (await client.post("nfo-reviews/readjudicate", json={"dry_run": True})).json()
    assert dry["matched"] == 4 and dry["submitted"] == 0
    assert dry["numbers"] == ["FAIL-001", "FAIL-002", "IDEN-001", "IDEN-002"]

    scoped = (await client.post("nfo-reviews/readjudicate", json={"dry_run": True, "library_id": library.id})).json()
    assert scoped["numbers"] == ["FAIL-001", "IDEN-001", "IDEN-002"]

    resp = await client.post("nfo-reviews/readjudicate", json={})
    assert resp.status_code == 200
    body = resp.json()
    assert body["matched"] == 4 and body["submitted"] == 4 and len(body["task_ids"]) == 4
    task = await repo.get_task(body["task_ids"][0])
    assert task is not None and task.type is TaskType.SCRAPE
    assert task.payload["media_file_id"] == failed
    assert not task.payload.get("legacy_nfo")  # 旧 NFO 不再参与判定, 不必带文件重读 (2026-12-19)
    assert set(task.payload["use_cache"]) == {"metadata", "trans"}
    assert other_lib in {(await repo.get_task(i)).payload["media_file_id"] for i in body["task_ids"]}  # type: ignore[union-attr]

    # 重复调用覆盖排队中的载荷, 不产生重复任务.
    again = (await client.post("nfo-reviews/readjudicate", json={})).json()
    assert again["overwritten"] == 4


@pytest.mark.asyncio(loop_scope="function")
async def test_resolve_cleans_generated_tags_from_candidates(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """旧记录里存的脏标签 (生成型, 拼坏) 在选 NFO / 并集写库前再洗一遍; 自定义值不动."""
    meta = await repo.upsert_metadata("ABC-123", tags=["巨乳"])
    assert meta.id is not None
    await repo.replace_nfo_reviews(
        meta.id,
        [
            NfoFieldReview(
                metadata_id=0,
                field=MetadataField.TAGS,
                status=NfoReviewStatus.PENDING,
                nfo_value=["中文字幕", "ABC", "巨乳", "OL·4P"],
                online_value=["期間限定セール", "单体作品"],
            )
        ],
    )
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id, limit=10)
    review_id = rows[0].review.id

    resp = await client.post(f"nfo-reviews/{review_id}/resolve", json={"choice": "union"})

    assert resp.status_code == 200
    stored = await repo.get_metadata(meta.id)
    assert stored is not None
    assert stored.tags == ["单体作品", "巨乳", "OL", "3P・4P"]


@pytest.mark.asyncio(loop_scope="function")
async def test_resolve_reuses_queued_organize(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    from amane.handlers import OrganizePayload

    metadata_id, ids = await _seed(repo)
    library = await repo.create_library(name="auto", path="/lib", auto_organize=True)
    assert library.id is not None
    media = await repo.create_media_file(library_id=library.id, path="/lib/ABC-123.mp4", metadata_id=metadata_id)
    assert media.id is not None
    queued = await repo.create_task(
        TaskType.ORGANIZE, OrganizePayload(library_id=library.id, media_file_ids=[media.id])
    )

    resp = await client.post(f"nfo-reviews/{ids[MetadataField.TAGS]}/resolve", json={"choice": "union"})
    assert resp.status_code == 200
    assert resp.json()["organize_task_ids"] == [queued.id]
    assert len(await repo.list_tasks(task_types=[TaskType.ORGANIZE])) == 1
