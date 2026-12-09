import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from sqlmodel import col, func, select

from ..models import (
    IdentityResolution,
    IdentityReview,
    IdentityReviewStatus,
    IdentityVerdict,
    MediaFile,
    Metadata,
)
from ..repo_types import DurationFacts, DurationMismatch, DurationSync, _utcnow
from .base import RepositoryMixinBase, acquire_write_lock, chunks


def _difference_keys(differences: list[dict[str, Any]]) -> set[tuple[str, str]]:
    """差别的比较键: 标题只看字段名 (在线标题常有细微波动), 其余字段连网上的值一起看."""
    keys: set[tuple[str, str]] = set()
    for item in differences:
        if item.get("context"):
            continue
        field = str(item.get("field"))
        online = item.get("online")
        if isinstance(online, list):
            online = sorted(online, key=lambda v: json.dumps(v, sort_keys=True, ensure_ascii=False))  # 换顺序不算新差别
        value = "" if field == "title" else json.dumps(online, sort_keys=True, ensure_ascii=False)
        keys.add((field, value))
    return keys


def _stays_confirmed(
    review: IdentityReview, metadata_id: int, verdict: IdentityVerdict, differences: list[dict[str, Any]]
) -> bool:
    """人工确认过的待审是否继续算已确认: 同一条目, 大模型这次没有明确判「不是」, 且差别都在确认时的快照里."""
    return (
        review.status is IdentityReviewStatus.RESOLVED
        and review.resolution is IdentityResolution.CONFIRMED
        and review.verdict is not IdentityVerdict.DURATION  # 确认的是片长不符, 与旧 NFO 的差别没有被确认过
        and review.metadata_id == metadata_id
        and verdict is not IdentityVerdict.NO
        and _difference_keys(differences) <= _difference_keys(review.differences)
    )


class IdentityFindingFields(Protocol):
    """``settle_identity_review`` 需要的判定内容 (``handlers.legacy_nfo.IdentityFinding`` 满足)."""

    @property
    def verdict(self) -> IdentityVerdict: ...
    @property
    def confidence(self) -> float | None: ...
    @property
    def reason(self) -> str: ...
    @property
    def file_duration(self) -> float | None: ...
    @property
    def difference_reasons(self) -> list[str]: ...
    @property
    def differences(self) -> list[dict[str, Any]]: ...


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

        人工已确认「是同一部」的文件不再回到待审, 除非: 条目换成另一部, 大模型这次判「不是」, 或差别里出现确认时没有的字段 / 网上的值 (标题只比字段名):
        同一份旧 NFO 每次重刮都会产生同样的差别, 不记住确认就会让人反复确认同一件事.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            stmt = select(IdentityReview).where(col(IdentityReview.media_file_id) == media_file_id)
            review = (await session.exec(stmt)).first()
            if review is not None and _stays_confirmed(review, metadata_id, verdict, differences):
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

    async def settle_identity_review(
        self,
        review_id: int,
        *,
        snapshot_updated_at: datetime,
        snapshot_metadata_id: int,
        finding: IdentityFindingFields | None,
    ) -> IdentityReview | None:
        """重试大模型判定的落库: 写锁内确认待审行仍是取快照时的那一版 (状态、条目、更新时间都没变) 才更新.

        ``finding`` 为 None 记为已处理 (重新核对通过); 否则刷新判定与快照. 行已变 (人工处理、重刮刷新) 时不改, 返回 None.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            review = await session.get(IdentityReview, review_id)
            if (
                review is None
                or review.status is not IdentityReviewStatus.PENDING
                or review.metadata_id != snapshot_metadata_id
                or review.updated_at != snapshot_updated_at
            ):
                return None
            if finding is None:
                review.status = IdentityReviewStatus.RESOLVED
                review.resolution = IdentityResolution.RECHECKED
            else:
                review.verdict = finding.verdict
                review.confidence = finding.confidence
                review.reason = finding.reason
                review.file_duration = finding.file_duration
                review.difference_reasons = finding.difference_reasons
                review.differences = finding.differences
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
        if (
            review is None
            or review.id is None
            or review.status is not IdentityReviewStatus.PENDING
            or review.verdict is IdentityVerdict.DURATION  # 片长不符由片长核对自己清, 旧 NFO 导入通过不代表片长没问题
        ):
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

    async def duration_facts(self, metadata_ids: Sequence[int] | None = None) -> dict[int, DurationFacts]:
        """片长核对素材: 每部有文件的影片的标称片长与各文件时长; ``metadata_ids`` 为 None 取全库."""
        stmt = select(col(MediaFile.metadata_id), Metadata.runtime, col(MediaFile.id), col(MediaFile.duration)).join(
            Metadata, col(Metadata.id) == col(MediaFile.metadata_id)
        )
        rows: list[tuple[int, int | None, int, float | None]] = []
        async with self._session() as session:
            if metadata_ids is None:
                rows.extend((await session.exec(stmt)).all())  # type: ignore[arg-type]
            else:
                for chunk in chunks(list(metadata_ids)):
                    rows.extend((await session.exec(stmt.where(col(MediaFile.metadata_id).in_(chunk)))).all())  # type: ignore[arg-type]
        grouped: dict[int, tuple[int | None, list[tuple[int, float | None]]]] = {}
        for metadata_id, runtime, media_id, duration in rows:
            grouped.setdefault(metadata_id, (runtime, []))[1].append((media_id, duration))
        return {key: DurationFacts(runtime=runtime, files=sorted(files)) for key, (runtime, files) in grouped.items()}

    async def get_pending_duration_review_for_metadata(self, metadata_id: int) -> IdentityReview | None:
        """这部影片待确认的「片长不符」审核 (挂在某一个文件上); 没有返回 None."""
        stmt = select(IdentityReview).where(
            col(IdentityReview.metadata_id) == metadata_id,
            col(IdentityReview.status) == IdentityReviewStatus.PENDING,
            col(IdentityReview.verdict) == IdentityVerdict.DURATION,
        )
        async with self._session() as session:
            return (await session.exec(stmt)).first()

    async def pending_duration_metadata_ids(self) -> set[int]:
        """有待确认的片长不符审核的影片."""
        stmt = select(col(IdentityReview.metadata_id)).where(
            col(IdentityReview.status) == IdentityReviewStatus.PENDING,
            col(IdentityReview.verdict) == IdentityVerdict.DURATION,
        )
        async with self._session() as session:
            return set((await session.exec(stmt)).all())

    async def sync_duration_review(self, metadata_id: int, mismatch: DurationMismatch | None) -> DurationSync:
        """按片长核对的结论更新这部影片的「片长不符」审核 (挂在编号最小的那个文件上; 判定与写入同一事务).

        - 不符: 没有审核就新建; 已有待确认的「片长不符」只在数字变了时刷新; 以前被核对撤掉的 (重新核对通过) 重新转待确认;
          人工确认过的不动; 该文件已有别的原因的待审 (旧 NFO 身份核对) 时不另建.
        - 相符 (或标称 / 实际缺失不判): 把仍待确认的「片长不符」记为重新核对通过; 人工处理过的不动.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            found = (
                await session.exec(select(col(MediaFile.id)).where(col(MediaFile.metadata_id) == metadata_id))
            ).all()
            file_ids = [i for i in found if i is not None]
            if not file_ids:
                return DurationSync.UNCHANGED
            primary = min(file_ids)
            stmt = select(IdentityReview).where(col(IdentityReview.media_file_id).in_(file_ids))
            reviews = {r.media_file_id: r for r in (await session.exec(stmt)).all()}
            outcome = DurationSync.UNCHANGED
            now = _utcnow()
            for media_id, review in reviews.items():
                if (
                    review.verdict is IdentityVerdict.DURATION
                    and review.status is IdentityReviewStatus.PENDING
                    and (mismatch is None or media_id != primary)
                ):
                    review.status = IdentityReviewStatus.RESOLVED
                    review.resolution = IdentityResolution.RECHECKED
                    review.updated_at = now
                    session.add(review)
                    outcome = DurationSync.CLEARED
            if mismatch is not None:
                review = reviews.get(primary)
                differences = [{"field": "runtime", "nfo": mismatch.runtime_minutes, "online": mismatch.actual_minutes}]
                reasons = ["duration_mismatch"]
                if review is None:
                    review = IdentityReview(
                        media_file_id=primary,
                        metadata_id=metadata_id,
                        verdict=IdentityVerdict.DURATION,
                        status=IdentityReviewStatus.PENDING,
                    )
                    outcome = DurationSync.CREATED
                elif review.status is IdentityReviewStatus.PENDING:
                    same = (
                        review.verdict is IdentityVerdict.DURATION
                        and review.metadata_id == metadata_id
                        and review.reason == mismatch.reason
                        and review.differences == differences
                    )
                    if review.verdict is not IdentityVerdict.DURATION or same:
                        await session.commit()
                        return outcome
                    outcome = DurationSync.REFRESHED
                elif review.resolution is IdentityResolution.CONFIRMED:
                    await session.commit()
                    return outcome
                else:
                    outcome = DurationSync.CREATED
                review.metadata_id = metadata_id
                review.verdict = IdentityVerdict.DURATION
                review.confidence = None
                review.reason = mismatch.reason
                review.file_duration = mismatch.total_seconds
                review.difference_reasons = reasons
                review.differences = differences
                review.status = IdentityReviewStatus.PENDING
                review.resolution = None
                review.updated_at = now
                session.add(review)
            await session.commit()
            return outcome
