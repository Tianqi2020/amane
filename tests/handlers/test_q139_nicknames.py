"""(fork, Q139/Q519) 演员简介: 靠「愛称 / 旧名 / 名義」这类写法引出的假名名字要原样保留; 坏掉的年份日期数字要报出来. 名字是编的."""

import pytest

from amane.enums import Language
from amane.handlers.translate_terms import actor_terms
from amane.llm.term_guard import protect
from amane.llm.translation_check import check_translation


@pytest.mark.parametrize(
    ("bio", "name"),
    [
        ("愛称はそらちゅん。趣味は読書。", "そらちゅん"),
        ("みゅーりんの愛称で親しまれる。", "みゅーりん"),
        ("ニックネームは「あおぴょん」。", "あおぴょん"),
        ("ファンの名称は「そら会」。", "そら会"),
        ("旧名はアオゾラミカコ。現在は改名した。", "アオゾラミカコ"),
        ("「青野まり花」名義でも出演している。", "青野まり花"),
    ],
)
def test_q139_name_introduced_by_marker_is_protected(bio: str, name: str) -> None:
    required, optional, _ = actor_terms("架空 一花", [], bio, ([], [], []))
    assert name in required
    assert name not in protect(bio, required, optional).text


@pytest.mark.parametrize(
    "bio",
    [
        "愛称は特にない。",
        "ニックネームは「アイドル」。",
        "趣味の愛称で親しまれる。",
        "旧名は不明です。",
        "「素敵な毎日」としてデビュー。",
    ],
)
def test_q139_ordinary_words_are_not_taken_as_names(bio: str) -> None:
    assert actor_terms("架空 一花", [], bio, ([], [], []))[0] == []


@pytest.mark.parametrize(
    ("source", "translated"),
    [  # Q519 台账里演员简介 7 位的坏法
        ("2022年に引退。", "2-22年引退。"),
        ("1998年生まれ。", "1形似98年出生。"),
        ("身長158cm。", "身高1 58公分。"),
        ("3月16日週に発売。", "3月16日至19日发售。"),
        ("同年に発表した。読者300人。", "同年11月发布。"),
        ("約300本以上の作品に出演。", "她还出演很多作品。"),
        ("同月26日に発売される。", "作品发售。"),
    ],
)
def test_q519_actor_bio_number_damage_is_reported(source: str, translated: str) -> None:
    codes = {i.code for i in check_translation(translated, source, Language.ZH_CN, bio=True)}
    assert codes & {"bad_date", "number_lost", "number_invented", "date_invented", "year_lost"}


@pytest.mark.parametrize(
    ("bio", "name"),
    [("「そらのん(青空 一花)」名義で応募した。", "そらのん"), ("「ソラ/Sora」名義でも活動。", "ソラ")],
)
def test_q139_marked_name_drops_note_and_other_spelling(bio: str, name: str) -> None:
    assert name in actor_terms("架空 一花", [], bio, ([], [], []))[0]
