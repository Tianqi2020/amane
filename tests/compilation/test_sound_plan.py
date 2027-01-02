"""要比哪些: 名单里的在前, 推测的按像不像排, 不该比的不列."""

from amane.compilation.kinds import CompilationKind, LinkBasis
from amane.compilation.models import CompilationFilm, LibraryFilm, Link
from amane.compilation.sound.plan import SUSPECTS, Candidates, candidates_for


def film(film_id: int, number: str, **values: object) -> LibraryFilm:
    base: dict[str, object] = {"release": "2020-01-01", "runtime": 120, "studio": "甲", "series": "", "actors": ("乙",)}
    return LibraryFilm(film_id, number, **(base | values))  # type: ignore[arg-type]


def compilation(film_id: int, kind: CompilationKind = CompilationKind.SELECTION) -> CompilationFilm:
    return CompilationFilm(film_id, kind, total=0, in_library=0, level=None)


def numbers(films: tuple[LibraryFilm, ...]) -> list[str]:
    return [item.number for item in films]


BEST = film(1, "BEST-1", release="2021-01-01", runtime=240, series="丙")


def test_listed_first_then_the_most_alike() -> None:
    films = [
        BEST,
        film(2, "AAA-2"),
        film(3, "AAA-3", actors=("別",), series="丙"),
        film(4, "AAA-4", studio="別社"),
        film(5, "AAA-5", studio="別社", actors=("別",)),
        film(6, "AAA-6"),
        film(7, "AAA-7", release="2022-01-01"),
        film(8, "AAA-8", release=None),
        film(9, "AAA-9", runtime=300),
    ]
    links = [
        Link("BEST-1", "AAA-6", 1, 6, candidate=True),
        Link("BEST-1", "AAA-5", 1, 5),
        Link("BEST-1", "AAA-2", 1, 2, removed=True),
        Link("BEST-1", "GONE-1", 1, None),
        Link("OTHER-1", "AAA-4", None, 4),
    ]
    [found] = candidates_for(films, [compilation(1)], links)
    assert (numbers(found.linked), numbers(found.suspects)) == (["AAA-5", "AAA-6"], ["AAA-3", "AAA-2", "AAA-4"])


def test_kinds_that_need_no_guessing() -> None:
    films = [BEST, film(2, "AAA-2"), film(3, "CLO-1", release="2021-01-01", runtime=60)]
    recut = Link("CLO-1", "AAA-2", 3, 2)
    found = candidates_for(
        films, [compilation(1, CompilationKind.CLIPS), compilation(3, CompilationKind.RECUT)], [recut]
    )
    assert found == [Candidates(films[2], (films[1],))], "短片合并没有在库的短原片就不比; 重新剪辑已知道原片就不再猜"
    [unknown] = candidates_for(films, [compilation(3, CompilationKind.RECUT)], [])
    assert numbers(unknown.suspects) == ["AAA-2"]


def test_asked_films_come_first_even_if_not_compilations() -> None:
    films = [BEST, film(2, "AAA-2"), film(3, "AAA-3", release="2020-06-01")]
    assert [entry.film.id for entry in candidates_for(films, [compilation(1)], [], [3, 404])] == [3, 1]
    clips = candidates_for(films, [compilation(1, CompilationKind.CLIPS)], [], [1])
    assert [entry.film.id for entry in clips] == [1], "用户要求的短片合并也比"


def test_the_makers_of_known_sources_count_too() -> None:
    """合集是另一个牌子出的: 与已知原片同一家的才值得去取, 只有演员相同的不值得."""
    best = film(1, "ONEX-1", release="2021-01-01", runtime=240, studio="合集牌子")
    films = [
        best,
        film(2, "MDT-2"),
        film(3, "MDT-3", release="2015-01-01"),
        *(film(i, f"O-{i}", studio="別社") for i in (4, 5)),
    ]
    [found] = candidates_for(films, [compilation(1)], [Link("ONEX-1", "MDT-2", 1, 2)])
    assert (numbers(found.to_take), len(found.suspects)) == (["MDT-2", "MDT-3"], 3)
    [unlisted] = candidates_for(films, [compilation(1)], [])
    assert len(unlisted.to_take) == 4, "一部原片都不知道时按演员来"


def test_prints_are_taken_for_only_a_few_suspects() -> None:
    films = [BEST, *(film(i, f"AAA-{i}") for i in range(2, 40)), film(50, "BBB-1", actors=())]
    [found] = candidates_for(films, [compilation(1)], [Link("BEST-1", "BBB-1", 1, 50)])
    assert len(found.suspects) == 38 and len(found.to_take) == 1 + SUSPECTS
    undated = film(60, "BEST-2", release=None)
    assert candidates_for([undated, *films], [compilation(60)], []) == [Candidates(undated)]


def test_films_outside_the_compilations_are_still_compared() -> None:
    """(fork) 附赠总集编碟的两碟装与声纹依据收录关系的收录方不在合集表里, 重比时照样要排, 否则关系没了找不回来."""
    films = [
        film(1, "NEW-1", release="2021-01-01", runtime=300, title="新作 総集編付き2枚組"),
        film(2, "AAA-2"),
        film(3, "NEW-3", release="2021-01-01", runtime=300),
        film(4, "NEW-4", release="2021-01-01", runtime=300),
    ]
    heard = Link("NEW-3", "AAA-2", 3, 2, bases=frozenset({LinkBasis.SOUND}))
    stated = Link("NEW-4", "AAA-2", 4, 2, bases=frozenset({LinkBasis.PLOT}))
    found = candidates_for(films, [], [heard, stated])
    assert [entry.film.number for entry in found] == ["NEW-1", "NEW-3"]
    assert numbers(found[1].linked) == ["AAA-2"]


def test_clips_compare_only_short_sources_in_library() -> None:
    films = [
        BEST,
        film(2, "AAA-2", file_seconds=1800),
        film(3, "AAA-3", file_seconds=7200, runtime=30),
        film(4, "AAA-4", runtime=40),
        film(5, "AAA-5", runtime=None),
    ]
    links = [Link("BEST-1", f"AAA-{i}", 1, i) for i in range(2, 6)]
    [found] = candidates_for(films, [compilation(1, CompilationKind.CLIPS)], links)
    assert (numbers(found.linked), found.suspects) == (["AAA-2", "AAA-4"], ())
    assert candidates_for(films, [compilation(1, CompilationKind.CLIPS)], links[1:2]) == []


def test_reissue_pairs_compare_later_against_earlier() -> None:
    films = [BEST, film(2, "AAA-2"), film(3, "KDFE-056", release="2020-06-01"), film(4, "DFE-056")]
    assert candidates_for(films, [], [], twins=[(3, 4)]) == [Candidates(films[2], (films[3],))]
    [plain] = candidates_for(films, [compilation(1)], [])
    assert "AAA-2" in numbers(plain.suspects)
    [merged] = candidates_for(films, [compilation(1)], [], twins=[(1, 2)])
    assert numbers(merged.linked) == ["AAA-2"]
    assert "AAA-2" not in numbers(merged.suspects)
    assert len(merged.to_take) == len(plain.to_take)
