"""(fork) 封面兜底: 刮削图片物化之后的「只补封面」回合 (``handlers/scrape_cover.run_cover_round``) 的触发条件与整条链.

整条链用真的刮削处理器、真的 ``ResourceStore`` 与假网络: DMM 封面 302 到占位图 (已下架), 兜底站给的封面下得到.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from amane.aggregate import aggregate
from amane.aggregate.models import ObservationCollector
from amane.aggregate.rescue import RESCUE_MARK
from amane.config import HotSettings, NfoImportConfig, ScrapingConfig
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.enums import DownloadableResource, MetadataField
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.models import CacheKind, ScrapePart
from amane.handlers.scrape_cover import CoverOutcome, run_cover_round, with_thumb_sources
from amane.media import MaterializedImages, ResourceStore
from amane.parsing import ContentType
from tests.aggregate.test_engine import MockCrawler
from tests.media.test_archive_still import PLACEHOLDER, noise_png, web_of

if TYPE_CHECKING:
    from amane.db.repository import Repository

NUMBER = "TST-123"
GONE = "https://pics.dmm.co.jp/mono/movie/adult/tst123/tst123pl.jpg"
COVER = "https://cover.example.test/storage/cover/1/101.jpg"
JPTT = "jptt"


def _film(**kw: object) -> MediaMetadata:
    base: dict[str, object] = {
        "number": NUMBER,
        "title": "朝の散歩",
        "release": "2018-08-19",
        "runtime": 148,
        "actors": ["試験花子"],
    }
    base.update(kw)
    return MediaMetadata(**base)  # type: ignore[arg-type]


def _cover_only(actors: list[str]) -> MediaMetadata:
    return MediaMetadata(number=NUMBER, actors=actors, thumb_urls=[COVER])  # type: ignore[arg-type]


async def _no_sources(collector: ObservationCollector) -> dict[str, str]:
    return {o.key: "sha" for o in collector.observations}


@pytest.mark.parametrize(
    ("missing", "locked", "fields"),
    [
        (False, set(), {JPTT: frozenset({MetadataField.THUMB_URLS})}),  # 封面下到了
        (True, {"thumb_urls"}, {JPTT: frozenset({MetadataField.THUMB_URLS})}),  # 封面锁着
        (True, set(), {}),  # 没有站能补封面
    ],
)
@pytest.mark.asyncio
async def test_not_triggered(missing: bool, locked: set[str], fields: dict[str, frozenset[MetadataField]]) -> None:
    main = {"dmm": MockCrawler(_film(thumb_urls=[GONE]))}
    result = await aggregate(SearchQuery(NUMBER), main, defaultdict(lambda: list(main)))  # type: ignore[arg-type]
    jptt = MockCrawler(_cover_only(["試験花子"]))

    async def rematerialize(thumbs: list[str], sources: Any) -> MaterializedImages:
        raise AssertionError("不该重新物化")

    outcome = await run_cover_round(
        missing=missing,
        locked=locked,
        query=SearchQuery(NUMBER),
        crawlers={JPTT: jptt},  # type: ignore[dict-item]
        result=result,
        rescue_sites=[JPTT],
        rescue_fields=fields,
        rescue_ids={JPTT},
        on_demand=(),
        snapshots=None,
        rematerialize=rematerialize,
        record_sources=_no_sources,
    )

    assert outcome.images is None and outcome.hashes == {}
    assert jptt.fetch_calls == []
    assert result.metadata.thumb_urls == [GONE]


@pytest.mark.asyncio
async def test_exceptions_never_escape() -> None:
    main = {"dmm": MockCrawler(_film(thumb_urls=[GONE]))}
    result = await aggregate(SearchQuery(NUMBER), main, defaultdict(lambda: list(main)))  # type: ignore[arg-type]

    async def rematerialize(thumbs: list[str], sources: Any) -> MaterializedImages:
        raise RuntimeError("boom")

    outcome = await run_cover_round(
        missing=True,
        locked=set(),
        query=SearchQuery(NUMBER),
        crawlers={JPTT: MockCrawler(_cover_only(["試験花子"]))},  # type: ignore[dict-item]
        result=result,
        rescue_sites=[JPTT],
        rescue_fields={JPTT: frozenset({MetadataField.THUMB_URLS})},
        rescue_ids={JPTT},
        on_demand=(),
        snapshots=None,
        rematerialize=rematerialize,
        record_sources=_no_sources,
    )

    assert outcome.images is None


@pytest.mark.parametrize(
    ("thumb_sources", "expected"),
    [
        (None, {"thumb_urls": {GONE: "dmm"}}),
        ({}, {"thumb_urls": {GONE: "dmm"}}),
        ({COVER: JPTT}, {"thumb_urls": {GONE: "dmm", COVER: JPTT}}),
    ],
)
def test_with_thumb_sources(thumb_sources: dict[str, str] | None, expected: dict[str, dict[str, str]]) -> None:
    item_sources = {"thumb_urls": {GONE: "dmm"}}
    assert with_thumb_sources(item_sources, thumb_sources) == expected
    assert item_sources == {"thumb_urls": {GONE: "dmm"}}  # 不改原表


class _Factory:
    def __init__(self, crawlers: dict[str, MockCrawler]) -> None:
        self.crawlers = crawlers

    async def get_crawlers(self, names: Any) -> dict:
        wanted = {str(n) for n in names}
        return {name: c for name, c in self.crawlers.items() if name in wanted}


class _CoverWeb:
    """DMM 封面 302 到占位图, 其余地址下到 800x535 的图; 记下请求过的地址.

    ``sizes``: 网址 -> 改下这个尺寸的图 (优先于上面两条)."""

    exit_router = None

    def __init__(self, sizes: dict[str, tuple[int, int]] | None = None, fail: set[str] | None = None) -> None:
        self.requested: list[str] = []
        self.sizes = sizes or {}
        self.fail = fail or set()

    async def download(self, url: str, dest: Path, *, reject_final_url: Any = None, **_kw: Any) -> bool:
        self.requested.append(url)
        if url in self.fail:
            return False
        if "dmm.co.jp" in url and url not in self.sizes:
            assert reject_final_url is not None and reject_final_url(PLACEHOLDER)
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(noise_png(*self.sizes.get(url, (800, 535))))
        return True

    async def head(self, url: str, **_kw: Any) -> Any:
        return None


async def _scrape(
    repo: Repository,
    store: ResourceStore,
    jptt: MockCrawler,
    web: _CoverWeb,
    *,
    main_thumb: str = GONE,
    main_posters: list[str] | None = None,
    kinds: tuple[DownloadableResource, ...] = (DownloadableResource.thumb,),
    **payload: Any,
) -> Any:
    factory = _Factory(
        {
            "dmm": MockCrawler(_film(thumb_urls=[main_thumb], poster_urls=main_posters or [])),
            "javbus": MockCrawler(_film()),
            JPTT: jptt,
        }
    )
    hot = HotSettings(
        nfo_import=NfoImportConfig(auto_on_scrape=False),
        scraping=ScrapingConfig(
            download_resources=list(kinds),
            content_routes={ContentType.CENSORED: ["dmm", "javbus"]},
            rescue_routes={ContentType.CENSORED: [JPTT]},
        ),
    )
    handler = ScrapeHandler(
        repo=repo, factory=factory, resource_store=store, pipeline_config=hot, adjudicator=None, web_client=web_of(web)  # type: ignore[arg-type]
    )  # fmt: skip
    return await handler.handle(
        ScrapePayload.model_validate(
            {
                "number": NUMBER,
                "content_type": ContentType.CENSORED,
                "media_file_id": None,
                "use_cache": set(),
                **payload,
            }
        )
    )


@pytest.mark.asyncio
async def test_scrape_handler_wires_the_round(repo: Repository, resource_store: ResourceStore) -> None:
    jptt = MockCrawler(_cover_only(["試験花子"]))
    web = _CoverWeb()

    outcome = await _scrape(repo, resource_store, jptt, web)

    assert outcome.success
    assert jptt.fetch_calls == [NUMBER]  # 第三段封面不为空没请求它, 封面回合请求一次
    meta = await repo.get_metadata_by_number(NUMBER, "")
    assert meta is not None
    assert meta.thumb_urls[0] == COVER and GONE in meta.thumb_urls
    assert meta.raw[JPTT][RESCUE_MARK] is True
    assert await resource_store.resolve(COVER) is not None
    assert outcome.result is not None
    report = next(r for r in outcome.result.rescue_report if r.key == JPTT)
    assert report.status == "accepted" and "thumb_gone" in report.triggers


@pytest.mark.asyncio
async def test_scrape_handler_discards_a_cover_of_another_film(repo: Repository, resource_store: ResourceStore) -> None:
    jptt = MockCrawler(_cover_only(["別人"]))
    web = _CoverWeb()

    outcome = await _scrape(repo, resource_store, jptt, web)

    assert outcome.success
    assert COVER not in web.requested  # 女优对不上: 不下它的封面
    meta = await repo.get_metadata_by_number(NUMBER, "")
    assert meta is not None
    assert COVER not in meta.thumb_urls
    assert outcome.result is not None
    report = next(r for r in outcome.result.rescue_report if r.key == JPTT)
    assert report.status == "discarded"


@pytest.mark.parametrize(
    "payload",
    [
        {"only_sites": ["javbus"]},  # 只补抓别的站, 不用缓存: 兜底站的快照只在库里
        {"parts": {ScrapePart.images}, "use_cache": {CacheKind.metadata, CacheKind.trans}},  # 只重做图片
    ],
)
@pytest.mark.asyncio
async def test_limited_rescrape_keeps_the_rescued_cover(
    repo: Repository, resource_store: ResourceStore, payload: dict[str, Any]
) -> None:
    """限定范围的重刮不请求没点名的兜底站, 但读它在库里的快照: 以前补到的封面不被下不到的地址顶掉."""
    jptt = MockCrawler(_cover_only(["試験花子"]))
    assert (await _scrape(repo, resource_store, jptt, _CoverWeb())).success
    assert jptt.fetch_calls == [NUMBER]

    outcome = await _scrape(repo, resource_store, jptt, _CoverWeb(), **payload)

    assert outcome.success
    assert jptt.fetch_calls == [NUMBER]  # 没再请求
    meta = await repo.get_metadata_by_number(NUMBER, "")
    assert meta is not None
    assert meta.thumb_urls[0] == COVER
    assert meta.raw[JPTT][RESCUE_MARK] is True
    assert outcome.result is not None
    report = next(r for r in outcome.result.rescue_report if r.key == JPTT)
    assert report.status == "accepted"


@pytest.mark.parametrize(("known", "asked"), [({JPTT}, []), (None, [NUMBER])])
@pytest.mark.asyncio
async def test_known_misses_are_not_asked_again(known: set[str] | None, asked: list[str]) -> None:
    main = {"dmm": MockCrawler(_film(thumb_urls=[GONE]))}
    result = await aggregate(SearchQuery(NUMBER), main, defaultdict(lambda: list(main)))  # type: ignore[arg-type]
    jptt = MockCrawler(None)

    async def rematerialize(thumbs: list[str], sources: Any) -> MaterializedImages:
        raise AssertionError("不该重新物化")

    await run_cover_round(
        missing=True,
        locked=set(),
        query=SearchQuery(NUMBER),
        crawlers={JPTT: jptt},  # type: ignore[dict-item]
        result=result,
        rescue_sites=[JPTT],
        rescue_fields={JPTT: frozenset({MetadataField.THUMB_URLS})},
        rescue_ids={JPTT},
        on_demand=(),
        snapshots=None,
        rematerialize=rematerialize,
        record_sources=_no_sources,
        known_missing=known,
    )

    assert jptt.fetch_calls == asked


SMALL = "https://front.example.test/pics/cover/1.jpg"
_PORTRAIT_KINDS = (DownloadableResource.thumb, DownloadableResource.poster)
_PORTRAIT_SIZES = {SMALL: (423, 600), COVER: (850, 1200)}


@pytest.mark.parametrize(
    "rescrape", [None, {"only_sites": ["javbus"]}, {"parts": {ScrapePart.images}, "use_cache": {CacheKind.metadata}}]
)
@pytest.mark.asyncio
async def test_large_portrait_from_rescue_becomes_the_poster(
    repo: Repository, resource_store: ResourceStore, rescrape: dict[str, Any] | None
) -> None:
    """整部片只有竖图: 首轮只有小竖图, 兜底站给的大竖图留作海报并兜底当封套; 之后限定范围的重刮不弄丢."""
    jptt = MockCrawler(_cover_only(["試験花子"]))
    kwargs: dict[str, Any] = {"main_thumb": SMALL, "kinds": _PORTRAIT_KINDS}

    outcome = await _scrape(repo, resource_store, jptt, _CoverWeb(_PORTRAIT_SIZES), **kwargs)
    if rescrape is not None:
        outcome = await _scrape(repo, resource_store, jptt, _CoverWeb(_PORTRAIT_SIZES), **kwargs, **rescrape)

    assert outcome.success
    meta = await repo.get_metadata_by_number(NUMBER, "")
    assert meta is not None
    assert meta.thumb_urls == [COVER]
    assert meta.poster_urls[:1] == [COVER]
    assert meta.raw[JPTT][RESCUE_MARK] is True
    assert outcome.result is not None
    report = next(r for r in outcome.result.rescue_report if r.key == JPTT)
    assert report.status == "accepted"


@pytest.mark.asyncio
async def test_small_portrait_from_rescue_is_not_used(repo: Repository, resource_store: ResourceStore) -> None:
    jptt = MockCrawler(_cover_only(["試験花子"]))
    web = _CoverWeb({SMALL: (423, 600), COVER: (423, 600)})

    outcome = await _scrape(repo, resource_store, jptt, web, main_thumb=SMALL, kinds=_PORTRAIT_KINDS)

    assert outcome.success
    meta = await repo.get_metadata_by_number(NUMBER, "")
    assert meta is not None
    assert meta.thumb_urls == [] and meta.poster_urls == []


@pytest.mark.asyncio
async def test_large_portrait_wins_over_a_poster_that_never_downloaded(
    repo: Repository, resource_store: ResourceStore
) -> None:
    """首轮的海报候选没下到不算有海报: 兜底站给的大竖图照样留作海报."""
    broken = "https://img.example.test/never.jpg"
    jptt = MockCrawler(_cover_only(["試験花子"]))
    web = _CoverWeb({SMALL: (423, 600), COVER: (850, 1200)}, fail={broken})

    outcome = await _scrape(
        repo, resource_store, jptt, web, main_thumb=SMALL, main_posters=[broken], kinds=_PORTRAIT_KINDS
    )

    assert outcome.success
    meta = await repo.get_metadata_by_number(NUMBER, "")
    assert meta is not None
    assert meta.thumb_urls == [COVER]
    assert meta.poster_urls[:1] == [COVER]


_POSTER_KINDS = (DownloadableResource.thumb, DownloadableResource.poster)


@pytest.mark.parametrize(
    ("listed", "kept"),
    [
        pytest.param(True, True, id="兜底回合没给出图-保留现有的"),
        pytest.param(False, False, id="快照不再列它-照新结果写"),
    ],
)
@pytest.mark.asyncio
async def test_rescued_images_survive_a_round_that_gets_nothing(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch, listed: bool, kept: bool
) -> None:
    """CLO-292: 现用的图是兜底回合补来的; 之后重做图片时主来源的地址下不到、兜底回合又没给东西, 不能清掉."""
    jptt = MockCrawler(_cover_only(["試験花子"]))
    assert (await _scrape(repo, resource_store, jptt, _CoverWeb(), kinds=_POSTER_KINDS)).success
    before = await repo.get_metadata_by_number(NUMBER, "")
    assert before is not None and before.thumb_urls[0] == COVER and before.poster_urls

    async def nothing(**_kw: Any) -> CoverOutcome:
        return CoverOutcome()

    monkeypatch.setattr("amane.handlers.scrape.run_cover_round", nothing)
    if not listed:  # 规则改了、重新解析后快照不再给这个地址
        await repo.upsert_metadata(number=NUMBER, raw={JPTT: _film().model_dump(mode="json")}, merge_raw=True)
    outcome = await _scrape(
        repo, resource_store, MockCrawler(None), _CoverWeb(), kinds=_POSTER_KINDS, parts={ScrapePart.images},
        use_cache={CacheKind.metadata},
    )  # fmt: skip

    assert outcome.success
    after = await repo.get_metadata_by_number(NUMBER, "")
    assert after is not None
    if kept:
        assert (after.thumb_urls, after.poster_urls) == (before.thumb_urls, before.poster_urls)
    else:
        assert COVER not in after.thumb_urls[:1]
