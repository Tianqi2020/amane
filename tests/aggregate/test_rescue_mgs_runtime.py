"""片长对不上文件时请 MGS 存档旧页 (wayback_mgstage) 核对配信版片长; 对上就改取它并记 mgs_edition, 其余情况不请求."""

from collections import defaultdict

import pytest

from amane.aggregate import aggregate
from amane.aggregate.identity import Dimension, FileWitness, PairComparison, build_views, corroborated
from amane.aggregate.rescue import RescueReason, RescueTrigger, judge_rescue, runtime_unmatched
from amane.crawlers.models import FileDuration, FilmActor, MediaMetadata, SearchQuery
from tests.aggregate.test_engine import MockCrawler

DMM, MGS, WBM = "dmm", "mgstage", "wayback_mgstage"
NUMBER = "ABP-999"
FILE_261 = FileDuration(seconds=261 * 60, tolerance_percent=10.0, tolerance_minutes=5.0)


def _film(runtime: int, **kw: object) -> MediaMetadata:
    base: dict[str, object] = {
        "number": NUMBER,
        "title": "朝の散歩と夏の約束",
        "release": "2017-02-17",
        "runtime": runtime,
        "actors": ["試験花子"],
    }
    base.update(kw)
    return MediaMetadata(**base)  # type: ignore[arg-type]


def _dmm() -> MediaMetadata:
    return _film(
        224,
        plot="あらすじ",
        poster_urls=["http://dmm/p.jpg"],
        thumb_urls=["http://dmm/t.jpg"],
        extrafanart=["http://dmm/e1.jpg"],
        studio="テストメーカー",
        publisher="テストレーベル",
        series="テストシリーズ",
        directors=["監督"],
        tags=["ドラマ"],
    )


async def _run(
    crawlers: dict, *, number: str = NUMBER, duration: FileDuration | None = FILE_261, route: list[str] | None = None
):
    return await aggregate(
        SearchQuery(number),
        crawlers,
        defaultdict(lambda: list(route or [DMM, MGS])),
        rescue_sites=frozenset({WBM}),
        witness=FileWitness(view=None, file_duration=duration),
    )


class TestRuntimeUnmatched:
    @pytest.mark.parametrize(
        ("number", "duration", "runtimes", "expected"),
        [
            (NUMBER, FILE_261, {DMM: 224}, True),  # 片长对不上、MGS 厂牌、没有 MGS 结果
            (NUMBER, FILE_261, {DMM: 224, MGS: None}, False),  # mgstage 页在 (只是没写片长): 也不查存档
            (NUMBER, FILE_261, {DMM: 260}, False),  # 与文件对得上
            (NUMBER, FILE_261, {DMM: 224, MGS: 300}, False),  # mgstage 有结果 (对不上): 不必查存档
            (NUMBER, FILE_261, {DMM: 224, WBM: 300}, False),
            ("DUMMYX-1", FILE_261, {DMM: 224}, False),  # 不属于 MGS 厂牌
            (NUMBER, None, {DMM: 224}, False),  # 没有文件时长
            (NUMBER, FILE_261, {}, False),  # 一个来源也没给片长: 走普通的缺字段触发
            (NUMBER, FILE_261, {DMM: None}, False),
        ],
    )
    def test_condition(self, number: str, duration: FileDuration | None, runtimes: dict, expected: bool) -> None:
        mgs_sites = {MGS, WBM}
        # mgstage 站在 runtimes 里表示有它的结果; 值为 None 时只是没有片长.
        assert runtime_unmatched(number, duration, runtimes, mgs_sites) is expected

    def test_mgs_runtime_mismatch_alone_still_counts_as_corroborated_pair(self) -> None:
        """PR 267 的印证规则不变: 两项一致含演员、唯一冲突是片长 (MGS 配信版比 DVD 长) 仍算印证; 同时再多冲突一项不算."""
        D = Dimension
        assert corroborated(PairComparison("dmm", WBM, (D.ACTORS, D.DATE), (D.RUNTIME,)))
        assert corroborated(PairComparison("dmm", WBM, (D.DATE, D.TITLE, D.ACTORS), (D.RUNTIME,)))
        assert not corroborated(PairComparison("dmm", WBM, (D.ACTORS, D.DATE), (D.RUNTIME, D.TITLE)))


class TestJudge:
    def _refs(self, runtime: int = 224):
        return build_views([(DMM, _film(runtime))])

    @pytest.mark.parametrize(
        ("site", "meta", "duration", "accepted"),
        [
            (WBM, _film(260), FILE_261, True),  # 只有片长冲突、片长对上文件: 放行
            (WBM, _film(260), None, False),  # 没有文件时长: 不放行
            (WBM, _film(300), FILE_261, False),  # 片长也对不上文件
            (WBM, _film(260, release="2012-01-01"), FILE_261, False),  # 片长之外还有冲突
            (WBM, _film(260, actors=["別人"]), FILE_261, False),
            ("wayback_dmm", _film(260), FILE_261, False),  # 别的存档站不适用
        ],
    )
    def test_runtime_only_conflict(
        self, site: str, meta: MediaMetadata, duration: FileDuration | None, accepted: bool
    ) -> None:
        verdict = judge_rescue(site, meta, self._refs(), file_duration=duration)
        assert verdict.accepted is accepted
        if not accepted:
            assert verdict.reason in (RescueReason.CONFLICT, RescueReason.UNSURE)


class TestEngine:
    @pytest.mark.asyncio
    async def test_archived_mgs_page_fills_an_empty_plot_but_not_other_fields(self) -> None:
        """(fork) 别的站都没有简介时, 这页 (文件对应的 MGS 配信版商品页) 补简介, 不再留给旧 NFO; 有简介时不动."""
        without_plot = _dmm().model_copy(update={"plot": None})
        archived = _film(260, plot="MGS 配信版のあらすじ", thumb_urls=["http://wb/t.jpg"], series="別シリーズ")
        result = await _run({DMM: MockCrawler(without_plot), MGS: MockCrawler(None), WBM: MockCrawler(archived)})
        assert result.metadata.plot == "MGS 配信版のあらすじ"
        assert result.metadata.field_sources["plot"] == WBM
        assert result.metadata.series == "テストシリーズ" and result.metadata.thumb_urls == ["http://dmm/t.jpg"]
        kept = await _run({DMM: MockCrawler(_dmm()), MGS: MockCrawler(None), WBM: MockCrawler(archived)})
        assert kept.metadata.plot == "あらすじ" and kept.metadata.field_sources["plot"] == DMM

    @pytest.mark.asyncio
    async def test_archived_mgs_runtime_matching_file_is_adopted_and_marked(self) -> None:
        archived = MockCrawler(_film(260, thumb_urls=["http://wb/t.jpg"]))
        result = await _run({DMM: MockCrawler(_dmm()), MGS: MockCrawler(None), WBM: archived})
        assert archived.fetch_calls == [NUMBER]
        assert result.metadata.runtime == 260  # 文件就是 MGS 配信版: 取对上的那个
        assert result.metadata.field_sources["runtime"] == WBM
        assert result.field_notes["runtime"] == [f"mgs_edition:{WBM}"]
        assert {r["site"]: r["status"] for r in result.rescue_report}[WBM] == "accepted"
        assert not result.identity_disputes and not result.excluded_sources
        assert result.metadata.thumb_urls == ["http://dmm/t.jpg"]  # 只补片长, 其它字段不动

    @pytest.mark.asyncio
    async def test_archived_runtime_not_matching_leaves_runtime_alone(self) -> None:
        archived = MockCrawler(_film(300))
        result = await _run({DMM: MockCrawler(_dmm()), MGS: MockCrawler(None), WBM: archived})
        assert archived.fetch_calls == [NUMBER]
        assert result.metadata.runtime == 224
        assert "runtime" not in result.field_notes

    @pytest.mark.asyncio
    async def test_live_mgstage_runtime_matching_file_is_chosen_without_archive(self) -> None:
        archived = MockCrawler(_film(260))
        result = await _run({DMM: MockCrawler(_dmm()), MGS: MockCrawler(_film(260)), WBM: archived})
        assert archived.fetch_calls == []  # mgstage 有结果: 不查存档
        assert result.metadata.runtime == 260
        assert result.metadata.field_sources["runtime"] == MGS
        assert result.field_notes["runtime"] == [f"mgs_edition:{MGS}"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("number", "duration", "dmm_runtime"),
        [
            ("DUMMYX-1", FILE_261, 224),  # 不属于 MGS 厂牌: 不去存档
            (NUMBER, None, 224),  # 没有文件时长: 没有可核对的
            (NUMBER, FILE_261, 260),  # DMM 片长就与文件对得上
        ],
    )
    async def test_no_archive_request_when_not_needed(
        self, number: str, duration: FileDuration | None, dmm_runtime: int
    ) -> None:
        archived = MockCrawler(_film(260, number=number))
        dmm = _dmm().model_copy(update={"runtime": dmm_runtime, "number": number})
        result = await _run(
            {DMM: MockCrawler(dmm), MGS: MockCrawler(None), WBM: archived}, number=number, duration=duration
        )
        assert archived.fetch_calls == []
        assert result.metadata.runtime == dmm_runtime
        assert RescueTrigger.RUNTIME_UNMATCHED not in {t for r in result.rescue_report for t in r.get("triggers") or []}

    @pytest.mark.asyncio
    async def test_archive_with_other_number_is_not_adopted(self) -> None:
        other = _film(260, actors=[FilmActor(name="別人")], title="全く別の作品", release="2012-01-01")
        result = await _run({DMM: MockCrawler(_dmm()), MGS: MockCrawler(None), WBM: MockCrawler(other)})
        assert result.metadata.runtime == 224  # 身份核对没过的不改片长
