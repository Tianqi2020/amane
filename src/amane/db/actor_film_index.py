"""(fork) 演员资料页作品表的内存反查索引: 归一番号 (不带开头数字段) -> ``(演员, 站, 页面写的番号)``.

「哪些演员的资料页列了这部片」每刮一部都要问, 整表展开 ``Actor.raw`` 的作品表一次要几秒; 这里每个引擎建一次, 之后只重读改过的演员
(与 ``actor_page_index`` 同一个提交后通知). 进程重启后重建, 不落库.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterable
from weakref import WeakKeyDictionary

from sqlalchemy import bindparam, text
from sqlalchemy.engine import Engine
from sqlmodel.ext.asyncio.session import AsyncSession

from ..crawlers.actor.film_numbers import listed_numbers
from ..crawlers.parsing import fold_number
from . import actor_page_index

__all__ = ["actor_film_index", "film_key"]

_LEADING_DIGITS = re.compile(r"^\d+(?=[a-z])")
_CHUNK = 500
_FILMS = text(
    "SELECT actors.id, sites.key, films.value FROM actors, json_each(actors.raw) AS sites, "
    "json_each(sites.value, '$.film_numbers') AS films WHERE sites.type = 'object'"
)


def film_key(number: str) -> str:
    """反查用的粗键; 是否真是同一部由调用方用 ``number_match`` 再核."""
    return _LEADING_DIGITS.sub("", fold_number(number))


class ActorFilmIndex:
    def __init__(self) -> None:
        self._films: dict[str, set[tuple[int, str, str]]] = {}
        self._keys_of: dict[int, set[str]] = {}
        self._stale: set[int] = set()
        self._built = False
        self._lock = asyncio.Lock()

    def mark(self, actor_ids: Iterable[int]) -> None:
        self._stale.update(actor_ids)

    async def listings(self, session: AsyncSession, number: str) -> set[tuple[int, str, str]]:
        async with self._lock:
            if not self._built:
                self._stale = set()
                self._films.clear()  # 上次没建完的
                self._keys_of.clear()
                await self._load(session, None)
                self._built = True
            elif self._stale:
                pending, self._stale = self._stale, set()
                ordered = sorted(pending)
                try:
                    for actor_id in ordered:
                        for key in self._keys_of.pop(actor_id, ()):
                            self._films[key] = {row for row in self._films.get(key, ()) if row[0] != actor_id}
                    for start in range(0, len(ordered), _CHUNK):
                        await self._load(session, ordered[start : start + _CHUNK])
                except BaseException:
                    self._stale |= pending  # 没读完 (出错 / 取消): 下次再补
                    raise
            return set(self._films.get(film_key(number), ()))

    async def _load(self, session: AsyncSession, actor_ids: list[int] | None) -> None:
        stmt = _FILMS
        if actor_ids is not None:
            stmt = text(f"{_FILMS.text} AND actors.id IN :ids").bindparams(bindparam("ids", actor_ids, expanding=True))
        for actor_id, site, written in (await session.execute(stmt)).all():  # type: ignore[deprecated]  # ty: ignore[deprecated]
            if actor_id is None or not isinstance(written, str):
                continue
            for number in listed_numbers(written):
                if key := film_key(number):
                    self._films.setdefault(key, set()).add((int(actor_id), str(site), number))
                    self._keys_of.setdefault(int(actor_id), set()).add(key)


_INDEXES: WeakKeyDictionary[Engine, ActorFilmIndex] = WeakKeyDictionary()


def actor_film_index(session: AsyncSession) -> ActorFilmIndex:
    """这个会话所连数据库的索引 (每个引擎一份)."""
    bind = session.sync_session.get_bind()
    return _INDEXES.setdefault(bind.engine, ActorFilmIndex())


def _mark(engine: Engine, actor_ids: Iterable[int]) -> None:
    if (index := _INDEXES.get(engine)) is not None:
        index.mark(actor_ids)


actor_page_index.on_actor_commit(_mark)
