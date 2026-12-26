"""(fork) 图片最终没下到 (来源本来给了地址): 任务记「完成但有问题」并给只重做图片的办法; 网络类原因自动重试."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from amane import task_issues
from amane.config import HotSettings, NfoImportConfig, ScrapingConfig
from amane.db import TaskType
from amane.enums import DownloadableResource
from amane.handlers import ScrapeHandler, ScrapePayload, site_failures
from amane.handlers.image_missing import images_redo
from amane.handlers.models import CacheKind, ScrapePart
from amane.media import resource_store as resource_store_module
from amane.media.fetch_backoff import pending_backoff
from amane.net.errors import FailureReason
from amane.observability.models import SiteOutcomeKind, SiteOutcomeRecord
from amane.parsing import ContentType
from amane.scheduler.worker import AsyncWorker
from amane.sources import SOURCES_DB_NAME, SourcesStore
from amane.sources import runtime as sources_runtime
from tests.aggregate.test_engine import MockCrawler
from tests.handlers.test_scrape_cover import _Factory, _film
from tests.media.test_archive_still import noise_png, web_of

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore

NUMBER = "TST-123"
COVER = "https://img.example.test/cover.jpg"
POSTER = "https://img.example.test/poster.jpg"
STILLS = ["https://img.example.test/still-1.jpg", "https://img.example.test/still-2.jpg"]


class _Web:
    """``status`` 里的地址下载失败并回报状态码 (``None`` = 连不上), 其余下到一张图."""

    exit_router = None

    def __init__(self, status: dict[str, int | None]) -> None:
        self.status = status

    async def download(self, url: str, dest: Path, *, status_out: list[int] | None = None, **_kw: Any) -> bool:
        if url in self.status:
            code = self.status[url]
            if code is not None and status_out is not None:
                status_out.append(code)
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(noise_png(800, 535))
        return True

    async def head(self, url: str, **_kw: Any) -> Any:
        return None


async def _run(
    repo: Repository, store: ResourceStore, web: _Web, *, refetch: bool = False, cached: bool = False, **film: Any
) -> Any:
    hot = HotSettings(
        nfo_import=NfoImportConfig(auto_on_scrape=False),
        scraping=ScrapingConfig(
            download_resources=[
                DownloadableResource.thumb,
                DownloadableResource.poster,
                DownloadableResource.extrafanart,
            ],
            content_routes={ContentType.CENSORED: ["dmm"]},
            rescue_routes={ContentType.CENSORED: []},
            extrafanart_archive_fallback=False,
            crop_poster=False,
        ),
    )
    factory = _Factory({"dmm": MockCrawler(_film(**film))})
    handler = ScrapeHandler(
        repo=repo, factory=factory, resource_store=store, pipeline_config=hot, adjudicator=None, web_client=web_of(web)  # type: ignore[arg-type]
    )  # fmt: skip
    payload = ScrapePayload.model_validate(
        {
            "number": NUMBER,
            "content_type": ContentType.CENSORED,
            "media_file_id": None,
            "use_cache": {CacheKind.metadata} if cached else set(),
            "refetch_images": refetch,
        }
    )
    return await task_issues.run_collecting(handler, payload)


def _missing(outcome: Any) -> dict[str, dict[str, str]]:
    return {w.params["kind"]: w.params for w in outcome.warnings if w.code == "image_missing"}


@pytest.mark.parametrize(
    ("status", "cause", "auto"),
    [(500, "http", True), (429, "http", True), (None, "network", True), (404, "gone", False), (403, "http", False)],
)
@pytest.mark.asyncio
async def test_cover_missing_warns_with_site_and_cause(
    repo: Repository, resource_store: ResourceStore, status: int | None, cause: str, auto: bool
) -> None:
    outcome = await _run(repo, resource_store, _Web({COVER: status}), thumb_urls=[COVER])

    assert outcome.success
    found = _missing(outcome)
    assert set(found) == {"cover"}
    assert found["cover"]["site"] == "dmm" and found["cover"]["cause"] == cause
    warning = next(w for w in outcome.warnings if w.code == "image_missing")
    assert warning.subject == NUMBER and "dmm" in warning.reason
    plan = outcome.retry
    assert plan is not None and plan.network is auto
    assert plan.payload is not None
    again = ScrapePayload.model_validate(plan.payload)
    assert again.parts == {ScrapePart.images} and again.no_organize and again.media_file_id is None


@pytest.mark.asyncio
async def test_poster_and_stills_missing_warn(repo: Repository, resource_store: ResourceStore) -> None:
    outcome = await _run(
        repo,
        resource_store,
        _Web({POSTER: 503, STILLS[1]: 500}),
        thumb_urls=[COVER],
        poster_urls=[POSTER],
        extrafanart=STILLS,
    )

    found = _missing(outcome)
    assert set(found) == {"poster", "stills"}
    assert found["stills"]["count"] == "1"


@pytest.mark.asyncio
async def test_nothing_offered_or_all_downloaded_is_quiet(repo: Repository, resource_store: ResourceStore) -> None:
    outcome = await _run(repo, resource_store, _Web({}), thumb_urls=[COVER], extrafanart=STILLS)
    assert _missing(outcome) == {} and outcome.retry is None

    outcome = await _run(repo, resource_store, _Web({}), thumb_urls=[], poster_urls=[])
    assert _missing(outcome) == {}


@pytest.mark.asyncio
async def test_blocked_auto_retry_waits_out_the_backoff_without_using_an_attempt(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """第一次连不上、几分钟后恢复: 被退避挡住的自动补图不计次, 排到十来分钟内能取到的时候."""
    sources = SourcesStore(tmp_path / SOURCES_DB_NAME)
    sources_runtime.set_store(sources)
    try:
        web = _Web({COVER: None})
        first = await _run(repo, resource_store, web, thumb_urls=[COVER], cached=True)
        assert first.retry is not None and first.retry.held_until is None  # 真去取了: 照常计次
        web.status.clear()  # 图床恢复

        held = await _run(repo, resource_store, web, thumb_urls=[COVER], cached=True)  # 一分钟后的那次自动补图
        assert held.retry is not None and held.retry.held_until is not None
        assert 0 < held.retry.held_until - time.time() <= 600
        assert set(_missing(held)) == {"cover"}
        assert held.retry.payload is not None and "refetch_images" not in held.retry.payload

        task = await repo.create_task(TaskType.SCRAPE, {"number": NUMBER})
        claimed = await repo.claim_next_task()
        assert claimed is not None and task.id is not None
        await repo.complete_task(task.id, {})
        await AsyncWorker._queue_partial_retry(cast("Any", SimpleNamespace(_repo=repo)), task, held.retry, 1)
        child = max(await repo.list_tasks(limit=10), key=lambda t: t.id or 0)
        state = (child.result or {})["_transient"]
        assert state["count"] == 1  # 次数没增加
        assert state["not_before"] >= held.retry.held_until

        def later(history: list[dict[str, Any]], **kwargs: Any) -> Any:
            return pending_backoff(history, now=datetime.now(UTC) + timedelta(minutes=6), **kwargs)

        monkeypatch.setattr(resource_store_module, "pending_backoff", later)
        done = await _run(repo, resource_store, web, thumb_urls=[COVER], cached=True)
        assert _missing(done) == {}
    finally:
        sources_runtime.set_store(None)
        await sources.close()


@pytest.mark.asyncio
async def test_user_refetch_skips_the_backoff_but_the_auto_retry_does_not(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    sources = SourcesStore(tmp_path / SOURCES_DB_NAME)
    sources_runtime.set_store(sources)
    try:
        web = _Web({COVER: 404})
        await _run(repo, resource_store, web, thumb_urls=[COVER], cached=True)
        web.status.clear()
        auto = await _run(repo, resource_store, web, thumb_urls=[COVER], cached=True)
        assert set(_missing(auto)) == {"cover"}
        manual = await _run(repo, resource_store, web, refetch=True, thumb_urls=[COVER], cached=True)
        assert _missing(manual) == {}
    finally:
        sources_runtime.set_store(None)
        await sources.close()


def test_automatic_retries_drop_the_user_flag() -> None:
    payload = ScrapePayload(number=NUMBER, parts={ScrapePart.images}, refetch_images=True)
    images = images_redo(payload, "x", 1)
    assert images is not None and images.payload is not None and "refetch_images" not in images.payload
    found = site_failures.classify(
        [SiteOutcomeRecord(site="bbb", outcome=SiteOutcomeKind.FAILED, reason=FailureReason.TIMEOUT)]
    )
    sites = site_failures.scrape_retry(payload, found, partial=True)
    assert sites is not None and sites.payload is not None and "refetch_images" not in sites.payload
