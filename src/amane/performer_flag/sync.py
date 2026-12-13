"""名单来源同步: av-somurie (WordPress 公开接口, 全量 / 按修改时间增量) 与 NHpedia (首页索引 + 分批演员页).

遇到 403 / 429 / 挑战 / 请求错误 (``SyncStopped``) 立即停止整个同步, 已写入的保留, 原因记 warning 交给调用方.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import structlog

from . import av_somurie, nhpedia
from .fetch import Fetcher, PageMissing, SyncStopped
from .kinds import ListSource
from .store import ListStore

logger = structlog.get_logger()

_MODIFIED_KEY = "modified_after"


@dataclass
class SyncReport:
    av_somurie_posts: int = 0
    av_somurie_actors: int = 0
    av_somurie_works: int = 0
    nhpedia_listed: int = 0
    nhpedia_fetched: int = 0
    nhpedia_pending: int = 0
    nhpedia_missing: int = 0
    requests: int = 0
    stopped: str | None = None
    """被来源挡住时的原因 (含网址与状态码); 没被挡住为 ``None``."""
    warnings: list[str] = field(default_factory=list)


Progress = Callable[[int, int, str], Awaitable[None]]


async def sync_av_somurie(fetcher: Fetcher, store: ListStore, report: SyncReport) -> None:
    run = await store.start_run(ListSource.AV_SOMURIE, "sync", None)
    status = "done"
    try:
        cats = av_somurie.parse_categories(await av_somurie.fetch_all_categories(fetcher))
        await store.upsert_actors(cats.actors)
        report.av_somurie_actors = len(cats.actors)
        after = await store.get_state(ListSource.AV_SOMURIE, _MODIFIED_KEY)

        async def keep(_page: int, works: list) -> None:
            await store.replace_works(ListSource.AV_SOMURIE, works, scope_refs={w.ref for w in works})
            report.av_somurie_works += len(works)

        result = await av_somurie.sync_posts(fetcher, cats, modified_after=after, on_page=keep)
        report.av_somurie_posts = result.posts
        if result.complete and result.newest_modified:
            await store.set_state(ListSource.AV_SOMURIE, _MODIFIED_KEY, result.newest_modified)
    except SyncStopped as exc:
        status = "partial"
        report.stopped = str(exc)
        raise
    finally:
        await store.finish_run(
            run, status, fetcher.requests, {"posts": report.av_somurie_posts, "works": report.av_somurie_works}
        )


async def sync_nhpedia(
    fetcher: Fetcher, store: ListStore, report: SyncReport, *, pages_per_run: int, refresh_days: int, progress: Progress
) -> None:
    run = await store.start_run(ListSource.NHPEDIA, "sync", None)
    status = "done"
    try:
        listed = await nhpedia.fetch_index(fetcher)
        report.nhpedia_listed = await store.list_pages(ListSource.NHPEDIA, [(e.page, e.display) for e in listed])
        stale = (datetime.now(UTC) - timedelta(days=refresh_days)).isoformat(timespec="seconds")
        pages = await store.pages_to_fetch(ListSource.NHPEDIA, pages_per_run, stale_before=stale)
        for index, page in enumerate(pages, start=1):
            await progress(index, len(pages), "nhpedia")
            try:
                parsed = await nhpedia.fetch_actor(fetcher, page)
            except PageMissing:
                report.nhpedia_missing += 1
                await store.mark_page(ListSource.NHPEDIA, page, "missing")
                continue
            if parsed.actor is None:
                await store.mark_page(ListSource.NHPEDIA, page, "non_actor")
                continue
            await store.upsert_actors([parsed.actor])
            await store.replace_works(ListSource.NHPEDIA, parsed.works, scope_actors=[parsed.actor.key])
            await store.mark_page(ListSource.NHPEDIA, page, "actor")
            report.nhpedia_fetched += 1
        report.nhpedia_pending = len(await store.pages_to_fetch(ListSource.NHPEDIA, 100000, stale_before=stale))
    except SyncStopped as exc:
        status = "partial"
        report.stopped = str(exc)
        raise
    finally:
        await store.finish_run(
            run, status, fetcher.requests, {"fetched": report.nhpedia_fetched, "listed": report.nhpedia_listed}
        )
