"""(fork, Q627) 用户定过的审核行被程序改回待审时的留痕: 原结论记进重审日志, 输入改回时放回.

日志的 ``outcome`` 是 ``REOPEN``, ``before`` / ``after`` 是改写前后的列值; 审核页可按它「恢复待审」撤回这次改回.
"""

from collections.abc import Sequence
from typing import Any

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..review_rejudge_models import ReviewRejudgeLog

REOPEN = "reopen"
RETURNED = "输入改回, 原结论恢复"
"""程序自己放回原结论时写的撤销说明; 与用户撤销区分开."""


async def reopen_logs(session: AsyncSession, row_table: str, row_id: int) -> Sequence[ReviewRejudgeLog]:
    """这一行的留痕, 新的在前."""
    stmt = (
        select(ReviewRejudgeLog)
        .where(
            col(ReviewRejudgeLog.row_table) == row_table,
            col(ReviewRejudgeLog.row_id) == row_id,
            col(ReviewRejudgeLog.outcome) == REOPEN,
        )
        .order_by(col(ReviewRejudgeLog.id).desc())
    )
    return (await session.exec(stmt)).all()


def add_reopen_log(
    session: AsyncSession, kind: str, row_table: str, row_id: int, before: dict[str, Any], after: dict[str, Any]
) -> None:
    session.add(
        ReviewRejudgeLog(
            kind=kind,
            row_table=row_table,
            row_id=row_id,
            outcome=REOPEN,
            reason=f"依据变了, 重新待审; 原结论: {before['resolution']}",
            before=before,
            after=after,
        )
    )
