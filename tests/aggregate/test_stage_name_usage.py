"""(fork) 现名按单人作品上各名字的使用时间定 (清单 B-07): 不重叠取最新, 重叠不改名."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from amane.aggregate import latest_stage_name
from amane.aggregate.film_name_credits import NameCredit, film_credit
from amane.aggregate.latest_stage_name import (
    decide_current_name,
    lone_overlap_work,
    name_usage,
    overlapping_periods,
    settle_current_name,
)
from amane.aggregate.reissue_works import WorkIndex
from amane.crawlers.actor import ActorMetadata
from amane.crawlers.actor.avbase_credits import WorkRecord, is_solo_work

OLD, NEW = "架空旧名", "架空新名"


@pytest.fixture(autouse=True)
def _second_source_given(monkeypatch: pytest.MonkeyPatch) -> None:
    """本文件只看各名字的使用时间怎么比; 换主名要两个独立来源另有用例 (``test_latest_stage_name.py``)."""
    monkeypatch.setattr(latest_stage_name, "second_source_missing", lambda *args: None)


def _pages(solo: dict[str, list[list[str]]]) -> dict[str, ActorMetadata]:
    """avbase 页 (没给 ``current_name``) 加一个记着两个名字的别站页面."""
    return {
        "avbase": ActorMetadata(name=OLD, solo_credits=solo),
        "minnano": ActorMetadata(name=OLD, aliases=[NEW]),
    }


def test_names_used_at_separate_times_take_the_newest_without_current_name() -> None:
    pages = _pages({OLD: [["2022-04-01", "ZZA-001"]], NEW: [["2026-05-01", "ZZA-002"]]})
    decided = settle_current_name(pages, None, OLD)
    assert decided is not None and decided.name == NEW
    assert "ZZA-002" in decided.basis and "ZZA-001" in decided.basis


def test_a_name_used_again_much_later_is_not_an_overlap() -> None:
    solo = {
        OLD: [["2021-01-01", "ZZA-001"], ["2026-05-01", "ZZA-003"]],
        NEW: [["2023-01-01", "ZZA-002"]],
    }
    assert not overlapping_periods(name_usage(_pages(solo), None, NEW))
    decided = decide_current_name(_pages(solo), None, NEW)
    assert decided is not None and decided.name == OLD


def test_overlapping_times_keep_the_name() -> None:
    solo = {
        OLD: [["2024-01-01", "ZZA-001"], ["2024-09-01", "ZZA-003"]],
        NEW: [["2024-05-01", "ZZA-002"], ["2024-06-01", "ZZA-004"]],
    }
    assert len(overlapping_periods(name_usage(_pages(solo), None, OLD))) == 1
    assert settle_current_name(_pages(solo), None, OLD) is None


@pytest.mark.parametrize(
    ("others", "lone"),
    [
        pytest.param({NEW: [["2024-05-01", "ZZA-002"]]}, "ZZA-002", id="一部单独作品"),
        pytest.param({NEW: [["2024-05-01", "ZZA-002"], ["2024-06-01", "ZZA-004"]]}, None, id="同一个名字两部"),
        pytest.param(
            {NEW: [["2024-05-01", "ZZA-002"]], "清水美鈴": [["2024-06-01", "ZZA-004"]]}, None, id="两个名字各一部"
        ),
    ],
)
def test_an_overlap_made_by_one_lone_work_is_passed_over(others: dict[str, list[list[str]]], lone: str | None) -> None:
    pages = _pages({OLD: [["2024-01-01", "ZZA-001"], ["2024-09-01", "ZZA-003"]], **others})
    pages["minnano"] = ActorMetadata(name=OLD, aliases=[NEW, "清水美鈴"])
    assert lone_overlap_work(pages, None, OLD) == lone
    decided = settle_current_name(pages, None, OLD)
    assert (decided.name if decided else None) == (OLD if lone else None)


def test_names_only_avbase_records_are_not_counted() -> None:
    pages = _pages({OLD: [["2024-01-01", "ZZA-001"]], "一回限り": [["2026-01-01", "ZZA-002"]]})
    decided = decide_current_name(pages, None, OLD)
    assert decided is not None and decided.name == OLD


def test_cut_from_an_older_library_film_is_not_counted() -> None:
    pages = _pages({OLD: [["2025-01-01", "ZZB-100", "ZZA-001"]], NEW: [["2024-12-01", "ZZA-002"]]})
    credit = NameCredit("ZZA-001", date(2018, 4, 1), OLD, solo=True)
    assert [p.last for p in name_usage(pages, None, OLD, [credit])] == ["2018-04-01", "2024-12-01"]


@pytest.mark.parametrize(
    ("work", "solo"),
    [
        pytest.param({"actors": [{}], "title": "ある日", "work_id": "SIRO-001"}, True, id="素人"),
        pytest.param({"actors": [{}, {}], "title": "ある日", "work_id": "ZZA-001"}, False, id="多人"),
        pytest.param({"actors": [{}], "title": "総集編", "work_id": "ZZA-001"}, False, id="合集"),
    ],
)
def test_solo_work(work: dict[str, object], solo: bool) -> None:
    assert is_solo_work(work) is solo


@pytest.mark.parametrize(("cast", "solo"), [(["甲"], True), (["甲", "乙"], False)])
def test_library_film_solo_mark(cast: list[str], solo: bool) -> None:
    raw = {"avbase": {"actors": [{"name": n} for n in cast]}}
    found = film_credit("ZZA-001", "2024-01-01", "ある日", raw, {"甲"})
    assert found is not None and found.solo is solo


def test_reissues_and_preorders_are_not_counted() -> None:
    pages = _pages({OLD: [["2024-01-01", "ZZA-001"]], NEW: [["2026-05-01", "ZZB-002"], ["2027-02-16", "ZZC-003"]]})
    index = WorkIndex([WorkRecord("ZZB-002", date(2026, 5, 1), "ある日 廉価版")])
    today = date(2026, 12, 27)
    assert [p.name for p in name_usage(pages, None, OLD, (), index, today)] == [OLD]
    decided = decide_current_name(pages, None, OLD, works_index=index)
    assert decided is not None and decided.name == OLD


def _work(
    number: str,
    day: date | None,
    title: str = "ある日",
    parents: tuple[tuple[str, date | None], ...] = (),
    children: tuple[tuple[str, date | None], ...] = (),
) -> WorkRecord:
    return WorkRecord(number, day, title, "片商", parents, children)


@pytest.mark.parametrize(
    ("record", "others", "reissue"),
    [
        pytest.param(_work("ZZA-9", date(2024, 1, 1)), [], False, id="无关系"),
        pytest.param(_work("ZZA-9", date(2024, 1, 1), "総集編"), [], True, id="集锦片名"),
        pytest.param(
            _work("ZZA-9", date(2024, 1, 1), parents=(("ZZB-1", date(2023, 1, 1)),)), [], True, id="被更早的收录"
        ),
        pytest.param(_work("ZZA-9", date(2024, 1, 1), parents=(("ZZB-1", date(2024, 1, 1)),)), [], False, id="同一天"),
        pytest.param(
            _work("ZZA-9", date(2024, 1, 1), children=(("ZZB-1", date(2020, 1, 1)),)), [], True, id="收录旧作"
        ),
        pytest.param(
            _work("ZZA-900", date(2026, 1, 1), parents=(("ZZB-019", None),)),
            [_work("ZZB-037", date(2022, 12, 27))],
            True,
            id="按编号推断",
        ),
        pytest.param(
            _work("ZZA-900", date(2024, 1, 1), children=(("ZZB-663", None),)),
            [_work("ZZB-610", date(2022, 10, 21)), _work("ZZB-797", date(2020, 9, 22))],
            True,
            id="两侧日期对不上取较晚的",
        ),
        pytest.param(_work("ZZA-900", date(2024, 1, 1), parents=(("ZZB-019", None),)), [], True, id="母片哪里都查不到"),
    ],
)
def test_reissue_by_relations(record: WorkRecord, others: list[WorkRecord], reissue: bool) -> None:
    assert (WorkIndex([record, *others]).reissue(record.number) is not None) is reissue


def test_reissue_by_prefix() -> None:
    cut = [_work(f"ZZC-{n:03}", date(2024, 1, 1), parents=(("ZZB-1", date(2020, 1, 1)),)) for n in range(5)]
    unknown = _work("ZZC-100", date(2024, 1, 1), parents=(("YYY-1", None),))
    plain = _work("ZZC-101", date(2024, 1, 1))
    index = WorkIndex([*cut, unknown, plain])
    assert index.reissue("ZZC-100") is not None
    assert index.reissue("ZZC-101") is None
    index.add(_work(f"ZZC-{n:03}", date(2024, 1, 1), "再販") for n in range(5, 10))
    assert index.reissue("ZZC-101") is not None


@pytest.mark.parametrize(
    ("old", "new", "old_id", "new_id", "makers", "kept"),
    [
        pytest.param("花野旧子", "月島新", "1050000", "1010000", ("甲", "甲"), True, id="编号更早且一家片商"),
        pytest.param("花野旧子", "月島新", "1050000", "1010000", ("甲", "乙"), True, id="编号更早两家片商也拦"),
        pytest.param("花野旧子", "月島新", "1010000", "1050000", ("甲", "甲"), False, id="编号更晚"),
        pytest.param("花野旧子", "花野新子", "1010000", "1050000", ("甲", "甲"), True, id="写法相近"),
    ],
)
def test_protection_against_returning_to_an_old_name(
    old: str, new: str, old_id: str, new_id: str, makers: tuple[str, str], kept: bool
) -> None:
    solo = {old: [["2024-01-01", "ZZA-001"]], new: [["2026-01-01", "ZZA-002"], ["2026-02-01", "ZZA-003"]]}
    pages = {
        "avbase": ActorMetadata(name=old, solo_credits=solo, name_ids={old: old_id, new: new_id}),
        "minnano": ActorMetadata(name=old, aliases=[new]),
    }
    index = WorkIndex(
        WorkRecord(number, date(2026, 1, 1), "ある日", maker)
        for number, maker in zip(("ZZA-002", "ZZA-003"), makers, strict=True)
    )
    decided = settle_current_name(pages, None, old, works_index=index)
    assert decided is not None and decided.name == (old if kept else new)
    # 拦下来的要进待审: 写明哪道保护、两个名字、各自最近的作品
    assert bool(decided.doubt) is kept
    if kept:
        assert decided.other == new
        assert all(part in decided.doubt for part in (old, new, "ZZA-001", "ZZA-003", "保持现名"))


def test_an_original_work_counts_on_its_first_release_by_number() -> None:
    old, new = "花野旧子", "月島新"
    pages = {
        "avbase": ActorMetadata(
            name=old,
            solo_credits={old: [["2024-01-01", "ZZA-001"]], new: [["2026-01-01", "ZZA-002"]]},
            original_credits={new: [["2025-06-01", "甲", "ZZA-004"]]},
        ),
        "minnano": ActorMetadata(name=old, aliases=[new]),
    }
    title = "长到可以比对的作品片名"
    index = WorkIndex(
        [WorkRecord("ZZA-002", date(2026, 1, 1), "ある日", "甲"), WorkRecord("ZZA-004", date(2025, 6, 1), title, "甲")]
    )
    decided = settle_current_name(pages, None, old, works_index=index)
    assert decided is not None and decided.name == new
    # ZZA-004 是 2022 年作品的重新上架: 新名早就用过, 现名最早的是 2024
    index.add_titled_releases([("ZZA-004", date(2022, 6, 1), title)])
    decided = settle_current_name(pages, None, old, works_index=index)
    assert decided is not None and decided.name == old
    assert "2022-06-01" in decided.doubt


def test_an_overlap_that_appears_under_the_new_name_keeps_the_current_name(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = _pages({OLD: [["2022-04-01", "ZZA-001"]], NEW: [["2026-05-01", "ZZA-002"]]})
    real = latest_stage_name.name_usage

    def usage(snapshots, sougouwiki, display="", *args, **kwargs):  # type: ignore[no-untyped-def]
        periods = real(snapshots, sougouwiki, display, *args, **kwargs)
        if display != NEW:
            return periods
        clash = latest_stage_name.NamePeriod("架空別名", "2026-01-01", "ZZA-007", "2026-06-01", "ZZA-008")
        return [*periods, clash]

    monkeypatch.setattr(latest_stage_name, "name_usage", usage)
    decided = settle_current_name(pages, None, OLD)
    assert decided is not None and decided.name == OLD and decided.other == NEW
    assert "重叠" in decided.doubt and "ZZA-007" in decided.doubt


def test_name_period_gap_days_decides_whether_a_name_stayed_in_use() -> None:
    pages = _pages({OLD: [["2023-01-01", "ZZA-001"], ["2024-06-01", "ZZA-003"]]})
    index = WorkIndex()
    assert len(name_usage(pages, None, OLD, (), index)) == 2
    index.period_gap_days = 600
    assert len(name_usage(pages, None, OLD, (), index)) == 1


def test_overview_saying_the_current_name_came_later_keeps_it() -> None:
    old, new = "花野旧子", "月島新"
    pages = _pages({})
    pages["avbase"] = ActorMetadata(
        name=old, solo_credits={old: [["2024-01-01", "ZZA-001"]], new: [["2026-01-01", "ZZA-002"]]}
    )
    pages["minnano"] = ActorMetadata(
        name=old, aliases=[new], overview=f"「{new}」でデビュー。2017年に「{old}」に再改名。"
    )
    decided = decide_current_name(pages, None, old, works_index=WorkIndex())
    assert decided is not None and decided.name == old


@pytest.mark.parametrize(
    ("title", "dropped"),
    [
        ("女子社員 野球拳 制作部 {}", True),
        ("宣伝部{}", True),
        ("プロモーション部 新卒1年目 {}", False),
        ("{} デビュー", False),
    ],
)
def test_a_staff_name_in_the_title_is_not_a_stage_name(title: str, dropped: bool) -> None:
    pages = _pages({OLD: [["2022-04-01", "ZZA-001"]], NEW: [["2024-05-01", "ZZA-002"]]})
    index = WorkIndex([WorkRecord("ZZA-002", date(2024, 5, 1), title.format(NEW))])
    assert [p.name for p in name_usage(pages, None, OLD, (), index)] == ([OLD] if dropped else [OLD, NEW])


def test_a_preorder_shows_the_name_is_still_in_use() -> None:
    today = datetime.now(tz=UTC).date()
    days = [(today + timedelta(days=offset)).isoformat() for offset in (-60, -30, 30)]
    pages = _pages({OLD: [[days[0], "ZZA-001"], [days[2], "ZZA-003"]], NEW: [[days[1], "ZZA-002"]]})
    assert not overlapping_periods(name_usage(pages, None, OLD))
    assert len(overlapping_periods(name_usage(pages, None, OLD, presales=True))) == 1
    assert settle_current_name(pages, None, OLD) is None


@pytest.mark.parametrize(
    ("others", "external", "reissue"),
    [
        pytest.param([], {"ZZB-019": date(2025, 1, 1)}, False, id="别处查到它更晚: 后来的合集"),
        pytest.param([_work("ZZB-010", date(2025, 1, 1))], {}, False, id="同前缀小编号已晚于子片"),
        pytest.param(
            [_work("YYY-1", date(2020, 1, 1), parents=(("ZZB-001", date(2021, 1, 1)),))],
            {},
            False,
            id="合集前缀",
        ),
        pytest.param([_work("ZZB-300", None, parents=(("ZZA-001", None),))], {}, False, id="两个前缀互有收录"),
    ],
)
def test_a_work_cut_from_an_undated_source(others: list[WorkRecord], external: dict[str, date], reissue: bool) -> None:
    index = WorkIndex([_work("ZZA-900", date(2024, 1, 1), parents=(("ZZB-019", None),)), *others])
    index.add_dates(external)
    assert (index.reissue("ZZA-900") is not None) is reissue


@pytest.mark.parametrize(
    ("listed", "reason"),
    [
        pytest.param({"ZZB-019": date(2012, 1, 1)}, "母片发售日按已知编号在 2012-01-01", id="资料页写着母片日期"),
        pytest.param({"ZZB-019": date(2025, 1, 1)}, None, id="资料页写着母片更晚"),
        pytest.param({"ZZB-018": date(2025, 1, 1)}, None, id="小编号晚于子片: 母片更晚"),
        pytest.param({"ZZB-030": date(2012, 1, 1)}, "在 ? 至 2012-01-01", id="大编号早于子片"),
        pytest.param(
            {"ZZB-018": date(2023, 1, 1), "ZZB-030": date(2025, 1, 1)},
            "在 2023-01-01 至 2025-01-01",
            id="子片落在范围里: 照推断",
        ),
        pytest.param(
            {"ZZB-018": date(2025, 1, 1), "ZZB-030": date(2012, 1, 1)},
            "来源写明切自 ZZB-019",
            id="两侧对不上: 夹不出, 照推断",
        ),
    ],
)
def test_an_undated_source_is_bounded_by_neighbouring_numbers(listed: dict[str, date], reason: str | None) -> None:
    index = WorkIndex([_work("ZZA-900", date(2024, 1, 1), parents=(("ZZB-019", None),))])
    index.add_listed_dates(listed)
    found = index.reissue("ZZA-900")
    assert found is None if reason is None else found is not None and reason in found


@pytest.mark.parametrize(
    ("day", "title", "expected"),
    [
        pytest.param(date(2009, 8, 11), "【配信】长到可以比对的作品片名", "2009-08-11", id="早得多且片名对得上"),
        pytest.param(date(2009, 8, 11), "长到可以比对的作", "2009-08-11", id="资料页只存片名开头"),
        pytest.param(date(2009, 8, 11), "另一部完全不同的作品名字", "2023-06-26", id="片名对不上: 不动"),
        pytest.param(date(2023, 1, 1), "长到可以比对的作品片名", "2023-06-26", id="相差不到 200 天: 不动"),
    ],
)
def test_a_reposted_work_counts_on_its_first_release(day: date, title: str, expected: str) -> None:
    pages = _pages({OLD: [["2023-06-26", "ZZA-015"]], NEW: [["2020-01-01", "ZZC-001"]]})
    record = WorkRecord("ZZA-015", date(2023, 6, 26), "长到可以比对的作品片名")
    index = WorkIndex([record])
    index.add_titled_releases([("ZZA-015", day, title)])
    found = name_usage(pages, None, OLD, (), index, date(2026, 12, 27))
    assert [p.first for p in found if p.name == OLD] == [expected]
    assert index.reissue("ZZA-015") is None


def test_repost_gap_days_decides_whether_an_earlier_date_counts() -> None:
    index = WorkIndex([WorkRecord("ZZA-015", date(2023, 6, 26), "长到可以比对的作品片名")])
    index.add_titled_releases([("ZZA-015", date(2022, 6, 26), "长到可以比对的作品片名")])
    index.repost_days = 200
    assert index.first_released("ZZA-015", date(2023, 6, 26)) == date(2022, 6, 26)
    index.repost_days = 400
    assert index.first_released("ZZA-015", date(2023, 6, 26)) == date(2023, 6, 26)


def test_a_cut_work_counts_on_the_date_of_its_solo_source() -> None:
    pages = _pages({OLD: [["2024-01-01", "ZZA-900"]], NEW: [["2022-01-01", "ZZC-001"]]})
    index = WorkIndex([_work("ZZA-900", date(2024, 1, 1), parents=(("ZZB-019", None),))])
    index.add_dates({"ZZB-019": date(2019, 3, 1)}, ["ZZB-019"])
    found = name_usage(pages, None, OLD, (), index, date(2026, 12, 27))
    assert [(p.name, p.first, p.first_number) for p in found if p.name == OLD] == [(OLD, "2019-03-01", "ZZB-019")]
    # 母片不知道是不是单人作品时不算
    index = WorkIndex([_work("ZZA-900", date(2024, 1, 1), parents=(("ZZB-019", None),))])
    index.add_dates({"ZZB-019": date(2019, 3, 1)})
    assert OLD not in [p.name for p in name_usage(pages, None, OLD, (), index, date(2026, 12, 27))]


@pytest.mark.parametrize(
    ("new_works", "originals", "name"),
    [
        pytest.param(
            [["2024-04-26", "ZZA-009"]], [["2026-11-01", "甲", "ZZA-020"]], OLD, id="一部, 之后现名还有多人原创"
        ),
        pytest.param(
            [["2024-04-26", "ZZA-009"], ["2024-04-26", "ZZA-010"]],
            [["2026-11-01", "甲", "ZZA-020"]],
            OLD,
            id="同日两部",
        ),
        pytest.param([["2024-04-26", "ZZA-009"]], [["2024-01-01", "甲", "ZZA-020"]], NEW, id="现名的原创都更早"),
        pytest.param(
            [["2024-04-26", "ZZA-009"], ["2024-08-01", "ZZA-010"]],
            [["2026-11-01", "甲", "ZZA-020"]],
            OLD,
            id="新名两个发行日, 现名的原创更晚: 提待审",
        ),
    ],
)
def test_a_new_name_used_once_inside_the_current_names_originals_is_not_taken(
    new_works: list[list[str]], originals: list[list[str]], name: str
) -> None:
    pages = _pages({OLD: [["2022-04-01", "ZZA-001"]], NEW: new_works})
    pages["avbase"] = pages["avbase"].model_copy(update={"original_credits": {OLD: originals}})
    decided = settle_current_name(pages, None, OLD)
    assert decided is not None and decided.name == name
    assert bool(decided.doubt) == (name == OLD and len({day for day, _ in new_works}) > 1)


def test_a_pack_release_is_not_an_original_of_the_current_name() -> None:
    mine, other = "青木一花", "白石鈴"
    solo = {mine: [["2022-04-01", "ZZA-001"]], other: [["2024-04-26", "ZZA-009"]]}
    avbase = ActorMetadata(name=mine, solo_credits=solo, original_credits={mine: [["2026-11-01", "甲", "ZZA-020"]]})
    pages = {"avbase": avbase, "minnano": ActorMetadata(name=mine, aliases=[other])}
    for title, name in (("普通作品", mine), ("【熟女パックvol.1】甲", other)):
        index = WorkIndex([WorkRecord("ZZA-020", date(2026, 11, 1), title)])
        decided = settle_current_name(pages, None, mine, works_index=index)
        assert decided is not None and decided.name == name


def test_only_reissues_after_a_one_off_name_keep_the_name_for_review() -> None:
    mine, other, third = "青木一花", "白石鈴", "黒川奈緒"
    solo = {
        mine: [["2022-04-01", "ZZA-001"], ["2026-01-01", "ZZA-030"]],
        other: [["2024-04-26", "ZZA-009"]],
        third: [["2025-01-01", "ZZA-040"]],
    }
    avbase = ActorMetadata(name=mine, solo_credits=solo)
    pages = {"avbase": avbase, "minnano": ActorMetadata(name=mine, aliases=[other, third])}
    index = WorkIndex([WorkRecord(n, None, "総集編 甲") for n in ("ZZA-030", "ZZA-040")])
    decided = settle_current_name(pages, None, mine, works_index=index)
    assert decided is not None and decided.name == mine and decided.other == other
    assert "2026-01-01 ZZA-030 (再版)" in decided.doubt and f"另有「{third}」" in decided.doubt
    plain = settle_current_name(pages, None, mine, works_index=WorkIndex())
    assert plain is not None and not plain.doubt


def test_one_off_name_counts_originals_not_the_compilation_of_the_same_work() -> None:
    mine, other = "青木一花", "白石鈴"
    solo = {
        mine: [["2022-04-01", "ZZA-001"], ["2026-01-01", "ZZA-030"]],
        other: [["2024-04-26", "ZZA-009"], ["2024-06-01", "ZZA-010"]],
    }
    originals = {other: [["2024-04-26", "甲", "ZZA-009"]]}
    pages = {
        "avbase": ActorMetadata(name=mine, solo_credits=solo, original_credits=originals),
        "minnano": ActorMetadata(name=mine, aliases=[other]),
    }
    reissued = WorkRecord("ZZA-030", None, "総集編 甲")
    collected = [WorkRecord("ZZA-010", None, "乙", children=(("ZZA-009", None),)), reissued]
    one = settle_current_name(pages, None, mine, works_index=WorkIndex(collected))
    assert one is not None and one.name == mine and one.doubt
    # 新名另有一个发行日的多人原创: 不止用过一次, 照常改名
    originals[other].append(["2025-05-05", "甲", "ZZA-050"])
    pages["avbase"] = ActorMetadata(name=mine, solo_credits=solo, original_credits=originals)
    two = settle_current_name(pages, None, mine, works_index=WorkIndex(collected))
    assert two is not None and two.name == other


def test_original_under_the_current_name_after_the_new_name_keeps_it_for_review() -> None:
    mine, other = "青木一花", "白石鈴"
    solo = {
        mine: [["2019-09-01", "ZZA-001"]],
        other: [["2020-01-01", "ZZA-009"], ["2021-09-10", "ZZA-010"]],
    }
    for title, renamed in (("甲", False), ("甲 特別編集", True)):
        pages = {
            "avbase": ActorMetadata(
                name=mine, solo_credits=solo, original_credits={mine: [["2026-05-23", "乙", "ZZB-399"]]}
            ),
            "minnano": ActorMetadata(name=mine, aliases=[other]),
        }
        index = WorkIndex([WorkRecord("ZZB-399", None, title)])
        decided = settle_current_name(pages, None, mine, works_index=index)
        assert decided is not None
        assert decided.name == (other if renamed else mine)
        assert renamed or "ZZB-399" in decided.doubt


def test_q273_alternating_names_without_overlap_take_the_newest_including_amateur_work() -> None:
    """(fork, Q273, 用户 12-27「如果这几个没有重叠的时间的话，那就取最新的」) 2552 的时间线: 三个名字前后交替, 最新一部是素人频道的单人作品."""
    first, middle, third = "逢坂架空", "中田架空", "野々架空"
    solo = {
        first: [["2020-11-01", "ZZA-001"], ["2021-10-01", "ZZA-002"], ["2026-05-08", "MGFX-952"]],
        middle: [["2022-04-01", "ZZA-003"], ["2022-09-10", "ZZA-004"], ["2023-10-06", "ZZA-005"]],
        third: [["2023-12-15", "ZZA-006"]],
    }
    pages = {
        "avbase": ActorMetadata(name=third, solo_credits=solo),
        "minnano": ActorMetadata(name=third, aliases=[first, middle]),
    }
    decided = settle_current_name(pages, None, middle)
    assert decided is not None and decided.name == first and not decided.doubt


def test_q288_a_reissue_is_not_the_newest_work() -> None:
    """(fork, Q288, 用户 12-27「不算，改回月島花」) 展示名停在只靠一部再版排到最后的名字上: 改回最近一部新作的署名."""
    current, reissued = "月野花子", "小森桃果"
    solo = {
        reissued: [["2019-05-01", "ZZA-001"], ["2023-11-24", "ZZB-294"]],
        current: [["2022-03-01", "ZZA-002"], ["2022-05-01", "ZZA-003"]],
    }
    pages = {
        "avbase": ActorMetadata(name=current, solo_credits=solo),
        "minnano": ActorMetadata(name=current, aliases=[reissued]),
    }
    index = WorkIndex([WorkRecord("ZZB-294", date(2023, 11, 24), "【廉価版】ある日", "甲")])
    decided = settle_current_name(pages, None, reissued, works_index=index)
    assert decided is not None and decided.name == current


def test_q273_a_reissue_counts_on_the_original_release_date() -> None:
    """(fork, Q273, 清单 B-07「重发沿用原片的署名, 按原片的发行日期算」) 来源写着原片发行日、原片又不在任何作品表里: 署名记在原片那天."""
    pages = _pages({NEW: [["2026-05-08", "ZZA-900"]]})
    index = WorkIndex([_work("ZZA-900", date(2026, 5, 8), parents=(("ZZB-019", date(2019, 3, 1)),))])
    periods = name_usage(pages, None, OLD, works_index=index)
    assert [(p.name, p.first, p.first_number) for p in periods] == [(NEW, "2019-03-01", "ZZB-019")]


def test_q273_a_reissue_of_an_undated_original_is_not_the_newest_work() -> None:
    """(fork, Q273) 原片发行日查不到的重发 (2552 的 MGFX-252): 不拿重发那天当「最近一部」."""
    first, current = "逢坂架空", "中田架空"
    solo = {first: [["2020-11-01", "ZZA-001"], ["2026-05-08", "MGFX-252"]], current: [["2022-09-10", "ZZA-004"]]}
    pages = {
        "avbase": ActorMetadata(name=current, solo_credits=solo),
        "minnano": ActorMetadata(name=current, aliases=[first]),
    }
    index = WorkIndex(
        [_work("MGFX-252", date(2026, 5, 8), parents=(("YAKO-019", None),)), _work("YAKO-037", date(2022, 12, 27))]
    )
    decided = settle_current_name(pages, None, current, works_index=index)
    assert decided is not None and decided.name == current


UNSOLO, LATER = "甲野旧子", "乙川新美"


def _unsolo_pages(solo: list[list[str]], others: list[list[str]] | None = None) -> dict[str, ActorMetadata]:
    """现名 ``UNSOLO`` 只署过多人原创 (2020), ``LATER`` 的单人作品是 ``solo``; ``others``: ``LATER`` 的多人原创."""
    original = {UNSOLO: [["2020-01-01", "片商甲", "ZZM-001"]]}
    if others:
        original[LATER] = others
    return {
        "avbase": ActorMetadata(name=UNSOLO, solo_credits={LATER: solo} if solo else {}, original_credits=original),
        "minnano": ActorMetadata(name=UNSOLO, aliases=[LATER]),
    }


@pytest.mark.parametrize("credited", [True, False], ids=["现名署过多人原创", "现名什么作品都查不到"])
def test_q273_a_current_name_without_solo_works_takes_the_newer_solo_name(credited: bool) -> None:
    """(fork, Q273, 清单 B-07) 现名没有单人作品不挡改名: 另一名字较新的单人非再版作品定现名."""
    pages = _unsolo_pages([["2026-05-01", "ZZA-002"]])
    if not credited:
        pages["avbase"].original_credits = {}
    decided = settle_current_name(pages, None, UNSOLO, works_index=WorkIndex([]))
    assert decided is not None and decided.name == LATER and not decided.doubt
    assert "ZZA-002" in decided.basis


@pytest.mark.parametrize(
    ("pages", "index"),
    [
        pytest.param(_unsolo_pages([], [["2026-05-01", "片商乙", "ZZA-002"]]), WorkIndex([]), id="只是多人作品"),
        pytest.param(
            _unsolo_pages([["2026-05-01", "ZZA-002"]]),
            WorkIndex([_work("ZZA-002", date(2026, 5, 1), title="総集編 BEST")]),
            id="只是再版",
        ),
        pytest.param(_unsolo_pages([["2019-05-01", "ZZA-002"]]), WorkIndex([]), id="比现名的多人原创早"),
    ],
)
def test_q273_a_current_name_without_solo_works_is_not_dropped_without_a_newer_solo_work(
    pages: dict[str, ActorMetadata], index: WorkIndex
) -> None:
    """(fork, Q273) 反面: 较新的只是多人或再版, 或另一名字的单人作品更早, 现名不动."""
    decided = settle_current_name(pages, None, UNSOLO, works_index=index)
    assert decided is None or decided.name == UNSOLO
