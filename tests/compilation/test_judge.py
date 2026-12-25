"""各路依据合成结论: 种类、名单、方向、用户修改 (纯函数)."""

import pytest

from amane.compilation.avbase import AvbaseWork, WorkRef
from amane.compilation.judge import judge
from amane.compilation.kinds import CompilationKind, LinkBasis, LinkLevel, SourcePresence
from amane.compilation.models import CompilationFilm, Judgment, LibraryFilm, SoundResult, UserEdit
from amane.compilation.numbers import number_key


def film(film_id: int, number: str, **values: object) -> LibraryFilm:
    base: dict[str, object] = {"release": "2020-01-01", "runtime": 120}
    return LibraryFilm(film_id, number, **(base | values))  # type: ignore[arg-type]


def work(number: str, children: str = "", parents: str = "", *, prefix: str = "", title: str = "") -> AvbaseWork:
    def refs(text: str) -> tuple[WorkRef, ...]:
        return tuple(WorkRef(item) for item in text.split())

    return AvbaseWork(number, prefix, title, children=refs(children), parents=refs(parents))


def edit(compilation: str, source: str, keep: bool) -> UserEdit:
    return UserEdit(number_key(compilation), number_key(source), source, keep)


def by_id(judgment: Judgment) -> dict[int, CompilationFilm]:
    return {item.metadata_id: item for item in judgment.films}


def sources(judgment: Judgment, film_id: int) -> list[tuple[str, int | None]]:
    return [
        (link.source_number, link.source_id)
        for link in judgment.links
        if link.compilation_id == film_id and not link.removed
    ]


def test_clips_when_no_member_is_in_library() -> None:
    result = judge([film(1, "BAZX-268")], [work("BAZX-268", "ETQR-170 ETQR-171")])
    found = by_id(result)[1]
    assert (found.kind, found.total, found.in_library) == (CompilationKind.CLIPS, 2, 0)
    assert (found.level, found.presence) == (LinkLevel.STATED, SourcePresence.NONE)


def test_selection_when_members_are_in_library_under_another_number() -> None:
    films = [film(1, "ONEX-077", runtime=240), film(2, "MDTM-729"), film(3, "MDTM-734")]
    works = [work("ONEX-077", "OTIM-1 OTIM-2"), work("MDTM-729", "OTIM-1"), work("MDTM-734", "OTIM-2")]
    result = judge(films, works)
    assert by_id(result).keys() == {1}, "换番号再卖的两部不算合集"
    assert by_id(result)[1].presence is SourcePresence.ALL
    assert sources(result, 1) == [("MDTM-729", 2), ("MDTM-734", 3)]


def test_alias_shared_by_two_films_is_not_resolved() -> None:
    films = [film(1, "ONEX-077", runtime=240), film(2, "MDTM-729"), film(3, "MDTM-734")]
    works = [work("ONEX-077", "OTIM-1 OTIM-2"), work("MDTM-729", "OTIM-1"), work("MDTM-734", "OTIM-1")]
    assert sources(judge(films, works), 1) == [("OTIM-1", None), ("OTIM-2", None)]


@pytest.mark.parametrize(
    ("short", "original", "kind"),
    [
        pytest.param({"runtime": 60, "release": "2021-01-01"}, {}, CompilationKind.RECUT, id="更晚发售且短得多"),
        pytest.param({"runtime": 118, "release": "2021-01-01"}, {}, None, id="长度相近是换番号再卖"),
        pytest.param({"runtime": None, "release": "2021-01-01"}, {}, None, id="不知道片长"),
    ],
)
def test_recut_from_either_side(
    short: dict[str, object], original: dict[str, object], kind: CompilationKind | None
) -> None:
    """站点把短版记成「原片收录了它」, 方向是反的, 结论相同."""
    films = [film(1, "CLO-256", **short), film(2, "VDD-120", **original)]
    for works in ([work("CLO-256", "VDD-120")], [work("CLO-256", parents="VDD-120")]):
        found = by_id(judge(films, works))
        assert (found[1].kind if 1 in found else None) is kind
        assert 2 not in found


def test_contained_in_a_compilation_outside_the_library() -> None:
    films = [film(1, "SSIS-001")]
    [link] = judge(films, [work("SSIS-001", parents="OFJE-300"), work("OFJE-300", "SSIS-001 SSIS-002")]).links
    assert (link.compilation_number, link.compilation_id, link.source_id) == ("OFJE-300", None, 1)
    assert link.compilation_kind is CompilationKind.SELECTION
    assert judge(films, [work("SSIS-001", parents="XXX-1"), work("XXX-1", "SSIS-001")]).links == (), (
        "对方只收录这一部 = 换番号再卖"
    )


def test_title_only_selection_has_no_level() -> None:
    [found] = judge([film(1, "NSFS-190", title="ベスト総集編 8時間", runtime=480)], []).films
    assert (found.kind, found.total, found.level, found.presence) == (CompilationKind.SELECTION, 0, None, None)


def test_colliding_numbers_need_a_matching_title() -> None:
    works = [
        work("ABC-1", "X-1 X-2", prefix="a", title="別の作品のタイトルです"),
        work("ABC-1", prefix="b", title="この作品のタイトルです"),
    ]
    assert judge([film(1, "ABC-1", title="この作品のタイトルです")], works).films == ()
    assert judge([film(1, "ABC-1", title="どちらでもない")], works).films == ()


def test_user_edits_win() -> None:
    films = [film(1, "BAZX-268"), film(2, "SSIS-001")]
    works = [work("BAZX-268", "ETQR-170 ETQR-171 ETQR-172")]
    edits = [
        edit("BAZX-268", "ETQR-170", False),
        edit("BAZX-268", "ETQR-171", True),
        edit("BAZX-268", "SSIS-001", True),
    ]
    result = judge(films, works, edits)
    assert sources(result, 1) == [("ETQR-171", None), ("ETQR-172", None), ("SSIS-001", 2)]
    levels = {link.source_number: link.level for link in result.links}
    assert levels["ETQR-171"] is LinkLevel.CONFIRMED
    assert levels["ETQR-172"] is LinkLevel.STATED
    assert by_id(result)[1].total == 3
    assert by_id(result)[1].level is LinkLevel.CONFIRMED


def test_edit_follows_a_source_that_entered_the_library_later() -> None:
    films = [film(1, "ONEX-077", runtime=240), film(2, "MDTM-729")]
    works = [work("MDTM-729", "OTIM-1")]
    result = judge(films, works, [edit("ONEX-077", "OTIM-1", True)])
    assert sources(result, 1) == [("MDTM-729", 2)]


@pytest.mark.parametrize(
    ("title", "still"),
    [pytest.param("ふつうの作品", False, id="去掉全部名单"), pytest.param("総集編 8時間", True, id="标题写明是合集")],
)
def test_refusing_every_source(title: str, still: bool) -> None:
    films = [film(1, "BAZX-268", title=title, runtime=480)]
    edits = [edit("BAZX-268", "ETQR-170", False), edit("BAZX-268", "ETQR-171", False)]
    result = judge(films, [work("BAZX-268", "ETQR-170 ETQR-171")], edits)
    assert bool(result.films) is still
    assert all(link.removed for link in result.links)


def test_plot_and_list_merge_into_one_link() -> None:
    films = [
        film(1, "CLO-1", runtime=60, plots=("本商品は（品番:24vdd00120）を再編集したものです。",)),
        film(2, "VDD-120"),
    ]
    [link] = judge(films, [work("CLO-1", parents="VDD-120")]).links
    assert link.bases == {LinkBasis.PLOT, LinkBasis.AVBASE}
    assert link.source_id == 2


def heard(compilation: str, source: str, *spans: tuple[int, int, int]) -> SoundResult:
    return SoundResult(number_key(compilation), number_key(source), spans, matched=bool(spans))


def test_sound_confirms_and_completes_the_list() -> None:
    films = [film(1, "ONEX-085", runtime=240), film(2, "MDTM-729"), film(3, "MDTM-734"), film(4, "MDTM-741")]
    sounds = [
        heard("ONEX-085", "MDTM-729", (0, 3000, 600)),
        heard("ONEX-085", "MDTM-734"),
        heard("ONEX-085", "MDTM-741", (3000, 6000, 0)),
        heard("ONEX-085", "GONE-1", (0, 3000, 0)),  # 取过声纹之后移出片库的
    ]
    result = judge(films, [work("ONEX-085", "MDTM-729 MDTM-734")], sounds=sounds)
    links = {link.source_number: link for link in result.links}
    assert {number: (link.level, link.unheard) for number, link in links.items()} == {
        "MDTM-729": (LinkLevel.CONFIRMED, False),
        "MDTM-734": (LinkLevel.STATED, True),  # 网站写明的不因为没对上就去掉
        "MDTM-741": (LinkLevel.CONFIRMED, False),
    }
    assert links["MDTM-741"].spans == ((3000, 6000, 0),)
    assert (by_id(result)[1].total, by_id(result)[1].level) == (3, LinkLevel.CONFIRMED)


def test_sound_decides_guesses() -> None:
    films = [
        film(1, "BEST-1", runtime=240, release="2021-01-01", studio="甲", series="丙", actors=("乙", "丁")),
        film(2, "AAA-1", studio="甲", series="丙", actors=("乙",)),
        film(3, "AAA-2", studio="甲", series="丙", actors=("丁",)),
    ]
    assert {link.source_id: link.level for link in judge(films, []).links} == dict.fromkeys((2, 3), LinkLevel.INFERRED)
    result = judge(films, [], sounds=[heard("BEST-1", "AAA-1", (0, 4000, 0)), heard("BEST-1", "AAA-2")])
    levels = {link.source_id: link.level for link in result.links}
    assert levels == {2: LinkLevel.CONFIRMED, 3: LinkLevel.CANDIDATE}
    assert by_id(result)[1].total == 1, "没对上的不计数"


def test_sound_finds_a_compilation_nobody_marked() -> None:
    films = [film(1, "AAA-9", runtime=120, release="2021-01-01"), film(2, "AAA-1")]
    result = judge(films, [], sounds=[heard("AAA-9", "AAA-1", (0, 4000, 0))])
    assert by_id(result)[1].kind is CompilationKind.SELECTION
    refused = judge(films, [], [edit("AAA-9", "AAA-1", False)], [heard("AAA-9", "AAA-1", (0, 4000, 0))])
    assert refused.films == (), "用户去掉的不因为声纹对上就加回"


def test_empty_library() -> None:
    assert judge([], [work("A-1", "B-1 B-2")]) == Judgment()
