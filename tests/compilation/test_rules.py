"""收录名单归类、番号拆分、简介解析与反推 (纯函数)."""

import pytest

from amane.compilation.avbase import WorkRef, parse_works
from amane.compilation.infer import SeriesIndex
from amane.compilation.models import LibraryFilm
from amane.compilation.numbers import same_product_part, split_label
from amane.compilation.plot import parse_plot
from amane.compilation.relations import ChildrenKind, classify_children

from .fakes import detail, page


@pytest.mark.parametrize(
    ("number", "children", "kind", "members"),
    [
        pytest.param("BAZX-300", ["GARE-101", "GARE-99", "GARE-100"], "merged", ["GARE-99", "GARE-100", "GARE-101"], id="几条短片"),
        pytest.param("ONEX-077", ["OTIM-10", "OTIM-11", "MDTM-10"], "merged", ["OTIM-10", "OTIM-11"], id="名单之外的单条是别名"),
        pytest.param("BAZX-300", ["AAA-1", "AAA-2", "BBB-1", "BBB-2", "BBB-3"], "merged", ["BBB-1", "BBB-2", "BBB-3"], id="几组都有两条取最长"),
        pytest.param("MDTM-784", ["ETQR-407", "OTIM-703"], "alias", [], id="每个品番一条是换番号再卖"),
        pytest.param("NHDTB-285", ["1nhdtb00285a", "1nhdtb00285b"], "parts", [], id="同一张 DVD 拆段"),
        pytest.param("XYZ-001", ["J-9900813A", "J-9900813B"], "parts", [], id="只差末尾字母"),
        pytest.param("XYZ-001", ["XYZ-001"], "parts", [], id="只列了自己"),
        pytest.param("XYZ-001", [], "none", [], id="没有收录"),
        pytest.param("XYZ-001", [""], "parts", [], id="空番号"),
    ],
)  # fmt: skip
def test_children(number: str, children: list[str], kind: str, members: list[str]) -> None:
    verdict = classify_children(number, [WorkRef(child) for child in children])
    assert verdict.kind == ChildrenKind(kind)
    assert [ref.number for ref in (verdict.groups or [()])[0]] == members


def test_children_ignores_site_order() -> None:
    refs = [WorkRef(number) for number in ("AAA-1", "BBB-1", "AAA-2", "BBB-2")]
    assert classify_children("XYZ-001", refs).groups == classify_children("XYZ-001", refs[::-1]).groups


@pytest.mark.parametrize(
    ("number", "other", "expected"),
    [
        ("DVAJ-033", "td006dvaj0033a", True),
        ("DVAJ-033", "YRNKNKJDVAJ-033", True),
        ("SSIS-049", "ssis00049b2", True),
        ("SSIS-049", "SSIS-0491", True),
        ("SSIS-049", "SSIS-050", False),
        ("SSIS-049", "MSSIS-049", False),
        ("没有数字", "SSIS-049", False),
    ],
)
def test_same_product_part(number: str, other: str, expected: bool) -> None:
    assert same_product_part(number, other) is expected


@pytest.mark.parametrize(
    ("number", "label"),
    [("ssis-049", "SSIS"), ("T28-430", "T28"), ("300MIUM-001", "300MIUM"), ("abc123", "ABC"), ("", ""), ("123", "123")],
)
def test_split_label(number: str, label: str) -> None:
    assert split_label(number) == label


def test_plot_recut() -> None:
    parsed = parse_plot("本商品は「作品名」（品番:24vdd00126）を再編集したものです。", "CLO-001")
    assert parsed.recut_of == "VDD-126"


@pytest.mark.parametrize("plot", ["", "普通の紹介文。", "本商品は「CLO-001」のパッケージです。"])
def test_plot_without_sources(plot: str) -> None:
    assert parse_plot(plot, "CLO-001").empty


def film(
    film_id: int, number: str, *actors: str, release: str = "2020-01-01", runtime: int | None = 120
) -> LibraryFilm:
    return LibraryFilm(film_id, number, release=release, runtime=runtime, studio="片商", series="系列", actors=actors)


A, B = film(1, "GVH-1", "甲"), film(2, "GVH-2", "乙")


@pytest.mark.parametrize(
    ("selection", "others", "inferred", "candidates"),
    [
        pytest.param(film(9, "RVG-1", "甲", "乙", release="2021-01-01", runtime=240), [A, B], [1, 2], [], id="一人一部且时长吻合"),
        pytest.param(film(9, "RVG-1", "甲", "乙", "丙", release="2021-01-01", runtime=240), [A, B], [], [1, 2], id="有人对不上"),
        pytest.param(film(9, "RVG-1", "甲", "乙", release="2021-01-01", runtime=400), [A, B], [], [1, 2], id="原片合计太短"),
        pytest.param(film(9, "RVG-1", "甲", "乙", release="2019-01-01", runtime=240), [A, B], [], [], id="原片反而更晚发售"),
        pytest.param(film(9, "RVG-1", "甲", "乙", release="2021-01-01", runtime=150), [A, B], [], [], id="不够长"),
        pytest.param(film(9, "RVG-1", "甲", "乙", release="2021-01-01", runtime=None), [A, B], [], [], id="没有片长"),
        pytest.param(film(9, "RVG-1", "丙", "丁", release="2021-01-01", runtime=240), [A, B], [], [], id="演员都对不上"),
    ],
)  # fmt: skip
def test_infer(selection: LibraryFilm, others: list[LibraryFilm], inferred: list[int], candidates: list[int]) -> None:
    result = SeriesIndex.build([selection, *others]).infer(selection)
    assert [f.id for f in result.inferred] == inferred
    assert [f.id for f in result.candidates] == candidates


def test_detail_page_lists_relations_beside_the_work() -> None:
    dated = "Fri Dec 18 2020 09:00:00 GMT+0900"
    html = detail("BAZX-268", children=["ETQR-170", "ETQR-171"], parents=["OFJE-300"], dated=dated)
    [work] = parse_works(html) or []
    assert work.children == (
        WorkRef("ETQR-170", title="ETQR-170 の題名", release="2020-12-18"),
        WorkRef("ETQR-171", title="ETQR-171 の題名", release="2020-12-18"),
    )
    assert work.parents == (WorkRef("OFJE-300", title="OFJE-300 の題名", release="2020-12-18"),)


def test_work_without_relations_is_not_taken_as_containing_nothing() -> None:
    html = page("AAA-1", "AAA-2").replace('"relworks": {"children": [], "parents": []}', '"relworks": null', 1)
    assert [work.number for work in parse_works(html) or []] == ["AAA-2"]


@pytest.mark.parametrize(
    "html",
    [
        pytest.param(page("AAA-1").replace('"relworks"', '"related"'), id="搜索页"),
        pytest.param(detail("AAA-1").replace('"children"', '"contains"'), id="详情页"),
    ],
)
def test_page_that_never_mentions_relations_is_refused(html: str) -> None:
    assert parse_works(html) is None


@pytest.mark.parametrize("html", ["", "<html></html>", '<script id="__NEXT_DATA__">{broken</script>'])
def test_page_without_data(html: str) -> None:
    assert parse_works(html) is None
