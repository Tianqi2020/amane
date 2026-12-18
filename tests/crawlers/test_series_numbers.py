"""系列清单的番号修正与同一部作品的并条选号."""

import pytest

from amane.crawlers.series_numbers import cid_number, group_same_work, merge_columns, pick_primary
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
