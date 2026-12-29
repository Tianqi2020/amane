"""演员站点请求失败后的定时重排 (fork): 读 / 记 ``actor_site_retries`` 与扫描带失败标记的站点快照 (``handlers/actor_retry.py`` 用)."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import datetime

from sqlalchemy import String, cast, func, literal_column, or_
from sqlalchemy import delete as sql_delete
from sqlalchemy import select as sa_select
from sqlalchemy import update as sql_update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlmodel import col, select

from ...enums import ActorField
from ..models import Actor, ActorSiteRetry, Task, TaskStatus, TaskType
from .base import RepositoryMixinBase, acquire_write_lock, chunks

_INSERT_CHUNK = 500


class ActorRetryRepoMixin(RepositoryMixinBase):
    async def list_actors_with_stale_snapshots(self) -> list[tuple[int, dict[str, object]]]:
        """``raw`` 里带 ``_stale`` 标记的演员 (id, raw); 先在库里按文本筛一遍, 避免把全部演员的快照读出来."""
        async with self._session() as session:
            rows = await session.exec(
                select(col(Actor.id), col(Actor.raw)).where(func.instr(cast(col(Actor.raw), String), "_stale") > 0)
            )
            return [(int(i), dict(raw or {})) for i, raw in rows.all() if i is not None]

    async def actor_site_retry_counts(self) -> dict[tuple[int, str], int]:
        async with self._session() as session:
            rows = await session.exec(select(ActorSiteRetry))
            return {(r.actor_id, r.site): r.retries for r in rows.all()}

    async def actor_site_retry_state(self) -> dict[tuple[int, str], tuple[int, datetime]]:
        """(演员, 站) → (已排次数, 上次排的时刻), 供退避判断."""
        async with self._session() as session:
            rows = await session.exec(select(ActorSiteRetry))
            return {(r.actor_id, r.site): (r.retries, r.last_retry_at) for r in rows.all()}

    async def never_fetched_pairs(self, pairs: Iterable[tuple[int, str]]) -> set[tuple[int, str]]:
        """给出的 (演员, 站) 里, 演员仍在、而 ``raw`` 还没有该站快照 (连「查无此人」的空快照都没有) 的."""
        wanted = set(pairs)
        # 每个演员的 raw 只解析一次: 取顶层键 (值为 null 的键也算有), 站在 Python 里比.
        site_keys = literal_column("(SELECT json_group_array(key) FROM json_each(actors.raw))")
        keys: dict[int, set[str]] = {}
        async with self._session() as session:
            for batch in chunks(sorted({actor_id for actor_id, _ in wanted})):
                stmt = sa_select(col(Actor.id), site_keys).where(col(Actor.id).in_(batch))
                for actor_id, names in (await (await session.connection()).execute(stmt)).all():
                    if actor_id is not None:
                        keys[actor_id] = set(json.loads(names))
        return {(actor_id, site) for actor_id, site in wanted if actor_id in keys and site not in keys[actor_id]}

    async def note_actor_sites_never_fetched(self, failed_at: Mapping[tuple[int, str], datetime]) -> None:
        """请求失败又没有旧快照可标 ``_stale`` 的 (演员, 站) → 失败时刻: 各记一行 0 次. 已有的行不动 (次数与时刻由重试调度管)."""
        rows = [
            {"actor_id": i, "site": site, "retries": 0, "last_retry_at": at}
            for (i, site), at in sorted(failed_at.items())
        ]
        if not rows:
            return
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for start in range(0, len(rows), _INSERT_CHUNK):
                await session.exec(  # type: ignore[call-overload]
                    sqlite_insert(ActorSiteRetry)
                    .values(rows[start : start + _INSERT_CHUNK])
                    .on_conflict_do_nothing(index_elements=["actor_id", "site"])
                )
            await session.commit()

    async def active_actor_scrape_ids(self) -> set[int]:
        """已有排队中 / 在跑的 ``ACTOR_SCRAPE`` 的演员 id (只认 JSON 整数的 ``actor_id``). 排队中的离线重算不计: 规则更新后一次有几千条,
        优先级低于站点重试, 计算在内时重试要等它们全部做完."""
        path = "$.actor_id"
        extracted = func.json_extract(col(Task.payload), path)
        async with self._session() as session:
            rows = await session.exec(
                select(extracted).where(
                    col(Task.type) == TaskType.ACTOR_SCRAPE,
                    col(Task.status).in_((TaskStatus.QUEUED, TaskStatus.RUNNING)),
                    func.json_type(col(Task.payload), path) == "integer",
                    or_(
                        col(Task.status) == TaskStatus.RUNNING,
                        func.coalesce(func.json_type(col(Task.payload), "$.offline"), "") != "true",
                    ),
                )
            )
            return {int(v) for v in rows.all() if v is not None}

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

    async def refund_actor_site_retries(self, pairs: list[tuple[int, str]]) -> None:
        """每个 (演员, 站) 的重排次数减 1 (最少 0): 那一次没发出请求. 上次排的时刻不动; 没有行的不管."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for actor_id, site in pairs:
                await session.exec(  # type: ignore[call-overload]
                    sql_update(ActorSiteRetry)
                    .where(
                        col(ActorSiteRetry.actor_id) == actor_id,
                        col(ActorSiteRetry.site) == site,
                        col(ActorSiteRetry.retries) > 0,
                    )
                    .values(retries=ActorSiteRetry.retries - 1)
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

    async def list_unlocked_actor_images(self) -> list[tuple[int, list[str]]]:
        """(fork) 有头像网址且头像字段没锁定的演员: ``(id, image_urls)``."""
        async with self._session() as session:
            stmt = select(Actor.id, Actor.image_urls, Actor.locked_fields).order_by(col(Actor.id))
            return [
                (int(actor_id), list(urls))
                for actor_id, urls, locked in (await session.exec(stmt)).all()
                if actor_id is not None and urls and str(ActorField.IMAGE_URLS) not in (locked or [])
            ]
