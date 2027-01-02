"""名单来源同步: av-somurie (WordPress 公开接口, 全量 / 按修改时间增量) 与 NHpedia (首页索引 + 分批演员页).

遇到 403 / 429 / 挑战 / 请求错误 (``SyncStopped``) 立即停止整个同步, 已写入的保留, 原因记 warning 交给调用方.
av-somurie 的分类表没拿全时那一个来源整个不做 (记失败); 全量对账拿到的出处比已登记的少得多时不标移除 (记部分完成).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import structlog

from .. import task_issues
from . import av_somurie, nhpedia
from .fetch import Fetcher, PageMissing, SyncStopped
from .kinds import ListSource
from .store import ListStore

logger = structlog.get_logger()

_MODIFIED_KEY = "modified_after"
_RUNS_KEY = "runs_since_full"
FULL_RECONCILE_EVERY = 8
"""av-somurie 增量同步拿不到「文章被删」: 每隔这么多次同步做一次全量对账 (忽略 ``modified_after``, 没再出现的出处标移除)."""
_MIN_LISTED_RATIO = 0.5
"""NHpedia 首页索引条数低于已登记页数的这个比例时当作取页异常, 不据此把页面标成消失."""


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
    """提前结束时的「来源: 原因」; 没被挡住为 ``None``."""
    stopped_url: str | None = None
    """停下时请求的网址."""
    warnings: list[str] = field(default_factory=list)


Progress = Callable[[int, int, str], Awaitable[None]]


def _report_av_somurie_problem(report: SyncReport, reason: str, url: str) -> None:
    report.stopped, report.stopped_url = f"av-somurie: {reason}", url
    logger.warning("av-somurie sync incomplete", url=url, reason=reason)
    task_issues.warn("同步演员名单", "av-somurie", reason)


async def _fetch_categories(fetcher: Fetcher, store: ListStore, min_kept_ratio: float) -> av_somurie.SomCategories:
    rows = await av_somurie.fetch_all_categories(fetcher)
    cats = await asyncio.to_thread(av_somurie.parse_categories, rows)  # (fork, Q248)
    known, _ = await store.counts(ListSource.AV_SOMURIE)
    if not cats.actors or len(cats.actors) < known * min_kept_ratio:
        reason = f"分类接口只给出 {len(cats.actors)} 个演员 (库里已有 {known} 个)"
        raise av_somurie.CategoriesUnavailable(av_somurie.categories_url(1), reason)
    return cats


async def sync_av_somurie(fetcher: Fetcher, store: ListStore, report: SyncReport, *, min_kept_ratio: float) -> None:
    """``min_kept_ratio``: 设置 ``performer_flag.av_somurie_min_kept_ratio``, 这次拿到的少于库里现有的这个比例时不标移除."""
    run = await store.start_run(ListSource.AV_SOMURIE, "sync", None)
    status = "done"
    try:
        cats = await _fetch_categories(fetcher, store, min_kept_ratio)
        await store.upsert_actors(cats.actors)
        report.av_somurie_actors = len(cats.actors)
        await store.retire_missing_actors(ListSource.AV_SOMURIE, [a.key for a in cats.actors])
        after = await store.get_state(ListSource.AV_SOMURIE, _MODIFIED_KEY)
        runs = int(await store.get_state(ListSource.AV_SOMURIE, _RUNS_KEY) or 0) + 1
        reconcile = after is None or runs >= FULL_RECONCILE_EVERY
        seen_refs: set[str] = set()
        known_refs = await store.work_refs(ListSource.AV_SOMURIE)  # 翻文章之前已登记的出处

        async def keep(_page: int, works: list) -> None:
            await store.replace_works(ListSource.AV_SOMURIE, works, scope_refs={w.ref for w in works})
            seen_refs.update(w.ref for w in works)
            report.av_somurie_works += len(works)

        result = await av_somurie.sync_posts(fetcher, cats, modified_after=None if reconcile else after, on_page=keep)
        report.av_somurie_posts = result.posts
        if result.complete and result.newest_modified:
            await store.set_state(ListSource.AV_SOMURIE, _MODIFIED_KEY, result.newest_modified)
        if result.complete and reconcile:
            kept = len(known_refs & seen_refs)
            if known_refs and (not kept or kept < len(known_refs) * min_kept_ratio):
                # 不清零计数: 下次同步还做全量对账
                status = "partial"
                reason = f"全量对账只见到 {kept} / {len(known_refs)} 个已登记的出处, 没有标移除"
                _report_av_somurie_problem(report, reason, av_somurie.BASE)
            else:
                await store.retire_missing_works(ListSource.AV_SOMURIE, seen_refs)
                runs = 0
        await store.set_state(ListSource.AV_SOMURIE, _RUNS_KEY, str(runs))
    except av_somurie.CategoriesUnavailable as exc:
        # 不往下翻文章、不动游标; 别的来源照常同步
        status = "failed"
        _report_av_somurie_problem(report, str(exc), exc.url)
    except SyncStopped as exc:
        # 一条都没拿到算失败, 不更新上次成功时间
        status = "partial" if report.av_somurie_actors or report.av_somurie_works else "failed"
        report.stopped, report.stopped_url = f"av-somurie: {exc.describe()}", exc.url
        raise
    except BaseException:
        # 其它异常 (解析 / 写库出错、任务被取消) 不能记成成功: last_success_at 据此判断「上次成功」.
        status = "failed"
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
        known = sum((await store.page_counts(ListSource.NHPEDIA)).values())
        report.nhpedia_listed = await store.list_pages(ListSource.NHPEDIA, [(e.page, e.display) for e in listed])
        if listed and len(listed) >= known * _MIN_LISTED_RATIO:
            await store.retire_unlisted_pages(ListSource.NHPEDIA, [e.page for e in listed])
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
            target = parsed.actor.key if parsed.actor.key != page else None
            await store.mark_page(ListSource.NHPEDIA, page, "actor", target=target)
            report.nhpedia_fetched += 1
        report.nhpedia_pending = len(await store.pages_to_fetch(ListSource.NHPEDIA, 100000, stale_before=stale))
    except SyncStopped as exc:
        got = report.nhpedia_listed or report.nhpedia_fetched or report.nhpedia_missing
        status = "partial" if got else "failed"
        report.stopped, report.stopped_url = f"NHpedia: {exc.describe()}", exc.url
        raise
    except BaseException:
        # 其它异常 (解析 / 写库出错、任务被取消) 不能记成成功: last_success_at 据此判断「上次成功」.
        status = "failed"
        raise
    finally:
        await store.finish_run(
            run, status, fetcher.requests, {"fetched": report.nhpedia_fetched, "listed": report.nhpedia_listed}
        )
