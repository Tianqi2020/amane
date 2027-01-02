"""详情页把封面改指占位图时, 影片的封面网址不变 (Q573). 只从刮削处理器进."""

from typing import TYPE_CHECKING

import pytest

from amane.enums import DownloadableResource
from amane.media import ResourceStore
from tests.aggregate.test_engine import MockCrawler
from tests.handlers.test_scrape_cover import GONE, NUMBER, _CoverWeb, _scrape

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository

_OLD = "https://img.example.test/cover/old.jpg"
_KINDS = (DownloadableResource.thumb, DownloadableResource.poster)


@pytest.mark.asyncio
async def test_a_placeholder_address_does_not_replace_the_cover(repo: Repository, tmp_path: Path) -> None:
    """(Q573) 第二次刮削时详情页只列占位图网址: 封面与海报网址保持原来那张好图."""
    store = ResourceStore(engine=repo._engine, base_dir=tmp_path / "resources")

    async def scrape(thumb: str) -> tuple[list[str], list[str]]:
        outcome = await _scrape(repo, store, MockCrawler(None), _CoverWeb(), main_thumb=thumb, kinds=_KINDS)
        assert outcome.success
        meta = await repo.get_metadata_by_number(NUMBER, "")
        assert meta is not None
        return meta.thumb_urls, meta.poster_urls

    before = await scrape(_OLD)
    assert before[0] == [_OLD]

    assert await scrape(GONE) == before
