"""系列清单的番号修正与同一部作品的并条选号."""

import pytest

from amane.crawlers.models import SeriesWork
from amane.crawlers.series_numbers import (
    cid_number,
    group_same_work,
    is_variant_listing,
    merge_columns,
    normalize_works,
    number_key,
    padded_cid_number,
    pick_primary,
    preferred_title,
)
from amane.crawlers.work_number import canonical_number, repair_number


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("55T28-582", "T28-582"),
        ("T28-582", "T28-582"),
        ("55T38-64", "T38-064"),
        ("T38-33", "T38-033"),
        ("SSIS00195RE-1", "SSIS-195"),
        ("1SVVRT00041REJO-1", "SVVRT-041"),
        ("1OKS00017RE-1", "OKS-017"),
        ("13DSVR-1968", "DSVR-1968"),
        ("RB-910", "RB-910"),
        ("SONE-251BOD", "SONE-251BOD"),  # 版本写法不动, 归 work_editions
        ("DORR-012TKA", "DORR-012TKA"),
        ("D1GVH-637", "D1GVH-637"),
        ("K9MIDV-556", "K9MIDV-556"),
        # MGStage 的门店码 + 商品尾巴: 与 DMM 配信 cid 拆番号同口径, 归到这部作品.
        ("107SDJS-344V", "SDJS-344"),
        ("107SDMM-192Z", "SDMM-192"),
        ("224DTSL-025", "DTSL-025"),
        ("SDDE-744-V", "SDDE-744-V"),  # 不带门店码的版本写法不动
        ("SDJS-344V", "SDJS-344V"),
        ("107SDJS-344VEC", "107SDJS-344VEC"),  # 尾巴超过 2 个字母: 认不准, 不动
    ],
)
def test_repair_number(raw: str, expected: str) -> None:
    assert repair_number(raw) == expected


def test_canonical_number_strips_store_digits_of_digit_labels() -> None:
    assert canonical_number("55T28-582") == "T28-582"
    assert canonical_number("ssis-1") == "SSIS-001"


@pytest.mark.parametrize(
    ("cid", "expected"),
    [
        ("24vdd015", "VDD-015"),
        ("h_102sbns052", "SBNS-052"),
        ("4rb910", "RB-910"),
        ("atad038", "ATAD-038"),
        (None, None),
    ],
)
def test_cid_number(cid: str | None, expected: str | None) -> None:
    assert cid_number(cid) == expected


def test_group_same_work_by_cid_and_repaired_number_without_merging_distinct_works() -> None:
    items = [
        ("VDD-015", "24vdd015"),
        ("RDTD-174", "24vdd015"),  # 同 cid
        ("55T28-582", "55t2800582"),
        ("T28-582", "55t2800582"),  # 同 cid 且修正后同号
        ("SSIS-195", "ssis00195"),
        ("SSIS00195RE-1", "ssis00195re01"),  # 修正后同号
        ("RB-910", "4rb910"),
        ("RBD-910", "rbd00910"),  # 不同 cid 不同号: 不并 (这是版本关系, 归种类判定)
        ("D1GVH-637", "d1gvh637"),
        ("D2GVH-637", "d2gvh637"),
    ]
    assert group_same_work(items) == [[0, 1], [2, 3], [4, 5]]


def test_pick_primary_prefers_number_matching_the_cid() -> None:
    items = [("ATA-038", "atad038"), ("ATAD-038", "atad038")]
    assert items[pick_primary(items, [0, 1])][0] == "ATAD-038"
    items = [("RDTD-174", "24vdd015"), ("VDD-015", "24vdd015")]
    assert items[pick_primary(items, [0, 1])][0] == "VDD-015"
    # 输入顺序不影响结果.
    items = [("55T28-582", "55t2800582"), ("T28-582", "55t2800582")]
    assert items[pick_primary(items, [0, 1])][0] == "T28-582"
    assert items[pick_primary(items, [1, 0])][0] == "T28-582"


def test_merge_columns_fills_gaps_keeps_manual_kind_and_repairs_number() -> None:
    keep = {"number": "55T38-64", "content_id": "55t3800064", "title": None, "release": "2020-01-02", "cover_url": None,
            "actors": [], "first_seen_at": "2020-05-01", "is_new": False, "in_source": False, "runtime_mins": None,
            "category_ids": [], "kind": "ORIGINAL", "kind_source": None, "kind_reason": None, "kind_of": None,
            "kind_version": 1}  # fmt: skip
    other = {**keep, "number": "T38-064", "title": "标题", "first_seen_at": "2020-01-01", "is_new": True,
             "in_source": True, "category_ids": [6003], "kind": "EDITION", "kind_source": "MANUAL",
             "kind_reason": "人工", "kind_of": "X-1", "kind_version": 0}  # fmt: skip
    merged = merge_columns([keep, other], 0)
    assert (merged["number"], merged["title"], merged["category_ids"]) == ("T38-064", "标题", [6003])
    assert (merged["first_seen_at"], merged["is_new"], merged["in_source"]) == ("2020-01-01", True, True)
    assert (merged["kind"], merged["kind_source"], merged["kind_of"]) == ("EDITION", "MANUAL", "X-1")
    unmanual = merge_columns([keep, {**other, "kind_source": "RULE"}], 0)
    assert unmanual["kind"] == "ORIGINAL"


@pytest.mark.parametrize(
    ("cid", "expected"),
    [
        ("muge000003", "MUGE-003"),
        ("1nhdtb000720", "NHDTB-720"),
        ("55t038003", "T-38003"),  # 标签里的数字要靠同一览的其它标签找回 (normalize_works)
        ("h_068mxgr001341", "MXGR-1341"),
        ("t2800595", None),  # 多出的位不是 0: 是标签里的数字
        ("ssis00497", None),
        ("13dsvr01968", None),
        ("muge00000", None),
        ("", None),
        (None, None),
    ],
)
def test_padded_cid_number(cid: str | None, expected: str | None) -> None:
    assert padded_cid_number(cid) == expected


@pytest.mark.parametrize(
    ("number", "expected"),
    [
        ("55T38-9", ("T38", 9)),
        ("T38-009", ("T38", 9)),
        ("24ID-017", ("ID", 17)),
        ("id-17", ("ID", 17)),
        ("AV-66", ("AV", 66)),
        ("MIDE824", ("MIDE", 824)),
        ("SONE-251BOD", None),
        ("SDDE-744-V", None),
        ("FC2-PPV-123", None),
        ("", None),
    ],
)
def test_number_key(number: str, expected: tuple[str, int] | None) -> None:
    assert number_key(number) == expected


@pytest.mark.parametrize(
    ("number", "cid", "title", "expected"),
    [
        ("SDJS-344", "1sdjs00344", "片名", False),
        ("SDJS-344", "1sdjs00344v", "片名", True),
        ("NHDTB-720", "1nhdtb00720b", "片名", True),
        ("107SDJS-344V", None, "片名", True),
        ("SDMM-220", None, "【特典版】片名", True),
        ("SDMM-220", None, None, False),
        ("T38-009", "55t3800009", None, False),
    ],
)
def test_is_variant_listing(number: str, cid: str | None, title: str | None, expected: bool) -> None:
    assert is_variant_listing(number, cid, title) is expected


def test_normalize_works_prefers_the_standard_product_regardless_of_order() -> None:
    """MGStage 的特典版 (``107SDJS-344V``) 与普通版同号: 不论先后都以普通版的字段为准, 封面候选两边都留."""
    special = SeriesWork(number="107SDJS-344V", title="【特典版】片名", cover_url="https://img/v.jpg")
    standard = SeriesWork(number="SDJS-344", title="片名", cover_url="https://img/n.jpg", release="2026-01-06")
    for works in ([special, standard], [standard, special]):
        [merged] = normalize_works(works)
        assert (merged.number, merged.title, merged.release) == ("SDJS-344", "片名", "2026-01-06")
        assert set(merged.covers()) == {"https://img/v.jpg", "https://img/n.jpg"}
    [only] = normalize_works([special])
    assert (only.number, only.title) == ("SDJS-344", "【特典版】片名")


def test_normalize_works_relabels_padded_cid_only_with_a_unique_digit_label() -> None:
    """``T-38003`` 按同一览的 ``T38`` 重拆; 一览里没有、或有两种可选的数字标签时不动."""

    def numbers(*works: SeriesWork) -> list[str]:
        return sorted(w.number for w in normalize_works(list(works)))

    padded = SeriesWork(number="T0-38003", content_id="55t038003")
    assert numbers(padded, SeriesWork(number="T38-033", content_id="55t3800033")) == ["T38-003", "T38-033"]
    assert numbers(padded) == ["T-38003"]
    assert numbers(padded, SeriesWork(number="T38-033"), SeriesWork(number="T3-001")) == [
        "T-38003",
        "T3-001",
        "T38-033",
    ]
    # 不是补零过多的 cid 拆出来的番号不重拆.
    assert numbers(SeriesWork(number="T-38003"), SeriesWork(number="T38-033")) == ["T-38003", "T38-033"]


@pytest.mark.parametrize(
    ("primary", "other", "expected"),
    [
        ("日本語タイトル", "English", "日本語タイトル"),
        ("English", "日本語タイトル", "日本語タイトル"),  # 英文兜底让位给日文
        ("English", "Other English", "English"),
        ("漢字のみ", "かな", "漢字のみ"),
        (None, "English", "English"),
        ("", None, ""),
        (None, None, None),
        ("English", None, "English"),
        ("English", "", "English"),
        # 只有括号标注里有日文: 不算日文标题, 罗马字片名照旧.
        ("First Impression", "First Impression （ブルーレイディスク）", "First Impression"),
        ("Device BEST vol.1", "Device BEST vol.1（2枚組）", "Device BEST vol.1"),
        ("English", "【FANZA限定】日本語タイトル", "【FANZA限定】日本語タイトル"),
    ],
)
def test_preferred_title(primary: str | None, other: str | None, expected: str | None) -> None:
    assert preferred_title(primary, other) == expected


def test_merging_keeps_japanese_title_over_english_fallback() -> None:
    """r18 同一部有只带英文标题的行 (兜底) 与带日文标题的行: 不论哪条为准, 并完都是日文标题."""
    english = SeriesWork(number="TRE-081", content_id="118tre00081", title="Best Of Collection")
    japanese = SeriesWork(number="TRE-081", content_id="118tre081", title="日本語のタイトル")
    for works in ([english, japanese], [japanese, english]):
        [merged] = normalize_works(works)
        assert merged.title == "日本語のタイトル"
    keep = {"number": "TRE-081", "content_id": "118tre00081", "title": "Best Of Collection"}
    assert merge_columns([keep, {**keep, "title": "日本語のタイトル"}], 0)["title"] == "日本語のタイトル"
