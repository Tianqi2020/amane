"""(fork, 审查第 3 轮) 刮一位演员时连带要重核的**别人**: 与引起它的那次写入在同一个事务里排成离线重算任务.

以前在本任务里直接离线重刮别人: 那位可能正有自己的任务在跑 (旧快照会盖掉新快照), 本任务中途被杀时也会漏掉. 排成任务后由调度的
「同一演员不同时刮」保证先后, 写入提交了任务就在. 只在演员刮削里生效 (``actor_recheck_scope``), 界面上手动合并等不受影响.
"""

from __future__ import annotations

from collections.abc import Generator, Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

import structlog
from sqlmodel import col, select

from .models import Actor, FacetDedupReview, FacetDedupStatus, FacetKind

if TYPE_CHECKING:
    from sqlmodel.ext.asyncio.session import AsyncSession

logger = structlog.get_logger()

__all__ = [
    "MAX_RECHECK_DEPTH",
    "PARTNER_RECHECK_KEY",
    "PartnerRecheck",
    "actor_recheck_scope",
    "in_recheck_scope",
    "note_partner_recheck",
    "pending_partner_ids",
]

MAX_RECHECK_DEPTH = 4
"""一次刮削引出的重核再引出重核, 最多这么多层: 两位的判定互相影响、来回变时不会没完没了."""

PARTNER_RECHECK_KEY = "partner_recheck"
"""写会话 ``info`` 里的键 -> ``PartnerRecheck``; 提交前钩子据此排任务."""


@dataclass
class PartnerRecheck:
    depth: int
    sync_nfo: bool
    actor_ids: set[int]


@dataclass(frozen=True)
class _Scope:
    actor_id: int
    depth: int
    sync_nfo: bool


_SCOPE: ContextVar[_Scope | None] = ContextVar("actor_recheck_scope", default=None)


@contextmanager
def actor_recheck_scope(actor_id: int, *, depth: int, sync_nfo: bool) -> Generator[None]:
    token = _SCOPE.set(_Scope(actor_id, depth, sync_nfo))
    try:
        yield
    finally:
        _SCOPE.reset(token)


def in_recheck_scope() -> bool:
    """现在是不是在刮演员, 牵连到的人要不要找."""
    return _SCOPE.get() is not None


def note_partner_recheck(session: AsyncSession, actor_ids: Iterable[int | None]) -> None:
    """这次写入影响到这些演员: 提交时一起排上她们的离线重算 (本人不算, 由本任务当场重核)."""
    scope = _SCOPE.get()
    if scope is None:
        return
    ids = {int(i) for i in actor_ids if i is not None and i != scope.actor_id}
    if ids and scope.depth >= MAX_RECHECK_DEPTH:
        logger.warning(
            "actor partner recheck depth limit reached",
            actor_id=scope.actor_id,
            depth=scope.depth,
            not_rechecked=sorted(ids),
        )
    elif ids:
        noted = session.info.setdefault(PARTNER_RECHECK_KEY, PartnerRecheck(scope.depth + 1, scope.sync_nfo, set()))
        noted.actor_ids |= ids


async def pending_partner_ids(session: AsyncSession, name: str) -> list[int]:
    """与展示名 ``name`` 的演员同在「可能同一人」待审里的演员 (含她自己) 的 id."""
    groups = (
        await session.exec(
            select(FacetDedupReview.names).where(
                col(FacetDedupReview.kind) == FacetKind.ACTOR, col(FacetDedupReview.status) == FacetDedupStatus.PENDING
            )
        )
    ).all()
    names = sorted({n for group in groups if name in group for n in group})
    if not names:
        return []
    ids = (await session.exec(select(Actor.id).where(col(Actor.name).in_(names)))).all()
    return sorted(int(i) for i in ids if i is not None)
