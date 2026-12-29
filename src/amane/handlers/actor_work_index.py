"""(fork) 认再版用的作品索引 (``aggregate/reissue_works.py``): 来源库里存着的全部 avbase 演员页原文, 加库里影片的发行日期与片名;
另查总集编来源库与系列目录里作品的发行日期 (母片常只在这两处),
资料页作品表的日期只给母片夹范围.

一个来源库在进程里只解析一遍, 之后只补读新快照的页; 不发请求. 没有来源库 (或没存原文) 时只有库里影片.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date
from itertools import chain
from pathlib import Path

import structlog

from ..aggregate.reissue_works import WorkIndex
from ..compilation.store import COMPILATION_DB_NAME, read_release_dates
from ..crawlers.actor.avbase_credits import WorkRecord
from ..crawlers.actor.sites.avbase import records_from_page
from ..db.repository import Repository
from ..enums import SiteName
from ..sources import runtime as sources_runtime
from ..sources.safeopen import DatabaseUnavailable
from ..sources.store import SourcesStore

__all__ = ["work_index"]

logger = structlog.get_logger(__name__)


@dataclass
class _Cache:
    index: WorkIndex = field(default_factory=WorkIndex)
    last_snapshot: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    works: object = None
    """上次并进索引的库里影片列表 (同一个对象就不再并)."""
    compilations: float = 0
    """上次读总集编来源库时它的修改时间."""


_CACHES: dict[str, _Cache] = {}


async def work_index_problem() -> str | None:
    """作品索引读不到 avbase 作品页的原因; 读得到时 ``None``. 读不到时索引里没有收录关系, 再版过滤等于没开.

    只认来源库 / 原文库没接上或打不开: 库里一页都没有和「本来还没刮到任何 avbase 页」分不开, 不算."""
    store = sources_runtime.get_store()
    if store is None:
        return "来源库没有接上 (set_store 没设)"
    if store.pages is None:
        return "详情页原文库没有接上"
    return await store_problem(store)


async def store_problem(store: SourcesStore) -> str | None:
    """这个来源库 (与配套的原文库, 接了的话) 打不开或读不到的原因; 读得到时 ``None``."""
    try:
        await store.connection()
    except (DatabaseUnavailable, sqlite3.Error) as error:
        return f"sources.db 打不开: {error}"
    if (pages := store.pages) is None:
        return None
    # 编号取最大值: 只探查询走得通, 不取任何行
    if await store.pages_after(subject_kind="actor", site_key=SiteName.AVBASE.value, after=2**63 - 1) is None:
        return "sources.db 读不到"
    try:
        await pages.get("")
    except (DatabaseUnavailable, sqlite3.Error) as error:
        return f"raw-pages.db 打不开: {error}"
    return None


async def names_unjudgeable(**context: object) -> bool:
    """判现名 / 重叠前先问: ``True`` 时调用方保持现名、不动重叠审核 (这里记警告日志写明原因)."""
    if (reason := await work_index_problem()) is None:
        return False
    logger.warning("work index unreadable, actor name kept", reason=reason, **context)
    return True


async def work_index(repo: Repository) -> WorkIndex:
    store = sources_runtime.get_store()
    cache = _Cache() if store is None else _CACHES.setdefault(store.path, _Cache())
    async with cache.lock:
        if store is not None:
            await _read_pages(cache, store)
        works = await repo.get_library_works()
        if works is not cache.works:  # 影片没改过时仓库给回同一个列表, 不再逐行并一遍
            cache.index.add(
                WorkRecord(number, _day(release), title or "", studio or "") for number, release, title, studio in works
            )
            cache.works = works
            catalog = await repo.get_catalog_releases()
            entries = await repo.get_film_entry_releases()
            cache.index.add_dates(_parsed((n, r) for n, r, _ in catalog))
            cache.index.add_listed_dates(_parsed((n, r) for n, r, _ in entries))
            library = ((number, release, title) for number, release, title, _ in works)
            cache.index.add_titled_releases(_titled(chain(library, catalog, entries)))
        if store is not None:
            await _read_compilation_dates(cache, Path(store.path).with_name(COMPILATION_DB_NAME))
    if (days := repo.repost_gap_days()) is not None:  # 现读, 改设置立即生效
        cache.index.repost_days = days
    if (days := repo.period_gap_days()) is not None:
        cache.index.period_gap_days = days
    return cache.index


async def _read_compilation_dates(cache: _Cache, path: Path) -> None:
    try:
        changed = max(p.stat().st_mtime for p in (path, path.with_name(f"{path.name}-wal")) if p.exists())
    except ValueError:  # 还没建
        return
    if changed == cache.compilations:
        return
    try:
        rows = await asyncio.to_thread(read_release_dates, path)
    except sqlite3.Error as error:
        logger.warning("compilation release dates unreadable", error=str(error))
        return
    cache.index.add_dates(_parsed((n, r) for n, r, _, _ in rows), [n for n, _, solo, _ in rows if solo])
    cache.index.add_titled_releases(_titled((n, r, t) for n, r, _, t in rows))
    cache.compilations = changed


def _titled(rows: Iterable[tuple[str, str | None, str | None]]) -> Iterator[tuple[str, date, str]]:
    for number, release, title in rows:
        if title and (day := _day(release)) is not None:
            yield number, day, title


def _parsed(rows: Iterable[tuple[str, str]]) -> dict[str, date]:
    found: dict[str, date] = {}
    for number, release in rows:
        day = _day(release)
        if day is not None and (number not in found or day < found[number]):
            found[number] = day
    return found


async def _read_pages(cache: _Cache, store: SourcesStore) -> None:
    pages = store.pages
    if pages is None:
        return
    rows = await store.pages_after(subject_kind="actor", site_key=SiteName.AVBASE.value, after=cache.last_snapshot)
    if rows is None:
        logger.warning("work index pages unreadable, kept what was read before")
    if not rows:
        return
    read: set[str] = set()
    newest = cache.last_snapshot
    for snapshot_id, subject, sha in rows:
        newest = max(newest, snapshot_id)
        if subject in read or (body := await pages.get(sha)) is None:
            continue
        read.add(subject)
        cache.index.add(await asyncio.to_thread(records_from_page, body.decode("utf-8", errors="replace")))
    cache.last_snapshot = newest  # 整批读完才前进: 中途出错的下次重读


def _day(release: str | None) -> date | None:
    try:
        return date.fromisoformat((release or "")[:10])
    except ValueError:
        return None
