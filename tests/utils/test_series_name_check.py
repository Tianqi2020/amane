import pytest

from amane.utils.series_name_check import SeriesFilm, series_name_problem


def _film(number: str, title: str, *actors: str) -> SeriesFilm:
    return SeriesFilm(number, title, list(actors))


@pytest.mark.parametrize(
    ("series", "films", "expected"),
    [
        ("B", [_film("X-1", "何か")], "过短"),
        ("a", [_film("X-1", "何か")], "过短"),
        ("壁", [_film("X-1", "何か")], "过短"),
        ("SSIS-001", [_film("SSIS-001", "なにか")], "番号"),
        ("ABCD123", [_film("ZZZ-9", "なにか")], "番号"),
        (
            "大学に入り直した妻の寝取られ話。",
            [_film("PRED-765", "大学に入り直した妻の寝取られ話。")],
            "把片名当成了系列",
        ),
        (
            "隣の変態大家におっぱいを揉まれ毎日犯されてます",
            [_film("U-1", "隣の変態大家におっぱいを揉まれ毎日犯されてます 白花のん", "白花のん")],
            "把片名当成了系列",
        ),
    ],
)
def test_flags_bad_series_names(series: str, films: list[SeriesFilm], expected: str) -> None:
    assert expected in (series_name_problem(series, films) or "")


@pytest.mark.parametrize(
    ("series", "films"),
    [
        ("隣の変態大家", [_film("U-1", "隣の変態大家におっぱいを揉まれ毎日犯されてます 白花のん", "白花のん")]),
        ("駅弁中出し痴漢", [_film("N-1", "駅弁中出し痴漢"), _film("N-2", "駅弁中出し痴漢2")]),
        ("壁尻", [_film("X-1", "何か"), _film("X-2", "何か2")]),
        ("MOODYZ Fresh", [_film("MIDV-1", "なにか")]),
        ("SOD系列", [_film("SDDE-1", "なにか")]),
    ],
)
def test_normal_series_names_pass(series: str, films: list[SeriesFilm]) -> None:
    assert series_name_problem(series, films) is None
