"""名单不空时补漏掉的共演 (台账 Q142): 多个独立来源 (站点组) 列了、主名单没有的非男共演直接补, 单源 / 身份定不下的进待审."""

from __future__ import annotations

import pytest

from amane.aggregate import aggregate
from amane.aggregate.actor_identity import identity_key
from amane.aggregate.actor_merge import ActorEntity, ExtraCostar, find_extra_costars
from amane.aggregate.engine import asked_rescue_sites
from amane.aggregate.rescue import CostarIdentity, CostarReason, CostarStatus, judge_costar
from amane.aggregate.single_source import (
    contested_seats,
    off_era,
    official_names_by_source,
    other_evidence,
    single_source_doubt,
)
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
        # 两个以上独立站点组都列了: 名字照补, 同名多实体只是挂哪个实体待人指认
        assert judge_costar(amb) == (CostarStatus.ADOPTED, CostarReason.IDENTITY_AMBIGUOUS)
        amb_one = ExtraCostar(FilmActor(name=C), {"javdb": C}, ("javdb",), ambiguous=True)
        assert judge_costar(amb_one) == (CostarStatus.PENDING, CostarReason.IDENTITY_AMBIGUOUS)

    def test_empty_cast_adopts_an_unconfirmed_name_without_a_conflict(self) -> None:
        one = ExtraCostar(FilmActor(name="RICA"), {"javdb": "RICA"}, ("javdb",))
        adopted = (CostarStatus.ADOPTED, CostarReason.SINGLE_SOURCE_NO_CONFLICT)
        assert judge_costar(one, empty_cast=True) == adopted
        assert judge_costar(one) == (CostarStatus.PENDING, CostarReason.SINGLE_SOURCE)  # 名单不空时照旧
        assert judge_costar(one, CostarIdentity.PROFILED, empty_cast=True) == (
            CostarStatus.ADOPTED,
            CostarReason.PROFILE_BACKED,
        )
        assert judge_costar(one, CostarIdentity.SUSPECT, empty_cast=True) == (
            CostarStatus.PENDING,
            CostarReason.IDENTITY_SUSPECT,
        )
        held = (CostarStatus.PENDING, CostarReason.TS_SIGNAL)
        assert judge_costar(one, empty_cast=True, ts_signal=True) == held
        assert judge_costar(one, empty_cast=True, ts_film=True) == held
        mirror = ExtraCostar(FilmActor(name=C), {"javlibrary": C}, ("javlibrary",))
        assert judge_costar(mirror, empty_cast=True) == (CostarStatus.PENDING, CostarReason.REFERENCE_ONLY)

    def test_without_an_official_list_a_single_source_without_conflict_is_adopted(self) -> None:
        """清单 B-23 (用户 12-27): 没有官方名单时单一来源没有冲突就采用; 有官方名单时照旧要另有证据 (B-26)."""
        one = ExtraCostar(FilmActor(name="山川三奈"), {"avbase": "山川三奈"}, ("avbase",))
        adopted = (CostarStatus.ADOPTED, CostarReason.SINGLE_SOURCE_NO_CONFLICT)
        assert judge_costar(one, official_listed=False) == adopted
        assert judge_costar(one) == (CostarStatus.PENDING, CostarReason.SINGLE_SOURCE)
        renamed = (CostarStatus.PENDING, CostarReason.POSSIBLE_RENAME)
        assert judge_costar(one, official_listed=False, doubt=CostarReason.POSSIBLE_RENAME) == renamed
        assert (
            judge_costar(one, CostarIdentity.PROFILED, official_listed=False, doubt=CostarReason.POSSIBLE_RENAME)
            == renamed
        )
        # 身份核对确认 (作品表里有本片) 压过名字上的疑点
        assert judge_costar(
            one, CostarIdentity.CONFIRMED, official_listed=False, doubt=CostarReason.POSSIBLE_RENAME
        ) == (CostarStatus.ADOPTED, CostarReason.PROFILE_BACKED)
        short = ExtraCostar(FilmActor(name="RICA"), {"avbase": "RICA"}, ("avbase",))
        assert judge_costar(short, official_listed=False) == (CostarStatus.PENDING, CostarReason.SINGLE_SOURCE)

    def test_era_mismatch(self) -> None:
        """单一来源署名, 库里有她但年代对不上 (早一年以上 / 晚五年以上且中间没有作品) 进待审; 缺日期、查不到、同名多人不判."""
        entity = ActorEntity(ids=frozenset({1}), first_work="2015-06-01", last_work="2016-03-01")
        assert off_era(entity, "2014-05-01")
        assert not off_era(entity, "2014-07-01")
        assert off_era(entity, "2021-04-01")
        assert not off_era(entity, "2021-02-01")
        assert not off_era(entity, None)
        assert not off_era(ActorEntity(ids=frozenset({1})), "2000-01-01")
        assert not off_era(ActorEntity(ambiguous=True, first_work="2015-06-01"), "2000-01-01")
        one = ExtraCostar(FilmActor(name="山川三奈"), {"avbase": "山川三奈"}, ("avbase",))
        held = (CostarStatus.PENDING, CostarReason.ERA_MISMATCH)
        assert judge_costar(one, CostarIdentity.PROFILED, off_era=True) == held
        assert judge_costar(one, CostarIdentity.CONFIRMED, off_era=True)[0] is CostarStatus.ADOPTED

    def test_title_or_wiki_counts_as_other_evidence(self) -> None:
        """清单 B-26: 官方名单没列她时, 片名写了她的名字、或素人百科列了她且官方名单只是其中一部分 (R-02), 算别的证据."""

        def same(a: str, b: str) -> bool:
            return a == b

        official = {"dmm": ["石倉えいみ"]}
        wiki = [("dmm", ["石倉えいみ"]), ("sougouwiki_film", ["石倉えいみ", "愛原エレナ"])]
        listed = ["石倉えいみ"]
        assert other_evidence(["愛原エレナ"], listed, wiki, official, [], same) is CostarReason.WIKI_LISTED
        partial = {"dmm": ["石倉えいみ", "山川三奈"]}
        assert other_evidence(["愛原エレナ"], listed, wiki, partial, [], same) is None
        titles = ["共演 愛原エレナ スペシャル"]
        assert other_evidence(["愛原エレナ"], listed, [], official, titles, same) is CostarReason.TITLE_NAMED
        assert other_evidence(["エレナ"], ["愛原エレナ"], [], official, titles, same) is None
        assert other_evidence(["さくら"], listed, [], official, ["新人 さくら デビュー"], same) is None  # 只有名
        one = ExtraCostar(FilmActor(name="愛原エレナ"), {"sougouwiki_film": "愛原エレナ"}, ("sougouwiki",))
        # 库里认不出、只有名字: 不足以确认是真人女演员
        held = (CostarStatus.PENDING, CostarReason.SINGLE_SOURCE)
        assert judge_costar(one, backing=CostarReason.WIKI_LISTED) == held
        # 身份核对过, 或署名带来源的人物编号
        known = (CostarStatus.ADOPTED, CostarReason.PROFILE_BACKED)
        assert judge_costar(one, CostarIdentity.PROFILED, backing=CostarReason.WIKI_LISTED) == known
        linked = ExtraCostar(
            FilmActor(name="愛原エレナ", source_person_id="1"), {"sougouwiki_film": "愛原エレナ"}, ("sougouwiki",)
        )
        adopted = (CostarStatus.ADOPTED, CostarReason.WIKI_LISTED)
        assert judge_costar(linked, backing=CostarReason.WIKI_LISTED) == adopted
        titled = (CostarStatus.ADOPTED, CostarReason.TITLE_NAMED)
        assert judge_costar(one, backing=CostarReason.TITLE_NAMED) == titled
        renamed = (CostarStatus.PENDING, CostarReason.POSSIBLE_RENAME)
        assert judge_costar(one, backing=CostarReason.WIKI_LISTED, doubt=CostarReason.POSSIBLE_RENAME) == renamed

    def test_single_source_doubts(self) -> None:
        def same(a: str, b: str) -> bool:
            return a == b

        listed = ["佐藤まゆみ"]
        assert single_source_doubt("鈴木まゆみ", listed, [["佐藤まゆみ"], ["鈴木まゆみ"]], {}, same) is (
            CostarReason.POSSIBLE_RENAME
        )
        # 有一份来源把两个人并列写出: 是两个人
        assert single_source_doubt("鈴木まゆみ", listed, [["佐藤まゆみ", "鈴木まゆみ"]], {}, same) is None
        assert single_source_doubt("山川三奈", listed, [["佐藤まゆみ"], ["山川三奈"]], {}, same) is None
        noted = "栄川乃亜　エキストラ：真島かおる"
        assert single_source_doubt(noted, [], [[noted]], {}, same) is CostarReason.SINGLE_SOURCE

    def test_given_only_official_credits_are_not_an_official_list(self) -> None:
        sites = frozenset({"dmm"})
        assert official_names_by_source([("dmm:jp", ["りか"]), ("avbase", ["山川三奈"])], sites) == {}
        assert official_names_by_source([("dmm:jp", ["山川三奈"])], sites) == {"dmm:jp": ["山川三奈"]}

    def test_single_source_is_adopted_when_the_actor_library_has_a_real_profile(self) -> None:
        """用户 12-19: 共演只有一个站列出, 演员库里不是占位、别的来源没把她写成另一个人 -> 补进名单并记依据; 占位 / 有冲突才进待审; 官方没列不算反证."""
        one = ExtraCostar(FilmActor(name=C), {"javdb": C}, ("javdb",))
        assert judge_costar(one, CostarIdentity.PROFILED) == (CostarStatus.ADOPTED, CostarReason.PROFILE_BACKED)
        assert judge_costar(one, CostarIdentity.UNKNOWN) == (CostarStatus.PENDING, CostarReason.SINGLE_SOURCE)
        assert judge_costar(one, CostarIdentity.SUSPECT) == (CostarStatus.PENDING, CostarReason.IDENTITY_SUSPECT)
        amb = ExtraCostar(FilmActor(name=C), {"javdb": C}, ("javdb",), ambiguous=True)
        assert judge_costar(amb, CostarIdentity.PROFILED) == (CostarStatus.PENDING, CostarReason.IDENTITY_AMBIGUOUS)

    def test_javlibrary_alone_is_reference_only_and_ts_signal_blocks_auto_adoption(self) -> None:
        """用户 12-18: JavLibrary 演员栏只作参考、可能有 TS. 只有它一个站点组 -> 待审; 别的站也列出才补; 带 TS 信号一律不自动补 (采纳过的除外)."""
        jl = ExtraCostar(FilmActor(name=C), {"javlibrary": C}, ("javlibrary",))
        assert judge_costar(jl, CostarIdentity.PROFILED) == (CostarStatus.PENDING, CostarReason.REFERENCE_ONLY)
        both = ExtraCostar(FilmActor(name=C), {"javlibrary": C, "javdb": C}, ("javlibrary", "javdb"))
        assert judge_costar(both, CostarIdentity.PROFILED) == (CostarStatus.ADOPTED, None)
        other = ExtraCostar(FilmActor(name=C), {"javdb": C}, ("javdb",))
        assert judge_costar(other, CostarIdentity.PROFILED, ts_signal=True) == (
            CostarStatus.PENDING,
            CostarReason.TS_SIGNAL,
        )
        assert judge_costar(both, CostarIdentity.PROFILED, ts_signal=True) == (
            CostarStatus.PENDING,
            CostarReason.TS_SIGNAL,
        )
        assert judge_costar(other, CostarIdentity.PROFILED, approved=True, ts_signal=True) == (
            CostarStatus.ADOPTED,
            CostarReason.APPROVED,
        )

    def test_trans_film_only_blocks_single_source_adoption(self) -> None:
        """片级「变性题材片」只挡单一来源补入; 两站补入、身份核对确认的只看个人级信号."""
        one = ExtraCostar(FilmActor(name=C), {"javdb": C}, ("javdb",))
        two = ExtraCostar(FilmActor(name=C), {"javlibrary": C, "javdb": C}, ("javlibrary", "javdb"))
        assert judge_costar(one, CostarIdentity.PROFILED, ts_film=True) == (
            CostarStatus.PENDING,
            CostarReason.TS_SIGNAL,
        )
        assert judge_costar(two, CostarIdentity.PROFILED, ts_film=True) == (CostarStatus.ADOPTED, None)
        assert judge_costar(one, CostarIdentity.CONFIRMED, ts_film=True, confirmed_by={"minnano"}) == (
            CostarStatus.ADOPTED,
            CostarReason.IDENTITY_CONFIRMED,
        )

    def test_confirmed_only_by_the_same_site_group_is_a_single_source_adoption(self) -> None:
        """身份核对确认, 但证实本片的是同一站点组的演员页 (sougouwiki 作品表列了她、sougouwiki 演员页也有本片): 不多算一个独立来源,
        按单一来源补入判 (比 profiled 强: 短名照补); 参考站单列、变性题材片、TS 信号的限制照旧."""
        one = ExtraCostar(FilmActor(name="ゆい"), {"sougouwiki_film": "ゆい"}, ("sougouwiki_film",))
        same_group = {"sougouwiki_film"}
        assert judge_costar(one, CostarIdentity.CONFIRMED, confirmed_by=same_group) == (
            CostarStatus.ADOPTED,
            CostarReason.PROFILE_BACKED,
        )
        assert judge_costar(one, CostarIdentity.CONFIRMED, confirmed_by=same_group, ts_film=True) == (
            CostarStatus.PENDING,
            CostarReason.TS_SIGNAL,
        )
        assert judge_costar(one, CostarIdentity.CONFIRMED, confirmed_by=same_group, ts_signal=True) == (
            CostarStatus.PENDING,
            CostarReason.TS_SIGNAL,
        )
        jl = ExtraCostar(FilmActor(name="ゆい"), {"javlibrary": "ゆい"}, ("javlibrary",))
        assert judge_costar(jl, CostarIdentity.CONFIRMED, confirmed_by={"javlibrary"}) == (
            CostarStatus.PENDING,
            CostarReason.REFERENCE_ONLY,
        )
        amb = ExtraCostar(FilmActor(name="ゆい"), {"sougouwiki_film": "ゆい"}, ("sougouwiki_film",), ambiguous=True)
        assert judge_costar(amb, CostarIdentity.CONFIRMED, confirmed_by=same_group) == (
            CostarStatus.PENDING,
            CostarReason.IDENTITY_AMBIGUOUS,
        )

    def test_established_actor_is_exempt_from_the_short_name_rule(self) -> None:
        """演员库实体有资料且库里出演 >=5 部 (established): 短名单站列出也补; 参考站 (JavLibrary) 单列的限制仍在."""
        one = ExtraCostar(FilmActor(name="ゆい"), {"javdb": "ゆい"}, ("javdb",))
        assert judge_costar(one, CostarIdentity.ESTABLISHED) == (CostarStatus.ADOPTED, CostarReason.PROFILE_BACKED)
        jl = ExtraCostar(FilmActor(name="ゆい"), {"javlibrary": "ゆい"}, ("javlibrary",))
        assert judge_costar(jl, CostarIdentity.ESTABLISHED) == (CostarStatus.PENDING, CostarReason.REFERENCE_ONLY)

    def test_short_names_listed_by_one_site_go_to_review(self) -> None:
        """素人常用短名 (只有假名且不超过 3 字 / 汉字单名 / 拉丁单词) 命中一个职业演员实体也不直接补; 带空格的完整姓名照补."""
        for short in ("ゆい", "あやか", "サキ", "葵", "美咲", "Yui"):
            one = ExtraCostar(FilmActor(name=short), {"javdb": short}, ("javdb",))
            assert judge_costar(one, CostarIdentity.PROFILED) == (CostarStatus.PENDING, CostarReason.SHORT_NAME), short
        for full in ("ゆいかおり", "三上悠亜", "Mikami Yua", "三上 悠亜", "女優丙"):
            one = ExtraCostar(FilmActor(name=full), {"javdb": full}, ("javdb",))
            assert judge_costar(one, CostarIdentity.PROFILED) == (CostarStatus.ADOPTED, CostarReason.PROFILE_BACKED), (
                full
            )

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
    async def test_adopted_rescue_site_records_external_id_with_source_url(self) -> None:
        avb = _film(actors=_f(A, B, C)).model_copy(
            update={"source_url": "https://avbase.example/x", "external_id": "x1"}
        )
        crawlers = {DMM: MockCrawler(_dmm(A, B)), DB: MockCrawler(_film(actors=[A, B, C])), AVB: MockCrawler(avb)}
        result = await _run(crawlers)
        assert result.rescue_accepted == [AVB]
        assert result.metadata.source_urls[AVB] == "https://avbase.example/x"
        assert result.metadata.external_ids[AVB] == "x1"

    @pytest.mark.asyncio
    async def test_simplified_javlibrary_name_is_replaced_by_the_rescue_sources_current_name(self) -> None:
        """AP-718: 前面只有 javlibrary 给名单 (简体旧名「饭冈加奈子」), 兜底来源都写现名「森沢かな」: 简体旧名不留, 现名补进来."""
        lib = "javlibrary"
        crawlers = {
            DMM: MockCrawler(None),
            lib: MockCrawler(_film(actors=_f("饭冈加奈子", A, B), plot="あらすじ")),
            AVB: MockCrawler(_film(actors=_f("森沢かな", A, B))),
            SGW: MockCrawler(_film(actors=_f("森沢かな", A, B))),
        }
        result = await aggregate(SearchQuery(NUMBER), crawlers, _priority([DMM, lib]), rescue_sites=[AVB, SGW])
        assert "饭冈加奈子" not in _names(result)
        assert set(_names(result)) == {"森沢かな", A, B}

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
        assert _names(result) == [A, B, C]  # D 库里认不出, 只有素人百科写了名字: 待审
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
    async def test_ambiguous_identity_with_two_groups_is_still_added_and_flagged(self) -> None:
        """两个独立站点组都列了的名字名单里要有 (AP-299 / CLUB-326 的「なごみ」); 同名多实体只是挂哪个实体待指认: 名字照补, 另记一条
        identity_ambiguous 的待审 (pending) 交人指认. 演员库给的形状与真实查询一致: 同名多实体时 ids 为空, 候选在 candidates."""

        async def lookup(names):
            return {n: ActorEntity(ambiguous=True, candidates=frozenset({1, 2})) for n in names if n == C}

        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B, C])),
            AVB: MockCrawler(_film(actors=_f(A, B, C))),
        }
        result = await _run(crawlers, load_actor_identity=lookup)
        assert _names(result) == [A, B, C]
        assert _costars(result) == {C: ("pending", "identity_ambiguous")}

    @pytest.mark.asyncio
    async def test_ambiguous_identity_with_one_group_stays_pending(self) -> None:
        async def lookup(names):
            return {n: ActorEntity(ambiguous=True) for n in names if n == C}

        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=_f(A, B, C))),
            AVB: MockCrawler(_film(actors=_f(A, B))),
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
        result = await aggregate(
            SearchQuery(NUMBER),
            crawlers,
            _priority([DMM, "local_nfo"]),
            rescue_sites=[AVB, SGW],
            costar_narrow=False,  # 这里验的是计票口径, 不是触发 (官方名单齐全时收窄后不触发, 见 test_costar_gate)
        )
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
        # 不请求兜底站、不补进名单; 前两段只有 javdb 一个站点组列了的丙仍记待审 (Q178: 不无声消失)
        assert _costars(result) == {C: ("pending", "single_source")} and result.rescue_sources == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rescue", [None, []])
    async def test_setting_off_still_records_a_single_source_costar_without_asking_rescue_sources(
        self, rescue: list[str] | None
    ) -> None:
        """M2 (Q178): 设置关闭只是不请求兜底站、不补进名单, 单站多出来的女优仍记待审, 不无声消失."""
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=_f(A, B, C))),  # 性别已知的女优, 只有 javdb 一个站点组列了
            AVB: MockCrawler(_film(actors=_f(A, B, C))),
            SGW: MockCrawler(_film(actors=_f(A, B, C, D))),
        }
        result = await _run(crawlers, rescue, costar_supplement=False)
        assert _names(result) == [A, B]
        assert _costars(result) == {C: ("pending", "single_source")}
        assert result.rescue_sources == [] and result.actor_sources == {}
        assert crawlers[AVB].fetch_calls == [] and crawlers[SGW].fetch_calls == []  # 没请求兜底站

    @pytest.mark.asyncio
    async def test_record_off_when_actors_are_locked_records_nothing(self) -> None:
        """演员字段被用户锁着 (``costar_record=False``) 时设置关闭也不记."""
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=_f(A, B, C))),
        }
        result = await _run(crawlers, [], costar_supplement=False, costar_record=False)
        assert _names(result) == [A, B] and result.costars == []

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
    async def test_a_costar_only_trigger_fills_actors_and_series_only(self) -> None:
        """只因共演缺口请求兜底站时只补演员; 系列例外 (系列不再取旧 NFO, 网上只有兜底站有时不能空着), 其余字段不补."""
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B, C])),
            AVB: MockCrawler(_film(actors=_f(A, B, C), series="兜底シリーズ", tags=["兜底"])),
        }
        result = await _run(crawlers)
        assert _names(result) == [A, B, C]
        assert result.metadata.series == "兜底シリーズ" and not result.metadata.tags

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("front", "cache", "expected"),
        [
            pytest.param(
                {DB: None}, None, {D: ("pending", "possible_rename")}, id="只有官方名单: 请兜底站, 配成改名的转待审"
            ),
            pytest.param(
                {DB: _film(actors=_f(A, B))},
                {AVB: _film(actors=_f(A, D)).model_dump()},
                {D: ("pending", "possible_rename")},
                id="官方名单齐全: 兜底站库里快照列了她, 也核一次转待审",
            ),
            pytest.param({DB: _film(actors=_f(A, B))}, None, {}, id="官方名单齐全且库里没快照: 不请求, 不记"),
        ],
    )
    async def test_rename_paired_costar_from_a_fallback_site_goes_to_review(
        self, front: dict, cache: dict | None, expected: dict
    ) -> None:
        """HJMO-333 这类: 兜底站列的人与名单上没对上的人人数相等, 原来被当成改名, 不补也不留记录 (演员挂不上作品)."""
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            **{site: MockCrawler(data) for site, data in front.items()},
            AVB: MockCrawler(_film(actors=_f(A, D))),
        }
        kw: dict[str, object] = {"cache": cache} if cache else {}
        result = await _run(crawlers, [AVB], **kw)
        assert _names(result) == [A, B]
        assert _costars(result) == expected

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


def _fa(*names: str) -> list[FilmActor]:
    return [FilmActor(name=n) for n in names]


class TestSamePersonAndRenames:
    """Opus 复核 C1 / C2 / H1: 新旧艺名一一配对、括号别名、两个实体、繁简都不是「多出来的人」."""

    def test_renamed_pair_is_not_an_extra(self) -> None:
        # dmm 写 木下ひまり, javlibrary 与 javbus 都写 花沢ひまり: 一对一改名, 不投票.
        sources = [("javlibrary", _fa("花沢ひまり")), ("javbus", _fa("花沢ひまり"))]
        assert find_extra_costars(_fa("木下ひまり", "共演甲"), [(k, [*a, *_fa("共演甲")]) for k, a in sources]) == []

    @pytest.mark.parametrize(
        ("current", "sources", "expected"),
        [
            pytest.param(
                _fa("木下ひまり", "共演甲"),
                [("javlibrary", _fa("花沢ひまり", "共演甲")), ("avbase", _fa("花沢ひまり", "共演甲"))],
                [("花沢ひまり", ("javlibrary", "avbase"), ("木下ひまり",))],
                id="各组都一一配成改名: 列出并记可能是谁",
            ),
            pytest.param(
                _fa("木下ひまり", "共演甲"),
                [("javbus", _fa("花沢ひまり", "共演甲")), ("avbase", _fa("木下ひまり", "花沢ひまり", "共演甲"))],
                [("花沢ひまり", ("javbus", "avbase"), ())],
                id="有来源同时列了两人: 不可能是改名, 两组都照常上榜",
            ),
            pytest.param(
                _fa("木下ひまり", "共演甲"),
                [("javbus", _fa("花沢ひまり", "共演甲")), ("avbase", _fa("花沢ひまり", "木下ゆう", "共演甲"))],
                [("花沢ひまり", ("avbase",), ()), ("木下ゆう", ("avbase",), ("木下ひまり",))],
                id="一组配成改名、另一组上榜: 按上榜算, 那组里佐证少的才是改名",
            ),
            pytest.param(_fa(A, B), [("javbus", _fa(A, B))], [], id="没有多出的人"),
        ],
    )
    def test_include_renamed_lists_the_paired_names(
        self, current: list[FilmActor], sources: list[tuple[str, list[FilmActor]]], expected: list[tuple]
    ) -> None:
        found = find_extra_costars(current, sources, include_renamed=True)
        assert [(e.actor.name, e.groups, e.renamed_from) for e in found] == expected
        # 默认不列改名配对 (只为找缺口时不多请求站点)
        assert [e.actor.name for e in find_extra_costars(current, sources)] == [
            name for name, _, lost in expected if not lost
        ]

    def test_include_renamed_respects_ignore(self) -> None:
        sources = [("avbase", _fa("花沢ひまり")), ("javbus", _fa("花沢ひまり"))]
        assert find_extra_costars(_fa("木下ひまり"), sources, ignore=["花沢ひまり"], include_renamed=True) == []

    def test_bracket_alias_in_any_source_links_the_names(self) -> None:
        # local_nfo 写 Nia, dmm 写 Nia（伊東める）, javlibrary / javbus 写 伊東める.
        sources = [("dmm", _fa("Nia（伊東める）")), ("javlibrary", _fa("伊東める")), ("javbus", _fa("伊東める"))]
        assert find_extra_costars(_fa("Nia"), sources) == []

    def test_two_entities_linked_by_display_and_alias_are_one_person(self) -> None:
        identity = {"Nia": ActorEntity(ids=frozenset({1, 2})), "伊東める": ActorEntity(ids=frozenset({2}))}
        sources = [("javlibrary", _fa("伊東める")), ("javbus", _fa("伊東める"))]
        assert find_extra_costars(_fa("Nia"), sources, identity) == []

    def test_traditional_and_simplified_forms_are_one_person(self) -> None:
        sources = [("javlibrary", _fa("波多野結衣")), ("javbus", _fa("竹內真琴"))]
        assert find_extra_costars(_fa("波多野结衣", "竹内真琴"), sources) == []

    def test_ignore_uses_the_same_person_comparison(self) -> None:
        identity = {"Nia": ActorEntity(ids=frozenset({1, 2})), "伊東める": ActorEntity(ids=frozenset({2}))}
        sources = [("javlibrary", _fa(A, "伊東める")), ("javbus", _fa(A, "伊東める"))]
        assert find_extra_costars(_fa(A), sources, identity, ignore=["Nia"]) == []
        assert len(find_extra_costars(_fa(A), sources, identity)) == 1

    def test_eligibility_only_looks_at_the_primary_list(self) -> None:
        # 第二个来源与名单零交集 (误配): 即使它与第一个来源共享被补的人, 也不计票.
        sources = [("javlibrary", _fa(A, C)), ("javbus", _fa("別人甲", C))]
        found = find_extra_costars(_fa(A), sources)
        assert [(e.actor.name, e.groups) for e in found] == [(C, ("javlibrary",))]

    @pytest.mark.asyncio
    async def test_engine_does_not_list_a_rename_as_a_costar(self) -> None:
        crawlers = {
            DMM: MockCrawler(_dmm("木下ひまり", B)),
            DB: MockCrawler(_film(actors=["花沢ひまり", B])),
            BUS: MockCrawler(_film(actors=["花沢ひまり", B])),
            AVB: MockCrawler(_film(actors=_f("木下ひまり", B))),
        }
        result = await aggregate(SearchQuery(NUMBER), crawlers, _priority([DMM, DB, BUS]), rescue_sites=[AVB])
        assert _names(result) == ["木下ひまり", B]
        assert result.costars == []


class TestGatingAndSettings:
    @pytest.mark.asyncio
    async def test_actors_blacklist_removes_a_site_from_the_vote(self) -> None:
        from collections import defaultdict

        priority = defaultdict(lambda: [DMM, DB, BUS])
        priority[MetadataField.ACTORS] = [DMM, BUS]  # javdb 被 field_blacklist[actors] 排除
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B, C])),
            BUS: MockCrawler(_film(actors=[A, B])),
            AVB: MockCrawler(_film(actors=_f(A, B, C))),
        }
        result = await aggregate(SearchQuery(NUMBER), crawlers, priority, rescue_sites=[AVB])
        assert _names(result) == [A, B]
        assert result.costars == []  # javdb 不投票: 只有 avbase 一个来源时没有缺口, 也不触发

    @pytest.mark.asyncio
    async def test_front_line_alone_never_adds_and_needs_the_third_phase(self) -> None:
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B, C])),
            BUS: MockCrawler(_film(actors=[A, B, C])),
        }
        result = await aggregate(SearchQuery(NUMBER), crawlers, _priority([DMM, DB, BUS]), rescue_sites=[])
        assert result.costars == [] and result.rescue_sources == []

    @pytest.mark.asyncio
    async def test_a_single_site_extra_is_never_dropped_silently_when_no_rescue_source_runs(self) -> None:
        """Q178 H1 之后单站多出的人不再并进名单: 没有兜底来源可请求 (或都没结果) 时也要记成待审, 不能无声无息消失."""
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=_f(A, B))),
            BUS: MockCrawler(_film(actors=_f(C, A, B))),
        }
        for rescue in ([], [AVB]):  # 没有兜底来源 / 兜底来源在路由里却没有这个crawler
            result = await aggregate(SearchQuery(NUMBER), crawlers, _priority([DMM, DB, BUS]), rescue_sites=rescue)
            assert _names(result) == [A, B]
            assert _costars(result) == {C: ("pending", "mirror_unchecked")}
            assert result.costars[0]["groups"] == [BUS]  # 只有 javbus 多写、没有百科可对照

    @pytest.mark.asyncio
    async def test_archive_sites_are_skipped_when_only_the_costar_gap_triggers(self) -> None:
        wb = MockCrawler(_film(actors=_f(A, B, C)))
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B, C])),
            "wayback_dmm": wb,
            AVB: MockCrawler(_film(actors=_f(A, B, C))),
        }
        result = await _run(crawlers, ["wayback_dmm", AVB])
        assert wb.fetch_calls == []
        report = {r["site"]: (r["status"], r["reason"]) for r in result.rescue_report}
        assert report["wayback_dmm"] == ("skipped", "costar_archive")
        assert _names(result) == [A, B, C]

    @pytest.mark.asyncio
    async def test_suspect_identity_goes_pending_and_confirmed_adds(self) -> None:
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B, C])),
            AVB: MockCrawler(_film(actors=_f(A, B, C))),
        }

        async def suspect(ids_by_name):
            return {n: ("suspect", frozenset()) for n in ids_by_name}

        async def confirmed(ids_by_name):
            return {n: ("confirmed", frozenset({"minnano"})) for n in ids_by_name}

        pending = await _run(crawlers, check_costar_identity=suspect)
        assert _names(pending) == [A, B]
        assert _costars(pending) == {C: ("pending", "identity_suspect")}
        added = await _run(crawlers, check_costar_identity=confirmed)
        assert _names(added) == [A, B, C]

    @pytest.mark.asyncio
    async def test_sougouwiki_cast_is_cleaned_when_the_stored_snapshot_is_read(self) -> None:
        """快照里存的是旧解析结果 (连写 / ほか計N名 / 役名括号): 聚合读到时也清洗, 共演候选直接是干净名字 (缓存重算不用再联网)."""
        stale = [FilmActor(name=n, gender=ActorGender.FEMALE) for n in (A, B, f"{C}・{D}", f"{A}ほか計5名", "(3人目)")]
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(None),
            SGW: MockCrawler(_film(actors=stale)),
        }
        result = await _run(crawlers, [SGW], costar_narrow=False)
        assert _names(result) == [A, B]  # 库里认不出的人只有素人百科写了名字: 清洗后的名字进待审
        assert _costars(result) == {C: ("pending", "single_source"), D: ("pending", "single_source")}
        # 第一层 raw 保留来源原样 (清洗只作用在聚合用的那份), 清洗记第二层
        assert [a["name"] for a in result.raw[SGW]["actors"]] == [a.name for a in stale]
        assert f"cast_cleaned:{SGW}" in result.field_notes["actors"]

    @pytest.mark.asyncio
    async def test_male_elsewhere_is_dropped_but_protected_goes_pending(self) -> None:
        """别的影片里有男优证据: 直接不收; 但演员库实体带变性者标记 / 变性题材片转待审 (male_protected), 不删."""
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B, C])),
            AVB: MockCrawler(_film(actors=_f(A, B, C))),
        }

        async def male(ids_by_name):
            return {n: ("male", frozenset()) for n in ids_by_name}

        dropped = await _run(crawlers, check_costar_identity=male)
        assert _names(dropped) == [A, B] and _costars(dropped) == {}

        flagged = {C: ActorEntity(ids=frozenset({9}), protected=True)}

        async def load(names):
            return {n: e for n, e in flagged.items() if n in names}

        protected = await _run(crawlers, check_costar_identity=male, load_actor_identity=load)
        assert _names(protected) == [A, B]
        assert _costars(protected) == {C: ("pending", str(CostarReason.MALE_PROTECTED))}

        tagged = _film(actors=[A, B, C]).model_copy(update={"tags": ["ニューハーフ"]})
        trans = await _run(
            {DMM: MockCrawler(_dmm(A, B)), DB: MockCrawler(tagged), AVB: MockCrawler(_film(actors=_f(A, B, C)))},
            check_costar_identity=male,
        )
        assert _costars(trans) == {C: ("pending", str(CostarReason.MALE_PROTECTED))}

    @pytest.mark.asyncio
    async def test_user_approved_name_is_added_with_a_single_source(self) -> None:
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B, C])),
            AVB: MockCrawler(_film(actors=_f(A, B))),
        }
        result = await _run(crawlers, approved_costars=[C])
        assert _names(result) == [A, B, C]
        assert _costars(result) == {C: ("adopted", "approved")}


class TestApprovedAndConfirmed:
    @pytest.mark.asyncio
    async def test_approved_costar_returns_after_rescrape_without_a_gap(self) -> None:
        # 首刮时 C 只在 avbase 一个来源 (待审); 采纳后重刮, 前两段三个站都回来、名单没有缺口, C 仍要进名单.
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B])),
            BUS: MockCrawler(_film(actors=[A, B])),
            AVB: MockCrawler(_film(actors=_f(A, B, C))),
        }
        first = await aggregate(SearchQuery(NUMBER), crawlers, _priority([DMM, DB, BUS]), rescue_sites=[AVB])
        assert _names(first) == [A, B] and first.costars == []  # 没有缺口, 第三段没有被叫起来
        again = await _run(crawlers, approved_costars=[C])
        assert _names(again) == [A, B, C]
        assert _costars(again) == {C: ("adopted", "approved")}

    @pytest.mark.asyncio
    async def test_approved_costar_with_no_source_is_recorded_as_source_gone(self) -> None:
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B])),
            BUS: MockCrawler(_film(actors=[A, B])),
            AVB: MockCrawler(_film(actors=_f(A, B))),
        }
        result = await _run(crawlers, approved_costars=[C])
        assert _names(result) == [A, B]
        assert _costars(result) == {C: ("source_gone", "approved")}

    @pytest.mark.asyncio
    async def test_archive_site_is_asked_when_an_approved_name_is_missing(self) -> None:
        wb = MockCrawler(_film(actors=_f(A, B, C)))
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B])),
            BUS: MockCrawler(_film(actors=[A, B])),
            "wayback_dmm": wb,
        }
        result = await _run(crawlers, ["wayback_dmm"], approved_costars=[C])
        assert wb.fetch_calls != []
        assert _names(result) == [A, B, C]

    @pytest.mark.asyncio
    async def test_confirmed_by_another_site_counts_as_a_second_source(self) -> None:
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B, C])),
            AVB: MockCrawler(_film(actors=_f(A, B))),
        }

        async def by(site):
            async def check(ids_by_name):
                return {n: ("confirmed", frozenset({site})) for n in ids_by_name}

            return check

        other = await _run(crawlers, check_costar_identity=await by("minnano"))
        assert _names(other) == [A, B, C]
        assert _costars(other) == {C: ("adopted", "identity_confirmed")}
        # 与已列他的 javdb 是同一组, 不多算独立来源; (fork) 但确认比 profiled 强, 按单一来源补入 (用户 12-18 #9)
        same_site = await _run(crawlers, check_costar_identity=await by("javdb"))
        assert _names(same_site) == [A, B, C]
        assert _costars(same_site) == {C: ("adopted", "profile_backed")}


class TestRescueFilledList:
    """(fork) 名单整份由兜底来源按多数补上 (DVDMS-795 的形状: 主来源都没有名单, avbase 列了三人、avwiki 只列两人):
    只有一份名单列了的人不能无声消失, 照前两段名单的口径判 (待审或按演员页作品表补入)."""

    @staticmethod
    def _crawlers() -> dict:
        return {
            DMM: MockCrawler(None),
            DB: MockCrawler(_film(actors=[])),
            AVB: MockCrawler(_film(actors=_f(A, C, B))),
            SGW: MockCrawler(_film(actors=_f(A, B))),
        }

    @staticmethod
    def _identity(verdict: str, site: str):
        async def check(ids_by_name):
            return {n: (verdict, frozenset({site}) if verdict == "confirmed" else frozenset()) for n in ids_by_name}

        return check

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("verdict", "site", "names", "costars"),
        [
            pytest.param(
                "confirmed",
                "minnano",
                [A, B, C],
                {C: ("adopted", "identity_confirmed")},
                id="别的站的演员页列着本片: 补入",
            ),
            pytest.param(
                "confirmed",
                "avbase",
                [A, B, C],
                {C: ("adopted", "profile_backed")},
                id="同一站的演员页不独立, 按单一来源补入",
            ),
            pytest.param(
                "unknown",
                "",
                [A, B, C],
                {C: ("adopted", "single_source_no_conflict")},
                id="没有官方名单、没有冲突: 写入",
            ),
        ],
    )
    async def test_names_only_one_rescue_list_gives_are_judged(
        self, verdict: str, site: str, names: list[str], costars: dict[str, tuple[str, str | None]]
    ) -> None:
        result = await _run(self._crawlers(), check_costar_identity=self._identity(verdict, site))
        assert _names(result) == names
        assert _costars(result) == costars
        assert result.rescue_fields["actors"][:2] == [AVB, SGW]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("verdict", "names", "status"),
        [
            pytest.param("profiled", [A, C, B], ("adopted", "profile_backed"), id="能确认存在: 整份写入并记依据"),
            pytest.param("unknown", [A, C, B], ("adopted", "single_source_no_conflict"), id="没确认但没冲突: 写入"),
            pytest.param("suspect", [], ("pending", "identity_suspect"), id="有反证: 待审"),
        ],
    )
    async def test_a_single_rescue_list_is_adopted_unless_something_contradicts(
        self, verdict: str, names: list[str], status: tuple[str, str]
    ) -> None:
        """清单 R-01: 名单为空时单个兜底站的名单, 没有冲突就写入并记依据."""
        crawlers = {**self._crawlers(), SGW: MockCrawler(None)}
        result = await _run(crawlers, check_costar_identity=self._identity(verdict, ""))
        assert _names(result) == names
        assert _costars(result) == dict.fromkeys([A, B, C], status)


class TestNotesAreNotAliases:
    def test_placeholder_names_do_not_link(self) -> None:
        sources = [("javlibrary", _fa("ゆい（仮名）")), ("javbus", _fa("ゆい（仮名）"))]
        found = find_extra_costars(_fa("ひな（仮名）"), [(k, [*a, *_fa("ひな（仮名）")]) for k, a in sources])
        assert [e.actor.name for e in found] == ["ゆい（仮名）"]

    def test_ages_do_not_link(self) -> None:
        from amane.aggregate.actor_merge import _LinkedMatcher

        matcher = _LinkedMatcher({}, [["あや（20）"], ["みゆ（20）"], ["みゆ"]])
        assert not matcher.same("あや（20）", "みゆ（20）")
        assert matcher.same("みゆ（20）", "みゆ")  # 本名どうしは今まで通り同一人

    def test_two_people_in_one_list_are_never_linked(self) -> None:
        # 甲（共通別名）と丙（共通別名）は同じ名単の二人: 別名が共通でも同一人にはならない.
        from amane.aggregate.actor_merge import _LinkedMatcher

        matcher = _LinkedMatcher({}, [["甲花子（さくらさん）", "丙花子（さくらさん）"], ["さくらさん"]])
        assert not matcher.same("甲花子（さくらさん）", "丙花子（さくらさん）")
        assert not matcher.same("甲花子", "丙花子")
        assert not matcher.same("甲花子（さくらさん）", "さくらさん")  # 共用の別名は連ね先にならない


class TestDuplicateWritingsAndFailures:
    """同一份名单里同一个人的两种写法 (Q142 第四轮 H1): 不能让这个写法一个比较键都不剩, 也不能拖垮第三段."""

    def test_two_writings_of_one_person_in_a_list_are_one_person(self) -> None:
        from amane.aggregate.actor_merge import _LinkedMatcher

        sources = [("javdb", _fa(A, B, "波多野結衣", "波多野结衣")), ("avbase", _fa(A, B, "波多野结衣"))]
        assert find_extra_costars(_fa(A, B, "波多野結衣"), sources) == []
        matcher = _LinkedMatcher({}, [["成瀬 心美", "成瀬心美", A], ["Nia", "Nia（伊東める）"], ["伊東める"]])
        assert matcher.same("成瀬 心美", "成瀬心美")
        assert matcher.same("Nia", "Nia（伊東める）") and matcher.same("Nia", "伊東める")
        assert not matcher.same(A, "成瀬心美")

    def test_a_name_always_keeps_its_own_keys(self) -> None:
        # 「甲（乙）」与「乙」同列: 共用的「乙」不拿来连人, 但「乙」这个写法自己仍对得上别处的「乙」.
        from amane.aggregate.actor_merge import _LinkedMatcher

        matcher = _LinkedMatcher({}, [["甲花子（乙花子）", "乙花子"], ["乙花子"]])
        assert matcher.same("乙花子", "乙花子") and not matcher.same("甲花子（乙花子）", "乙花子")
        extra = find_extra_costars(_fa(A, "乙花子"), [("javdb", _fa(A, "乙花子", "乙花子 ")), ("avbase", _fa(A))])
        assert extra == []

    @pytest.mark.asyncio
    async def test_a_list_with_two_writings_does_not_abort_the_third_phase(self) -> None:
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=_f(A, B, "波多野結衣", "波多野结衣", C, D))),
            AVB: MockCrawler(_film(actors=_f(A, B, C))),
            SGW: MockCrawler(_film(actors=_f(A, B, C))),
        }
        result = await _run(crawlers)
        assert _names(result) == [A, B, C]
        assert _costars(result)[C] == ("adopted", None)
        assert {r["site"] for r in result.rescue_report} == {AVB, SGW}

    @pytest.mark.asyncio
    async def test_a_failing_gap_check_only_turns_the_costar_check_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from amane.aggregate import engine

        def boom(*_: object, **__: object) -> bool:
            raise RuntimeError("boom")

        monkeypatch.setattr(engine, "_costar_gap", boom)
        crawlers = {
            DMM: MockCrawler(None),  # dmm 没结果: 第三段本来就会因别的原因触发
            DB: MockCrawler(_film(actors=_f(A, B))),
            AVB: MockCrawler(_film(actors=_f(A, B, C))),
            SGW: MockCrawler(_film(actors=_f(A, B, C))),
        }
        result = await _run(crawlers)
        assert result.rescue_report != []  # 第三段照常进行
        assert result.costars == []  # 共演缺口当作没有


class TestSiteGroupsAcrossActorAndFilmSources:
    """同一网站的演员资料来源与影片来源、存档旧页与原站是一个站点组 (Q142 第四轮 H2)."""

    def test_site_groups(self) -> None:
        from amane.aggregate.actor_merge import site_group

        assert site_group("sougouwiki") == site_group("sougouwiki_film")
        assert site_group("minnano") == site_group("minnano_film")
        assert site_group("wayback_dmm") == site_group("dmm") == site_group("r18dev:en")
        assert site_group("wayback_official") == site_group("official")
        assert site_group("avbase") == "avbase" and site_group("javdb:zh") == "javdb"

    def test_an_archived_dmm_page_does_not_add_a_second_group(self) -> None:
        sources = [("javlibrary", _fa(A, B)), ("r18dev", _fa(A, B, C)), ("wayback_dmm", _fa(A, B, C))]
        found = find_extra_costars(_fa(A, B), sources)
        assert [(e.actor.name, e.groups) for e in found] == [(C, ("dmm",))]

    @pytest.mark.asyncio
    async def test_the_actor_page_of_the_same_wiki_is_not_a_second_source(self) -> None:
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),  # 名单只有 dmm 一组撑着: 触发共演核实
            DB: MockCrawler(None),
            SGW: MockCrawler(_film(actors=_f(A, B, C))),
        }

        def by(site: str):
            async def check(ids_by_name):
                return {n: ("confirmed", frozenset({site})) for n in ids_by_name}

            return check

        same_wiki = await _run(crawlers, [SGW], check_costar_identity=by("sougouwiki"), costar_narrow=False)
        assert _names(same_wiki) == [A, B, C]  # 同一 wiki 的演员页不多算来源, 按单一来源补入
        assert _costars(same_wiki) == {C: ("adopted", "profile_backed")}
        other_site = await _run(crawlers, [SGW], check_costar_identity=by("avbase"), costar_narrow=False)
        assert _names(other_site) == [A, B, C]
        assert _costars(other_site) == {C: ("adopted", "identity_confirmed")}


class TestApprovedNamesUseTheSamePersonRule:
    """「是不是采纳过的那个人」按共演口径比 (Q142 第四轮 M3): 繁简写法、别处的括号别名都认."""

    @pytest.mark.asyncio
    async def test_approved_traditional_name_matches_a_simplified_listing(self) -> None:
        crawlers = {
            DMM: MockCrawler(_dmm(A, B)),
            DB: MockCrawler(_film(actors=[A, B])),
            AVB: MockCrawler(_film(actors=_f(A, B, "波多野结衣"))),
        }
        result = await _run(crawlers, approved_costars=["波多野結衣"])
        assert _names(result) == [A, B, "波多野结衣"]
        assert _costars(result) == {"波多野结衣": ("adopted", "approved")}

    @pytest.mark.asyncio
    async def test_approved_name_already_listed_under_a_bracket_alias_is_not_missing(self) -> None:
        crawlers = {
            DMM: MockCrawler(_dmm(A, "木下ひまり（花沢ひまり）")),
            DB: MockCrawler(_film(actors=[A, "木下ひまり（花沢ひまり）"])),
            "wayback_dmm": MockCrawler(_film(actors=_f(A, "木下ひまり"))),
        }
        result = await _run(crawlers, ["wayback_dmm"], approved_costars=["花沢ひまり"])
        assert _names(result) == [A, "木下ひまり（花沢ひまり）"]
        assert crawlers["wayback_dmm"].fetch_calls == []  # 采纳的人已在名单里: 不算缺人, 不触发第三段


class TestTwoCharacterAliases:
    """括号里两个字的艺名照常算别名, 单个字符与年龄、「仮名」之类不算 (Q142 第四轮 M1)."""

    def test_is_alias_note(self) -> None:
        from amane.aggregate.actor_merge import is_alias_note

        assert not is_alias_note("葵司") and not is_alias_note("Nia")
        assert is_alias_note("仮") and is_alias_note("A") and is_alias_note("20歳") and is_alias_note("仮名")

    def test_two_character_alias_links(self) -> None:
        from amane.aggregate.actor_merge import _LinkedMatcher

        assert _LinkedMatcher({}, [["葵つかさ（葵司）"], ["葵司"]]).same("葵つかさ（葵司）", "葵司")
        assert not _LinkedMatcher({}, [["ひな（Ａ）"], ["ゆい（Ａ）"]]).same("ひな（Ａ）", "ゆい（Ａ）")
        sources = [("javlibrary", _fa("葵司", "miru")), ("avbase", _fa("葵司", "miru"))]
        assert find_extra_costars(_fa("葵つかさ（葵司）", "miru"), sources) == []


def test_clean_cast_actors_dedups_by_match_key() -> None:
    """清洗拆出的名字与名单里已有的写法只差全半角 / 繁简: 算同一个人, 只留一个."""
    from amane.aggregate.engine import _clean_cast_actors

    actors = _fa("Ａ子", f"A子・{C}")
    cleaned = _clean_cast_actors(actors)
    assert [a.name for a in cleaned][-1] == C
    assert len(cleaned) == 2


def test_scrape_side_trans_film_judgement_ignores_the_legacy_nfo_snapshot() -> None:
    """刮削端的片级变性题材判断只取网上来源快照, 与待审重审一致: 旧 NFO 的标签不算."""
    from types import SimpleNamespace

    from amane.aggregate.engine import _costar_texts
    from amane.crawlers.models import MediaMetadata

    usable = {
        "local_nfo": MediaMetadata.model_validate({"number": "X-1", "title": "旧", "tags": ["ニューハーフ"]}),
        "javdb:ja": MediaMetadata.model_validate({"number": "X-1", "title": "題", "tags": ["単体作品"]}),
    }
    texts = _costar_texts(SimpleNamespace(usable=usable))  # type: ignore[arg-type]
    assert "ニューハーフ" not in texts and "旧" not in texts and "単体作品" in texts


def test_unlinked_list_corroborates_a_candidate_as_second_group() -> None:
    """HUNTA-010: 当前名单只有一人 (javbus); avbase 的四人与当前名单不共有, 但与 sougouwiki 的名单共有四人: 只在 sougouwiki 里的候选
    因 avbase 也列了而有两个独立组, 只在 avbase 里的人不新增候选."""
    from amane.aggregate.actor_merge import find_extra_costars
    from amane.crawlers.models import FilmActor

    def _l(*names: str) -> list[FilmActor]:
        return [FilmActor(name=n) for n in names]

    current = _l("葉月美音")
    sources = [
        ("javbus", _l("葉月美音")),
        ("sougouwiki_film", _l("葉月美音", "水野朝陽", "浜崎真緒", "伊藤りな", "紺野まこ", "宮本菜々花")),
        ("avbase", _l("水野朝陽", "浜崎真緒", "伊藤りな", "紺野まこ", "別人子")),
    ]
    extras = {e.actor.name: e for e in find_extra_costars(current, sources)}
    assert set(extras["紺野まこ"].groups) == {"sougouwiki_film", "avbase"}
    assert set(extras["宮本菜々花"].groups) == {"sougouwiki_film"}  # 只有一组: 仍走待审
    assert "別人子" not in extras  # 只在不共有的名单里: 不新增候选


def test_unlinked_list_sharing_one_name_does_not_corroborate() -> None:
    """不共有的名单与有资格的名单只撞上一人: 可能是另一部片, 不拿来作证."""
    from amane.aggregate.actor_merge import find_extra_costars
    from amane.crawlers.models import FilmActor

    def _l(*names: str) -> list[FilmActor]:
        return [FilmActor(name=n) for n in names]

    sources = [
        ("javbus", _l("葉月美音")),
        ("sougouwiki_film", _l("葉月美音", "紺野まこ")),
        ("avbase", _l("紺野まこ", "別人子")),
    ]
    extras = {e.actor.name: e for e in find_extra_costars(_l("葉月美音"), sources)}
    assert set(extras["紺野まこ"].groups) == {"sougouwiki_film"}


class TestNamedRescueSites:
    """(fork) 任务点名的兜底站 (``asked_rescue_sites``): 资料齐也要真的问; 没点名时照旧不问."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("named", "asked"), [((), 0), (("wayback_dmm",), 1)])
    async def test_complete_film_asks_a_named_archive_site(self, named: tuple[str, ...], asked: int) -> None:
        wb = MockCrawler(_film(actors=_f(A, B), title="別のタイトル"))
        with asked_rescue_sites(named):
            result = await _run({DMM: MockCrawler(_dmm(A, B)), "wayback_dmm": wb}, ["wayback_dmm"])
        assert len(wb.fetch_calls) == asked
        assert _names(result) == [A, B] and result.metadata.title == _full_dmm().title

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("named", "asked"), [((), 0), ((SGW,), 1)])
    async def test_film_with_cast_but_no_stills_asks_a_named_cast_site(
        self, named: tuple[str, ...], asked: int
    ) -> None:
        main = _dmm(A, B).model_copy(update={"extrafanart": []})
        sgw = MockCrawler(_film(actors=_f(A, B)))
        with asked_rescue_sites(named):
            result = await _run(  # 缺剧照触发兜底, 但这个站只给名单, 补不了剧照
                {DMM: MockCrawler(main), SGW: sgw},
                [SGW],
                rescue_fields={SGW: [MetadataField.ACTORS]},
                costar_supplement=False,
            )
        assert len(sgw.fetch_calls) == asked
        assert _names(result) == [A, B]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("named", [(), (SGW,)])
    async def test_named_cast_site_is_checked_when_the_film_is_there_for_another_reason(
        self, named: tuple[str, ...]
    ) -> None:
        """缺剧照进第三段、两个来源名单一致 (没判缺口): 点名站多列的人当次就核对; 没点名时只拿剧照, 名单照旧不看."""
        main = _dmm(A, B).model_copy(update={"extrafanart": [], "plot": None})
        second = _film(actors=_f(A, B), plot="あらすじ")
        sgw = MockCrawler(_film(actors=_f(A, B, C), extrafanart=["http://sgw/e.jpg"]))
        with asked_rescue_sites(named):
            result = await _run(
                {DMM: MockCrawler(main), DB: MockCrawler(second), BUS: MockCrawler(second), SGW: sgw},
                [SGW],
                rescue_fields={SGW: [MetadataField.ACTORS, MetadataField.EXTRAFANART]},
            )
        assert len(sgw.fetch_calls) == 1
        assert _names(result) == [A, B]  # C 库里认不出, 只有素人百科写了名字: 核对到了记待审
        assert _costars(result).get(C) == (("pending", "single_source") if named else None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("paired", "also_listed", "expected"),
    [
        (False, False, ("pending", "era_mismatch")),
        (True, False, ("adopted", "profile_backed")),
        (True, True, ("pending", "era_mismatch")),
    ],
    ids=["unrelated", "seat_of_the_split", "other_half_is_listed_too"],
)
async def test_the_seat_of_a_split_name_is_not_dropped_for_its_era(
    paired: bool, also_listed: bool, expected: tuple[str, str]
) -> None:
    """CLUB-319: 片子原来凭这个名字挂在混着两个人的条目上; 拆开后新条目库里只有一部晚得多的片, 不能凭年代把她去掉.
    各来源还写着另一位时与这个位置无关, 照旧按年代进待审."""
    old, new = "涼花くるみ", "涼南佳奈"
    sgw = [A, B, new, *([old] if also_listed else [])]
    crawlers = {
        DMM: MockCrawler(_dmm(A, B)),
        SGW: MockCrawler(_film(actors=_f(*sgw))),
    }

    async def lookup(names):
        return {n: ActorEntity(ids=frozenset({9}), first_work="2020-03-01") for n in names if n == new}

    async def profiled(ids_by_name):
        return {n: ("profiled" if n == new else "unknown", frozenset()) for n in ids_by_name}

    pairs = ((frozenset({identity_key(old)}), frozenset({identity_key(new)})),) if paired else ()
    result = await _run(crawlers, load_actor_identity=lookup, check_costar_identity=profiled, split_pairs=pairs)
    assert _costars(result)[new] == expected
    assert (new in _names(result)) is (expected[0] == "adopted")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        # 两个站点组各写一个不同的名字, 各自的名单都是 3 人: 只有一个座位
        ([A, B, C], [A, B, D], {C: ("pending", "same_seat"), D: ("pending", "same_seat")}),
        # 只有一个站点组补人
        (
            [A, B, C, D],
            [A, B],
            {C: ("adopted", "single_source_no_conflict"), D: ("adopted", "single_source_no_conflict")},
        ),
    ],
    ids=["two_names_for_one_seat", "one_source_adds_both"],
)
async def test_two_single_source_names_for_one_seat_are_held(
    first: list[str], second: list[str], expected: dict[str, tuple[str, str]]
) -> None:
    async def unknown(ids_by_name):
        return {n: ("unknown", frozenset()) for n in ids_by_name}

    crawlers = {
        "javlibrary": MockCrawler(_film(actors=[A, B])),
        AVB: MockCrawler(_film(actors=_f(*first))),
        SGW: MockCrawler(_film(actors=_f(*second))),
    }
    result = await _run(crawlers, [AVB, SGW], check_costar_identity=unknown)
    assert _costars(result) == expected

    async def profiled(ids_by_name):
        return {n: ("profiled", frozenset()) for n in ids_by_name}

    known = await _run(crawlers, [AVB, SGW], check_costar_identity=profiled)  # 演员库认得的人另有依据, 照旧补入
    assert _costars(known) == dict.fromkeys((C, D), ("adopted", "profile_backed"))


def test_contested_seats_needs_two_groups_and_no_room() -> None:
    def same(a: str, b: str) -> bool:
        return a == b

    two = [(["丙"], ("avbase",)), (["丁"], ("sougouwiki",))]
    lists = [["甲", "丙"], ["甲", "丁"]]
    assert contested_seats(two, lists, 3, 2, same) == {0, 1}
    assert contested_seats(two, lists, 3, 3, same) == set()  # 片名人数装得下两位
    assert contested_seats(two, [["甲", "丙", "丁"]], 3, 2, same) == set()  # 有名单并列写出两人
    assert contested_seats([two[0], (["丁"], ("avbase",))], lists, 3, 2, same) == set()  # 同一个站点组


def test_q565_a_single_source_credit_linked_to_a_person_is_adopted() -> None:
    """(fork, Q565, 清单 R-01 / B-25) 只有一个来源列出、署名带来源的人物编号、没有反证: 补入; 没有人物编号 (核不过) 或短名照旧待审."""
    name = "海野二葉花子"
    linked = ExtraCostar(FilmActor(name=name, source_person_id="p1"), {"javdb": name}, ("javdb",))
    bare = ExtraCostar(FilmActor(name=name), {"javdb": name}, ("javdb",))
    short = ExtraCostar(FilmActor(name="南涼", source_person_id="p2"), {"javdb": "南涼"}, ("javdb",))
    held = (CostarStatus.PENDING, CostarReason.SINGLE_SOURCE)
    assert judge_costar(linked) == (CostarStatus.ADOPTED, CostarReason.SINGLE_SOURCE_NO_CONFLICT)
    assert judge_costar(bare) == held
    assert judge_costar(short) == held
    renamed = CostarReason.POSSIBLE_RENAME
    assert judge_costar(linked, doubt=renamed) == (CostarStatus.PENDING, renamed)


def _listed_by(*sites: str) -> ExtraCostar:
    return ExtraCostar(FilmActor(name=C), dict.fromkeys(sites, C), sites)


@pytest.mark.parametrize("identity", list(CostarIdentity))
@pytest.mark.parametrize("sites", [("hmv",), ("javlibrary",), ("javlibrary", "hmv")], ids="+".join)
def test_q408_reference_sites_alone_never_add_anyone(sites: tuple[str, ...], identity: CostarIdentity) -> None:
    """(fork, Q408, 清单 A-39 / R-04) 只作参考 / 只佐证的站彼此不算数: 全是它们时不补 (演员库确认也一样, 作品佐证另说)."""
    status, _ = judge_costar(_listed_by(*sites), identity, confirmed_by=set(sites))
    assert status is CostarStatus.PENDING


@pytest.mark.parametrize("identity", [CostarIdentity.PROFILED, CostarIdentity.ESTABLISHED])
def test_q563_javlibrary_only_actress_with_independently_listed_works_is_adopted(identity: CostarIdentity) -> None:
    """(fork, Q563, 用户 12-31) 只有 JavLibrary 列出: 演员库确认真实、她别的作品独立来源也署她 -> 按单一来源判, 不再一律待审."""
    works = {"independent_works"}  # rescue.INDEPENDENT_WORKS
    assert judge_costar(_listed_by("javlibrary"), identity, confirmed_by=works) == (
        CostarStatus.ADOPTED,
        CostarReason.PROFILE_BACKED,
    )
    assert judge_costar(_listed_by("javlibrary"), identity) == (CostarStatus.PENDING, CostarReason.REFERENCE_ONLY)
    assert judge_costar(_listed_by("hmv"), identity, confirmed_by=works)[0] is CostarStatus.PENDING
    assert judge_costar(_listed_by("javlibrary"), identity, confirmed_by=works, ts_film=True)[0] is CostarStatus.PENDING
    assert judge_costar(_listed_by("javlibrary"), identity, confirmed_by=works, off_era=True) == (
        CostarStatus.PENDING,
        CostarReason.ERA_MISMATCH,
    )


@pytest.mark.parametrize("identity", [CostarIdentity.PROFILED, CostarIdentity.ESTABLISHED])
def test_q560_absence_from_an_official_list_is_not_counter_evidence(identity: CostarIdentity) -> None:
    """(fork, Q560, 用户 12-31) 带链接的官方名单里没有她不算反证: 演员库确认过的单一来源照补."""
    got = judge_costar(_listed_by("sougouwiki_film"), identity, official_listed=True)
    assert got == (CostarStatus.ADOPTED, CostarReason.PROFILE_BACKED)


def test_q563_the_works_marker_is_not_counted_as_a_confirming_site() -> None:
    """(fork, Q563) ``independent_works`` 是记号不是站: 不能让「另一个站的演员页有本片」成立."""
    got = judge_costar(_listed_by("javdb"), CostarIdentity.CONFIRMED, confirmed_by={"javdb", "independent_works"})
    assert got == (CostarStatus.ADOPTED, CostarReason.PROFILE_BACKED)
