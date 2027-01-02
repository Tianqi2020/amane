from dataclasses import dataclass
from typing import Any

from sqlmodel import col, func, select

from ...undo.capture import staged
from ..models import (
    MediaFile,
    Metadata,
    SeriesFolderResolution,
    SeriesFolderReview,
    SeriesFolderReviewStatus,
    SortOrder,
)
from ..repo_types import _utcnow
from ..review_sort import SeriesFolderReviewSortField, order_clauses
from ..task_group_context import stamp_group
from .base import RepositoryMixinBase, acquire_write_lock
from .review_record import keep_conclusion


@dataclass(frozen=True)
class SeriesFolderReviewRow:
    review: SeriesFolderReview
    number: str
    title: str | None
    path: str
    raw: dict[str, dict[str, Any]]
    """各来源的原始数据, 按站点名."""


class SeriesFolderReviewsRepoMixin(RepositoryMixinBase):
    async def get_series_folder_review(self, review_id: int) -> SeriesFolderReview | None:
        async with self._session() as session:
            return await session.get(SeriesFolderReview, review_id)

    async def get_series_folder_review_by_media(self, media_file_id: int) -> SeriesFolderReview | None:
        async with self._session() as session:
            stmt = select(SeriesFolderReview).where(col(SeriesFolderReview.media_file_id) == media_file_id)
            return (await session.exec(stmt)).first()

    async def hold_series_folder(
        self,
        media_file_id: int,
        metadata_id: int,
        folder_name: str,
        series: str | None,
        studio: str | None,
        publisher: str | None,
    ) -> SeriesFolderReview:
        """拦下一个文件: 新建或改回待确认, 刷新快照, 清掉上次的处理结果."""
        async with self._write_session() as session, staged(session) as records:
            await acquire_write_lock(session)
            stmt = select(SeriesFolderReview).where(col(SeriesFolderReview.media_file_id) == media_file_id)
            review = (await session.exec(stmt)).first()
            entry = None
            if review is not None and review.status is SeriesFolderReviewStatus.RESOLVED:  # (fork, Q627)
                assert review.id is not None
                entry = await keep_conclusion(records, "series_folder_reviews", review.id, folder_name)
            if review is None:
                review = SeriesFolderReview(
                    media_file_id=media_file_id,
                    metadata_id=metadata_id,
                    folder_name=folder_name,
                    status=SeriesFolderReviewStatus.PENDING,
                )
            review.metadata_id = metadata_id
            review.folder_name = folder_name
            review.series = series
            stamp_group(review)
            review.studio = studio
            review.publisher = publisher
            review.status = SeriesFolderReviewStatus.PENDING
            review.resolution = None
            review.approved_series = None
            review.updated_at = _utcnow()
            session.add(review)
            if entry is not None:
                await entry.stage()
            await records.commit()
            await session.refresh(review)
            return review

    async def resolve_series_folder(
        self,
        review_id: int,
        resolution: SeriesFolderResolution,
        approved_series: str | None = None,
    ) -> SeriesFolderReview | None:
        """记为已处理. 不存在返回 None."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            review = await session.get(SeriesFolderReview, review_id)
            if review is None:
                return None
            review.status = SeriesFolderReviewStatus.RESOLVED
            review.resolution = resolution
            review.approved_series = approved_series
            review.updated_at = _utcnow()
            session.add(review)
            await session.commit()
            await session.refresh(review)
            return review

    async def list_series_folder_reviews(
        self,
        *,
        status: SeriesFolderReviewStatus | None = None,
        offset: int = 0,
        limit: int = 50,
        sort: SeriesFolderReviewSortField | None = None,
        order: SortOrder | None = None,
    ) -> tuple[list[SeriesFolderReviewRow], int]:
        """默认按更新时间倒序, ``sort`` 给定时按所选字段; 返回本页与总数."""
        async with self._session() as session:
            base = (
                select(SeriesFolderReview, Metadata, MediaFile)
                .join(Metadata, col(Metadata.id) == col(SeriesFolderReview.metadata_id))
                .join(MediaFile, col(MediaFile.id) == col(SeriesFolderReview.media_file_id))
            )
            count_stmt = select(func.count()).select_from(SeriesFolderReview)
            if status is not None:
                base = base.where(col(SeriesFolderReview.status) == status)
                count_stmt = count_stmt.where(col(SeriesFolderReview.status) == status)
            clauses = order_clauses(
                {
                    SeriesFolderReviewSortField.NUMBER: [col(Metadata.number)],
                    SeriesFolderReviewSortField.FOLDER: [col(SeriesFolderReview.folder_name)],
                    SeriesFolderReviewSortField.SERIES: [col(SeriesFolderReview.series)],
                    SeriesFolderReviewSortField.STATUS: [col(SeriesFolderReview.status)],
                    SeriesFolderReviewSortField.UPDATED_AT: [col(SeriesFolderReview.updated_at)],
                },
                sort,
                order,
                [col(SeriesFolderReview.updated_at).desc(), col(SeriesFolderReview.id).desc()],
            )
            stmt = base.order_by(*clauses).offset(offset).limit(limit)
            rows = (await session.exec(stmt)).all()
            total = (await session.exec(count_stmt)).one()
            return [
                SeriesFolderReviewRow(review=r, number=meta.number, title=meta.title, path=media.path, raw=meta.raw)
                for r, meta, media in rows
            ], total
