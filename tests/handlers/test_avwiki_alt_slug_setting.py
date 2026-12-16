"""设置 ``scraping.avwiki_alt_slug`` 真的接进刮削: 刮削期间 AV-wiki 来源看到的开关与设置一致."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane.config import HotSettings
from amane.config.manager import ScrapingConfig
from amane.crawlers.models import MediaMetadata
from amane.crawlers.sites.avwiki import alt_slug_enabled
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.parsing import ContentType

if TYPE_CHECKING:
    from collections.abc import Iterable

    from amane.db.repository import Repository
    from amane.media import ResourceStore


class _Probe:
    def __init__(self, seen: list[bool]) -> None:
        self._seen = seen

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
        self._seen.append(alt_slug_enabled())
        return MediaMetadata.model_validate({"number": "ABC-123", "title": "t", "studio": "S"})


class _Factory:
    def __init__(self, seen: list[bool]) -> None:
        self._seen = seen

    async def get_crawlers(self, names: Iterable[str]) -> dict[str, Any]:
        return {name: _Probe(self._seen) for name in names if name == "javdb"}


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("enabled", [True, False])
async def test_avwiki_alt_slug_setting_reaches_scrape(
    repo: Repository, resource_store: ResourceStore, enabled: bool
) -> None:
    seen: list[bool] = []
    handler = ScrapeHandler(
        repo=repo,
        factory=_Factory(seen),
        resource_store=resource_store,
        pipeline_config=HotSettings(scraping=ScrapingConfig(avwiki_alt_slug=enabled)),
    )
    media = await repo.create_media_file(library_id=1, path="/media/ABC-123.mp4")
    result = await handler.handle(
        ScrapePayload(media_file_id=media.id, number="ABC-123", content_type=ContentType.CENSORED)
    )
    assert result.success is True
    assert seen and set(seen) == {enabled}
