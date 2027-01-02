"""(fork, Q527) 简介与一句话介绍的显示清洗漏处. 名字是编的."""

import pytest

from amane.crawlers.actor.minnano_overview import cleaned_lines
from amane.parsing.bio_template import drop_empty_bio
from amane.parsing.bio_text import drop_other_birth_year, drop_other_birthday


@pytest.mark.parametrize(
    ("text", "adopted", "shown"),
    [
        ("青空一花1999年9月25日出生于日本。", "2000-04-08", "青空一花出生于日本。"),
        (
            "青空 一花（あおぞら いちか、1990年11月2日）は、日本のAV女優。",
            "1991-01-07",
            "青空 一花（あおぞら いちか）は、日本のAV女優。",
        ),
        (
            "青空一花（あおぞら いちか、1989年8月30日 - ）は、日本のAV女優。",
            "1991-00-00",
            "青空一花（あおぞら いちか）は、日本のAV女優。",
        ),
        ("青空一花（あおぞら いちか、1991年8月30日 - ）は、日本のAV女優。", "1991-00-00", None),
    ],
)
def test_q527_other_birthday_is_not_shown(text: str, adopted: str, shown: str | None) -> None:
    assert drop_other_birthday(text, adopted) == (shown or text)


def test_q527_tagline_birth_year() -> None:
    assert drop_other_birth_year("日本のAV女優 (1996-)", "1994-05-26") == "日本のAV女優"
    assert drop_other_birth_year("日本のAV女優 (1994-)", "1994-05-26") == "日本のAV女優 (1994-)"


@pytest.mark.parametrize(
    "text",
    [
        "生年月日：2003年8月31日\n\n身長とサイズ：T160 B80(Cカップ) /56 H83",
        "三围：B:86 / W:54 / H:84\n\n罩杯：E\n\n身高：163厘米\n\n出道：2022年9月8日",
        "2016.10.31 引退",
        "青空いちか(Ichika Aozora)出生于n/a。 三围: n/a，罩杯: D Cup，出道日期: 2021年07月。",
    ],
)
def test_q527_figures_are_not_a_biography(text: str) -> None:
    assert drop_empty_bio(text) is None


@pytest.mark.parametrize("text", ["2016年にデビューした。身長160cm、体重45kg。", "2015年12月青空一花に改名再デビュー"])
def test_q527_prose_stays(text: str) -> None:
    assert drop_empty_bio(text) == text


def test_q527_minnano_pure_guess_is_dropped() -> None:
    assert cleaned_lines("アングラな作品に出演していた可能性がある。") == []
