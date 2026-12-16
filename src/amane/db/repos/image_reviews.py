"""封面待审 (``image_reviews``): 刮削时记下、人工选定后结案; 是落盘前确认的一类未决项."""

import hashlib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlmodel import col, func, select

from ..models import (
    ImageReview,
    ImageReviewKind,
    ImageReviewResolution,
    ImageReviewStatus,
    Metadata,
)
from ..repo_types import _utcnow
from .base import RepositoryMixinBase, acquire_write_lock


class ImageAlreadyResolved(Exception):
    """封面待审已经被处理过."""


@dataclass(frozen=True)
class ImageFinding:
    """一次封面检查发现的问题."""

    kind: ImageReviewKind
    reason: str
    candidates: list[dict[str, Any]]
    """``{url, site, role, width, height, distance}``; ``role`` 是 ``primary`` / ``other`` / ``local``."""


@dataclass(frozen=True)
class ImageReviewRow:
    review: ImageReview
    number: str
    title: str | None


def findings_fingerprint(finding: ImageFinding) -> str:
    """只算网络地址; 本地图 (``role=local``) 的路径不参与: 整理搬家后路径变了, 用户的「保留本地图」结论不能因此重开."""
    urls = sorted(str(c.get("url", "")) for c in finding.candidates if c.get("role") != "local")
    return hashlib.sha256((f"{finding.kind.value}\n" + "\n".join(urls)).encode()).hexdigest()[:16]


class ImageReviewsRepoMixin(RepositoryMixinBase):
    async def replace_image_reviews(
        self,
        metadata_id: int,
        findings: Sequence[ImageFinding],
        *,
        checked: Collection[ImageReviewKind],
        notes: Mapping[ImageReviewKind, str] | None = None,
    ) -> int:
        """以这次检查的结论刷新这部片的封面待审; 返回待审行数.

        ``checked`` 是这次实际检查过的问题类别: 其中没再发现的待审行自动结案 (``CLEARED``); 没检查的类别不动.
        ``notes`` 给某类别自动结案时写的原因 (没给用通用文字).
        用户已处理且候选集合没变的行保持结案 (不重复打扰); 候选变了就重开.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            rows = (await session.exec(select(ImageReview).where(col(ImageReview.metadata_id) == metadata_id))).all()
            by_kind = {row.kind: row for row in rows}
            found = {f.kind: f for f in findings}
            now = _utcnow()
            for kind in checked:
                row = by_kind.get(kind)
                if kind in found or row is None or row.status is not ImageReviewStatus.PENDING:
                    continue
                row.status = ImageReviewStatus.RESOLVED
                row.resolution = ImageReviewResolution.CLEARED
                row.note = (notes or {}).get(kind) or "重刮后不再有这个问题 (或已无法比较), 自动结案"
                row.resolved_at = now
                row.updated_at = now
                session.add(row)
            pending = 0
            for finding in findings:
                fingerprint = findings_fingerprint(finding)
                row = by_kind.get(finding.kind)
                if row is not None and row.status is ImageReviewStatus.PROCESSING:
                    continue  # 正在写影片 (选定封面): 不动它, 写完再说
                if (
                    row is not None
                    and row.status is ImageReviewStatus.RESOLVED
                    and (row.resolution is not ImageReviewResolution.CLEARED and row.fingerprint == fingerprint)
                ):
                    continue
                if row is None:
                    row = ImageReview(metadata_id=metadata_id, kind=finding.kind, status=ImageReviewStatus.PENDING)
                row.status = ImageReviewStatus.PENDING
                row.resolution = None
                row.resolved_at = None
                row.chosen_url = None
                row.note = ""
                row.candidates = finding.candidates
                row.fingerprint = fingerprint
                row.reason = finding.reason
                row.updated_at = now
                session.add(row)
                pending += 1
            await session.commit()
            return pending

    async def get_image_review(self, review_id: int) -> ImageReview | None:
        async with self._session() as session:
            return await session.get(ImageReview, review_id)

    async def page_image_reviews(
        self,
        *,
        status: ImageReviewStatus | None = None,
        metadata_id: int | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[list[ImageReviewRow], int]:
        conditions = [] if status is None else [col(ImageReview.status) == status]
        if metadata_id is not None:
            conditions.append(col(ImageReview.metadata_id) == metadata_id)
        async with self._session() as session:
            stmt = (
                select(ImageReview, Metadata.number, Metadata.title)
                .join(Metadata, col(Metadata.id) == col(ImageReview.metadata_id))
                .where(*conditions)
                .order_by(col(ImageReview.metadata_id), col(ImageReview.kind))
                .offset(offset)
                .limit(limit)
            )
            rows = (await session.exec(stmt)).all()
            total = (await session.exec(select(func.count()).select_from(ImageReview).where(*conditions))).one()
        return [ImageReviewRow(review, number, title) for review, number, title in rows], total

    async def settle_image_review(
        self, review_id: int, resolution: ImageReviewResolution, *, chosen_url: str | None = None
    ) -> ImageReview | None:
        """人工结案 (保持现状 / 保留本地图这类不写影片数据的). 不存在返回 ``None``; 已经不是待审抛 ``ImageAlreadyResolved``."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            row = await session.get(ImageReview, review_id)
            if row is None:
                return None
            if row.status is not ImageReviewStatus.PENDING:
                raise ImageAlreadyResolved(review_id)
            now = _utcnow()
            row.status = ImageReviewStatus.RESOLVED
            row.resolution = resolution
            row.chosen_url = chosen_url
            row.resolved_at = now
            row.updated_at = now
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row

    async def claim_image_review(self, review_id: int, chosen_url: str) -> ImageReview | None:
        """选定封面的第一步: 认领 (还是待审才行, 否则抛 ``ImageAlreadyResolved``), 记成「处理中」.

        处理中仍然挡落盘; 调用方写完影片数据再 ``finish_image_review``, 写失败 ``reopen_image_review``."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            row = await session.get(ImageReview, review_id)
            if row is None:
                return None
            if row.status is not ImageReviewStatus.PENDING:
                raise ImageAlreadyResolved(review_id)
            row.status = ImageReviewStatus.PROCESSING
            row.chosen_url = chosen_url
            row.updated_at = _utcnow()
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row

    async def finish_image_review(self, review_id: int) -> ImageReview | None:
        """选定封面的最后一步: 处理中的结案 (``CHOSEN``), 同一部片其余待审一并结案 (``SUPERSEDED``, 记 ``superseded_by``)."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            row = await session.get(ImageReview, review_id)
            if row is None:
                return None
            now = _utcnow()
            row.status = ImageReviewStatus.RESOLVED
            row.resolution = ImageReviewResolution.CHOSEN
            row.resolved_at = now
            row.updated_at = now
            session.add(row)
            others = (
                await session.exec(
                    select(ImageReview).where(
                        col(ImageReview.metadata_id) == row.metadata_id,
                        col(ImageReview.id) != review_id,
                        col(ImageReview.status) == ImageReviewStatus.PENDING,
                    )
                )
            ).all()
            for other in others:
                other.status = ImageReviewStatus.RESOLVED
                other.resolution = ImageReviewResolution.SUPERSEDED
                other.superseded_by = review_id
                other.note = f"同一部片已在「{row.kind.value}」上选定封面, 这条随之结案"
                other.resolved_at = now
                other.updated_at = now
                session.add(other)
            await session.commit()
            await session.refresh(row)
            return row

    async def reopen_image_review(self, review_id: int) -> None:
        """写影片失败 / 结案出错时把这条退回待审, 并把随它一起结案的 (``superseded_by`` 指向它的) 同片待审也退回; 别的历史行不动."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            row = await session.get(ImageReview, review_id)
            if row is None:
                return
            rows = [row]
            rows += list(
                (await session.exec(select(ImageReview).where(col(ImageReview.superseded_by) == review_id))).all()
            )
            for item in rows:
                item.status = ImageReviewStatus.PENDING
                item.resolution = None
                item.chosen_url = None
                item.resolved_at = None
                item.superseded_by = None
                item.note = ""
                session.add(item)
            await session.commit()

    async def recover_processing_image_reviews(self) -> int:
        """启动对账: 上次在「处理中」(已认领、影片数据未写完) 时进程退出, 这些行永远挡落盘且点不了 (409).
        退回待审 (连同随它结案的同片行), 用户再选一次会以 MANUAL 重写封面与海报, 覆盖半写的状态. 返回退回的条数."""
        async with self._session() as session:
            ids = list(
                (
                    await session.exec(
                        select(ImageReview.id).where(col(ImageReview.status) == ImageReviewStatus.PROCESSING)
                    )
                ).all()
            )
        for review_id in ids:
            if review_id is not None:
                await self.reopen_image_review(review_id)
        return len(ids)

    async def keeps_local_image(self, metadata_id: int) -> bool:
        """用户对这部片的「与已有图片不同」选了保留本地图 (整理时按「保留已有图片」处理)."""
        async with self._session() as session:
            stmt = select(ImageReview.id).where(
                col(ImageReview.metadata_id) == metadata_id,
                col(ImageReview.kind) == ImageReviewKind.LOCAL_DIFFERS,
                col(ImageReview.resolution) == ImageReviewResolution.KEEP_LOCAL,
            )
            return (await session.exec(stmt)).first() is not None
