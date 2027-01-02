import json
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

import structlog
from sqlalchemy import delete as sqla_delete
from sqlalchemy import select as sa_select
from sqlmodel import col, func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...aggregate.stale import IDENTITY_DEMOTED, IDENTITY_DISPUTED, IDENTITY_MARK, current_sources
from ...enums import SiteName
from ...parsing import (
    MGS_RUNTIME_SITES,
    CopyFile,
    CopyGroup,
    DurationGap,
    DurationMismatch,
    bonus_runtime_hits,
    copy_group_key,
    copy_groups,
    duration_judgeable,
    explain_duration_gap,
    judge_duration_group,
    matching_site_runtimes,
    mgs_bonus_minutes,
    mgs_runtime_sites,
)
from ...reviews.rejudge.rows import capture, restore  # (fork, Q627)
from ..models import (
    DuplicateReview,
    DuplicateReviewStatus,
    IdentityResolution,
    IdentityReview,
    IdentityReviewKind,
    IdentityReviewStatus,
    IdentityVerdict,
    MediaFile,
    MediaFileStatus,
    Metadata,
    SeriesFolderReview,
    SeriesFolderReviewStatus,
    SortOrder,
)
from ..repo_types import DurationFacts, DurationSyncResult, _utcnow
from ..review_sort import IdentityReviewSortField, order_clauses
from ..task_group_context import stamp_group
from .base import RepositoryMixinBase, acquire_write_lock, chunks
from .review_reopen import RETURNED, add_reopen_log, reopen_logs  # (fork, Q627)


def runtime_from_old_nfo(field_sources: dict[str, str] | None) -> bool:
    """(fork) 标称片长是不是只取自旧 NFO."""
    return str((field_sources or {}).get("runtime") or "").split(":", 1)[0] == SiteName.LOCAL_NFO


logger = structlog.get_logger()


def _identity_state(snapshot: Any) -> str | None:
    mark = snapshot.get(IDENTITY_MARK) if isinstance(snapshot, dict) else None
    return str(mark["state"]) if isinstance(mark, dict) and mark.get("state") else None


MGS_PROBE_TTL = timedelta(days=30)
"""补抓 MGS 的记号 (``mgs_probe``) 的有效期: 过期后重审可以再排一次 (补抓失败 / 站点当时没有的, 之后可能有了)."""


def mgs_probe_fresh(differences: Sequence[dict[str, Any]], now: datetime | None = None) -> bool:
    """审核行的 ``differences`` 里有没有未过期的 ``mgs_probe`` 记号 (带 ``at`` 的 ISO 时间; 读不出时间按过期算)."""
    current = now or _utcnow()
    for item in differences:
        if item.get("context") != "mgs_probe":
            continue
        try:
            at = datetime.fromisoformat(str(item.get("at")))
        except ValueError:
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=current.tzinfo)
        if current - at < MGS_PROBE_TTL:
            return True
    return False


def _recheck_passed(review: IdentityReview, *, at: datetime, context: list[dict[str, Any]] | None = None) -> None:
    """待审结案为「重新核对通过」: 旧结论 (判定、把握、理由、差别) 追加进 ``prior_findings`` 留痕, 再从本行清掉.

    不清的话列表与按列分类的脚本会把上一次的结论 (例如 verdict=no) 当成现状; 没有旧结论 (verdict 为空) 的行不再追加.
    """
    if review.verdict is not None:
        review.prior_findings = [
            *(review.prior_findings or []),
            {
                "verdict": str(review.verdict),
                "confidence": review.confidence,
                "reason": review.reason,
                "file_duration": review.file_duration,
                "difference_reasons": list(review.difference_reasons),
                "differences": list(review.differences),
                "settled_at": at.isoformat(),
            },
        ]
    review.verdict = None
    review.confidence = None
    review.reason = ""
    review.file_duration = None
    review.difference_reasons = []
    review.differences = list(context or [])  # 只留「上下文」项 (如 MGS 配信版的依据), 不进接口的差异列表
    review.status = IdentityReviewStatus.RESOLVED
    review.resolution = IdentityResolution.RECHECKED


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
        and review.resolution in (IdentityResolution.CONFIRMED, IdentityResolution.NFO, IdentityResolution.ONLINE)
        and review.metadata_id == metadata_id
        and verdict is not IdentityVerdict.NO
        and _difference_keys(differences) <= _difference_keys(review.differences)
    )


_USER_RESOLUTIONS = (IdentityResolution.CONFIRMED, IdentityResolution.NFO, IdentityResolution.ONLINE)
_DECISION_COLUMNS = (
    "status",
    "resolution",
    "verdict",
    "confidence",
    "reason",
    "file_duration",
    "difference_reasons",
    "differences",
    "metadata_id",
    "prev_state",
)


def _user_decision(review: IdentityReview | None) -> dict[str, Any] | None:
    """(fork, Q627) 行上现在是用户的结论时取它的列值, 改写之后交给 ``_log_reopen``."""
    if review is None or review.status is not IdentityReviewStatus.RESOLVED:
        return None
    return capture(review, _DECISION_COLUMNS) if review.resolution in _USER_RESOLUTIONS else None


def _as_row(values: dict[str, Any]) -> IdentityReview:
    row = IdentityReview(media_file_id=0, metadata_id=0, status=IdentityReviewStatus.PENDING)
    restore(row, values)
    return row


async def _log_reopen(session: AsyncSession, review: IdentityReview, before: dict[str, Any] | None) -> None:
    if before is None:
        return
    await session.flush()
    assert review.id is not None
    after = capture(review, _DECISION_COLUMNS)
    add_reopen_log(session, "identity", "identity_reviews", review.id, before, after)


async def _recall_decision(
    session: AsyncSession,
    review: IdentityReview,
    *,
    same_inputs: Callable[[IdentityReview], bool],
    still_holds: Callable[[IdentityReview], bool],
) -> bool:
    """(fork, Q627) 改写之前: 用户以前的结论还适用就保住它, 返回 ``True`` (本行已处理好).

    - 用户撤销过同样输入的那次改回 (``same_inputs`` 认改回后的样子): 维持现在的结论.
    - 输入改回到用户定过的那一次 (``still_holds`` 认改回前的样子): 放回当时的结论."""
    if review.id is None:
        return False
    logs = await reopen_logs(session, "identity_reviews", review.id)
    if _user_decision(review) is not None:
        return any(
            log.undone_at is not None and log.undo_note != RETURNED and same_inputs(_as_row(log.after)) for log in logs
        )
    for log in logs:
        if log.undone_at is None and still_holds(_as_row(log.before)):
            restore(review, log.before)
            review.updated_at = log.undone_at = _utcnow()
            log.undo_note = RETURNED
            session.add(review)
            session.add(log)
            return True
    return False


class IdentityAlreadyResolved(Exception):
    """待审已被别人处理 (并发点击的后到者)."""


class IdentityNotRejudgeable(Exception):
    """只有「只放行整理」放行过的旧 NFO 审核可以按现规则重判; 其余状态 (待确认、重核对通过、选过哪部) 不可."""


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


def _copy_seconds(media: MediaFile, group: CopyGroup) -> float | None:
    """(fork) ``copy_duration`` 的判法: ``group`` 是这个文件所在的副本, 认不出分组时为空."""
    if not group:
        unbound = CopyFile(int(media.id or 0), media.library_id, media.path, media.duration)
        return None if copy_group_key(unbound) is not None else media.duration
    durations = [f.duration for f in group]
    if group.ambiguous or any(d is None for d in durations):
        return None
    return sum(d for d in durations if d is not None)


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

    async def list_identity_reviews_of_metadata(self, metadata_id: int) -> list[IdentityReview]:
        """(fork) 挂在这部片上的全部身份审核 (待确认与已结案); 刮削选条目时据此判断库里这部片的身份有没有被质疑过."""
        async with self._session() as session:
            stmt = select(IdentityReview).where(col(IdentityReview.metadata_id) == metadata_id)
            return list((await session.exec(stmt)).all())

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
            if review is not None and await _recall_decision(  # (fork, Q627)
                session,
                review,
                same_inputs=lambda p: (p.metadata_id, p.verdict, p.differences) == (metadata_id, verdict, differences),
                still_holds=lambda p: _stays_confirmed(p, metadata_id, verdict, differences),
            ):
                await session.commit()
                await session.refresh(review)
                return review
            decided = _user_decision(review)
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
            stamp_group(review)
            review.status = IdentityReviewStatus.PENDING
            review.resolution = None
            review.updated_at = _utcnow()
            session.add(review)
            await _log_reopen(session, review, decided)  # (fork, Q627)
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
                _recheck_passed(review, at=_utcnow())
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

    async def resolve_identity(
        self,
        review_id: int,
        resolution: IdentityResolution,
        *,
        only_pending: bool = False,
        prev_state: dict[str, Any] | None = None,
    ) -> IdentityReview | None:
        """记为已处理. 不存在返回 None.

        ``only_pending`` 为真时只处理待确认的项 (写锁内核对: 两个人同时点, 后到的不会覆盖先到的), 已处理的抛 ``IdentityAlreadyResolved``.
        ``prev_state`` 记下点击前的状态与这次点击放行的站, 撤销时按它恢复.
        结案为 ``RECHECKED`` 时旧结论 (判定、理由、差别) 搬进 ``prior_findings`` 并清空本行对应列.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            review = await session.get(IdentityReview, review_id)
            if review is None:
                return None
            if only_pending and review.status is not IdentityReviewStatus.PENDING:
                raise IdentityAlreadyResolved(review_id)
            now = _utcnow()
            review.prev_state = prev_state
            review.status = IdentityReviewStatus.RESOLVED
            review.resolution = resolution
            if resolution is IdentityResolution.RECHECKED:
                _recheck_passed(review, at=now)  # 旧结论留进 prior_findings, 本行不再带着它
            review.updated_at = now
            session.add(review)
            await session.commit()
            await session.refresh(review)
            return review

    async def reopen_identity(self, review_id: int) -> IdentityReview | None:
        """已处理的待审转回待确认 (撤销用户的选择); 不存在返回 None; 本来就是待确认的不动 (原样返回)."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            review = await session.get(IdentityReview, review_id)
            if review is None:
                return None
            if review.status is not IdentityReviewStatus.RESOLVED:
                return review
            review.status = IdentityReviewStatus.PENDING
            review.resolution = None
            review.prev_state = None
            review.updated_at = _utcnow()
            session.add(review)
            await session.commit()
            await session.refresh(review)
            return review

    async def rejudge_identity(self, review_id: int) -> IdentityReview | None:
        """把「只放行整理」放行过的旧 NFO 审核转回待确认, 让下次刮削按现行规则重新判定 (不再被那次人工确认盖住).

        写锁内核对 ``kind=nfo`` 且已处理为 ``confirmed``, 否则抛 ``IdentityNotRejudgeable``; 不存在返回 None.
        ``nfo`` / ``online`` 的选择有「撤销」, ``recheck_passed`` 本来就是按现行规则判的, 都不在此列.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            review = await session.get(IdentityReview, review_id)
            if review is None:
                return None
            if (
                review.kind is not IdentityReviewKind.NFO
                or review.status is not IdentityReviewStatus.RESOLVED
                or review.resolution is not IdentityResolution.CONFIRMED
            ):
                raise IdentityNotRejudgeable(review_id)
            review.status = IdentityReviewStatus.PENDING
            review.resolution = None
            review.prev_state = None
            review.updated_at = _utcnow()
            session.add(review)
            await session.commit()
            await session.refresh(review)
            return review

    async def clear_pending_identity(self, media_file_id: int, resolution: IdentityResolution) -> bool:
        """该文件有待确认的身份审核时记为已处理, 返回是否有这样一条.

        程序路径: 写锁内复核仍是待确认, 读到之后、写入之前别处 (用户在审核页) 已处理的不改.
        """
        review = await self.get_identity_review_by_media(media_file_id)
        if review is None or review.id is None or review.status is not IdentityReviewStatus.PENDING:
            return False
        try:
            return await self.resolve_identity(review.id, resolution, only_pending=True) is not None
        except IdentityAlreadyResolved:
            logger.info(
                "identity review already resolved elsewhere, left as is",
                review_id=review.id,
                media_file_id=media_file_id,
                skipped_resolution=str(resolution),
            )
            return False

    async def list_identity_reviews(
        self,
        *,
        status: IdentityReviewStatus | None = None,
        offset: int = 0,
        limit: int = 50,
        sort: IdentityReviewSortField | None = None,
        order: SortOrder | None = None,
    ) -> tuple[list[IdentityReviewRow], int]:
        """默认按更新时间倒序, ``sort`` 给定时按所选字段; 返回本页与总数."""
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
            clauses = order_clauses(
                {
                    IdentityReviewSortField.NUMBER: [col(Metadata.number)],
                    IdentityReviewSortField.PATH: [col(MediaFile.path)],
                    IdentityReviewSortField.DIFFERENCES: [func.json_array_length(col(IdentityReview.differences))],
                    IdentityReviewSortField.VERDICT: [col(IdentityReview.verdict)],
                    IdentityReviewSortField.CONFIDENCE: [col(IdentityReview.confidence)],
                    IdentityReviewSortField.UPDATED_AT: [col(IdentityReview.updated_at)],
                },
                sort,
                order,
                [col(IdentityReview.updated_at).desc(), col(IdentityReview.id).desc()],
            )
            stmt = base.order_by(*clauses).offset(offset).limit(limit)
            rows = (await session.exec(stmt)).all()
            total = (await session.exec(count_stmt)).one()
            return [
                IdentityReviewRow(review=r, number=meta.number, title=meta.title, path=media.path)
                for r, meta, media in rows
            ], total

    async def duration_facts(self, metadata_ids: Sequence[int] | None = None) -> dict[int, DurationFacts]:
        """片长核对的只读素材 (供批量核对先筛一遍): 只取需要的列; 判定与写入以 ``sync_duration_review`` 写事务里读到的为准."""
        stmt = sa_select(
            col(MediaFile.id),
            col(MediaFile.library_id),
            col(MediaFile.path),
            col(MediaFile.duration),
            col(MediaFile.metadata_id),
            col(Metadata.runtime),
            col(Metadata.field_sources),
        ).join(Metadata, col(Metadata.id) == col(MediaFile.metadata_id))
        rows: list[Any] = []
        async with self._session() as session:
            conn = await session.connection()
            if metadata_ids is None:
                rows.extend((await conn.execute(stmt)).all())
            else:
                for chunk in chunks(list(metadata_ids)):
                    rows.extend((await conn.execute(stmt.where(col(MediaFile.metadata_id).in_(chunk)))).all())
        grouped: dict[int, tuple[int | None, list[CopyFile]]] = {}
        old_nfo: set[int] = set()
        for media_id, library_id, path, duration, metadata_id, runtime, sources in rows:
            if media_id is None or metadata_id is None:
                continue
            if runtime_from_old_nfo(sources):  # (fork, Q407) 旧 NFO 的片长当没有
                old_nfo.add(metadata_id)
                runtime = None
            grouped.setdefault(metadata_id, (runtime, []))[1].append(CopyFile(media_id, library_id, path, duration))
        return {
            key: DurationFacts(runtime=runtime, files=files, old_nfo_runtime=key in old_nfo)
            for key, (runtime, files) in grouped.items()
        }

    async def pending_duration_metadata_ids(self) -> set[int]:
        """要重判的影片: 有待确认的片长不符审核的 (审核行记的影片 ∪ 审核所挂文件当前挂的影片).

        两个都要: 文件改番号重刮后挂到了另一部, 旧影片那边要撤掉旧记录, 新影片那边要按新标称重判.
        """
        stmt = (
            select(col(IdentityReview.metadata_id), col(MediaFile.metadata_id))
            .join(
                MediaFile, col(MediaFile.id) == col(IdentityReview.media_file_id), isouter=True
            )  # 文件行已删 (外键关着时) 也要算
            .where(
                col(IdentityReview.status) == IdentityReviewStatus.PENDING,
                col(IdentityReview.kind) == IdentityReviewKind.DURATION,
            )
        )
        async with self._session() as session:
            ids: set[int] = set()
            for recorded, current in (await session.exec(stmt)).all():
                ids.add(recorded)
                if current is not None:
                    ids.add(current)
            return ids

    async def confirmed_duration_snapshots(self) -> dict[int, tuple[int, list[dict[str, Any]]]]:
        """人工确认过的「片长不符」: 挂的文件 id → (确认时的影片 id, 确认时的标称 / 实际快照); 供预筛时排除没变的."""
        stmt = select(IdentityReview).where(
            col(IdentityReview.status) == IdentityReviewStatus.RESOLVED,
            col(IdentityReview.resolution) == IdentityResolution.CONFIRMED,
            col(IdentityReview.kind) == IdentityReviewKind.DURATION,
        )
        async with self._session() as session:
            return {
                r.media_file_id: (r.metadata_id, [d for d in r.differences if not d.get("context")])
                for r in (await session.exec(stmt)).all()
            }

    async def _duration_group_of(self, session: Any, media_file_id: int) -> CopyGroup:
        """这个文件所在的「一份副本」; 文件不存在或没绑定影片时为空."""
        media = await session.get(MediaFile, media_file_id)
        if media is None or media.metadata_id is None:
            return CopyGroup()
        stmt = select(MediaFile).where(col(MediaFile.metadata_id) == media.metadata_id)
        files = [
            CopyFile(m.id, m.library_id, m.path, m.duration)
            for m in (await session.exec(stmt)).all()
            if m.id is not None
        ]
        for group in copy_groups(files):
            if any(f.id == media_file_id for f in group):
                return group
        return CopyGroup()

    async def mark_mgs_probe(self, review_ids: Sequence[int]) -> int:
        """给这些待确认的片长不符审核记一笔「已排过补抓 MGS」(上下文项 ``mgs_probe``, 带时间, ``MGS_PROBE_TTL`` 内有效): 补抓没拿到时这段时间内重审不再重复排. 返回写了几条."""
        if not review_ids:
            return 0
        now = _utcnow()
        written = 0
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for review_id in review_ids:
                review = await session.get(IdentityReview, review_id)
                if (
                    review is None
                    or review.status is not IdentityReviewStatus.PENDING
                    or review.kind is not IdentityReviewKind.DURATION
                    or mgs_probe_fresh(review.differences, now)
                ):
                    continue
                kept = [d for d in review.differences if d.get("context") != "mgs_probe"]  # 过期的换成新的
                review.differences = [*kept, {"context": "mgs_probe", "at": now.isoformat()}]
                session.add(review)
                written += 1
            await session.commit()
        return written

    async def duration_group_files(self, media_file_id: int) -> list[int]:
        """这个文件所在「一份副本」的全部文件 id (按 id 升序); 没有绑定影片时只有它自己."""
        async with self._session() as session:
            group = await self._duration_group_of(session, media_file_id)
        return [f.id for f in group] or [media_file_id]

    async def copy_duration(self, media_file_id: int) -> float | None:
        """这个文件所在「一份副本」的实际总时长 (秒): 多段各段相加; 任一段时长缺失、分集号对不上, 或带分集号却还没绑定影片 (同伴未知) 时为 None.

        旧 NFO 的「文件时长」判据 (``assess_difference``) 用它, 与片长核对同一套分组, 避免多段影片拿单段对照整片标称.
        """
        async with self._session() as session:
            media = await session.get(MediaFile, media_file_id)
            if media is None:
                return None
            group = await self._duration_group_of(session, media_file_id)
        return _copy_seconds(media, group)

    async def bound_media_durations(
        self, metadata_ids: Collection[int]
    ) -> dict[int, list[tuple[MediaFile, float | None]]]:
        """(fork) 批量版的「影片绑定的文件 (id 升序) + 各自的 ``copy_duration``」; 没有文件的影片不出现."""
        bound: dict[int, list[MediaFile]] = {}
        async with self._session() as session:
            for chunk in chunks(sorted(set(metadata_ids))):
                stmt = select(MediaFile).where(col(MediaFile.metadata_id).in_(chunk)).order_by(col(MediaFile.id))
                for media in (await session.exec(stmt)).all():
                    if media.id is not None and media.metadata_id is not None:
                        bound.setdefault(media.metadata_id, []).append(media)
        out: dict[int, list[tuple[MediaFile, float | None]]] = {}
        for metadata_id, rows in bound.items():
            groups = copy_groups([CopyFile(int(m.id or 0), m.library_id, m.path, m.duration) for m in rows])
            of_file = {f.id: group for group in groups for f in group}
            out[metadata_id] = [(m, _copy_seconds(m, of_file.get(int(m.id or 0), CopyGroup()))) for m in rows]
        return out

    async def get_pending_duration_review_for_file(self, media_file_id: int) -> IdentityReview | None:
        """这个文件所在副本待确认的「片长不符」审核; 没有返回 None.

        审核挂在副本里编号最小的文件上, 但查的是本组全部文件 id 的待审 (副本组成变了时记录可能挂在别的成员上).
        """
        async with self._session() as session:
            group = await self._duration_group_of(session, media_file_id)
            if not group:
                return None
            stmt = select(IdentityReview).where(
                col(IdentityReview.media_file_id).in_([f.id for f in group]),
                col(IdentityReview.kind) == IdentityReviewKind.DURATION,
                col(IdentityReview.status) == IdentityReviewStatus.PENDING,
            )
            return (await session.exec(stmt)).first()

    async def _has_unbound_siblings(self, session: Any, group: CopyGroup) -> bool:
        """同目录里有还没挂上影片的同组分段 (它们刮削完才凑得齐一份副本).

        刮削失败 (``FAILED``) 的未绑定分段不算「还没刮完」: 它可能永远刮不成, 算上会让其余分段一直暂缓.
        """
        key = copy_group_key(group[0])
        if key is None:
            return False
        library_id, root, _ = key
        stmt = select(MediaFile).where(
            col(MediaFile.library_id) == library_id,
            col(MediaFile.metadata_id).is_(None),
            col(MediaFile.status) != MediaFileStatus.FAILED,
            col(MediaFile.path).startswith(root, autoescape=True),
        )
        for other in (await session.exec(stmt)).all():
            if other.id is not None and copy_group_key(CopyFile(other.id, other.library_id, other.path, None)) == key:
                return True
        return False

    async def duration_segments_pending(self, media_file_id: int) -> bool:
        """这个文件所在的多段副本还没凑齐: 同目录还有没挂上影片的同组分段 (它们刮完才能判这份副本的片长).

        自动整理的门卡据此暂缓先刮完的分段, 免得它们先被整理走、与后刮完的分段分到两个目录各自被判成「片长不符」.
        """
        async with self._session() as session:
            group = await self._duration_group_of(session, media_file_id)
            return bool(group) and await self._has_unbound_siblings(session, group)

    async def drop_pending_reviews_of_file(self, media_file_id: int) -> tuple[int, int, int]:
        """(fork) 文件改了番号、不再挂原来那部片: 撤掉它还没处理的身份 / 系列文件夹 / 查重待审 (删行时这些随行级联删除).

        片长不符的不在这里撤: 由原影片的片长重判处理. 返回撤掉的 (身份, 系列文件夹, 查重) 待审条数, 供调用方记日志.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            identity = await session.exec(
                sqla_delete(IdentityReview).where(
                    col(IdentityReview.media_file_id) == media_file_id,
                    col(IdentityReview.kind) != IdentityReviewKind.DURATION,
                    col(IdentityReview.status) == IdentityReviewStatus.PENDING,
                )
            )
            series = await session.exec(
                sqla_delete(SeriesFolderReview).where(
                    col(SeriesFolderReview.media_file_id) == media_file_id,
                    col(SeriesFolderReview.status) == SeriesFolderReviewStatus.PENDING,
                )
            )
            duplicate = await session.exec(
                sqla_delete(DuplicateReview).where(
                    col(DuplicateReview.media_file_id) == media_file_id,
                    col(DuplicateReview.status) == DuplicateReviewStatus.PENDING,
                )
            )
            await session.commit()
            return identity.rowcount, series.rowcount, duplicate.rowcount

    async def sync_duration_review(
        self, metadata_id: int, *, tolerance_percent: float, tolerance_minutes: float
    ) -> DurationSyncResult:
        """按片长核对的结论更新这部影片的「片长不符」审核. 标称片长与各文件时长在写锁内读取并判定, 与写入同一事务.

        每份副本 (``copy_groups``) 分别判、各挂一条审核 (``kind=DURATION``, 挂在副本里编号最小的文件上):
        - 不符: 没有记录就新建; 已有待确认的只在数字变了时刷新; 此前被撤掉的重新转待审;
          人工确认过的只在「同一部影片、标称与实际都与确认时一致」时保持确认, 否则转回待审 (照 ``_stays_confirmed`` 的做法).
        - 相符: 仍待确认的记为重新核对通过, 该副本的文件记入 ``cleared_files``.
        - 不判 (标称片长缺失 / 为 0、任一分段时长缺失, 见 ``duration_judgeable``; 分集号对不上 ``ambiguous``; 同目录还有
          没挂上影片的同组分段): 现状不动, 待确认的不撤、不补排整理 (缺的数据补上后再判; 要放行请在审核页确认).
        审核行的 ``metadata_id`` 在重判时更新为当前影片. 副本的组成变了、或文件已改挂别的影片 (改番号重刮) / 已无影片而留下的待审也在这里撤掉.
        """
        result = DurationSyncResult()
        async with self._write_session() as session:
            await acquire_write_lock(session)
            metadata = await session.get(Metadata, metadata_id)
            # (fork, Q407) 旧 NFO 不能当判定依据: 片长只来自它时当没有, 以前据此挂的待审撤掉.
            old_nfo = metadata is not None and runtime_from_old_nfo(metadata.field_sources)
            runtime = metadata.runtime if metadata is not None and not old_nfo else None
            site_map = self._site_runtime_map(metadata.raw) if metadata is not None else {}
            site_runtimes = list(site_map.values())
            stmt = select(MediaFile).where(col(MediaFile.metadata_id) == metadata_id)
            files = [
                CopyFile(m.id, m.library_id, m.path, m.duration)
                for m in (await session.exec(stmt)).all()
                if m.id is not None
            ]
            groups = copy_groups(files)
            file_ids = [f.id for f in files]
            stmt2 = select(IdentityReview).where(
                col(IdentityReview.kind) == IdentityReviewKind.DURATION,
                (col(IdentityReview.media_file_id).in_(file_ids)) | (col(IdentityReview.metadata_id) == metadata_id)
                if file_ids
                else col(IdentityReview.metadata_id) == metadata_id,
            )
            reviews = {r.media_file_id: r for r in (await session.exec(stmt2)).all()}
            now = _utcnow()
            primaries = {group[0].id for group in groups}

            def withdraw(review: IdentityReview, context: list[dict[str, Any]] | None = None) -> None:
                review.metadata_id = metadata_id
                _recheck_passed(review, at=now, context=context)
                review.updated_at = now
                session.add(review)

            for media_id, review in reviews.items():
                if media_id in primaries or review.status is not IdentityReviewStatus.PENDING:
                    continue
                if media_id in file_ids:
                    withdraw(review)  # 副本的组成变了: 原来挂记录的文件不再是某份副本的第一个文件
                    result.cleared_files.append(media_id)
                    continue
                moved = await session.get(MediaFile, media_id)
                if moved is not None and moved.metadata_id is not None and moved.metadata_id != metadata_id:
                    continue  # 已改挂别的影片: 由那部影片的核对接手
                withdraw(review)  # 文件没了, 或不再挂影片 (撤销绑定)
                result.cleared_files.append(media_id)
            for group in groups:
                primary = group[0].id
                review = reviews.get(primary)
                durations = [f.duration for f in group]
                if old_nfo:
                    if review is not None and review.status is IdentityReviewStatus.PENDING:
                        withdraw(review)
                        result.cleared_files.extend(f.id for f in group)
                    continue
                if (
                    group.ambiguous
                    or not duration_judgeable(runtime, durations)
                    or await self._has_unbound_siblings(session, group)
                ):
                    continue
                mismatch = judge_duration_group(
                    runtime, durations, percent=tolerance_percent, minutes=tolerance_minutes
                )
                # 任一已通过身份核对的来源片长对得上就不算不符 (DMM 只有 DVD 片长, 文件常是 MGS 配信版, 带特典、更长).
                hits, mgs_context = self._mgs_edition_hits(  # (fork)
                    site_map,
                    metadata.raw if metadata is not None else {},
                    durations if mismatch is not None else (),
                    percent=tolerance_percent,
                    minutes=tolerance_minutes,
                )
                if mismatch is None or hits:
                    if review is not None and review.status is IdentityReviewStatus.PENDING:
                        withdraw(review, context=mgs_context if hits else None)
                        result.cleared_files.extend(f.id for f in group)
                    continue
                gap = explain_duration_gap(
                    site_runtimes, mismatch.total_seconds, percent=tolerance_percent, minutes=tolerance_minutes
                )
                if review is not None and await _recall_decision(  # (fork, Q627)
                    session,
                    review,
                    same_inputs=lambda p, m=mismatch: (p.metadata_id, p.reason) == (metadata_id, m.reason),
                    still_holds=lambda p, m=mismatch: (
                        p.resolution is IdentityResolution.CONFIRMED and self._duration_review_same(p, metadata_id, m)
                    ),
                ):
                    continue
                decided = _user_decision(review)
                if review is None:
                    review = IdentityReview(
                        media_file_id=primary,
                        kind=IdentityReviewKind.DURATION,
                        metadata_id=metadata_id,
                        verdict=IdentityVerdict.DURATION,
                        status=IdentityReviewStatus.PENDING,
                    )
                    result.created += 1
                elif self._duration_review_same(review, metadata_id, mismatch) and (
                    review.status is IdentityReviewStatus.PENDING or review.resolution is IdentityResolution.CONFIRMED
                ):
                    # 同一部影片、同样的标称与实际: 待确认的不刷新、确认过的不回到待审; 只有差距说明变了时就地更新说明
                    # (状态、请求分组、更新时间都不动: 说明只用于展示).
                    context = [
                        *self._duration_gap_context(gap),
                        *self._site_runtime_context(site_map, mismatch),
                        *mgs_context,
                        *self._kept_probe(review),
                    ]
                    if [d for d in review.differences if d.get("context")] != context:
                        review.differences = [*self._duration_differences(mismatch), *context]
                        session.add(review)
                    continue
                elif review.status is IdentityReviewStatus.PENDING:
                    result.refreshed += 1
                else:
                    result.created += 1  # 撤掉过的重新转待审; 确认过但影片或数字变了的也回到待审
                review.metadata_id = metadata_id
                review.verdict = IdentityVerdict.DURATION
                review.confidence = None
                review.reason = mismatch.reason
                review.file_duration = mismatch.total_seconds
                review.difference_reasons = ["duration_mismatch"]
                review.differences = [
                    *self._duration_differences(mismatch),
                    *self._duration_gap_context(gap),
                    *self._site_runtime_context(site_map, mismatch),  # (fork)
                    *mgs_context,
                    *self._kept_probe(review),
                ]
                review.status = IdentityReviewStatus.PENDING
                review.resolution = None
                review.updated_at = now
                stamp_group(review)  # 在任务里新建 / 转回待审: 记下拦下它的请求分组 (任务页按组聚合「等审核」)
                session.add(review)
                await _log_reopen(session, review, decided)  # (fork, Q627)
            await session.commit()
        return result

    @staticmethod
    def _site_runtime_context(site_map: dict[str, int | None], mismatch: DurationMismatch) -> list[dict[str, Any]]:
        """(fork) 片长不符的说明: 文件多少分、各来源多少分、像删减还是加长."""
        runtimes = {site: value for site, value in site_map.items() if value and site != "local_nfo"}
        if not runtimes:
            return []
        actual = mismatch.actual_minutes
        side = "像是删减" if actual < min(runtimes.values()) else "像是加长" if actual > max(runtimes.values()) else ""
        listed = "、".join(f"{site} {value}" for site, value in sorted(runtimes.items()))
        text = f"文件 {actual} 分; 各来源: {listed} 分" + (f"; {side}" if side else "")
        return [{"context": "site_runtimes", "text": text}]

    @staticmethod
    def _duration_differences(mismatch: DurationMismatch) -> list[dict[str, Any]]:
        return [{"field": "runtime", "nfo": mismatch.runtime_minutes, "online": mismatch.actual_minutes}]

    @staticmethod
    def _site_runtime_map(raw: dict[str, dict[str, Any]]) -> dict[str, int | None]:
        """各站快照里的标称片长 (站名 -> 片长, 同站多个语言节点取第一个有值的). 只取真正的站: 去掉旧 NFO (用户文件这边的证据, 不是站)、
        过时的快照与身份核对打了标记的站 (``current_sources``), 再去掉降级 (同作品、不同商品, 片长本来就差很远) 与存疑 (片长不可靠) 的站; 放行的站照常算."""
        runtimes: dict[str, int | None] = {}
        for key, snap in current_sources(raw).items():
            site = key.split(":", 1)[0]
            if site == str(SiteName.LOCAL_NFO) or _identity_state(snap) in (IDENTITY_DEMOTED, IDENTITY_DISPUTED):
                continue
            value = snap.get("runtime") if isinstance(snap, dict) else None
            runtime = value if isinstance(value, int) and not isinstance(value, bool) else None
            if runtimes.get(site) is None:
                runtimes[site] = runtime
        return runtimes

    @staticmethod
    def _mgs_context(site_map: dict[str, int | None], hits: dict[str, int]) -> list[dict[str, Any]]:
        """MGS 配信页的片长说明 (「上下文」项): ``matched`` 为真 = 文件对上的是 MGS 片长 (MGS 配信版, 可能含特典), 不是不符;
        MGS 有片长但没对上也记下 (``matched`` 为假), 审核卡上给人参考. 与 DMM 片长一致时不算「配信版」."""
        mgs = mgs_runtime_sites(site_map)
        if not mgs:
            return []
        hit = next((site for site in hits if site in mgs), None)
        site = hit or next(iter(mgs))
        return [{"context": "mgs_edition", "site": site, "runtime": mgs[site], "matched": hit is not None}]

    @classmethod
    def _mgs_edition_hits(
        cls,
        site_map: dict[str, int | None],
        raw: dict[str, dict[str, Any]],
        durations: Sequence[float | None],
        *,
        percent: float,
        minutes: float,
    ) -> tuple[dict[str, int], list[dict[str, Any]]]:
        """(fork) ``(对得上的来源 -> 片长, 上下文说明)``: MGS 配信页片长与文件对得上的; 或 MGS 片名写明「+N分」特典、某个非 MGS 来源片长
        加上 N 与文件对得上的 (说明里另有 ``base_runtime`` 普通版片长与 ``bonus``). ``durations`` 为空只给说明, 不比."""
        hits = matching_site_runtimes(site_map, durations, percent=percent, minutes=minutes) if durations else {}
        if hits:
            return hits, cls._mgs_context(site_map, hits)
        for key, snap in current_sources(raw).items():
            site = key.split(":", 1)[0]
            if not durations or site not in MGS_RUNTIME_SITES:
                continue
            bonus = mgs_bonus_minutes(snap.get("title") if isinstance(snap, dict) else None)
            if bonus and (extra := bonus_runtime_hits(site_map, durations, bonus, percent=percent, minutes=minutes)):
                base = next(iter(extra.values()))
                context = {"context": "mgs_edition", "site": site, "runtime": base + bonus, "matched": True}
                return extra, [{**context, "base_runtime": base, "bonus": bonus}]
        return {}, cls._mgs_context(site_map, {})

    @staticmethod
    def _kept_probe(review: IdentityReview | None) -> list[dict[str, Any]]:
        """补抓 MGS 的请求记号 (``mark_mgs_probe``): 刷新说明时保留, 免得重审又排一次补抓."""
        return [d for d in (review.differences if review is not None else []) if d.get("context") == "mgs_probe"]

    @staticmethod
    def _duration_gap_context(gap: DurationGap | None) -> list[dict[str, Any]]:
        """差距细分说明, 存进 ``differences`` 的「上下文」项 (``context`` 为真: 不进接口的差异列表, 也不参与旧 NFO 差别的比较键;
        接口从这里取 ``duration_gap``). 只用于展示, 不改变判定."""
        if gap is None:
            return []
        return [{"context": "duration_gap", "kind": gap.kind.value, "minutes": gap.minutes}]

    @classmethod
    def _duration_review_same(
        cls,
        review: IdentityReview,
        metadata_id: int,
        mismatch: DurationMismatch,
    ) -> bool:
        """同一部影片、同样的标称与实际 (不看差距细分说明: 它只用于展示, 变了不算判定变了)."""
        plain = [d for d in review.differences if not d.get("context")]
        return (
            review.metadata_id == metadata_id
            and review.reason == mismatch.reason
            and plain == cls._duration_differences(mismatch)
        )
