"""名单不空时补漏掉的共演 (台账 Q142): 多个独立来源 (站点组) 列了、主名单没有的非男共演直接补, 单源 / 身份定不下的进待审."""

from __future__ import annotations

import pytest

from amane.aggregate import aggregate
from amane.aggregate.actor_merge import ActorEntity, ExtraCostar, find_extra_costars
from amane.aggregate.rescue import CostarReason, CostarStatus, judge_costar
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.enums import ActorGender, MetadataField
from tests.aggregate.test_engine import MockCrawler
from tests.aggregate.test_rescue import BUS, DB, DMM, NUMBER, _film, _full_dmm, _priority

AVB, SGW = "avbase", "sougouwiki_film"
A, B, C, D = "女優甲", "女優乙", "女優丙", "女優丁"


def _f(*names: str) -> list[FilmActor]:
    return [FilmActor(name=n, gender=ActorGender.FEMALE) for n in names]


def _dmm(*names: str) -> MediaMetadata:
    """DMM 什么都有 (不会因别的字段缺失触发第三段), 只有名单可变."""
    return _full_dmm().model_copy(update={"actors": _f(*names)})


async def _run(crawlers: dict, rescue: list[str] | None = None, **kw: object):
    return await aggregate(
        SearchQuery(NUMBER),
        crawlers,
        _priority([DMM, DB, BUS]),
        rescue_sites=rescue if rescue is not None else [AVB, SGW],
        **kw,  # type: ignore[arg-type]
    )


def _names(result) -> list[str]:
    return [a.name for a in result.metadata.actors]


def _costars(result) -> dict[str, tuple[str, str | None]]:
    return {e["name"]: (e["status"], e["reason"]) for e in result.costars}


class TestPureFunctions:
    def test_judge_needs_two_groups_and_a_sure_identity(self) -> None:
        one = ExtraCostar(FilmActor(name=C), {"javdb": C}, ("javdb",))
        two = ExtraCostar(FilmActor(name=C), {"javdb": C, "avbase": C}, ("javdb", "avbase"))
        amb = ExtraCostar(FilmActor(name=C), {"javdb": C, "avbase": C}, ("javdb", "avbase"), ambiguous=True)
        assert judge_costar(one) == (CostarStatus.PENDING, CostarReason.SINGLE_SOURCE)
        assert judge_costar(two) == (CostarStatus.ADOPTED, None)
        assert judge_costar(amb) == (CostarStatus.PENDING, CostarReason.IDENTITY_AMBIGUOUS)

    def test_dmm_and_r18dev_are_one_group_and_languages_of_a_site_are_one(self) -> None:
        sources = [("dmm", _f(A, C)), ("r18dev", _f(A, C)), ("javdb:ja", _f(A)), ("javdb:zh", _f(A, D))]
        found = {e.actor.name: e for e in find_extra_costars(_f(A), sources)}
        assert found[C].groups == ("dmm",) and found[C].sources == ("dmm", "r18dev")
        assert found[D].groups == ("javdb",)

    def test_local_nfo_is_not_a_source_and_unrelated_lists_are_ignored(self) -> None:
        sources = [("local_nfo", _f(A, C)), ("javdb", _f("別人甲", "別人乙", C))]
        assert find_extra_costars(_f(A), sources) == []  # javdb 与名单一个人都不共有: 误配

    def test_male_listed_by_any_source_is_never_an_extra(self) -> None:
        male = [FilmActor(name=C, gender=ActorGender.MALE)]
        sources = [("javdb", [*_f(A), *male]), ("avbase", [*_f(A), FilmActor(name=C)])]
        assert find_extra_costars(_f(A), sources) == []

    def test_same_person_other_spelling_or_alias_id_is_not_an_extra(self) -> None:
        identity = {"艶名": ActorEntity(ids=frozenset({7})), "本名": ActorEntity(ids=frozenset({7}))}
        sources = [("javdb", _f(A, "女優 乙", "艶名")), ("avbase", _f(A, "女優乙（別名）", "本名"))]
        assert find_extra_costars(_f(A, B, "本名"), sources, identity) == []

    def test_ignore_list_hides_revoked_names(self) -> None:
        sources = [("javdb", _f(A, C)), ("avbase", _f(A, C))]
        assert find_extra_costars(_f(A), sources, ignore=[C]) == []


class TestEngine:
    @pytest.mark.asyncio
    async def test_two_groups_add_the_missing_costar(self) -> None:
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B, C])),  # 性别未知的多出者: 前两段合并要第二个站点组, 没补上
            AVB: MockCrawler(_film(actors=_f(A, B, C))),
        }
        result = await _run(crawlers)
        assert _names(result) == [A, B, C]
        assert _costars(result) == {C: ("adopted", None)}
        assert set(result.actor_sources[C]) == {DB, AVB}
        assert result.rescue_fields[str(MetadataField.ACTORS)] == [AVB]
        assert result.rescue_accepted == [AVB]
        entry = result.costars[0]
        assert entry["groups"] == [DB, AVB] and entry["written"] == {DB: C, AVB: C}
        # 各来源的原始名单不动 (第一层).
        assert [a["name"] for a in result.raw[DB]["actors"]] == [A, B, C]

    @pytest.mark.asyncio
    async def test_a_single_group_goes_pending_and_the_list_is_untouched(self) -> None:
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B, C])),
            AVB: MockCrawler(_film(actors=_f(A, B))),
            SGW: MockCrawler(None),
        }
        result = await _run(crawlers)
        assert _names(result) == [A, B]
        assert _costars(result) == {C: ("pending", "single_source")}
        assert result.actor_sources == {}
        assert result.rescue_accepted == []

    @pytest.mark.asyncio
    async def test_a_second_rescue_source_confirms_what_one_rescue_source_and_the_front_line_list(self) -> None:
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B, C])),
            AVB: MockCrawler(_film(actors=_f(A, B, C))),
            SGW: MockCrawler(_film(actors=_f(A, B, C, D))),
        }
        result = await _run(crawlers)
        assert _names(result) == [A, B, C]
        assert _costars(result) == {C: ("adopted", None), D: ("pending", "single_source")}
        assert set(result.actor_sources[C]) == {DB, AVB, SGW}
        assert result.rescue_fields[str(MetadataField.ACTORS)] == [AVB, SGW]

    @pytest.mark.asyncio
    async def test_a_list_backed_by_one_group_is_checked_even_without_a_front_line_extra(self) -> None:
        # Q142 原案例: 名单只有 javlibrary 一个来源 (STSK-168 一类), 两个兜底来源都列了漏掉的人.
        crawlers = {
            DMM: MockCrawler(None),
            DB: MockCrawler(_film(actors=_f(A, B))),
            AVB: MockCrawler(_film(actors=_f(A, B, C))),
            SGW: MockCrawler(_film(actors=_f(A, B, C))),
        }
        result = await _run(crawlers)
        assert _names(result) == [A, B, C]
        assert _costars(result) == {C: ("adopted", None)}

    @pytest.mark.asyncio
    async def test_ambiguous_identity_goes_pending_even_with_two_groups(self) -> None:
        async def lookup(names):
            return {n: ActorEntity(ambiguous=True) for n in names if n == C}

        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B, C])),
            AVB: MockCrawler(_film(actors=_f(A, B, C))),
        }
        result = await _run(crawlers, load_actor_identity=lookup)
        assert _names(result) == [A, B]
        assert _costars(result) == {C: ("pending", "identity_ambiguous")}

    @pytest.mark.asyncio
    async def test_male_is_not_added_even_when_two_groups_list_him(self) -> None:
        male = FilmActor(name=C, gender=ActorGender.MALE)
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[*_f(A, B), male])),
            AVB: MockCrawler(_film(actors=[*_f(A, B), FilmActor(name=C)])),
        }
        result = await _run(crawlers)
        assert _names(result) == [A, B]
        assert result.costars == []
        assert AVB not in result.rescue_sources  # 没有缺口, 不请求

    @pytest.mark.asyncio
    async def test_alias_of_a_listed_person_is_not_added_twice(self) -> None:
        async def lookup(names):
            return {n: ActorEntity(ids=frozenset({7})) for n in names if n in {"艶名", "本名"}}

        crawlers = {
            DMM: MockCrawler(_dmm(A, "艶名")),
            DB: MockCrawler(_film(actors=[A, "本名"])),
            AVB: MockCrawler(_film(actors=_f(A, "本名"))),
        }
        result = await _run(crawlers, load_actor_identity=lookup)
        assert _names(result) == [A, "艶名"]
        assert result.costars == []

    @pytest.mark.asyncio
    async def test_local_nfo_does_not_count_as_an_independent_source(self) -> None:
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            "local_nfo": MockCrawler(_film(actors=[A, B, C])),
            AVB: MockCrawler(_film(actors=_f(A, B, C))),
        }
        result = await aggregate(SearchQuery(NUMBER), crawlers, _priority([DMM, "local_nfo"]), rescue_sites=[AVB, SGW])
        # 旧 NFO 列了 C 不算一个独立来源: 名单只有 dmm 一组撑着, 请 avbase 核实, avbase 一组列了 C -> 单源待审.
        assert _names(result) == [A, B]
        assert _costars(result) == {C: ("pending", "single_source")}

    @pytest.mark.asyncio
    async def test_dmm_and_r18dev_count_as_one_group(self) -> None:
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            "r18dev": MockCrawler(_film(actors=_f(A, B, C))),
            AVB: MockCrawler(_film(actors=_f(A, B))),
        }
        result = await aggregate(SearchQuery(NUMBER), crawlers, _priority([DMM, "r18dev"]), rescue_sites=[AVB])
        assert _names(result) == [A, B]
        assert _costars(result) == {C: ("pending", "single_source")}

    @pytest.mark.asyncio
    async def test_compilation_adds_every_confirmed_costar_and_holds_the_rest(self) -> None:
        many = [f"総集編女優{i}" for i in range(8)]
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B, *many, D])),
            AVB: MockCrawler(_film(actors=_f(A, B, *many))),
        }
        result = await _run(crawlers)
        assert _names(result) == [A, B, *many]
        assert _costars(result)[D] == ("pending", "single_source")
        assert all(_costars(result)[n] == ("adopted", None) for n in many)

    @pytest.mark.asyncio
    async def test_setting_off_leaves_the_list_alone(self) -> None:
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B, C])),
            AVB: MockCrawler(_film(actors=_f(A, B, C))),
        }
        result = await _run(crawlers, costar_supplement=False)
        assert _names(result) == [A, B]
        assert result.costars == [] and result.rescue_sources == []

    @pytest.mark.asyncio
    async def test_revoked_names_are_not_added_or_listed_again(self) -> None:
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B, C])),
            AVB: MockCrawler(_film(actors=_f(A, B, C))),
        }
        result = await _run(crawlers, suppressed_costars=[C])
        assert _names(result) == [A, B]
        assert result.costars == []

    @pytest.mark.asyncio
    async def test_a_costar_only_trigger_fills_actors_and_nothing_else(self) -> None:
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B, C])),
            AVB: MockCrawler(_film(actors=_f(A, B, C), series="兜底シリーズ", tags=["兜底"])),
        }
        result = await _run(crawlers)
        assert _names(result) == [A, B, C]
        assert result.metadata.series is None and not result.metadata.tags

    @pytest.mark.asyncio
    async def test_empty_list_still_uses_the_old_rescue_rule(self) -> None:
        crawlers = {
            DMM: MockCrawler(_dmm()),
            DB: MockCrawler(_film(actors=[])),
            AVB: MockCrawler(_film(actors=_f(A, B))),
        }
        result = await _run(crawlers)
        assert _names(result) == [A, B]
        assert result.costars == []
