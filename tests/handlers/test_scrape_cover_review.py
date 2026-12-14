"""刮削接线: 封面核对在刮削里的调用时机 (封面字段锁定时跳过、失败不影响刮削、类别关掉不下载) 与记待审."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

import pytest

from amane.config import HotSettings, NfoConfig, NfoImportConfig
from amane.db.models import ImageReviewKind, ImageReviewStatus
from amane.db.repos import ImageFinding
from amane.enums import DownloadableResource
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers import scrape as scrape_module
from amane.handlers.cover_review import CoverCheck
from amane.parsing import ContentType
from tests.aggregate.moon_data import NUMBER, with_extras, yonaka
from tests.handlers.test_source_identity import Crawler, Factory

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore
    from amane.net.http import WebClient

pytestmark = pytest.mark.asyncio(loop_scope="function")


def _hot(**nfo: Any) -> HotSettings:
    hot = HotSettings(nfo_import=NfoImportConfig(auto_on_scrape=False, order_fields=[]), nfo=NfoConfig(**nfo))
    hot.scraping.content_routes[ContentType.CENSORED] = ["javbus"]
    return hot


def _handler(repo: Repository, store: ResourceStore, hot: HotSettings) -> ScrapeHandler:
    return ScrapeHandler(
        repo=repo,
        factory=Factory({"javbus": Crawler(with_extras(yonaka(), "javbus"))}),
        resource_store=store,
        pipeline_config=hot,
        adjudicator=None,
        web_client=cast("WebClient", object()),  # 不真下载: 图片物化失败只记日志
    )


def _payload() -> ScrapePayload:
    return ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, use_cache=set())


async def test_review_runs_after_write_and_records_findings(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake(thumb_urls, sources, fetch, **kwargs) -> CoverCheck:
        return CoverCheck(
            findings=[ImageFinding(ImageReviewKind.LOW_RESOLUTION, "低清", [{"url": "u", "role": "primary"}])],
            checked={ImageReviewKind.LOW_RESOLUTION},
        )

    monkeypatch.setattr(scrape_module, "check_covers", fake)
    result = await _handler(repo, resource_store, _hot()).handle(_payload())
    assert result.success
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.id is not None and meta.thumb_urls
    rows, total = await repo.page_image_reviews(status=ImageReviewStatus.PENDING, offset=0, limit=10)
    assert total == 1 and rows[0].review.kind is ImageReviewKind.LOW_RESOLUTION


async def test_locked_cover_field_skips_review(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    async def fake(*args, **kwargs) -> CoverCheck:
        calls.append(1)
        return CoverCheck()

    monkeypatch.setattr(scrape_module, "check_covers", fake)
    handler = _handler(repo, resource_store, _hot())
    await handler.handle(_payload())
    assert len(calls) == 1
    meta = await repo.get_metadata_by_number(NUMBER)
    assert meta is not None and meta.id is not None
    from amane.db.repo_types import WriteMode

    await repo.update_metadata(meta.id, mode=WriteMode.MANUAL, thumb_urls=list(meta.thumb_urls))  # 用户锁定封面
    await handler.handle(_payload())
    assert len(calls) == 1  # 锁了就不核对


async def test_failure_does_not_break_scrape(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*args, **kwargs) -> CoverCheck:
        raise RuntimeError("boom")

    monkeypatch.setattr(scrape_module, "check_covers", boom)
    result = await _handler(repo, resource_store, _hot()).handle(_payload())
    assert result.success
    assert (await repo.page_image_reviews(offset=0, limit=10))[1] == 0


async def test_disabled_category_or_no_cover_download_skips_without_fetching(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    async def fake(*args, **kwargs) -> CoverCheck:
        calls.append(1)
        return CoverCheck()

    monkeypatch.setattr(scrape_module, "check_covers", fake)
    await _handler(repo, resource_store, _hot(gate_disabled_kinds=["image"])).handle(_payload())
    hot = _hot()
    hot.scraping.download_resources = [
        r for r in hot.scraping.download_resources if r is not DownloadableResource.thumb
    ]
    await _handler(repo, resource_store, hot).handle(_payload())
    assert calls == []
