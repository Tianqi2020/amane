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

    async def actor_match_entities(self) -> dict[str, frozenset[int]]:
        """比对键 -> 该名字 / 别名对应的演员实体 id (空键除外); 只读. 「现名（旧名）」要现名与旧名是同一个实体才当别名."""
        async with self._session() as session:
            names = (await session.exec(select(col(Actor.match_key), col(Actor.id)))).all()
            aliases = (await session.exec(select(col(ActorAlias.match_key), col(ActorAlias.actor_id)))).all()
        out: dict[str, set[int]] = {}
        for key, actor_id in (*names, *aliases):
            if key and actor_id is not None:
                out.setdefault(key, set()).add(int(actor_id))
        return {key: frozenset(ids) for key, ids in out.items()}
