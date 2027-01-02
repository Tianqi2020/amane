"""各路依据合成结论: 种类、名单、方向、用户修改 (纯函数)."""

from dataclasses import replace

import pytest

from amane.compilation.avbase import AvbaseWork, WorkRef
from amane.compilation.judge import judge
from amane.compilation.kinds import CompilationKind, LinkBasis, LinkLevel, OverlapPresence, SourcePresence
from amane.compilation.models import CompilationFilm, Judgment, LibraryFilm, ReissuePair, SoundResult, UserEdit
from amane.compilation.numbers import number_key
from amane.parsing import ContentType


def film(film_id: int, number: str, **values: object) -> LibraryFilm:
    base: dict[str, object] = {"release": "2020-01-01", "runtime": 120}
    return LibraryFilm(film_id, number, **(base | values))  # type: ignore[arg-type]


def work(
    number: str,
    children: str = "",
    parents: str = "",
    *,
    prefix: str = "",
    title: str = "",
    release: str | None = None,
) -> AvbaseWork:
    def refs(text: str) -> tuple[WorkRef, ...]:
        return tuple(WorkRef(item) for item in text.split())

    return AvbaseWork(number, prefix, title, release, children=refs(children), parents=refs(parents))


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


def test_clips_cut_from_the_film_later_are_not_its_sources() -> None:
    """站点把后来从原片剪出的短片也写成「原片收录了它们」."""
    films = [film(1, "VDD-107", release="2015-08-07")]
    dvd = work("VDD-107", "CLO-002 CLO-051", release="2015-07-31")
    clips = [work("CLO-002", release="2019-10-04"), work("CLO-051", release="2020-06-19")]
    for known in ([dvd, *clips], [dvd, clips[0]]):  # 同组有晚于它的, 站内没有日期的那条也不算
        result = judge(films, known)
        assert (result.films, result.links) == ((), ())
    owned = [*films, film(2, "CLO-002", release="2019-10-04", runtime=40)]
    [found] = judge(owned, [dvd, work("CLO-002", parents="VDD-107", release="2019-10-04"), clips[1]]).films
    assert (found.metadata_id, found.kind) == (2, CompilationKind.RECUT), "短片在库里时, 它才是重新剪辑"


def test_earlier_clips_stay_when_the_site_lists_later_cuts_too() -> None:
    films = [film(1, "BAZX-268", release="2021-01-15")]
    works = [
        work("BAZX-268", "ETQR-170 ETQR-171 CLO-1 CLO-2 CLO-3", release="2021-01-15"),
        work("ETQR-170", release="2020-12-18", title="短片の題名"),
        work("ETQR-171", release="2021-01-15"),
        *(work(f"CLO-{n}", release="2023-01-01") for n in (1, 2, 3)),
    ]
    result = judge(films, works)
    assert sources(result, 1) == [("ETQR-170", None), ("ETQR-171", None)], "条数更多的那组是后来剪出来的"
    assert [link.title for link in result.links] == ["短片の題名", ""]
    works[2] = work("ETQR-171", release="2021-02-01")
    assert by_id(judge(films, works)) == {}, "只剩一条不算"


def dated(number: str, **releases: str) -> AvbaseWork:
    """名单里带发售日的作品: ``ORETD_1="2020-12-01"``."""
    children = tuple(WorkRef(name.replace("_", "-"), release=release or None) for name, release in releases.items())
    return AvbaseWork(number, "", children=children)


BEFORE, AFTER = "2020-12-01", "2023-01-01"


@pytest.mark.parametrize(
    ("release", "total"), [("2021-01-16", 2), ("2021-02-23", 2), ("2021-03-16", 2), ("2021-03-17", 0)]
)
def test_slightly_later_clips_follow_the_majority_of_their_labels(release: str, total: int) -> None:
    films = [film(n, f"BAZX-{n}", release="2021-01-15") for n in (1, 2, 3)]
    works = [
        dated("BAZX-1", ORETD_1=BEFORE, ORETD_2=release),
        dated("BAZX-2", ORETD_3=BEFORE, ORETD_4=BEFORE),
        dated("BAZX-3", ORETD_5=BEFORE, ORETD_6=BEFORE),
    ]
    found = by_id(judge(films, works, unchecked=())).get(1)
    assert (found.total if found else 0) == total


def test_one_slightly_later_clip_stays_on_the_list() -> None:
    films = [film(n, f"BAZX-{n}", release="2021-01-15") for n in (1, 2)]
    same = dict.fromkeys(("ORETD_1", "ORETD_2", "ORETD_3"), "2021-01-15")
    works = [dated("BAZX-1", **same, ORETD_4="2021-01-17"), dated("BAZX-2", ORETD_5=BEFORE, ORETD_6=BEFORE)]
    assert by_id(judge(films, works))[1].total == 4


def near_both_sides() -> AvbaseWork:
    """两条早几天、两条晚几天, 本身分不出先后."""
    return dated("BAZX-1", ORETD_1="2021-01-10", ORETD_2="2021-01-10", ORETD_3="2021-01-20", ORETD_4="2021-01-20")


@pytest.mark.parametrize(
    ("others", "total"),
    [([BEFORE], 4), ([BEFORE, AFTER], 2), ([AFTER], 0), ([], 2)],
    ids=["多数在前", "票数相等", "多数在后", "没有明确证据时按日期"],
)
def test_direction_of_near_dates_is_voted(others: list[str], total: int) -> None:
    films = [film(n, f"BAZX-{n}", release="2021-01-15") for n in range(1, len(others) + 2)]
    works = [dated(f"BAZX-{n}", **{f"ORETD_{n}0": day, f"ORETD_{n}1": day}) for n, day in enumerate(others, 2)]
    found = by_id(judge(films, [near_both_sides(), *works], unchecked=())).get(1)
    assert (found.total if found else 0) == total


def test_versions_of_one_number_vote_once() -> None:
    numbers = ("BAZX-1", "BAZX-2", "BAZX-3", "BAZX-3")
    films = [film(n, number, release="2021-01-15") for n, number in enumerate(numbers, 1)]
    works = [
        near_both_sides(),
        dated("BAZX-2", ORETD_20=BEFORE, ORETD_21=BEFORE),
        dated("BAZX-3", ORETD_30=AFTER, ORETD_31=AFTER),
    ]
    assert by_id(judge(films, works, unchecked=()))[1].total == 2


def test_majority_against_does_not_drop_clips_released_long_before() -> None:
    films = [film(n, f"BAZX-{n}", release="2021-01-15") for n in (1, 2, 3)]
    works = [
        dated("BAZX-1", ORETD_1="2020-01-01", ORETD_2="2021-01-10", ORETD_3="2021-01-20"),
        dated("BAZX-2", ORETD_20=AFTER, ORETD_21=AFTER),
        dated("BAZX-3", ORETD_30=AFTER, ORETD_31=AFTER),
    ]
    assert by_id(judge(films, works, unchecked=()))[1].total == 2


def test_groups_without_direction_do_not_vote() -> None:
    """本片没有发售日、或组里一条日期都没有."""
    films = [film(1, "BAZX-1", release="2021-01-15"), film(2, "BAZX-2", release=None), film(3, "BAZX-3")]
    films.append(film(4, "BAZX-4", release="2021-01-15"))
    works = [
        dated("BAZX-4", ORETD_40=BEFORE, ORETD_41=BEFORE),
        dated("BAZX-1", ORETD_1="2021-01-10", ORETD_2="2021-01-10", ORETD_3="2021-01-20"),
        dated("BAZX-2", ORETD_20=BEFORE, ORETD_21=BEFORE),
        work("BAZX-3", "ORETD-30 ORETD-31"),
    ]
    assert by_id(judge(films, works, unchecked=()))[1].total == 3


@pytest.mark.parametrize("release", ["2021-02", "2021-02-30", "2021-02-01頃"])
def test_malformed_date_is_not_near(release: str) -> None:
    films = [film(1, "BAZX-1", release="2021-01-15")]
    target = dated("BAZX-1", ORETD_1=BEFORE, ORETD_2=BEFORE, ORETD_3=BEFORE, ORETD_4=release)
    assert by_id(judge(films, [target]))[1].total == 3


def test_film_renumbered_twice_is_listed_once() -> None:
    """同品番的两个新番号落在名单分组里, 不在别名里."""
    films = [film(1, "ONEZ-149", release="2019-01-01"), film(2, "ONEX-900", release="2022-01-01", runtime=480)]
    works = [
        dated("ONEZ-149", ETQR_045="2020-01-01", ETQR_457="2021-01-01"),
        dated("ONEX-900", ETQR_457="2021-01-01", ETQR_900="2021-01-01"),
        AvbaseWork("ETQR-457", "", actors=("乙",)),
    ]
    result = judge(films, works, sounds=[heard("ONEX-900", "ONEZ-149", (0, 3000, 0))], unchecked=())
    assert by_id(result).keys() == {2}
    assert by_id(result)[2].kind is CompilationKind.SELECTION
    assert sources(result, 2) == [("ONEZ-149", 1), ("ETQR-900", None)]
    assert result.links[0].bases == {LinkBasis.AVBASE, LinkBasis.SOUND}


def test_included_later_clip_is_not_an_alias() -> None:
    films = [film(1, "BAZX-1", release="2021-01-15"), film(2, "SABA-1", release="2022-01-01")]
    works = [
        dated("BAZX-1", ORETD_1=BEFORE, ORETD_2=BEFORE, ORETD_3="2021-01-16"),
        dated("SABA-1", ORETD_3="2021-01-16", ORETD_9=BEFORE),
        work("ORETD-3"),
    ]
    result = judge(films, works, unchecked=())
    assert sources(result, 2) == [("ORETD-3", None), ("ORETD-9", None)]


def resale(number: str, children: str = "", *, actors: tuple[str, ...] = ("乙",), title: str = "") -> AvbaseWork:
    return replace(work(number, children, title=title), actors=actors)


def listed_again(
    page: AvbaseWork | None, *others: AvbaseWork, pending: bool = False, own_parent: str = "", **own_list: str
) -> Judgment:
    """较早的 SHKD-703 把较晚的 ATKD-424 写成 children; 另一部合集的名单里有 ATKD-424."""
    films = [film(1, "SHKD-703", release="2016-07-07", actors=("乙",)), film(2, "SABA-1", release="2022-01-01")]
    works = [
        replace(
            dated("SHKD-703", ATKD_424="2020-11-07", ATKD_500="2021-06-01", OTHER_1="", OTHER_2="", **own_list),
            parents=tuple(WorkRef(number) for number in own_parent.split()),
        ),
        dated("SABA-1", ATKD_424="2020-11-07", ATKD_9="2020-01-01"),
        *([page] if page is not None else []),
        *others,
    ]
    return judge(films, works, unchecked={number_key("OTHER-1")} if pending else ())


@pytest.mark.parametrize(
    ("page", "owner"),
    [
        pytest.param(resale("ATKD-424"), 1, id="没有名单且演员不多于本片"),
        pytest.param(resale("ATKD-424", "ADN-271 ADN-280"), None, id="自己的页面有名单"),
        pytest.param(resale("ATKD-424", "ADN-271 XYZ-1"), None, id="各品番各收一部"),
        pytest.param(resale("ATKD-424", title="ベスト総集編"), None, id="片名是合集"),
        pytest.param(resale("ATKD-424", actors=()), None, id="页面没写演员"),
        pytest.param(resale("ATKD-424", actors=("乙", "丙")), None, id="演员更多"),
        pytest.param(None, None, id="没有页面"),
    ],
)
def test_later_listed_work_is_an_alias_only_when_its_page_looks_like_a_resale(
    page: AvbaseWork | None, owner: int | None
) -> None:
    links = {link.source_number: link for link in listed_again(page).links}
    number = "SHKD-703" if owner is not None else "ATKD-424"
    assert links[number].source_id == owner


@pytest.mark.parametrize(
    ("claimant", "owner"),
    [("ABP-643", None), ("SHKD-703", 1), ("ATKD-500", 1)],
    ids=["别的作品写它是自己的合集", "本片写的", "本片名单里的写的"],
)
def test_work_named_as_parent_by_others_is_not_an_alias(claimant: str, owner: int | None) -> None:
    if claimant == "SHKD-703":
        result = listed_again(resale("ATKD-424"), own_parent="ATKD-424")
    else:
        result = listed_again(resale("ATKD-424"), work(claimant, parents="ATKD-424"))
    number = "SHKD-703" if owner is not None else "ATKD-424"
    assert {link.source_number: link.source_id for link in result.links}[number] == owner


@pytest.mark.parametrize(
    ("pending", "own_list"),
    [(True, {}), (False, {"ETQR_1": "2016-01-01", "ETQR_2": "2016-01-01"})],
    ids=["名单还没查完", "本片自己是合集"],
)
def test_film_gains_no_alias_from_its_lists(pending: bool, own_list: dict[str, str]) -> None:
    result = listed_again(resale("ATKD-424"), pending=pending, **own_list)
    assert [link.source_id for link in result.links if link.source_number == "ATKD-424"] == [None]


def test_direct_alias_is_not_made_ambiguous_by_a_resale() -> None:
    films = [film(1, "MDTM-729"), film(2, "SHKD-703", release="2016-07-07"), film(3, "SABA-1", release="2022-01-01")]
    works = [
        work("MDTM-729", "ATKD-424"),
        dated("SHKD-703", ATKD_424="2020-11-07", ATKD_500="2021-06-01"),
        dated("SABA-1", ATKD_424="2019-01-01", ATKD_9="2019-01-01"),
        resale("ATKD-424"),
    ]
    assert sources(judge(films, works, unchecked=()), 3) == [("ATKD-9", None), ("MDTM-729", 1)]


@pytest.mark.parametrize("parents", ["", "ONEX-900"], ids=["从名单", "两边都写了"])
def test_numbers_of_one_film_do_not_make_a_compilation(parents: str) -> None:
    films = [film(1, "ONEZ-149", release="2019-01-01"), film(2, "ONEX-900", release="2022-01-01", runtime=480)]
    renumbered = dated("ONEZ-149", ETQR_045="2020-01-01", ETQR_457="2021-01-01")
    works = [
        replace(renumbered, parents=tuple(WorkRef(number) for number in parents.split())),
        dated("ONEX-900", ETQR_045="2020-01-01", ETQR_457="2021-01-01"),
        resale("ETQR-045"),
        resale("ETQR-457"),
    ]
    result = judge(films, works, unchecked=())
    assert (result.films, result.links) == ((), ())


@pytest.mark.parametrize(
    ("extra", "listed"),
    [({}, []), ({"VDD_2": "2019-01-01"}, [("VDD-1", None), ("VDD-2", None)])],
    ids=["只剩一部不算", "其余照收录"],
)
def test_member_recut_from_the_compilation_is_not_its_source(
    extra: dict[str, str], listed: list[tuple[str, int | None]]
) -> None:
    plot = "本商品は（品番:onex00900）を再編集したものです。"
    films = [film(1, "ONEX-900", runtime=240), film(2, "VDD-9", runtime=60, plots=(plot,))]
    works = [dated("ONEX-900", VDD_1="2019-01-01", VDD_9="2019-01-01", **extra)]
    result = judge(films, works, unchecked=())
    assert sources(result, 1) == listed
    assert by_id(result)[2].kind is CompilationKind.RECUT


@pytest.mark.parametrize("owned", [True, False], ids=["合集在库里", "合集不在库里"])
def test_group_voted_out_is_not_restored_from_the_listed_side(owned: bool) -> None:
    films = [film(2, "ORETD-1", release="2021-01-10"), film(3, "BAZX-2", release="2021-01-15")]
    if owned:
        films.append(film(1, "BAZX-1", release="2021-01-15", runtime=240))
    works = [
        replace(
            dated("BAZX-1", ETQR_1=BEFORE, ETQR_2=BEFORE, ORETD_1="2021-01-10", ORETD_2="2021-01-20"),
            release="2021-01-15",
        ),
        dated("BAZX-2", ORETD_3=AFTER, ORETD_4=AFTER),
        work("ORETD-1", parents="BAZX-1", release="2021-01-10"),
    ]
    assert [link for link in judge(films, works, unchecked=()).links if link.source_id == 2] == []


@pytest.mark.parametrize("looked_up", [True, False], ids=["合集有页面", "合集没有页面"])
def test_later_compilation_listed_by_an_original_keeps_its_own_contents(looked_up: bool) -> None:
    films = [film(1, "SHKD-703", release="2016-07-07"), film(2, "ADN-271", release="2019-01-01")]
    works = [
        dated("SHKD-703", ATKD_424="2020-11-07", ATKD_500="2021-06-01"),
        work("ADN-271", parents="ATKD-424", release="2019-01-01"),
    ]
    if looked_up:
        works.append(work("ATKD-424", "ADN-271 ADN-280", release="2020-11-07"))
    [link] = judge(films, works, unchecked=()).links
    assert (link.compilation_number, link.compilation_id, link.source_id) == ("ATKD-424", None, 2)


@pytest.mark.parametrize("owned", [True, False], ids=["合集在库里", "合集不在库里"])
def test_near_dates_from_the_listed_side(owned: bool) -> None:
    short = film(2, "ORETD-2", release="2021-01-16", runtime=40)
    films = [short, film(3, "BAZX-2", release="2021-01-15"), film(4, "BAZX-3", release="2021-01-15")]
    if owned:
        films.append(film(1, "BAZX-1", release="2021-01-15", runtime=240))
    works = [
        dated("BAZX-1", ORETD_1=BEFORE, ORETD_2="2021-01-16"),
        dated("BAZX-2", ORETD_3=BEFORE, ORETD_4=BEFORE),
        dated("BAZX-3", ORETD_5=BEFORE, ORETD_6=BEFORE),
        work("ORETD-2", parents="BAZX-1", release="2021-01-16"),
    ]
    result = judge(films, works, unchecked=())
    assert 2 not in by_id(result), "短片不是从合集重新剪辑的"
    [link] = [link for link in result.links if link.source_id == 2]
    assert (link.compilation_number, link.compilation_id) == ("BAZX-1", 1 if owned else None)


def test_later_short_is_a_recut_when_the_list_does_not_count() -> None:
    """名单里两条都是这部短片的番号, 不算收录; 票数为正也仍按重新剪辑."""
    films = [film(2, "ORETD-2", release="2021-01-16", runtime=40), film(1, "BAZX-1", release="2021-01-15", runtime=240)]
    films += [film(n, f"BAZX-{n - 1}", release="2021-01-15") for n in (3, 4)]
    works = [
        dated("BAZX-1", ORETD_1=BEFORE, ORETD_2="2021-01-16"),
        dated("BAZX-2", ORETD_3=BEFORE, ORETD_4=BEFORE),
        dated("BAZX-3", ORETD_5=BEFORE, ORETD_6=BEFORE),
        work("ORETD-2", "ORETD-1", parents="BAZX-1", release="2021-01-16"),
    ]
    assert by_id(judge(films, works, unchecked=()))[2].kind is CompilationKind.RECUT


@pytest.mark.parametrize("parents", ["", "SABA-1"], ids=["从名单", "两边都写了"])
@pytest.mark.parametrize(
    ("runtime", "kind"),
    [(100, CompilationKind.RECUT), (240, None), (None, None)],
    ids=["明显更短", "长度相近", "不知道片长"],
)
def test_list_resolving_to_one_film_is_a_recut_only_when_much_shorter(
    runtime: int | None, kind: CompilationKind | None, parents: str
) -> None:
    films = [film(1, "VDD-107", release="2015-01-01", runtime=240), film(2, "SABA-1", runtime=runtime)]
    clips = {"CLO_2": "2017-01-01", "CLO_51": "2017-01-01"}
    original = replace(dated("VDD-107", **clips), parents=tuple(WorkRef(number) for number in parents.split()))
    works = [original, dated("SABA-1", **clips), resale("CLO-2"), resale("CLO-51")]
    result = judge(films, works, unchecked=())
    assert {item.metadata_id: item.kind for item in result.films} == ({2: kind} if kind else {})
    assert [(link.compilation_id, link.source_id) for link in result.links] == ([(2, 1)] if kind else [])


def test_members_without_a_date() -> None:
    films = [film(1, "BAZX-268")]
    listed, dated = work("BAZX-268", "ETQR-170 ETQR-171"), work("ETQR-170", release="2019-12-01")
    assert judge(films, [listed, dated], unchecked={number_key("ETQR-171")}).films == (), "还没查过"
    assert by_id(judge(films, [listed, dated], unchecked=()))[1].total == 2, "查过没有的跟着确知更早的那条算"
    assert judge(films, [listed], unchecked=()).films == (), "一条日期也没有"
    assert by_id(judge(films, [listed]))[1].total == 2, "关掉补查时照名单算"


@pytest.mark.parametrize(("date", "total"), [("2019-12-01", 2), ("2021-12-01", 0)])
def test_dates_written_beside_the_list_are_enough(date: str, total: int) -> None:
    children = (WorkRef("ETQR-170", release=date), WorkRef("ETQR-171", release=date))
    found = by_id(judge([film(1, "BAZX-268")], [AvbaseWork("BAZX-268", "", children=children)], unchecked=()))
    assert (found[1].total if 1 in found else 0) == total


def test_date_missing_on_another_list_does_not_hold_back_a_dated_one() -> None:
    dated = (WorkRef("ETQR-170", release="2019-12-01"), WorkRef("ETQR-171", release="2019-12-01"))
    works = [
        AvbaseWork("BAZX-268", "", children=dated),
        AvbaseWork("SABA-1", "", children=(WorkRef("ETQR-170"), WorkRef("ETQR-172"))),
    ]
    found = by_id(judge([film(1, "BAZX-268"), film(2, "SABA-1")], works, unchecked={"etqr170", "etqr172"}))
    assert found[1].total == 2
    assert 2 not in found


def test_date_on_the_list_beats_a_work_of_another_studio() -> None:
    children = (WorkRef("ETQR-170", release="2019-12-01"), WorkRef("ETQR-171", release="2019-12-01"))
    works = [
        AvbaseWork("BAZX-268", "", children=children),
        AvbaseWork("ETQR-170", "other", release="2023-01-01"),
        AvbaseWork("ETQR-171", "other", release="2023-01-01"),
    ]
    assert by_id(judge([film(1, "BAZX-268")], works, unchecked=()))[1].total == 2


def test_owner_date_on_the_list_beats_the_library_date() -> None:
    owned = AvbaseWork("CLO-292", "", release="2020-12-18", parents=(WorkRef("VDD-130", release="2020-12-18"),))
    films = [film(1, "CLO-292", release="2020-12-18", runtime=60), film(2, "VDD-130", release="2020-12-15")]
    assert by_id(judge(films, [owned])).get(1) is None, "同一天发售, 不是从它重新剪辑的"


def test_owner_date_written_beside_the_film_is_enough() -> None:
    owned = AvbaseWork("CLO-292", "", parents=(WorkRef("VDD-130", release="2017-09-01"),))
    assert judge([film(1, "CLO-292", release="2023-09-15")], [owned], unchecked=()).links == ()


def test_member_is_compared_by_its_own_date_not_its_alias() -> None:
    """站点把后来剪的短片也写成别的影片的别名, 拿那部片的日期去比会得出相反的结论."""
    films = [film(1, "VDD-107", release="2015-07-31"), film(2, "VDD-100", release="2015-01-01"), film(3, "VDD-101")]
    works = [
        work("VDD-107", "CLO-2 CLO-51", release="2015-07-31"),
        work("VDD-100", "CLO-2", release="2015-01-01"),
        work("VDD-101", "CLO-51", release="2015-02-01"),
        work("CLO-2", release="2019-10-04"),
        work("CLO-51", release="2020-06-19"),
    ]
    assert judge(films, works, unchecked=()).films == ()


def test_original_is_not_a_recut_of_a_later_and_longer_film() -> None:
    films = [film(1, "SHKD-703", release="2016-07-07"), film(2, "ATKD-424", release="2020-11-07", runtime=240)]
    assert judge(films, [work("SHKD-703", "ATKD-424")]).films == ()


@pytest.mark.parametrize(
    ("owner", "unchecked", "found"),
    [
        pytest.param([work("ORG-1", "AAA-1 AAA-2")], ("aaa2",), False, id="名单里有一条还没查过"),
        pytest.param([work("ORG-1", "AAA-1 AAA-2"), work("AAA-2", release="2021-01-01")], (), False, id="只剩一条"),
        pytest.param([work("ORG-1", "AAA-1 AAA-2"), work("AAA-2", release="2019-01-01")], (), True, id="两条都更早"),
        pytest.param([work("ORG-1", "ORG-1A ORG-1B")], (), False, id="对方只是拆成几段"),
        pytest.param([work("ORG-1")], (), False, id="对方没有名单"),
        pytest.param([], (), False, id="对方自己还没查过"),
        pytest.param([], None, True, id="关掉补查"),
    ],
)
def test_owner_in_the_library_is_labelled_by_the_same_rule(
    owner: list[AvbaseWork], unchecked: tuple[str, ...] | None, found: bool
) -> None:
    """从被收录的一方得知的关系也会给收录方贴标签, 标准与从它的名单判断相同."""
    films = [film(1, "ORG-1", release="2020-01-01", runtime=240), film(2, "AAA-1", release="2018-01-01")]
    result = judge(films, [work("AAA-1", parents="ORG-1", release="2018-01-01"), *owner], unchecked=unchecked)
    assert (1 in by_id(result), bool(result.links)) == (found, found)


@pytest.mark.parametrize("release", ["2014-01-01", "2020-11-07"])
def test_compilation_is_not_an_alias_of_the_only_film_listing_it(release: str) -> None:
    """站点把后来的精选写成较早那部的 children, 精选收录的片不能因此记到较早那部名下."""
    films = [film(1, "SHKD-703", release="2016-07-07"), film(2, "ADN-271", release=release)]
    works = [
        work("SHKD-703", "ATKD-424", release="2016-07-07"),
        work("ADN-271", parents="ATKD-424", release=release),
        work("ATKD-424", "ADN-271 ADN-280", release="2021-06-01"),
    ]
    result = judge(films, works, unchecked=())
    assert result.films == ()
    assert [(link.compilation_number, link.compilation_id) for link in result.links] == [("ATKD-424", None)]


def test_member_with_a_colliding_number_is_not_taken_from_another_studio() -> None:
    films = [film(1, "BAZX-268")]
    children = (WorkRef("OKS-001", "a"), WorkRef("OKS-002", "a"))
    works = [AvbaseWork("BAZX-268", "", children=children), work("OKS-001", prefix="b", release="2010-01-01")]
    assert judge(films, works, unchecked=()).films == (), "撞号的那条不是名单里写的, 日期不算数"


def test_owner_outside_the_library_released_earlier_is_the_original() -> None:
    films = [film(1, "CLO-292", release="2023-09-15")]
    works = [
        work("CLO-292", parents="VDD-130", release="2023-09-15"),
        work("VDD-130", "CLO-292 CLO-293", release="2017-09-01"),
    ]
    assert judge(films, works).links == ()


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


def test_sound_does_not_link_a_film_to_itself() -> None:
    result = judge([film(1, "MDTM-729")], [work("MDTM-729", "OTIM-1")], sounds=[heard("OTIM-1", "MDTM-729", (0, 9, 0))])
    assert (result.films, result.links) == ((), ())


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


@pytest.mark.parametrize(("kept", "judged"), [(False, False), (True, True)])
def test_bonus_disc_pack_is_not_a_compilation(kept: bool, judged: bool) -> None:
    films = [film(1, "AAA-001", title="新作 総集編付き2枚組", runtime=300), film(2, "AAA-002")]
    heard = [SoundResult(number_key("AAA-001"), number_key("AAA-002"), (), True)]
    edits = [edit("AAA-001", "AAA-002", True)] if kept else []

    judgment = judge(films, [], edits, heard)

    assert (1 in by_id(judgment)) is judged
    assert sources(judgment, 1) == [("AAA-002", 2)]


def test_members_named_in_the_plot() -> None:
    """(Q474) 简介点名收录: 「収録作品」后引号里的片名按片库里同演员的片认, 番号照收, 不靠 avbase 名单."""
    plot = "収録作品：「海辺の架空物語」「雨の日の架空授業」 ほかに ZZSB-001、ZZSB-010 の場面も。"
    films = [
        film(1, "ZZSB-095", title="海辺の架空物語", actors=("甲",), release="2019-01-01"),
        film(2, "ZZSB-096", title="雨の日の架空授業", actors=("甲",), release="2019-02-01"),
        film(3, "ZZSB-097", runtime=240, plots=(plot,), actors=("甲",)),
        film(4, "ZZSB-001", release="2019-03-01"),
    ]
    result = judge(films, [])
    assert sorted(sources(result, 3)) == [("ZZSB-001", 4), ("ZZSB-010", None), ("ZZSB-095", 1), ("ZZSB-096", 2)]
    assert all(link.bases == frozenset({LinkBasis.PLOT}) for link in result.links if link.compilation_id == 3)
    assert by_id(result)[3].kind is CompilationKind.SELECTION


@pytest.mark.parametrize("stated", [False, True], ids=["只是清单里的重发对", "网站写明收录"])
def test_reissue_sounds_never_become_links(stated: bool) -> None:
    films = [film(1, "DFE-056", file_seconds=3600), film(2, "KDFE-056", release="2021-01-01", file_seconds=3600)]
    pair = ReissuePair(number_key("KDFE-056"), number_key("DFE-056"))
    heard = SoundResult(pair.later, pair.earlier, ((0, 3600, 0),), True)
    works = [work("KDFE-056", parents="DFE-056")] if stated else []
    linked = [ReissuePair(number_key("DFE-056"), number_key("KDFE-056"))]
    result = judge(films, works, sounds=[heard], twins=[pair, *linked])
    assert result.links == ()
    assert result.films == ()
    assert {(row.metadata_id, row.presence) for row in result.overlaps} == {
        (1, OverlapPresence.SAME),
        (2, OverlapPresence.SAME),
    }


def test_twin_with_a_stated_link_is_judged_as_a_link() -> None:
    films = [film(1, "CLO-256", release="2021-01-01", runtime=60), film(2, "VDD-120")]
    pair = ReissuePair(number_key("CLO-256"), number_key("VDD-120"))
    heard = SoundResult(pair.later, pair.earlier, ((0, 3600, 0),), True)
    result = judge(films, [work("CLO-256", parents="VDD-120")], sounds=[heard], twins=[pair])
    [link] = result.links
    assert LinkBasis.SOUND in link.bases


def test_judgment_carries_overlaps_and_forms() -> None:
    films = [
        film(1, "CLO-256", release="2021-01-01", runtime=60, file_seconds=1800),
        film(2, "VDD-120", file_seconds=7200),
        film(3, "AAA-001", file_seconds=1800, content_type=ContentType.CENSORED),
    ]
    result = judge(films, [work("CLO-256", parents="VDD-120")])
    assert [(row.metadata_id, row.other_id, row.presence) for row in result.overlaps] == [
        (1, 2, OverlapPresence.POSSIBLE)
    ]
    assert [row.metadata_id for row in result.forms] == [3]
