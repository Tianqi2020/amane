from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import NamedTuple

from sqlalchemy import and_, or_
from sqlmodel import col, delete, func, select

from ...enums import MetadataField, SiteName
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
from .metadata import _LOCK_FIELD_COLUMN


def _untouched_since_import(meta: Metadata, review: NfoFieldReview) -> bool:
    """字段值与来源还是旧 NFO 导入写下的样子 (没被人手改过): 此时该字段的锁来自导入, 可以解开.

    人工写入不记 ``field_sources``, 无法直接认出; 改用「值仍等于导入写入的值」判定. 沿用旧 NFO (待审 / 选 NFO) 要求来源仍是旧 NFO 且值等于
    ``nfo_value``; 选网上的值要求值等于 ``online_value``; 取并集的值不留快照, 只认来源仍是旧 NFO. 其余 (含未知字段) 一律算动过.
    """
    column = _LOCK_FIELD_COLUMN.get(MetadataField(review.field))
    if column is None:
        return False
    current = getattr(meta, column, None)
    from_nfo = (meta.field_sources or {}).get(str(review.field)) == str(SiteName.LOCAL_NFO)
    match review.choice:
        case NfoReviewChoice.ONLINE:
            return current == review.online_value
        case NfoReviewChoice.UNION:
            return from_nfo
        case NfoReviewChoice.NFO | None:
            return from_nfo and current == review.nfo_value
        case _:
            return False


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

    async def clear_stale_field_reviews(self, metadata_ids: Collection[int]) -> int:
        """重新读旧 NFO 的重刮前清掉上一轮的字段审核, 返回清掉的条数; 同一事务提交.

        - 只删 ``PENDING`` / ``LLM`` (大模型的判定也可能是错的); ``MANUAL`` 行保留.
        - 解锁: 旧 NFO 导入会给冲突字段加锁, 不解锁新一轮判定就写不进去. 被清行的字段, 在该片同字段没有 ``MANUAL`` 行、
          且字段值与来源都还是导入写下的样子时从 ``locked_fields`` 去掉 (见 ``_untouched_since_import``); 拿不准的保持锁定.
        - 身份审核不动: 暂扣保持到重刮经 ``record_identity`` 重新判定.
        不动条目字段值、``raw`` 旧 NFO 快照、评分 / 标签 / 译文缓存.
        """
        cleared = 0
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for chunk in chunks(sorted(set(metadata_ids))):
                rows = (
                    await session.exec(
                        select(NfoFieldReview).where(
                            col(NfoFieldReview.metadata_id).in_(chunk),
                            col(NfoFieldReview.status).in_([NfoReviewStatus.PENDING, NfoReviewStatus.LLM]),
                        )
                    )
                ).all()
                if not rows:
                    continue
                manual = set(
                    (
                        await session.exec(
                            select(col(NfoFieldReview.metadata_id), col(NfoFieldReview.field)).where(
                                col(NfoFieldReview.metadata_id).in_(chunk),
                                col(NfoFieldReview.status) == NfoReviewStatus.MANUAL,
                            )
                        )
                    ).all()
                )
                metas = {
                    meta.id: meta
                    for meta in (
                        await session.exec(
                            select(Metadata).where(col(Metadata.id).in_({row.metadata_id for row in rows}))
                        )
                    ).all()
                }
                for row in rows:
                    meta = metas.get(row.metadata_id)
                    if (
                        meta is not None
                        and (row.metadata_id, row.field) not in manual
                        and str(row.field) in (meta.locked_fields or [])
                        and _untouched_since_import(meta, row)
                    ):
                        meta.locked_fields = [f for f in meta.locked_fields if f != str(row.field)]
                        session.add(meta)
                    await session.delete(row)
                    cleared += 1
            await session.commit()
        return cleared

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
