"""封面偏小的影片: 从 avbase 作品里找 DUGA 的大封面, 找到就由 ``COMPILATION_SYNC`` 排一次「只重做图片」. 换不换由 ``media/duga_cover.py`` 下载比对后定."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..media.duga_cover import is_duga
from ..media.resource_store import unscaled_size
from .numbers import number_key
from .store import COMPILATION_DB_NAME, now_iso

if TYPE_CHECKING:
    from ..db.repos.compilations import CoverRow
    from ..db.repository import Repository
    from ..media.resource_store import ResourceStore
    from .avbase import AvbaseWork

__all__ = ["SMALL_WIDTH", "defer_offer", "new_covers", "small_covers", "stored_covers"]

logger = structlog.get_logger()

SMALL_WIDTH = 909
"""封面宽不超过它才去找: DUGA 的封面宽 1000, 至少大 ``duga_cover.MIN_GAIN`` 倍才会换."""


async def small_covers(repo: Repository, resources: ResourceStore) -> list[CoverRow]:
    """正在用的封面偏小、没被用户锁定、不在暂停处理中的影片."""
    rows = [row for row in await repo.cover_rows() if not is_duga(row.url)]
    small = await asyncio.to_thread(lambda: [row for row in rows if _is_small(row, resources)])
    held = await repo.held_metadata_ids(row.metadata_id for row in small)
    return [row for row in small if row.metadata_id not in held]


def _is_small(row: CoverRow, resources: ResourceStore) -> bool:
    size = unscaled_size(row.resource, resources.full_path(row.resource))
    return size is not None and size[0] <= SMALL_WIDTH


def new_covers(
    films: Iterable[CoverRow], works: Iterable[AvbaseWork], offered: Mapping[int, Collection[str] | None]
) -> list[tuple[CoverRow, tuple[str, ...]]]:
    """``films`` 里找到了 DUGA 封面、还没为这些封面排过任务 (``CompilationStore.cover_offers``) 的, 与各自的封面."""
    covers = _by_key(works)
    found = ((film, covers.get(number_key(film.number), ())) for film in films)
    return [
        (film, urls)
        for film, urls in found
        if (done := offered.get(film.metadata_id, ())) is not None and not set(urls) <= set(done)
    ]


def _by_key(works: Iterable[AvbaseWork]) -> dict[str, tuple[str, ...]]:
    """同番号的几条作品 (别家撞了番号的) 都算: 不是同一张图的比对时会被拒."""
    found: dict[str, tuple[str, ...]] = {}
    for work in works:
        if work.covers:
            found[work.key] = tuple(dict.fromkeys((*found.get(work.key, ()), *work.covers)))
    return found


async def stored_covers(data_dir: Path, number: str) -> list[str]:
    """补查时存下的这个番号的 DUGA 封面, 只读, 没有库时为空."""
    path = data_dir / COMPILATION_DB_NAME
    key = number_key(number)
    if not key:
        return []
    try:
        return await asyncio.to_thread(_read, path, key)
    except sqlite3.Error, ValueError:
        logger.warning("stored duga covers not readable", number=number, exc_info=True)
        return []


async def defer_offer(data_dir: Path, metadata_id: int) -> None:
    """这次没能下到 DUGA 封面 (一时的网络问题): 隔 ``store.OFFER_RETRY`` 之后再排一次."""
    path = data_dir / COMPILATION_DB_NAME
    try:
        await asyncio.to_thread(_defer, path, metadata_id)
    except sqlite3.Error:
        logger.warning("duga cover offer not deferred", metadata_id=metadata_id, exc_info=True)


def _defer(path: Path, metadata_id: int) -> None:
    if not path.exists():
        return
    with closing(sqlite3.connect(path, timeout=10)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='cover_offers'").fetchone() is not None:
            db.execute(
                "INSERT OR REPLACE INTO cover_offers (metadata_id, covers, offered_at) VALUES (?, '[]', ?)",
                (metadata_id, now_iso()),
            )
            db.commit()


def _read(path: Path, key: str) -> list[str]:
    if not path.exists():
        return []
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=10)) as db:
        if db.execute("SELECT 1 FROM pragma_table_info('avbase_works') WHERE name='covers'").fetchone() is None:
            return []
        rows: Sequence[tuple[str]] = db.execute(
            "SELECT covers FROM avbase_works WHERE key=? AND covers IS NOT NULL ORDER BY key, prefix", (key,)
        ).fetchall()
    return list(dict.fromkeys(url for (text,) in rows for url in json.loads(text)))
