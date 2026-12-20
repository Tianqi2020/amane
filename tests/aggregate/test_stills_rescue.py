"""(fork) 下架片剧照兜底的「只补剧照」回合 (``aggregate/stills_rescue``): 选站、身份核对、只补不覆盖、raw 留存、场景图.

聚合用真的 ``aggregate`` (假爬虫), 回合用假的下载回调 (记下被要求下载的站与地址, 按预设返回「下到 / 下不到」).
"""

from collections import defaultdict
from pathlib import Path

import pytest

from amane.aggregate import aggregate
from amane.aggregate import stills_rescue as sr
from amane.aggregate.models import AggregateResult
from amane.aggregate.rescue import RESCUE_MARK
from amane.aggregate.stale import IDENTITY_MARK
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.enums import MetadataField
from amane.net.errors import FailureReason, SourceError
from tests.aggregate.test_engine import MockCrawler

DMM, DB, AURORA, AVBASE, WB, JT, WBO = (
    "dmm",
    "javdb",
    "aurora",
    "avbase",
    "wayback_dmm",
    "javtrailers",
    "wayback_official",
)
NUMBER = "TST-123"
GONE = [f"https://pics.dmm.co.jp/digital/video/tst00123/tst00123jp-{n}.jpg" for n in (1, 2, 3)]
DUGA = [f"https://pic.duga.jp/unsecure/tst/0123/cap/000{n}.jpg" for n in (1, 2, 3)]
RESCUE_IDS = frozenset({AVBASE, WB, JT, WBO})


def _film(**kw: object) -> MediaMetadata:
    base: dict[str, object] = {
        "number": NUMBER,
        "title": "朝の散歩と夏の約束",
        "release": "2018-08-19",
        "runtime": 148,
        "actors": ["試験花子"],
    }
    base.update(kw)
    return MediaMetadata(**base)  # type: ignore[arg-type]


async def _aggregate(main: dict[str, object]) -> AggregateResult:
    return await aggregate(SearchQuery(NUMBER), main, defaultdict(lambda: list(main)))  # type: ignore[arg-type]


class Downloads:
    """假的下载回调: ``ok`` 里的站键下到 (每个地址一个假路径), 其余下不到."""

    def __init__(self, ok: set[str]) -> None:
        self.ok = ok
        self.calls: list[tuple[str, list[str]]] = []

    async def __call__(self, key: str, urls: list[str]) -> list[Path]:
        self.calls.append((key, list(urls)))
        return [Path(f"/fake/{key}/{i}.jpg") for i, _ in enumerate(urls)] if key in self.ok else []


async def _round(
    result: AggregateResult,
    crawlers: dict[str, object],
    sites: list[str],
    downloads: Downloads,
    *,
    attempted: list[str] = GONE,
    scenes: list[str] | None = None,
) -> sr.StillsRound:
    return await sr.rescue_stills(
        SearchQuery(NUMBER),
        crawlers,  # type: ignore[arg-type]
        result,
        sites=sites,
        scenes=scenes or [],
        attempted=attempted,
        download=downloads,
    )


class TestRoundSources:
    FIELDS = {  # noqa: RUF012
        WB: frozenset({MetadataField.EXTRAFANART, MetadataField.PLOT}),
        JT: frozenset({MetadataField.EXTRAFANART}),
        AVBASE: frozenset({MetadataField.ACTORS}),
        WBO: frozenset({MetadataField.PLOT}),
        DB: frozenset({MetadataField.EXTRAFANART}),
    }

    def test_picks_stills_sources_in_route_order(self) -> None:
        sites, skipped = sr.round_sources([WB, WBO, AVBASE, JT], self.FIELDS, rescue_ids=RESCUE_IDS)
        assert sites == [WB, AVBASE, JT]  # wayback_official 不补剧照, 不在内
        assert skipped == {}

    def test_dmm_only_sources_are_not_requested_when_dmm_stills_are_gone(self) -> None:
        sites, skipped = sr.round_sources([WB, AVBASE, JT], self.FIELDS, rescue_ids=RESCUE_IDS, dmm_gone=True)
        assert sites == [AVBASE]
        assert skipped == {WB: "dmm_stills_only", JT: "dmm_stills_only"}

    def test_user_route_decides(self) -> None:
        """用户从 rescue_routes 里去掉的站不请求 (avbase 不在路由里就不用它)."""
        sites, _ = sr.round_sources([JT], self.FIELDS, rescue_ids=RESCUE_IDS)
        assert sites == [JT]

    @pytest.mark.parametrize(
        ("fields", "on_demand", "rescue_ids", "expected"),
        [
            (
                {DB: frozenset({MetadataField.EXTRAFANART})},
                {DB},
                RESCUE_IDS,
                [AVBASE, DB],
            ),  # 按需站能补剧照: 排在兜底站之后
            ({DB: frozenset({MetadataField.TITLE})}, {DB}, RESCUE_IDS, [AVBASE]),  # 剧照被黑名单 / 锁定减掉: 不请求
            (
                {DB: frozenset({MetadataField.EXTRAFANART})},
                set(),
                RESCUE_IDS,
                [AVBASE],
            ),  # 主路由的站 (不按需) 不在本回合
        ],
        ids=["on-demand-with-stills", "on-demand-without-stills", "main-route-site"],
    )
    def test_on_demand_sources_come_after_rescue_sources(
        self,
        fields: dict[str, frozenset[MetadataField]],
        on_demand: set[str],
        rescue_ids: frozenset[str],
        expected: list[str],
    ) -> None:
        sites, skipped = sr.round_sources(
            [DB, AVBASE], {**self.FIELDS, **fields}, rescue_ids=rescue_ids, on_demand=on_demand
        )
        assert sites == expected
        assert skipped == {}

    def test_blacklisted_or_locked_extrafanart(self) -> None:
        """字段黑名单里剧照列了 avbase: 不用; rescue_fields 里减掉了剧照 (黑名单 / 锁定) 的兜底站也不用."""
        sites, _ = sr.round_sources(
            [WB, AVBASE], {WB: frozenset({MetadataField.PLOT})}, rescue_ids=RESCUE_IDS,
            blacklist={MetadataField.EXTRAFANART: [AVBASE]},
        )  # fmt: skip
        assert sites == []

    def test_scene_sources_respect_blacklist(self) -> None:
        assert sr.scene_sources() == [AURORA]
        assert sr.scene_sources({"extrafanart": [AURORA]}) == []


class TestRescueStills:
    @pytest.mark.asyncio
    async def test_stills_from_rescue_source_appended_last(self) -> None:
        result = await _aggregate({DMM: MockCrawler(_film(extrafanart=GONE)), DB: MockCrawler(_film())})
        assert result.stills_context is not None
        avbase = MockCrawler(
            _film(
                extrafanart=[*GONE[:1], *DUGA], verified_stills=DUGA, source_url="https://www.avbase.net/works/TST-123"
            )
        )
        downloads = Downloads({AVBASE})

        out = await _round(result, {AVBASE: avbase}, [AVBASE], downloads)

        assert out.winner == AVBASE and len(out.paths) == 3
        assert downloads.calls == [(AVBASE, DUGA)]  # 失效的 DMM 地址不再用
        assert list(result.metadata.extrafanart_urls) == [DMM, AVBASE]  # 原有站键不动, 新站接在最后
        assert result.metadata.extrafanart_urls[DMM] == GONE
        assert result.metadata.extrafanart_urls[AVBASE] == DUGA
        assert result.raw[AVBASE][RESCUE_MARK] is True  # raw 快照照第三段口径留存
        assert result.raw[AVBASE]["extrafanart"] == [*GONE[:1], *DUGA]
        assert result.rescue_accepted == [AVBASE]
        assert AVBASE in result.rescue_sources and AVBASE in result.sites_queried
        report = next(r for r in result.rescue_report if r["key"] == AVBASE)
        assert report["status"] == "accepted" and report["fields"] == ["extrafanart"]
        assert report["triggers"] == [sr.STILLS_GONE_TRIGGER]
        assert MetadataField.EXTRAFANART not in result.field_sources  # 不算「补上的空字段」
        assert result.metadata.source_urls[AVBASE] == "https://www.avbase.net/works/TST-123"
        assert [o.key for o in out.observations] == [AVBASE]  # 第一层观测

    @pytest.mark.asyncio
    async def test_identity_mismatch_is_discarded_and_kept_as_excluded(self) -> None:
        result = await _aggregate({DMM: MockCrawler(_film(extrafanart=GONE)), DB: MockCrawler(_film())})
        other = MockCrawler(_film(release="2009-01-01", runtime=60, title="まったく別の作品", verified_stills=DUGA))
        downloads = Downloads({AVBASE})

        out = await _round(result, {AVBASE: other}, [AVBASE], downloads)

        assert out.winner is None and downloads.calls == []
        assert AVBASE not in result.metadata.extrafanart_urls and AVBASE not in result.raw
        assert result.identity_raw[AVBASE][IDENTITY_MARK]["state"] == "excluded"
        assert any(item["site"] == AVBASE for item in result.excluded_sources)
        report = next(r for r in result.rescue_report if r["key"] == AVBASE)
        assert report["status"] == "discarded" and report["reason"] == "rescue_conflict"

    @pytest.mark.asyncio
    async def test_first_site_failing_to_download_moves_on(self) -> None:
        """首张下不到 (下载回调返回空) 就换下一站; 下到的站胜出, 后面的站不再请求."""
        result = await _aggregate({DMM: MockCrawler(_film(extrafanart=GONE)), DB: MockCrawler(_film())})
        first = MockCrawler(_film(extrafanart=["https://img.example/a/1.jpg"]))
        second = MockCrawler(_film(verified_stills=DUGA))
        third = MockCrawler(_film(extrafanart=["https://img.example/c/1.jpg"]))
        downloads = Downloads({AVBASE})

        out = await _round(result, {WBO: first, AVBASE: second, JT: third}, [WBO, AVBASE, JT], downloads)

        assert out.winner == AVBASE
        assert [k for k, _ in downloads.calls] == [WBO, AVBASE]
        assert third.fetch_calls == []
        assert WBO not in result.metadata.extrafanart_urls  # 下不到的站不进剧照字段 (快照照样留在 raw)
        assert result.raw[WBO][RESCUE_MARK] is True

    @pytest.mark.asyncio
    async def test_dmm_candidates_dropped_when_dmm_is_gone(self) -> None:
        result = await _aggregate({DMM: MockCrawler(_film(extrafanart=GONE)), DB: MockCrawler(_film())})
        only_dmm = MockCrawler(_film(extrafanart=["https://pics.dmm.co.jp/mono/movie/adult/x/xjp-1.jpg"]))
        downloads = Downloads({JT})

        out = await _round(result, {JT: only_dmm}, [JT], downloads)

        assert out.winner is None and downloads.calls == []

    @pytest.mark.asyncio
    async def test_not_found_and_failed_reports(self) -> None:
        result = await _aggregate({DMM: MockCrawler(_film(extrafanart=GONE)), DB: MockCrawler(_film())})

        class NotFound:
            async def fetch(self, query: SearchQuery, options: object = None) -> MediaMetadata | None:
                raise SourceError(FailureReason.NOT_FOUND, detail=query.number)

        class Broken:
            async def fetch(self, query: SearchQuery, options: object = None) -> MediaMetadata | None:
                raise SourceError(FailureReason.NETWORK, detail="boom")

        out = await _round(result, {AVBASE: NotFound(), WBO: Broken()}, [AVBASE, WBO], Downloads(set()))

        assert out.winner is None
        status = {r["key"]: r["status"] for r in result.rescue_report}
        assert status == {AVBASE: "not_found", WBO: "failed"}
        assert WBO in result.failed_sites and AVBASE not in result.failed_sites
        assert {a.key for a in out.attempts} == {AVBASE, WBO}  # 第一层尝试

    @pytest.mark.asyncio
    async def test_scene_images_tried_first_without_requests(self) -> None:
        scenes = [
            f"https://www.aurora-pro.com/resource/product/scene/tst-123/tst-123_scene_f0{n}_full_m.jpg" for n in (1, 2)
        ]
        result = await _aggregate(
            {DMM: MockCrawler(_film(extrafanart=GONE)), AURORA: MockCrawler(_film(scene_images=scenes))}
        )
        assert result.metadata.extrafanart_urls == {DMM: GONE}  # 场景图不进聚合 (主路由剧照顺序不变)
        avbase = MockCrawler(_film(verified_stills=DUGA))
        downloads = Downloads({AURORA})

        out = await _round(result, {AVBASE: avbase}, [AVBASE], downloads, scenes=[AURORA])

        assert out.winner == AURORA
        assert downloads.calls == [(AURORA, scenes)]
        assert avbase.fetch_calls == []  # 场景图下到了: 兜底站不请求
        assert list(result.metadata.extrafanart_urls) == [DMM, AURORA]
        assert result.rescue_report == []  # 主路由的站, 不是兜底请求

    @pytest.mark.asyncio
    async def test_reuses_result_already_checked_in_rescue_phase(self) -> None:
        """第三段刚请求过且通过核对的站 (报告 unused): 直接用它的快照, 不再请求."""
        result = await _aggregate({DMM: MockCrawler(_film(extrafanart=GONE)), DB: MockCrawler(_film())})
        result.raw[AVBASE] = {**_film(verified_stills=DUGA).model_dump(), RESCUE_MARK: True}
        result.rescue_report.append(
            {"site": AVBASE, "key": AVBASE, "status": "unused", "fields": [], "triggers": ["no_plot"]}
        )
        avbase = MockCrawler(_film(verified_stills=DUGA))

        out = await _round(result, {AVBASE: avbase}, [AVBASE], Downloads({AVBASE}))

        assert out.winner == AVBASE and avbase.fetch_calls == []
        report = next(r for r in result.rescue_report if r["key"] == AVBASE)
        assert report["status"] == "accepted" and report["fields"] == ["extrafanart"]
        assert report["triggers"] == ["no_plot", sr.STILLS_GONE_TRIGGER]
        assert len([r for r in result.rescue_report if r["key"] == AVBASE]) == 1

    @pytest.mark.asyncio
    async def test_discarded_in_rescue_phase_is_not_retried(self) -> None:
        result = await _aggregate({DMM: MockCrawler(_film(extrafanart=GONE)), DB: MockCrawler(_film())})
        result.rescue_report.append({"site": AVBASE, "key": AVBASE, "status": "discarded", "reason": "rescue_conflict"})
        avbase = MockCrawler(_film(verified_stills=DUGA))

        out = await _round(result, {AVBASE: avbase}, [AVBASE], Downloads({AVBASE}))

        assert out.winner is None and avbase.fetch_calls == []

    @pytest.mark.asyncio
    async def test_without_comparable_reference_nothing_is_requested(self) -> None:
        result = await _aggregate({DMM: MockCrawler(MediaMetadata(number=NUMBER, extrafanart=GONE))})
        avbase = MockCrawler(_film(verified_stills=DUGA))

        out = await _round(result, {AVBASE: avbase}, [AVBASE], Downloads({AVBASE}))

        assert out.winner is None and avbase.fetch_calls == []
        report = next(r for r in result.rescue_report if r["key"] == AVBASE)
        assert report["status"] == "skipped" and report["reason"] == "no_reference"

    @pytest.mark.asyncio
    async def test_number_routing_respected(self) -> None:
        result = await _aggregate({DMM: MockCrawler(_film(extrafanart=GONE)), DB: MockCrawler(_film())})

        class Routed(MockCrawler):
            def accepts(self, query: SearchQuery) -> bool:
                return False

        routed = Routed(_film(verified_stills=DUGA))
        out = await _round(result, {AVBASE: routed}, [AVBASE], Downloads({AVBASE}))
        assert out.winner is None and routed.fetch_calls == []


class TestAvbaseVerifiedStillsOnly:
    """H1: avbase 在回合里只认快照独立字段 ``verified_stills``; 它的 ``extrafanart`` (旧快照里含挂错商品的图) 不用."""

    @pytest.mark.asyncio
    async def test_old_snapshot_with_only_extrafanart_yields_nothing(self) -> None:
        result = await _aggregate({DMM: MockCrawler(_film(extrafanart=GONE)), DB: MockCrawler(_film())})
        old_snapshot = {
            **_film(extrafanart=DUGA).model_dump(),
            RESCUE_MARK: True,
        }  # 旧版: 挂错商品的 duga 图混在 extrafanart
        assert "verified_stills" not in old_snapshot
        result.raw[AVBASE] = old_snapshot
        result.rescue_report.append(
            {"site": AVBASE, "key": AVBASE, "status": "unused", "fields": [], "triggers": ["x"]}
        )
        downloads = Downloads({AVBASE})

        out = await _round(result, {AVBASE: MockCrawler(_film(extrafanart=DUGA))}, [AVBASE], downloads)

        assert out.winner is None and downloads.calls == []
        assert AVBASE not in result.metadata.extrafanart_urls

    @pytest.mark.asyncio
    async def test_cached_old_snapshot_via_fetch_yields_nothing(self) -> None:
        """引擎缓存命中旧快照 (只有 extrafanart) 的路径: 同样不产出."""
        result = await _aggregate({DMM: MockCrawler(_film(extrafanart=GONE)), DB: MockCrawler(_film())})
        downloads = Downloads({AVBASE})
        crawler = MockCrawler(_film(extrafanart=DUGA))

        out = await _round(result, {AVBASE: crawler}, [AVBASE], downloads)

        assert out.winner is None and downloads.calls == []

    @pytest.mark.asyncio
    async def test_new_snapshot_verified_stills_yield_stills(self) -> None:
        result = await _aggregate({DMM: MockCrawler(_film(extrafanart=GONE)), DB: MockCrawler(_film())})
        result.raw[AVBASE] = {**_film(extrafanart=GONE[:1], verified_stills=DUGA).model_dump(), RESCUE_MARK: True}
        result.rescue_report.append(
            {"site": AVBASE, "key": AVBASE, "status": "unused", "fields": [], "triggers": ["x"]}
        )
        downloads = Downloads({AVBASE})

        out = await _round(result, {AVBASE: MockCrawler(_film())}, [AVBASE], downloads)

        assert out.winner == AVBASE and downloads.calls == [(AVBASE, DUGA)]


def test_round_added_keys() -> None:
    scenes = ["https://www.aurora-pro.com/resource/product/scene/apns-058/apns-058_scene_f01_full_m.jpg"]
    urls = {DMM: GONE, "javdb": ["https://x/1.jpg"], AVBASE: DUGA, WB: GONE, AURORA: scenes}
    raw = {
        DMM: {"extrafanart": GONE},
        "javdb": {"extrafanart": ["https://x/1.jpg"]},
        AVBASE: {"_rescue": True},
        AURORA: {"scene_images": scenes, "extrafanart": []},
    }
    assert sr.round_added_keys(urls, raw) == [AVBASE, WB, AURORA]  # wayback_dmm 无快照标记也按站名算兜底站
    assert (
        sr.round_added_keys(
            {AURORA: ["https://a/real.jpg"]}, {AURORA: {"extrafanart": ["https://a/real.jpg"], "scene_images": scenes}}
        )
        == []
    )


class TestContextWithoutMainGroup:
    """LOW2: 主群没有站视图时, 回合的参照是合成视图; 它不能含兜底站在第三段补上的字段."""

    @staticmethod
    def _capture(
        monkeypatch: pytest.MonkeyPatch, result: object, rescue_fields: dict[str, list[str]]
    ) -> sr.StillsContext:
        from types import SimpleNamespace

        from amane.aggregate.rescue import resolved_view

        # 引擎的 _rescue_references 在主群为空时回落到 resolved_view(state.result) (聚合结束时已含兜底站补的值)
        monkeypatch.setattr(sr, "_rescue_references", lambda _g, state: resolved_view(state.result))
        monkeypatch.setattr(sr, "_gender_sources", lambda _s: {})
        state = SimpleNamespace(result=result, rescue_field_sources=rescue_fields, number=NUMBER)
        ctx = sr.capture_stills_context(None, state)  # type: ignore[arg-type]
        assert ctx is not None
        return ctx

    def test_rescue_filled_fields_are_not_references(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from amane.aggregate.models import AggregatedMetadata

        result = AggregatedMetadata(number=NUMBER, title="兜底站补的标题", release="2018-08-19", runtime=148)
        ctx = self._capture(monkeypatch, result, {"title": ["wayback_dmm"]})
        (view,) = ctx.references
        assert view.title_core == ""  # 标题是兜底站补的, 不当参照
        assert view.runtime == 148 and view.dates  # 其余已定值照常

    def test_everything_from_rescue_leaves_no_reference(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from amane.aggregate.models import AggregatedMetadata

        result = AggregatedMetadata(number=NUMBER, title="t", release="2018-08-19", runtime=148)
        ctx = self._capture(monkeypatch, result, {"title": ["a"], "release": ["a"], "runtime": ["a"]})
        assert ctx.references == ()

    def test_untouched_when_no_rescue_fields(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from amane.aggregate.models import AggregatedMetadata

        result = AggregatedMetadata(number=NUMBER, title="標題", runtime=148)
        ctx = self._capture(monkeypatch, result, {})
        assert ctx.references[0].title_core != ""
