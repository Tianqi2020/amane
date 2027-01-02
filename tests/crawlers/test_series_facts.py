"""(fork) 系列清单作品按商品编号从官方资料库补资料."""

from datetime import date

import pytest

from amane.crawlers.r18dev.models import R18Product
from amane.crawlers.series_facts import WorkKey, dmm_page_runtime, sort_release, work_facts


def _row(
    cid: str, day: str | None, service: str = "digital", *, dvd: str | None = None, runtime: int | None = None, cast=()
):
    return R18Product(
        content_id=cid,
        dvd_id=dvd,
        service_code=service,
        release_date=date.fromisoformat(day) if day else None,
        runtime_mins=runtime,
        actresses=list(cast),
    )


def test_fills_from_other_rows_of_the_same_product() -> None:
    rows = [
        _row("1abc00001", "2015-02-01", runtime=137, cast=["甲野花子"]),
        _row("1abc001", "2015-03-01", "mono", dvd="ABC-001", runtime=135),
    ]
    [fact] = work_facts([WorkKey(1, "1abc00001", "ABC-001", None)], rows)
    assert (fact.release, fact.official_release, fact.runtime_mins) == ("2015-02-01", "2015-03-01", 137)
    assert fact.actors == ["甲野花子"]


def test_reissued_listing_gets_the_original_release_for_sorting() -> None:
    """清单日期是同号再上架的 (比官方实体日晚得多): 按官方实体日排."""
    rows = [_row("1abc00001", "2024-02-20"), _row("1abc001", "2011-03-01", "mono", dvd="ABC-001")]
    [fact] = work_facts([WorkKey(1, "1abc00001", "ABC-001", "2024-02-20")], rows)
    assert fact.official_release == "2011-03-01"
    assert sort_release("2024-02-20", fact.official_release) == "2011-03-01"
    assert sort_release("2011-01-01", "2011-03-01") == "2011-01-01"  # 差得不远: 仍按清单日期


def test_main_work_and_version_works_do_not_share_dates() -> None:
    """(VDD-068 / VDD-018DOD) 正片不取后来版本行的日期, 版本作品也不取正片的."""
    rows = [
        _row("24abc00001", "2012-03-15", dvd="ABC-001"),
        _row("24abc001dod", "2020-09-15", "mono", dvd="ABC-001"),
    ]
    main, dod = work_facts(
        [WorkKey(1, "24abc00001", "ABC-001", "2012-03-15"), WorkKey(2, "24abc001dod", "ABC-001DOD", "2017-12-05")],
        rows,
    )
    assert (main.release, main.official_release) == ("2012-03-15", None)
    assert (dod.release, dod.official_release) == ("2020-09-15", "2020-09-15")
    ai = [_row("1abc00001ai", "2024-02-20"), _row("1abc001", "2011-03-01", "mono", dvd="ABC-001")]
    [fact] = work_facts([WorkKey(3, "1abc00001ai", "ABC-001", "2024-02-20")], ai)
    assert fact.official_release is None


def test_main_work_takes_a_same_period_suffixed_disc() -> None:
    """(RCT-203) 正片没有不带后缀的实体行时, 与配信同期的带后缀实体行就是它的碟; 后来的再版不算."""
    rows = [
        _row("1abc00001", "2010-04-06"),
        _row("1abc001re", "2010-04-06", "mono"),
        _row("1abc001redod", "2019-05-29", "mono"),
    ]
    [fact] = work_facts([WorkKey(1, "1abc00001", "ABC-001", "2010-04-06")], rows)
    assert fact.official_release == "2010-04-06"


@pytest.mark.parametrize(
    ("cid", "rows", "official"),
    [
        # r 归正片
        ("55abc00001r", [("55abc00001", "2018-01-26", "mono"), ("55abc00001r", "2018-01-26", "rental")], "2018-01-26"),
        # bodr 归 bod 的实体行, 不取正片的 (AMBI108BOD)
        (
            "h_237abc001bodr",
            [
                ("h_237abc001", "2020-02-01", "mono"),
                ("h_237abc001bod", "2021-03-25", "mono"),
                ("h_237abc001bodr", "2021-07-07", "rental"),
            ],
            "2021-03-25",
        ),
        # sobodr 同样归 bod
        (
            "1abc001sobodr",
            [
                ("1abc001", "2021-06-07", "mono"),
                ("1abc001bod", "2021-06-08", "mono"),
                ("1abc001sobodr", "2021-10-20", "rental"),
            ],
            "2021-06-08",
        ),
        # bod 版没有实体行: 只认租赁版自己的行 (算不出)
        ("1abc001bodr", [("1abc001", "2021-06-07", "mono"), ("1abc001bodr", "2021-10-20", "rental")], None),
        # z 不是版本后缀: 取不带后缀的实体行 (SDJS-240)
        ("1abc00001z", [("1abc001", "2024-05-09", "mono"), ("1abc00001z", "2025-05-27", "digital")], "2024-05-09"),
    ],
)
def test_rental_and_plain_suffix_take_the_sale_version_disc(
    cid: str, rows: list[tuple[str, str, str]], official: str | None
) -> None:
    listed = max(day for _, day, _ in rows)  # 清单日期与最晚的一行同天
    [fact] = work_facts([WorkKey(1, cid, "ABC-001", listed)], [_row(c, d, s) for c, d, s in rows])
    assert fact.official_release == official


def test_suffixed_disc_is_not_taken_when_plain_rows_have_no_date() -> None:
    rows = [_row("1abc00001", None), _row("1abc001redod", "2019-05-29", "mono")]
    [fact] = work_facts([WorkKey(1, "1abc00001", "ABC-001", "2010-04-06")], rows)
    assert fact.official_release is None


def test_other_makers_work_with_the_same_number_is_not_mixed_in() -> None:
    rows = [
        _row("436abc00001", "2014-06-06", dvd="ABC-001", runtime=193),
        _row("118abc001", "2024-02-02", "mono", dvd="ABC-001", runtime=125),
    ]
    [fact] = work_facts([WorkKey(1, "118abc001", "ABC-001", None)], rows)
    assert (fact.release, fact.runtime_mins) == ("2024-02-02", 125)
    assert work_facts([WorkKey(2, None, "ABC-001", None)], rows) == []  # 没有商品编号又对得上两个: 不认


def test_version_entry_does_not_borrow_the_original_runtime() -> None:
    """(fork) 再贩条目在镜像里没有自己编号的行: 片长留空, 不取原片的."""
    rows = [_row("1abc00001", "2015-02-01", dvd="ABC-001", runtime=177)]
    [fact] = work_facts([WorkKey(1, "1abc00001re", "ABC-001", None)], rows)
    assert fact.runtime_mins is None


@pytest.mark.parametrize(
    ("url", "mins", "expected"),
    [
        pytest.param("https://video.dmm.co.jp/av/content/?id=1abc00001rejo01", 118, 118, id="本编号的页"),
        pytest.param(
            "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=1abc00001rejo01/", 118, 118, id="旧式配信网址"
        ),
        pytest.param("https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=1abc00001rejo01/", 120, None, id="DVD页不算"),
        pytest.param("https://www.dmm.co.jp/rental/ppr/-/detail/=/cid=1abc00001rejo01/", 120, None, id="租赁页不算"),
        pytest.param("https://video.dmm.co.jp/av/list/?id=1abc00001rejo01", 118, None, id="列表页不算"),
        pytest.param("https://video.dmm.co.jp/av/content/?id=1abc00001", 177, None, id="原片的页不算"),
        pytest.param("https://video.dmm.co.jp/av/content/?id=1abc00001rejo01", None, None, id="页上没有片长"),
    ],
)
def test_dmm_page_runtime(url: str, mins: int | None, expected: int | None) -> None:
    """(fork, Q534, A-14, R-17) 只认同一商品编号的 DMM 配信详情页片长: 老片的 DVD 页与配信共用商品编号, 片长是 DVD 的标称值."""
    assert dmm_page_runtime("1abc00001rejo01", [(url, {"runtime": mins})]) == expected
