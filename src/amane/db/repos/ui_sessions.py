"""(fork, Q501 / Q505) 界面会话与无人模式的读写."""

from datetime import datetime

from sqlmodel import col, select

from ..ui_session_models import UiSession, UnattendedGrant
from .base import RepositoryMixinBase


class UiSessionRepoMixin(RepositoryMixinBase):
    async def list_ui_sessions(self, *, now: datetime) -> list[UiSession]:
        """没到期的会话, 含撤销了的 (用来区分「撤销」与「认不出」)."""
        async with self._session() as session:
            stmt = select(UiSession).where(col(UiSession.expires_at) > now).order_by(col(UiSession.id))
            return list((await session.exec(stmt)).all())

    async def save_ui_session(self, row: UiSession) -> UiSession:
        async with self._write_session() as session:
            merged = await session.merge(row)
            await session.commit()
            await session.refresh(merged)
            return merged

    async def latest_unattended_grant(self) -> UnattendedGrant | None:
        async with self._session() as session:
            stmt = select(UnattendedGrant).order_by(col(UnattendedGrant.id).desc()).limit(1)
            return (await session.exec(stmt)).first()

    async def save_unattended_grant(self, row: UnattendedGrant) -> UnattendedGrant:
        async with self._write_session() as session:
            merged = await session.merge(row)
            await session.commit()
            await session.refresh(merged)
            return merged
