"""(fork) 写请求总记录的读写."""

from datetime import datetime
from typing import Any

from sqlmodel import col, func, select

from ..operation_log_models import OperationLog
from .base import RepositoryMixinBase


class OperationLogRepoMixin(RepositoryMixinBase):
    async def add_operation(self, row: OperationLog) -> None:
        async with self._write_session() as session:
            session.add(row)
            await session.commit()

    async def list_operations(
        self,
        *,
        operator: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[list[OperationLog], int]:
        """新的在前; ``operator`` 按前缀筛. 返回 ``(本页, 总数)``."""
        where: list[Any] = []
        if operator:
            where.append(col(OperationLog.operator).startswith(operator, autoescape=True))
        if since is not None:
            where.append(col(OperationLog.at) >= since)
        if until is not None:
            where.append(col(OperationLog.at) <= until)
        async with self._session() as session:
            total = (await session.exec(select(func.count()).select_from(OperationLog).where(*where))).one()
            stmt = select(OperationLog).where(*where).order_by(col(OperationLog.id).desc()).offset(offset).limit(limit)
            return list((await session.exec(stmt)).all()), total
