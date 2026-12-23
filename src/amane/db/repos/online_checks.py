"""「联网问过哪些站」记录的数据访问 (fork 自有; 业务见 ``amane.handlers.online_check``)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import delete
from sqlmodel import col, select

from ...enums import CompletenessItem
from ..online_check_models import OnlineCheck
from .base import RepositoryMixinBase, chunks

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence


class OnlineChecksRepoMixin(RepositoryMixinBase):
    async def online_checks(self, metadata_ids: Collection[int] | None = None) -> dict[int, OnlineCheck]:
        """影片 id -> 记录; ``metadata_ids`` 不给时取全部."""
        async with self._session() as session:
            if metadata_ids is None:
                return {row.metadata_id: row for row in (await session.exec(select(OnlineCheck))).all()}
            out: dict[int, OnlineCheck] = {}
            for batch in chunks(sorted(set(metadata_ids))):
                rows = await session.exec(select(OnlineCheck).where(col(OnlineCheck.metadata_id).in_(batch)))
                out.update({row.metadata_id: row for row in rows.all()})
            return out

    async def unchecked_items(self, metadata_ids: Collection[int]) -> dict[int, frozenset[CompletenessItem]]:
        """这些影片里还有站没答复过的缺项 (``completeness.evaluate`` 的 ``unchecked``); 没有的影片不出现."""
        known = {str(item) for item in CompletenessItem}
        return {
            metadata_id: frozenset(CompletenessItem(item) for item in row.items if item in known)
            for metadata_id, row in (await self.online_checks(metadata_ids)).items()
            if row.checked_at is None
        }

    async def save_online_checks(self, rows: Sequence[OnlineCheck]) -> None:
        """按影片 id 新增或整行替换."""
        if not rows:
            return
        async with self._write_session() as session:
            for row in rows:
                await session.merge(OnlineCheck(**row.model_dump()))
            await session.commit()

    async def delete_online_checks(self, metadata_ids: Collection[int]) -> None:
        if not metadata_ids:
            return
        async with self._write_session() as session:
            for batch in chunks(sorted(set(metadata_ids))):
                await session.exec(delete(OnlineCheck).where(col(OnlineCheck.metadata_id).in_(batch)))  # type: ignore[call-overload]
            await session.commit()
