"""用户认定的「可信来源站」与按站还原 (fork 自有; 台账 Q181 后续)."""

from __future__ import annotations

from sqlmodel import col, select

from ...undo import recording  # (fork)
from ..actor_trust_models import ActorTrustedSite
from ..models import ActorCorrection
from .actor_field_reviews import ActorCorrectionResult, ActorFieldReviewsRepoMixin
from .base import acquire_write_lock

WITHDRAW_APPLIED_BY = "actor_scrape.withdraw"
"""不可信来源回撤写进 ``actor_corrections.applied_by`` 的标记 (同 ``handlers/actor_withdraw.APPLIED_BY``)."""


class ActorTrustRepoMixin(ActorFieldReviewsRepoMixin):
    async def trusted_actor_sites(self, actor_id: int) -> set[str]:
        async with self._session() as session:
            rows = await session.exec(select(ActorTrustedSite.site).where(col(ActorTrustedSite.actor_id) == actor_id))
            return set(rows.all())

    async def trust_actor_site(self, actor_id: int, site: str, *, note: str = "") -> bool:
        """记下「用户认定 ``site`` 对这位演员可信」; 已记过返回 False."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            if await session.get(ActorTrustedSite, (actor_id, site)) is not None:
                return False
            session.add(ActorTrustedSite(actor_id=actor_id, site=site, note=note))
            await session.commit()
            return True

    async def untrust_actor_site(self, actor_id: int, site: str) -> bool:
        async with (
            self._write_session() as session,
            recording(
                session,
                kind="trusted_site_delete",
                title=f"取消信任来源: {site}",
                action="delete",
                entity="actors",
                entity_id=actor_id,
            ) as entry,
        ):
            await acquire_write_lock(session)
            row = await session.get(ActorTrustedSite, (actor_id, site))
            if row is None:
                return False
            await entry.capture(str(ActorTrustedSite.__tablename__), [actor_id], column="actor_id")
            await session.delete(row)
            await entry.commit()
            return True

    async def revert_site_withdrawals(self, actor_id: int, site: str) -> ActorCorrectionResult:
        """还原这位演员此前被「不可信来源回撤」撤掉的、出自 ``site`` 的别名、字段与外部编号 (按批次逐批还原, 其它站的不动)."""
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(ActorCorrection).where(
                        col(ActorCorrection.actor_id) == actor_id,
                        col(ActorCorrection.applied_by) == WITHDRAW_APPLIED_BY,
                        col(ActorCorrection.reverted_at).is_(None),
                    )
                )
            ).all()
        by_batch: dict[str, list[int]] = {}
        for row in rows:
            listed = row.kind in ("alias", "provider_id", "relink")
            sites = row.evidence.get("sites") if listed else [row.evidence.get("source")]
            if row.id is not None and isinstance(sites, list) and site in sites:
                by_batch.setdefault(row.batch_id, []).append(row.id)
        total = ActorCorrectionResult()
        for batch_id, ids in by_batch.items():
            part = await self.revert_actor_corrections(batch_id, only_ids=ids, trusted_site=site)
            total.done += part.done
            total.skipped += part.skipped
        return total
