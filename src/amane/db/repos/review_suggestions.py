"""(fork) 大模型对待审的建议 (``ReviewSuggestion``): 共演待审、演员资料来源待审的「建议批量确认」."""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlmodel import col, delete, select

from ..models import ReviewSuggestion, ReviewSuggestionKind
from ..repo_types import _utcnow
from .base import RepositoryMixinBase, acquire_write_lock, chunks


@dataclass(frozen=True)
class SuggestionDraft:
    subject_id: int
    subject_key: str
    choice: str
    confidence: float
    reason: str
    model: str | None = None


class ReviewSuggestionsRepoMixin(RepositoryMixinBase):
    async def put_review_suggestions(
        self, kind: ReviewSuggestionKind, drafts: Sequence[SuggestionDraft], *, now: datetime | None = None
    ) -> int:
        """按 (kind, 主体, 键) 覆盖写入建议; 返回写入条数."""
        if not drafts:
            return 0
        stamp = now or _utcnow()
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for draft in drafts:
                row = (
                    await session.exec(
                        select(ReviewSuggestion).where(
                            col(ReviewSuggestion.kind) == kind,
                            col(ReviewSuggestion.subject_id) == draft.subject_id,
                            col(ReviewSuggestion.subject_key) == draft.subject_key,
                        )
                    )
                ).first()
                if row is None:
                    row = ReviewSuggestion(
                        kind=kind,
                        subject_id=draft.subject_id,
                        subject_key=draft.subject_key,
                        choice=draft.choice,
                        confidence=draft.confidence,
                    )
                row.choice = draft.choice
                row.confidence = draft.confidence
                row.reason = draft.reason
                row.model = draft.model
                row.created_at = stamp
                session.add(row)
            await session.commit()
        return len(drafts)

    async def get_review_suggestions(
        self, kind: ReviewSuggestionKind, subject_ids: Collection[int]
    ) -> dict[tuple[int, str], ReviewSuggestion]:
        """主体 id -> 这些主体的建议, 键 ``(主体 id, 键)``."""
        out: dict[tuple[int, str], ReviewSuggestion] = {}
        async with self._session() as session:
            for batch in chunks(list(dict.fromkeys(subject_ids))):
                rows = (
                    await session.exec(
                        select(ReviewSuggestion).where(
                            col(ReviewSuggestion.kind) == kind, col(ReviewSuggestion.subject_id).in_(batch)
                        )
                    )
                ).all()
                out.update({(r.subject_id, r.subject_key): r for r in rows})
        return out

    async def clear_review_suggestions(self, kind: ReviewSuggestionKind, keys: Collection[tuple[int, str]]) -> None:
        """这些主体的建议已用掉 (批量确认后): 删掉, 依据已记在各审核页自己的决定里."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for subject_id, subject_key in keys:
                await session.exec(
                    delete(ReviewSuggestion).where(
                        col(ReviewSuggestion.kind) == kind,
                        col(ReviewSuggestion.subject_id) == subject_id,
                        col(ReviewSuggestion.subject_key) == subject_key,
                    )
                )
            await session.commit()
