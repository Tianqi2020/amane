"""名字写法变体: 假名折叠、罗马字归一键、依据与把握度 (样例与当前库里的名字无关)."""

import pytest

from amane.utils.name_variants import (
    KANA,
    ROMAJI,
    Reading,
    VariantEvidence,
    evidence_reason,
    find_variant_groups,
    kana_fold,
    kana_key,
    latin_name_fits,
    romaji_keys,
    variant_matches,
)


@pytest.mark.parametrize(
    ("raw", "folded"),
    [
        ("あいか", "アイカ"),
        ("ｱｲｶ", "アイカ"),
        ("ぱーてぃー", "パーティー"),
        ("コーヒー", "コーヒー"),
        ("コ－ヒ―", "コーヒー"),
        ("らーめん", "ラーメン"),
        ("Aika-あいか", "Aika-アイカ"),
        ("北條あいか", "北條アイカ"),
    ],
)
def test_kana_fold(raw: str, folded: str) -> None:
    assert kana_fold(raw) == folded
    assert kana_fold(folded) == folded  # 幂等


def test_kana_key_ignores_script_space_and_dots() -> None:
    assert kana_key("さとう はるき") == kana_key("サトウ・ハルキ") == kana_key("ｻﾄｳﾊﾙｷ")


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("さとう はるき", "Sato Haruki"),
        ("さとう はるき", "Satou Haruki"),
        ("さとう はるき", "Satō Haruki"),
        ("さとう はるき", "SATOH HARUKI"),
        ("Satou Haruki", "Sato Haruki"),
        ("しんじ", "Shinji"),
        ("しんじ", "Sinzi"),
        ("きっど", "Kiddo"),
        ("ほんま", "Homma"),
        ("ほんま", "Honma"),
        ("ティファ", "Tifa"),
        ("ゆうき", "Yuki"),
        ("ゆうき", "Yūki"),
        ("じゅん", "Jun"),
        ("じゅん", "Zyun"),
        ("しゃおり", "Shaori"),
        ("しゃおり", "Syaori"),
        ("ちあき", "Tiaki"),
        ("つばさ", "Tubasa"),
        ("ふみ", "Humi"),
        ("しんいち", "Shin'ichi"),
        ("ヴィクトリア", "Bikutoria"),
        ("アンナ", "Anna"),
        ("かんな", "Kanna"),
        ("れいな", "Reina"),
        ("きっど", "Kiddo"),
        ("ふぁいと", "Faito"),
        ("みゆ", "Miyu"),
    ],
)
def test_same_name_in_different_scripts_is_found(a: str, b: str) -> None:
    assert variant_matches(a, b), (a, b)


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Aika", "Aiko"),
        ("あいか", "あいこ"),
        ("あいか", "Aiko"),
        ("さとう はるき", "Sato Haruka"),
        ("ティファ", "Tofa"),
        ("きっど", "Kito Kid"),
        ("アンナ", "アナ"),
        ("かんな", "かな"),
        ("Kanna", "Kana"),
        ("れいな", "れな"),
        ("Reina", "Rena"),
        ("えいみ", "えみ"),
        ("Keiko", "Keko"),
        ("さき", "さっき"),
        ("ティナ", "チナ"),
        ("アイカ", "アイコ"),
        ("ゆうき", "ゆき"),  # 假名对假名只认纯写法差异, 长音有无不算 (ゆうき 与 ゆき 在假名里是不同读音)
        ("Aika", "AIKA"),  # 只差大小写: match_key 已管, 不算新依据
        ("Aika Sato", "aika  sato"),
        ("北條", "北条"),  # 汉字写法不在此管 (match_key 管繁简)
        ("三上悠亜", "みかみゆあ"),  # 汉字不推断读音
    ],
)
def test_different_names_are_not_matched(a: str, b: str) -> None:
    assert variant_matches(a, b) == []


def test_kana_vs_kana_reports_kana_with_highest_confidence() -> None:
    assert variant_matches("あいか", "アイカ") == [VariantEvidence(KANA, 0.9)]
    assert variant_matches("ﾊﾟｰﾃｨｰ", "ぱーてぃー") == [VariantEvidence(KANA, 0.9)]


def test_romaji_vs_kana_reports_romaji() -> None:
    assert variant_matches("あいか", "Aika") == [VariantEvidence(ROMAJI, 0.8)]
    assert variant_matches("Sato", "Satou") == [VariantEvidence(ROMAJI, 0.8)]


def test_name_order_only_difference_has_lower_confidence() -> None:
    [found] = variant_matches("Haruki Sato", "Sato Haruki")
    assert (found.kind, found.confidence, found.detail) == (ROMAJI, 0.7, "order")
    [found] = variant_matches("はるき さとう", "Sato Haruki")
    assert (found.kind, found.confidence, found.detail) == (ROMAJI, 0.7, "order")
    [found] = variant_matches("Haruki Satou", "Sato Haruki")
    assert found.confidence == 0.7


def test_romaji_keys_contents() -> None:
    assert romaji_keys("さとう はるき") == {"satoharuki", "harukisato"}
    assert romaji_keys("Aika") == {"aika"}
    assert romaji_keys("北條あいか") == set()
    assert romaji_keys("") == set()
    assert romaji_keys("----") == set()
    # 三段以上的名字不做颠倒
    assert len(romaji_keys("Ann Marie Sato")) == 1


def test_reading_from_external_source() -> None:
    readings = {"東城カノア": [Reading("東城カノア", "r18dev", kana="とうじょうかのあ", romaji="Toujou Kanoa")]}
    [found] = variant_matches("東城カノア", "トウジョウ カノア", readings)
    assert (found.kind, found.confidence) == ("READING:r18dev", 0.7)
    assert variant_matches("東城カノア", "Tojo Kanoa", readings)
    assert variant_matches("東城カノア", "とうじょう かのお", readings) == []
    assert variant_matches("東城カノア", "トウジョウ カノア") == []  # 没有读音来源就没有依据


def test_two_kanji_spellings_with_the_same_reading() -> None:
    readings = {
        "北條麻妃": [Reading("北條麻妃", "r18dev", kana="ほうじょうまき")],
        "北条麻妃": [Reading("北条麻妃", "r18dev", kana="ほうじょうまき")],
    }
    assert [e.kind for e in variant_matches("北條麻妃", "北条麻妃", readings)] == []  # 繁简键相同, 本来就归 match_key
    readings["北城真紀"] = [Reading("北城真紀", "r18dev", kana="ほうじょうまき")]
    assert variant_matches("北條麻妃", "北城真紀", readings) == []  # 两个汉字名字不靠读音配对


@pytest.mark.parametrize(
    ("evidence", "text"),
    [
        (VariantEvidence(KANA, 0.9), "平假名/片假名写法不同"),
        (VariantEvidence(ROMAJI, 0.8), "罗马字与假名对应"),
        (VariantEvidence("READING:r18dev", 0.7), "读音对应（来源 r18dev）"),
    ],
)
def test_evidence_reason(evidence: VariantEvidence, text: str) -> None:
    assert evidence_reason(evidence) == text


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("ちぢみ", "ちじみ"),
        ("つづき", "つずき"),
        ("をか", "おか"),
        ("ヴィ", "ビ"),
        ("ヴァイオレット", "バイオレット"),
        ("トーキョー", "トウキョウ"),
        ("とーきょー", "トウキョウ"),
        ("コーヒー", "コウヒイ"),
        ("さとお", "さとう"),
    ],
)
def test_kana_pairs_only_accept_pure_spelling_differences(a: str, b: str) -> None:
    assert [e.kind for e in variant_matches(a, b)] == [KANA]


@pytest.mark.parametrize("raw", ["コ--ヒ-", "ア-ー-", "ｱｰｰ", "ぱ−−てぃ――", "あ‐‐"])
def test_kana_fold_is_idempotent_for_dash_runs(raw: str) -> None:
    once = kana_fold(raw)
    assert kana_fold(once) == once == kana_fold(kana_fold(once))


def test_reading_never_pairs_two_han_names_and_needs_the_other_side_to_have_romaji_keys() -> None:
    same_sound = {
        "佐藤由美": [Reading("佐藤由美", "r18dev", kana="さとうゆみ")],
        "佐藤裕美": [Reading("佐藤裕美", "r18dev", kana="さとうゆみ")],
    }
    assert variant_matches("佐藤由美", "佐藤裕美", same_sound) == []
    assert [e.kind for e in variant_matches("佐藤由美", "さとう ゆみ", same_sound)] == ["READING:r18dev"]
    # 汉字假名混写的名字没有自身罗马字键, 也能靠读音配对
    mixed = {"葵つかさ": [Reading("葵つかさ", "r18dev", romaji="Aoi Tsukasa")]}
    assert [e.kind for e in variant_matches("葵つかさ", "Aoi Tsukasa", mixed)] == ["READING:r18dev"]
    assert [e.kind for e in variant_matches("葵つかさ", "葵ツカサ")] == [KANA]


def test_several_readings_per_name_any_may_match() -> None:
    readings = {"東城": [Reading("東城", "r18dev", kana="ひがしじょう"), Reading("東城", "r18dev", kana="とうじょう")]}
    assert variant_matches("東城", "トウジョウ", readings)
    assert variant_matches("東城", "ひがしじょう", readings)
    assert variant_matches("東城", "さとう", readings) == []


def test_find_variant_groups_buckets_and_splits() -> None:
    names = [
        "さとう はるき",
        "Sato Haruki",
        "Haruki Satou",
        "あいか",
        "アイカ",
        "Aiko",
        "Aika Lee",
        "佐藤由美",
        "佐藤裕美",
        "サトウ ユミ",
    ]
    readings = {
        "佐藤由美": [Reading("佐藤由美", "r18dev", kana="さとうゆみ")],
        "佐藤裕美": [Reading("佐藤裕美", "r18dev", kana="さとうゆみ")],
    }
    groups = {tuple(sorted(g.names)): g for g in find_variant_groups(names, readings)}
    assert ("Haruki Satou", "Sato Haruki", "さとう はるき") in groups
    assert ("あいか", "アイカ") in groups
    # 两个同音汉字名字各自挂到假名名字上, 不连在一起
    assert ("サトウ ユミ", "佐藤由美") in groups and ("サトウ ユミ", "佐藤裕美") in groups
    assert not any({"佐藤由美", "佐藤裕美"} <= set(g) for g in groups)
    assert not any("Aiko" in g or "Aika Lee" in g for g in groups)


def test_oversized_family_is_split_into_kana_subgroup_instead_of_dropped() -> None:
    family = ["Satou", "Sato", "Satoh", "Satō", "Satoo", "Satô", "さとう", "サトウ", "さとお", "Sa-toh"]
    groups = find_variant_groups(family, max_group=4)
    assert [sorted(g.names) for g in groups if KANA in {e.kind for e in g.evidence}] == [
        sorted(["さとう", "サトウ", "さとお"])
    ]


def _kanji_readings(kana: str, *names: str) -> dict[str, list[Reading]]:
    return {name: [Reading(name, "r18dev", kana=kana)] for name in names}


def test_reading_links_produce_only_pairs_with_one_representative() -> None:
    names = ["Ai", "あい", "アイ", "愛", "藍", "亜衣", "真奈"]
    readings = {
        **_kanji_readings("あい", "愛", "藍", "亜衣"),
        "真奈": [Reading("真奈", "r18dev", kana="まな"), Reading("真奈", "r18dev", kana="あい")],
    }
    groups = {tuple(sorted(g.names)) for g in find_variant_groups(names, readings)}
    kana_group = tuple(sorted(["Ai", "あい", "アイ"]))
    assert kana_group in groups
    pairs = [g for g in groups if len(g) == 2 and any(n in {"愛", "藍", "亜衣", "真奈"} for n in g)]
    assert sorted(pairs) == sorted(tuple(sorted((han, "あい"))) for han in ("愛", "藍", "亜衣", "真奈"))
    assert all(set(g) == {"Ai", "あい", "アイ"} or len(g) == 2 for g in groups)


def test_representative_prefers_kana_then_weight_then_name() -> None:
    names = ["Mana", "Maná", "愛"]
    readings = _kanji_readings("まな", "愛")
    [group] = find_variant_groups(["Mana", "Mana-x", "愛"], readings, weights={"Mana": 1})
    assert group.names == {"愛", "Mana"}
    heavy = find_variant_groups(["Aaa Mana", "Mana", "愛"], readings, weights={"Aaa Mana": 0, "Mana": 5})
    assert {frozenset(g.names) for g in heavy} == {frozenset({"愛", "Mana"})}
    del names


def test_many_same_reading_han_names_do_not_swamp_the_bucket() -> None:
    han = [f"愛{chr(0x4E00 + i)}" for i in range(45)]
    readings = _kanji_readings("あい", *han)
    groups = {tuple(sorted(g.names)) for g in find_variant_groups(["Ai", "あい", "アイ", *han], readings)}
    assert tuple(sorted(["Ai", "あい", "アイ"])) in groups
    assert not any(sum(n in han for n in g) >= 2 for g in groups)


@pytest.mark.parametrize(
    ("a", "b"),
    [("葵つかさ", "葵ツカサ"), ("佐藤ゆい", "佐藤ユイ"), ("小川ひなた", "小川ヒナタ")],
)
def test_mixed_han_kana_names_group_by_kana_fold(a: str, b: str) -> None:
    """汉字+假名混写名之间也要分组 (不能当成纯汉字名只和非汉字比)."""
    groups = find_variant_groups([a, b, "無関係太郎"])
    assert [g.names for g in groups] == [frozenset({a, b})]
    assert groups[0].evidence[0].kind == "KANA"


@pytest.mark.parametrize(
    ("name", "latin", "fits"),
    [
        ("叶ライラ", "Raira Kano", True),
        ("叶ライラ", "Kano Raira", True),
        ("叶ライラ", "Lyra Kano", False),
        ("叶ライラ", "Raira", False),  # 只有名
        ("叶ライラ", "叶 Raira", False),
        ("さくらまひる", "Mahiru Sakura", False),  # 没有汉字的姓, 走读音对应
        ("櫻まひる", "Mahiru Sakura", True),
        ("宮あい", "Ai Miya", False),  # 名太短
        ("", "", False),
    ],
)
def test_latin_name_fits(name: str, latin: str, fits: bool) -> None:
    assert latin_name_fits(name, latin) is fits
