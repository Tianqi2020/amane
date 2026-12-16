import json
from importlib.resources import files

import pytest

from amane.utils.name_key import match_key
from amane.utils.name_variant_key import loose_key, near_difference, near_pairs, variant_key

SAME = [
    ("気", "氣"),
    ("気", "气"),
    ("モデル学園", "モデル學園"),
    ("広瀬ゆり", "廣瀬ゆり"),
    ("OFFICE K」S", "OFFICE K’S"),
    ("OFFICE K」S", "OFFICE K'S"),
    ("Moodyz", "MOODYZ"),
]


@pytest.mark.parametrize(("first", "second"), SAME)
def test_variant_key_treats_glyph_and_apostrophe_variants_as_same(first: str, second: str) -> None:
    assert variant_key(first) == variant_key(second)


def test_variant_key_is_a_superset_of_match_key() -> None:
    assert match_key("Moodyz") == match_key("MOODYZ")
    assert variant_key("三上 悠亜") == variant_key("三上悠亜")


def test_table_is_generated_data_with_ambiguous_characters_kept_apart() -> None:
    data = json.loads(files("amane.data").joinpath("jp_old_variants.json").read_text(encoding="utf-8"))
    assert len(data["fold"]) == 291
    assert set(data["ambiguous"]) == set("叙台尽弁弥当戯挙芸")
    assert not set(data["fold"]) & set(data["ambiguous"])


@pytest.mark.parametrize("pair", [("芸能", "藝能"), ("挙動", "擧動")])
def test_ambiguous_characters_only_match_loosely(pair: tuple[str, str]) -> None:
    first, second = pair
    assert variant_key(first) != variant_key(second)
    assert loose_key(first) == loose_key(second)


def test_distinct_names_stay_distinct_in_both_keys() -> None:
    assert variant_key("SOD") != variant_key("SODSTAR")
    assert loose_key("MOODYZ DIVA") != loose_key("MOODYZ REAL")


def test_matching_brackets_are_not_apostrophes() -> None:
    assert variant_key("A(B)C") != variant_key("ABC")
    assert variant_key("「Foo」") == variant_key("(Foo)")


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        ("スーパーモデル", "スパーモデル", "长音"),
        ("エスワンナンバーワン", "エスワンナンバーワン1", None),
        ("痴漢電車1", "痴漢電車2", "末尾数字"),
        ("宝瀬博教さん", "宮瀬博教さん", "一个汉字"),
        ("ブラック企業", "ブラツク企業", "小假名"),
        ("バレンタイン", "ハレンタイン", "浊点"),
        ("完全に無関係な名前", "まったく別のなまえ", None),
        ("abc", "abd", None),
    ],
)
def test_near_difference(first: str, second: str, expected: str | None) -> None:
    reason = near_difference(variant_key(first), variant_key(second))
    if expected is None:
        assert reason is None or "差" in reason
        if first == "完全に無関係な名前" or first == "abc":
            assert reason is None
    else:
        assert reason is not None
        assert expected in reason


def test_near_difference_same_key_is_none() -> None:
    assert near_difference("abcd", "abcd") is None


def test_near_pairs_finds_only_close_names() -> None:
    keys = [variant_key(n) for n in ("スーパーモデル", "スパーモデル", "全然違う名前です")]
    found = near_pairs(keys)
    assert len(found) == 1
    assert "长音" in found[0][2]
