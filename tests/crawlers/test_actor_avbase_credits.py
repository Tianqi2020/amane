"""(fork) avbase 作品署名看最新艺名: 只看原创单体作品, 合集 / 再版不算, 只署一部的化名不算, 两个名字一年内并用时不下结论."""

from __future__ import annotations

import pytest

from amane.aggregate.actor_identity import snapshot_fingerprint
from amane.crawlers.actor import ActorMetadata
from amane.crawlers.actor.avbase_credits import (
    LatestCredit,
    is_original_work,
    label_alias,
    latest_original_credit,
    parallel_names,
)
from amane.crawlers.actor.sites.avbase import build_metadata

ME = 1019


def _work(
    number: str,
    day: str,
    credit: str,
    *,
    others: int = 0,
    title: str = "単体作品",
    collects: tuple[str, ...] = (),
    collected_in: str | None = None,
    talent: object = ME,
) -> dict[str, object]:
    """``day``: ``YYYY Mon DD``; ``collects``: 它收录的作品各自的发售日; ``collected_in``: 收录了它的合集."""
    cast = [{"id": 1, "name": credit, "talent": {"id": talent, "deleted_at": None}}]
    cast += [{"id": 100 + i, "name": f"共演{i}", "talent": {"id": 5000 + i}} for i in range(others)]
    return {
        "work_id": number,
        "title": title,
        "min_date": _js_date(day),
        "actors": cast,
        "relworks": {
            "children": [{"work_id": f"{number}-{i}", "min_date": _js_date(d)} for i, d in enumerate(collects)],
            "parents": [{"work_id": collected_in, "min_date": _js_date("2099 Jan 01")}] if collected_in else [],
        },
    }


def _linked(
    number: str, day: str, credit: str, *, children: tuple[str, ...] = (), parents: tuple[str, ...] = ()
) -> dict[str, object]:
    """演员页作品表的写法: ``relworks`` 各项只有作品号, 没有日期."""
    relworks = {"children": [{"work_id": n} for n in children], "parents": [{"work_id": n} for n in parents]}
    return {**_work(number, day, credit), "relworks": relworks}


def _related_on(number: str, side: str, *days: str, part: bool = False) -> dict[str, object]:
    """2025-01-01 发售的 ``number``, ``side`` 一侧各项写着日期; ``part``: 各项是它自己的分段."""
    related = [
        {"work_id": f"{number}0{i}" if part else f"REL-{i}", "min_date": _js_date(d)} for i, d in enumerate(days)
    ]
    return {**_work(number, "2025 Jan 01", "X"), "relworks": {side: related}}


def _js_date(day: str) -> str:
    year, month, dd = day.split()
    return f"Sat {month} {dd} {year} 09:00:00 GMT+0900 (Japan Standard Time)"


def _twice(number: str, day: str, credit: str, *, others: int = 0, title: str = "単体作品") -> list[dict[str, object]]:
    """同一个名字署两个厂牌的两部原创作品 (第二部在上个月 1 日): 够 ``MIN_NAME_CREDITS``, 算艺名."""
    year, month, _ = day.split()
    earlier = {"Jan": "Jan", **dict(zip(_MONTHS[1:], _MONTHS[:-1], strict=True))}[month]
    year_before = str(int(year) - 1) if month == "Jan" else year
    return [
        _work(number, day, credit, others=others, title=title),
        _work(f"ALT{number}", f"{year_before} {earlier} 01", credit),
    ]


_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


@pytest.mark.parametrize(
    ("works", "expected"),
    [
        pytest.param(
            [*_twice("NEW-001", "2025 Dec 27", "最上ゆら"), *_twice("OLD-001", "2020 Jul 25", "皆川ゆうな")],
            LatestCredit("最上ゆら", "avbase 最新原创作品 NEW-001 (2025-12-27) 的署名"),
            id="最新原创作品的署名",
        ),
        pytest.param(
            [
                _work("KWBD-426", "2026 May 29", "皆川ゆうな", others=6),
                _work("JKSR-481", "2026 Feb 01", "皆川ゆうな", collects=("2020 Feb 01", "2026 Jan 01")),
                _work("BEST-001", "2026 Jan 10", "皆川ゆうな", title="ベスト 4時間"),
                *_twice("NEW-002", "2024 Mar 01", "最上ゆら"),
            ],
            LatestCredit("最上ゆら", "avbase 最新原创作品 NEW-002 (2024-03-01) 的署名"),
            id="合集 (多人)、收录旧作的、合集字样都不算",
        ),
        pytest.param(
            [
                _work("NEW-004", "2025 Jan 01", "最上ゆら", collected_in="BEST-004"),
                _work("ALT-004", "2024 Dec 01", "最上ゆら", collected_in="BEST-004"),
                *_twice("OLD-004", "2020 Jul 25", "皆川ゆうな"),
            ],
            LatestCredit("最上ゆら", "avbase 最新原创作品 NEW-004 (2025-01-01) 的署名"),
            id="后来被合集收录的仍是原创",
        ),
        pytest.param(
            _twice("NEW-003", "2025 Jan 01", "最上ゆら", title="時間停止の物語"),
            LatestCredit("最上ゆら", "avbase 最新原创作品 NEW-003 (2025-01-01) 的署名"),
            id="片名里不带数字的「時間」不算合集",
        ),
        pytest.param(
            _twice("CO-001", "2025 Jan 01", "最上ゆら", others=2),
            LatestCredit("最上ゆら", "avbase 最新原创作品 CO-001 (2025-01-01) 的署名"),
            id="三人共演仍算原创",
        ),
        pytest.param(
            [*_twice("A-001", "2022 May 18", "橋本怜奈"), *_twice("B-001", "2022 Jan 31", "佐々木玲奈")],
            LatestCredit(None, "avbase 一年内「橋本怜奈」与「佐々木玲奈」都有原创作品, 两个名字并用"),
            id="一年内两个名字都用: 不下结论",
        ),
        pytest.param(
            [*_twice("A-002", "2025 Mar 29", "YURI"), *_twice("B-002", "2023 Apr 29", "早見奈緒")],
            LatestCredit("YURI", "avbase 最新原创作品 A-002 (2025-03-29) 的署名"),
            id="另一个名字早于一年: 取最新的",
        ),
        pytest.param(
            [_work("A-003", "2025 Mar 29", "ＹＵＲＩ"), _work("B-003", "2025 Jan 01", "YURI")],
            LatestCredit("ＹＵＲＩ", "avbase 最新原创作品 A-003 (2025-03-29) 的署名"),
            id="只差全半角不算两个名字, 两部合起来够数",
        ),
        pytest.param(
            [_work("GANA-1695", "2018 Apr 11", "平井亜美"), *_twice("AKA-056", "2017 Jun 01", "桐谷絢果")],
            LatestCredit("桐谷絢果", "avbase 最新原创作品 AKA-056 (2017-06-01) 的署名"),
            id="只署一部的名字 (素人企划的一次性化名) 不算艺名",
        ),
        pytest.param(
            [*_twice("A-004", "2025 Mar 29", "最上ゆら"), _work("ONCE-1", "2025 Jan 01", "一回だけ")],
            LatestCredit("最上ゆら", "avbase 最新原创作品 A-004 (2025-03-29) 的署名"),
            id="一年内只署一部的名字也不当并用的对手",
        ),
        pytest.param(
            [
                _work("MBR-AQ079", "2026 Sep 01", "世良純"),
                _work("MBR-AQ079", "2026 Sep 01", "世良純"),
                *_twice("A-006", "2024 Mar 01", "葉月ひな"),
            ],
            LatestCredit("葉月ひな", "avbase 最新原创作品 A-006 (2024-03-01) 的署名"),
            id="同一部作品列两次只算一部",
        ),
        pytest.param(
            [_work("NEW-005", "2026 May 01", "新しい名"), _work("OLD-005", "2020 May 01", "古い名")],
            LatestCredit(None, "avbase 作品表第 1 页没有署在 2 部以上原创单体作品上的名字"),
            id="每个名字都只署一部: 定不下",
        ),
        pytest.param(
            [
                _linked("DVD-001", "2026 May 29", "最上ゆら", children=("NET-001", "NET-002")),
                _work("NET-001", "2026 Apr 01", "最上ゆら"),
                _work("NET-002", "2026 Mar 01", "最上ゆら"),
            ],
            LatestCredit("最上ゆら", "avbase 最新原创作品 DVD-001 (2026-05-29) 的署名"),
            id="收录的作品只有作品号: 到同一张表查日期, 都是新作",
        ),
        pytest.param(
            [
                _linked("DVD-002", "2026 May 29", "皆川ゆうな", children=("NET-003", "NET-004")),
                *_twice("NET-003", "2026 Apr 01", "最上ゆら"),
                _work("NET-004", "2020 Mar 01", "皆川ゆうな"),
            ],
            LatestCredit("最上ゆら", "avbase 最新原创作品 NET-003 (2026-04-01) 的署名"),
            id="查出有一部是旧作",
        ),
        pytest.param(
            [
                _linked("DVD-003", "2026 May 29", "皆川ゆうな", children=("NET-005", "GONE-001")),
                *_twice("NET-005", "2026 Apr 01", "最上ゆら"),
            ],
            LatestCredit(None, "avbase 更晚的 DVD-003 (2026-05-29) 署名「皆川ゆうな」, 认不出是不是原创作品"),
            id="更晚的一部收录了查不到日期的作品, 署名不同: 不下结论",
        ),
        pytest.param(
            [
                _linked("DVD-004", "2026 May 29", "最上ゆら", children=("NET-006", "GONE-002")),
                *_twice("NET-006", "2026 Apr 01", "最上ゆら"),
            ],
            LatestCredit("最上ゆら", "avbase 最新原创作品 NET-006 (2026-04-01) 的署名"),
            id="更晚的那部认不出, 但署名相同: 照常",
        ),
        pytest.param(
            [
                *_twice("NET-007", "2026 Apr 01", "最上ゆら"),
                _linked("CUT-013", "2020 May 29", "皆川ゆうな", parents=("GONE-003",)),
            ],
            LatestCredit("最上ゆら", "avbase 最新原创作品 NET-007 (2026-04-01) 的署名"),
            id="认不出的那部更早: 不影响",
        ),
        pytest.param(
            [
                _work("BUFE-144", "2026 Dec 18", "白鳥七楓"),
                _work("BUFE-080", "2025 Sep 01", "白鳥七楓"),
                *_twice("A-009", "2023 Mar 01", "阿由葉あみ"),
            ],
            LatestCredit(None, "avbase 署名「白鳥七楓」只出现在 BUFE 一个厂牌的番号上, 可能是厂牌给的化名"),
            id="另有别的名字, 最新的名字只在一个厂牌上: 不下结论",
        ),
        pytest.param(
            [
                _work("KWBD-9", "2026 Dec 30", "羽月希", others=8),
                _work("MSMP-059", "2026 Nov 10", "羽月希"),
                _work("MSMP-056", "2025 Sep 01", "羽月希"),
                *_twice("A-009", "2023 Mar 01", "羽田希"),
            ],
            LatestCredit("羽月希", "avbase 最新原创作品 MSMP-059 (2026-11-10) 的署名"),
            id="别家的合集也这样署名: 不是厂牌化名",
        ),
        pytest.param(
            [_work("BUFE-144", "2026 Dec 18", "最上ゆら"), _work("BUFE-080", "2025 Sep 01", "最上ゆら")],
            LatestCredit("最上ゆら", "avbase 最新原创作品 BUFE-144 (2026-12-18) 的署名"),
            id="只有一个名字: 专属一个厂牌也照常",
        ),
        pytest.param(
            [
                _linked("CUT-002", "2026 May 29", "一回だけ", children=("CUT-00201", "CUT-00202")),
                _linked("CUT-00201", "2026 Jun 29", "一回だけ", parents=("CUT-002",)),
                _linked("CUT-00202", "2026 Jun 29", "一回だけ", parents=("CUT-002",)),
                *_twice("A-007", "2024 Mar 01", "最上ゆら"),
            ],
            LatestCredit("最上ゆら", "avbase 最新原创作品 A-007 (2024-03-01) 的署名"),
            id="拆成几段发行的只算一部",
        ),
        pytest.param(
            [
                _linked("CUT-011", "2026 May 29", "最上ゆら", parents=("OLD-900",)),
                _linked("CUT-012", "2026 Apr 29", "最上ゆら", parents=("OLD-901",)),
                *_twice("A-008", "2024 Mar 01", "皆川ゆうな"),
            ],
            LatestCredit(None, "avbase 更晚的 CUT-011 (2026-05-29) 署名「最上ゆら」, 认不出是不是原创作品"),
            id="收录它的作品查不到日期, 署名不同: 不下结论",
        ),
        pytest.param(
            [
                _linked("CUT-014", "2026 May 29", "最上ゆら", parents=("OLD-902",)),
                _work("OLD-902", "2020 May 29", "最上ゆら"),
                *_twice("A-010", "2024 Mar 01", "皆川ゆうな"),
            ],
            LatestCredit("皆川ゆうな", "avbase 最新原创作品 A-010 (2024-03-01) 的署名"),
            id="收录它的作品更早: 是切出来重新发行的",
        ),
        pytest.param(
            [_work("KWBD-1", "2026 May 29", "皆川ゆうな", others=8)],
            LatestCredit(None, "avbase 作品表第 1 页没有原创单体作品"),
            id="只有合集",
        ),
        pytest.param(
            [_work("X-1", "2026 May 29", "別人", talent=9999)],
            LatestCredit(None, "avbase 作品表第 1 页没有原创单体作品"),
            id="作品里没有这位演员",
        ),
        pytest.param(
            [_work("X-2", "2026 May 29", "最上ゆら", talent="1019"), _work("X-2B", "2026 Apr 29", "最上ゆら")],
            LatestCredit("最上ゆら", "avbase 最新原创作品 X-2 (2026-05-29) 的署名"),
            id="演员 id 是字符串也认",
        ),
        pytest.param(
            [{**_work("X-3", "2026 May 29", "最上ゆら"), "min_date": "bad"}],
            LatestCredit(None, "avbase 作品表第 1 页没有原创单体作品"),
            id="日期认不出的跳过",
        ),
        pytest.param(
            [{"work_id": "UMD-1", "min_date": "Fri Mar 05 2027 09:00:00 GMT+0900"}], None, id="旧格式没有出演者"
        ),
        pytest.param([], None, id="没有作品"),
        pytest.param("x", None, id="不是列表"),
    ],
)
def test_latest_original_credit(works: object, expected: LatestCredit | None) -> None:
    found = latest_original_credit(works, ME)
    assert (found and (found.name, found.basis)) == (expected and (expected.name, expected.basis))


def test_credited_names_carry_the_newest_day_that_is_not_a_compilation() -> None:
    found = latest_original_credit(
        [
            _work("KWBD-1", "2026 Dec 01", "旧名", others=8),
            _linked("CUT-1", "2026 May 29", "新名", children=("GONE-1",)),
            *_twice("A-001", "2025 Mar 01", "新名"),
            _work("B-001", "2024 Jan 01", "旧名"),
            _work("KWBD-2", "2023 Jan 01", "合集名", others=8),
            _work("X-1", "2026 May 29", "別人", talent=9999),
        ],
        ME,
    )
    assert found is not None
    assert found.credited == {"旧名": "2024-01-01", "新名": "2026-05-29", "合集名": ""}


@pytest.mark.parametrize(
    ("basis", "expected"),
    [
        ("avbase 署名「白鳥七楓」只出现在 BUFE 一个厂牌的番号上, 可能是厂牌给的化名", "白鳥七楓"),
        ("avbase 最新原创作品 X-2 (2026-05-29) 的署名", ""),
        (None, ""),
    ],
)
def test_label_alias(basis: str | None, expected: str) -> None:
    assert label_alias(basis) == expected


def test_latest_original_credit_needs_the_talent_id() -> None:
    assert latest_original_credit([_work("A-1", "2025 Jan 01", "最上ゆら")], None) is None


@pytest.mark.parametrize(
    ("work", "expected"),
    [
        pytest.param(_work("A-1", "2025 Jan 01", "X"), True, id="单人"),
        pytest.param(_work("A-1", "2025 Jan 01", "X", others=3), False, id="四人"),
        pytest.param(_work("A-1", "2025 Jan 01", "X", collected_in="A-0"), True, id="后来被合集收录"),
        pytest.param(_linked("A-1", "2025 Jan 01", "X", parents=("A-0",)), False, id="收录它的作品没有日期"),
        pytest.param(_related_on("A-1", "parents", "2025 Jan 01"), False, id="和收录它的作品同一天"),
        pytest.param(_related_on("A-1", "parents", "2025 Jan 02"), True, id="收录它的作品晚一天"),
        pytest.param(_related_on("A-1", "parents", "2025 Jan 02", "2020 Jan 01"), False, id="收录它的有早有晚"),
        pytest.param(_related_on("A-1", "children", "2020 Jan 01", part=True), False, id="分段是旧作"),
        pytest.param(_work("A-1", "2025 Jan 01", "X", collects=("2024 Oct 02",)), False, id="收录早 91 天的旧作"),
        pytest.param(_work("A-1", "2025 Jan 01", "X", collects=("2024 Oct 03",)), True, id="收录的只早 90 天"),
        pytest.param(_work("A-1", "2025 Jan 01", "X", collects=("2025 Feb 01",)), True, id="收录的更晚发售"),
        pytest.param(_work("A-1", "2025 Jan 01", "X", collects=("2025 Jan 01", "2020 Jan 01")), False, id="新旧都收录"),
        pytest.param(
            {**_work("A-1", "2025 Jan 01", "X"), "relworks": {"children": [{"work_id": "A-0"}], "parents": []}},
            False,
            id="收录的作品没有日期",
        ),
        pytest.param(_linked("A-1", "2025 Jan 01", "X", children=("A-101", "a-1b")), True, id="收录的是它自己的分段"),
        pytest.param(
            _linked("A-1", "2025 Jan 01", "X", children=("A-101", "A-1003")), False, id="分段之外还有别的作品"
        ),
        pytest.param(
            {**_work("A-1", "2025 Jan 01", "X"), "relworks": {"children": "bad"}}, True, id="收录栏格式认不出"
        ),
        pytest.param(_work("A-1", "2025 Jan 01", "X", title="総集編"), False, id="总集编"),
        pytest.param(_work("A-1", "2025 Jan 01", "X", title="2枚組"), False, id="多枚组"),
        pytest.param({**_work("A-1", "2025 Jan 01", "X"), "actors": []}, False, id="没有出演者"),
        pytest.param({**_work("A-1", "2025 Jan 01", "X"), "relworks": None}, True, id="没有派生信息"),
    ],
)
def test_is_original_work(work: dict[str, object], expected: bool) -> None:
    assert is_original_work(work) is expected


@pytest.mark.parametrize(
    ("works", "name", "basis"),
    [
        pytest.param(
            _twice("NEW-001", "2025 Dec 27", "最上ゆら"),
            "最上ゆら",
            "avbase 最新原创作品 NEW-001 (2025-12-27) 的署名",
            id="看过作品",
        ),
        pytest.param(
            [_work("K-1", "2025 Dec 27", "最上ゆら", others=9)],
            None,
            "avbase 作品表第 1 页没有原创单体作品",
            id="定不下",
        ),
        pytest.param([{"work_id": "UMD-1"}], None, None, id="旧格式: 不写"),
    ],
)
def test_build_metadata_records_the_credit(works: list[dict[str, object]], name: str | None, basis: str | None) -> None:
    talent = {"id": str(ME), "primary": {"name": "最上ゆら"}, "actors": [{"name": "皆川ゆうな"}]}
    meta = build_metadata(talent, url="u", works=works, total=len(works))
    assert meta is not None
    assert (meta.current_name, meta.current_name_basis) == (name, basis)
    if basis is None:
        assert "current_name_basis" not in meta.model_dump(mode="json")


def test_credit_derived_current_name_does_not_change_the_page_fingerprint() -> None:
    """人工确认过的 avbase 页面: 按作品署名推出的现名出现或变化, 不让确认失效."""
    before = ActorMetadata(name="最上ゆら", source_url="https://www.avbase.net/talents/x")
    after = before.model_copy(update={"current_name": "最上ゆら", "current_name_basis": "依据"})
    declared = before.model_copy(update={"current_name": "別名"})
    assert snapshot_fingerprint(after) == snapshot_fingerprint(before)
    assert snapshot_fingerprint(declared) != snapshot_fingerprint(before)


def test_parallel_names_reads_back_the_written_basis() -> None:
    works = [
        _work(f"{name}-{i}", f"2024 {month} 0{i}", name)
        for name, month in (("甲", "Jan"), ("乙", "Mar"), ("丙", "Feb"))
        for i in (1, 2)
    ]
    found = latest_original_credit(works, ME)
    assert found is not None and found.name is None
    names = parallel_names(found.basis)
    assert names[0] == "乙"  # 最近一部署的排最前
    assert set(names) == {"甲", "乙", "丙"}


@pytest.mark.parametrize(
    "basis", [None, "", "avbase 作品表第 1 页没有原创单体作品", "avbase 最新原创作品 A-1 (2024-01-01) 的署名"]
)
def test_parallel_names_is_empty_for_other_reasons(basis: str | None) -> None:
    assert parallel_names(basis) == ()


def test_original_works_are_listed_under_each_credit_with_their_maker() -> None:
    maker = {"products": [{"maker": {"name": "架空厂牌/架空母厂"}}]}
    works = [
        {**_work("NEW-001", "2025 Dec 27", "最上ゆら"), **maker},
        _work("NEW-002", "2025 Nov 01", "最上ゆら"),
        _work("BEST-001", "2026 Jan 01", "皆川ゆうな", title="総集編"),
    ]
    credit = latest_original_credit(works, ME)
    assert credit is not None
    assert credit.originals == {"最上ゆら": [["2025-11-01", "", "NEW-002"], ["2025-12-27", "架空母厂", "NEW-001"]]}


def test_parts_and_repeated_listings_of_one_work_count_as_one_maker_in_any_order() -> None:
    def made_by(work: dict[str, object], maker: str) -> dict[str, object]:
        return {**work, "products": [{"maker": {"name": maker}}]}

    whole = {"relworks": {"parents": [{"work_id": "NEW-001", "min_date": _js_date("2099 Jan 01")}]}}
    works = [
        made_by({**_work("NEW-00101", "2025 Dec 01", "最上ゆら"), **whole}, "架空甲分段"),
        made_by(_work("NEW-001", "2025 Dec 27", "最上ゆら"), "架空甲"),
        made_by({**_work("NEW-00102", "2025 Dec 01", "最上ゆら"), **whole}, "架空甲分段二"),
        made_by(_work("NEW-002", "2025 Nov 01", "最上ゆら"), "架空乙写法"),
        made_by(_work("NEW-002", "2025 Nov 01", "最上ゆら"), "架空乙"),
        made_by(_work("NEW-003", "2025 Nov 01", "最上ゆら"), "架空丙"),
    ]
    expected = [
        ["2025-11-01", "架空乙", "NEW-002"],
        ["2025-11-01", "架空丙", "NEW-003"],
        ["2025-12-27", "架空甲", "NEW-001"],
    ]
    for listed in (works, works[::-1]):
        credit = latest_original_credit(listed, ME)
        assert credit is not None and credit.originals == {"最上ゆら": expected}
