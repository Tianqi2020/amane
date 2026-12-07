from collections.abc import Sequence
from dataclasses import dataclass

from sqlmodel import col, delete, func, select

from ..models import Metadata, NfoFieldReview, NfoReviewChoice, NfoReviewStatus
from ..repo_types import _utcnow
from .base import RepositoryMixinBase, acquire_write_lock


@dataclass(frozen=True)
class NfoReviewRow:
    review: NfoFieldReview
    number: str
    title: str | None


class NfoReviewsRepoMixin(RepositoryMixinBase):
    async def replace_nfo_reviews(self, metadata_id: int, reviews: Sequence[NfoFieldReview]) -> None:
        """整体替换该条目的判定记录: 重新导入后, 上次判过而这次不再冲突的字段不留旧行."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            await session.exec(delete(NfoFieldReview).where(col(NfoFieldReview.metadata_id) == metadata_id))
            for review in reviews:
                review.metadata_id = metadata_id
                session.add(review)
            await session.commit()

    async def list_nfo_reviews(
        self,
        *,
        status: NfoReviewStatus | None = None,
        metadata_id: int | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[list[NfoReviewRow], int]:
        """按条目、字段排序; 返回本页与总数."""
        async with self._session() as session:
            base = select(NfoFieldReview, Metadata.number, Metadata.title).join(
                Metadata, col(Metadata.id) == col(NfoFieldReview.metadata_id)
            )
            count_stmt = select(func.count()).select_from(NfoFieldReview)
            if status is not None:
                base = base.where(col(NfoFieldReview.status) == status)
                count_stmt = count_stmt.where(col(NfoFieldReview.status) == status)
            if metadata_id is not None:
                base = base.where(col(NfoFieldReview.metadata_id) == metadata_id)
                count_stmt = count_stmt.where(col(NfoFieldReview.metadata_id) == metadata_id)
            stmt = base.order_by(col(NfoFieldReview.metadata_id), col(NfoFieldReview.id)).offset(offset).limit(limit)
            rows = (await session.exec(stmt)).all()
            total = (await session.exec(count_stmt)).one()
            return [NfoReviewRow(review=r, number=number, title=title) for r, number, title in rows], total

    async def get_nfo_review(self, review_id: int) -> NfoFieldReview | None:
        async with self._session() as session:
            return await session.get(NfoFieldReview, review_id)

    async def mark_nfo_review_manual(self, review_id: int, choice: NfoReviewChoice) -> NfoFieldReview | None:
        """记下人工的选择; 条目字段的写入由调用方经 ``update_metadata(MANUAL)`` 完成. 不存在返回 None."""
        async with self._write_session() as session:
            review = await session.get(NfoFieldReview, review_id)
            if review is None:
                return None
            review.status = NfoReviewStatus.MANUAL
            review.choice = choice
            review.updated_at = _utcnow()
            session.add(review)
            await session.commit()
            await session.refresh(review)
            return review
