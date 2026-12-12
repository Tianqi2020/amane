"""设置 ``scraping.title_noise_patterns`` 真的接进刮削: 改设置后落库的标题随之变化."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane.config import HotSettings
from amane.config.manager import ScrapingConfig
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
