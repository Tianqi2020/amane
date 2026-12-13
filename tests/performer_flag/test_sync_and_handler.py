"""同步流程 (假取页器) 与任务处理器: 增量游标、分批、遇 403 即停、关闭开关不请求、后继、定时到期."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from amane.config import HotSettings
from amane.db.models import TaskType
from amane.db.repository import Repository
from amane.handlers.performer_flag_sync import (
    PerformerFlagSyncHandler,
    PerformerFlagSyncPayload,
    performer_flag_followups,
)
from amane.performer_flag import av_somurie, nhpedia
from amane.performer_flag.auto import PerformerFlagAutoSync, is_due
from amane.performer_flag.fetch import PageMissing, SyncStopped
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
    await sync_av_somurie(fetcher, store, report)  # type: ignore[arg-type]
    assert report.av_somurie_actors > 50
    assert report.av_somurie_posts == 4
    cursor = await store.get_state(ListSource.AV_SOMURIE, "modified_after")
    assert cursor is not None and cursor.startswith("2026-12")
    # 第二次带游标取增量
    again = FakeFetcher(som_routes())
    await sync_av_somurie(again, store, SyncReport())  # type: ignore[arg-type]
    assert any(f"modified_after={cursor}" in url for url in again.urls)


async def test_sync_stops_at_403_and_keeps_what_was_written(store: ListStore) -> None:
    fetcher = FakeFetcher(som_routes(), blocked_after=1)
    report = SyncReport()
    with pytest.raises(SyncStopped):
        await sync_av_somurie(fetcher, store, report)  # type: ignore[arg-type]
    assert report.stopped is not None and "403" in report.stopped
    assert fetcher.requests == 2  # 第 2 个请求被挡后不再继续, 不重试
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
    assert not outcome.success
    assert not (tmp_path / "performer-lists.db").exists()


async def test_handler_recompute_only_never_requests_sources(repo: Repository, tmp_path: Path) -> None:
    await repo.upsert_metadata("DMM-001", raw={"dmm": {"actors": [], "tags": ["ニューハーフ"]}})
    handler = PerformerFlagSyncHandler(repo, HotSettings(), object(), data_dir=tmp_path)  # type: ignore[arg-type]
    outcome = await handler.handle(PerformerFlagSyncPayload(recompute_only=True))
    assert outcome.success and outcome.result is not None
    assert outcome.result.requests == 0 and outcome.result.films == {"confirmed": 1}


async def test_followups_follow_the_setting() -> None:
    hot = HotSettings()
    follow = performer_flag_followups(hot, metadata_id=5)
    assert [f.task_type for f in follow] == [TaskType.PERFORMER_FLAG_SYNC]
    assert follow[0].payload["metadata_ids"] == [5] and follow[0].payload["recompute_only"] is True
    assert performer_flag_followups(hot, actor_id=7)[0].payload["actor_ids"] == [7]
    assert performer_flag_followups(hot) == []
    hot.performer_flag.enabled = False
    assert performer_flag_followups(hot, metadata_id=5) == []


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

    async def fake_som(fetcher: Any, store: ListStore, report: SyncReport) -> None:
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
