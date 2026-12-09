"""名字写法变体: 假名折叠、罗马字归一键、依据与把握度 (样例与当前库里的名字无关)."""

import pytest

from amane.utils.name_variants import (
    KANA,
    ROMAJI,
    Reading,
    VariantEvidence,
    evidence_reason,
    kana_fold,
    kana_key,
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
    readings = {"東城カノア": Reading("東城カノア", "r18dev", kana="とうじょうかのあ", romaji="Toujou Kanoa")}
    [found] = variant_matches("東城カノア", "トウジョウ カノア", readings)
    assert (found.kind, found.confidence) == ("READING:r18dev", 0.7)
    assert variant_matches("東城カノア", "Tojo Kanoa", readings)
    assert variant_matches("東城カノア", "とうじょう かのお", readings) == []
    assert variant_matches("東城カノア", "トウジョウ カノア") == []  # 没有读音来源就没有依据


def test_two_kanji_spellings_with_the_same_reading() -> None:
    readings = {
        "北條麻妃": Reading("北條麻妃", "r18dev", kana="ほうじょうまき"),
        "北条麻妃": Reading("北条麻妃", "r18dev", kana="ほうじょうまき"),
    }
    assert [e.kind for e in variant_matches("北條麻妃", "北条麻妃", readings)] == []  # 繁简键相同, 本来就归 match_key
    readings["北城真紀"] = Reading("北城真紀", "r18dev", kana="ほうじょうまき")
    assert [e.kind for e in variant_matches("北條麻妃", "北城真紀", readings)] == ["READING:r18dev"]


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
