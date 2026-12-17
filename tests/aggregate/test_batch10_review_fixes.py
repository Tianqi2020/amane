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
    from amane.aggregate.actor_merge import merge_actor_lists

    sources = [
        ("dmm", [FilmActor(name="松本いちか"), FilmActor(name="白石茉莉奈")]),
        ("javlibrary", [FilmActor(name="松本一香"), FilmActor(name="松本いちか"), FilmActor(name="白石茉莉奈")]),
    ]
    merged = merge_actor_lists(sources, {})
    names = [a.name for a in merged.actors]
    assert len(names) == len(set(names))
    assert [a.name for a in merged.primary_actors] == list(dict.fromkeys(a.name for a in merged.primary_actors))
