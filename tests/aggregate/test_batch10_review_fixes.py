"""批 10 审查的次要项: C4 降级快照重判后商品级字段仍在链尾; 版次判定不把旧 NFO 的日期当证据; r18dev 镜像的再版后缀; C6 改名去重."""

from collections import defaultdict

import pytest

from amane.aggregate import build_graph, cache_only_sites, execute_graph
from amane.aggregate.edition_decision import snapshot_kinds
from amane.aggregate.release_dates import has_reissue_suffix
from amane.aggregate.stale import IDENTITY_DEMOTED, IDENTITY_MARK, identity_mark
from amane.crawlers.editions import EditionKind
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.enums import SiteName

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
