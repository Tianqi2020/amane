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
    assert len(data["fold"]) == 283
    assert set(data["ambiguous"]) == set("叙台尽弁弥当戯挙芸") | set("予欠浜糸缶慎瓶郎")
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


@pytest.mark.parametrize(
    "pair", [("予定", "豫定"), ("欠点", "缺点"), ("浜辺", "濱辺"), ("糸車", "絲車"), ("缶詰", "罐詰")]
)
def test_characters_that_are_different_in_chinese_only_match_loosely(pair: tuple[str, str]) -> None:
    first, second = pair
    assert variant_key(first) != variant_key(second)
    assert loose_key(first) == loose_key(second)


def test_near_difference_needs_every_changed_char_to_be_han() -> None:
    assert "一个汉字" in (near_difference("宝瀬博教さん", "宮瀬博教さん") or "")
    assert "一个汉字" not in (near_difference("宝瀬博教さん", "宝瀬博教ざん") or "")


def _naive_pairs(keys: list[str]) -> set[tuple[str, str]]:
    ordered = sorted({k for k in keys if len(k) >= 4})
    return {
        (a, b)
        for i, a in enumerate(ordered)
        for b in ordered[i + 1 :]
        if abs(len(a) - len(b)) <= 2 and near_difference(a, b) is not None
    }


def test_near_pairs_matches_pairwise_comparison() -> None:
    keys = [
        "スーパーモデル学園", "スパーモデル学園", "スーパーモデル学院", "ブラック企業物語", "ブラツク企業物語",
        "痴漢電車大全集1", "痴漢電車大全集2", "痴漢電車大全集10", "宝瀬博教さん", "宮瀬博教さん", "宮瀬博教",
        "完全に無関係な名前", "まったく別のなまえ", "abcd", "abce", "abc",
        "ああいうえおかきくけ", "いあいうえおかきくけ", "ああいうえおかきくけこ", "あいうえおかきくけ",
    ]  # fmt: skip
    assert {(a, b) for a, b, _r in near_pairs(keys)} == _naive_pairs(keys)


def test_near_pairs_scales_to_many_names() -> None:
    import random
    import time

    rng = random.Random(7)
    heads = [f"{rng.choice('あいうえおかきくけこ')}{rng.choice('さしすせそたちつてと')}" for _ in range(30)]
    body = "ぁあいうえおかきくけこさしすせそたちつてとなにぬねのはひふへほまみむめもやゆよらりるれろわをん"
    keys = {rng.choice(heads) + "".join(rng.choice(body) for _ in range(rng.randint(5, 10))) for _ in range(20000)}
    started = time.monotonic()
    near_pairs(keys)
    assert time.monotonic() - started < 15


def test_near_pairs_finds_only_close_names() -> None:
    keys = [variant_key(n) for n in ("スーパーモデル", "スパーモデル", "全然違う名前です")]
    found = near_pairs(keys)
    assert len(found) == 1
    assert "长音" in found[0][2]


def test_variant_key_ignores_trailing_punctuation_and_custom_marker() -> None:
    assert variant_key("ヲタサーの姫。") == variant_key("ヲタサーの姫")
    assert variant_key("最高！") == variant_key("最高!") == variant_key("最高")
    assert variant_key("(自定义)優等生調教") == variant_key("優等生調教")
    assert variant_key("（自定义）原作") == variant_key("原作")
    # 中间的标点不忽略; 整个名字只有标点时保留
    assert variant_key("あ。い") != variant_key("あい")
    assert variant_key("。") == "。"
