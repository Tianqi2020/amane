"""系列作品的封面兜底: 问哪些站、是不是同一部片、站没答复与没有这部片的区别."""

from __future__ import annotations

import io
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from amane.config.manager import HotSettings
from amane.crawlers.archive import Snapshot
from amane.crawlers.factory import CrawlerFactory
from amane.crawlers.models import MediaMetadata, SearchQuery, SeriesWork, film_actors
from amane.enums import MetadataField, SiteName
from amane.handlers import series_cover_rescue
from amane.handlers.series_cover_rescue import (
    ARCHIVE_COVERS,
    SeriesCoverRescue,
    archived_originals,
    cover_sites,
    same_film,
)
from amane.media.archive_still import SnapshotDownloader, archive_key
from amane.media.series_catalog_cache import ExtraCovers, SeriesCatalogImageCache
from amane.net.errors import FailureReason, SourceError
from amane.net.http import WebClient
from amane.parsing import ContentType
from amane.sources import resource_context

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Collection
    from pathlib import Path

COVER = "https://img.example.com/abc-214.jpg"
_BUFFER = io.BytesIO()
Image.new("RGB", (60, 40), "green").save(_BUFFER, format="JPEG")
_JPEG = _BUFFER.getvalue()
WORK = SeriesWork(
    number="ABC-214", content_id="h_123abc00214", title="An English Title", release="2015-04-01", actors=["佐藤花子"]
)


@pytest.mark.parametrize(
    ("route", "banned", "expected"),
    [
        (None, (), ["wayback_dmm", "javdatabase", "jptt"]),
        ([SiteName.JPTT, SiteName.AVWIKI, SiteName.JAVDATABASE], (), ["jptt", "javdatabase"]),
        ([SiteName.AVWIKI], (), []),
        (None, (SiteName.JAVDATABASE, SiteName.WAYBACK_DMM), ["jptt"]),
    ],
)
def test_cover_sites_follow_the_rescue_settings(
    route: list[SiteName] | None, banned: Collection[SiteName], expected: list[str]
) -> None:
    hot = HotSettings()
    if route is not None:
        hot.scraping.rescue_routes[ContentType.CENSORED] = [str(site) for site in route]
    hot.scraping.field_blacklist = {MetadataField.THUMB_URLS: [str(site) for site in banned]}
    assert cover_sites(hot) == expected


def _found(**extra: object) -> MediaMetadata:
    return MediaMetadata.model_validate({"number": "ABC-214", "thumb_urls": [COVER], **extra})


@pytest.mark.parametrize(
    ("site", "data", "expected"),
    [
        pytest.param("jptt", _found(actors=film_actors(["佐藤花子"])), True, id="演员一致"),
        pytest.param("jptt", _found(actors=film_actors(["鈴木桃子"])), False, id="同番号的另一部"),
        pytest.param("jptt", _found(), False, id="没有演员可比"),
        pytest.param("javdatabase", _found(external_id="123abc214"), False, id="商品编号店铺前缀不同"),
        pytest.param("javdatabase", _found(external_id="h_123abc214"), True, id="同一商品编号"),
        pytest.param("javdatabase", _found(release="2015-04-01"), False, id="只有发售日对得上"),
        pytest.param("javdatabase", _found(external_id="", source_url=""), False, id="没有编号"),
    ],
)
def test_same_film(site: str, data: MediaMetadata, expected: bool) -> None:
    assert same_film(WORK, site, data) is expected


def test_without_listed_facts_only_the_product_code_counts() -> None:
    bare = SeriesWork(number="ABC-214")
    assert not same_film(bare, "jptt", _found(actors=film_actors(["佐藤花子"])))
    assert not same_film(bare, "javdatabase", _found(external_id="h_123abc214"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        pytest.param(_found(external_id="h_123abc214"), [ExtraCovers((COVER,))], id="有封面"),
        pytest.param(_found(external_id="h_123abc214", thumb_urls=[]), [], id="有这部片没有封面"),
        pytest.param(_found(external_id="h_999abc214"), [], id="另一部片"),
        pytest.param(None, [], id="没有这部片"),
        pytest.param(SourceError(FailureReason.NOT_FOUND, http_status=404), [ExtraCovers()], id="404"),
        pytest.param(SourceError(FailureReason.TIMEOUT), [ExtraCovers(transient=True)], id="超时"),
        pytest.param(RuntimeError("boom"), [ExtraCovers(transient=True)], id="意外错误"),
    ],
)
async def test_each_site_answer(answer: MediaMetadata | Exception | None, expected: list[ExtraCovers]) -> None:
    crawler = AsyncMock()
    crawler.fetch.side_effect = [answer]
    factory = AsyncMock(spec=CrawlerFactory)
    factory.get_crawlers.return_value = {"javdatabase": crawler}
    rescue = SeriesCoverRescue(factory, HotSettings, None)
    assert [covers async for covers in rescue(WORK)] == expected
    query = crawler.fetch.call_args.args[0]
    assert isinstance(query, SearchQuery) and query.number == "ABC-214"
    assert query.partial_result is not None and query.partial_result.release == "2015-04-01"


MONO = "https://pics.dmm.co.jp/mono/movie/adult/h_123abc214/h_123abc214pl.jpg"
DIGITAL = "https://pics.dmm.co.jp/digital/video/h_123abc00214/h_123abc00214pl.jpg"
STAMP = "20151029000000"


def test_archived_originals_are_standard_host_covers() -> None:
    many = [f"https://pics.dmm.co.jp/mono/movie/adult/x{i}/x{i}pl.jpg" for i in range(ARCHIVE_COVERS + 5)]
    work = WORK.model_copy(
        update={
            "cover_url": "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/a/apl.jpg",
            "cover_candidates": [f"{DIGITAL}?f=webp", DIGITAL, COVER],
            "dvd_covers": many,
        }
    )
    assert archived_originals(work) == [DIGITAL, *many[: ARCHIVE_COVERS - 1]]
    assert archived_originals(WORK) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("archived", "expected", "looked", "noted"),
    [
        pytest.param({DIGITAL: None, MONO: STAMP}, [(MONO, False)], [DIGITAL, MONO], [DIGITAL], id="通販图有副本"),
        pytest.param({DIGITAL: None, MONO: None}, [], [DIGITAL, MONO], [DIGITAL, MONO], id="都没有副本"),
        pytest.param(
            {DIGITAL: SourceError(FailureReason.RATE_LIMITED), MONO: STAMP},
            [(None, True)],
            [DIGITAL],
            [],
            id="限速时不再查其余地址",
        ),
    ],
)
async def test_archived_copies(
    monkeypatch: pytest.MonkeyPatch,
    archived: dict[str, str | SourceError | None],
    expected: list[tuple[str | None, bool]],
    looked: list[str],
    noted: list[str],
) -> None:
    asked: list[str] = []
    missing: list[str] = []

    async def find(_http: object, original: str) -> Snapshot | None:
        asked.append(original)
        answer = archived[original]
        if isinstance(answer, SourceError):
            raise answer
        return Snapshot(original, answer) if answer is not None else None

    async def note(url: str, outcome: str, **_fields: object) -> None:
        assert outcome == resource_context.OUTCOME_ARCHIVE_MISSING
        missing.append(url)

    monkeypatch.setattr(series_cover_rescue, "find_snapshot_200", find)
    monkeypatch.setattr(resource_context, "note_resource_fetch", note)
    hot = HotSettings()
    hot.scraping.rescue_routes[ContentType.CENSORED] = [str(SiteName.WAYBACK_DMM)]
    factory = AsyncMock(spec=CrawlerFactory)
    factory.get_crawlers.return_value = {}
    work = WORK.model_copy(update={"cover_url": DIGITAL, "dvd_covers": [MONO]})
    got = [covers async for covers in SeriesCoverRescue(factory, lambda: hot, AsyncMock(spec=WebClient))(work)]
    raw = [(Snapshot(url, STAMP).raw_url if url is not None else None, transient) for url, transient in expected]
    assert [(covers.urls[0] if covers.urls else None, covers.transient) for covers in got] == raw
    assert all(isinstance(covers.client, SnapshotDownloader) for covers in got if covers.urls)
    assert asked == looked
    assert missing == [archive_key(url) for url in noted]

    async def known(key: str, _hours: float | None) -> bool:
        return key in missing

    monkeypatch.setattr(series_cover_rescue, "known_missing", known)
    asked.clear()
    async for _ in SeriesCoverRescue(factory, lambda: hot, AsyncMock(spec=WebClient))(work):
        pass
    assert asked == [url for url in looked if url not in noted]  # 答复过没有的不再查


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("size", "limited", "status"),
    [
        pytest.param(60_000, False, "cached", id="真封面"),
        pytest.param(3_000, False, "not_found", id="存下来的是占位小图"),
        pytest.param(60_000, True, "not_found", id="下载时被限速"),
    ],
)
async def test_archived_cover_is_downloaded_through_its_own_client(
    tmp_path: Path, size: int, limited: bool, status: str
) -> None:
    raw_url = Snapshot(MONO, STAMP).raw_url

    async def archive(url: str, dest: Path, **_kwargs: object) -> bool:
        assert url == raw_url
        if limited:
            raise SourceError(FailureReason.RATE_LIMITED)
        dest.write_bytes(_JPEG + b"\0" * (size - len(_JPEG)))
        return True

    async def more(_work: SeriesWork) -> AsyncIterator[ExtraCovers]:
        yield ExtraCovers((raw_url,), client=client)

    client = AsyncMock(spec=WebClient)
    client.download.side_effect = archive
    plain = AsyncMock(spec=WebClient)
    got = await SeriesCatalogImageCache(tmp_path, plain, more_covers=more).fill(WORK)
    assert got is not None and got.status == status
    assert got.cover_source == (raw_url if status == "cached" else None)
    assert got.failures == int(limited)
    plain.download.assert_not_called()
