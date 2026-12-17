"""片长核对认 MGS 配信片长: 对上任一来源的片长就不报 (DMM 只有 DVD 片长, 文件常是带特典的 MGS 配信版); 重审与补抓."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from amane.db.models import IdentityReview, IdentityReviewKind, IdentityReviewStatus, TaskType
from amane.db.repos.identity_reviews import mgs_probe_fresh
from amane.reviews.rejudge.protocol import RejudgeKind, RejudgeOutcome

from .helpers import outcome_of, preview, run

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

DMM: dict[str, dict[str, object]] = {"dmm": {"runtime": 224}}
MGS: dict[str, dict[str, object]] = {"mgstage": {"runtime": 260}}
TOL = {"tolerance_percent": 10.0, "tolerance_minutes": 5.0}


async def _film(
    repo: Repository, number: str, raw: dict, *, minutes: float = 261.0, runtime: int = 224
) -> tuple[int, int]:
    meta = await repo.upsert_metadata(number, title="标题", runtime=runtime, raw=raw)
    assert meta.id is not None
    library = await repo.create_library(name=f"lib-{number}", path=f"/lib-{number}")
    assert library.id is not None
    media = await repo.create_media_file(
        library_id=library.id, path=f"/lib-{number}/{number}.mp4", metadata_id=meta.id, duration=minutes * 60.0
    )
    assert media.id is not None
    return media.id, meta.id


async def _review(repo: Repository, media_id: int):
    return await repo.get_identity_review_by_media(media_id, IdentityReviewKind.DURATION)


async def test_matching_mgs_runtime_means_no_review(repo: Repository) -> None:
    media_id, meta_id = await _film(repo, "ABP-901", {**DMM, **MGS})
    await repo.sync_duration_review(meta_id, **TOL)
    assert await _review(repo, media_id) is None  # 文件对上 MGS 配信片长: 不报


async def test_neither_source_matches_still_reports_with_mgs_hint(repo: Repository) -> None:
    media_id, meta_id = await _film(repo, "ABP-902", {**DMM, "mgstage": {"runtime": 300}})
    await repo.sync_duration_review(meta_id, **TOL)
    review = await _review(repo, media_id)
    assert review is not None and review.status is IdentityReviewStatus.PENDING
    context = [d for d in review.differences if d.get("context") == "mgs_edition"]
    assert context == [{"context": "mgs_edition", "site": "mgstage", "runtime": 300, "matched": False}]


async def test_existing_pending_review_is_closed_with_mgs_mark_once_snapshot_arrives(repo: Repository) -> None:
    media_id, meta_id = await _film(repo, "ABP-903", DMM)
    await repo.sync_duration_review(meta_id, **TOL)
    review = await _review(repo, media_id)
    assert review is not None and review.status is IdentityReviewStatus.PENDING
    await repo.upsert_metadata("ABP-903", raw={**DMM, "wayback_mgstage": {"runtime": 260}}, merge_raw=False)
    await repo.sync_duration_review(meta_id, **TOL)
    closed = await _review(repo, media_id)
    assert closed is not None and closed.status is IdentityReviewStatus.RESOLVED
    # 追溯: 旧结论进 prior_findings, 本行留着 MGS 配信版的依据 (来自存档旧页).
    assert closed.prior_findings
    assert closed.differences == [
        {"context": "mgs_edition", "site": "wayback_mgstage", "runtime": 260, "matched": True}
    ]


async def test_rejudge_withdraws_when_cached_mgs_snapshot_matches(repo: Repository) -> None:
    media_id, meta_id = await _film(repo, "ABP-904", DMM)
    await repo.sync_duration_review(meta_id, **TOL)
    review = await _review(repo, media_id)
    assert review is not None and review.id is not None
    await repo.upsert_metadata("ABP-904", raw={**DMM, **MGS}, merge_raw=False)
    p = await preview(repo, RejudgeKind.IDENTITY)
    assert outcome_of(p, review.id) is RejudgeOutcome.WITHDRAW
    await run(repo, RejudgeKind.IDENTITY, token=p.token)
    done = await repo.get_identity_review(review.id)
    assert done is not None and done.status is IdentityReviewStatus.RESOLVED
    assert done.differences[0]["matched"] is True and done.differences[0]["site"] == "mgstage"


@pytest.mark.parametrize(
    ("number", "raw", "expected"),
    [
        ("ABP-905", DMM, RejudgeOutcome.NEEDS_RESCRAPE),  # MGS 厂牌、库里没有 MGS 快照: 补抓
        (
            "ABP-906",
            {**DMM, "mgstage": {"runtime": 300}},
            RejudgeOutcome.RETAG,
        ),  # 已有 MGS 快照但对不上: 不补抓 (数字变了才改写)
        ("ABP-907", {**DMM, "wayback_mgstage": {"runtime": 300}}, RejudgeOutcome.RETAG),  # 存档旧页也算
        ("DUMMYX-908", DMM, RejudgeOutcome.KEEP),  # 不属于 MGS 厂牌: 不补抓
    ],
)
async def test_rejudge_asks_for_mgs_only_when_missing(
    repo: Repository, number: str, raw: dict, expected: RejudgeOutcome
) -> None:
    media_id, meta_id = await _film(repo, number, raw)
    await repo.sync_duration_review(meta_id, **TOL)
    review = await _review(repo, media_id)
    assert review is not None and review.id is not None
    p = await preview(repo, RejudgeKind.IDENTITY)
    got = outcome_of(p, review.id)
    if expected is RejudgeOutcome.RETAG:
        assert got in (RejudgeOutcome.KEEP, RejudgeOutcome.RETAG)  # 都不是补抓
    else:
        assert got is expected


async def test_rescrape_requests_only_mgs_sites_and_is_not_repeated(repo: Repository) -> None:
    media_id, meta_id = await _film(repo, "ABP-909", DMM)
    await repo.sync_duration_review(meta_id, **TOL)
    review = await _review(repo, media_id)
    assert review is not None and review.id is not None
    result = await run(repo, RejudgeKind.IDENTITY, rescrape_needed=True)
    assert result.rescrape_metadata_ids == [meta_id]
    tasks = await repo.list_tasks(task_types=[TaskType.SCRAPE], limit=10)
    assert len(tasks) == 1
    payload = tasks[0].payload
    assert payload["only_sites"] == ["mgstage", "wayback_mgstage"]  # 补抓只请求这两个站, 其余只读快照
    assert payload["parts"] == ["metadata"]
    # 记一笔「已排过补抓」: 补抓没拿到时下一次重审不再重复排.
    marked = await repo.get_identity_review(review.id)
    assert marked is not None and any(d.get("context") == "mgs_probe" for d in marked.differences)
    again = await preview(repo, RejudgeKind.IDENTITY)
    assert outcome_of(again, review.id) is RejudgeOutcome.KEEP
    # 刷新说明时记号不丢.
    await repo.sync_duration_review(meta_id, **TOL)
    kept = await repo.get_identity_review(review.id)
    assert kept is not None and any(d.get("context") == "mgs_probe" for d in kept.differences)


async def test_other_source_matching_the_file_still_reports(repo: Repository) -> None:
    """只认 MGS 配信页: 别的来源 (这里是 javdb) 对上文件, 仍按片长不符报, 留给人看."""
    media_id, meta_id = await _film(repo, "ABP-910", {**DMM, "javdb": {"runtime": 260}})
    await repo.sync_duration_review(meta_id, **TOL)
    review = await _review(repo, media_id)
    assert review is not None and review.status is IdentityReviewStatus.PENDING
    p = await preview(repo, RejudgeKind.IDENTITY)
    assert review.id is not None and outcome_of(p, review.id) is not RejudgeOutcome.WITHDRAW


async def test_expired_probe_mark_allows_another_rescrape(repo: Repository) -> None:
    media_id, meta_id = await _film(repo, "ABP-911", DMM)
    await repo.sync_duration_review(meta_id, **TOL)
    review = await _review(repo, media_id)
    assert review is not None and review.id is not None
    await run(repo, RejudgeKind.IDENTITY, rescrape_needed=True)
    marked = await repo.get_identity_review(review.id)
    assert marked is not None and mgs_probe_fresh(marked.differences)
    # 31 天前记的: 过期, 重审又会要补抓, 再排一次后记号换成新的.
    old = (datetime.now(UTC) - timedelta(days=31)).isoformat()
    async with repo._write_session() as session:  # 测试里直接改记号时间
        row = await session.get(IdentityReview, review.id)
        assert row is not None
        row.differences = [{"context": "mgs_probe", "at": old}]
        session.add(row)
        await session.commit()
    p = await preview(repo, RejudgeKind.IDENTITY)
    assert outcome_of(p, review.id) is RejudgeOutcome.NEEDS_RESCRAPE
    await run(repo, RejudgeKind.IDENTITY, rescrape_needed=True)
    again = await repo.get_identity_review(review.id)
    assert again is not None and mgs_probe_fresh(again.differences)
    assert next(d for d in again.differences if d.get("context") == "mgs_probe")["at"] != old


async def test_no_probe_mark_without_rescrape_request(repo: Repository) -> None:
    """只预估 / 没要求排补抓时不打记号."""
    media_id, meta_id = await _film(repo, "ABP-912", DMM)
    await repo.sync_duration_review(meta_id, **TOL)
    review = await _review(repo, media_id)
    assert review is not None and review.id is not None
    await run(repo, RejudgeKind.IDENTITY, rescrape_needed=False)
    after = await repo.get_identity_review(review.id)
    assert after is not None and not any(d.get("context") == "mgs_probe" for d in after.differences)
