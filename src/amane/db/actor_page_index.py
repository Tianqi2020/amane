"""(fork, 审查第 3 轮) 站点快照与库里外部编号的内存索引: ``(站, 键, 归一后的编号) -> 演员``; 库里合并后的编号记在 ``MERGED`` 这个「站」下.

``find_page_claims`` 每刮一位都要问「别人的快照里有没有这个编号」, 整表扫 ``Actor.raw`` (每位几十 KB) 一次要几秒. 这里每个引擎建一次索引,
之后只重读改过的演员: 演员行的 ORM 写入 (全部写入路径都经 ORM) 在**提交后**记进待更新集合, 下次查询前先补上; 回滚的不记. 进程重启后重建, 不落库.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary

from sqlalchemy import event, func
from sqlalchemy.orm import Session, object_session
from sqlmodel import col, select

from ..aggregate.actor_dup import normalize_id
from ..utils.name_key import match_key
from .models import Actor

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection, Engine
    from sqlmodel.ext.asyncio.session import AsyncSession

__all__ = ["MERGED", "TITLES", "ActorPageIndex", "actor_page_index", "note_actor_rows"]

MERGED = ""
"""``Actor.provider_ids`` (合并后写进库里的编号) 在索引里的「站」名."""
TITLES = "sougouwiki#title"
"""sougouwiki 页面标题里的艺名在索引里的「站」名: 键 ``name``, 值是比对键."""

_TOUCHED_KEY = "actor_page_index_touched"
_CHUNK = 500

type PageKey = tuple[str, str, str]


class ActorPageIndex:
    def __init__(self) -> None:
        self._owners: dict[PageKey, set[int]] = {}
        self._keys_of: dict[int, set[PageKey]] = {}
        # (fork) 反查: ``(键, 编号) -> 给过它的站``, 以及两位以上给着的那些 ``(键, 编号)``; 都不含 ``TITLES``
        self._sites_of: dict[tuple[str, str], set[str]] = {}
        self._shared: set[tuple[str, str]] = set()
        self._stale: set[int] = set()
        self._built = False
        self._lock = asyncio.Lock()
        self.rows_read = 0
        """累计读过的演员快照行数 (测试据此确认没有整表重扫)."""

    def mark(self, actor_ids: Iterable[int]) -> None:
        self._stale.update(actor_ids)

    async def owners(self, session: AsyncSession, site: str, ids: Mapping[str, str]) -> set[int]:
        """快照里 ``site`` 这一站给过 ``ids`` (已归一) 任一编号的演员."""
        async with self._lock:
            await self._refresh(session)
            return {owner for key, value in ids.items() for owner in self._owners.get((site, key, value), ())}

    async def owners_anywhere(self, session: AsyncSession, key: str, value: str) -> set[int]:
        """任何一站的快照给过 ``key`` 这个编号 (已归一) 的演员 (库里合并后的编号不算)."""
        async with self._lock:
            await self._refresh(session)
            return {
                i
                for site in self._sites_of.get((key, value), ())
                if site != MERGED
                for i in self._owners[site, key, value]
            }

    async def contested(self, session: AsyncSession) -> set[int]:
        """同一个编号 (不论哪一站或库里合并后的) 有两位以上给着的演员."""
        async with self._lock:
            await self._refresh(session)
            return {i for pair in self._shared for i in self._holders(pair)}

    async def _refresh(self, session: AsyncSession) -> None:
        if self._built and not self._stale:
            return
        pending, self._stale = self._stale, set()
        # 本会话还没提交的写入也会被读进来: 读完放回待更新集合, 回滚 / 取消后下次重读, 不把没提交的值留在索引里
        uncommitted = session.info.setdefault(_TOUCHED_KEY, set())
        try:
            if not self._built:
                self._owners.clear()
                self._keys_of.clear()
                self._sites_of.clear()
                self._shared.clear()
                await self._load(session, None)
                self._built = True
                self._stale |= uncommitted
                return
            ordered = sorted(pending)
            for start in range(0, len(ordered), _CHUNK):
                chunk = ordered[start : start + _CHUNK]
                for actor_id in chunk:
                    self._drop(actor_id)
                await self._load(session, chunk)
            self._stale |= uncommitted
        except BaseException:
            self._stale |= pending  # 没读完 (出错 / 取消): 下次再补
            raise

    async def _load(self, session: AsyncSession, actor_ids: list[int] | None) -> None:
        snapshots = func.json_each(col(Actor.raw)).table_valued("key", "value", "type")
        pages = (
            select(
                func.json_group_array(
                    func.json_array(snapshots.c.key, func.json_extract(snapshots.c.value, "$.provider_ids"))
                )
            )
            .select_from(snapshots)
            .where(snapshots.c.type == "object")
            .scalar_subquery()
        )
        titles = func.json_array(
            *(func.json_extract(col(Actor.raw), f"$.sougouwiki.{part}") for part in ("name", "current_name", "aliases"))
        )
        stmt = select(Actor.id, Actor.provider_ids, pages, titles)
        if actor_ids is not None:
            stmt = stmt.where(col(Actor.id).in_(actor_ids))
        for actor_id, merged, listed, titled in (await session.exec(stmt)).all():
            self.rows_read += 1
            if actor_id is None:
                continue
            keys: set[PageKey] = set()
            if isinstance(merged, dict):
                keys |= {(MERGED, k, norm) for k, value in merged.items() if (norm := normalize_id(k, value))}
            name, current, aliases = json.loads(titled)
            names = [name, current, *(aliases if isinstance(aliases, list) else json.loads(aliases or "[]"))]
            keys |= {(TITLES, "name", key) for n in names if isinstance(n, str) and (key := match_key(n))}
            for site, raw_ids in json.loads(listed or "[]"):
                ids: Any = json.loads(raw_ids) if isinstance(raw_ids, str) and raw_ids.startswith("{") else raw_ids
                if isinstance(ids, dict):
                    keys |= {(site, k, norm) for k, value in ids.items() if (norm := normalize_id(k, value))}
            if keys:
                self._add(int(actor_id), keys)

    def _add(self, actor_id: int, keys: set[PageKey]) -> None:
        self._keys_of[actor_id] = keys
        for site, key, value in keys:
            self._owners.setdefault((site, key, value), set()).add(actor_id)
            if site != TITLES:
                self._sites_of.setdefault((key, value), set()).add(site)
                self._recount((key, value))

    def _holders(self, pair: tuple[str, str]) -> set[int]:
        return {i for site in self._sites_of.get(pair, ()) for i in self._owners[site, *pair]}

    def _recount(self, pair: tuple[str, str]) -> None:
        if len(self._holders(pair)) > 1:
            self._shared.add(pair)
        else:
            self._shared.discard(pair)

    def _drop(self, actor_id: int) -> None:
        for key in self._keys_of.pop(actor_id, ()):
            owners = self._owners.get(key)
            if owners is None:
                continue
            owners.discard(actor_id)
            site, pair = key[0], (key[1], key[2])
            if not owners:
                del self._owners[key]
                if site != TITLES:
                    sites = self._sites_of[pair]
                    sites.discard(site)
                    if not sites:
                        del self._sites_of[pair]
            if site != TITLES:
                self._recount(pair)


_INDEXES: WeakKeyDictionary[Engine, ActorPageIndex] = WeakKeyDictionary()


def _engine_of(bind: Engine | Connection) -> Engine:
    return bind.engine


def actor_page_index(session: AsyncSession) -> ActorPageIndex:
    """这个会话所连数据库的索引 (每个引擎一份)."""
    return _INDEXES.setdefault(_engine_of(session.sync_session.get_bind()), ActorPageIndex())


def _touched(_mapper: object, _connection: object, target: Actor) -> None:
    session = object_session(target)
    if session is not None and target.id is not None:
        session.info.setdefault(_TOUCHED_KEY, set()).add(target.id)


def note_actor_rows(session: AsyncSession, actor_ids: Iterable[int]) -> None:
    """(fork) 不经 ORM 的批量删改 (``delete(Actor)`` 之类) 不触发上面的监听: 由调用方登记, 提交后一样通知."""
    session.info.setdefault(_TOUCHED_KEY, set()).update(actor_ids)


def uncommitted_actor_rows(session: AsyncSession) -> set[int]:
    """(fork, Q494) 本事务里写过、还没提交 (索引里还是旧值) 的演员行."""
    return set(session.info.get(_TOUCHED_KEY, ()))


_COMMIT_HOOKS: list[Callable[[Engine, Iterable[int]], None]] = []


def on_actor_commit(hook: Callable[[Engine, Iterable[int]], None]) -> None:
    """(fork) 演员行提交后也通知别的内存索引 (``actor_film_index``)."""
    _COMMIT_HOOKS.append(hook)


def _committed(session: Session) -> None:
    if session.in_nested_transaction():  # (fork) 释放保存点也派发这个事件: 等外层提交
        return
    touched = session.info.pop(_TOUCHED_KEY, None)
    if not touched:
        return
    engine = _engine_of(session.get_bind())
    if (index := _INDEXES.get(engine)) is not None:
        index.mark(touched)
    for hook in _COMMIT_HOOKS:
        hook(engine, touched)


def _rolled_back(session: Session) -> None:
    if session.in_nested_transaction():  # (fork) 只退回保存点: 外层事务里记下的照旧通知
        return
    session.info.pop(_TOUCHED_KEY, None)


for _name in ("after_insert", "after_update", "after_delete"):
    event.listen(Actor, _name, _touched)
event.listen(Session, "after_commit", _committed)
event.listen(Session, "after_rollback", _rolled_back)
