from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import NamedTuple

from sqlalchemy import and_, or_
from sqlmodel import col, delete, func, select

from ...parsing import ContentType
from ..models import (
    IdentityReview,
    IdentityReviewStatus,
    IdentityVerdict,
    MediaFile,
    Metadata,
    NfoFieldReview,
    NfoReviewChoice,
    NfoReviewStatus,
)
from ..repo_types import _utcnow
from .base import RepositoryMixinBase, acquire_write_lock, chunks


@dataclass(frozen=True)
class NfoReviewRow:
    review: NfoFieldReview
    number: str
    title: str | None


class ReadjudicateFile(NamedTuple):
    media_id: int
    library_id: int
    number: str
    content_type: ContentType


class NfoReviewsRepoMixin(RepositoryMixinBase):
    async def list_unadjudicated_files(self, *, library_id: int | None = None) -> list[ReadjudicateFile]:
        """待审记录里「没有经过大模型」的条目所关联的文件, 每个文件一行, 按文件 id 升序.

        「没有经过大模型」按记录本身判定, 大模型给出过结论 (哪怕把握低或判无法判断并写了理由) 的不算, 人工已处理的不算:
        - 字段审核: ``PENDING`` 且 ``confidence`` 为空且 ``reason`` 为空. 裁决器缺失或请求失败 / 答复无法解析时
          都是这样的记录 (``apply_import``); 大模型答 undecided 时 ``reason`` 通常有内容, 把握低时 ``confidence`` 有值;
        - 身份审核: ``PENDING`` 且 verdict 为 ``UNAVAILABLE`` (没有裁决器), 或为 ``UNDECIDED`` 且 ``confidence`` 与 ``reason`` 都空.
        """
        field_stmt = (
            select(MediaFile, Metadata)
            .join(Metadata, col(Metadata.id) == col(MediaFile.metadata_id))
            .where(
                col(MediaFile.metadata_id).in_(
                    select(col(NfoFieldReview.metadata_id)).where(
                        col(NfoFieldReview.status) == NfoReviewStatus.PENDING,
                        col(NfoFieldReview.confidence).is_(None),
                        col(NfoFieldReview.reason) == "",
                    )
                )
            )
        )
        identity_stmt = (
            select(MediaFile, Metadata)
            .join(Metadata, col(Metadata.id) == col(MediaFile.metadata_id))
            .where(
                col(MediaFile.id).in_(
                    select(col(IdentityReview.media_file_id)).where(
                        col(IdentityReview.status) == IdentityReviewStatus.PENDING,
                        or_(
                            col(IdentityReview.verdict) == IdentityVerdict.UNAVAILABLE,
                            and_(
                                col(IdentityReview.verdict) == IdentityVerdict.UNDECIDED,
                                col(IdentityReview.confidence).is_(None),
                                col(IdentityReview.reason) == "",
                            ),
                        ),
                    )
                )
            )
        )
        found: dict[int, ReadjudicateFile] = {}
        async with self._session() as session:
            for stmt in (field_stmt, identity_stmt):
                if library_id is not None:
                    stmt = stmt.where(col(MediaFile.library_id) == library_id)
                for media, meta in (await session.exec(stmt)).all():
                    if media.id is not None:
                        found[media.id] = ReadjudicateFile(media.id, media.library_id, meta.number, meta.content_type)
        return [found[key] for key in sorted(found)]

    async def replace_nfo_reviews(self, metadata_id: int, reviews: Sequence[NfoFieldReview]) -> None:
        """整体替换该条目的判定记录: 重新导入后, 上次判过而这次不再冲突的字段不留旧行."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            await session.exec(delete(NfoFieldReview).where(col(NfoFieldReview.metadata_id) == metadata_id))
            for review in reviews:
                review.metadata_id = metadata_id
                session.add(review)
            await session.commit()

    async def clear_stale_reviews(
        self, *, metadata_ids: Collection[int], media_file_ids: Collection[int]
    ) -> tuple[int, int]:
        """重新刮削前清掉范围内上一轮的待审: 返回 (字段审核条数, 身份审核条数).

        - 字段审核只删 ``PENDING`` / ``LLM`` (大模型的判定也可能是错的); ``MANUAL`` 保留.
        - 身份审核只删 ``PENDING``: 是否暂扣只看这一行 (``identity_gate``), 删掉即解除; 重刮若仍有差别会重新 ``hold_identity``.
          ``RESOLVED`` (含人工确认) 保留, 它是「同一份旧 NFO 不反复确认」的记忆.
        同一事务提交; 不动条目字段、旧 NFO 快照、评分 / 标签 / 译文缓存.
        """
        meta_ids = sorted(set(metadata_ids))
        file_ids = sorted(set(media_file_ids))
        fields = identities = 0
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for chunk in chunks(meta_ids):
                result = await session.exec(
                    delete(NfoFieldReview).where(
                        col(NfoFieldReview.metadata_id).in_(chunk),
                        col(NfoFieldReview.status).in_([NfoReviewStatus.PENDING, NfoReviewStatus.LLM]),
                    )
                )
                fields += result.rowcount
            for chunk in chunks(file_ids):
                result = await session.exec(
                    delete(IdentityReview).where(
                        col(IdentityReview.media_file_id).in_(chunk),
                        col(IdentityReview.status) == IdentityReviewStatus.PENDING,
                    )
                )
                identities += result.rowcount
            await session.commit()
        return fields, identities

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
