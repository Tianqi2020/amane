"""(fork) 年月日换占位符再换回 (``llm/date_hold.py``)."""

import pytest

from amane.llm.date_hold import hold_dates, release_dates


@pytest.mark.parametrize(
    ("text", "written"),
    [
        ("8月1日から開催。", "8月1日"),
        ("2022年8月3月に行われた。", "2022年8月3月"),
        ("1998年〈平成10年〉2月14日生まれ。", "1998年〈平成10年〉2月14日"),
        ("平成元年に開業。", "平成元年"),
        ("6月19日週の首位。", "6月19日週"),
    ],
)
def test_dates_are_held_as_written(text: str, written: str) -> None:
    masked, held = hold_dates(text)
    assert held == {1: written}
    assert written not in masked and "⟦T1⟧" in masked


def test_numbering_continues_after_existing_placeholders_and_decades_stay() -> None:
    masked, held = hold_dates("⟦T2⟧は1990年代の話で、3月5日に再開した。")
    assert masked == "⟦T2⟧は1990年代の話で、⟦T3⟧に再開した。"
    assert held == {3: "3月5日"}


def test_release_puts_dates_back_and_drops_a_doubled_year_sign() -> None:
    masked, held = hold_dates("5月1日から6月19日週まで。")
    assert release_dates("从⟦T1⟧年到⟦ T2 ⟧。", masked, held) == "从5月1日到6月19日周。"


@pytest.mark.parametrize("answer", ["从那天起。", "从⟦T1⟧到⟦T1⟧。"])
def test_release_rejects_a_lost_or_repeated_placeholder(answer: str) -> None:
    masked, held = hold_dates("5月1日から。")
    assert release_dates(answer, masked, held) is None
