"""(fork) 系列清单作品按商品编号从官方资料库补资料."""

from datetime import date

from amane.crawlers.r18dev.models import R18Product
from amane.crawlers.series_facts import WorkKey, sort_release, work_facts


def _row(cid: str, day: str, service: str = "digital", *, dvd: str | None = None, runtime: int | None = None, cast=()):
    return R18Product(
        content_id=cid,
        dvd_id=dvd,
        service_code=service,
        release_date=date.fromisoformat(day),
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


def test_other_makers_work_with_the_same_number_is_not_mixed_in() -> None:
    rows = [
        _row("436abc00001", "2014-06-06", dvd="ABC-001", runtime=193),
        _row("118abc001", "2024-02-02", "mono", dvd="ABC-001", runtime=125),
    ]
    [fact] = work_facts([WorkKey(1, "118abc001", "ABC-001", None)], rows)
    assert (fact.release, fact.runtime_mins) == ("2024-02-02", 125)
    assert work_facts([WorkKey(2, None, "ABC-001", None)], rows) == []  # 没有商品编号又对得上两个: 不认
