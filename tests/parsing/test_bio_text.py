"""简介与一句话介绍的文字清理. 全部用编的名字."""

from __future__ import annotations

import pytest

from amane.db.actor_overview import text_language
from amane.lineage.translation_link import carried_by, successor_row
from amane.parsing.bio_text import (
    drop_conflicting_date,
    drop_other_birthday,
    intro_tagline,
    not_intro_tagline,
    strip_page_markup,
)
from amane.utils.text import strip_promo_boilerplate


def test_page_markup_is_removed() -> None:
    text = "山田花子是演员。.mw-parser-output .hlist dl,.mw-parser-output ul{margin:0;padding:0}.mw-parser-output dt{display:inline}现居东京。[编辑]"
    assert strip_page_markup(text) == "山田花子是演员。现居东京。"
    plain = "她说{这样}就好。"
    assert strip_page_markup(plain) == plain


@pytest.mark.parametrize(
    ("value", "intro"),
    [("日本のAV女優", True), ("Japanese model", True), ("2014", False), ("HANAKO", False), ("山田花子", False)],
)
def test_only_descriptions_are_taglines(value: str, intro: bool) -> None:
    assert intro_tagline(value) == (value if intro else None)


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("山田花子（やまだ はなこ、1999年1月2日 - ）是日本演员。", "山田花子（やまだ はなこ）是日本演员。"),
        ("山田花子（日语：山田花子，1999年1月2日出生），演员。", "山田花子（日语：山田花子），演员。"),
        ("山田花子（1999-01-02），演员。", "山田花子，演员。"),
        ("山田花子，1999/1/2生，演员。", "山田花子，演员。"),
    ],
)
def test_conflicting_birth_date_is_dropped(text: str, shown: str) -> None:
    assert drop_conflicting_date(text, "1999-01-02", "1997-03-04") == shown


def test_matching_or_unrelated_dates_stay() -> None:
    text = "山田花子（1999年1月2日 - ）是日本演员。"
    assert drop_conflicting_date(text, "1999-01-02", "1999-01-02") == text
    assert drop_conflicting_date(text, "1999-01-02", "1999-00-00") == text
    assert drop_conflicting_date(text, "1998-01-02", "1997-03-04") == text
    later = "她是演员。公布的生日是1999年1月2日，实际更早。"
    assert drop_conflicting_date(later, "1999-01-02", "1997-03-04") == later


def test_birth_year_in_tagline() -> None:
    assert drop_conflicting_date("日本の女優 (1999-)", "1999-01-02", "1997-03-04") == "日本の女優"


def test_mixed_japanese_chinese_is_japanese() -> None:
    assert text_language("仔细一看真可爱！すなつむことすなつむぐ（原名つむぎ）属于这个事务所，欢迎关注") == "ja"
    assert text_language("山田花子（日语：やまだ はなこ）是日本演员，现在隶属于东京的事务所。") == "zh"


@pytest.mark.parametrize(
    "tail",
    [
        "【特典】附赠纪念品。",
        " ★成人书《花子写真集》的商品购买请点击这里★",
        " 「今天也很开心。」特辑 点击这里查看最新作品和促销商品！",
    ],
)
def test_tail_promos_are_removed(tail: str) -> None:
    body = "两人在温泉旅馆度过了一夜。"
    assert strip_promo_boilerplate(body + tail) == body
    assert strip_promo_boilerplate(body + "特典是什么，她并不知道。") == body + "特典是什么，她并不知道。"


def test_cleaned_text_is_carried_by_its_translation_record() -> None:
    output = "⟦T1⟧在温泉旅馆度过了难忘的一夜。【特典】附赠纪念品。"
    assert carried_by(output, "山田花子在温泉旅馆度过了难忘的一夜。") == "same"
    assert carried_by(output, "完全不同的一段话。") is None
    row = {"output": "两人在温泉旅馆度过了难忘的一夜,第二天才回去。&#9825;", "input_sha256": "abc", "id": 7}
    stored = "两人在温泉旅馆度过了难忘的一夜,第二天才回去。"
    successor = successor_row(row, stored)
    assert successor["output"] == stored
    assert successor["input_sha256"] == "abc"
    assert "id" not in successor


def test_a_short_chinese_line_with_a_kana_name_stays_chinese() -> None:
    assert text_language("紗霧ひなた，日本女优。这个人很红。") == "zh"


def test_truncated_style_rule_at_the_end_is_removed() -> None:
    assert strip_page_markup("山田花子是演员。.mw-parser-output .hlist dd::before,.…") == "山田花子是演员。"


@pytest.mark.parametrize(
    ("value", "dropped"),
    [
        ("RIMA", True),
        ("MEW", True),
        ("山田花子", True),
        ("2014", True),
        ("2017–", True),
        ("2014年", True),
        ("日本のAV女優", False),
        ("Japanese model", False),
        ("", False),
        (None, False),
    ],
)
def test_a_name_or_a_year_in_the_tagline_is_told_apart_from_an_introduction(value: str | None, dropped: bool) -> None:
    assert not_intro_tagline(value) is dropped


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("樱美雪（日语：櫻美雪，1992年10月1日—），日本AV女优。", "樱美雪（日语：櫻美雪），日本AV女优。"),
        ("白花暖，出生于2002-03-18，她是一名女优。", "白花暖，她是一名女优。"),
        ("介绍。\n\n生日： 2000年12月25日\n\n星座： 摩羯座", "介绍。\n\n星座： 摩羯座"),
        ("改名した。1986年4月19日生まれ。東京都出身。", "改名した。東京都出身。"),
        ("樱美雪（1991年12月1日—），日本AV女优。", None),  # 一样的不动
        ("樱美雪（1992年10月—），日本AV女优。", None),  # 只有年月
        ("2017年11月1日宣布引退。", None),  # 不是生日
        ("她养了一只狗。\n她有一只叫“ラム”（2010年1月20日生）的狗。", None),  # 正文叙述
        ("事務所発表の誕生日は1993年6月10日であるが、実際は違う。", None),
    ],
)
def test_drop_other_birthday(text: str, shown: str | None) -> None:
    assert drop_other_birthday(text, "1991-12-01") == (text if shown is None else shown)


def test_drop_other_birthday_needs_full_adopted_date() -> None:
    text = "樱美雪（1992年10月1日—），日本AV女优。"
    assert drop_other_birthday(text, "1992-00-00") == text  # 年份对得上, 月日说不出矛盾
    assert drop_other_birthday(text, "1991-00-00") != text  # (Q527) 年份就对不上
    assert drop_other_birthday(text, None) == text


@pytest.mark.parametrize(
    ("text", "adopted", "shown"),
    [
        (
            "かすみひかり （Kasumi Hikari:1989年11月30日生まれ）は、日本のAV女優。",
            "1989-00-00",
            "かすみひかり （Kasumi Hikari）は、日本のAV女優。",
        ),
        ("改名した。1990年1月1日生まれ。東京都出身。", "1990-00-00", "改名した。東京都出身。"),
        ("かすみ（Kasumi:1989年3月4日生まれ）は、女優。", "1989-00-00", None),  # 不是占位写法
    ],
)
def test_drop_other_birthday_hides_placeholder_when_only_the_year_is_adopted(
    text: str, adopted: str, shown: str | None
) -> None:
    assert drop_other_birthday(text, adopted) == (text if shown is None else shown)
