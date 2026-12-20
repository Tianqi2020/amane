"""同号撞车 / 图文混刮的后续: 同号多部未定转身份待审、第二段同口径、DMM 家族 cid 对不上要核对、硬冲突站的图不进候选表."""

import pytest

from amane.aggregate import aggregate, compile_priority
from amane.aggregate.identity import (
    build_views,
    image_barred_sites,
    judge_sites,
    same_family,
    unverified_authorities,
)
from amane.crawlers.models import FileDuration, MediaMetadata, SearchQuery
from amane.crawlers.same_number import Candidate, report_undecided, undecided_scope
from amane.enums import SiteName
from amane.handlers.identity import source_identity_finding


def _meta(**kw: object) -> MediaMetadata:
    base: dict[str, object] = {"number": "ABF-076"}
    base.update(kw)
    return MediaMetadata(**base)  # type: ignore[arg-type]


def test_undecided_becomes_an_identity_review_with_the_candidates_listed() -> None:
    fd = FileDuration(125.5 * 60, 10.0, 5.0)
    with undecided_scope() as notes:
        report_undecided(
            "dmm",
            [
                Candidate("a", 120, detail="bug00023 / 奉行 / 2008-03-01 / 120 分 / 甲"),
                Candidate("b", 131, detail="h_918bug023 / ゴールドバグ / 2018-12-21 / 131 分 / 乙"),
            ],
            fd,
        )
    finding = source_identity_finding(notes, 125.5 * 60)
    assert finding is not None
    assert "同一个番号有多部不同的片" in finding.reason
    online = [row["online"] for row in finding.differences]
    assert any("h_918bug023" in o and "131 分" in o for o in online) and any("bug00023" in o for o in online)
    assert all("125.5" in row["nfo"] for row in finding.differences)


def test_report_outside_a_scope_is_ignored() -> None:
    report_undecided("dmm", [Candidate("a", 120)], None)  # 不抛, 也不留痕


_DMM = {
    "title": "",
    "release": "2019-05-01",
    "runtime": 85,
    "source_url": "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=abf00076/",
}


def test_dmm_family_with_different_cid_is_not_the_same_source() -> None:
    a, b = build_views(
        [
            ("dmm", _meta(**_DMM)),
            (
                "r18dev",
                _meta(
                    **{
                        **_DMM,
                        "release": "2014-02-01",
                        "source_url": "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=1abf00076/",
                    }
                ),
            ),
        ]
    )
    assert not same_family(a, b)
    # cid 相同 (或取不出) 才免于核对
    c, d = build_views([("dmm", _meta(**_DMM)), ("r18dev", _meta(**_DMM))])
    assert same_family(c, d)


def test_old_r18dev_cid_is_checked_like_any_other_site() -> None:
    """ABF-076: r18dev 返回 2014 年旧 ABF 的另一个 cid, 日期差几年: 不再因同属 dmm 家族而免核对."""
    views = build_views(
        [
            ("dmm", _meta(**_DMM)),
            (
                "r18dev",
                _meta(
                    **{
                        **_DMM,
                        "release": "2014-02-01",
                        "runtime": 85,
                        "source_url": "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=1abf00076/",
                    }
                ),
            ),
        ]
    )
    judgement = judge_sites(views)
    assert "r18dev" not in judgement.main  # 与锚不同源, 又没有两项印证
    assert "r18dev" in judgement.demoted


def test_second_phase_authority_needs_corroboration_too() -> None:
    main = build_views([("dmm", _meta(title="", release="2019-05-01", runtime=85))])
    new_unsure = build_views([("mgstage", _meta(number="459ABF-076", title="", release="2019-08-21", runtime=79))])
    assert set(unverified_authorities(new_unsure, main)) == {"mgstage"}
    new_ok = build_views([("mgstage", _meta(title="", release="2019-05-10", runtime=85))])
    assert unverified_authorities(new_ok, main) == {}
    # 前缀不同, 只有日期与片长一致: 仍不收; 加上演员印证就收
    prefixed = build_views([("mgstage", _meta(number="459ABF-076", title="", release="2019-05-10", runtime=85))])
    assert set(unverified_authorities(prefixed, main)) == {"mgstage"}
    main_a = build_views([("dmm", _meta(title="", release="2019-05-01", runtime=85, actors=["試験花子"]))])
    prefixed_a = build_views(
        [("mgstage", _meta(number="459ABF-076", title="", release="2019-05-10", runtime=85, actors=["試験花子"]))]
    )
    assert unverified_authorities(prefixed_a, main_a) == {}


def test_non_authority_with_a_hard_conflict_and_no_support_is_image_barred() -> None:
    main = build_views([("dmm", _meta(title="", release="2019-05-01", runtime=85))])
    other = build_views([("javbus", _meta(title="", release="2015-01-01"))])
    assert set(image_barred_sites(other, main)) == {"javbus"}
    fine = build_views([("javbus", _meta(title="", release="2019-05-10", runtime=85))])
    assert image_barred_sites(fine, main) == {}
    quiet = build_views([("javbus", _meta(title=""))])  # 没有可比的维度: 不算硬冲突
    assert image_barred_sites(quiet, main) == {}


class _Crawler:
    def __init__(self, result: MediaMetadata) -> None:
        self._result = result

    async def fetch(self, query: SearchQuery, options: object = None) -> MediaMetadata:
        return self._result


@pytest.mark.asyncio
async def test_images_of_a_conflicting_unsupported_site_stay_out_of_the_candidates_but_text_stays() -> None:
    dmm = _meta(
        title="",
        release="2019-05-01",
        runtime=85,
        poster_urls=["http://dmm/ps.jpg"],
        thumb_urls=["http://dmm/pl.jpg"],
        extrafanart=["http://dmm/e1.jpg"],
    )
    javbus = _meta(
        title="",
        release="2015-01-01",
        runtime=85,  # 片长正面一致 (同一片): 日期冲突只让它的图片出局, 文字照常
        plot="javbus 的简介",
        poster_urls=["http://bus/big.jpg"],
        thumb_urls=["http://bus/bigl.jpg"],
        extrafanart=["http://bus/e1.jpg"],
    )
    result = await aggregate(
        SearchQuery("ABF-076"),
        {str(SiteName.DMM): _Crawler(dmm), str(SiteName.JAVBUS): _Crawler(javbus)},
        compile_priority([SiteName.DMM, SiteName.JAVBUS], {}),
    )
    assert result.metadata.poster_urls == ["http://dmm/ps.jpg"]
    assert result.metadata.thumb_urls == ["http://dmm/pl.jpg"]
    assert list(result.metadata.extrafanart_urls) == ["dmm"]
    assert result.metadata.plot == "javbus 的简介"  # 文字字段照常
