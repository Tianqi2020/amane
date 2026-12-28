"""(fork) 认再版用的作品索引 (``aggregate/reissue_works.py``): 来源库里存着的全部 avbase 演员页原文, 加库里影片的发行日期与片名.

一个来源库在进程里只解析一遍, 之后只补读新快照的页; 不发请求. 没有来源库 (或没存原文) 时只有库里影片.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import date

from ..aggregate.reissue_works import WorkIndex
from ..crawlers.actor.avbase_credits import WorkRecord
from ..crawlers.actor.sites.avbase import records_from_page
from ..db.repository import Repository
from ..enums import SiteName
from ..sources import runtime as sources_runtime
from ..sources.store import SourcesStore

__all__ = ["work_index"]


@dataclass
class _Cache:
    index: WorkIndex = field(default_factory=WorkIndex)
    last_snapshot: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    works: object = None
    """上次并进索引的库里影片列表 (同一个对象就不再并)."""


_CACHES: dict[str, _Cache] = {}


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
    return cache.index


async def _read_pages(cache: _Cache, store: SourcesStore) -> None:
    pages = store.pages
    rows = await store.pages_after(subject_kind="actor", site_key=SiteName.AVBASE.value, after=cache.last_snapshot)
    if pages is None or not rows:
        return
    read: set[str] = set()
    for snapshot_id, subject, sha in rows:
        cache.last_snapshot = max(cache.last_snapshot, snapshot_id)
        if subject in read or (body := await pages.get(sha)) is None:
            continue
        read.add(subject)
        cache.index.add(await asyncio.to_thread(records_from_page, body.decode("utf-8", errors="replace")))


def _day(release: str | None) -> date | None:
    try:
        return date.fromisoformat((release or "")[:10])
    except ValueError:
        return None
