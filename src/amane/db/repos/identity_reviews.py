from dataclasses import dataclass
from typing import Any

from sqlmodel import col, func, select

from ..models import (
    IdentityResolution,
    IdentityReview,
    IdentityReviewStatus,
    IdentityVerdict,
    MediaFile,
    Metadata,
)
from ..repo_types import _utcnow
from .base import RepositoryMixinBase, acquire_write_lock


@dataclass(frozen=True)
class IdentityReviewRow:
    review: IdentityReview
    number: str
    title: str | None
    path: str


class IdentityReviewsRepoMixin(RepositoryMixinBase):
    async def get_identity_review(self, review_id: int) -> IdentityReview | None:
        async with self._session() as session:
            return await session.get(IdentityReview, review_id)

    async def get_identity_review_by_media(self, media_file_id: int) -> IdentityReview | None:
        async with self._session() as session:
            stmt = select(IdentityReview).where(col(IdentityReview.media_file_id) == media_file_id)
            return (await session.exec(stmt)).first()

    async def hold_identity(
        self,
        media_file_id: int,
        metadata_id: int,
        *,
        verdict: IdentityVerdict,
        confidence: float | None,
        reason: str,
        file_duration: float | None,
        difference_reasons: list[str],
        differences: list[dict[str, Any]],
    ) -> IdentityReview:
        """拦下一个文件: 新建或改回待确认, 刷新快照, 清掉上次的处理结果.

        人工已确认「是同一部」的文件不再回到待审, 除非这次的差别比确认时多出了新的字段, 或条目已换成另一部:
        同一份旧 NFO 每次重刮都会产生同样的差别, 不记住确认就会让人反复确认同一件事.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            stmt = select(IdentityReview).where(col(IdentityReview.media_file_id) == media_file_id)
            review = (await session.exec(stmt)).first()
            if (
                review is not None
                and review.status is IdentityReviewStatus.RESOLVED
                and review.resolution is IdentityResolution.CONFIRMED
                and review.metadata_id == metadata_id
                and {str(d.get("field")) for d in differences} <= {str(d.get("field")) for d in review.differences}
            ):
                return review
            if review is None:
                review = IdentityReview(
                    media_file_id=media_file_id,
                    metadata_id=metadata_id,
                    verdict=verdict,
                    status=IdentityReviewStatus.PENDING,
                )
            review.metadata_id = metadata_id
            review.verdict = verdict
            review.confidence = confidence
            review.reason = reason
            review.file_duration = file_duration
            review.difference_reasons = difference_reasons
            review.differences = differences
            review.status = IdentityReviewStatus.PENDING
            review.resolution = None
            review.updated_at = _utcnow()
            session.add(review)
            await session.commit()
            await session.refresh(review)
            return review

    async def resolve_identity(self, review_id: int, resolution: IdentityResolution) -> IdentityReview | None:
        """记为已处理. 不存在返回 None."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            review = await session.get(IdentityReview, review_id)
            if review is None:
                return None
            review.status = IdentityReviewStatus.RESOLVED
            review.resolution = resolution
            review.updated_at = _utcnow()
            session.add(review)
            await session.commit()
            await session.refresh(review)
            return review

    async def clear_pending_identity(self, media_file_id: int, resolution: IdentityResolution) -> bool:
        """该文件有待确认的身份审核时记为已处理, 返回是否有这样一条."""
        review = await self.get_identity_review_by_media(media_file_id)
        if review is None or review.id is None or review.status is not IdentityReviewStatus.PENDING:
            return False
        return await self.resolve_identity(review.id, resolution) is not None

    async def list_identity_reviews(
        self,
        *,
        status: IdentityReviewStatus | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[list[IdentityReviewRow], int]:
        """按更新时间倒序; 返回本页与总数."""
        async with self._session() as session:
            base = (
                select(IdentityReview, Metadata, MediaFile)
                .join(Metadata, col(Metadata.id) == col(IdentityReview.metadata_id))
                .join(MediaFile, col(MediaFile.id) == col(IdentityReview.media_file_id))
            )
            count_stmt = select(func.count()).select_from(IdentityReview)
            if status is not None:
                base = base.where(col(IdentityReview.status) == status)
                count_stmt = count_stmt.where(col(IdentityReview.status) == status)
            stmt = (
                base.order_by(col(IdentityReview.updated_at).desc(), col(IdentityReview.id).desc())
                .offset(offset)
                .limit(limit)
            )
            rows = (await session.exec(stmt)).all()
            total = (await session.exec(count_stmt)).one()
            return [
                IdentityReviewRow(review=r, number=meta.number, title=meta.title, path=media.path)
                for r, meta, media in rows
            ], total
