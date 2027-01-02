"""内容已在库的标记与配信短片: 谁被标、标成什么 (纯函数)."""

import pytest

from amane.compilation.kinds import (
    CompilationKind,
    FilmForm,
    LinkBasis,
    OverlapBasis,
    OverlapPresence,
    OverlapRelation,
)
from amane.compilation.models import (
    CompilationFilm,
    LibraryFilm,
    Link,
    Overlap,
    ReissuePair,
    SoundResult,
)
from amane.compilation.numbers import number_key
from amane.compilation.overlap import coverage_of, describe, forms_of, overlaps_of, strongest
from amane.parsing import ContentType

SOUND = frozenset({LinkBasis.SOUND})
CANDIDATE, SAME, POSSIBLE = OverlapPresence.CANDIDATE, OverlapPresence.SAME, OverlapPresence.POSSIBLE

Span = tuple[int, int, int]


def film(film_id: int, number: str, seconds: float | None) -> LibraryFilm:
    return LibraryFilm(film_id, number, file_seconds=seconds, content_type=ContentType.CENSORED)


def link(spans: tuple[Span, ...] = (), bases: frozenset[LinkBasis] = SOUND, **values: object) -> Link:
    return Link("OWN-1", "SRC-1", 1, 2, bases=bases, spans=spans, **values)  # type: ignore[arg-type]


def marks(
    owner: float | None, source: float | None, found: Link, kind: CompilationKind = CompilationKind.RECUT
) -> dict[str, tuple[OverlapPresence, OverlapRelation, OverlapBasis]]:
    films = [film(1, "OWN-1", owner), film(2, "SRC-1", source)]
    rows = overlaps_of(films, [CompilationFilm(1, kind)], [found], (), {})
    names = {1: "owner", 2: "source"}
    return {names[row.metadata_id]: (row.presence, row.relation, row.basis) for row in rows}


def test_recut_inside_its_source_is_candidate() -> None:
    films = [film(1, "CLO-292", 3600), film(2, "VDD-157", 7200)]
    found = Link("CLO-292", "VDD-157", 1, 2, bases=SOUND, spans=((0, 3500, 100),))
    [row] = overlaps_of(films, [CompilationFilm(1, CompilationKind.RECUT)], [found], (), {})
    assert row == Overlap(
        1,
        2,
        "VDD-157",
        CANDIDATE,
        OverlapRelation.RECUT_OF,
        OverlapBasis.SOUND,
        unmatched_seconds=100,
        longest_gap_seconds=0,
        covered_ratio=3500 / 3600,
    )
    assert describe(row) == "剪自 VDD-157"


def test_short_included_in_dvd_marks_the_short() -> None:
    found = link(((600, 2400, 0),))
    assert marks(7200, 1800, found, CompilationKind.CLIPS) == {
        "source": (CANDIDATE, OverlapRelation.INCLUDED_IN, OverlapBasis.SOUND)
    }


def test_mutual_containment_marks_both_same() -> None:
    assert marks(3600, 3600, link(((0, 3600, 0),))) == {
        "owner": (SAME, OverlapRelation.RECUT_OF, OverlapBasis.SOUND),
        "source": (SAME, OverlapRelation.INCLUDED_IN, OverlapBasis.SOUND),
    }


@pytest.mark.parametrize("kind", [CompilationKind.SELECTION, None], ids=["精选", "种类为空"])
def test_mutual_containment_outside_markable_kinds_marks_neither(kind: CompilationKind | None) -> None:
    films = [film(1, "OWN-1", 3500), film(2, "SRC-1", 3500)]
    compiled = [CompilationFilm(1, kind)] if kind is not None else []
    assert overlaps_of(films, compiled, [link(((0, 3500, 0),))], (), {}) == ()


@pytest.mark.parametrize(("owner", "source"), [(3600, 3600), (1800, 7200)])
def test_selection_side_is_never_marked(owner: int, source: int) -> None:
    found = marks(owner, source, link(((0, owner, 0),)), CompilationKind.SELECTION)
    assert "owner" not in found


@pytest.mark.parametrize(
    ("source", "marked"),
    [
        pytest.param(7200, False, id="完整正片被精选收录"),
        pytest.param(3601, False, id="超过一小时"),
        pytest.param(3600, True, id="一小时整"),
        pytest.param(1800, True, id="短片"),
        pytest.param(None, False, id="时长缺失"),
    ],
)
@pytest.mark.parametrize("kind", [CompilationKind.SELECTION, CompilationKind.CLIPS, CompilationKind.RECUT])
def test_only_a_short_source_becomes_candidate_by_sound(
    source: int | None, marked: bool, kind: CompilationKind
) -> None:
    found = marks(14400, source, link(((0, source or 3600, 0),)), kind)
    assert (found.get("source", (None,))[0] is CANDIDATE) is marked


@pytest.mark.parametrize(
    ("spans", "inside"),
    [
        pytest.param(((0, 3301, 0),), True, id="没对上 299"),
        pytest.param(((0, 3299, 0),), False, id="没对上 301"),
        pytest.param(((0, 1000, 0), (1120, 3600, 1120)), True, id="中间空档 120"),
        pytest.param(((0, 1000, 0), (1121, 3600, 1121)), False, id="中间空档 121"),
        pytest.param(((200, 3600, 200),), True, id="开头空档 200 只计合计"),
    ],
)
def test_thresholds_count_head_and_tail_but_gap_rule_only_inside(spans: tuple[Span, ...], inside: bool) -> None:
    assert ("owner" in marks(3600, 90000, link(spans))) is inside


@pytest.mark.parametrize(("owner", "source"), [(None, 3600), (3600, None)])
def test_missing_seconds_fall_back_to_possible(owner: int | None, source: int | None) -> None:
    assert marks(owner, source, link(((0, 3600, 0),))) == {
        "owner": (POSSIBLE, OverlapRelation.RECUT_OF, OverlapBasis.SOUND)
    }


def test_user_confirmed_without_sound_is_only_possible() -> None:
    user = link(bases=frozenset({LinkBasis.USER}))
    assert marks(3600, 7200, user) == {"owner": (POSSIBLE, OverlapRelation.RECUT_OF, OverlapBasis.USER)}
    assert marks(7200, 1800, user, CompilationKind.SELECTION) == {
        "source": (POSSIBLE, OverlapRelation.INCLUDED_IN, OverlapBasis.USER)
    }
    assert marks(14400, 7200, user, CompilationKind.SELECTION) == {}


def test_stated_needs_a_short_shorter_source() -> None:
    stated = link(bases=frozenset({LinkBasis.AVBASE}))
    assert marks(1800, 7200, stated) == {"owner": (POSSIBLE, OverlapRelation.RECUT_OF, OverlapBasis.STATED)}
    clips = CompilationKind.CLIPS
    assert marks(7200, 3600, stated, clips) == {"source": (POSSIBLE, OverlapRelation.INCLUDED_IN, OverlapBasis.STATED)}
    assert marks(7200, 3601, stated, clips) == {}
    assert marks(1800, 1800, stated, clips) == {}
    assert marks(None, 1800, stated, clips) == {}


@pytest.mark.parametrize(
    "found",
    [
        pytest.param(link(bases=frozenset({LinkBasis.INFERRED})), id="只靠推断"),
        pytest.param(link(bases=frozenset({LinkBasis.INFERRED}), candidate=True), id="可能"),
        pytest.param(link(((0, 3600, 0),), removed=True), id="用户去掉"),
        pytest.param(link(bases=frozenset({LinkBasis.AVBASE}), unheard=True), id="声纹没对上"),
    ],
)
def test_inferred_candidate_removed_and_unheard_are_ignored(found: Link) -> None:
    assert marks(3600, 3600, found) == {}


def reissued(
    later: float | None, earlier: float | None, heard: tuple[Span, ...] | None
) -> dict[str, tuple[OverlapPresence, OverlapRelation, OverlapBasis]]:
    """``heard``: ``None`` 是没比过, 空元组是没对上."""
    films = [film(1, "KDFE-056", later), film(2, "DFE-056", earlier)]
    pair = ReissuePair(number_key("KDFE-056"), number_key("DFE-056"))
    sounds = {}
    if heard is not None:
        key = (pair.later, pair.earlier)
        sounds[key] = SoundResult(*key, spans=heard, matched=bool(heard))
    rows = overlaps_of(films, [], [], [pair], sounds)
    return {row.other_number: (row.presence, row.relation, row.basis) for row in rows}


def test_reissue_possible_until_compared_then_same_or_nothing() -> None:
    reissue = OverlapRelation.REISSUE_OF
    unsure = (POSSIBLE, reissue, OverlapBasis.CATALOG)
    assert reissued(3600, 3600, None) == {"DFE-056": unsure, "KDFE-056": unsure}
    same = (SAME, reissue, OverlapBasis.SOUND)
    assert reissued(3600, 3600, ((0, 3600, 0),)) == {"DFE-056": same, "KDFE-056": same}
    assert reissued(3600, 3600, ()) == {}
    assert reissued(1800, 7200, ((0, 1800, 0),)) == {"DFE-056": (CANDIDATE, reissue, OverlapBasis.SOUND)}
    assert reissued(7200, 7200, ((0, 1800, 0),)) == {}
    assert reissued(None, 3600, ((0, 3600, 0),)) == {"DFE-056": unsure, "KDFE-056": unsure}


def test_strongest_first() -> None:
    def row(number: str, presence: OverlapPresence) -> Overlap:
        return Overlap(1, 2, number, presence, OverlapRelation.RECUT_OF, OverlapBasis.SOUND)

    found = strongest([row("B", POSSIBLE), row("C", CANDIDATE), row("A", SAME), row("A", CANDIDATE)])
    assert [(item.other_number, item.presence) for item in found] == [
        ("A", CANDIDATE),
        ("C", CANDIDATE),
        ("A", SAME),
        ("B", POSSIBLE),
    ]
    assert describe(row("CLO-292", CANDIDATE), covering=True) == "被剪成 CLO-292"


@pytest.mark.parametrize(
    ("values", "recut", "split", "short"),
    [
        pytest.param({}, False, False, True, id="配信短片"),
        pytest.param({"file_seconds": 3601}, False, False, False, id="超过一小时"),
        pytest.param({"file_seconds": None}, False, False, False, id="没有时长"),
        pytest.param({"release_physical": "2020-01-01"}, False, False, False, id="有实体版"),
        pytest.param(
            {"release_physical": "2020-01-01", "physical_javdb_only": True}, False, False, True, id="实体日只有javdb"
        ),
        pytest.param({}, True, False, False, id="重新剪辑"),
        pytest.param({}, False, True, False, id="分割版"),
        pytest.param({"content_type": ContentType.FC2}, False, False, False, id="FC2"),
    ],
)
def test_digital_short(values: dict[str, object], recut: bool, split: bool, short: bool) -> None:
    base: dict[str, object] = {"file_seconds": 3600, "content_type": ContentType.CENSORED}
    item = LibraryFilm(1, "AAA-001", **(base | values))  # type: ignore[arg-type]
    kinds = [CompilationFilm(1, CompilationKind.RECUT)] if recut else []
    found = forms_of([item], kinds, {number_key("AAA-001")} if split else set())
    assert [row.form for row in found] == ([FilmForm.DIGITAL_SHORT] if short else [])


def test_coverage_of() -> None:
    found = coverage_of(1000, [(0, 300, 0), (200, 500, 900), (900, 1200, 0)])
    assert (found.covered_seconds, found.unmatched_seconds, found.ratio) == (600, 400, 0.6)
    unknown = coverage_of(None, [(0, 300, 0)])
    assert (unknown.covered_seconds, unknown.unmatched_seconds, unknown.ratio) == (300, None, None)
