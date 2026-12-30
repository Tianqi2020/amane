"""identity_reviews: 拦下 / 清除 / 列表."""

from typing import TYPE_CHECKING

import pytest

from amane.db.models import IdentityResolution, IdentityReviewStatus, IdentityVerdict

if TYPE_CHECKING:
    from amane.db.repository import Repository


async def _seed(repo: Repository, number: str = "AIAV-001") -> tuple[int, int]:
    meta = await repo.upsert_metadata(number, title="标题")
    assert meta.id is not None
    library = await repo.create_library(name="lib", path=f"/lib-{number}")
    assert library.id is not None
    media = await repo.create_media_file(library_id=library.id, path=f"/lib-{number}/{number}.mp4")
    assert media.id is not None
    return media.id, meta.id


async def _hold(repo: Repository, media_id: int, meta_id: int, verdict: IdentityVerdict = IdentityVerdict.NO):
    return await repo.hold_identity(
        media_id,
        meta_id,
        verdict=verdict,
        confidence=0.9,
        reason="理由",
        file_duration=6000,
        difference_reasons=["actors_disjoint"],
        differences=[{"field": "actors", "nfo": ["甲"], "online": ["乙"]}],
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_hold_upserts_and_resolve_then_hold_returns_to_pending(repo: Repository) -> None:
    media_id, meta_id = await _seed(repo)
    first = await _hold(repo, media_id, meta_id)
    second = await _hold(repo, media_id, meta_id, IdentityVerdict.UNDECIDED)
    assert first.id == second.id and second.verdict is IdentityVerdict.UNDECIDED
    assert (await repo.list_identity_reviews())[1] == 1

    assert first.id is not None
    resolved = await repo.resolve_identity(first.id, IdentityResolution.RECHECKED)
    assert resolved is not None and resolved.status is IdentityReviewStatus.RESOLVED
    held = await _hold(repo, media_id, meta_id)
    assert (held.status, held.resolution) == (IdentityReviewStatus.PENDING, None)
    assert held.differences == [{"field": "actors", "nfo": ["甲"], "online": ["乙"]}]


@pytest.mark.asyncio(loop_scope="function")
async def test_confirmed_review_stays_resolved_on_same_differences(repo: Repository) -> None:
    """人工确认过「是同一部」: 同一文件重刮得到同样 (或更少) 的差别, 不再回到待审."""
    media_id, meta_id = await _seed(repo)
    first = await _hold(repo, media_id, meta_id)
    assert first.id is not None
    await repo.resolve_identity(first.id, IdentityResolution.CONFIRMED)
    again = await _hold(repo, media_id, meta_id, IdentityVerdict.LOW_CONFIDENCE)
    assert (again.status, again.resolution) == (IdentityReviewStatus.RESOLVED, IdentityResolution.CONFIRMED)
    assert (await repo.list_identity_reviews(status=IdentityReviewStatus.PENDING))[1] == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_confirmed_review_reopens_on_new_difference_or_other_metadata(repo: Repository) -> None:
    media_id, meta_id = await _seed(repo)
    first = await _hold(repo, media_id, meta_id)
    assert first.id is not None
    await repo.resolve_identity(first.id, IdentityResolution.CONFIRMED)
    # 出现确认时没有的差别字段: 重新待审.
    held = await repo.hold_identity(
        media_id,
        meta_id,
        verdict=IdentityVerdict.NO,
        confidence=0.9,
        reason="理由",
        file_duration=6000,
        difference_reasons=["actors_disjoint", "title"],
        differences=[
            {"field": "actors", "nfo": ["甲"], "online": ["乙"]},
            {"field": "title", "nfo": "a", "online": "b"},
        ],
    )
    assert held.status is IdentityReviewStatus.PENDING
    # 确认之后条目换成另一部: 也重新待审.
    await repo.resolve_identity(held.id or 0, IdentityResolution.CONFIRMED)
    other = await repo.upsert_metadata("AIAV-002", title="别的")
    assert other.id is not None
    moved = await _hold(repo, media_id, other.id)
    assert moved.status is IdentityReviewStatus.PENDING


@pytest.mark.asyncio(loop_scope="function")
async def test_clear_pending_only_when_pending(repo: Repository) -> None:
    media_id, meta_id = await _seed(repo)
    assert await repo.clear_pending_identity(media_id, IdentityResolution.RECHECKED) is False
    await _hold(repo, media_id, meta_id)
    assert await repo.clear_pending_identity(media_id, IdentityResolution.RECHECKED) is True
    assert await repo.clear_pending_identity(media_id, IdentityResolution.RECHECKED) is False


_OLD_FINDING = {
    "verdict": "no",
    "confidence": 0.9,
    "reason": "理由",
    "file_duration": 6000,
    "difference_reasons": ["actors_disjoint"],
    "differences": [{"field": "actors", "nfo": ["甲"], "online": ["乙"]}],
}


@pytest.mark.asyncio(loop_scope="function")
async def test_recheck_passed_clears_old_finding_and_keeps_it_traceable(repo: Repository) -> None:
    """Q183: 结案为重新核对通过时, 旧结论 (verdict=no 等) 从本行清掉, 原值记进 prior_findings."""
    media_id, meta_id = await _seed(repo)
    await _hold(repo, media_id, meta_id)
    assert await repo.clear_pending_identity(media_id, IdentityResolution.RECHECKED) is True
    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None
    assert (review.status, review.resolution) == (IdentityReviewStatus.RESOLVED, IdentityResolution.RECHECKED)
    assert review.verdict is None and review.confidence is None and review.reason == ""
    assert review.file_duration is None and review.difference_reasons == [] and review.differences == []
    assert review.prior_findings is not None and len(review.prior_findings) == 1
    prior = {k: v for k, v in review.prior_findings[0].items() if k != "settled_at"}
    assert prior == _OLD_FINDING
    assert review.prior_findings[0]["settled_at"]


@pytest.mark.asyncio(loop_scope="function")
async def test_recheck_passed_history_accumulates_across_rounds(repo: Repository) -> None:
    media_id, meta_id = await _seed(repo)
    await _hold(repo, media_id, meta_id)
    await repo.clear_pending_identity(media_id, IdentityResolution.RECHECKED)
    held = await _hold(repo, media_id, meta_id, IdentityVerdict.LOW_CONFIDENCE)  # 再次被拦下: 回到待确认, 带新结论
    assert held.status is IdentityReviewStatus.PENDING and held.verdict is IdentityVerdict.LOW_CONFIDENCE
    assert held.prior_findings is not None and len(held.prior_findings) == 1  # 历史不因再次拦下而丢
    await repo.clear_pending_identity(media_id, IdentityResolution.RECHECKED)
    review = await repo.get_identity_review_by_media(media_id)
    assert review is not None and review.verdict is None
    assert [f["verdict"] for f in review.prior_findings or []] == ["no", "low_confidence"]


@pytest.mark.asyncio(loop_scope="function")
async def test_settle_with_no_finding_also_archives_old_finding(repo: Repository) -> None:
    media_id, meta_id = await _seed(repo)
    held = await _hold(repo, media_id, meta_id)
    assert held.id is not None
    settled = await repo.settle_identity_review(
        held.id, snapshot_updated_at=held.updated_at, snapshot_metadata_id=meta_id, finding=None
    )
    assert settled is not None and settled.resolution is IdentityResolution.RECHECKED
    assert settled.verdict is None and settled.reason == "" and settled.differences == []
    assert settled.prior_findings is not None and settled.prior_findings[0]["verdict"] == "no"


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    "resolution", [IdentityResolution.CONFIRMED, IdentityResolution.NFO, IdentityResolution.ONLINE]
)
async def test_other_resolutions_keep_finding(repo: Repository, resolution: IdentityResolution) -> None:
    """人工结案 (放行 / 选旧 NFO / 选网上) 的行为不变: 判定、理由、差别都留着."""
    media_id, meta_id = await _seed(repo)
    held = await _hold(repo, media_id, meta_id)
    assert held.id is not None
    resolved = await repo.resolve_identity(held.id, resolution)
    assert resolved is not None and resolved.resolution is resolution
    assert resolved.verdict is IdentityVerdict.NO and resolved.reason == "理由" and resolved.confidence == 0.9
    assert resolved.differences == [{"field": "actors", "nfo": ["甲"], "online": ["乙"]}]
    assert resolved.prior_findings is None


@pytest.mark.asyncio(loop_scope="function")
async def test_list_filters_by_status(repo: Repository) -> None:
    media_id, meta_id = await _seed(repo)
    await _hold(repo, media_id, meta_id)
    rows, total = await repo.list_identity_reviews(status=IdentityReviewStatus.PENDING)
    assert total == 1 and rows[0].number == "AIAV-001" and rows[0].path.endswith("AIAV-001.mp4")
    assert (await repo.list_identity_reviews(status=IdentityReviewStatus.RESOLVED))[1] == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_confirmed_review_reopens_on_different_value_or_llm_no(repo: Repository) -> None:
    media_id, meta_id = await _seed(repo)
    first = await _hold(repo, media_id, meta_id)
    assert first.id is not None
    await repo.resolve_identity(first.id, IdentityResolution.CONFIRMED)

    async def hold(verdict: IdentityVerdict, online: list[str]):
        return await repo.hold_identity(
            media_id,
            meta_id,
            verdict=verdict,
            confidence=0.5,
            reason="r",
            file_duration=1,
            difference_reasons=["actors_disjoint"],
            differences=[{"field": "actors", "nfo": ["甲"], "online": online}],
        )

    # 同一字段、网上的值换成另一批演员: 是新的差别.
    assert (await hold(IdentityVerdict.UNDECIDED, ["丙"])).status is IdentityReviewStatus.PENDING
    await repo.resolve_identity(first.id, IdentityResolution.CONFIRMED)
    # 大模型这次明确判「不是」: 一律回待审, 哪怕差别没变.
    assert (await hold(IdentityVerdict.NO, ["乙"])).status is IdentityReviewStatus.PENDING


@pytest.mark.asyncio(loop_scope="function")
async def test_confirmed_review_ignores_title_value_changes(repo: Repository) -> None:
    media_id, meta_id = await _seed(repo)

    async def hold(online: str):
        return await repo.hold_identity(
            media_id,
            meta_id,
            verdict=IdentityVerdict.UNDECIDED,
            confidence=None,
            reason="",
            file_duration=None,
            difference_reasons=["title"],
            differences=[{"field": "title", "nfo": "旧", "online": online}],
        )

    first = await hold("标题甲")
    assert first.id is not None
    await repo.resolve_identity(first.id, IdentityResolution.CONFIRMED)
    assert (await hold("标题甲 (改)")).status is IdentityReviewStatus.RESOLVED


@pytest.mark.asyncio(loop_scope="function")
async def test_confirmed_review_ignores_list_order(repo: Repository) -> None:
    media_id, meta_id = await _seed(repo)

    async def hold(online: list[str]):
        return await repo.hold_identity(
            media_id,
            meta_id,
            verdict=IdentityVerdict.UNDECIDED,
            confidence=None,
            reason="",
            file_duration=None,
            difference_reasons=["actors_disjoint"],
            differences=[{"field": "actors", "nfo": ["甲"], "online": online}],
        )

    first = await hold(["乙", "丙"])
    assert first.id is not None
    await repo.resolve_identity(first.id, IdentityResolution.CONFIRMED)
    assert (await hold(["丙", "乙"])).status is IdentityReviewStatus.RESOLVED


@pytest.mark.asyncio(loop_scope="function")
async def test_clear_pending_keeps_choice_made_between_read_and_write(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork, Q380) 程序读到「待确认」之后用户在审核页处理了: 写锁内复核, 用户的选择与撤销依据不被盖掉."""
    media_id, meta_id = await _seed(repo)
    await _hold(repo, media_id, meta_id)
    read = repo.get_identity_review_by_media
    prev_state = {"status": "pending", "resolution": None, "released_sites": ["javdb"]}

    async def read_then_user_clicks(media_file_id: int):
        review = await read(media_file_id)
        assert review is not None and review.id is not None
        await repo.resolve_identity(review.id, IdentityResolution.ONLINE, only_pending=True, prev_state=prev_state)
        return review

    monkeypatch.setattr(repo, "get_identity_review_by_media", read_then_user_clicks)
    assert await repo.clear_pending_identity(media_id, IdentityResolution.RECHECKED) is False
    after = await read(media_id)
    assert after is not None
    assert (after.status, after.resolution) == (IdentityReviewStatus.RESOLVED, IdentityResolution.ONLINE)
    assert after.prev_state == prev_state
    assert after.verdict is IdentityVerdict.NO and after.prior_findings is None
