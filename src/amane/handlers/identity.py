"""身份待审: 旧 NFO 导入没能确认视频就是刮到的这部片时, 整理前搁置该文件, 直到人工确认."""

from typing import TYPE_CHECKING

from ..db.models import IdentityResolution, IdentityReview, IdentityReviewStatus

if TYPE_CHECKING:
    from ..db.models import MediaFile
    from ..db.repository import Repository
    from .legacy_nfo import IdentityFinding


async def identity_gate(repo: Repository, media_file: MediaFile) -> IdentityReview | None:
    """文件有待确认的身份审核、或所属影片有待确认的片长不符审核时返回它 (不可整理), 否则 None."""
    if media_file.id is None:
        return None
    review = await repo.get_identity_review_by_media(media_file.id)
    if review is not None and review.status is IdentityReviewStatus.PENDING:
        return review
    if media_file.metadata_id is not None:
        # 片长不符是整部影片的问题 (审核只挂在第一个文件上): 同一影片的其余分段一并拦下, 确认后一起放行.
        return await repo.get_pending_duration_review_for_metadata(media_file.metadata_id)
    return None


async def record_identity(
    repo: Repository, media_file_id: int, metadata_id: int, finding: IdentityFinding | None
) -> None:
    """按本次旧 NFO 导入的结论更新身份待审.

    ``finding`` 为 None (差别不大, 或判定是同一部且把握够高) 时清掉该文件旧的待审; 否则记 / 刷新待审.
    """
    if finding is None:
        await repo.clear_pending_identity(media_file_id, IdentityResolution.RECHECKED)
        return
    await repo.hold_identity(
        media_file_id,
        metadata_id,
        verdict=finding.verdict,
        confidence=finding.confidence,
        reason=finding.reason,
        file_duration=finding.file_duration,
        difference_reasons=finding.difference_reasons,
        differences=finding.differences,
    )
