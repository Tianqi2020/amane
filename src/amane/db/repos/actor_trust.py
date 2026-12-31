"""用户认定的「可信来源站」与按站还原 (fork 自有; 台账 Q181 后续)."""

from __future__ import annotations

from sqlalchemy import func
from sqlmodel import col, select

from ...aggregate.actor_dup import normalize_id
from ...undo import recording  # (fork)
from ..actor_trust_models import ActorTrustedSite
from ..models import ActorCorrection, FacetDedupReview, FacetDedupStatus, FacetKind
from ..repo_types import MergeRecord
from .actor_field_reviews import ActorCorrectionResult, ActorFieldReviewsRepoMixin
from .base import acquire_write_lock

WITHDRAW_APPLIED_BY = "actor_scrape.withdraw"
"""不可信来源回撤写进 ``actor_corrections.applied_by`` 的标记 (同 ``handlers/actor_withdraw.APPLIED_BY``)."""


class ActorTrustRepoMixin(ActorFieldReviewsRepoMixin):
    async def merged_page_ids(self, actor_id: int) -> set[tuple[str, str]]:
        """(fork, Q319) 并进这位演员的实体各自经作品核对采用的资料页编号: (站, 归一后的编号).

        合并时两边同一个站只能留一个网址, 被并方那一页的编号带过来了、网址没带, 之后重刮核对不到它; 它仍是本人的页.
        取自合并存档 (``ActorMergeArchive``); 撤销过的合并不算, 被并方名下只凭名字采用的页不算."""
        target = func.json_extract(col(FacetDedupReview.affected), "$.actor_archive.target_row.id")
        async with self._session() as session:
            rows = await session.exec(
                select(col(FacetDedupReview.affected)).where(
                    col(FacetDedupReview.kind) == FacetKind.ACTOR,
                    col(FacetDedupReview.status).in_((FacetDedupStatus.MERGED, FacetDedupStatus.AUTO_MERGED)),
                    target == actor_id,
                )
            )
            affected = [MergeRecord.model_validate(item) for item in rows.all()]
        found: set[tuple[str, str]] = set()
        for record in affected:
            if record.actor_archive is None:
                continue
            for source in record.actor_archive.sources:
                ids = source.row.get("provider_ids") or {}
                for row in source.identity_records:
                    site = str(row.get("site"))
                    page = (row.get("detail") or {}).get("page_ids", {}).get(site)
                    norm = normalize_id(site, ids.get(site))
                    if (
                        str(row.get("status")).casefold() == "accepted"
                        and str(row.get("evidence")).casefold() == "confirmed"
                        and norm is not None
                        and norm == normalize_id(site, page)
                    ):
                        found.add((site, norm))
        return found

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
