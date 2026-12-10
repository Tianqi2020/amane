from collections.abc import Mapping, Sequence
from typing import Any

from sqlmodel import col, delete, select

from ...version import get_version
from ..models import CostarRecord, CostarStatus
from ..repo_types import _utcnow
from .base import RepositoryMixinBase, acquire_write_lock


class CostarsRepoMixin(RepositoryMixinBase):
    async def replace_costar_records(self, metadata_id: int, entries: Sequence[Mapping[str, Any]]) -> None:
        """这部的共演处置记录整组替换 (``ScrapeHandler`` 写库之后调用): 每次刮削按当时的 raw 重算; 用户撤回过的行保留, 同名的新行不再写."""
        version = get_version()
        async with self._write_session() as session:
            await acquire_write_lock(session)
            revoked = set(
                (
                    await session.exec(
                        select(col(CostarRecord.name)).where(
                            col(CostarRecord.metadata_id) == metadata_id,
                            col(CostarRecord.status) == CostarStatus.REVOKED,
                        )
                    )
                ).all()
            )
            await session.exec(
                delete(CostarRecord).where(
                    col(CostarRecord.metadata_id) == metadata_id, col(CostarRecord.status) != CostarStatus.REVOKED
                )
            )
            now = _utcnow()
            for entry in entries:
                if entry["name"] in revoked:
                    continue
                session.add(
                    CostarRecord(
                        metadata_id=metadata_id,
                        name=entry["name"],
                        status=CostarStatus(entry["status"]),
                        reason=entry.get("reason"),
                        sources=list(entry.get("sources", ())),
                        groups=list(entry.get("groups", ())),
                        written=dict(entry.get("written", {})),
                        code_version=version,
                        created_at=now,
                        updated_at=now,
                    )
                )
            await session.commit()

    async def list_costar_records(self, metadata_id: int) -> list[CostarRecord]:
        """这部的共演处置记录: 先待审、已补入, 再撤回的."""
        async with self._session() as session:
            rows = await session.exec(
                select(CostarRecord).where(col(CostarRecord.metadata_id) == metadata_id).order_by(col(CostarRecord.id))
            )
            return sorted(
                rows.all(), key=lambda r: (r.status is CostarStatus.REVOKED, r.status is CostarStatus.ADOPTED)
            )

    async def revoked_costar_names(self, metadata_id: int) -> list[str]:
        """用户撤回过的补入共演 (重刮不再补)."""
        async with self._session() as session:
            rows = await session.exec(
                select(col(CostarRecord.name)).where(
                    col(CostarRecord.metadata_id) == metadata_id, col(CostarRecord.status) == CostarStatus.REVOKED
                )
            )
            return list(rows.all())

    async def revoke_costar(self, metadata_id: int, name: str) -> bool:
        """撤回一条共演记录 (已补入或待审): 置为 ``REVOKED``; 下次重刮不再补这个人. 记录不存在返回假."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            row = (
                await session.exec(
                    select(CostarRecord).where(
                        col(CostarRecord.metadata_id) == metadata_id, col(CostarRecord.name) == name
                    )
                )
            ).first()
            if row is None:
                return False
            row.status = CostarStatus.REVOKED
            row.updated_at = _utcnow()
            session.add(row)
            await session.commit()
            return True
