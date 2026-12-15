"""(fork) 已有演员的比对键 (演员名与别名的 ``match_key``): 「・」连写拆不拆的依据 (``crawlers/cast_names.py``)."""

from __future__ import annotations

from sqlmodel import col, select

from ..models import Actor, ActorAlias
from .base import RepositoryMixinBase


class CastRosterRepoMixin(RepositoryMixinBase):
    async def actor_match_keys(self) -> frozenset[str]:
        """库里全部演员的名字与别名的比对键 (空键除外); 只读."""
        async with self._session() as session:
            names = (await session.exec(select(col(Actor.match_key)))).all()
            aliases = (await session.exec(select(col(ActorAlias.match_key)))).all()
        return frozenset(key for key in (*names, *aliases) if key)
