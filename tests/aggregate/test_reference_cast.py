"""(fork) 名单上只有 JavLibrary 列了的人: 两个独立站点组的完整演员表都没有她、她的演员页也没列本片时转待审, 演员条目不动."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from pathlib import Path

import pytest

from amane.aggregate import aggregate
from amane.aggregate.actor_merge import ActorEntity
from amane.aggregate.reference_cast import unbacked_reference_names
from amane.crawlers.models import FilmActor, SearchQuery
from amane.enums import ActorGender
from tests.aggregate.test_costar_supplement import AVB, SGW, A, B, C, D, _costars, _dmm, _f, _names
from tests.aggregate.test_engine import MockCrawler
from tests.aggregate.test_rescue import BUS, DMM, NUMBER, _film, _priority

JL = "javlibrary"
MAN = FilmActor(name="男優甲", gender=ActorGender.MALE)

Lists = Sequence[tuple[str, Sequence[FilmActor]]]
LACKING: Lists = [(JL, _f(A, C)), (AVB, _f(A)), (SGW, _f(A))]


@pytest.mark.parametrize(
    ("current", "sources", "expected"),
    [
        pytest.param(_f(A, C), LACKING, [C], id="两组完整演员表都没有她"),
        pytest.param([*_f(A, C), MAN], [(JL, _f(A, C)), (AVB, [*_f(A), MAN]), (SGW, _f(A))], [C], id="男优不影响"),
        pytest.param(_f(A, C), [*LACKING, ("local_nfo", _f(A, C))], [C], id="旧 NFO 列了不算"),
        pytest.param(_f(A, C), LACKING[:2], [], id="只有一组完整演员表"),
        pytest.param(_f(A, C), [*LACKING[:2], (BUS, _f(A))], [], id="第二组不是完整演员表的站"),
        pytest.param(_f(A, C), [*LACKING[:2], ("avbase:ja", _f(A))], [], id="同一站点组不算两组"),
        pytest.param(_f(A, C), [*LACKING, (BUS, _f(A, C))], [], id="别的站也列了她"),
        pytest.param(
            _f(A, C), [(JL, _f(A, C)), (AVB, _f(A, B)), (SGW, _f(A))], [], id="一站多出的人可能是她的另一个名字"
        ),
        pytest.param(_f(A, C), [(JL, _f(A, C)), (AVB, _f(A, B)), (SGW, _f(A, B))], [C], id="两组都写的另一个人会补入"),
        pytest.param(
            _f(A, B, C),
            [(JL, _f(A, B, C)), (AVB, _f(A, D)), (SGW, _f(A, B))],
            [C],
            id="一站多出的人能配给名单上别的没对上的人",
        ),
        pytest.param(_f(A, C), [(JL, _f(A, C)), (AVB, []), (SGW, [MAN])], [], id="表是空的 / 只有男优"),
        pytest.param(_f(C), [(JL, _f(C)), (AVB, _f(A)), (SGW, _f(A))], [], id="名单只有她: 不会清空名单"),
        pytest.param(_f(A, C), [("local_nfo", _f(A, C)), (AVB, _f(A)), (SGW, _f(A))], [], id="没有任何网上来源列了她"),
        pytest.param([], LACKING, [], id="名单是空的"),
    ],
)
def test_unbacked_reference_names(current: list[FilmActor], sources: Lists, expected: list[str]) -> None:
    assert unbacked_reference_names(current, sources, {}) == expected


@pytest.mark.parametrize(
    ("identity", "approved", "stated", "expected"),
    [
        pytest.param({C: ActorEntity(ids=frozenset({7}))}, (), None, [C], id="演员库有她但作品列表没有本片"),
        pytest.param(
            {C: ActorEntity(ids=frozenset({7}), film_pages=("minnano",))}, (), None, [], id="她的演员页列了本片"
        ),
        pytest.param({}, (C,), None, [], id="用户采纳过"),
        pytest.param({}, (), 2, [], id="片名人数有她才对得上"),
        pytest.param({}, (), 1, [C], id="片名人数与完整演员表一致"),
        pytest.param({}, (), 4, [C], id="片名人数怎样都对不上: 不作依据"),
    ],
)
def test_other_evidence_keeps_her(
    identity: Mapping[str, ActorEntity], approved: Collection[str], stated: int | None, expected: list[str]
) -> None:
    assert unbacked_reference_names(_f(A, C), LACKING, identity, approved=approved, stated=stated) == expected


def test_alias_in_a_complete_list_counts_as_her() -> None:
    """完整演员表写的是她的另一个名字 (演员库同一实体): 不是只有 JavLibrary 列了她."""
    identity = {name: ActorEntity(ids=frozenset({7})) for name in (B, C)}
    sources = [(JL, _f(A, C)), (AVB, _f(A, B)), (SGW, _f(A))]
    assert unbacked_reference_names(_f(A, C), sources, identity) == []


@pytest.mark.parametrize(
    ("entity", "expected"),
    [
        pytest.param(ActorEntity(ids=frozenset({8})), [C], id="演员库里有她"),
        pytest.param(ActorEntity(ids=frozenset({8}), placeholder=True), [], id="只是占位"),
        pytest.param(ActorEntity(ambiguous=True), [], id="同名多人"),
    ],
)
def test_an_extra_person_from_one_site_must_be_someone_on_file(entity: ActorEntity, expected: list[str]) -> None:
    """一站多出的人: 演员库里有她就是另一个人 (按单源补入), 定不下是谁时可能是 C 的另一个名字."""
    sources = [(JL, _f(A, C)), (AVB, _f(A, B)), (SGW, _f(A))]
    assert unbacked_reference_names(_f(A, C), sources, {B: entity}) == expected


async def _run(avbase: Sequence[str], sougou: Sequence[str], *, bus: Sequence[str] = (), **kw: object):
    """DMM 不缺别的字段但没列演员, 名单取自 JavLibrary (A C); 兜底两站给完整演员表."""
    crawlers = {
        DMM: MockCrawler(_dmm()),
        JL: MockCrawler(_film(actors=_f(A, C))),
        BUS: MockCrawler(_film(actors=_f(*bus))),
        AVB: MockCrawler(_film(actors=_f(*avbase))),
        SGW: MockCrawler(_film(actors=_f(*sougou))),
    }
    return await aggregate(
        SearchQuery(NUMBER),
        crawlers,  # type: ignore[arg-type]
        _priority([DMM, JL, BUS]),
        rescue_sites=[AVB, SGW],
        costar_narrow=True,
        **kw,  # type: ignore[arg-type]
    )


class TestEngine:
    @pytest.mark.asyncio
    async def test_complete_casts_without_her_move_her_to_review(self) -> None:
        result = await _run([A], [A])
        assert _names(result) == [A]
        assert _costars(result) == {C: ("pending", "reference_only")}
        assert result.costars[0]["groups"] == [JL]
        assert C not in result.actor_sources

    @pytest.mark.asyncio
    async def test_the_person_both_casts_name_instead_is_added(self) -> None:
        """两站都写 B、只有 JavLibrary 写 C: 以前 B 被当成 C 的改名留在待审, 现在 B 补进名单, C 转待审."""
        result = await _run([A, B], [B, A])
        assert _names(result) == [A, B]
        assert _costars(result) == {C: ("pending", "reference_only"), B: ("adopted", None)}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("lists", "kw"),
        [
            pytest.param(([A], []), {}, id="只有一站给了名单"),
            pytest.param(([A], [A, C]), {}, id="一站列了她"),
            pytest.param(([A], [A]), {"approved_costars": (C,)}, id="用户采纳过"),
            pytest.param(([A], [A]), {"bus": (A, C)}, id="javbus 也列了她"),
        ],
    )
    async def test_she_stays_without_enough_evidence(self, lists: tuple[list[str], list[str]], kw: dict) -> None:
        result = await _run(*lists, **kw)
        assert _names(result) == [A, C]
        assert "pending" not in {status for status, _ in _costars(result).values()}

    @pytest.mark.asyncio
    async def test_revoked_costar_is_neither_listed_nor_reviewed_again(self) -> None:
        result = await _run([A], [A], suppressed_costars=(C,))
        assert _names(result) == [A]
        assert result.costars == []


@pytest.mark.asyncio
async def test_q563_a_verified_actress_with_independently_listed_works_stays_listed() -> None:
    """(fork, Q563, 用户 12-31) 只有 JavLibrary 列、完整演员表都没有: 演员库确认真实、她别的作品独立来源也署她 -> 不再一律转待审."""

    async def check(ids_by_name: Mapping[str, Collection[int]]) -> dict[str, tuple[str, frozenset[str]]]:
        return {name: ("profiled", frozenset({"independent_works"})) for name in ids_by_name}

    result = await _run([A], [A], check_costar_identity=check)
    assert _names(result) == [A, C]
    assert _costars(result).get(C, ("", None))[0] != "pending"


class _Works:
    """(fork, Q563) 库内数据近似 + 参考站作品表."""

    def __init__(self, identity: str, independent: tuple[str, ...] | None) -> None:
        self.identity = identity
        self.independent = independent

    async def __call__(self, ids_by_name: dict[str, object]) -> dict[str, tuple[str, frozenset[str]]]:
        return dict.fromkeys(ids_by_name, (self.identity, frozenset()))

    async def reference_works(self, name: str) -> object:
        from amane.aggregate.reference_works import ReferenceWorks

        if self.independent is None:
            return None
        return ReferenceWorks(("XYZ-1", "XYZ-2"), self.independent)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("independent", "listed"),
    [(("XYZ-1",), True), ((), False), (None, False)],
    ids=["another-source-lists-her", "no-other-source", "works-unavailable"],
)
async def test_q563_reference_works_decide_a_name_the_library_does_not_know(
    independent: tuple[str, ...] | None, listed: bool
) -> None:
    """(fork, Q563) 库里没有她: 看参考站她的作品表, 那些作品别的来源也署她才留在名单上; 取不到照旧待审."""
    result = await _run([A], [A], check_costar_identity=_Works("unknown", independent))
    assert (C in _names(result)) is listed


@pytest.mark.asyncio
async def test_q563_works_fetched_online_still_count_in_an_offline_recompute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork, Q563) 在线取过作品表的人, 离线重算读第一层存下来的, 不被打回待审."""
    from types import SimpleNamespace

    from amane.crawlers.sites.javlibrary import JavLibraryCrawler, StarWorks
    from amane.handlers.scrape import _CostarChecker
    from amane.sources import runtime as sources_runtime
    from amane.sources.store import SourcesStore

    class _Repo:
        async def get_actors_by_names(self, names: list[str]) -> list[object]:
            return []

        async def costar_independent_listing(
            self, numbers: tuple[str, ...], names: set[str], *, exclude_metadata_id: int | None = None
        ) -> tuple[str, ...]:
            return tuple(n for n in numbers if n == "XYZ-1")

    async def star_works(self: object, number: str, names: object) -> StarWorks:
        return StarWorks("https://www.javlibrary.com/cn/vl_star.php?s=ab1", (NUMBER, "XYZ-1"), True)

    monkeypatch.setattr(JavLibraryCrawler, "star_works", star_works)

    async def check(ids_by_name: Mapping[str, Collection[int]]) -> dict[str, tuple[str, frozenset[str]]]:
        return dict.fromkeys(ids_by_name, ("unknown", frozenset()))

    class _Factory:
        async def get_crawlers(self, names: object) -> dict[str, object]:
            return {JL: JavLibraryCrawler(SimpleNamespace())}  # type: ignore[arg-type]

    store = SourcesStore(tmp_path / "sources.db")
    sources_runtime.set_store(store)
    try:
        online = _CostarChecker(check, _Repo(), _Factory(), NUMBER, None, online=True)  # type: ignore[arg-type]
        assert C in _names(await _run([A], [A], check_costar_identity=online))
        offline = _CostarChecker(check, _Repo(), _Factory(), NUMBER, None, online=False)  # type: ignore[arg-type]
        assert C in _names(await _run([A], [A], check_costar_identity=offline))
    finally:
        sources_runtime.set_store(None)
        await store.close()
