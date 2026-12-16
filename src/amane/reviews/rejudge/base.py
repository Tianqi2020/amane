"""重审器的公共基类: 按 ``(表, 版本列, 改动列)`` 驱动的「只改审核行本身」类别共用的落库逻辑."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Any

from ...db.repository import Repository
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
    from sqlmodel.ext.asyncio.session import AsyncSession


class RowRejudger:
    """子类给 ``kind`` / ``table`` / ``version_columns`` / ``change_columns``, 实现 ``pending_where`` 与 ``judge_rows``.

    ``judge_rows`` 只读离线判定; 写库经 ``apply_row`` (写锁内核对行版本 + 同事务记日志).
    """

    kind: RejudgeKind
    table: str
    version_columns: tuple[str, ...]
    change_columns: tuple[str, ...]

    def __init__(self, repo: Repository, hot: Any) -> None:
        self._repo = repo
        self._hot = hot

    def pending_where(self) -> list[Any]:
        raise NotImplementedError

    async def judge_rows(self, rows: Sequence[Any]) -> list[RejudgeVerdict]:
        raise NotImplementedError

    def mutate_for(self, verdict: RejudgeVerdict) -> Callable[[Any], None]:
        """落库时对行做的改动 (撤回 / 改写)."""
        raise NotImplementedError

    def row_snapshot(self, row: object) -> str:
        return snapshot_of(row, self.version_columns)

    async def candidates(self, scope: RejudgeScope) -> list[int]:
        rows = await self._repo.rejudge_rows(
            self.table, where=self.pending_where(), ids=scope.ids, metadata_ids=scope.metadata_ids
        )
        return [r.id for r in rows if r.id is not None]

    async def digest(self, scope: RejudgeScope) -> list[tuple[int, str]]:
        rows = await self._repo.rejudge_rows(
            self.table, where=self.pending_where(), ids=scope.ids, metadata_ids=scope.metadata_ids
        )
        return [(r.id, self.row_snapshot(r)) for r in rows if r.id is not None]

    def group_of(self, row_id: int) -> str:
        return ""

    async def judge_all(self, ids: Sequence[int]) -> list[RejudgeVerdict]:
        if not ids:
            return []
        rows = await self._repo.rejudge_rows(self.table, where=self.pending_where(), ids=ids)
        return await self.judge_rows(rows)

    def in_transaction_for(
        self, verdict: RejudgeVerdict, ctx: RejudgeContext
    ) -> Callable[[AsyncSession], Awaitable[Sequence[dict[str, Any]]]] | None:
        """要和改行放进同一个写事务的后半段 (如写演员字段); 返回的 follow_ups 记进日志. 默认没有."""
        return None

    async def apply(self, verdict: RejudgeVerdict, ctx: RejudgeContext) -> ApplyResult:
        if verdict.outcome not in (RejudgeOutcome.AUTO, RejudgeOutcome.WITHDRAW, RejudgeOutcome.RETAG):
            return ApplyResult(applied=False)
        log_id = await ctx.repo.rejudge_apply_row(
            task_id=ctx.task_id,
            kind=self.kind.value,
            table=self.table,
            row_id=verdict.row_id,
            expect_snapshot=verdict.snapshot,
            version_columns=self.version_columns,
            change_columns=self.change_columns,
            mutate=self.mutate_for(verdict),
            outcome=verdict.outcome.value,
            reason=verdict.reason,
            in_transaction=self.in_transaction_for(verdict, ctx),
        )
        return ApplyResult(applied=log_id is not None, log_ids=[log_id] if log_id is not None else [])
