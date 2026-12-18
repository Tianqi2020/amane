"""批 10 审查的次要项: C4 降级快照重判后商品级字段仍在链尾; 版次判定不把旧 NFO 的日期当证据; r18dev 镜像的再版后缀; C6 改名去重."""

from collections import defaultdict

import pytest

from amane.aggregate import build_graph, cache_only_sites, execute_graph
from amane.aggregate.edition_decision import snapshot_kinds
from amane.aggregate.release_dates import has_reissue_suffix
from amane.aggregate.stale import IDENTITY_DEMOTED, IDENTITY_MARK, identity_mark
from amane.crawlers.editions import EditionKind
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.enums import ActorGender, SiteName

DMM, BUS, LIB = SiteName.DMM, SiteName.JAVBUS, SiteName.JAVLIBRARY


class _Silent:
    async def fetch(self, query, options=None):  # pragma: no cover - 只读快照的站不会被请求
        raise AssertionError("cache-only")


def _snap(title: str, runtime: int, studio: str, release_physical: str) -> dict:
    return MediaMetadata(
        number="X-1", title=title, runtime=runtime, studio=studio, release_physical=release_physical
    ).model_dump()


@pytest.mark.asyncio
async def test_demoted_snapshot_stays_last_for_product_fields_after_rejudgement() -> None:
    """C4: 带降级标记的快照在只读复用时去掉标记重判; 它是另一个版次 (片长离群、实体日晚), 标题 / 片长 / 实体日 / 片商仍排在链尾."""
    order = [DMM, BUS, LIB]
    graph = build_graph(defaultdict(lambda: order), {})
    good = _snap("原版タイトル", 120, "Studio-A", "2010-05-01")
    good2 = _snap("原版タイトル", 121, "Studio-A", "2010-05-03")
    odd = _snap("特典版タイトル", 180, "Studio-Odd", "2014-01-01")
    odd[IDENTITY_MARK] = identity_mark(IDENTITY_DEMOTED, "2026-12-01T00:00:00+00:00")
    crawlers = {str(k): _Silent() for k in order}
    with cache_only_sites([str(k) for k in order]):
        state = await execute_graph(
            graph,
            crawlers,
            SearchQuery("X-1"),
            db_cache={str(DMM): odd, str(BUS): good, str(LIB): good2},
        )
    result = state.result
    assert (result.title, result.runtime, result.studio, result.release_physical) == (
        "原版タイトル",
        120,
        "Studio-A",
        "2010-05-01",
    )


def test_old_nfo_dates_are_not_edition_evidence() -> None:
    """旧 NFO 不是可靠来源: 它的实体日不能让别的站显得「晚一年以上」而被判再版."""
    base = {"title": "タイトル", "runtime": 120}
    snaps = {
        "dmm": MediaMetadata(number="X-1", release_physical="2014-01-01", **base),
        "javdb": MediaMetadata(number="X-1", release_physical="2014-01-03", **base),
        "local_nfo": MediaMetadata(number="X-1", release_physical="2009-01-01", **base),
    }
    assert set(snapshot_kinds(snaps).values()) == {EditionKind.STANDARD}
    del snaps["local_nfo"]
    snaps["javbus"] = MediaMetadata(number="X-1", release_physical="2009-01-01", **base)
    assert snapshot_kinds(snaps)["dmm"] is EditionKind.REISSUE  # 对照: 换成真来源就判再版


@pytest.mark.parametrize("site", ["dmm", "r18dev", "dmm:ja"])
def test_reissue_suffix_is_recognised_for_dmm_and_its_r18dev_mirror(site: str) -> None:
    data = MediaMetadata(
        number="X-1", thumb_urls=["https://pics.dmm.co.jp/mono/movie/adult/abc00123so/abc00123sopl.jpg"]
    )
    assert has_reissue_suffix(site, data)
    assert not has_reissue_suffix("javdb", data)


def test_c6_rename_collisions_are_deduplicated() -> None:
    """C6: javlibrary 的中文写法 (``饭冈加奈子``) 经演员库别名与别的来源的日文写法 (``飯岡かなこ``) 对上: 补入时按中文写法进了名单,
    改名成日文写法后与名单里已有的日文写法撞名, 只留一个, 佐证站并在一起."""
    from amane.aggregate.actor_merge import ActorEntity, merge_actor_lists

    identity = {
        "饭冈加奈子": ActorEntity(ids=frozenset({1})),
        "飯岡かなこ": ActorEntity(ids=frozenset({1})),
    }
    sources = [
        ("dmm", [FilmActor(name="松本いちか")]),
        ("javbus", [FilmActor(name="松本いちか"), FilmActor(name="飯岡かなこ")]),
        ("javlibrary", [FilmActor(name="松本いちか"), FilmActor(name="飯岡かなこ"), FilmActor(name="饭冈加奈子")]),
    ]
    merged = merge_actor_lists(sources, identity)
    assert [a.name for a in merged.actors] == ["松本いちか", "飯岡かなこ"]
    assert merged.added_by["飯岡かなこ"] == ["javbus", "javlibrary"]


def test_c6_simplified_only_javlibrary_name_does_not_enter_the_list() -> None:
    """C6 遗漏 (AP-718): javlibrary 的简体写法 (``饭冈加奈子``, 「饭」「冈」编不进 shift_jis_2004) 别的来源对不上、演员库里也没有: 有别的来源时
    不进名单, 记 warning; 演员库里有这个写法的保留. 链上只有 javlibrary 时先留下, 标 ``single_source`` 待核."""
    from amane.aggregate.actor_merge import ActorEntity, merge_actor_lists

    lib = [FilmActor(name="饭冈加奈子"), FilmActor(name="橘メアリー"), FilmActor(name="涼川えいみ")]
    other = ("javbus", [FilmActor(name="橘メアリー"), FilmActor(name="涼川えいみ")])
    merged = merge_actor_lists([other, ("javlibrary", lib)])
    assert [a.name for a in merged.actors] == ["橘メアリー", "涼川えいみ"]
    assert merged.warnings == []  # 超集 / 投票都没有把它补进来
    known = merge_actor_lists([("javlibrary", lib)], {"饭冈加奈子": ActorEntity(ids=frozenset({1}))})
    assert [a.name for a in known.actors] == ["饭冈加奈子", "橘メアリー", "涼川えいみ"] and known.warnings == []
    alone = merge_actor_lists([("javlibrary", lib)])
    assert [a.name for a in alone.actors] == ["饭冈加奈子", "橘メアリー", "涼川えいみ"]
    assert alone.warnings == ["single_source:饭冈加奈子"]


def test_r1d_dmm_list_with_only_a_role_name_is_not_the_authoritative_list() -> None:
    """R1d (SDDE-457 / SDDE-543): DMM 只列了角色名形态的「トキトメー松本」(系列里「时间停止男」这个角色, 演员库没有), javbus 列了 3 名女优:
    DMM 这份名单不当权威, 取 javbus 的; 演员库里有这个名字、或别的来源也列了他、或没有别的来源时照旧."""
    from amane.aggregate.actor_merge import ActorEntity, merge_actor_lists

    dmm = ("dmm", [FilmActor(name="トキトメー松本")])
    bus = ("javbus", [FilmActor(name="浜崎真緒"), FilmActor(name="卯水咲流"), FilmActor(name="深田結梨")])
    merged = merge_actor_lists([dmm, bus])
    assert [a.name for a in merged.actors] == ["浜崎真緒", "卯水咲流", "深田結梨"]
    assert merged.primary_source == "javbus" and merged.warnings == ["role_name_list:dmm:トキトメー松本"]
    assert [a.name for a in merge_actor_lists([dmm]).actors] == ["トキトメー松本"]  # 没有别的来源: 只能用它
    known = merge_actor_lists([dmm, bus], {"トキトメー松本": ActorEntity(ids=frozenset({9}), gender_confirmed=True)})
    assert known.primary_source == "dmm"  # 演员库里是经资料站证实的真人
    both = merge_actor_lists([dmm, ("javbus", [FilmActor(name="トキトメー松本"), FilmActor(name="浜崎真緒")])])
    assert both.primary_source == "dmm" and both.warnings == []
    # 普通的单人名单 (不是角色名形态) 不动.
    plain = merge_actor_lists([("dmm", [FilmActor(name="波多野結衣")]), bus])
    assert plain.primary_source == "dmm"


def test_sdde543_role_name_listed_by_the_official_site_does_not_remove_the_real_actresses() -> None:
    """SDDE-543: DMM 只列了「トキトメー松本」(男主角的角色名, 之前的刮削把它建成了没有任何资料的演员), javbus 与旧 NFO 列了栄川乃亜 / 枢木あおい /
    生田みく: 演员库查过这个名字 (空实体 / 没有资料站证实的空壳实体) 都不算查得到的真人, 官方名单不能把她们去掉."""
    from amane.aggregate.actor_merge import ActorEntity, merge_actor_lists

    dmm = ("dmm", [FilmActor(name="トキトメー松本", gender=ActorGender.FEMALE)])
    bus = ("javbus", [FilmActor(name=n, gender=ActorGender.FEMALE) for n in ("栄川乃亜", "枢木あおい", "生田みく")])
    nfo = ("local_nfo", [FilmActor(name=n) for n in ("栄川乃亜", "枢木あおい", "生田みく")])
    for identity in (
        {"トキトメー松本": ActorEntity()},  # 查过, 没命中
        {"トキトメー松本": ActorEntity(ids=frozenset({77}))},  # 命中的是只靠影片名单建的空壳实体, 性别没有资料站证实
    ):
        merged = merge_actor_lists([dmm, bus, nfo], identity)
        assert [a.name for a in merged.actors] == ["栄川乃亜", "枢木あおい", "生田みく"]
        assert merged.warnings == ["role_name_list:dmm:トキトメー松本"]
    # 不是角色名形态的名字也一样 (不写死「トキトメー」): 查不到、没有人重合、别的来源两个站 (旧 NFO 加 javbus) 列了同一批人
    plain = {"某某太郎": ActorEntity()}
    merged = merge_actor_lists([("dmm", [FilmActor(name="某某太郎")]), bus, nfo], plain)
    assert merged.primary_source == "javbus"
    # 只有旧 NFO 一个来源列了她们 (没有第二个站): 不够格, 官方名单照旧
    thin = merge_actor_lists([("dmm", [FilmActor(name="某某太郎")]), nfo], plain)
    assert thin.primary_source == "dmm"
    # 查得到的真人 (资料站证实的) 不动
    real = {"某某太郎": ActorEntity(ids=frozenset({5}), gender_confirmed=True)}
    assert merge_actor_lists([("dmm", [FilmActor(name="某某太郎")]), bus, nfo], real).primary_source == "dmm"


def test_superset_step_terminates_when_a_source_lists_one_person_under_two_spellings() -> None:
    """候选名单把同一个人列了两种写法时, 超集步骤补入后不能把第二种写法一直当作「多出来的」补下去 (24ID-017 全库扫描卡死)."""
    from amane.aggregate.actor_merge import ActorEntity, merge_actor_lists
    from amane.crawlers.models import FilmActor

    link = ActorEntity(ids=frozenset({7}), gender=ActorGender.FEMALE, gender_confirmed=True)
    identity = {"みほの": link, "坂口みほの": link}
    sources = [
        ("javbus", [FilmActor(name="月島ななこ"), FilmActor(name="坂口みほの")]),
        ("avwiki_perfect", [FilmActor(name="月島ななこ"), FilmActor(name="みほの"), FilmActor(name="坂口みほの")]),
        ("dmm", [FilmActor(name="月島ななこ")]),
    ]
    merged = merge_actor_lists(sources, identity)
    assert len(merged.actors) < 10
