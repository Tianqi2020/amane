"""每月更新演员资料 (fork): 选出要检查的演员."""

from sqlmodel import col, select

from ..models import Actor, MetadataActor
from .base import RepositoryMixinBase


class ActorRefreshRepoMixin(RepositoryMixinBase):
    async def list_actor_ids_for_refresh(self, *, only_with_works: bool = True) -> list[int]:
        """id 升序. ``only_with_works`` 时只取在库里有作品 (出演关联) 的演员."""
        async with self._session() as session:
            stmt = select(Actor.id).order_by(col(Actor.id))
            if only_with_works:
                stmt = stmt.where(col(Actor.id).in_(select(col(MetadataActor.actor_id))))
            return [int(i) for i in (await session.exec(stmt)).all() if i is not None]
