"""日文异体字表与 ``lookup_variants``."""

from __future__ import annotations

import pytest

from amane.utils.jp_variants import MAX_VARIANTS, lookup_variants, to_standard

_PAIRS = [
    ("內", "内"),
    ("髙", "高"),
    ("﨑", "崎"),
    ("澤", "沢"),
    ("濱", "浜"),
    ("邊", "辺"),
    ("眞", "真"),
    ("德", "徳"),
    ("嶋", "島"),
    ("\U00020bb7", "吉"),
]


@pytest.mark.parametrize(("old", "new"), _PAIRS)
def test_to_standard_maps_variants(old: str, new: str) -> None:
    assert to_standard(f"x{old}y") == f"x{new}y"


def test_default_direction_is_variant_to_standard_only() -> None:
    """标准字不会被全表反向展开成旧字体: 「万」在 OpenCC 表里有旧字体「萬」, 但不在人名白名单里."""
    assert lookup_variants("万田") == ["万田"]
    # 白名单里的人名旧字体才反向展开 (沢 -> 澤), 且一次只换一处.
    assert lookup_variants("沢井")[:2] == ["沢井", "澤井"]


def test_whitelist_old_forms_are_all_known_variants() -> None:
    from amane.utils.jp_variants import _TO_OLD

    for standard, olds in _TO_OLD.items():
        for old in olds:
            assert to_standard(old) == standard, (standard, old)


def test_lookup_variants_original_first_and_deduped() -> None:
    out = lookup_variants("竹內真琴")
    assert out[0] == "竹內真琴"
    assert out[1] == "竹内真琴"  # U+5167 -> U+5185
    assert len(out) == len(set(out))


def test_plain_name_has_no_variants() -> None:
    assert lookup_variants("AIKA") == ["AIKA"]
    assert lookup_variants("つぼみ") == ["つぼみ"]
    assert lookup_variants("") == [""]


def test_variants_are_capped_and_never_simplified_chinese() -> None:
    name = "澤濱邊眞德嶋髙內"
    out = lookup_variants(name)
    assert out[0] == name and len(out) <= MAX_VARIANTS + 1
    assert all("泽" not in v and "滨" not in v for v in out)
    assert len(lookup_variants(name, limit=2)) == 3


def test_nfkc_compat_ideograph_folds_first() -> None:
    assert lookup_variants("﨑田")[:2] == ["﨑田", "崎田"]


def test_standard_direction_slots_before_old_forms() -> None:
    from amane.utils.jp_variants import old_form_variants, standard_variants

    assert standard_variants("竹內真琴") == ["竹内真琴"]
    assert old_form_variants("竹內真琴") == ["竹内眞琴"]
    assert lookup_variants("竹內真琴", limit=1) == ["竹內真琴", "竹内真琴"]
