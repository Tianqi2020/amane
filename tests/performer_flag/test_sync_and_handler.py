"""同步流程 (假取页器) 与任务处理器: 增量游标、分批、遇 403 即停、关闭开关不请求、后继、定时到期."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio

from amane import task_issues
from amane.config import HotSettings
from amane.db.models import TaskType
from amane.db.repository import Repository
from amane.handlers.models import ScrapePayload
from amane.handlers.performer_flag_sync import (
    PerformerFlagRecomputeHandler,
    PerformerFlagRecomputePayload,
    PerformerFlagSyncHandler,
    PerformerFlagSyncPayload,
    queue_performer_flag_recompute,
)
from amane.net.errors import FailureKind, RequestError, RequestFailure
from amane.performer_flag import av_somurie, nhpedia
from amane.performer_flag.auto import PerformerFlagAutoSync, is_due
from amane.performer_flag.fetch import HostFetcher, PageMissing, SyncStopped
from amane.performer_flag.kinds import ListSource
from amane.performer_flag.store import ListStore
from amane.performer_flag.sync import SyncReport, sync_av_somurie, sync_nhpedia
from tests.performer_flag.conftest import load_json, load_text

pytestmark = pytest.mark.asyncio(loop_scope="function")


class FakeFetcher:
    """按网址回放真实夹具; 记录请求."""

    def __init__(self, routes: dict[str, Any], *, blocked_after: int | None = None) -> None:
        self.routes = routes
        self.requests = 0
        self.urls: list[str] = []
        self._blocked_after = blocked_after

    def _get(self, url: str) -> Any:
        self.requests += 1
        self.urls.append(url)
        if self._blocked_after is not None and self.requests > self._blocked_after:
            raise SyncStopped(url, "http_error", 403)
        if "&page=" in url and "&page=1&" not in url:
            return []  # 夹具只有第一页, 之后各页为空 (WordPress 越界时的应答)
        for prefix, value in self.routes.items():
            if url.startswith(prefix):
                if isinstance(value, Exception):
                    raise value
                return value
        raise PageMissing(url)

    async def json(self, url: str) -> Any:
        return self._get(url)

    async def text(self, url: str, *, encoding: str) -> str:
        return self._get(url)


@pytest_asyncio.fixture
async def store(tmp_path: Path):
    s = ListStore(tmp_path / "performer-lists.db")
    yield s
    await s.close()


def som_routes() -> dict[str, Any]:
    cats = load_json("som_categories_p1.json.gz")
    posts = load_json("som_posts_content.json.gz")
    return {
        f"{av_somurie.BASE}/wp-json/wp/v2/categories?": cats,
        f"{av_somurie.BASE}/wp-json/wp/v2/posts?": posts,
    }


async def test_av_somurie_sync_writes_actors_and_remembers_cursor(store: ListStore) -> None:
    fetcher = FakeFetcher(som_routes())
    report = SyncReport()
    # 分类第一页不满 100 条会结束; 夹具里的页是满页或不满页都应能收尾 (第二次取到 404 视为结束)
    await sync_av_somurie(fetcher, store, report, min_kept_ratio=0.5)  # type: ignore[arg-type]
    assert report.av_somurie_actors > 50
    assert report.av_somurie_posts == 4
    cursor = await store.get_state(ListSource.AV_SOMURIE, "modified_after")
    assert cursor is not None and cursor.startswith("2026-12")
    # 第二次带游标取增量
    again = FakeFetcher(som_routes())
    await sync_av_somurie(again, store, SyncReport(), min_kept_ratio=0.5)  # type: ignore[arg-type]
    assert any(f"modified_after={cursor}" in url for url in again.urls)


async def test_sync_stops_at_403_and_keeps_what_was_written(store: ListStore) -> None:
    fetcher = FakeFetcher(som_routes(), blocked_after=2)  # 分类取完, 文章页被挡
    report = SyncReport()
    with pytest.raises(SyncStopped):
        await sync_av_somurie(fetcher, store, report, min_kept_ratio=0.5)  # type: ignore[arg-type]
    assert report.stopped is not None and "403" in report.stopped
    assert fetcher.requests == 3  # 第 3 个请求被挡后不再继续, 不重试
    assert (await store.counts(ListSource.AV_SOMURIE))[0] > 0
    run = (await store.last_runs(ListSource.AV_SOMURIE, 1))[0]
    assert run.status == "partial"


async def test_nhpedia_sync_fetches_in_batches_and_marks_pages(store: ListStore) -> None:
    index = load_text("nhpedia_top.html.gz", "euc_jis_2004")
    page = load_text("nhpedia_nanami.html.gz", "euc_jis_2004")
    entries = nhpedia.parse_index(index)
    first = entries[0].page
    fetcher = FakeFetcher({nhpedia.INDEX_URL: index, nhpedia.page_url(first): page})
    fetcher.routes = {nhpedia.INDEX_URL: index, nhpedia.page_url(first): page}
    seen: list[str] = []

    async def progress(done: int, total: int, label: str) -> None:
        seen.append(label)

    report = SyncReport()
    await sync_nhpedia(fetcher, store, report, pages_per_run=1, refresh_days=30, progress=progress)  # type: ignore[arg-type]
    assert report.nhpedia_listed == len(entries)
    assert report.nhpedia_fetched <= 1
    assert report.nhpedia_pending >= len(entries) - 1
    assert seen == ["nhpedia"]
    counts = await store.page_counts(ListSource.NHPEDIA)
    assert sum(counts.values()) == len(entries)


async def test_handler_disabled_does_nothing(repo: Repository, tmp_path: Path) -> None:
    hot = HotSettings()
    hot.performer_flag.enabled = False
    handler = PerformerFlagSyncHandler(repo, hot, object(), data_dir=tmp_path)  # type: ignore[arg-type]
    outcome = await handler.handle(PerformerFlagSyncPayload())
    assert outcome.success and outcome.result is not None and outcome.result.skipped  # 已跳过, 不算失败
    assert outcome.result.stopped is None
    assert not (tmp_path / "performer-lists.db").exists()
    recompute = PerformerFlagRecomputeHandler(repo, hot, data_dir=tmp_path)
    skipped = await recompute.handle(PerformerFlagRecomputePayload())
    assert skipped.success and skipped.result is not None and skipped.result.skipped
    assert not (tmp_path / "performer-lists.db").exists()


async def test_handler_recompute_only_never_requests_sources_and_queues_a_recompute(
    repo: Repository, tmp_path: Path
) -> None:
    handler = PerformerFlagSyncHandler(repo, HotSettings(), object(), data_dir=tmp_path)  # type: ignore[arg-type]
    outcome = await handler.handle(PerformerFlagSyncPayload(recompute_only=True))
    assert outcome.success and outcome.result is not None
    assert outcome.result.requests == 0 and outcome.result.recompute_queued
    # 同步任务不在本任务里算标记, 另排一条 (loose 组); 已有排队中的不重复排
    await handler.handle(PerformerFlagSyncPayload(recompute_only=True))
    tasks = await repo.list_tasks(task_types=[TaskType.PERFORMER_FLAG_RECOMPUTE], limit=10)
    assert len(tasks) == 1 and tasks[0].payload == {}


class _Cfg:
    def __init__(self, hot: HotSettings) -> None:
        self.hot = hot


async def test_scrape_and_alias_changes_only_mark_pending_recompute_is_queued_by_auto_loop(
    repo: Repository, tmp_path: Path
) -> None:
    hot = HotSettings()
    repo.set_performer_flag_pending(tmp_path / "pending")
    for metadata_id in (5, 6, 7):
        await queue_performer_flag_recompute(repo, hot, metadata_id=metadata_id)
    await queue_performer_flag_recompute(repo, hot, actor_id=9)
    assert repo.performer_flags_pending()
    assert await repo.list_tasks(task_types=[TaskType.PERFORMER_FLAG_RECOMPUTE], limit=50) == []  # 只记标记
    # 关闭功能不记; 缺 id 不记
    repo.clear_performer_flags_pending()
    hot.performer_flag.enabled = False
    await queue_performer_flag_recompute(repo, hot, metadata_id=8)
    await queue_performer_flag_recompute(repo, HotSettings())
    assert not repo.performer_flags_pending()
    # 自动循环: 有标记才排; 同步是另一个类型, 不被排队中的重算挡住
    auto = PerformerFlagAutoSync(repo, _Cfg(HotSettings()), tmp_path)  # type: ignore[arg-type]
    assert not await auto.tick_recompute(now=0.0)
    repo.mark_performer_flags_pending()
    assert await auto.tick_recompute(now=0.0)
    assert repo.performer_flags_pending()  # 排队时不清: 任务开跑 (拿到锁) 才认领
    tasks = await repo.list_tasks(task_types=[TaskType.PERFORMER_FLAG_RECOMPUTE], limit=50)
    assert len(tasks) == 1 and tasks[0].payload == {}
    assert await repo.create_task_if_none_active(TaskType.PERFORMER_FLAG_SYNC, PerformerFlagSyncPayload()) is not None


async def test_recompute_min_interval_merges_pending_marks(repo: Repository, tmp_path: Path) -> None:
    hot = HotSettings()
    hot.performer_flag.recompute_min_interval_minutes = 10
    repo.set_performer_flag_pending(tmp_path / "pending")
    auto = PerformerFlagAutoSync(repo, _Cfg(hot), tmp_path)  # type: ignore[arg-type]
    repo.mark_performer_flags_pending()
    assert await auto.tick_recompute(now=1000.0)
    assert len(await repo.list_tasks(task_types=[TaskType.PERFORMER_FLAG_RECOMPUTE], limit=10)) == 1
    repo.mark_performer_flags_pending()
    assert not await auto.tick_recompute(now=1000.0 + 599)  # 不到最短间隔: 标记留着, 不排
    assert repo.performer_flags_pending()
    tasks = await repo.list_tasks(task_types=[TaskType.PERFORMER_FLAG_RECOMPUTE], limit=10)
    assert len(tasks) == 1
    assert not await auto.tick_recompute(now=1000.0 + 601)  # 到点: 已有排队中的任务就不另建, 标记留给它开跑时认领
    assert repo.performer_flags_pending()
    assert len(await repo.list_tasks(task_types=[TaskType.PERFORMER_FLAG_RECOMPUTE], limit=10)) == 1
    # 功能关闭: 不排, 标记也不动
    hot.performer_flag.enabled = False
    repo.mark_performer_flags_pending()
    assert not await auto.tick_recompute(now=99999.0)
    assert repo.performer_flags_pending()


async def test_recompute_stops_waiting_for_scrapes_after_the_limit(repo: Repository, tmp_path: Path) -> None:
    """Q589: 刮削一直排着 (队列暂停等) 时, 重算最多等 ``recompute_max_wait_hours``."""
    hot = HotSettings()
    hot.performer_flag.recompute_max_wait_hours = 2
    repo.set_performer_flag_pending(tmp_path / "pending")
    auto = PerformerFlagAutoSync(repo, _Cfg(hot), tmp_path)  # type: ignore[arg-type]
    await repo.create_task(TaskType.SCRAPE, ScrapePayload(number="ABC-001"))
    repo.mark_performer_flags_pending()
    assert not await auto.tick_recompute(now=1000.0)
    assert not await auto.tick_recompute(now=1000.0 + 2 * 3600 - 1)
    assert await auto.tick_recompute(now=1000.0 + 2 * 3600)


async def test_alias_change_marks_pending_when_enabled(repo: Repository, tmp_path: Path) -> None:
    await repo.upsert_metadata("ABC-001", actors=["某演员"])
    actor = (await repo.get_actors_by_names(["某演员"]))[0]
    assert actor.id is not None
    repo.set_performer_flag_pending(tmp_path / "pending")
    await repo.update_actor(actor.id, aliases=["別名A"])  # 没挂开关: 不记
    assert not repo.performer_flags_pending()
    repo.set_performer_flag_gate(lambda: True)
    await repo.update_actor(actor.id, aliases=["別名B"])
    assert repo.performer_flags_pending()
    assert await repo.list_tasks(task_types=[TaskType.PERFORMER_FLAG_RECOMPUTE], limit=10) == []


async def test_recompute_handler_runs_full(repo: Repository, tmp_path: Path) -> None:
    await repo.upsert_metadata("DMM-001", raw={"dmm": {"actors": [], "tags": ["ニューハーフ"]}})
    repo.set_performer_flag_pending(tmp_path / "pending")
    repo.mark_performer_flags_pending()
    handler = PerformerFlagRecomputeHandler(repo, HotSettings(), data_dir=tmp_path)
    outcome = await handler.handle(PerformerFlagRecomputePayload())
    assert outcome.success and outcome.result is not None
    assert outcome.result.films == {"confirmed": 1} and outcome.result.skipped is None
    assert not repo.performer_flags_pending()  # 开跑时认领了标记


@pytest.mark.parametrize("error", [RuntimeError("boom"), asyncio.CancelledError()])
async def test_recompute_handler_restores_pending_mark_on_failure_or_cancel(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    repo.set_performer_flag_pending(tmp_path / "pending")
    repo.mark_performer_flags_pending()

    async def broken_actors() -> list[Any]:
        assert not repo.performer_flags_pending()  # 拿到锁、读数据前已认领
        raise error

    monkeypatch.setattr(repo, "performer_flag_actors", broken_actors)
    handler = PerformerFlagRecomputeHandler(repo, HotSettings(), data_dir=tmp_path)
    with pytest.raises(type(error)):
        await handler.handle(PerformerFlagRecomputePayload())
    assert repo.performer_flags_pending()  # 写回, 下一轮再排


async def test_skipped_recompute_keeps_pending_mark(repo: Repository, tmp_path: Path) -> None:
    repo.set_performer_flag_pending(tmp_path / "pending")
    repo.mark_performer_flags_pending()
    hot = HotSettings()
    hot.performer_flag.enabled = False
    outcome = await PerformerFlagRecomputeHandler(repo, hot, data_dir=tmp_path).handle(PerformerFlagRecomputePayload())
    assert outcome.success and outcome.result is not None and outcome.result.skipped
    assert repo.performer_flags_pending()


async def test_enabling_the_feature_marks_pending_once(repo: Repository, tmp_path: Path) -> None:
    hot = HotSettings()
    hot.performer_flag.enabled = False
    repo.set_performer_flag_pending(tmp_path / "pending")
    auto = PerformerFlagAutoSync(repo, _Cfg(hot), tmp_path)  # type: ignore[arg-type]
    assert not await auto.tick_recompute(now=0.0)
    assert not repo.performer_flags_pending()
    hot.performer_flag.enabled = True
    assert await auto.tick_recompute(now=0.0)  # 关 -> 开: 记一次标记并排重算
    repo.clear_performer_flags_pending()
    assert not await auto.tick_recompute(now=99999.0)  # 一直开着: 不再自己记
    assert not repo.performer_flags_pending()


async def test_pending_mark_write_failure_does_not_roll_back_alias_change(repo: Repository, tmp_path: Path) -> None:
    await repo.upsert_metadata("ABC-001", actors=["某演员"])
    actor = (await repo.get_actors_by_names(["某演员"]))[0]
    assert actor.id is not None
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    repo.set_performer_flag_pending(blocker / "sub" / "pending")  # 父目录是个文件: mkdir 抛 OSError
    repo.set_performer_flag_gate(lambda: True)
    await repo.update_actor(actor.id, aliases=["別名C"])
    assert not repo.performer_flags_pending()
    assert "別名C" in await repo.get_actor_aliases(actor.id)  # 别名照样提交


async def test_removed_actors_and_pages_leave_the_judgement_but_keep_history(store: ListStore) -> None:
    from amane.performer_flag.kinds import SourceActor

    old = SourceActor(ListSource.NHPEDIA, "p", "旧名", ("旧名", "別名"), "https://x/p")
    new = SourceActor(ListSource.NHPEDIA, "p", "新名", ("新名",), "https://x/p")
    await store.upsert_actors([old])
    await store.upsert_actors([new])
    assert [a.name for a in await store.load_actors()] == ["新名"]
    history = await store.actor_history(ListSource.NHPEDIA, "p")
    assert len(history) == 1 and history[0]["names"] == ["旧名", "別名"]  # 名字变化追加记录, 不覆盖
    await store.list_pages(ListSource.NHPEDIA, [("p", "p"), ("q", "q")])
    assert await store.retire_unlisted_pages(ListSource.NHPEDIA, ["q"]) == 1
    assert await store.load_actors() == []  # 来源不再列出, 判定不再用
    assert await store.pages_to_fetch(ListSource.NHPEDIA, 10, stale_before="9999") == ["q"]
    await store.list_pages(ListSource.NHPEDIA, [("p", "p")])  # 又出现了: 重新排队
    assert "p" in await store.pages_to_fetch(ListSource.NHPEDIA, 10, stale_before="9999")
    await store.upsert_actors([new])
    assert [a.name for a in await store.load_actors()] == ["新名"]


async def test_av_somurie_sync_retires_missing_posts_on_full_reconcile(store: ListStore) -> None:
    from amane.performer_flag.kinds import SourceWork

    await sync_av_somurie(FakeFetcher(work_routes()), store, SyncReport(), min_kept_ratio=0.5)  # type: ignore[arg-type]
    await store.replace_works(
        ListSource.AV_SOMURIE, [SourceWork(ListSource.AV_SOMURIE, "1", "9999999", "gone:1", "g", "u")]
    )
    _, before = await store.counts(ListSource.AV_SOMURIE)
    await store.set_state(ListSource.AV_SOMURIE, "runs_since_full", "7")  # 下一次到全量对账
    await sync_av_somurie(FakeFetcher(work_routes()), store, SyncReport(), min_kept_ratio=0.5)  # type: ignore[arg-type]
    _, after = await store.counts(ListSource.AV_SOMURIE)
    assert after == before - 1  # 被删的那篇 (本次全量没再出现) 标了移除
    assert await store.get_state(ListSource.AV_SOMURIE, "runs_since_full") == "0"


CATEGORIES_URL = f"{av_somurie.BASE}/wp-json/wp/v2/categories?"
POSTS_URL = f"{av_somurie.BASE}/wp-json/wp/v2/posts?"


def work_routes() -> dict[str, Any]:
    """分类用真实夹具; 文章自造, 每篇挂一个演员分类, 解析得出作品."""
    cats = load_json("som_categories_p1.json.gz")
    actors = sorted(av_somurie.parse_categories(cats).actor_ids)[:4]
    posts = [
        {
            "id": 1000 + i,
            "modified": f"2026-12-0{i + 1}T00:00:00",
            "link": f"{av_somurie.BASE}/p/{i}",
            "title": {"rendered": "t"},
            "content": {"rendered": f"【ABC-00{i + 1}】"},
            "categories": [actor],
        }
        for i, actor in enumerate(actors)
    ]
    return {CATEGORIES_URL: cats, POSTS_URL: posts}


async def seeded_before_reconcile(store: ListStore) -> tuple[int, int]:
    """先成功同步一次, 再把计数推到下一次做全量对账; 返回此时的 (演员数, 作品数)."""
    await sync_av_somurie(FakeFetcher(work_routes()), store, SyncReport(), min_kept_ratio=0.5)  # type: ignore[arg-type]
    await store.set_state(ListSource.AV_SOMURIE, "runs_since_full", "7")
    before = await store.counts(ListSource.AV_SOMURIE)
    assert before[0] > 50 and before[1] == 4
    return before


@pytest.mark.parametrize(
    "answer",
    [
        PageMissing("u"),  # 第 1 页回 400 / 404
        {"code": "rest_error"},  # 回的不是列表
        [],  # 空表
        load_json("som_categories_p1.json.gz")[:10],  # 比上次少得多
    ],
    ids=["http-400-404", "not-a-list", "empty", "shrunk"],
)
async def test_av_somurie_bad_categories_retire_nothing_and_fail_the_run(store: ListStore, answer: Any) -> None:
    before = await seeded_before_reconcile(store)
    cursor = await store.get_state(ListSource.AV_SOMURIE, "modified_after")

    fetcher = FakeFetcher(work_routes() | {CATEGORIES_URL: answer})
    report = SyncReport()
    await sync_av_somurie(fetcher, store, report, min_kept_ratio=0.5)  # type: ignore[arg-type]

    assert await store.counts(ListSource.AV_SOMURIE) == before
    assert (await store.last_runs(ListSource.AV_SOMURIE, 1))[0].status == "failed"
    assert report.stopped is not None and report.stopped.startswith("av-somurie: ")
    assert report.stopped_url is not None and report.stopped_url.startswith(CATEGORIES_URL)
    assert not any(url.startswith(POSTS_URL) for url in fetcher.urls)  # 不往下翻文章, 游标不动
    assert await store.get_state(ListSource.AV_SOMURIE, "modified_after") == cursor
    assert await store.get_state(ListSource.AV_SOMURIE, "runs_since_full") == "7"


@pytest.mark.parametrize("keep", [0, 1], ids=["no-posts", "shrunk"])
async def test_av_somurie_reconcile_with_far_fewer_posts_retires_nothing(store: ListStore, keep: int) -> None:
    before = await seeded_before_reconcile(store)
    routes = work_routes()
    routes[POSTS_URL] = routes[POSTS_URL][:keep]
    report = SyncReport()
    await sync_av_somurie(FakeFetcher(routes), store, report, min_kept_ratio=0.5)  # type: ignore[arg-type]

    assert await store.counts(ListSource.AV_SOMURIE) == before
    assert (await store.last_runs(ListSource.AV_SOMURIE, 1))[0].status == "partial"
    assert report.stopped is not None
    assert await store.get_state(ListSource.AV_SOMURIE, "runs_since_full") == "8"  # 下次再对账


async def test_fetch_all_categories_treats_a_later_missing_page_as_the_end() -> None:
    class Paged:
        async def json(self, url: str) -> Any:
            if "&page=1&" in url:
                return [{"id": i} for i in range(av_somurie.PER_PAGE)]
            raise PageMissing(url)

    rows = await av_somurie.fetch_all_categories(Paged())  # type: ignore[arg-type]
    assert len(rows) == av_somurie.PER_PAGE


async def test_handler_reports_bad_categories_as_a_task_issue(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetcher = FakeFetcher(work_routes() | {CATEGORIES_URL: {"code": "rest_error"}})
    monkeypatch.setattr("amane.handlers.performer_flag_sync.HttpClient", lambda **_: object())
    monkeypatch.setattr("amane.handlers.performer_flag_sync.HostFetcher", lambda *_, **__: fetcher)
    hot = HotSettings()
    hot.performer_flag.nhpedia = False
    handler = PerformerFlagSyncHandler(repo, hot, object(), data_dir=tmp_path)  # type: ignore[arg-type]
    outcome = await task_issues.run_collecting(handler, PerformerFlagSyncPayload())

    assert outcome.success and outcome.result is not None
    assert outcome.result.stopped is not None and outcome.result.stopped.startswith("av-somurie: ")
    assert [w.subject for w in outcome.warnings] == ["av-somurie"]


@pytest.mark.parametrize(
    ("shrunk", "ratio", "retired"),
    [("categories", 0.5, False), ("categories", 0.05, True), ("posts", 0.5, False), ("posts", 0.2, True)],
)
async def test_min_kept_ratio_setting_moves_both_guards(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shrunk: str, ratio: float, retired: bool
) -> None:
    """分类缩到十分之一左右 / 全量对账只见到 4 个出处里的 1 个: 默认一半时不标移除, 调低后照常标."""
    seed = ListStore(tmp_path / "performer-lists.db")
    actors, works = await seeded_before_reconcile(seed)
    await seed.close()
    routes = work_routes()
    if shrunk == "categories":
        routes[CATEGORIES_URL] = routes[CATEGORIES_URL][:10]
    else:
        routes[POSTS_URL] = routes[POSTS_URL][:1]
    monkeypatch.setattr("amane.handlers.performer_flag_sync.HttpClient", lambda **_: object())
    monkeypatch.setattr("amane.handlers.performer_flag_sync.HostFetcher", lambda *_, **__: FakeFetcher(routes))
    hot = HotSettings()
    hot.performer_flag.nhpedia = False
    hot.performer_flag.av_somurie_min_kept_ratio = ratio
    handler = PerformerFlagSyncHandler(repo, hot, object(), data_dir=tmp_path)  # type: ignore[arg-type]
    assert (await handler.handle(PerformerFlagSyncPayload())).success

    check = ListStore(tmp_path / "performer-lists.db")
    after_actors, after_works = await check.counts(ListSource.AV_SOMURIE)
    await check.close()
    if shrunk == "categories":
        assert (after_actors < actors) is retired
    else:
        assert after_works == (1 if retired else works)


async def test_unexpected_error_records_failed_run_not_success(store: ListStore) -> None:
    class Boom(FakeFetcher):
        async def json(self, url: str) -> Any:
            raise ValueError("parse")

    with pytest.raises(ValueError, match="parse"):
        await sync_av_somurie(Boom({}), store, SyncReport(), min_kept_ratio=0.5)  # type: ignore[arg-type]
    assert (await store.last_runs(ListSource.AV_SOMURIE, 1))[0].status == "failed"
    assert await store.last_success_at(ListSource.AV_SOMURIE) is None


async def test_auto_sync_due_rules(store: ListStore) -> None:
    now = datetime.now(UTC)
    assert await is_due(store, interval_days=7, refresh_days=30, now=now)  # 从没同步过
    run = await store.start_run(ListSource.AV_SOMURIE, "sync", None)
    await store.finish_run(run, "done", 3, {})
    assert not await is_due(store, interval_days=7, refresh_days=30, now=now)
    assert await is_due(store, interval_days=7, refresh_days=30, now=now + timedelta(days=8))
    # NHpedia 还有没取过的页面: 一天后再来一批
    await store.list_pages(ListSource.NHPEDIA, [("a", "a")])
    assert not await is_due(store, interval_days=7, refresh_days=30, now=now + timedelta(hours=2))
    assert await is_due(store, interval_days=7, refresh_days=30, now=now + timedelta(days=2))


async def test_auto_tick_respects_switches_and_does_not_double_queue(repo: Repository, tmp_path: Path) -> None:
    class Config:
        def __init__(self, hot: HotSettings) -> None:
            self.hot = hot

    hot = HotSettings()
    hot.performer_flag.auto_sync = False
    assert await PerformerFlagAutoSync(repo, Config(hot), tmp_path).tick() is None  # type: ignore[arg-type]
    hot.performer_flag.auto_sync = True
    auto = PerformerFlagAutoSync(repo, Config(hot), tmp_path)  # type: ignore[arg-type]
    first = await auto.tick()
    assert first is not None
    assert await auto.tick() is None  # 已有同类任务在排队
    task = await repo.get_task(first)
    assert task is not None and task.type == TaskType.PERFORMER_FLAG_SYNC
    assert json.loads(json.dumps(task.payload)) == PerformerFlagSyncPayload().model_dump(mode="json")


async def test_handler_source_switches(repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """av_somurie / nhpedia 开关只决定请求哪个来源; 全关时一个请求也不发."""
    calls: list[str] = []

    async def fake_som(fetcher: Any, store: ListStore, report: SyncReport, **_: Any) -> None:
        calls.append("av_somurie")

    async def fake_nh(fetcher: Any, store: ListStore, report: SyncReport, **_: Any) -> None:
        calls.append("nhpedia")

    monkeypatch.setattr("amane.handlers.performer_flag_sync.sync_av_somurie", fake_som)
    monkeypatch.setattr("amane.handlers.performer_flag_sync.sync_nhpedia", fake_nh)
    monkeypatch.setattr("amane.handlers.performer_flag_sync.HttpClient", lambda **_: object())
    for som, nh, expected in ((True, False, ["av_somurie"]), (False, True, ["nhpedia"]), (False, False, [])):
        calls.clear()
        hot = HotSettings()
        hot.performer_flag.av_somurie = som
        hot.performer_flag.nhpedia = nh
        handler = PerformerFlagSyncHandler(repo, hot, object(), data_dir=tmp_path)  # type: ignore[arg-type]
        outcome = await handler.handle(PerformerFlagSyncPayload())
        assert outcome.success
        assert calls == expected


async def test_blocked_on_the_first_request_is_not_a_success_and_is_retried_next_day(store: ListStore) -> None:
    with pytest.raises(SyncStopped):
        await sync_av_somurie(FakeFetcher(som_routes(), blocked_after=0), store, SyncReport(), min_kept_ratio=0.5)  # type: ignore[arg-type]

    assert (await store.last_runs(ListSource.AV_SOMURIE, 1))[0].status == "failed"
    assert await store.last_success_at(ListSource.AV_SOMURIE) is None
    now = datetime.now(UTC)
    assert not await is_due(store, interval_days=7, refresh_days=30, now=now + timedelta(hours=2))
    assert await is_due(store, interval_days=7, refresh_days=30, now=now + timedelta(days=2))


async def test_partial_sync_is_continued_next_day(store: ListStore) -> None:
    run = await store.start_run(ListSource.AV_SOMURIE, "sync", None)
    await store.finish_run(run, "partial", 3, {})
    now = datetime.now(UTC)

    assert await store.last_success_at(ListSource.AV_SOMURIE) is not None
    assert not await is_due(store, interval_days=7, refresh_days=30, now=now + timedelta(hours=2))
    assert await is_due(store, interval_days=7, refresh_days=30, now=now + timedelta(days=2))


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (RequestFailure(kind=FailureKind.TIMEOUT, message="timeout"), "请求超时"),
        (RequestFailure(kind=FailureKind.CURL, message="curl: (7)"), "连不上站点"),
        (RequestFailure(kind=FailureKind.HTTP_STATUS, message="HTTP 403", status=403), "被站点挡住 (HTTP 403)"),
        (RequestFailure(kind=FailureKind.UNEXPECTED, message="unexpected: KeyError: 'x'"), "意外错误 KeyError"),
    ],
)
async def test_stop_reason_names_the_source_and_cause_with_the_url_apart(
    store: ListStore, failure: RequestFailure, expected: str
) -> None:
    class Broken:
        web_client = SimpleNamespace(offline_replay=True)  # 不排主机门

        async def request(self, method: str, url: str, **_: Any) -> Any:
            raise RequestError(url, failure)

    report = SyncReport()
    fetcher = HostFetcher(Broken(), "stop-reason.invalid", interval=0)  # type: ignore[arg-type]
    with pytest.raises(SyncStopped):
        await sync_av_somurie(fetcher, store, report, min_kept_ratio=0.5)
    assert report.stopped is not None and report.stopped.startswith("av-somurie: ")
    assert expected in report.stopped and "http://" not in report.stopped and "https://" not in report.stopped
    assert report.stopped_url is not None and report.stopped_url.startswith(av_somurie.BASE)


async def test_unreadable_listing_says_the_page_is_not_recognized(store: ListStore) -> None:
    class Html:
        web_client = SimpleNamespace(offline_replay=True)

        async def request(self, method: str, url: str, **_: Any) -> Any:
            class Response:
                content = b"not json"

            return Response()

    report = SyncReport()
    with pytest.raises(SyncStopped):
        await sync_av_somurie(HostFetcher(Html(), "stop-reason.invalid", interval=0), store, report, min_kept_ratio=0.5)  # type: ignore[arg-type]
    assert report.stopped is not None and "页面认不出" in report.stopped


async def test_recompute_waits_until_scrapes_finish(repo: Repository, tmp_path: Path) -> None:
    """Q589: 刮削还在排队时不排标记重算, 做完后排一次."""
    repo.set_performer_flag_pending(tmp_path / "pending")
    auto = PerformerFlagAutoSync(repo, _Cfg(HotSettings()), tmp_path)  # type: ignore[arg-type]
    repo.mark_performer_flags_pending()
    scrape = await repo.create_task(TaskType.SCRAPE, {"number": "ABC-1"})
    assert scrape.id is not None

    assert not await auto.tick_recompute(now=0.0)
    await repo.fail_task(scrape.id, "x")
    assert await auto.tick_recompute(now=0.0)
