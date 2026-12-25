"""别名清洗: 同名区分年份的写法留下, 连写的拆开, 普通词丢掉."""

import pytest

from amane.parsing.alias_clean import (
    RULE_COMMON_WORD,
    RULE_CREDIT,
    clean_actor_alias,
    clean_actor_aliases,
    explain_actor_alias,
)


@pytest.mark.parametrize("alias", ["橋本ありな(2013)", "橋本ありな（2013）", "高瀬りな2020"])
def test_year_namesake_aliases_survive_title_marks_rule(alias: str) -> None:
    """合并 cast-sources-b9 的第 6 条后, 同名区分年份的别名 (半角 / 全角括号、结尾年份) 仍然保留."""
    assert clean_actor_alias(alias) == alias


@pytest.mark.parametrize(
    "value",
    ["星野ナミ(ほしのなみ) / Nami Hoshino", "鈴村あいり（すずむらあいり）/Airi Suzumura"],
)
def test_name_reading_slash_romaji_is_kept(value: str) -> None:
    """「名字(读音) / 罗马字」: 长度判断不算罗马字那一段, 不误删."""
    assert clean_actor_alias(value) == value


def test_slash_inside_brackets_is_still_one_fragment() -> None:
    assert clean_actor_alias("星野(果奈(舞ワイフ)/Hoshino Kana)") is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("花野ひかり、星野ひかり", ["花野ひかり", "星野ひかり"]),
        ("【重複】花野あゆみ＝星野綾", ["花野あゆみ", "星野綾"]),
        ("花野りむ【登録重複】", ["花野りむ"]),
        ("花野麗（星野麗）-", ["花野麗", "星野麗"]),
        ("花野エリー（星野エリー、月野香）", ["花野エリー", "星野エリー", "月野香"]),
        ("HANANO（ホシ、HOSHI）", ["HANANO", "ホシ", "HOSHI"]),
        ("花野（星野めぐみ）", ["花野", "星野めぐみ"]),
        ("花野香（月ワイフ）", ["花野香（月ワイフ）"]),  # 带片假名的一段多是厂牌名, 分不清不拆
        ("花野香（現役女子大生）", ["花野香（現役女子大生）"]),
        ("花野香（人妻、熟女）", ["花野香（人妻、熟女）"]),
        ("花野香（星野）", ["花野香（星野）"]),  # 一段又太短: 可能是姓、地名或称呼
        ("花野香（2013）", ["花野香（2013）"]),
        ("花野香(S1・2006年)", ["花野香"]),  # 带年份的出处注记去掉
        ("ジュリア・ロバーツ＝スミス", ["ジュリア・ロバーツ＝スミス"]),  # 外国人名里的「＝」是连字符
        ("KAHO＝夏帆", ["KAHO＝夏帆"]),
        ("花野くらら、はなのくらら", ["花野くらら", "はなのくらら"]),
        ("花野香,はなのかおり", ["花野香", "はなのかおり"]),
        ("Hanano, Kaori", ["Hanano, Kaori"]),  # 罗马字的「姓, 名」不拆
        ("花野、A", ["花野、A"]),  # 有一段不像名字: 不拆
        ("花野、花野", ["花野"]),
        ("花野あい、", ["花野あい"]),
        ("", []),
    ],
)
def test_joined_names_are_split_before_cleaning(value: str, expected: list[str]) -> None:
    assert clean_actor_aliases(value) == expected


@pytest.mark.parametrize(
    "value", ["アイドル", "元アイドル", "ｱｲﾄﾞﾙ", "黒ギャル", "ホテヘル", "ソープ", "イメージビデオ", "女教師", "熟女"]
)
def test_words_that_are_not_names_are_dropped(value: str) -> None:
    """整条是职业说明、店铺业种或影片类别名: 不是名字."""
    assert explain_actor_alias(value) == (None, RULE_COMMON_WORD)


@pytest.mark.parametrize(
    "value", ["アイドルあやか", "モデル花野", "花野メイド", "さやか", "ギャル花野", "妹", "熟女花野", "KAHO"]
)
def test_names_containing_common_words_are_kept(value: str) -> None:
    """只比整条; 一个字的类别名可能就是艺名, 不比."""
    assert explain_actor_alias(value) == (value, None)


@pytest.mark.parametrize(
    "value",
    [
        "花野かおり素人",
        "かおり素人",
        "素人Y",
        "素人Ｙ",
        "個撮ナンパ#試験ギャル",
        "巨尻女子プロレスラー花野香",
        "花野さん人妻ランジェリーナ",
    ],
)
def test_amateur_credits_and_glued_titles_are_dropped(value: str) -> None:
    assert explain_actor_alias(value) == (None, RULE_CREDIT)


@pytest.mark.parametrize(
    "value",
    [
        "素人かおり",  # 别的站照署名列的名字
        "人妻かおり",
        "祐天寺ドレミファ千歳可愛衣夏菜子",  # 长艺名
        "サヤカ・ガブリエル・ウメミヤ",
        "アレキスサンドラ・ロマノワ",  # 片假名外国人名里夹着「キス」
        "Kyōko Hashimoto",
        "かおり#",
    ],
)
def test_names_that_only_resemble_credits_are_kept(value: str) -> None:
    assert explain_actor_alias(value) == (value, None)


@pytest.mark.parametrize(
    "value", ["出所不明", "kanda miu20years old", "BJ レナ/일본인BJ레나", "១៊START-315", "venx-305"]
)
def test_notes_ages_codes_and_mixed_scripts_are_dropped(value: str) -> None:
    assert clean_actor_alias(value) is None


@pytest.mark.parametrize(("value", "expected"), [("青空りお(S1・2006年)", "青空りお"), ("陽葵(炉利)", "陽葵")])
def test_dated_or_slang_bracket_notes_are_stripped(value: str, expected: str) -> None:
    assert clean_actor_alias(value) == expected


@pytest.mark.parametrize("value", ["高瀬りな（2020）", "佐々木玲奈(2013)", "KAHO[夏帆]", "레나", "千歳", "青8番"])
def test_names_near_the_new_note_rules_are_kept(value: str) -> None:
    assert clean_actor_alias(value) == value
