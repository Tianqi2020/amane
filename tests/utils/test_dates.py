"""normalize_calendar_date 表测试."""

from __future__ import annotations

import pytest

from amane.utils.dates import normalize_calendar_date

CASES: list[tuple[str | None, str | None]] = [
    (None, None),
    ("", None),
    ("   ", None),
    ("1994-08-26", "1994-08-26"),
    ("1994/8/26", "1994-08-26"),
    ("1994.08.26", "1994-08-26"),
    ("1994年8月26日", "1994-08-26"),
    ("生年月日：1994年8月26日（満）", "1994-08-26"),
    ("1994-08-26T00:00:00Z", "1994-08-26"),
    ("1994-08-26T12:34:56+09:00", "1994-08-26"),
    ("1994-08-26 00:00:00", "1994-08-26"),
    ("+1994-08-26T00:00:00Z", "1994-08-26"),
    ("1994-13-01", None),
    ("1994-02-30", None),
    ("not-a-date", None),
    ("2024-02-29", "2024-02-29"),
    ("2023-02-29", None),
]


@pytest.mark.parametrize(("raw", "expected"), CASES)
def test_normalize_calendar_date(raw: str | None, expected: str | None) -> None:
    assert normalize_calendar_date(raw) == expected


def test_other_film_entry_with_close_dates_and_unrelated_titles() -> None:
    """(fork) 日期只差一个多月、两边片名都不短而完全无关的, 也是另一部片."""
    from amane.utils.film_page_date import other_film

    ours = "最終電車の中で起きた出来事"
    assert other_film("2023-07-14 【福袋】寄せ集め詰め合わせ品", "2023-05-25", ours)
    assert not other_film("2023-07-14 最終電車の中で起きた出来事", "2023-05-25", ours)
    assert not other_film("2023-05-30 【福袋】寄せ集め詰め合わせ品", "2023-05-25", ours)
