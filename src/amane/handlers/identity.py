"""身份待审: 旧 NFO 导入没能确认视频就是刮到的这部片时, 整理前搁置该文件, 直到人工确认."""

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from ..aggregate.reconcile import DifferenceReason
from ..db.models import IdentityResolution, IdentityReview, IdentityReviewStatus, IdentityVerdict
from .legacy_nfo import IdentityFinding

if TYPE_CHECKING:
    from ..db.models import MediaFile
    from ..db.repository import Repository


async def identity_gate(repo: Repository, media_file: MediaFile) -> IdentityReview | None:
    """文件有待确认的身份审核时返回它 (不可整理), 否则 None."""
    if media_file.id is None:
        return None
    review = await repo.get_identity_review_by_media(media_file.id)
    if review is not None and review.status is IdentityReviewStatus.PENDING:
        return review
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


_DIMENSION_LABEL = {"date": "日期", "runtime": "时长", "actors": "演员", "title": "标题"}


def source_identity_finding(
    excluded_sources: Sequence[Mapping[str, Any]], file_duration: float | None
) -> IdentityFinding | None:
    """站级身份核对里「要人看」的排除 (``needs_review``) 汇成一份待审结论; 没有则 None.

    差异行沿用 ``{field, nfo, online}`` 并带 ``site``: ``nfo`` 是主群取值, ``online`` 是被排除站的取值.
    """
    flagged = [item for item in excluded_sources if item.get("needs_review")]
    if not flagged:
        return None
    parts: list[str] = []
    differences: list[dict[str, Any]] = []
    for item in flagged:
        dimensions: list[str] = list(item.get("dimensions", []))
        labels = "、".join(_DIMENSION_LABEL.get(d, d) for d in dimensions)
        main = "、".join(item.get("conflicts_with", []))
        parts.append(f"{item['site']} 与 {main} 不是同一部 ({labels})")
        differences.extend(dict(row) for row in item.get("differences", []))
    return IdentityFinding(
        verdict=IdentityVerdict.UNDECIDED,
        confidence=None,
        reason="网上来源之间认成了不同的片: " + "; ".join(parts),
        file_duration=file_duration,
        difference_reasons=[str(DifferenceReason.SOURCE_CONFLICT)],
        differences=differences,
    )


def merge_identity_findings(*findings: IdentityFinding | None) -> IdentityFinding | None:
    """旧 NFO 的结论与站级核对的结论合并: 任一有就保留, 都没有才是 None. 先给出的结论决定判定与把握."""
    present = [f for f in findings if f is not None]
    if not present:
        return None
    first = present[0]
    if len(present) == 1:
        return first
    reasons = list(dict.fromkeys(r for f in present for r in f.difference_reasons))
    return IdentityFinding(
        verdict=first.verdict,
        confidence=first.confidence,
        reason="; ".join(f.reason for f in present if f.reason),
        file_duration=first.file_duration,
        difference_reasons=reasons,
        differences=[row for f in present for row in f.differences],
    )


async def clear_source_conflict(repo: Repository, media_file_id: int) -> None:
    """没有旧 NFO 的刮削没有新结论时, 只清掉站级核对留下的待审; 旧 NFO 留下的待审不属于这次判断, 保持不动."""
    review = await repo.get_identity_review_by_media(media_file_id)
    if (
        review is not None
        and review.status is IdentityReviewStatus.PENDING
        and list(review.difference_reasons) == [str(DifferenceReason.SOURCE_CONFLICT)]
    ):
        await repo.clear_pending_identity(media_file_id, IdentityResolution.RECHECKED)
