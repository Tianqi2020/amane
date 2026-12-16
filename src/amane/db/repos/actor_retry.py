"""演员站点请求失败后的定时重排 (fork): 读 / 记 ``actor_site_retries`` 与扫描带失败标记的站点快照 (``handlers/actor_retry.py`` 用)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import delete as sql_delete
from sqlalchemy import func, literal
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlmodel import col, select

from ..models import Actor, ActorSiteRetry
from .base import RepositoryMixinBase, acquire_write_lock


class ActorRetryRepoMixin(RepositoryMixinBase):
    async def list_actors_with_stale_snapshots(self) -> list[tuple[int, dict[str, object]]]:
        """``raw`` 里带 ``_stale`` 标记的演员 (id, raw); 先在库里按文本筛一遍, 避免把全部演员的快照读出来."""
        async with self._session() as session:
            rows = await session.exec(
                select(col(Actor.id), col(Actor.raw)).where(
                    func.instr(func.cast(col(Actor.raw), literal("TEXT")), "_stale") > 0
                )
            )
            return [(int(i), dict(raw or {})) for i, raw in rows.all() if i is not None]

    async def actor_site_retry_counts(self) -> dict[tuple[int, str], int]:
        async with self._session() as session:
            rows = await session.exec(select(ActorSiteRetry))
            return {(r.actor_id, r.site): r.retries for r in rows.all()}

    async def mark_actor_sites_retried(self, pairs: list[tuple[int, str]], *, now: datetime) -> None:
        """每个 (演员, 站) 的重排次数加 1."""
        if not pairs:
            return
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for actor_id, site in pairs:
                stmt = sqlite_insert(ActorSiteRetry).values(actor_id=actor_id, site=site, retries=1, last_retry_at=now)
                await session.exec(  # type: ignore[call-overload]
                    stmt.on_conflict_do_update(
                        index_elements=["actor_id", "site"],
                        set_={"retries": ActorSiteRetry.retries + 1, "last_retry_at": now},
                    )
                )
            await session.commit()

    async def clear_actor_site_retries(self, pairs: list[tuple[int, str]]) -> None:
        """站点已不再失败的 (演员, 站): 清掉次数, 之后再失败重新数."""
        if not pairs:
            return
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for actor_id, site in pairs:
                await session.exec(  # type: ignore[call-overload]
                    sql_delete(ActorSiteRetry).where(
                        col(ActorSiteRetry.actor_id) == actor_id, col(ActorSiteRetry.site) == site
                    )
                )
            await session.commit()
