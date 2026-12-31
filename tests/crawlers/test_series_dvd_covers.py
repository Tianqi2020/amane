"""系列作品的 DVD 封套候选: 同编号商品、清单里的同编号条目与原片, 以及不该乱配的情形."""

import pytest

from amane.crawlers.models import SeriesWork
from amane.crawlers.series_dvd_covers import dvd_cover_candidates

MONO = "https://pics.dmm.co.jp/mono/movie/adult"
DIGITAL = "https://pics.dmm.co.jp/digital/video"
TITLE = "これはテスト用に作った十分に長い作品のタイトルです"
OTHER = "まったく関係のない別の作品につけた長めのタイトルです"


def _mono(cid: str) -> str:
    return f"{MONO}/{cid}/{cid}pl.jpg"


def _digital(cid: str) -> str:
    return f"{DIGITAL}/{cid}/{cid}pl.jpg"


def _work(number: str, cid: str | None, title: str = TITLE, cover: str | None = None) -> SeriesWork:
    return SeriesWork(number=number, content_id=cid, title=title, cover_url=cover or (_digital(cid) if cid else None))


@pytest.mark.parametrize(
    ("cid", "expected"),
    [
        pytest.param("1abc00014ai", [_mono("1abc014"), _digital("1abc00014")], id="重制版取原版编号"),
        pytest.param("abc672sobodr", [_mono("abc672"), _digital("abc00672")], id="蓝光租赁版取普通版编号"),
        pytest.param("h_123abc00214", [_mono("h_123abc214"), _mono("h_123abc00214dod")], id="按需刻录 DVD"),
        pytest.param("1abc00004", [_mono("1abc004"), _mono("1abc004dod")], id="补零到三位"),
    ],
)
def test_same_product_covers(cid: str, expected: list[str]) -> None:
    got = dvd_cover_candidates([_work("ABC-1", cid)], {})["ABC-1"]
    assert [url for url in got if url in expected] == expected
    assert got[0] == expected[0]
    assert _digital(cid) not in got  # 自己已有的封面不重复列


@pytest.mark.parametrize("cid", [None, "", "not a cid", "12345"])
def test_unparsable_content_id_has_no_candidates(cid: str | None) -> None:
    assert dvd_cover_candidates([_work("ABC-1", cid)], {}) == {}


def test_listed_sibling_cover_is_a_candidate() -> None:
    """清单里另列的同编号商品直接用它自己的封面地址, 不靠拼."""
    listed = "https://img.example.com/abc214dod.jpg"
    works = [_work("ABC-214", "h_1abc00214"), _work("ABC-214DOD", "h_1abc00214dod", cover=listed)]
    assert listed in dvd_cover_candidates(works, {})["ABC-214"]


@pytest.mark.parametrize(
    ("number", "cid", "title", "origin_kind", "origin", "used"),
    [
        pytest.param("XYZ-101", "xyz00101", OTHER, "ABCS-263", "abcs00263", True, id="种类判定给的原片不看标题"),
        pytest.param("TKABC-938", "tkabc938", f"{TITLE} 特典付き", None, "abcs00938", True, id="特典版字母前缀被截短"),
        pytest.param("TKABC-938", "tkabc938", TITLE, "ABC-938", "abcs00938", True, id="记下的原片不在清单里时照推"),
        pytest.param("D1ABC-938", "d1abc938", f"{TITLE} 1枚目", None, "abcs00938", True, id="分盘版"),
        pytest.param("ABCS-93802", "abcs93802", f"{TITLE} 出演者", None, "abcs00938", True, id="分割版编号"),
        pytest.param("TKABC-938", "tkabc938", OTHER, None, "abcs00938", False, id="标题对不上不用"),
        pytest.param("ABCS-93802", "abcs93802", OTHER, None, "abcs00938", False, id="分割版标题对不上不用"),
        pytest.param("TKABC-938", "tkabc938", "短い題", None, "abcs00938", False, id="标题太短不用"),
        pytest.param("TKABC-938", "tkabc938", TITLE, None, "abcs00939", False, id="号码不同不用"),
        pytest.param("ABCS-93800", "abcs93800", TITLE, None, "abcs00938", False, id="分片序号从 1 起"),
    ],
)
def test_origin_covers(number: str, cid: str, title: str, origin_kind: str | None, origin: str, used: bool) -> None:
    works = [_work(number, cid, title), _work("ABCS-263" if "263" in origin else "ABCS-938", origin)]
    got = dvd_cover_candidates(works, {number: origin_kind}).get(number, [])
    assert (_mono(origin.replace("00", "", 1)) in got) is used
    assert (_digital(origin) in got) is used


def test_origin_listed_in_several_editions_is_one_product() -> None:
    works = [_work("TKABC-938", "tkabc938"), _work("ABCS-938", "abcs00938"), _work("ABCS-938BOD", "abcs938bod")]
    got = dvd_cover_candidates(works, {})["TKABC-938"]
    assert _mono("abcs938") in got and _digital("abcs938bod") in got


def test_ambiguous_origin_is_not_guessed() -> None:
    works = [
        _work("TKABC-938", "tkabc938"),
        _work("ABCS-938", "abcs00938"),
        _work("ABCX-938", "abcx00938"),
    ]
    got = dvd_cover_candidates(works, {})["TKABC-938"]
    assert got and not [url for url in got if "abcs" in url or "abcx" in url]


@pytest.mark.parametrize(
    ("cid", "expected"),
    [
        pytest.param("h_123abc214r", _mono("h_123abc214r"), id="租赁版"),
        pytest.param("h_123abc00214", None, id="配信编号没有同名通販目录"),
    ],
)
def test_own_goods_cover_when_the_source_gives_none(cid: str, expected: str | None) -> None:
    """来源没给封面的条目: 编号带后缀的试它自己的通販图, 排在同编号的普通版之后."""
    urls = dvd_cover_candidates([_work("ABC-214", cid)], {})["ABC-214"]
    assert urls[0] == _mono("h_123abc214")
    assert (expected in urls) if expected is not None else (_mono(cid) not in urls)


@pytest.mark.parametrize(
    ("cid", "other"),
    [
        pytest.param("abcs00123", "abcs00001", id="123 号不是 001 号的分段"),
        pytest.param("1abcs00938", "1abcs00009", id="938 号不是 009 号的分段"),
    ],
)
def test_zero_padded_content_id_is_not_a_split(cid: str, other: str) -> None:
    """(fork) 补零到 5 位的普通配信编号不当分割版."""
    works = [_work("ABCS-123", cid), _work("ABCS-001", other)]
    got = dvd_cover_candidates(works, {})["ABCS-123"]
    assert got and _digital(other) not in got
