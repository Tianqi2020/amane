"""设置 ``scraping.title_noise_patterns`` 真的接进刮削: 改设置后落库的标题随之变化."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane.config import HotSettings
from amane.config.manager import ScrapingConfig, UnmaskConfig
from amane.crawlers.models import MediaMetadata
from amane.enums import SiteName
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.parsing import ContentType

if TYPE_CHECKING:
    from collections.abc import Iterable

    from amane.db.repository import Repository
    from amane.media import ResourceStore

_TITLE = "ABC-123 美人教師【自分用】（BOD）"


class _Crawler:
    name = SiteName.JAVDB

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
        return MediaMetadata.model_validate({"number": "ABC-123", "title": _TITLE, "studio": "S"})


class _Factory:
    async def get_crawlers(self, names: Iterable[str]) -> dict[str, Any]:
        return {name: _Crawler() for name in names if name == "javdb"}


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("patterns", "expected"),
    [
        (None, "美人教師【自分用】"),  # 默认词表: 去番号前缀与（BOD）, 不认识【自分用】
        ([r"【自分用】"], "美人教師（BOD）"),
        ([], "美人教師【自分用】（BOD）"),
    ],
)
async def test_title_noise_setting_reaches_scrape(
    repo: Repository, resource_store: ResourceStore, patterns: list[str] | None, expected: str
) -> None:
    scraping = ScrapingConfig() if patterns is None else ScrapingConfig(title_noise_patterns=patterns)
    handler = ScrapeHandler(
        repo=repo, factory=_Factory(), resource_store=resource_store, pipeline_config=HotSettings(scraping=scraping)
    )
    media = await repo.create_media_file(library_id=1, path="/media/ABC-123.mp4")
    result = await handler.handle(
        ScrapePayload(media_file_id=media.id, number="ABC-123", content_type=ContentType.CENSORED)
    )
    assert result.success is True
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.title == expected


class _TitleCrawler:
    def __init__(self, title: str) -> None:
        self._title = title

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
        return MediaMetadata.model_validate({"number": "ABC-123", "title": self._title, "studio": "S"})


class _TwoSites:
    async def get_crawlers(self, names: Iterable[str]) -> dict[str, Any]:
        # 词表里没有能填的词, 同片证据也出不来: 原位定不下, 才轮到换来源
        sites = {"dmm": _TitleCrawler("ぼ●起の記録"), "javdb": _TitleCrawler("ぼっ起の記録【FANZA限定】")}
        return {name: sites[name] for name in names if name in sites}


@pytest.mark.asyncio(loop_scope="function")
async def test_swap_compares_cleaned_candidate_title(repo: Repository, resource_store: ResourceStore) -> None:
    """打码标题换来源时, 候选带促销标记也能对齐: 清洗后的标题才是比对与采用的值."""
    hot = HotSettings(
        scraping=ScrapingConfig.model_validate(
            {"content_routes": {"censored": ["dmm", "javdb"]}, "preferred_sites": {"censored": ["dmm"]}}
        ),
        unmask=UnmaskConfig(enabled=True),
    )
    handler = ScrapeHandler(repo=repo, factory=_TwoSites(), resource_store=resource_store, pipeline_config=hot)
    media = await repo.create_media_file(library_id=1, path="/media/ABC-123.mp4")
    result = await handler.handle(
        ScrapePayload(media_file_id=media.id, number="ABC-123", content_type=ContentType.CENSORED)
    )
    assert result.success is True
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and meta.title == "ぼっ起の記録" and meta.field_sources["title"] == "javdb"
