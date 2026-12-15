"""打码还原待审的重审 (``unmask_records`` 里 ``pending > 0`` 的当前行).

还原要用各来源同一字段的值, 离线只能靠存下的 ``original``: 重审只比判定时的词表版本 —— 词表变了 -> 需重刮 (按新词表重算要走刮削路径,
由「重刮」按钮的缓存重刮完成); 没变 -> 保持. 重审从不改 ``unmask_records`` 与人工判定 (``unmask_decisions``).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from sqlmodel import col

from ...aggregate.unmask import load_lexicon
from ...db.models import UnmaskRecord
from .protocol import (
    ApplyResult,
    RejudgeContext,
    RejudgeKind,
    RejudgeOutcome,
    RejudgeScope,
    RejudgeVerdict,
)
from .rows import snapshot_of

if TYPE_CHECKING:
    from ...db.repository import Repository

_COLUMNS = ("pending", "lexicon_version", "original_hash", "restored", "superseded_at", "field")


class UnmaskRejudger:
    kind = RejudgeKind.UNMASK

    def __init__(self, repo: Repository, hot: object) -> None:
        self._repo = repo
        self._hot = hot

    async def _rows(self, ids: Sequence[int] | None, metadata_ids: Sequence[int] | None = None) -> list[UnmaskRecord]:
        return await self._repo.rejudge_rows(
            "unmask_records",
            where=[col(UnmaskRecord.pending) > 0, col(UnmaskRecord.superseded_at).is_(None)],
            ids=ids,
            metadata_ids=metadata_ids,
        )

    async def candidates(self, scope: RejudgeScope) -> list[int]:
        return [r.id for r in await self._rows(scope.ids, scope.metadata_ids) if r.id is not None]

    async def digest(self, scope: RejudgeScope) -> list[tuple[int, str]]:
        return [
            (r.id, snapshot_of(r, _COLUMNS))
            for r in await self._rows(scope.ids, scope.metadata_ids)
            if r.id is not None
        ]

    def group_of(self, row_id: int) -> str:
        return ""

    async def judge_all(self, ids: Sequence[int]) -> list[RejudgeVerdict]:
        if not ids:
            return []
        version = load_lexicon().version
        out: list[RejudgeVerdict] = []
        for row in await self._rows(ids):
            assert row.id is not None
            meta = await self._repo.get_metadata(row.metadata_id)
            number = meta.number if meta is not None else str(row.metadata_id)
            if row.lexicon_version != version:
                outcome, reason = RejudgeOutcome.NEEDS_RESCRAPE, "词表已更新, 要重刮才会按新词表重算"
            else:
                outcome, reason = RejudgeOutcome.KEEP, "词表与判定依据没变, 离线无法重算"
            out.append(
                RejudgeVerdict(
                    row_id=row.id,
                    outcome=outcome,
                    subject=f"{number} · {row.field.value}",
                    reason=reason,
                    detail={"field": row.field.value, "pending": row.pending},
                    snapshot=snapshot_of(row, _COLUMNS),
                    metadata_id=row.metadata_id,
                )
            )
        return out

    async def apply(self, verdict: RejudgeVerdict, ctx: RejudgeContext) -> ApplyResult:
        return ApplyResult(applied=False)  # 打码还原的重审不写任何行
