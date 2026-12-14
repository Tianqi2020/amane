"""封面待审选定封面后: 海报按新封面裁并锁定, 之后重刮 (主图又是被换掉的那张) 海报仍来自新封面."""

from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from amane.api.routes.unresolved_reviews import _apply_chosen_cover
from amane.config import HotSettings, ScrapingConfig
from amane.crawlers.models import MediaMetadata
from amane.db.models import ImageReview, ImageReviewKind, ImageReviewStatus
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.media.resource_store import internal_url_hash
from amane.parsing import ContentType
from tests.handlers.test_pipeline import FakeCrawler

WRONG = "https://img.example.com/wrong.jpg"
RIGHT = "https://img.example.com/right.jpg"


async def _download(url: str, dest, **_: object) -> bool:
    dest.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (800, 538), "red" if url == WRONG else "blue").save(dest)
    return True


async def _path(store, url: str):
    found = await store.get_by_url_hash(internal_url_hash(url))
    return found[1] if found else None


def _is_blue(path) -> bool:
    with Image.open(path) as img:
        pixel = cast("tuple[int, int, int]", img.convert("RGB").getpixel((5, 5)))
    return pixel[2] > 200 and pixel[0] < 60


@pytest.mark.asyncio(loop_scope="function")
async def test_poster_follows_chosen_cover_across_rescrape(repo, resource_store, tmp_path) -> None:
    from unittest.mock import AsyncMock as _AM

    from amane.crawlers.factory import CrawlerFactory

    meta = MediaMetadata.model_validate(
        {"number": "MIDV-123", "title": "T", "studio": "S", "thumb_urls": [WRONG, RIGHT], "poster_urls": []}
    )
    factory = _AM(spec=CrawlerFactory)
    factory.get_crawlers.return_value = {"javdb": FakeCrawler(meta)}
    client = AsyncMock()
    client.download = AsyncMock(side_effect=_download)
    hot = HotSettings(scraping=ScrapingConfig(field_priority={}, verify_cover=False))
    handler = ScrapeHandler(
        repo=repo, factory=factory, resource_store=resource_store, pipeline_config=hot, web_client=client
    )
    payload = ScrapePayload(number="MIDV-123", content_type=ContentType.CENSORED)

    assert (await handler.handle(payload)).success
    first = await repo.get_metadata_by_number("MIDV-123")
    assert first is not None and first.id is not None and first.thumb_urls[0] == WRONG
    old_poster = await _path(resource_store, first.poster_urls[0])
    assert old_poster is not None and not _is_blue(old_poster)  # 从错的主图裁出来的

    review = ImageReview(
        metadata_id=first.id,
        kind=ImageReviewKind.COVER_MISMATCH,
        status=ImageReviewStatus.PENDING,
        candidates=[{"url": WRONG, "site": "javdb", "role": "primary"}, {"url": RIGHT, "site": "x", "role": "other"}],
    )
    runtime = SimpleNamespace(resource_store=resource_store, web_client=client, config=SimpleNamespace(hot=hot))
    await _apply_chosen_cover(repo, cast("object", runtime), review, RIGHT)  # type: ignore[arg-type]
    chosen = await repo.get_metadata_by_number("MIDV-123")
    assert chosen is not None and chosen.thumb_urls[0] == RIGHT
    assert "poster_urls" in chosen.locked_fields and "thumb_urls" in chosen.locked_fields
    poster = await _path(resource_store, chosen.poster_urls[0])
    assert poster is not None and _is_blue(poster)

    # 重刮 (例如打码还原判定后自动重刮): 这次刮到的主图又是被换掉的那张, 封面和海报都保持用户选的
    assert (await handler.handle(payload)).success
    again = await repo.get_metadata_by_number("MIDV-123")
    assert again is not None and again.thumb_urls[0] == RIGHT
    poster_again = await _path(resource_store, again.poster_urls[0])
    assert poster_again is not None and _is_blue(poster_again)


@pytest.mark.asyncio(loop_scope="function")
async def test_rescrape_with_locked_cover_crops_from_the_locked_one_when_poster_is_unlocked(
    repo, resource_store, tmp_path
) -> None:
    """当场裁不了海报的退路: 封面锁着, 海报没锁, 重刮时用库里锁定的封面来裁, 不用这次刮到的主图."""
    from unittest.mock import AsyncMock as _AM

    from amane.crawlers.factory import CrawlerFactory
    from amane.db.repo_types import WriteMode

    meta = MediaMetadata.model_validate(
        {"number": "MIDV-124", "title": "T", "studio": "S", "thumb_urls": [WRONG, RIGHT], "poster_urls": []}
    )
    factory = _AM(spec=CrawlerFactory)
    factory.get_crawlers.return_value = {"javdb": FakeCrawler(meta)}
    client = AsyncMock()
    client.download = AsyncMock(side_effect=_download)
    hot = HotSettings(scraping=ScrapingConfig(field_priority={}, verify_cover=False))
    handler = ScrapeHandler(
        repo=repo, factory=factory, resource_store=resource_store, pipeline_config=hot, web_client=client
    )
    payload = ScrapePayload(number="MIDV-124", content_type=ContentType.CENSORED)
    assert (await handler.handle(payload)).success
    first = await repo.get_metadata_by_number("MIDV-124")
    assert first is not None and first.id is not None
    await repo.update_metadata(first.id, mode=WriteMode.MANUAL, thumb_urls=[RIGHT, WRONG])  # 只锁封面
    assert (await handler.handle(payload)).success
    after = await repo.get_metadata_by_number("MIDV-124")
    assert after is not None and after.thumb_urls[0] == RIGHT and "poster_urls" not in after.locked_fields
    poster = await _path(resource_store, after.poster_urls[0])
    assert poster is not None and _is_blue(poster)


def _hot(**scraping) -> HotSettings:
    return HotSettings(scraping=ScrapingConfig(field_priority={}, verify_cover=False, **scraping))


@pytest.mark.asyncio(loop_scope="function")
async def test_choose_crop_follows_the_scrape_conditions(repo, resource_store, tmp_path) -> None:
    """选图后裁海报沿用刮削的条件: 关了裁切、类型不允许、封面不是封套图时都不裁 (也就不锁); 条件满足才裁."""
    from amane.media.pipeline import crop_poster_from_cover

    client = AsyncMock()
    client.download = AsyncMock(side_effect=_download)

    async def crop(hot, content_type=ContentType.CENSORED, url=RIGHT):
        return await crop_poster_from_cover(url, resource_store, client, hot, content_type)

    assert await crop(_hot()) is not None  # 条件满足
    assert await crop(_hot(crop_poster=False)) is None
    assert await crop(_hot(), ContentType.WESTERN) is None  # 不是自动裁切放行的类型
    # 非封套图: 开着 verify_cover, 方图 (既不是正面也不是封套比例)
    square = "https://img.example.com/square.jpg"

    async def download(url, dest, **_):
        dest.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (500, 500) if url == square else (800, 538), "blue").save(dest)
        return True

    client.download = AsyncMock(side_effect=download)
    verifying = HotSettings(scraping=ScrapingConfig(field_priority={}, verify_cover=True))
    assert await crop(verifying, url=square) is None
