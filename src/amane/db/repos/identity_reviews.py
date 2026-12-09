import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from sqlmodel import col, func, select

from ...parsing import CopyFile, DurationMismatch, copy_groups, detect_cd, judge_duration_group
from ..models import (
    IdentityResolution,
    IdentityReview,
    IdentityReviewKind,
    IdentityReviewStatus,
    IdentityVerdict,
    MediaFile,
    Metadata,
)
from ..repo_types import DurationFacts, DurationSyncResult, _utcnow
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

    async def get_identity_review_by_media(
        self, media_file_id: int, kind: IdentityReviewKind = IdentityReviewKind.NFO
    ) -> IdentityReview | None:
        async with self._session() as session:
            stmt = select(IdentityReview).where(
                col(IdentityReview.media_file_id) == media_file_id, col(IdentityReview.kind) == kind
            )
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
            stmt = select(IdentityReview).where(
                col(IdentityReview.media_file_id) == media_file_id, col(IdentityReview.kind) == IdentityReviewKind.NFO
            )
            review = (await session.exec(stmt)).first()
            if review is not None and _stays_confirmed(review, metadata_id, verdict, differences):
                return review
            if review is None:
                review = IdentityReview(
                    media_file_id=media_file_id,
                    kind=IdentityReviewKind.NFO,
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

    async def duration_facts(self, metadata_ids: Sequence[int] | None = None) -> dict[int, DurationFacts]:
        """片长核对的只读素材 (供批量核对先筛一遍); 判定与写入以 ``sync_duration_review`` 写事务里读到的为准."""
        stmt = select(MediaFile, Metadata.runtime).join(Metadata, col(Metadata.id) == col(MediaFile.metadata_id))
        rows: list[tuple[MediaFile, int | None]] = []
        async with self._session() as session:
            if metadata_ids is None:
                rows.extend((await session.exec(stmt)).all())
            else:
                for chunk in chunks(list(metadata_ids)):
                    rows.extend((await session.exec(stmt.where(col(MediaFile.metadata_id).in_(chunk)))).all())
        grouped: dict[int, tuple[int | None, list[CopyFile]]] = {}
        for media, runtime in rows:
            if media.id is None or media.metadata_id is None:
                continue
            grouped.setdefault(media.metadata_id, (runtime, []))[1].append(
                CopyFile(media.id, media.library_id, media.path, media.duration)
            )
        return {key: DurationFacts(runtime=runtime, files=files) for key, (runtime, files) in grouped.items()}

    async def pending_duration_metadata_ids(self) -> set[int]:
        """有待确认的片长不符审核的影片."""
        stmt = select(col(IdentityReview.metadata_id)).where(
            col(IdentityReview.status) == IdentityReviewStatus.PENDING,
            col(IdentityReview.kind) == IdentityReviewKind.DURATION,
        )
        async with self._session() as session:
            return set((await session.exec(stmt)).all())

    async def _duration_group_of(self, session: Any, media_file_id: int) -> list[CopyFile]:
        """这个文件所在的「一份副本」; 文件不存在或没绑定影片时为空."""
        media = await session.get(MediaFile, media_file_id)
        if media is None or media.metadata_id is None:
            return []
        stmt = select(MediaFile).where(col(MediaFile.metadata_id) == media.metadata_id)
        files = [
            CopyFile(m.id, m.library_id, m.path, m.duration)
            for m in (await session.exec(stmt)).all()
            if m.id is not None
        ]
        for group in copy_groups(files):
            if any(f.id == media_file_id for f in group):
                return group
        return []

    async def duration_group_files(self, media_file_id: int) -> list[int]:
        """这个文件所在「一份副本」的全部文件 id (按 id 升序); 没有绑定影片时只有它自己."""
        async with self._session() as session:
            group = await self._duration_group_of(session, media_file_id)
        return [f.id for f in group] or [media_file_id]

    async def copy_duration(self, media_file_id: int) -> float | None:
        """这个文件所在「一份副本」的实际总时长 (秒): 多段 CD 各段相加; 任一段时长缺失、或带 cd 编号却还没绑定影片 (同伴未知) 时为 None.

        旧 NFO 的「文件时长」判据 (``assess_difference``) 用它, 避免多段影片拿单段对照整片标称.
        """
        async with self._session() as session:
            media = await session.get(MediaFile, media_file_id)
            if media is None:
                return None
            group = await self._duration_group_of(session, media_file_id)
        if not group:
            return None if detect_cd(Path(media.path).name) is not None else media.duration
        durations = [f.duration for f in group]
        return None if any(d is None for d in durations) else sum(d for d in durations if d is not None)

    async def get_pending_duration_review_for_file(self, media_file_id: int) -> IdentityReview | None:
        """这个文件所在副本待确认的「片长不符」审核 (挂在副本里编号最小的文件上); 没有返回 None."""
        async with self._session() as session:
            group = await self._duration_group_of(session, media_file_id)
            if not group:
                return None
            stmt = select(IdentityReview).where(
                col(IdentityReview.media_file_id) == group[0].id,
                col(IdentityReview.kind) == IdentityReviewKind.DURATION,
                col(IdentityReview.status) == IdentityReviewStatus.PENDING,
            )
            return (await session.exec(stmt)).first()

    async def sync_duration_review(
        self, metadata_id: int, *, tolerance_percent: float, tolerance_minutes: float
    ) -> DurationSyncResult:
        """按片长核对的结论更新这部影片的「片长不符」审核. 标称片长与各文件时长在写锁内读取并判定, 与写入同一事务.

        每份副本 (``copy_groups``: 无 cd 编号的文件各算一份, 带 cd 编号的按 库 + 目录 合成一份) 分别判、各挂一条审核
        (``kind=DURATION``, 挂在副本里编号最小的文件上):
        - 不符: 没有记录就新建; 已有待确认的只在数字变了时刷新; 此前被撤掉的重新转待审; 人工确认过的不动.
        - 相符 (或标称 / 实际缺失不判): 仍待确认的记为重新核对通过, 该副本的文件记入 ``cleared_files``.
        副本的组成变了 (文件增删、改名) 而留下的待审记录也在这里撤掉.
        """
        result = DurationSyncResult()
        async with self._write_session() as session:
            await acquire_write_lock(session)
            metadata = await session.get(Metadata, metadata_id)
            runtime = metadata.runtime if metadata is not None else None
            stmt = select(MediaFile).where(col(MediaFile.metadata_id) == metadata_id)
            files = [
                CopyFile(m.id, m.library_id, m.path, m.duration)
                for m in (await session.exec(stmt)).all()
                if m.id is not None
            ]
            groups = copy_groups(files)
            file_ids = [f.id for f in files]
            reviews: dict[int, IdentityReview] = {}
            if file_ids:
                stmt2 = select(IdentityReview).where(
                    col(IdentityReview.media_file_id).in_(file_ids),
                    col(IdentityReview.kind) == IdentityReviewKind.DURATION,
                )
                reviews = {r.media_file_id: r for r in (await session.exec(stmt2)).all()}
            now = _utcnow()
            primaries = {group[0].id for group in groups}

            def withdraw(review: IdentityReview) -> None:
                review.status = IdentityReviewStatus.RESOLVED
                review.resolution = IdentityResolution.RECHECKED
                review.updated_at = now
                session.add(review)

            for media_id, review in reviews.items():
                if media_id not in primaries and review.status is IdentityReviewStatus.PENDING:
                    withdraw(review)  # 副本的组成变了: 原来挂记录的文件不再是某份副本的第一个文件
                    result.cleared_files.append(media_id)
            for group in groups:
                primary = group[0].id
                mismatch = judge_duration_group(
                    runtime, [f.duration for f in group], percent=tolerance_percent, minutes=tolerance_minutes
                )
                review = reviews.get(primary)
                if mismatch is None:
                    if review is not None and review.status is IdentityReviewStatus.PENDING:
                        withdraw(review)
                        result.cleared_files.extend(f.id for f in group)
                    continue
                if review is None:
                    review = IdentityReview(
                        media_file_id=primary,
                        kind=IdentityReviewKind.DURATION,
                        metadata_id=metadata_id,
                        verdict=IdentityVerdict.DURATION,
                        status=IdentityReviewStatus.PENDING,
                    )
                    result.created += 1
                elif review.status is IdentityReviewStatus.PENDING:
                    if self._duration_review_same(review, metadata_id, mismatch):
                        continue
                    result.refreshed += 1
                elif review.resolution is IdentityResolution.CONFIRMED:
                    continue
                else:
                    result.created += 1
                review.metadata_id = metadata_id
                review.verdict = IdentityVerdict.DURATION
                review.confidence = None
                review.reason = mismatch.reason
                review.file_duration = mismatch.total_seconds
                review.difference_reasons = ["duration_mismatch"]
                review.differences = self._duration_differences(mismatch)
                review.status = IdentityReviewStatus.PENDING
                review.resolution = None
                review.updated_at = now
                session.add(review)
            await session.commit()
        return result

    @staticmethod
    def _duration_differences(mismatch: DurationMismatch) -> list[dict[str, Any]]:
        return [{"field": "runtime", "nfo": mismatch.runtime_minutes, "online": mismatch.actual_minutes}]

    @classmethod
    def _duration_review_same(cls, review: IdentityReview, metadata_id: int, mismatch: DurationMismatch) -> bool:
        return (
            review.metadata_id == metadata_id
            and review.reason == mismatch.reason
            and review.differences == cls._duration_differences(mismatch)
        )
