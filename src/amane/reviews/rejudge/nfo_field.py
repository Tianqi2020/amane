"""NFO 字段冲突待审的重审 (``nfo_field_reviews``).

(fork, 2026-12-19) 旧 NFO 不是可信来源 (用户 12-15 / 12-19): 取值不再拿它与网上比谁对, 这类待审行已没有「按规则重判」的办法.
以前留下的待审行一律保留 (不改行、不改影片取值), 理由写明: 它们会在下次刮削 / 离线重算时按新规则结案 (``replace_nfo_reviews``,
取值按网上来源重算, 旧 NFO 只在网上完全没有值时兜底). 聚合规则转人工的行 (发售日单一来源、版次待定、男演员待审) 同样保留待人工.
不联网、不调大模型、不排整理、不排 NFO 同步.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from ...db.models import RULE_REASON_PREFIX, NfoFieldReview, NfoReviewStatus
from .protocol import (
    ApplyResult,
    RejudgeContext,
    RejudgeKind,
    RejudgeOutcome,
    RejudgeScope,
    RejudgeVerdict,
)
from .rows import snapshot_of

_VERSION_COLUMNS = ("status", "choice", "nfo_value", "online_value", "evidence", "confidence", "reason", "metadata_id")
_LEGACY_REASON = "旧 NFO 不再参与取值, 这条会在下次刮削 / 离线重算时按新规则结案"
_RULE_REASON = "聚合规则转人工的待审, 不是旧 NFO 判的, 留待人工"


class NfoFieldRejudger:
    kind = RejudgeKind.NFO_FIELD

    def __init__(self, repo: Any, hot: Any) -> None:
        self._repo = repo
        self._hot = hot

    async def _pending(
        self, ids: Sequence[int] | None = None, metadata_ids: Sequence[int] | None = None
    ) -> list[NfoFieldReview]:
        return await self._repo.rejudge_rows(
            "nfo_field_reviews",
            where=[NfoFieldReview.status == NfoReviewStatus.PENDING],
            ids=ids,
            metadata_ids=metadata_ids,
        )

    async def candidates(self, scope: RejudgeScope) -> list[int]:
        return [r.id for r in await self._pending(scope.ids, scope.metadata_ids) if r.id is not None]

    async def digest(self, scope: RejudgeScope) -> list[tuple[int, str]]:
        return [
            (r.id, snapshot_of(r, _VERSION_COLUMNS))
            for r in await self._pending(scope.ids, scope.metadata_ids)
            if r.id is not None
        ]

    def group_of(self, row_id: int) -> str:
        return ""

    async def judge_all(self, ids: Sequence[int]) -> list[RejudgeVerdict]:
        if not ids:
            return []
        out: list[RejudgeVerdict] = []
        for row in await self._pending(ids):
            assert row.id is not None
            meta = await self._repo.get_metadata(row.metadata_id)
            rule = row.reason.startswith(RULE_REASON_PREFIX)
            out.append(
                RejudgeVerdict(
                    row_id=row.id,
                    outcome=RejudgeOutcome.KEEP,
                    subject=f"{meta.number if meta is not None else row.metadata_id} · {row.field.value}",
                    reason=_RULE_REASON if rule else _LEGACY_REASON,
                    detail={"field": row.field.value, "metadata_id": row.metadata_id},
                    snapshot=snapshot_of(row, _VERSION_COLUMNS),
                    metadata_id=row.metadata_id,
                )
            )
        out.sort(key=lambda v: v.row_id)
        return out

    async def apply(self, verdict: RejudgeVerdict, ctx: RejudgeContext) -> ApplyResult:
        return ApplyResult(applied=False)
