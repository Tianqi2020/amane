"""(fork) 最新艺名的取法: avbase 原创作品署名 (别站也记着) > minnano 与 avbase 主名一致 > sougouwiki 跳转."""

from __future__ import annotations

from datetime import date

import pytest

from amane.aggregate.film_name_credits import NameCredit
from amane.aggregate.latest_stage_name import (
    SOUGOUWIKI_BASIS,
    CurrentName,
    _is_role_name,
    decide_current_name,
    name_usage,
    settle_current_name,
)
from amane.aggregate.reissue_works import WorkIndex, WorkRecord
from amane.crawlers.actor import ActorMetadata

CREDIT = "avbase 最新原创作品 NEW-001 (2025-12-27) 的署名"
UNDECIDED = "avbase 作品表第 1 页没有原创单体作品"


def _avbase(name: str, current: str | None = None, basis: str | None = None) -> ActorMetadata:
    return ActorMetadata(name=name, current_name=current, current_name_basis=basis)


@pytest.mark.parametrize(
    ("snapshots", "sougouwiki", "expected"),
    [
        pytest.param(
            {
                "avbase": _avbase("皆川ゆうな", "最上ゆら", CREDIT),
                "minnano": ActorMetadata(name="皆川ゆうな", aliases=["最上ゆら"]),
            },
            ActorMetadata(name="皆川ゆうな", current_name="皆川ゆうな"),
            CurrentName("最上ゆら", f"{CREDIT}, minnano 也记着这个名字"),
            id="avbase 作品署名 (minnano 别名也有) 优先于 sougouwiki 跳转",
        ),
        pytest.param(
            {"avbase": _avbase("皆川ゆうな", "最上ゆら", CREDIT)},
            ActorMetadata(name="皆川ゆうな", aliases=["最上ゆら"]),
            CurrentName("最上ゆら", f"{CREDIT}, sougouwiki 也记着这个名字"),
            id="这次的 sougouwiki 结果记着署名也算",
        ),
        pytest.param(
            {
                "avbase": _avbase("桐谷絢果", "平井亜美", CREDIT),
                "minnano": ActorMetadata(name="桐谷絢果", aliases=["きりたにあやか"]),
            },
            None,
            CurrentName("桐谷絢果", "minnano 与 avbase 的主名一致 (avbase 署名「平井亜美」别的资料站都没记载)"),
            id="署名只有 avbase 记载 (素人企划化名): 不采用, 按主名一致",
        ),
        pytest.param(
            {
                "avbase": _avbase("桐谷絢果", "平井亜美", CREDIT),
                "wikipedia": ActorMetadata(name="桐谷絢果", aliases=["平井亜美"]),
            },
            None,
            None,
            id="与 avbase 同来源组的 wikipedia 记着不算; 没有 minnano 与 sougouwiki: 不改",
        ),
        pytest.param(
            {"avbase": _avbase("桐谷絢果", "平井亜美", CREDIT), "minnano": ActorMetadata(name="ＫＩＲＩＴＡＮＩ")},
            ActorMetadata(name="桐谷あやか", current_name="桐谷あやか"),
            CurrentName("桐谷あやか", SOUGOUWIKI_BASIS),
            id="署名没别站记载、主名也不一致: 退回 sougouwiki 跳转",
        ),
        pytest.param(
            {"avbase": _avbase("最上ゆら", None, UNDECIDED), "minnano": ActorMetadata(name="最上ゆら")},
            None,
            CurrentName("最上ゆら", f"minnano 与 avbase 的主名一致 ({UNDECIDED})"),
            id="定不下时 minnano 与 avbase 主名一致",
        ),
        pytest.param(
            {"avbase": _avbase("最上ゆら", None, UNDECIDED), "minnano": ActorMetadata(name="ＭＯＧＡＭＩ")},
            ActorMetadata(name="皆川ゆうな", current_name="皆川ゆうな"),
            CurrentName("皆川ゆうな", SOUGOUWIKI_BASIS),
            id="主名不一致: 退回 sougouwiki 跳转",
        ),
        pytest.param(
            {"avbase": _avbase("上園ゆりか"), "minnano": ActorMetadata(name="上園ゆりか")},
            ActorMetadata(name="YURI", current_name="YURI"),
            CurrentName("YURI", SOUGOUWIKI_BASIS),
            id="avbase 旧快照 (没看过作品): 不按主名改, 照 sougouwiki 跳转",
        ),
        pytest.param(
            {"avbase": _avbase("上園ゆりか"), "minnano": ActorMetadata(name="上園ゆりか")},
            None,
            None,
            id="旧快照且没有 sougouwiki: 不改",
        ),
        pytest.param(
            {"minnano": ActorMetadata(name="新名")},
            ActorMetadata(name="旧名", current_name="  "),
            None,
            id="只有 minnano、sougouwiki 没跳转: 不改",
        ),
        pytest.param({}, None, None, id="什么都没有"),
        pytest.param(
            {
                "avbase": _avbase("四宮繭", "浜波里帆", CREDIT),
                "minnano": ActorMetadata(name="四宮繭", aliases=["浜波里帆"]),
                "javstash": ActorMetadata(name="四宮繭", aliases=["浜波里帆"]),
            },
            None,
            CurrentName(
                "四宮繭",
                "minnano 与 avbase 的主名一致 (avbase 署名「浜波里帆」别的资料站只记作别名, 主名多是「四宮繭」)",
            ),
            id="别站只记作别名, 两个来源组的主名都是另一个: 不采用署名",
        ),
        pytest.param(
            {
                "avbase": _avbase("四宮繭", "浜波里帆", CREDIT),
                "minnano": ActorMetadata(name="四宮繭", aliases=["浜波里帆"]),
                "javstash": ActorMetadata(name="四宮繭"),
                "javdb": ActorMetadata(name="浜波里帆"),
            },
            None,
            CurrentName("浜波里帆", f"{CREDIT}, minnano 也记着这个名字"),
            id="有一站的主名就是署名: 采用",
        ),
        pytest.param(
            {
                "avbase": _avbase("小島ゆな", "小島ゆな", CREDIT),
                "minnano": ActorMetadata(name="星乃せり", aliases=["小島ゆな"]),
                "javstash": ActorMetadata(name="星乃せり"),
            },
            None,
            CurrentName("小島ゆな", f"{CREDIT}, minnano 也记着这个名字"),
            id="avbase 自己的主名就是署名: 采用",
        ),
    ],
)
def test_decide_current_name(
    snapshots: dict[str, ActorMetadata], sougouwiki: ActorMetadata | None, expected: CurrentName | None
) -> None:
    assert decide_current_name(snapshots, sougouwiki) == expected


def test_main_name_agreement_guards() -> None:
    """第 2 条的护栏: 展示名要在两站任一页别名里; 官方出演者栏署着展示名的不改; 不传展示名时不查."""
    snapshots = {
        "avbase": _avbase("新名", None, UNDECIDED).model_copy(update={"aliases": ["旧名"]}),
        "minnano": ActorMetadata(name="新名"),
    }
    agreed = CurrentName("新名", f"minnano 与 avbase 的主名一致 ({UNDECIDED})")
    assert decide_current_name(snapshots, None) == agreed
    assert decide_current_name(snapshots, None, "旧名") == agreed
    assert decide_current_name(snapshots, None, "旧名", ["旧名"]) is None  # 官方署名还在用
    assert decide_current_name(snapshots, None, "旧名", ["別人"]) == agreed
    assert decide_current_name(snapshots, None, "不在别名里的名字") is None  # 不能证明是同一人
    # 护栏没过时退到 sougouwiki 跳转 (第 3 条), 不是死路
    jump = ActorMetadata(name="x", current_name="跳转名")
    assert decide_current_name(snapshots, jump, "不在别名里的名字") == CurrentName("跳转名", SOUGOUWIKI_BASIS)


LABEL = "avbase 署名「旧名」只出现在 BUFE 一个厂牌的番号上, 可能是厂牌给的化名"


@pytest.mark.parametrize(
    ("credited", "basis", "others", "expected"),
    [
        pytest.param({}, UNDECIDED, {}, "新名", id="快照没记作品表: 不查"),
        pytest.param({"旧名": "2026-01-01"}, UNDECIDED, {}, None, id="近期一次都没署过主名: 不改"),
        pytest.param({"別名": "2026-01-01"}, UNDECIDED, {}, "新名", id="两个名字都没署过: 不查"),
        pytest.param({"新名": "2026-01-02", "旧名": "2026-01-01"}, UNDECIDED, {}, "新名", id="主名更新"),
        pytest.param(
            {"新名": "2024-01-01", "旧名": "2026-01-01"},
            UNDECIDED,
            {"javdb": ActorMetadata(name="旧名")},
            None,
            id="主名更旧, 两边来源组一样多: 不改",
        ),
        pytest.param(
            {"新名": "2024-01-01", "旧名": "2026-01-01"}, UNDECIDED, {}, "新名", id="主名更旧, 但当主名的来源组更多"
        ),
        pytest.param(
            {"旧名": "2026-01-01", "新名": ""}, LABEL, {"javdb": ActorMetadata(name="旧名")}, "新名", id="化名"
        ),
        pytest.param({"旧名": "2026-01-01"}, LABEL, {}, None, id="展示名是化名, 但主名近期一次都没署过: 不改"),
    ],
)
def test_main_name_older_than_the_display_name_is_not_taken(
    credited: dict[str, str], basis: str, others: dict[str, ActorMetadata], expected: str | None
) -> None:
    """资料站主名按 avbase 作品表看不比展示名新时不改; 第 2、5、7 条同一口径."""
    page = _avbase("新名", None, basis).model_copy(update={"aliases": ["旧名"], "credited_names": credited})
    snapshots = {"avbase": page, "minnano": ActorMetadata(name="新名", aliases=["旧名"]), **others}
    decided = decide_current_name(snapshots, None, "旧名")
    assert (decided and decided.name) == expected
    jump = ActorMetadata(name="旧名", current_name="新名")
    alone = {"avbase": page.model_copy(update={"name": "旧名"}), **others}
    decided = decide_current_name(alone, jump, "旧名")
    assert (decided and decided.name) == expected


@pytest.mark.parametrize(
    ("display", "credited", "expected"),
    [
        pytest.param(
            "化名", {"化名": "2026-06-29", "本名": "2026-05-16"}, "本名", id="展示名就是没采用的署名: 改成主名"
        ),
        pytest.param("本名", {"化名": "2026-06-29", "本名": "2026-05-16"}, "本名", id="已经是主名: 再算一遍不变"),
        pytest.param("化名", {"化名": "2026-06-29"}, None, id="近期一次都没署过主名, 也没署过跳转名: 都不用, 不改"),
        pytest.param(
            "别的名字", {"化名": "2026-06-29", "本名": "2026-05-16"}, "跳转名", id="展示名与这两个都不同: 不用它"
        ),
    ],
)
def test_display_name_that_is_only_an_alias_goes_back_to_the_settled_main_name(
    display: str, credited: dict[str, str], expected: str | None
) -> None:
    """第 6 条: minnano 写着第三个名字, 第 2、5 条都用不上."""
    page = _avbase("本名", "化名", CREDIT).model_copy(update={"aliases": ["化名"], "credited_names": credited})
    snapshots = {
        "avbase": page,
        "minnano": ActorMetadata(name="另名", aliases=["化名", "本名"]),
        "javdb": ActorMetadata(name="本名"),
        "av_league": ActorMetadata(name="本名"),
    }
    jump = ActorMetadata(name="x", current_name="跳转名")
    decided = decide_current_name(snapshots, jump, display)
    assert (decided.name if decided is not None else None) == expected


def test_current_name_is_stable_when_recomputed_from_its_own_result() -> None:
    """(审计 P2) 结果不能依赖当前展示名翻来覆去: 展示名改成上一遍的结果后再算, 仍是同一个名字 (官方老片署着现艺名也一样)."""
    snapshots = {
        "avbase": _avbase("高宮菜々子", None, UNDECIDED).model_copy(update={"aliases": ["櫻井菜々子"]}),
        "minnano": ActorMetadata(name="高宮菜々子", aliases=["櫻井菜々子"]),
    }
    jump = ActorMetadata(name="櫻井菜々子", current_name="櫻井菜々子")  # sougouwiki 页面名停在旧名
    credited = ["高宮菜々子"]  # 官方出演者栏老片署的是现艺名
    for start in ("櫻井菜々子", "高宮菜々子"):
        display = start
        for _ in range(3):
            decided = decide_current_name(snapshots, jump, display, credited)
            assert decided is not None
            display = decided.name
        assert display == "高宮菜々子", start
    # 展示名已经是候选主名时不改 (官方署名再多也没得改)
    again = decide_current_name(snapshots, jump, "高宮菜々子", credited)
    assert again is not None
    assert again.name == "高宮菜々子"


OLD_JUMP = ActorMetadata(name="旧名", current_name="旧名", aliases=["新名"])  # sougouwiki 页面名停在旧名


@pytest.mark.parametrize(
    ("snapshots", "credits", "expected"),
    [
        pytest.param(
            {"avbase": _avbase("旧名", None, UNDECIDED), "minnano": ActorMetadata(name="新名")},
            [NameCredit("OLD-001", date(2022, 8, 16), "旧名"), NameCredit("NEW-001", date(2023, 7, 4), "新名")],
            "新名",
            id="库里影片最近署的是新名, minnano 主名也是它",
        ),
        pytest.param(
            {
                "avbase": _avbase("旧名", None, UNDECIDED),
                "minnano": ActorMetadata(name="新名"),
                "javdb": ActorMetadata(name="新名", aliases=["旧名"]),
            },
            [],
            "新名",
            id="minnano 与另一个来源组的站主名一致",
        ),
        pytest.param(
            {"minnano": ActorMetadata(name="新名"), "sougouwiki_like": ActorMetadata(name="別名")},
            [],
            "旧名",
            id="只有 minnano 一站: 照 sougouwiki",
        ),
        pytest.param(
            {"minnano": ActorMetadata(name="新名"), "avwiki_perfect": ActorMetadata(name="新名", aliases=["旧名"])},
            [],
            "旧名",
            id="抄 minnano 的站不算另一个来源",
        ),
        pytest.param(
            {
                "avbase": _avbase("新名"),
                "minnano": ActorMetadata(name="新名"),
                "javdb": ActorMetadata(name="新名", aliases=["旧名"]),
            },
            [],
            "旧名",
            id="avbase 快照没看过作品: 主名一致不算, 等补齐",
        ),
    ],
)
def test_older_page_name_is_not_taken_as_the_latest(
    snapshots: dict[str, ActorMetadata], credits: list[NameCredit], expected: str
) -> None:
    """sougouwiki 页面名是旧艺名时不改回去; 展示名是新是旧结果都一样 (不来回翻)."""
    for start in ("旧名", "新名"):
        decided = decide_current_name(snapshots, OLD_JUMP, start, [], credits)
        assert decided is not None
        assert decided.name == expected, start
        if expected == "新名":  # 已经改错的, 没有 sougouwiki 结果时也改得回来
            alone = decide_current_name(snapshots, None, start, [], credits)
            assert alone is not None and alone.name == expected


def _parallel(*names: str) -> str:
    return f"avbase 一年内「{names[0]}」与「{'」「'.join(names[1:])}」都有原创作品, 两个名字并用"


def _bracket(new: str, old: str) -> NameCredit:
    return NameCredit("AAA-001", date(2024, 1, 2), None, ((new, old),))


# 库里影片最近署的是乙, 单看这一小部分作品会以为已经改名
_LIBRARY_SAYS_B = [
    NameCredit("A-1", date(2020, 1, 1), "甲"),
    *(NameCredit(f"B-{y}", date(y, 1, 1), "乙") for y in (2022, 2023)),
]


@pytest.mark.parametrize(
    ("parallel", "minnano", "credits", "display", "expected"),
    [
        pytest.param(("乙", "甲"), "甲", _LIBRARY_SAYS_B, "甲", "甲", id="展示名是并用的名字: 不照库里影片改"),
        pytest.param(
            ("甲", "乙"),
            "乙",
            [_bracket("乙", "甲")],
            "甲",
            "甲",
            id="最近一部又署回展示名: 官方括号与 minnano 都没跟上",
        ),
        pytest.param(
            ("乙", "甲"), "乙", [], "甲", "甲", id="最近一部署新名, 只有 minnano 主名也是它: 可能是一次性的名字"
        ),
        pytest.param(("乙", "甲"), None, [_bracket("乙", "甲")], "甲", "乙", id="最近一部署新名, 官方括号也认它"),
        pytest.param(("乙", "甲", "丙"), "丙", [], "甲", "甲", id="最近一部与 minnano 主名不同: 不改"),
        pytest.param(
            ("乙", "丙"), "丙", [_bracket("丙", "乙")], "甲", "丙", id="展示名早已不用: 取 minnano 与官方认的"
        ),
        pytest.param(
            ("乙", "丙"), "丙", [_bracket("乙", "丙")], "甲", "跳转名", id="展示名早已不用, 两个来源各说一个: 看下一条"
        ),
        pytest.param(("乙", "丙"), "丙", [], "別人", "跳转名", id="展示名不在这一页: 证明不了是同一个人"),
    ],
)
def test_parallel_names_are_settled_among_themselves(
    parallel: tuple[str, ...], minnano: str | None, credits: list[NameCredit], display: str, expected: str
) -> None:
    snapshots = {
        "avbase": _avbase("头条", None, _parallel(*parallel)).model_copy(update={"aliases": ["甲", "乙", "丙"]})
    }
    if minnano is not None:
        snapshots["minnano"] = ActorMetadata(name=minnano)
    jump = ActorMetadata(name="x", current_name="跳转名")
    for _ in range(3):  # 拿结果当展示名再算, 不来回翻
        decided = decide_current_name(snapshots, jump, display, [], credits)
        assert decided is not None and decided.name == expected
        if expected == "跳转名":
            break
        display = decided.name


@pytest.mark.parametrize(("display", "expected"), [("花野あい", None), ("モカ", "Alice")])
def test_full_name_is_not_replaced_by_a_generic_name(display: str, expected: str | None) -> None:
    decided = decide_current_name({}, None, display, [], [_bracket("Alice", display)])
    assert (decided.name if decided is not None else None) == expected


@pytest.mark.parametrize(
    ("official", "expected"),
    [
        pytest.param([], "乙", id="minnano 与另一个来源组的站主名都是最近一部署的名字"),
        pytest.param(["甲"], "甲", id="官方出演者栏还署着展示名: 不改"),
    ],
)
def test_newest_parallel_name_is_taken_when_two_pages_agree(official: list[str], expected: str) -> None:
    snapshots = {
        "avbase": _avbase("甲", None, _parallel("乙", "甲")),
        "minnano": ActorMetadata(name="乙", aliases=["甲"]),
        "javstash": ActorMetadata(name="乙"),
    }
    decided = decide_current_name(snapshots, None, "甲", official)
    assert decided is not None and decided.name == expected


@pytest.mark.parametrize("minnano_used", [True, False])
def test_an_old_name_page_backs_the_credited_name_and_the_result_is_stable(minnano_used: bool) -> None:
    """生日认回来的页面主名与 avbase 署名一致: 作第二个依据, 改回这个名字; 从结果再算一遍不翻."""
    snapshots = {"avbase": _avbase("架空ルミ", "架空ルミ", "依据")}
    if minnano_used:
        snapshots["minnano"] = ActorMetadata(name="架空ルミ", aliases=["架空麻耶"])
    fill = {"minnano"}

    first = settle_current_name(snapshots, None, "架空麻耶", fill_only=fill)

    assert (first.name if first is not None else None) == ("架空ルミ" if minnano_used else None)
    again = settle_current_name(snapshots, None, "架空ルミ", fill_only=fill)
    assert again is None or again.name == "架空ルミ"


def test_old_name_pages_do_not_count_as_main_names_against_the_credit() -> None:
    snapshots = {
        "avbase": _avbase("架空旧", "架空新", "依据"),
        "avwiki_perfect": ActorMetadata(name="架空旧", aliases=["架空新"]),
        "javstash": ActorMetadata(name="架空旧", aliases=["架空新"]),
        "wikipedia": ActorMetadata(name="架空旧", aliases=["架空新"]),
        "av_league": ActorMetadata(name="架空旧"),
    }
    old_pages = {"avwiki_perfect", "javstash", "av_league"}

    counted = settle_current_name(snapshots, None, "架空新")
    ignored = settle_current_name(snapshots, None, "架空新", fill_only=old_pages)

    assert counted is not None and counted.name == "架空旧"  # 正常页面两个来源组的主名一致: 署名只是别名
    assert ignored is None or ignored.name == "架空新"


@pytest.mark.parametrize("alias_is_a_main_name", [False, True])
def test_label_alias_gives_way_to_the_main_name_other_sites_agree_on(alias_is_a_main_name: bool) -> None:
    """avbase 判为厂牌化名、展示名正是它: 别站主名一致时改回主名; 有站拿化名当主名时不改. 算两遍不翻."""
    basis = "avbase 署名「架空化名」只出现在 ZZL 一个厂牌的番号上, 可能是厂牌给的化名"
    snapshots = {
        "avbase": _avbase("架空本名", None, basis),
        "minnano": ActorMetadata(name="架空本名"),
        "javstash": ActorMetadata(name="架空本名"),
        "stashdb": ActorMetadata(name="架空本名"),
    }
    if alias_is_a_main_name:
        snapshots["javdb"] = ActorMetadata(name="架空化名")

    first = settle_current_name(snapshots, None, "架空化名")

    assert (first.name if first is not None else None) == (None if alias_is_a_main_name else "架空本名")
    if first is not None:
        again = settle_current_name(snapshots, None, first.name)
        assert again is None or again.name == first.name


def _works(*makers: str, start: int = 2024, number: str = "ZZL") -> list[list[str]]:
    """每家片商一部原创: ``[日期, 片商, 番号]``."""
    return [[f"{start}-0{i + 1}-01", maker, f"{number}-00{i + 1}"] for i, maker in enumerate(makers)]


_OLD_WORKS = [["2023-05-01", "架空甲", "ZZL-100"]]


def _original(
    originals: dict[str, list[list[str]]] | None, *, current: str | None = None, basis: str = UNDECIDED, **mains: str
) -> dict[str, ActorMetadata]:
    """avbase 主名是旧名、带原创作品; ``mains``: 别的站 -> 主名 (别名里有旧名)."""
    avbase = _avbase("架空旧", current, basis).model_copy(
        update={"aliases": ["架空新"], "original_credits": originals or {}}
    )
    return {"avbase": avbase, **{site: ActorMetadata(name=name, aliases=["架空旧"]) for site, name in mains.items()}}


def _moved(*makers: str, **extra: list[list[str]]) -> dict[str, list[list[str]]]:
    return {"架空旧": _OLD_WORKS, "架空新": _works(*makers), **extra}


@pytest.mark.parametrize(
    "snapshots",
    [
        pytest.param(_original(_moved("架空甲", "架空乙", "架空丙"), javstash="架空新"), id="三家片商改署新名"),
        pytest.param(
            _original(_moved("架空甲", "架空乙", "架空丙"), basis=_parallel("架空新", "架空旧"), javstash="架空新"),
            id="两个名字并用: 让位给它",
        ),
    ],
)
def test_original_works_move_the_name_and_it_stays(snapshots: dict[str, ActorMetadata]) -> None:
    first = settle_current_name(snapshots, None, "架空旧")
    assert first is not None and first.name == "架空新"

    again = settle_current_name(snapshots, None, "架空新")
    assert again is None or again.name == "架空新"


_THREE = ("架空甲", "架空乙", "架空丙")


@pytest.mark.parametrize(
    "snapshots",
    [
        pytest.param(_original(_moved("架空甲", "架空乙"), javstash="架空新"), id="只有两家片商"),
        pytest.param(_original(_moved("架空甲", "架空乙", "架空ナンパ"), javstash="架空新"), id="素人片商不计"),
        pytest.param(
            _original(_moved(*_THREE, 架空別=_works("架空丁", start=2025)), javstash="架空新"), id="有第三个名字"
        ),
        pytest.param(_original(_moved(*_THREE)), id="没有佐证"),
        pytest.param(_original(_moved("架空甲"), javstash="架空新", javdb="架空新"), id="多数主名加一部原创不够"),
        pytest.param(_original({"架空旧": _OLD_WORKS}, javstash="架空新", javdb="架空新"), id="新名只在合集上署过"),
        pytest.param(_original(None, javstash="架空新", javdb="架空新"), id="旧快照没有原创字段"),
        pytest.param(
            _original(_moved(*_THREE), javstash="架空新", javdb="架空新", minnano="架空旧"),
            id="minnano 与 avbase 主名都还是展示名",
        ),
    ],
)
def test_original_works_do_not_move_the_name(snapshots: dict[str, ActorMetadata]) -> None:
    decided = settle_current_name(snapshots, None, "架空旧")
    assert decided is None or decided.name == "架空旧"


def test_a_name_never_listed_beside_the_shown_one_is_not_taken() -> None:
    avbase = _avbase("架空新", None, UNDECIDED).model_copy(update={"original_credits": {"架空新": _works(*_THREE)}})
    snapshots = {"avbase": avbase, "javstash": ActorMetadata(name="架空新")}
    decided = settle_current_name(snapshots, None, "架空旧")
    assert decided is None or decided.name == "架空旧"


def test_taken_name_stays_when_the_old_one_has_no_original_work() -> None:
    """旧名只在合集上署过: 改到新名后, 库里影片或别的条不能再改回去."""
    snapshots = _without_old_originals({"架空旧": "", "架空新": "2024-03-01"}, "架空新")
    first = settle_current_name(snapshots, None, "架空旧")
    assert first is not None and first.name == "架空新"

    again = settle_current_name(snapshots, None, "架空新")
    assert again is not None and again.name == "架空新"


def _without_old_originals(credited: dict[str, str], main: str = "架空旧") -> dict[str, ActorMetadata]:
    """旧名一部原创都没有; ``credited``: avbase 作品表的署名, ``main``: avbase 页面主名."""
    snapshots = _original({"架空新": _works(*_THREE)}, javstash="架空新")
    update = {"name": main, "aliases": ["架空旧", "架空新"], "credited_names": credited}
    return {**snapshots, "avbase": snapshots["avbase"].model_copy(update=update)}


@pytest.mark.parametrize(
    ("credited", "main", "expected"),
    [
        pytest.param({"架空新": "2024-03-01"}, "架空旧", "架空旧", id="avbase 没署过旧名: 不改"),
        pytest.param({"架空新": "2024-03-01", "架空旧": ""}, "架空旧", "架空旧", id="只在合集上署过旧名: 不改"),
        pytest.param({"架空新": "2024-03-01", "架空旧": "2023-05-01"}, "架空旧", "架空新", id="署过旧名"),
        pytest.param({"架空新": "2024-03-01"}, "架空新", "架空新", id="avbase 主名就是新名"),
    ],
)
def test_old_name_without_original_work_needs_a_credit_or_the_main_name(
    credited: dict[str, str], main: str, expected: str
) -> None:
    decided = settle_current_name(_without_old_originals(credited, main), None, "架空旧")
    assert (decided.name if decided is not None else "架空旧") == expected


@pytest.mark.parametrize("main", ["架空新", "架空旧"])
def test_minnano_main_name_without_original_work_is_not_changed_back(main: str) -> None:
    """展示名还没有原创作品, 但 minnano 已经用它作主名: 可能是刚改的新名, 不改回有原创的旧名."""
    snapshots = _without_old_originals({"架空新": "2024-03-01", "架空旧": "2024-05-01"}, main)
    decided = settle_current_name({**snapshots, "minnano": ActorMetadata(name="架空旧")}, None, "架空旧")
    assert decided is None or decided.name == "架空旧"


def test_name_taken_from_another_pages_alias_stays() -> None:
    """旧名没有原创、avbase 别名里也没有, 只在别站页面的别名里: 改到 avbase 主名后仍停得住."""
    snapshots = _without_old_originals({"架空新": "2024-03-01"}, "架空新")
    avbase = snapshots["avbase"].model_copy(update={"aliases": []})
    pages = {"avbase": avbase, "javstash": ActorMetadata(name="架空新", aliases=["架空旧"])}
    first = settle_current_name(pages, None, "架空旧")
    assert first is not None and first.name == "架空新"

    again = settle_current_name(pages, None, "架空新")
    assert again is not None and again.name == "架空新"


def test_computed_current_name_does_not_count_as_an_updated_main_name() -> None:
    """avbase 的 ``current_name`` 是按作品算的: minnano 与 avbase 页面主名都还是展示名时照样不改."""
    snapshots = _original(_moved(*_THREE), current="架空他", javstash="架空新", minnano="架空旧")
    decided = settle_current_name(snapshots, None, "架空旧")
    assert decided is None or decided.name == "架空旧"


def test_computed_current_name_does_not_lift_the_later_unsettled_work() -> None:
    """更晚还有认不出的作品署着旧名时要的是 avbase 页面主名, 算出来的 ``current_name`` 不算."""
    snapshots = _original(_moved(*_THREE), current="架空新", javstash="架空旧", javdb="架空旧")
    avbase = snapshots["avbase"].model_copy(update={"credited_names": {"架空旧": "2025-06-01", "架空新": "2024-03-01"}})
    vouching = ActorMetadata(name="架空旧", aliases=["架空新"])
    decided = settle_current_name({**snapshots, "avbase": avbase, "wikipedia": vouching}, None, "架空旧")
    assert decided is None or decided.name == "架空旧"


def _credited_after(main: str) -> dict[str, ActorMetadata]:
    """新名之后还有认不出是不是原创的作品署着旧名; ``main``: avbase 的主名."""
    snapshots = _original(_moved(*_THREE), javstash="架空新")
    dated = {"架空旧": "2025-06-01", "架空新": "2024-03-01"}
    avbase = snapshots["avbase"].model_copy(
        update={"name": main, "aliases": ["架空旧", "架空新"], "credited_names": dated}
    )
    return {**snapshots, "avbase": avbase}


@pytest.mark.parametrize(("main", "expected"), [("架空旧", "架空旧"), ("架空新", "架空新")])
def test_later_unsettled_work_under_the_old_name_needs_the_main_name(main: str, expected: str) -> None:
    decided = settle_current_name(_credited_after(main), None, "架空旧")
    assert (decided.name if decided is not None else "架空旧") == expected


def test_a_name_both_updated_sites_agree_on_is_not_held_back() -> None:
    """已按原创改到的名字不挡住下一次改名: minnano 与 avbase 又一致写着更新的名字."""
    snapshots = _original(_moved(*_THREE), javstash="架空新", minnano="架空再")
    avbase = snapshots["avbase"].model_copy(update={"name": "架空再", "aliases": ["架空旧", "架空新"]})
    decided = settle_current_name({**snapshots, "avbase": avbase}, None, "架空新")
    assert decided is not None and decided.name == "架空再"


@pytest.mark.parametrize(
    ("short", "old", "later", "held"),
    [
        pytest.param("ERIKA", "2019-01-10", "2025-04-11", True, id="现名之后署罗马字短名"),
        pytest.param("みやむ", "2019-01-10", "2025-04-11", True, id="现名之后署只有名的短假名"),
        pytest.param("ERIKA", "2025-06-01", "2025-04-11", False, id="短名比现名早: 不提"),
        pytest.param("ゆら", "2019-01-10", "2025-04-11", False, id="短名是现名的一部分: 不提"),
    ],
)
def test_newer_short_name_is_not_dropped_silently(short: str, old: str, later: str, held: bool) -> None:
    avbase = ActorMetadata(name="最上ゆら", solo_credits={"最上ゆら": [[old, "ZZA-001"]], short: [[later, "ZZB-002"]]})
    snapshots = {"avbase": avbase, "minnano": ActorMetadata(name="最上ゆら", aliases=[short])}
    decided = settle_current_name(snapshots, None, "最上ゆら")
    doubted = decided is not None and bool(decided.doubt)
    assert doubted is held
    if held:
        assert decided is not None
        assert (decided.name, decided.other) == ("最上ゆら", short)


@pytest.mark.parametrize(
    ("numbers", "main_new", "main_old", "backed"),
    [
        (["AAA-001"], [], [], False),  # 只在一个片商用过 (955)
        (["AAA-001"], ["minnano"], [], True),  # 一个片商的作品署名加一个资料站主名, 两个独立来源
        (["AAA-001"], ["gfriends"], [], False),  # 图片源不算
        (["AAA-001", "BBB-001"], ["minnano"], [], True),
        (["AAA-001"], ["minnano", "javdb"], [], True),  # 两个独立站的主名
        (["AAA-001", "BBB-001"], [], ["minnano", "javdb"], True),  # 两个片商用过就够
    ],
)
def test_a_new_name_needs_a_second_independent_source(
    numbers: list[str], main_new: list[str], main_old: list[str], backed: bool
) -> None:
    """(fork) 换主名要两个独立来源."""
    from amane.aggregate.latest_stage_name import second_source_missing  # 函数内导入: 别的用例在修前代码上也能跑

    credits = {"架空新": [["2026-01-01", number] for number in numbers]}
    snapshots = {"avbase": ActorMetadata(name="架空旧", solo_credits=credits)}
    for site in main_new:
        snapshots[site] = ActorMetadata(name="架空新")
    for site in main_old:
        snapshots[site] = ActorMetadata(name="架空旧", aliases=["架空新"])
    found = second_source_missing("架空新", "架空旧", snapshots, None)
    assert (found is None) is backed


def test_a_fill_only_page_does_not_back_a_new_name() -> None:
    from amane.aggregate.latest_stage_name import second_source_missing  # 函数内导入: 别的用例在修前代码上也能跑

    credits = {"架空新": [["2026-01-01", "AAA-001"]]}
    snapshots = {
        "avbase": ActorMetadata(name="架空旧", solo_credits=credits),
        "minnano": ActorMetadata(name="架空新"),
    }
    assert second_source_missing("架空新", "架空旧", snapshots, None, fill_only={"minnano"}) is not None


def test_a_name_in_the_old_nfo_is_not_a_second_source() -> None:
    """(fork, 用户 12-19) 旧 NFO 里的名字不算来源、不计数、不当第二来源."""
    from amane.aggregate.latest_stage_name import second_source_missing

    snapshots = {
        "avbase": ActorMetadata(name="架空旧", solo_credits={"架空新": [["2026-01-01", "AAA-001"]]}),
        "local_nfo": ActorMetadata(name="架空新"),
    }
    assert second_source_missing("架空新", "架空旧", snapshots, None) is not None


def test_the_old_nfo_does_not_veto_a_name_other_sources_give() -> None:
    """(fork, 用户 12-19) 旧 NFO 简介写的改名不能否掉别的来源给的名字 (那也是拿它当依据)."""
    from amane.aggregate.latest_stage_name import rename_unsupported

    snapshots = {
        "avbase": ActorMetadata(name="架空旧", solo_credits={"架空新": [["2026-01-01", "AAA-001"]]}),
        "minnano": ActorMetadata(name="架空新"),
        "local_nfo": ActorMetadata(name="架空旧", overview="架空新は後に「架空旧」に改名"),
    }
    assert rename_unsupported("架空新", "架空旧", snapshots, None, works_index=WorkIndex()) is None


def test_a_name_used_earlier_is_not_taken_however_many_makers_reuse_it() -> None:
    """(fork) 834: 新名在现名之前就用过, 两家片商重新署它也不自动改."""
    credits = {
        "架空新": [["2018-01-01", "AAA-001"], ["2026-01-01", "BBB-002"], ["2026-02-01", "CCC-003"]],
        "架空旧": [["2020-01-01", "DDD-004"]],
    }
    snapshots = {
        "avbase": ActorMetadata(name="架空旧", solo_credits=credits),
        "minnano": ActorMetadata(name="架空旧", aliases=["架空新"]),
    }
    decided = settle_current_name(snapshots, None, "架空旧", works_index=WorkIndex())
    assert decided is not None and (decided.name, decided.other) == ("架空旧", "架空新")
    assert decided.doubt


def test_a_staff_name_behind_a_year_mark_is_still_a_role_name() -> None:
    """(fork) 2900: 「部」与人名之间夹着「中途1年目」."""
    assert _is_role_name("架空優利", "SOD性科学ラボ 営業部 中途1年目 架空優利")
    assert not _is_role_name("架空優利", "部活の後輩 架空優利")


def test_compilation_packs_do_not_count_as_the_latest_use() -> None:
    """(fork) 合辑、旧素材再编辑的署名不参与「谁是最新的名字」."""
    snapshots = {
        "avbase": ActorMetadata(name="架空旧", solo_credits={"架空旧": [["2026-01-01", "AAA-001"]]}),
        "minnano": ActorMetadata(name="架空旧", aliases=["架空新"]),
    }
    credits = {"架空新": [["2026-02-01", "BBB-001"]]}
    snapshots["javdb"] = ActorMetadata(name="架空旧", solo_credits=credits)
    snapshots["avbase"] = snapshots["avbase"].model_copy(
        update={"solo_credits": {**snapshots["avbase"].solo_credits, **credits}}
    )
    index = WorkIndex([WorkRecord("BBB-001", title="【お得パック】架空新")])
    names = [p.name for p in name_usage(snapshots, None, "架空旧", works_index=index)]
    assert names == ["架空旧"]
