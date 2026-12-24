"""演员资料来源对存量补抓的记录与选人 (fork; ``handlers/actor_site_backfill.py`` 用)."""

from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import func, or_
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlmodel import col, select

from ..models import Actor, ActorSiteBackfill, ActorSiteId, MetadataActor
from .base import RepositoryMixinBase, acquire_write_lock


class ActorSiteBackfillRepoMixin(RepositoryMixinBase):
    async def list_actors_with_image(self, url: str) -> list[tuple[int, str, dict]]:
        """(fork) 头像候选里有 ``url`` 的演员: ``(id, 展示名, raw)``. 判两人是否在用同一张图."""
        async with self._session() as session:
            images = func.json_each(Actor.image_urls).table_valued("value")
            stmt = select(Actor.id, Actor.name, Actor.raw).where(
                select(images.c.value).where(images.c.value == url).exists()
            )
            return [
                (int(i), str(name), raw or {}) for i, name, raw in (await session.exec(stmt)).all() if i is not None
            ]

    async def list_actor_image_urls_like(self, part: str) -> list[list[str]]:
        """(fork) 头像候选里有网址含 ``part`` 的演员的全部头像候选."""
        async with self._session() as session:
            images = func.json_each(Actor.image_urls).table_valued("value")
            stmt = select(Actor.image_urls).where(select(images.c.value).where(images.c.value.contains(part)).exists())
            return [list(urls or []) for urls in (await session.exec(stmt)).all()]

    async def list_backfilled_sites(self) -> set[str]:
        """已记录的站 (老站基线与排过补抓的新站)."""
        async with self._session() as session:
            return {str(site) for site in (await session.exec(select(ActorSiteBackfill.site))).all()}

    async def site_backfill_origins(self) -> dict[str, str]:
        """已记录的站 → ``baseline`` / ``backfill``."""
        async with self._session() as session:
            rows = await session.exec(select(ActorSiteBackfill.site, ActorSiteBackfill.origin))
            return {str(site): str(origin) for site, origin in rows.all()}

    async def record_site_backfill(self, site: str, *, origin: str, actors: int, now: datetime) -> None:
        """记一个站已处理 (已有记录不覆盖: 重复调用不改首次的时间与人数); 唯一例外是 ``baseline`` 改成真补过的 ``backfill``."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            stmt = sqlite_insert(ActorSiteBackfill).values(site=site, origin=origin, actors=actors, queued_at=now)
            await session.exec(  # type: ignore[call-overload]
                stmt.on_conflict_do_update(
                    index_elements=["site"],
                    set_={"origin": origin, "actors": actors, "queued_at": now},
                    where=(col(ActorSiteBackfill.origin) == "baseline") & (stmt.excluded.origin != "baseline"),
                )
            )
            await session.commit()

    async def list_actor_ids_missing_site(
        self, site: str, *, only_with_works: bool = True, only_with_site_id: str | None = None
    ) -> list[int]:
        """``Actor.raw`` 里还没有这个站快照的演员 id (升序); ``only_with_works`` 时只取库里有作品的;
        ``only_with_site_id`` 给出站名时只取影片署名里记过该站女优编号的 (``actor_site_ids``): 只按编号查的站 (dmm) 没有编号的演员不会有结果, 不排任务."""
        async with self._session() as session:
            stmt = (
                select(Actor.id).where(func.json_type(col(Actor.raw), f'$."{site}"').is_(None)).order_by(col(Actor.id))
            )
            if only_with_works:
                stmt = stmt.where(col(Actor.id).in_(select(col(MetadataActor.actor_id))))
            if only_with_site_id is not None:
                stmt = stmt.where(
                    col(Actor.id).in_(
                        select(col(ActorSiteId.actor_id)).where(col(ActorSiteId.site) == only_with_site_id)
                    )
                )
            return [int(i) for i in (await session.exec(stmt)).all() if i is not None]

    async def list_avbase_pages_under_other_names(self) -> list[tuple[int, str, list[str]]]:
        """avbase 快照的主名不是展示名的演员 (只取库里有作品的): ``(id, 展示名, 页面列着的全部名字)``, 按 id 升序."""
        avbase = func.json_extract(col(Actor.raw), '$."avbase"')
        async with self._session() as session:
            rows = await session.exec(
                select(col(Actor.id), col(Actor.name), avbase)
                .where(func.json_type(col(Actor.raw), '$."avbase"') == "object")
                .where(func.json_extract(col(Actor.raw), '$."avbase"."name"') != col(Actor.name))
                .where(col(Actor.id).in_(select(col(MetadataActor.actor_id))))
                .order_by(col(Actor.id))
            )
            out: list[tuple[int, str, list[str]]] = []
            for actor_id, name, page in rows.all():
                if actor_id is None:
                    continue
                snapshot = json.loads(page)
                listed = [snapshot.get("name"), snapshot.get("current_name"), *(snapshot.get("aliases") or [])]
                out.append((actor_id, name, [n for n in listed if isinstance(n, str) and n]))
            return out

    async def list_actor_ids_avbase_without_credit_basis(self, *, only_with_works: bool = True) -> list[int]:
        """有 avbase 快照、但快照里没有 ``current_name_basis`` (旧代码没看过作品署名) 的演员 id (升序); 默认只取库里有作品的.

        只取展示名可能会改的: avbase 快照有别名 (多个名義), 或展示名与 avbase 主名不同. 只有一个名義、展示名就是主名的, 最新署名只能是主名本身, 补了也不会改名."""
        async with self._session() as session:
            stmt = (
                select(Actor.id)
                .where(func.json_type(col(Actor.raw), '$."avbase"') == "object")
                .where(func.json_extract(col(Actor.raw), '$."avbase"."current_name_basis"').is_(None))
                .where(
                    or_(
                        func.coalesce(
                            func.json_array_length(func.json_extract(col(Actor.raw), '$."avbase"."aliases"')), 0
                        )
                        > 0,
                        func.json_extract(col(Actor.raw), '$."avbase"."name"') != col(Actor.name),
                    )
                )
                .order_by(col(Actor.id))
            )
            if only_with_works:
                stmt = stmt.where(col(Actor.id).in_(select(col(MetadataActor.actor_id))))
            return [int(i) for i in (await session.exec(stmt)).all() if i is not None]
