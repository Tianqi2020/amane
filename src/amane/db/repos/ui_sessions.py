"""(fork, Q501 / Q505) 界面会话与无人模式的读写."""

from datetime import datetime

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..ui_session_models import AccessState, UiSession, UnattendedGrant
from .base import RepositoryMixinBase


class UiSessionRepoMixin(RepositoryMixinBase):
    async def list_ui_sessions(self, *, now: datetime) -> list[UiSession]:
        """没到期的会话, 含撤销了的 (用来区分「撤销」与「认不出」)."""
        async with self._session() as session:
            stmt = select(UiSession).where(col(UiSession.expires_at) > now).order_by(col(UiSession.id))
            return list((await session.exec(stmt)).all())

    async def save_ui_session(self, row: UiSession, *, generation: str | None = None) -> UiSession:
        """``generation``: 撤销时同一个事务里换代次."""
        async with self._write_session() as session:
            merged = await session.merge(row)
            if generation is not None:
                await _set_generation(session, generation)
            await session.commit()
            await session.refresh(merged)
            return merged

    async def latest_unattended_grant(self) -> UnattendedGrant | None:
        async with self._session() as session:
            stmt = select(UnattendedGrant).order_by(col(UnattendedGrant.id).desc()).limit(1)
            return (await session.exec(stmt)).first()

    async def save_unattended_grant(self, row: UnattendedGrant, *, generation: str) -> UnattendedGrant:
        async with self._write_session() as session:
            merged = await session.merge(row)
            await _set_generation(session, generation)
            await session.commit()
            await session.refresh(merged)
            return merged

    async def access_generation(self) -> str | None:
        async with self._session() as session:
            state = await session.get(AccessState, 1)
            return None if state is None else state.generation

    async def reset_access(self, generation: str, *, now: datetime) -> tuple[int, int]:
        """全部会话作废、开着的无人模式结束, 同一个事务换代次. 返回动到的 (会话数, 授权数)."""
        async with self._write_session() as session:
            sessions = (await session.exec(select(UiSession).where(col(UiSession.revoked_at).is_(None)))).all()
            for row in sessions:
                row.revoked_at = now
                session.add(row)
            grants = (await session.exec(select(UnattendedGrant).where(col(UnattendedGrant.ended_at).is_(None)))).all()
            for grant in grants:
                grant.ended_at = now
                grant.end_reason = "restored_backup"
                session.add(grant)
            await _set_generation(session, generation)
            await session.commit()
            return sum(row.expires_at > now for row in sessions), len(grants)


async def _set_generation(session: AsyncSession, generation: str) -> None:
    await session.merge(AccessState(id=1, generation=generation))
