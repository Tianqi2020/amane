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
        ("1", [_film("X-1", "何か")], "过短"),
        ("２０２０", [_film("X-1", "何か"), _film("X-2", "なに")], "过短"),
        ("・", [_film("X-1", "何か")], "过短"),
        # 片名当系列: 片名带番号 / 演员名 / 标点, 系列名是它的主体或相反
        (
            "夫の目の前で犯され続けた私",
            [_film("SSIS-001", "SSIS-001 夫の目の前で犯され続けた私 〜 鈴木 ", "鈴木")],
            "把片名当成了系列",
        ),
        ("制服美少女と性交する夏", [_film("MIDV-073", "制服美少女と性交する夏休み")], "把片名当成了系列"),
        (
            "ひとつ屋根の下、義姉と二人きり！",
            [_film("APGH-016", "ひとつ屋根の下 義姉と二人きり 山田花子", "山田花子")],
            "把片名当成了系列",
        ),
        ("終電を逃した上司と相部屋", [_film("DLDSS-131", "終電を逃した上司と相部屋 DLDSS-131")], "把片名当成了系列"),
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


def test_title_rule_needs_one_film_and_close_length() -> None:
    films = [_film("A-1", "同じ題名"), _film("A-2", "同じ題名")]
    assert series_name_problem("同じ題名", films) is None  # 多部共用: 真系列
    assert series_name_problem("題名がとても", [_film("A-1", "題名がとても長い別の作品です")]) is None  # 长度差太大
    assert series_name_problem("同じ", [_film("A-1", "同じ題名がとても長い作品")]) is None


def test_official_given_series_is_a_real_series() -> None:
    """官方来源给了这个系列名 (ATID-361 这类), 只有 1 部片也不提; 第三方推断的 (STSK-040 这类) 照旧提."""
    films = [_film("ATID-361", "ATID-361 夫の目の前で犯され続けた私 鈴木", "鈴木")]
    assert series_name_problem("夫の目の前で犯され続けた私", films) is not None
    assert series_name_problem("夫の目の前で犯され続けた私", films, is_official=True) is None
    assert series_name_problem("B", [_film("X-1", "何か")], is_official=True) is None
    # 番号形状不因官方放过
    assert "番号" in (series_name_problem("SSIS-001", [_film("SSIS-001", "なにか")], is_official=True) or "")
