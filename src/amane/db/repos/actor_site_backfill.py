"""演员资料来源对存量补抓的记录与选人 (fork; ``handlers/actor_site_backfill.py`` 用)."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime

from pydantic import BaseModel
from sqlalchemy import delete, func, or_, true, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlmodel import col, select

from ..models import Actor, ActorSiteBackfill, ActorSiteId, ActorSiteRetry, MetadataActor, Task, TaskStatus, TaskType
from .base import RepositoryMixinBase, acquire_write_lock, chunks
from .tasks import _insert_tasks, _payload_dict, _PendingTask, _resolve_group_id


class ActorSiteBackfillRepoMixin(RepositoryMixinBase):
    async def list_actors_with_image(self, url: str) -> list[tuple[int, str, dict]]:
        """(fork) 头像候选里有 ``url`` 的演员: ``(id, 展示名, raw)``. 判两人是否在用同一张图."""
        async with self._session() as session:
            images = func.json_each(Actor.image_urls).table_valued("value")
            stmt = select(Actor.id, Actor.name, Actor.raw).where(
                select(images.c.value).where(images.c.value == url).exists()
            )
            return [
                (int(i), str(name), dict(raw or {}))
                for i, name, raw in (await session.exec(stmt)).all()
                if i is not None
            ]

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

    async def forget_site_backfills(self, marks: Sequence[str]) -> None:
        """删掉这些记录: 排了但没发请求就放弃的, 之后可以再排."""
        if not marks:
            return
        async with self._write_session() as session:
            await acquire_write_lock(session)
            stmt = delete(ActorSiteBackfill).where(col(ActorSiteBackfill.site).in_(marks))
            await session.exec(stmt)  # type: ignore[call-overload]
            await session.commit()

    async def lower_site_backfill_priority(
        self,
        current: int,
        lowered: int,
        matches: Callable[[dict[str, object]], bool],
        *,
        mark: str,
        now: datetime,
    ) -> int:
        """排队中优先级为 ``current`` 且载荷满足 ``matches`` 的演员刮削改成 ``lowered``, 返回改了几条.
        ``mark`` 与改动同一事务记下; 已经记过的什么都不做."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            if await session.get(ActorSiteBackfill, mark) is not None:
                return 0
            rows = await session.exec(
                select(Task.id, Task.payload).where(
                    col(Task.status) == TaskStatus.QUEUED,
                    col(Task.type) == TaskType.ACTOR_SCRAPE,
                    col(Task.priority) == current,
                )
            )
            ids = [task_id for task_id, payload in rows.all() if task_id is not None and matches(dict(payload))]
            for chunk in chunks(ids):
                await session.exec(update(Task).where(col(Task.id).in_(chunk)).values(priority=lowered))  # type: ignore[call-overload]
            session.add(ActorSiteBackfill(site=mark, origin="align", actors=len(ids), queued_at=now))
            await session.commit()
        return len(ids)

    async def latest_actor_site_outcomes(self) -> dict[tuple[int, str], tuple[str, str | None]]:
        """任务记录里 (演员, 站) 最近一次的结果: ``(outcome, detail)``, 取自演员刮削 ``result.outcomes``, 按完成时刻取最后一条."""
        rows = func.json_each(col(Task.result), "$.outcomes").table_valued("value")
        stmt = (
            select(  # type: ignore[call-overload]
                func.json_extract(col(Task.payload), "$.actor_id"),
                func.json_extract(rows.c.value, "$.site"),
                func.json_extract(rows.c.value, "$.outcome"),
                func.json_extract(rows.c.value, "$.detail"),
            )
            .select_from(Task)
            .join(rows, true())
            .where(col(Task.type) == TaskType.ACTOR_SCRAPE, col(Task.finished_at).is_not(None))
            .order_by(col(Task.finished_at), col(Task.id))
        )
        async with self._session() as session:
            return {
                (actor_id, str(site).split(":", 1)[0]): (str(outcome), detail)
                for actor_id, site, outcome, detail in (await session.exec(stmt)).all()
                if isinstance(actor_id, int) and site is not None
            }

    async def requeue_actor_site_retries(
        self,
        pairs: Sequence[tuple[int, str]],
        payloads: Mapping[int, BaseModel],
        priority: int,
        *,
        mark: str,
        now: datetime,
    ) -> bool:
        """同一事务: 删掉 ``pairs`` 的 ``actor_site_retries`` 行, 按 ``payloads`` 排演员刮削 (已在队里的由入队层并入), 记下 ``mark``.
        ``mark`` 已经记过的什么都不做, 返回 ``False``."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            if await session.get(ActorSiteBackfill, mark) is not None:
                return False
            for actor_id, site in pairs:
                await session.exec(  # type: ignore[call-overload]
                    delete(ActorSiteRetry).where(
                        col(ActorSiteRetry.actor_id) == actor_id, col(ActorSiteRetry.site) == site
                    )
                )
            group: int | None = None
            if payloads:
                group = await _resolve_group_id(session, None, system=True)
                await _insert_tasks(
                    session,
                    [
                        _PendingTask(TaskType.ACTOR_SCRAPE, _payload_dict(p), priority, None, group)
                        for p in payloads.values()
                    ],
                )
            session.add(ActorSiteBackfill(site=mark, origin="requeue", actors=len(payloads), queued_at=now))
            await session.commit()
        self._notify_groups([group])
        return True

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

    async def list_actor_ids_with_site(self, site: str) -> list[int]:
        """``Actor.raw`` 里有这个站的快照、库里有作品的演员 id (升序)."""
        async with self._session() as session:
            rows = await session.exec(
                select(Actor.id)
                .where(func.json_type(col(Actor.raw), f'$."{site}"') == "object")
                .where(col(Actor.id).in_(select(col(MetadataActor.actor_id))))
                .order_by(col(Actor.id))
            )
            return [int(i) for i in rows.all() if i is not None]

    async def list_actor_gaps(self) -> list[tuple[int, set[str], set[str], set[str]]]:
        """库里有作品、资料有缺项 (没锁定) 的演员: ``(id, 缺的项, 快照里有的站, 锁定的字段)``, 按 id 升序."""
        keys = select(func.group_concat(func.json_each(col(Actor.raw)).table_valued("key").c.key)).scalar_subquery()
        names = ("overview", "birthday", "height", "bust", "waist", "hip", "cup")
        columns = [col(getattr(Actor, name)) for name in names]
        no_image = func.coalesce(func.json_array_length(col(Actor.image_urls)), 0) == 0
        async with self._session() as session:
            rows = await session.exec(
                select(col(Actor.id), col(Actor.locked_fields), no_image, keys, *columns)  # type: ignore[call-overload]
                .where(col(Actor.id).in_(select(col(MetadataActor.actor_id))))
                .where(or_(no_image, *(column.is_(None) for column in columns), col(Actor.overview) == ""))
                .order_by(col(Actor.id))
            )
            out: list[tuple[int, set[str], set[str], set[str]]] = []
            for actor_id, locked, without_image, sites, *values in rows.all():
                missing = {name for name, value in zip(names, values, strict=True) if value in (None, "")}
                if without_image:
                    missing.add("image_urls")
                missing -= set(locked or ())
                if missing and actor_id is not None:
                    out.append((int(actor_id), missing, set(str(sites or "").split(",")) - {""}, set(locked or ())))
            return out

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
        """``list_actor_ids_avbase_renamable`` 里快照缺 ``current_name_basis`` 或 ``credited_names`` (旧代码抓的, 没看过作品署名) 的."""
        return await self.list_actor_ids_avbase_renamable(only_with_works=only_with_works, without_credit_basis=True)

    async def list_actor_ids_avbase_renamable(
        self, *, only_with_works: bool = True, without_credit_basis: bool = False
    ) -> list[int]:
        """有 avbase 快照、展示名可能会改的演员 id (升序); 默认只取库里有作品的.

        展示名可能会改: avbase 快照有别名 (多个名義), 或展示名与 avbase 主名不同. 只有一个名義、展示名就是主名的, 最新署名只能是主名本身, 补了也不会改名."""
        async with self._session() as session:
            stmt = (
                select(Actor.id)
                .where(func.json_type(col(Actor.raw), '$."avbase"') == "object")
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
            if without_credit_basis:
                stmt = stmt.where(
                    or_(
                        func.json_extract(col(Actor.raw), '$."avbase"."current_name_basis"').is_(None),
                        func.json_extract(col(Actor.raw), '$."avbase"."credited_names"').is_(None),
                    )
                )
            if only_with_works:
                stmt = stmt.where(col(Actor.id).in_(select(col(MetadataActor.actor_id))))
            return [int(i) for i in (await session.exec(stmt)).all() if i is not None]
