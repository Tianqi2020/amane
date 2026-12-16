"""只看库、只改审核行本身的两类重审: 系列文件夹 / 重复影片 (演员字段在 ``actor_field.py``).

两类都不走各自「重新检查」入口 (那会排整理): 判定只读库, 撤回只把审核行记为已处理并写重审日志, 可撤销.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ...db.models import (
    DuplicateResolution,
    DuplicateReview,
    DuplicateReviewStatus,
    SeriesFolderResolution,
    SeriesFolderReview,
    SeriesFolderReviewStatus,
)
from ...handlers.series_folder import current_mismatched_folder
from .base import RowRejudger
from .protocol import RejudgeKind, RejudgeOutcome, RejudgeVerdict


def _verdict(
    rejudger: RowRejudger, row: Any, subject: str, outcome: RejudgeOutcome, reason: str, metadata_id: int | None = None
) -> RejudgeVerdict:
    return RejudgeVerdict(
        row_id=row.id,
        outcome=outcome,
        subject=subject,
        reason=reason,
        detail={},
        snapshot=rejudger.row_snapshot(row),
        metadata_id=metadata_id,
    )


class SeriesFolderRejudger(RowRejudger):
    kind = RejudgeKind.SERIES_FOLDER
    table = "series_folder_reviews"
    version_columns = (
        "status",
        "resolution",
        "media_file_id",
        "metadata_id",
        "folder_name",
        "series",
        "approved_series",
    )
    change_columns = ("status", "resolution", "updated_at")

    def pending_where(self) -> list[Any]:
        return [SeriesFolderReview.status == SeriesFolderReviewStatus.PENDING]

    async def judge_rows(self, rows: Sequence[SeriesFolderReview]) -> list[RejudgeVerdict]:
        out: list[RejudgeVerdict] = []
        for row in rows:
            media = await self._repo.get_media_file(row.media_file_id)
            meta = await self._repo.get_metadata(row.metadata_id)
            subject = f"{meta.number if meta else row.metadata_id} · {row.folder_name}"
            outcome, reason = RejudgeOutcome.KEEP, "文件夹与系列仍不一致"
            if media is None or meta is None:
                reason = "文件或影片已不存在"
            else:
                library = await self._repo.get_library(media.library_id)
                if library is None:
                    reason = "所在库已不存在"
                elif await current_mismatched_folder(self._repo, Path(media.path), meta, Path(library.path)) is None:
                    outcome, reason = RejudgeOutcome.WITHDRAW, "现在系列与文件夹一致"
            out.append(_verdict(self, row, subject, outcome, reason, row.metadata_id))
        return out

    def mutate_for(self, verdict: RejudgeVerdict) -> Callable[[SeriesFolderReview], None]:
        from ...db.repo_types import _utcnow

        def mutate(row: SeriesFolderReview) -> None:
            row.status = SeriesFolderReviewStatus.RESOLVED
            row.resolution = SeriesFolderResolution.SOURCE_CHANGED
            row.updated_at = _utcnow()

        return mutate


class DuplicateRejudger(RowRejudger):
    kind = RejudgeKind.DUPLICATE
    table = "duplicate_reviews"
    version_columns = ("status", "resolution", "media_file_id", "other_media_file_id", "metadata_id")
    change_columns = ("status", "resolution", "updated_at")

    def pending_where(self) -> list[Any]:
        return [DuplicateReview.status == DuplicateReviewStatus.PENDING]

    async def judge_rows(self, rows: Sequence[DuplicateReview]) -> list[RejudgeVerdict]:
        out: list[RejudgeVerdict] = []
        for row in rows:
            meta = await self._repo.get_metadata(row.metadata_id)
            subject = f"{meta.number if meta else row.metadata_id} · {Path(row.path).name}"
            outcome, reason = RejudgeOutcome.KEEP, "库里仍有同番号同版本的文件"
            mine = await self._repo.get_media_file(row.media_file_id) if row.media_file_id is not None else None
            other = (
                await self._repo.get_media_file(row.other_media_file_id)
                if row.other_media_file_id is not None
                else None
            )
            if mine is None:
                outcome, reason = RejudgeOutcome.WITHDRAW, "被拦下的文件已不在库里"
            elif mine.metadata_id != row.metadata_id:
                outcome, reason = RejudgeOutcome.WITHDRAW, "被拦下的文件已换了条目"
            elif other is None:
                outcome, reason = RejudgeOutcome.WITHDRAW, "库里已有的那个文件已不在"
            elif other.metadata_id != row.metadata_id:
                outcome, reason = RejudgeOutcome.WITHDRAW, "库里已有的文件换了条目, 不再重复"
            out.append(_verdict(self, row, subject, outcome, reason, row.metadata_id))
        return out

    def mutate_for(self, verdict: RejudgeVerdict) -> Callable[[DuplicateReview], None]:
        from ...db.repo_types import _utcnow

        def mutate(row: DuplicateReview) -> None:
            row.status = DuplicateReviewStatus.RESOLVED
            row.resolution = DuplicateResolution.SOURCE_CHANGED
            row.updated_at = _utcnow()

        return mutate
