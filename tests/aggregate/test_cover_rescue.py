"""(fork) 封面兜底回合 (``aggregate/cover_rescue``): 来源挑选、只比女优的身份核对 (``rescue.ACTOR_MATCH_SOURCES``)、逐站重试与留痕.

重新物化由假的 ``retry`` 代替 (真物化的整条链见 ``tests/handlers/test_scrape_cover.py``).
"""

from __future__ import annotations

from collections import defaultdict

import pytest

from amane.aggregate import aggregate
from amane.aggregate.cover_rescue import COVER_GONE_TRIGGER, PORTRAIT_ONLY, cover_sources, rescue_cover
from amane.aggregate.identity import Dimension, build_views
from amane.aggregate.models import AggregateResult
from amane.aggregate.rescue import RESCUE_MARK, RescueReason, judge_rescue
from amane.aggregate.stale import IDENTITY_MARK, identity_mark
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.enums import MetadataField
from tests.aggregate.test_engine import MockCrawler

NUMBER = "TST-123"
GONE = "https://pics.dmm.co.jp/mono/movie/adult/tst123/tst123pl.jpg"
COVER = "https://cover.example.test/storage/cover/1/101.jpg"
OTHER = "https://other.example.test/tst123/cover.jpg"
JPTT = "jptt"
THUMB = frozenset({MetadataField.THUMB_URLS})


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


def _cover_only(actors: list[str], thumbs: list[str] | None = None) -> MediaMetadata:
    return MediaMetadata(number=NUMBER, actors=actors, thumb_urls=[COVER] if thumbs is None else thumbs)  # type: ignore[arg-type]


async def _result() -> AggregateResult:
    main = {"dmm": MockCrawler(_film(thumb_urls=[GONE])), "javbus": MockCrawler(_film())}
    return await aggregate(SearchQuery(NUMBER), main, defaultdict(lambda: list(main)))  # type: ignore[arg-type]


class Retry:
    """假的重新物化: ``ok`` 里的地址下得到; 记下每次交来的 (站键, 地址)."""

    def __init__(self, ok: set[str]) -> None:
        self.ok = ok
        self.calls: list[tuple[str, list[str]]] = []

    async def __call__(self, key: str, urls: list[str]) -> bool:
        self.calls.append((key, urls))
        return any(u in self.ok for u in urls)


@pytest.mark.parametrize(
    ("site", "actors", "accepted", "reason"),
    [
        (JPTT, ["試験花子"], True, None),  # 番号已由爬虫核对, 女优一致就够
        (JPTT, ["別人"], False, RescueReason.CONFLICT),
        (JPTT, [], False, RescueReason.NO_REFERENCE),  # 一个可比的维度都没有
        ("javdatabase", ["試験花子"], False, RescueReason.UNSURE),  # 别的兜底站仍要两个维度
    ],
)
def test_actor_match_sources_need_only_agreeing_actors(
    site: str, actors: list[str], accepted: bool, reason: RescueReason | None
) -> None:
    refs = build_views([("dmm", _film()), ("javbus", _film())])
    verdict = judge_rescue(site, _cover_only(actors), refs)
    assert verdict.accepted is accepted
    assert verdict.reason == reason
    if accepted:
        assert verdict.agree == (Dimension.ACTORS,)


def test_actor_match_source_without_actors_in_references_is_unsure() -> None:
    refs = build_views([("dmm", _film(actors=[])), ("javbus", _film(actors=[]))])
    verdict = judge_rescue(JPTT, _cover_only(["試験花子"]), refs)
    assert not verdict.accepted


@pytest.mark.parametrize(
    ("rescue_sites", "fields", "on_demand", "expected"),
    [
        # 兜底站按路由顺序, 不补封面的不算; 按需站排最后
        (
            ["avwiki", "javdatabase", JPTT, "javdb"],
            {"avwiki": frozenset({MetadataField.ACTORS}), "javdatabase": THUMB, JPTT: THUMB, "javdb": THUMB},
            {"javdb"},
            ["javdatabase", JPTT, "javdb"],
        ),
        (["javdb", JPTT], {JPTT: THUMB, "javdb": THUMB}, {"javdb"}, [JPTT, "javdb"]),
        ([JPTT], {}, set(), []),  # 字段黑名单 / 锁定字段减掉了封面
        (["javbus"], {"javbus": THUMB}, set(), []),  # 主路由的站不在本回合
        ([], {}, set(), []),
    ],
)
def test_cover_sources(
    rescue_sites: list[str], fields: dict[str, frozenset[MetadataField]], on_demand: set[str], expected: list[str]
) -> None:
    rescue_ids = {"avwiki", "javdatabase", JPTT}
    assert cover_sources(rescue_sites, fields, rescue_ids=rescue_ids, on_demand=on_demand) == expected


@pytest.mark.asyncio
async def test_accepted_cover_goes_first_and_is_traced() -> None:
    result = await _result()
    jptt = MockCrawler(_cover_only(["試験花子"]))
    retry = Retry({COVER})

    outcome = await rescue_cover(SearchQuery(NUMBER), {JPTT: jptt}, result, sites=[JPTT], attempted=[GONE], retry=retry)  # type: ignore[dict-item]

    assert outcome.winner == JPTT
    assert retry.calls == [(JPTT, [COVER])]
    assert result.metadata.thumb_urls == [COVER, GONE]
    assert result.metadata.item_sources["thumb_urls"][COVER] == JPTT
    assert result.raw[JPTT][RESCUE_MARK] is True
    assert JPTT in result.rescue_accepted
    report = next(r for r in result.rescue_report if r["key"] == JPTT)
    assert report["status"] == "accepted" and report["fields"] == ["thumb_urls"]
    assert COVER_GONE_TRIGGER in report["triggers"]


@pytest.mark.asyncio
async def test_conflicting_source_is_discarded_and_the_next_one_tried() -> None:
    result = await _result()
    wrong = MockCrawler(_cover_only(["別人"], [OTHER]))
    jptt = MockCrawler(_cover_only(["試験花子"]))
    retry = Retry({COVER, OTHER})

    outcome = await rescue_cover(
        SearchQuery(NUMBER),
        {"javdatabase": wrong, JPTT: jptt},  # type: ignore[dict-item]
        result,
        sites=["javdatabase", JPTT],
        attempted=[GONE],
        retry=retry,
    )

    assert outcome.winner == JPTT
    assert retry.calls == [(JPTT, [COVER])]  # 没过核对的站的地址不拿去下
    assert "javdatabase" in result.identity_raw
    assert any(r["key"] == "javdatabase" and r["status"] == "discarded" for r in result.rescue_report)


@pytest.mark.parametrize(
    ("thumbs", "ok", "calls"),
    [
        ([GONE], set(), 0),  # 只给了已试过的地址: 不重新物化
        ([COVER], set(), 1),  # 下不到: 封面候选不变
    ],
)
@pytest.mark.asyncio
async def test_nothing_new_or_nothing_downloaded_keeps_the_field(thumbs: list[str], ok: set[str], calls: int) -> None:
    result = await _result()
    retry = Retry(ok)

    outcome = await rescue_cover(
        SearchQuery(NUMBER),
        {JPTT: MockCrawler(_cover_only(["試験花子"], thumbs))},  # type: ignore[dict-item]
        result,
        sites=[JPTT],
        attempted=[GONE],
        retry=retry,
    )

    assert outcome.winner is None
    assert len(retry.calls) == calls
    assert result.metadata.thumb_urls == [GONE]
    assert JPTT not in result.rescue_accepted


@pytest.mark.asyncio
async def test_no_comparable_reference_skips_the_round() -> None:
    result = await _result()
    result.stills_context = None
    jptt = MockCrawler(_cover_only(["試験花子"]))

    outcome = await rescue_cover(
        SearchQuery(NUMBER), {JPTT: jptt}, result, sites=[JPTT], attempted=[GONE], retry=Retry({COVER})
    )  # type: ignore[dict-item]

    assert outcome.winner is None and jptt.fetch_calls == []
    assert any(r["key"] == JPTT and r["reason"] == "no_reference" for r in result.rescue_report)


def _stored(actors: list[str], **marks: object) -> dict[str, object]:
    return {**_cover_only(actors).model_dump(), **marks}


@pytest.mark.parametrize(
    ("snapshots", "winner"),
    [
        ({JPTT: _stored(["試験花子"])}, JPTT),  # 库里的快照照常过核对: 用它, 不请求
        ({}, None),  # 库里没有快照: 不请求, 也不记报告
        ({JPTT: _stored(["別人"])}, None),  # 按这次的参照对不上: 不用, 也不改标记
        (
            {
                JPTT: _stored(
                    ["試験花子"], **{IDENTITY_MARK: identity_mark("excluded", "2026-01-01T00:00:00+00:00", {})}
                )
            },
            None,
        ),
    ],
)
@pytest.mark.asyncio
async def test_stored_only_site_reads_its_snapshot_without_request(
    snapshots: dict[str, dict], winner: str | None
) -> None:
    result = await _result()
    jptt = MockCrawler(_cover_only(["試験花子"]))
    excluded_before = list(result.excluded_sources)

    outcome = await rescue_cover(
        SearchQuery(NUMBER),
        {JPTT: jptt},  # type: ignore[dict-item]
        result,
        sites=[JPTT],
        snapshots=snapshots,
        attempted=[GONE],
        retry=Retry({COVER}),
        stored_only={JPTT},
    )

    assert jptt.fetch_calls == []
    assert outcome.winner == winner
    assert outcome.observations == [] and outcome.attempts == []
    reports = [r for r in result.rescue_report if r["key"] == JPTT]
    if winner is None:
        assert reports == []
        assert result.metadata.thumb_urls == [GONE]
        assert JPTT not in result.identity_raw and result.excluded_sources == excluded_before
        return
    assert result.metadata.thumb_urls == [COVER, GONE]
    assert result.raw[JPTT][RESCUE_MARK] is True
    assert [r["status"] for r in reports] == ["accepted"]


@pytest.mark.parametrize(
    ("answers", "winner"),
    [
        ({"avwiki": PORTRAIT_ONLY, JPTT: True}, JPTT),  # 后面的站有横版封套: 用它
        ({"avwiki": PORTRAIT_ONLY, JPTT: False}, "avwiki"),  # 都没有: 用第一个给出大竖图的
        ({"avwiki": PORTRAIT_ONLY, JPTT: PORTRAIT_ONLY}, "avwiki"),
    ],
)
@pytest.mark.asyncio
async def test_portrait_only_source_is_used_when_no_jacket_turns_up(
    answers: dict[str, bool | str], winner: str
) -> None:
    result = await _result()

    async def retry(key: str, urls: list[str]) -> bool | str:
        return answers[key]

    outcome = await rescue_cover(
        SearchQuery(NUMBER),
        {
            "avwiki": MockCrawler(_film(thumb_urls=[OTHER])),
            JPTT: MockCrawler(_cover_only(["試験花子"])),
        },  # type: ignore[dict-item]
        result,
        sites=["avwiki", JPTT],
        attempted=[GONE],
        retry=retry,
    )

    assert outcome.winner == winner
    assert result.rescue_accepted == [winner]
    won = OTHER if winner == "avwiki" else COVER
    assert result.metadata.thumb_urls == [won, GONE]
