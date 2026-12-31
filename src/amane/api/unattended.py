"""(fork, Q505) 无人模式: 用户在界面上打开后, 报了名字的本机脚本做审批名单里的操作不用逐次带原话.

整理 (落盘) 与只认界面的那一档不在此列. 状态在表 ``unattended_grant``, 不进设置 (改设置、改回设置、设置导入都碰不到);
读不出来按关处理. 到期按绝对时刻判, 不靠定时器. 约定见 ``docs/dev/api.md``「无人模式」.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import structlog

from ..db.ui_session_models import UnattendedGrant
from ..events import Event, EventType

if TYPE_CHECKING:
    from ..db.repository import Repository
    from ..events import EventBus
    from .access_generation import AccessGeneration

logger = structlog.get_logger("amane.unattended")


def _now() -> datetime:
    return datetime.now(UTC)


def _stamp(value: datetime) -> str:
    return value.astimezone().strftime("%Y-%m-%d %H:%M")


def describe(grant: UnattendedGrant) -> str:
    """记进「原话」那一列的放行说明."""
    until = _stamp(grant.expires_at) if grant.expires_at is not None else "一直开"
    return f"无人模式放行 #{grant.id}（开于 {_stamp(grant.enabled_at)}，到 {until}）"


class UnattendedService:
    def __init__(
        self,
        repo: Repository,
        event_bus: EventBus,
        generation: AccessGeneration,
        *,
        now: Callable[[], datetime] = _now,
    ) -> None:
        self._repo = repo
        self._generation = generation
        self._events = event_bus
        self.now = now
        self._grant: UnattendedGrant | None = None
        self._pending: set[asyncio.Task[None]] = set()

    async def load(self) -> None:
        self._grant = None
        try:
            grant = await self._repo.latest_unattended_grant()
            if grant is None or grant.ended_at is not None:
                return
            if grant.expires_at is not None and grant.expires_at <= self.now():
                await self._end(grant, "expired_while_stopped")
                return
        except Exception:
            logger.error("unattended state unreadable, treated as off", exc_info=True)
            return
        self._grant = grant
        logger.warning("unattended mode is still on", grant_id=grant.id, expires_at=str(grant.expires_at))

    def current(self) -> UnattendedGrant | None:
        grant = self._grant
        if grant is None:
            return None
        if grant.expires_at is not None and grant.expires_at <= self.now():
            self._grant = None
            task = asyncio.get_running_loop().create_task(self._expire(grant))
            self._pending.add(task)
            task.add_done_callback(self._pending.discard)
            return None
        return grant

    async def _expire(self, grant: UnattendedGrant) -> None:
        try:
            await self._end(grant, "expired")
        except Exception:
            logger.error("unattended expiry not recorded", grant_id=grant.id, exc_info=True)
        await self._changed()

    async def _end(self, grant: UnattendedGrant, reason: str) -> None:
        grant.ended_at = self.now()
        grant.end_reason = reason
        async with self._generation.change() as generation:
            await self._repo.save_unattended_grant(grant, generation=generation)
        logger.info("unattended mode ended", grant_id=grant.id, reason=reason)

    async def _changed(self) -> None:
        await self._events.broadcast(Event(type=EventType.LOG, data={"type": "unattended.changed"}))

    async def enable(self, hours: int | None, *, enabled_by: int | None) -> UnattendedGrant:
        """``hours`` 空 = 一直开. 开着时再调是重开."""
        previous = self._grant
        self._grant = None
        if previous is not None:
            await self._end(previous, "reopened")
        now = self.now()
        async with self._generation.change() as generation:
            grant = await self._repo.save_unattended_grant(
                UnattendedGrant(
                    enabled_at=now,
                    expires_at=None if hours is None else now + timedelta(hours=hours),
                    enabled_by=enabled_by,
                ),
                generation=generation,
            )
        self._grant = grant
        logger.warning("unattended mode on", grant_id=grant.id, hours=hours)
        await self._changed()
        return grant

    async def end_if_opened_by(self, session_ids: frozenset[int], reason: str) -> None:
        grant = self._grant
        if grant is None or grant.enabled_by not in session_ids:
            return
        self._grant = None
        await self._end(grant, reason)
        await self._changed()

    async def disable(self) -> None:
        grant = self._grant
        self._grant = None  # 先收紧, 写库失败也不再放行
        if grant is None:
            return
        await self._end(grant, "manual")
        await self._changed()
