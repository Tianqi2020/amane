"""影片版本的手动选择 (fork 自有; 业务见 ``amane.release_version``)."""

from __future__ import annotations

from sqlalchemy import delete
from sqlmodel import col, select

from ..release_version_models import MetadataReleaseVersion
from .base import RepositoryMixinBase, acquire_write_lock


class ReleaseVersionsRepoMixin(RepositoryMixinBase):
    async def get_release_version_choice(self, metadata_id: int) -> str | None:
        """手动选的版本名; 没选过为空."""
        async with self._session() as session:
            row = await session.get(MetadataReleaseVersion, metadata_id)
            return row.name if row is not None else None

    async def list_release_version_choices(self) -> dict[int, str]:
        """全部手动选择 (影片 id -> 版本名)."""
        async with self._session() as session:
            rows = (await session.exec(select(MetadataReleaseVersion))).all()
            return {row.metadata_id: row.name for row in rows}

    async def set_release_version_choice(self, metadata_id: int, name: str | None) -> None:
        """记下手动选的版本; ``name`` 为空时撤销手动选择 (回到自动识别)."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            await session.exec(
                delete(MetadataReleaseVersion).where(col(MetadataReleaseVersion.metadata_id) == metadata_id)
            )
            if name is not None:
                session.add(MetadataReleaseVersion(metadata_id=metadata_id, name=name))
            await session.commit()
