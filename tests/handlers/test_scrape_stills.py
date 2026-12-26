"""(fork) 下架片剧照兜底: 刮削图片物化之后的「只补剧照」回合 (``handlers/scrape_stills.run_stills_round``) 的触发条件与整条链.

聚合用真的 ``aggregate`` (假爬虫), 下载用真的 ``ResourceStore`` 与假网络 (``tests.media.test_stills_round.GoneFirstWeb``).
"""

from collections import defaultdict
from typing import TYPE_CHECKING, Any

import pytest

from amane.aggregate import aggregate
from amane.aggregate.models import AggregateResult, ObservationCollector
from amane.aggregate.rescue import RESCUE_MARK
from amane.config import HotSettings, ScrapingConfig
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.enums import MetadataField
from amane.handlers.scrape_stills import run_stills_round
from amane.media import ResourceStore
from amane.media.stills_round import ExtrafanartReport
from tests.aggregate.test_engine import MockCrawler
from tests.media.test_archive_still import PLACEHOLDER, web_of
from tests.media.test_stills_round import DUGA, GoneFirstWeb

if TYPE_CHECKING:
    from amane.db.repository import Repository

NUMBER = "TST-123"
GONE = [f"https://pics.dmm.co.jp/digital/video/tst00123/tst00123jp-{n}.jpg" for n in (1, 2)]
AVBASE = "avbase"


def _film(**kw: object) -> MediaMetadata:
    base: dict[str, object] = {"number": NUMBER, "title": "朝の散歩", "release": "2018-08-19", "runtime": 148}
    base.update(kw)
    return MediaMetadata(**base)  # type: ignore[arg-type]


async def _result() -> AggregateResult:
    main = {"dmm": MockCrawler(_film(extrafanart=GONE)), "javdb": MockCrawler(_film())}
    return await aggregate(SearchQuery(NUMBER), main, defaultdict(lambda: list(main)))  # type: ignore[arg-type]


class Recorder:
    def __init__(self) -> None:
        self.collectors: list[ObservationCollector] = []

    async def __call__(self, collector: ObservationCollector) -> dict[str, str]:
        self.collectors.append(collector)
        return {o.key: "sha" for o in collector.observations}


async def _run(
    store: ResourceStore,
    result: AggregateResult,
    report: ExtrafanartReport | None,
    *,
    avbase: MockCrawler,
    web: GoneFirstWeb,
    rescue_sites: list[str] | None = None,
    locked: set[str] | None = None,
    hot: HotSettings | None = None,
    recorder: Recorder | None = None,
    known_missing: set[str] | None = None,
) -> dict[str, str]:
    hot = hot or HotSettings()
    return await run_stills_round(
        report=report,
        locked=locked or set(),
        query=SearchQuery(NUMBER),
        crawlers={AVBASE: avbase},  # type: ignore[dict-item]
        result=result,
        rescue_sites=[AVBASE] if rescue_sites is None else rescue_sites,
        rescue_fields={AVBASE: frozenset({MetadataField.ACTORS})},
        rescue_ids=frozenset({AVBASE}),
        on_demand=(),
        start_hot=hot,
        images_hot=hot,
        snapshots=None,
        store=store,
        client=web_of(web),
        metadata_id=None,
        task_id=None,
        record_sources=recorder or Recorder(),
        known_missing=known_missing,
    )


def _gone() -> ExtrafanartReport:
    return ExtrafanartReport(gone=list(GONE))


@pytest.mark.asyncio
async def test_all_placeholder_triggers_and_downloads(resource_store: ResourceStore) -> None:
    result = await _result()
    avbase = MockCrawler(_film(verified_stills=DUGA))
    web = GoneFirstWeb(first_gone=False)
    recorder = Recorder()

    hashes = await _run(resource_store, result, _gone(), avbase=avbase, web=web, recorder=recorder)

    assert avbase.fetch_calls == [NUMBER]
    assert sorted(web.requested) == sorted(DUGA)
    assert result.metadata.extrafanart_urls == {"dmm": GONE, AVBASE: DUGA}
    assert list(result.metadata.extrafanart_urls) == [AVBASE, "dmm"]  # 兜底补到的站排最前: 显示与 NFO 取首组
    for url in DUGA:
        assert await resource_store.resolve(url) is not None
    assert result.raw[AVBASE][RESCUE_MARK] is True
    assert hashes == {AVBASE: "sha"}  # 本回合的观测另写一次第一层
    assert [o.key for o in recorder.collectors[0].observations] == [AVBASE]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "report",
    [
        None,  # 没下载剧照
        ExtrafanartReport(gone=list(GONE), transient=["https://c0.jdbstatic.com/x.jpg"]),  # 有网络错误
        ExtrafanartReport(transient=list(GONE)),  # 全是网络错误
        ExtrafanartReport(gone=list(GONE), obtained=1),  # 已有真图
        ExtrafanartReport(),  # 没试过任何地址
    ],
    ids=["no-download", "some-transient", "all-transient", "has-real-image", "nothing-tried"],
)
async def test_not_triggered(resource_store: ResourceStore, report: ExtrafanartReport | None) -> None:
    result = await _result()
    avbase = MockCrawler(_film(verified_stills=DUGA))
    web = GoneFirstWeb(first_gone=False)
    before: dict[str, Any] = dict(result.metadata.extrafanart_urls)

    assert await _run(resource_store, result, report, avbase=avbase, web=web) == {}

    assert avbase.fetch_calls == [] and web.requested == []
    assert result.metadata.extrafanart_urls == before


@pytest.mark.asyncio
async def test_locked_extrafanart_not_triggered(resource_store: ResourceStore) -> None:
    result = await _result()
    avbase = MockCrawler(_film(verified_stills=DUGA))
    await _run(
        resource_store, result, _gone(), avbase=avbase, web=GoneFirstWeb(first_gone=False), locked={"extrafanart"}
    )
    assert avbase.fetch_calls == []


@pytest.mark.asyncio
async def test_source_removed_by_user_is_not_requested(resource_store: ResourceStore) -> None:
    """用户从 rescue_routes 去掉了 avbase / 字段黑名单里剧照列了它: 不请求."""
    result = await _result()
    avbase = MockCrawler(_film(verified_stills=DUGA))
    await _run(resource_store, result, _gone(), avbase=avbase, web=GoneFirstWeb(first_gone=False), rescue_sites=[])
    assert avbase.fetch_calls == []

    banned = HotSettings(scraping=ScrapingConfig(field_blacklist={MetadataField.EXTRAFANART: [AVBASE]}))
    await _run(resource_store, result, _gone(), avbase=avbase, web=GoneFirstWeb(first_gone=False), hot=banned)
    assert avbase.fetch_calls == []


@pytest.mark.asyncio
async def test_first_still_404_keeps_field_unchanged(resource_store: ResourceStore) -> None:
    result = await _result()
    web = GoneFirstWeb(first_gone=True)
    await _run(resource_store, result, _gone(), avbase=MockCrawler(_film(verified_stills=DUGA)), web=web)
    assert web.requested == [DUGA[0]]
    assert result.metadata.extrafanart_urls == {"dmm": GONE}
    assert result.raw[AVBASE][RESCUE_MARK] is True  # 快照仍留存
    report = next(r for r in result.rescue_report if r["key"] == AVBASE)
    assert report["status"] == "unused"


@pytest.mark.asyncio
async def test_exceptions_never_escape(resource_store: ResourceStore) -> None:
    class Exploding(MockCrawler):
        async def fetch(self, query: object, options: object = None) -> MediaMetadata | None:
            raise RuntimeError("boom")

    result = await _result()
    assert await _run(resource_store, result, _gone(), avbase=Exploding(), web=GoneFirstWeb(first_gone=False)) == {}


# ---------------------------------------------------------------------------------------------------------------------
# 经 ScrapeHandler 的整条链: 聚合 → 下载 (DMM 全是占位图) → 只补剧照回合 → 写库
# ---------------------------------------------------------------------------------------------------------------------


class _Factory:
    def __init__(self, crawlers: dict[str, MockCrawler]) -> None:
        self.crawlers = crawlers

    async def get_crawlers(self, names: Any) -> dict:
        wanted = {str(n) for n in names}
        return {name: c for name, c in self.crawlers.items() if name in wanted}


class _HandlerWeb(GoneFirstWeb):
    """DMM 地址 302 到占位图, 其余 (duga) 下到真图."""

    async def download(self, url: str, dest: Any, *, reject_final_url: Any = None, **kw: Any) -> bool:
        if "dmm.co.jp" in url:
            self.requested.append(url)
            assert reject_final_url is not None and reject_final_url(PLACEHOLDER)
            return False
        return await super().download(url, dest, **kw)


@pytest.mark.asyncio
async def test_scrape_handler_wires_the_round(repo: Repository, resource_store: ResourceStore) -> None:
    from amane.config import NfoImportConfig
    from amane.enums import DownloadableResource
    from amane.handlers import ScrapeHandler, ScrapePayload
    from amane.parsing import ContentType

    avbase = MockCrawler(_film(verified_stills=DUGA, actors=["試験花子"]))
    factory = _Factory(
        {
            "dmm": MockCrawler(_film(extrafanart=GONE, actors=["試験花子"])),
            "javbus": MockCrawler(_film(actors=["試験花子"])),
            AVBASE: avbase,
        }
    )
    hot = HotSettings(
        nfo_import=NfoImportConfig(auto_on_scrape=False),
        scraping=ScrapingConfig(
            download_resources=[DownloadableResource.extrafanart],
            extrafanart_archive_fallback=False,
            content_routes={ContentType.CENSORED: ["dmm", "javbus"]},
            rescue_routes={ContentType.CENSORED: [AVBASE]},
        ),
    )
    web = _HandlerWeb(first_gone=False)
    handler = ScrapeHandler(
        repo=repo, factory=factory, resource_store=resource_store, pipeline_config=hot, adjudicator=None,
        web_client=web_of(web),
    )  # fmt: skip

    outcome = await handler.handle(
        ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, media_file_id=None, use_cache=set())
    )

    assert outcome.success
    # (fork) avbase 现在也能补厂牌 (publisher): 夹具里 publisher 为空, 常规第三段会请求它一次 (之前演员不缺就不请求); 剧照回合不再多请求
    assert len(avbase.fetch_calls) == 1
    meta = await repo.get_metadata_by_number(NUMBER, "")
    assert meta is not None
    assert meta.extrafanart_urls == {"dmm": GONE, AVBASE: DUGA}
    assert meta.raw[AVBASE][RESCUE_MARK] is True
    for url in DUGA:
        assert await resource_store.resolve(url) is not None
    assert outcome.result is not None
    report = next(r for r in outcome.result.rescue_report if r.key == AVBASE)
    assert report.status == "accepted" and "extrafanart_gone" in report.triggers


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("update", "requested"),
    [
        # 只重做图片: 库里没有快照的兜底站照常请求 (与缺封面时补候选同一口径)
        ({"parts": {"images"}}, True),
        # 点名补抓别的站: 没点名的兜底站不请求
        ({"only_sites": ["javbus"]}, False),
        ({"parts": {"images"}, "only_sites": ["javbus"]}, True),
    ],
)
async def test_partial_rescrape_stills_round_requests_unnamed_rescue_site_only_for_images_part(
    repo: Repository, resource_store: ResourceStore, update: dict[str, Any], requested: bool
) -> None:
    """(fork) 按部分重刮 / 点名补抓, 剧照全部失效、兜底站又没有快照: 只有重做图片部分时回合才请求没点名的兜底站."""
    from amane.config import NfoImportConfig
    from amane.enums import DownloadableResource
    from amane.handlers import ScrapeHandler, ScrapePayload
    from amane.parsing import ContentType

    avbase = MockCrawler(_film(verified_stills=DUGA, actors=["試験花子"]))
    factory = _Factory(
        {
            "dmm": MockCrawler(_film(extrafanart=GONE, actors=["試験花子"])),
            "javbus": MockCrawler(_film(actors=["試験花子"])),
        }
    )
    hot = HotSettings(
        nfo_import=NfoImportConfig(auto_on_scrape=False),
        scraping=ScrapingConfig(
            download_resources=[DownloadableResource.extrafanart],
            extrafanart_archive_fallback=False,
            content_routes={ContentType.CENSORED: ["dmm", "javbus"]},
            rescue_routes={ContentType.CENSORED: [AVBASE]},
        ),
    )
    handler = ScrapeHandler(
        repo=repo, factory=factory, resource_store=resource_store, pipeline_config=hot, adjudicator=None,
        web_client=web_of(_HandlerWeb(first_gone=False)),
    )  # fmt: skip
    first = await handler.handle(
        ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, media_file_id=None, use_cache=set())
    )
    assert first.success
    factory.crawlers[AVBASE] = avbase  # 兜底站这之后才可用, 库里没有它的快照

    again = await handler.handle(
        ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, media_file_id=None, **update)
    )

    assert again.success, again.error
    assert bool(avbase.fetch_calls) is requested


@pytest.mark.asyncio
@pytest.mark.parametrize("update", [{"only_sites": ["javbus"]}, {"parts": {"images"}}])
async def test_limited_rescrape_keeps_rescued_stills(
    repo: Repository, resource_store: ResourceStore, update: dict[str, Any]
) -> None:
    """(fork) 限定范围的重刮不请求没点名的兜底站, 但读它在库里的快照: 以前补到的剧照不因这次没点名而丢掉."""
    from amane.config import NfoImportConfig
    from amane.enums import DownloadableResource
    from amane.handlers import ScrapeHandler, ScrapePayload
    from amane.parsing import ContentType

    avbase = MockCrawler(_film(verified_stills=DUGA, actors=["試験花子"]))
    factory = _Factory(
        {
            "dmm": MockCrawler(_film(extrafanart=GONE, actors=["試験花子"])),
            "javbus": MockCrawler(_film(actors=["試験花子"])),
            AVBASE: avbase,
        }
    )
    hot = HotSettings(
        nfo_import=NfoImportConfig(auto_on_scrape=False),
        scraping=ScrapingConfig(
            download_resources=[DownloadableResource.extrafanart],
            extrafanart_archive_fallback=False,
            content_routes={ContentType.CENSORED: ["dmm", "javbus"]},
            rescue_routes={ContentType.CENSORED: [AVBASE]},
        ),
    )
    handler = ScrapeHandler(
        repo=repo, factory=factory, resource_store=resource_store, pipeline_config=hot, adjudicator=None,
        web_client=web_of(_HandlerWeb(first_gone=False)),
    )  # fmt: skip
    first = await handler.handle(
        ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, media_file_id=None, use_cache=set())
    )
    assert first.success
    calls = len(avbase.fetch_calls)

    again = await handler.handle(
        ScrapePayload(number=NUMBER, content_type=ContentType.CENSORED, media_file_id=None, **update)
    )

    assert again.success, again.error
    assert len(avbase.fetch_calls) == calls  # 没再请求
    meta = await repo.get_metadata_by_number(NUMBER, "")
    assert meta is not None
    assert meta.extrafanart_urls.get(AVBASE) == DUGA
    assert meta.raw[AVBASE][RESCUE_MARK] is True


@pytest.mark.asyncio
async def test_known_misses_are_not_asked_again(resource_store: ResourceStore) -> None:
    result = await _result()
    avbase = MockCrawler(_film(verified_stills=DUGA))

    await _run(
        resource_store, result, _gone(), avbase=avbase, web=GoneFirstWeb(first_gone=False), known_missing={AVBASE}
    )

    assert avbase.fetch_calls == []
    assert [r["status"] for r in result.rescue_report if r["key"] == AVBASE] == ["not_found"]
