from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlmodel import col, func, select

from ...parsing import ContentType
from ..models import (
    DuplicateResolution,
    DuplicateReview,
    DuplicateReviewStatus,
    MediaFile,
    Metadata,
)
from ..repo_types import _utcnow
from ..task_group_context import stamp_group
from .base import RepositoryMixinBase, acquire_write_lock, chunks
from .review_record import reviewing

logger = structlog.get_logger()


def _handled_since(review: DuplicateReview, since: datetime) -> bool:
    """``since`` 之后结的案, 且不是程序记的「来源已变」(那种照常按新的查重结果拦下). 库里读回的时间不带时区, 按 UTC."""
    if review.status is not DuplicateReviewStatus.RESOLVED or review.resolution is DuplicateResolution.SOURCE_CHANGED:
        return False
    at = review.updated_at
    return (at if at.tzinfo is not None else at.replace(tzinfo=UTC)) >= since


@dataclass(frozen=True)
class DuplicateReviewRow:
    review: DuplicateReview
    number: str
    title: str | None
    content_type: ContentType
    media: MediaFile | None
    other: MediaFile | None
    """文件行已删除 (处理后移走, 或另一份被删) 时为 None, 显示用 ``review`` 里的路径快照."""
    raw: dict[str, dict[str, Any]] = field(default_factory=dict)
    """条目里各站的原始快照: 内容比对取其中的网上片长."""


class DuplicateAlreadyResolved(Exception):
    """(fork) 查重开始之后这条重复审核已被处理 (或被拦下的文件已不在库里), 按旧的查重结果拦下的写入作废."""


class DuplicateReviewsRepoMixin(RepositoryMixinBase):
    async def get_duplicate_review(self, review_id: int) -> DuplicateReview | None:
        async with self._session() as session:
            return await session.get(DuplicateReview, review_id)

    async def get_duplicate_review_by_media(self, media_file_id: int) -> DuplicateReview | None:
        async with self._session() as session:
            stmt = select(DuplicateReview).where(col(DuplicateReview.media_file_id) == media_file_id)
            return (await session.exec(stmt)).first()

    async def preflight_duplicates(
        self, metadata_ids: Collection[int]
    ) -> tuple[list[MediaFile], list[DuplicateReview]]:
        """(fork) 整库推演查重一次读齐: 这些条目绑定的全部文件 (按 id 升序) 和这些文件的重复审核."""
        files: list[MediaFile] = []
        reviews: list[DuplicateReview] = []
        async with self._session() as session:
            for part in chunks(sorted(metadata_ids)):
                stmt = select(MediaFile).where(col(MediaFile.metadata_id).in_(part)).order_by(col(MediaFile.id))
                files.extend((await session.exec(stmt)).all())
            for part in chunks([f.id for f in files if f.id is not None]):
                review_stmt = select(DuplicateReview).where(col(DuplicateReview.media_file_id).in_(part))
                reviews.extend((await session.exec(review_stmt)).all())
        files.sort(key=lambda f: f.id or 0)
        return files, reviews

    async def list_duplicate_candidates(self, metadata_id: int, exclude_media_file_id: int) -> list[MediaFile]:
        """绑定同一条目、自己不处于待确认重复审核的文件 (不限媒体库), 按 id 升序.

        只做库内可判的筛选; 磁盘是否存在、版本是否相同由调用方判定.
        """
        async with self._session() as session:
            pending = select(col(DuplicateReview.media_file_id)).where(
                col(DuplicateReview.status) == DuplicateReviewStatus.PENDING,
                col(DuplicateReview.media_file_id).is_not(None),
            )
            stmt = (
                select(MediaFile)
                .where(
                    col(MediaFile.metadata_id) == metadata_id,
                    col(MediaFile.id) != exclude_media_file_id,
                    col(MediaFile.id).not_in(pending),
                )
                .order_by(col(MediaFile.id))
            )
            return list((await session.exec(stmt)).all())

    async def hold_duplicate(
        self,
        media_file_id: int,
        other_media_file_id: int,
        metadata_id: int,
        path: str,
        other_path: str,
        *,
        since: datetime | None = None,
    ) -> DuplicateReview:
        """拦下一个文件: 新建或改回待确认, 刷新快照, 清掉上次的处理结果.

        ``since`` 是本次查重开始的时刻: 写锁内复核, 在那之后用户处理过的不改回待确认, 被拦下的文件行已删掉的不写,
        抛 ``DuplicateAlreadyResolved``. 查重开始之前就处理过的照常改回 (之后又出现了新的重复).
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            stmt = select(DuplicateReview).where(col(DuplicateReview.media_file_id) == media_file_id)
            review = (await session.exec(stmt)).first()
            if since is not None:
                handled = review is not None and _handled_since(review, since)
                if handled or await session.get(MediaFile, media_file_id) is None:
                    logger.info(
                        "duplicate review handled during the check, not held again",
                        media_file_id=media_file_id,
                        review_id=review.id if review is not None else None,
                        current_resolution=str(review.resolution) if review is not None else None,
                        file_gone=not handled,
                    )
                    raise DuplicateAlreadyResolved(media_file_id)
            if review is None:
                review = DuplicateReview(
                    media_file_id=media_file_id,
                    other_media_file_id=other_media_file_id,
                    metadata_id=metadata_id,
                    path=path,
                    other_path=other_path,
                    status=DuplicateReviewStatus.PENDING,
                )
            review.other_media_file_id = other_media_file_id
            stamp_group(review)
            review.metadata_id = metadata_id
            review.path = path
            review.other_path = other_path
            review.status = DuplicateReviewStatus.PENDING
            review.resolution = None
            review.approved_other_ids = None
            review.updated_at = _utcnow()
            session.add(review)
            await session.commit()
            await session.refresh(review)
            return review

    async def resolve_duplicate(
        self,
        review_id: int,
        resolution: DuplicateResolution,
        approved_other_ids: list[int] | None = None,
        *,
        path: str | None = None,
        other_path: str | None = None,
        only_pending: bool = False,
        record: str | None = None,  # (fork) 给了就记进修改记录 (标题), 可退回待处理
    ) -> DuplicateReview | None:
        """记为已处理, 路径快照按给定值更新. 不存在返回 None.

        ``only_pending`` 给程序路径用: 写锁内复核仍是待确认, 别处 (用户在审核页) 已处理的不改, 返回现状.
        """
        async with self._write_session() as session, reviewing(session, "review_duplicate") as keep:
            await acquire_write_lock(session)
            review = await session.get(DuplicateReview, review_id)
            if review is None:
                return None
            if only_pending and review.status is not DuplicateReviewStatus.PENDING:
                logger.info(
                    "duplicate review already resolved elsewhere, left as is",
                    review_id=review_id,
                    current_resolution=str(review.resolution),
                    skipped_resolution=str(resolution),
                )
                return review
            if record is not None:
                await keep.watch("duplicate_reviews", review_id)
            review.status = DuplicateReviewStatus.RESOLVED
            review.resolution = resolution
            review.approved_other_ids = approved_other_ids
            if path is not None:
                review.path = path
            if other_path is not None:
                review.other_path = other_path
            review.updated_at = _utcnow()
            session.add(review)
            if record is not None:
                await keep.commit(record, "metadata", review.metadata_id)
            else:
                await session.commit()
            await session.refresh(review)
            return review

    async def reopen_duplicate(self, review_id: int, *, updated_at: datetime) -> None:
        """撤回一次 ``resolve_duplicate``: 改回待处理, 清掉处理结果, 更新时间还原为处理前的值.

        只在处理的后续步骤失败、整个处理撤回时用; 路径快照不动 (撤回的那次处理没有改它).
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            review = await session.get(DuplicateReview, review_id)
            if review is None:
                return
            review.status = DuplicateReviewStatus.PENDING
            review.resolution = None
            review.approved_other_ids = None
            review.updated_at = updated_at
            session.add(review)
            await session.commit()

    async def list_duplicate_reviews(
        self,
        *,
        status: DuplicateReviewStatus | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[list[DuplicateReviewRow], int]:
        """按更新时间倒序; 返回本页与总数. 文件行已删除的一侧为 None."""
        async with self._session() as session:
            base = select(DuplicateReview, Metadata).join(
                Metadata, col(Metadata.id) == col(DuplicateReview.metadata_id)
            )
            count_stmt = select(func.count()).select_from(DuplicateReview)
            if status is not None:
                base = base.where(col(DuplicateReview.status) == status)
                count_stmt = count_stmt.where(col(DuplicateReview.status) == status)
            stmt = (
                base.order_by(col(DuplicateReview.updated_at).desc(), col(DuplicateReview.id).desc())
                .offset(offset)
                .limit(limit)
            )
            rows = (await session.exec(stmt)).all()
            total = (await session.exec(count_stmt)).one()
            file_ids = {
                i for review, _ in rows for i in (review.media_file_id, review.other_media_file_id) if i is not None
            }
            files: dict[int, MediaFile] = {}
            if file_ids:
                found = (await session.exec(select(MediaFile).where(col(MediaFile.id).in_(file_ids)))).all()
                files = {m.id: m for m in found if m.id is not None}
            return [
                DuplicateReviewRow(
                    review=review,
                    number=meta.number,
                    title=meta.title,
                    content_type=meta.content_type,
                    raw=meta.raw or {},
                    media=files.get(review.media_file_id) if review.media_file_id is not None else None,
                    other=files.get(review.other_media_file_id) if review.other_media_file_id is not None else None,
                )
                for review, meta in rows
            ], total

    async def has_pending_duplicate_review(self, metadata_ids: list[int]) -> bool:
        """这些条目里有没有谁名下还有未处理的重复审核."""
        if not metadata_ids:
            return False
        async with self._session() as session:
            stmt = (
                select(col(DuplicateReview.id))
                .where(
                    col(DuplicateReview.metadata_id).in_(metadata_ids),
                    col(DuplicateReview.status) == DuplicateReviewStatus.PENDING,
                )
                .limit(1)
            )
            return (await session.exec(stmt)).first() is not None
