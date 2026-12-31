"""(fork) 影片字段取值的几类取错: 截短标题、同号另一部片、只在库里留着的旧快照、旧 NFO 放行记录、数字前缀普通商品的类型."""

from collections import defaultdict
from types import SimpleNamespace

import pytest

from amane.aggregate import aggregate, engine
from amane.aggregate.content_retype import retyped
from amane.aggregate.identity import (
    Relation,
    SiteView,
    build_views,
    compare_views,
    judge_sites,
    prefix_maker_scope,
)
from amane.aggregate.stale import IDENTITY_MARK, is_identity_released, released_dims
from amane.aggregate.title_completion import complete_title
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.enums import MetadataField, SiteName
from amane.handlers.rule_rerun import lost_refs
from amane.parsing import ContentType
from tests.aggregate.test_engine import MockCrawler

DMM, MG, OFF, BUS, WB = (str(s) for s in ("dmm", "mgstage", "official", "javbus", "wayback_dmm"))

FULL = "放課後の教室で先生と二人きりになってしまった話の続きをお届けします"
CUT = "放課後の教室で先生と二人きりになってしまった話の…"


def _meta(title: str = FULL, **kwargs) -> MediaMetadata:
    return MediaMetadata(number="ABC-001", title=title, **kwargs)


def test_truncated_title_takes_the_longer_writing_of_the_same_title() -> None:
    assert complete_title(CUT, [("mgstage", FULL)], set()) == ("mgstage", FULL)
    # 打码位按通配
    assert complete_title(CUT, [("javbus", FULL.replace("先生", "先●"))], set()) is not None
    # 第一个是按字数截断的, 再往下取更长的
    assert complete_title(CUT, [("javbus", FULL[:-4]), ("official", FULL)], set()) == ("official", FULL)


@pytest.mark.parametrize(
    "other",
    [
        "放課後の教室で先生と二人きりになってしまった話の… 架空花子（18）・架空桜",
        "放課後の教室で先生と二人きりになってしまった話の…（架空片商）",
        "放課後の教室で先生と二人きりになってしまった話の （BOD）",
        "まったく別の題名の作品です、続きがあります",
    ],
)
def test_truncated_title_ignores_appendices_and_other_titles(other: str) -> None:
    assert complete_title(CUT, [("official", other)], {"架空花子", "架空桜"}) is None


def test_complete_title_keeps_a_normal_title() -> None:
    assert complete_title(FULL[:-4], [("official", FULL)], set()) is None


@pytest.mark.asyncio
async def test_engine_completes_a_truncated_title_and_records_the_source() -> None:
    crawlers = {DMM: MockCrawler(_meta(CUT))}
    routes = defaultdict(lambda: [SiteName.DMM])
    own = _meta(CUT).model_dump()
    # 这次没取、只在库里留着的快照同样能补全
    result = await aggregate(SearchQuery("ABC-001"), crawlers, routes, cache={DMM: own, OFF: _meta().model_dump()})
    assert result.metadata.title == FULL
    assert result.field_sources[MetadataField.TITLE] == OFF
    assert "truncated_completed" in result.field_notes["title"]
    # 带身份排除标记的不用
    marked = {**_meta().model_dump(), "_identity": {"state": "excluded"}}
    result = await aggregate(SearchQuery("ABC-001"), crawlers, routes, cache={DMM: own, OFF: marked})
    assert result.metadata.title == CUT


def _film(title: str, release: str, studio: str) -> MediaMetadata:
    return _meta(title, release=release, runtime=108, studio=studio)


def _views(
    mg_release: str = "2022-06-22", mg_title: str = "街で声をかけた素人のお姉さんと一日過ごす"
) -> list[SiteView]:
    own = "緊縛飼育～危険な毒花～4"
    return build_views(
        [
            (DMM, _film(own, "2022-02-10", "架空アソシエイツ")),
            (MG, _film(mg_title, mg_release, "別の架空映像")),
        ]
    )


def test_runtime_alone_does_not_make_the_same_film() -> None:
    a, b = _views()
    assert compare_views(a, b).relation is Relation.DIFFERENT


def test_same_film_with_another_maker_spelling_is_not_split() -> None:
    a, b = _views(mg_title="緊縛飼育 危険な毒花4")  # 标题对得上
    assert compare_views(a, b).relation is not Relation.DIFFERENT
    a, b = _views(mg_release="2022-03-01")  # 日期相近
    assert compare_views(a, b).relation is not Relation.DIFFERENT


def test_tied_groups_are_settled_by_the_maker_of_the_number_prefix() -> None:
    views = _views()
    assert not judge_sites(views).excluded
    with prefix_maker_scope(frozenset({"架空アソシエイツ"})):
        judgement = judge_sites(views)
    assert list(judgement.excluded) == [MG]
    assert judgement.excluded[MG].basis == "prefix_maker"


@pytest.mark.asyncio
async def test_stored_snapshot_of_another_film_is_marked_excluded() -> None:
    own = _meta("金色の午後に出会った二人の物語を丁寧に描く", release="2014-05-31", runtime=130, studio="架空社")
    other = _meta("麗しの女教師と過ごした放課後の記録", release="2007-06-13", runtime=120, studio="別会社")
    stale = {**other.model_dump(), "_stale": {"at": "2026-01-01T00:00:00+00:00", "reason": "not_fetched"}}
    routes = defaultdict(lambda: [SiteName.DMM])
    result = await aggregate(
        SearchQuery("ABC-001"),
        {DMM: MockCrawler(own)},
        routes,
        cache={DMM: own.model_dump(), WB: stale},
    )
    assert result.identity_raw[WB]["_identity"]["state"] == "excluded"
    assert "_stale" in result.identity_raw[WB]
    same = {**own.model_dump(), "_stale": stale["_stale"]}
    result = await aggregate(
        SearchQuery("ABC-001"), {DMM: MockCrawler(own)}, routes, cache={DMM: own.model_dump(), WB: same}
    )
    assert WB not in result.identity_raw


@pytest.mark.parametrize(
    ("reason", "kept"),
    [("旧 NFO 导入的身份判定: 视频就是这些站的那部 (把握 0.85)", False), ("用户确认是网上那部", True)],
)
def test_release_recorded_from_the_old_nfo_is_void(reason: str, kept: bool) -> None:
    snapshot = {"title": "x", "_identity": {"state": "released", "reason": reason, "dims": {"runtime": 120}}}
    assert is_identity_released(snapshot) is kept
    assert (released_dims(snapshot) is not None) is kept


def _dmm_page(url: str) -> dict:
    return {"dmm": {"source_url": url}}


@pytest.mark.parametrize(
    ("number", "raw", "expected"),
    [
        ("24ID-001", _dmm_page("https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=x/"), ContentType.CENSORED),
        ("116ABC-040", _dmm_page("https://video.dmm.co.jp/av/content/?id=x"), ContentType.CENSORED),
        ("24ID-001", {"r18dev:jp": {}}, ContentType.CENSORED),
        ("259LUXU-001", _dmm_page("https://video.dmm.co.jp/av/content/?id=x"), ContentType.AMATEUR),
        ("300MIUM-001", {"mgstage": {}}, ContentType.AMATEUR),
        ("24ID-001", _dmm_page("https://video.dmm.co.jp/amateur/content/?id=x"), ContentType.AMATEUR),
        ("24ID-001", {"r18dev:jp": {"_identity": {"state": "excluded"}}}, ContentType.AMATEUR),
    ],
)
def test_normal_products_with_a_digit_prefix_are_not_amateur(number: str, raw: dict, expected: ContentType) -> None:
    assert retyped(ContentType.AMATEUR, number, raw) is expected


@pytest.mark.asyncio
async def test_links_of_stored_snapshots_are_kept() -> None:
    routes = defaultdict(lambda: [SiteName.DMM])
    own = _meta().model_dump()
    other = _meta(source_url="https://example.invalid/a", external_id="a1").model_dump()
    cache = {DMM: own, BUS: other}
    result = await aggregate(SearchQuery("ABC-001"), {DMM: MockCrawler(_meta())}, routes, cache=cache)
    assert result.metadata.source_urls[BUS] == "https://example.invalid/a"
    assert result.metadata.external_ids[BUS] == "a1"
    cache[BUS] = {**other, "_identity": {"state": "excluded"}}
    result = await aggregate(SearchQuery("ABC-001"), {DMM: MockCrawler(_meta())}, routes, cache=cache)
    assert BUS not in result.metadata.source_urls


@pytest.mark.parametrize(("sites", "held"), [({}, True), ({"javbus": {"identity": {"status": "excluded"}}}, False)])
def test_adoption_holds_films_that_lose_a_link(sites: dict, held: bool) -> None:
    detail = {"source_urls": {"stored": {"javbus": "x", "dmm": "y"}, "candidate": {"dmm": "y"}}}
    assert bool(lost_refs(detail, ["source_urls"], sites)) is held


@pytest.mark.asyncio
async def test_links_of_a_stale_snapshot_judged_another_film_are_withdrawn() -> None:
    """只在库里留着的旧快照先照记链接与编号, 随后被身份核对判成另一部片: 链接与编号要撤掉, 采用时少这两项放行."""
    routes = defaultdict(lambda: [SiteName.DMM, SiteName.JAVBUS])
    own = {"release": "2020-01-10", "runtime": 120, "studio": "甲社", "actors": ["青木一子"]}
    other = _meta(
        "別の作品の記録",
        release="2008-08-13",
        runtime=60,
        studio="乙社",
        actors=["白石二子"],
        source_url="https://example.invalid/other",
        external_id="other-1",
    )
    cache = {WB: {**other.model_dump(), "_stale": {"reason": "not_in_route"}}}
    crawlers = {site: MockCrawler(_meta("同じ作品の題名", **own)) for site in (DMM, BUS)}
    result = await aggregate(SearchQuery("ABC-001"), crawlers, routes, cache=cache)
    assert result.identity_raw[WB]["_identity"]["state"] == "excluded"
    assert WB not in result.metadata.source_urls
    assert WB not in result.metadata.external_ids


@pytest.mark.parametrize(
    ("reason", "held"), [("identity:excluded", False), ("stale:not_in_route", True), ("identity:held", True)]
)
def test_adoption_releases_links_of_an_excluded_stored_snapshot(reason: str, held: bool) -> None:
    """旧快照早已带排除标记、这次没重判: 只在 ``not_aggregated`` 里, 少它的链接与编号照样放行; 同时少了别的站的仍留给人."""
    detail = {"source_urls": {"stored": {"javbus": "x", "dmm": "y"}, "candidate": {"dmm": "y"}}}
    sites = {"javbus": {"not_aggregated": reason}}
    assert bool(lost_refs(detail, ["source_urls"], sites)) is held
    detail["source_urls"]["stored"]["javdb"] = "z"
    assert lost_refs(detail, ["source_urls"], sites) == ["source_urls"]


@pytest.mark.parametrize(("release", "linked"), [("2020-01-10", True), ("2008-08-13", False)])
@pytest.mark.asyncio
async def test_links_of_a_rescue_snapshot_read_but_not_used(release: str, linked: bool) -> None:
    """兜底站读了缓存、没采用 (没有它能补的值): 链接与编号照记; 被身份核对排除的不记. 拿写下的快照再算一遍结果一样."""
    routes = defaultdict(lambda: [SiteName.DMM, SiteName.JAVBUS, SiteName.WAYBACK_DMM])
    own = {"release": "2020-01-10", "runtime": 120, "studio": "甲社", "actors": ["青木一子"]}
    stored = _meta(
        "同じ作品の題名",
        **{**own, "release": release, **({} if linked else {"runtime": 60, "studio": "乙社", "actors": ["白石二子"]})},
        source_url="https://example.invalid/kept",
        external_id="kept-1",
    ).model_dump()
    crawlers = {site: MockCrawler(_meta("同じ作品の題名", **own)) for site in (DMM, BUS)}
    crawlers[WB] = MockCrawler(None)
    cache = {WB: stored}
    for _ in range(2):
        with engine.cache_only_sites([WB]):
            result = await aggregate(
                SearchQuery("ABC-001"), crawlers, routes, cache=cache, rescue_sites=frozenset({WB})
            )
        [report] = [r for r in result.rescue_report if r["site"] == WB]
        if linked:
            assert report["status"] == "unused"  # 读到了快照, 没采用
        assert (WB in result.metadata.source_urls) is linked
        assert (WB in result.metadata.external_ids) is linked
        cache = {**cache, **result.raw, **result.identity_raw}


@pytest.mark.parametrize(("title", "linked"), [("同じ作品の題名", True), ("【AIリマスター版】同じ作品の題名", False)])
@pytest.mark.asyncio
async def test_links_of_a_rescue_snapshot_first_fetched_online(title: str, linked: bool) -> None:
    """库里没有快照、兜底站这次联网才取到且没被采用: 当场就记链接, 之后两次重算结果一样; 重制版的兜底站快照不补记."""
    routes = defaultdict(lambda: [SiteName.DMM, SiteName.JAVBUS, SiteName.WAYBACK_DMM])
    own = {"release": "2020-01-10", "runtime": 120, "studio": "甲社", "actors": ["青木一子"]}
    fetched = _meta(title, **own, source_url="https://example.invalid/kept", external_id="kept-1")
    crawlers = {site: MockCrawler(_meta("同じ作品の題名", **own)) for site in (DMM, BUS)}
    crawlers[WB] = MockCrawler(fetched)
    cache: dict = {}
    seen: list[tuple[bool, bool]] = []
    for offline in ([], [WB], [WB]):
        with engine.cache_only_sites(offline):
            result = await aggregate(
                SearchQuery("ABC-001"), crawlers, routes, cache=cache, rescue_sites=frozenset({WB})
            )
        seen.append((WB in result.metadata.source_urls, WB in result.metadata.external_ids))
        cache = {**cache, **result.raw, **result.identity_raw}
    assert seen == [(linked, linked)] * 3


def test_refetched_snapshot_is_judged_by_this_run_not_by_the_old_mark() -> None:
    """库里旧快照带存疑标记、这次重取通过了核对: 按这次的判定记链接; 这次没取到的仍看旧标记."""
    data = _meta("同じ作品の題名", source_url="https://example.invalid/new", external_id="new-1")
    marked = {"source_url": "https://example.invalid/old", "external_id": "old-1", IDENTITY_MARK: {"state": "disputed"}}
    for fetched, expected in (({WB: data}, {WB: "https://example.invalid/new"}), ({}, {})):
        state = SimpleNamespace(
            excluded=set(),
            held=set(),
            rescue_reports={},
            demoted=set(),
            disputed={},
            anchor_doubted=False,
            deferred=False,
            identity_frozen=False,
            main_sites=set(),
            edition=None,
            fetched=fetched,
            result=SimpleNamespace(source_urls={}, external_ids={}),
        )
        engine._keep_stored_refs(state, {WB: marked})  # type: ignore[arg-type]
        assert state.result.source_urls == expected


def test_adoption_judges_lost_links_by_key_not_by_site() -> None:
    """(fork) 一个站两个语言键, 只有一个被排除: 另一个真丢了仍要留给人."""
    sites = {"r18dev:jp": {"not_aggregated": "identity:excluded"}}
    detail = {"source_urls": {"stored": {"r18dev:jp": "x", "dmm": "y"}, "candidate": {"dmm": "y"}}}
    assert lost_refs(detail, ["source_urls"], sites) == []
    detail["source_urls"]["stored"]["r18dev:zh_cn"] = "z"
    assert lost_refs(detail, ["source_urls"], sites) == ["source_urls"]
    assert lost_refs(detail, ["source_urls"], {"r18dev": {"identity": {"status": "excluded"}}}) == []


@pytest.mark.parametrize(
    ("site_state", "reason", "held"),
    [
        pytest.param({"not_aggregated": "identity:excluded"}, "rescue_unsure", True, id="old-unsure-mark"),
        pytest.param({"not_aggregated": "identity:excluded"}, "rescue_conflict", False, id="old-conflict-mark"),
        pytest.param({"identity": {"status": "excluded", "reason": "rescue_unsure"}}, None, True, id="judged-unsure"),
        pytest.param(
            {"identity": {"status": "excluded", "reason": "rescue_conflict"}},
            "rescue_unsure",
            False,
            id="new-judgement-wins",
        ),
    ],
)
def test_links_of_a_merely_unverified_site_are_held_for_review(
    site_state: dict[str, object], reason: str | None, held: bool
) -> None:
    """(fork, Q558) 只因没核实被排除的站, 删它的链接不自动采用 (PRED-188 的 sougouwiki_film)."""
    detail = {"source_urls": {"stored": {"sougouwiki_film": "x", "dmm": "y"}, "candidate": {"dmm": "y"}}}
    raw = {"sougouwiki_film": {"_identity": {"state": "excluded", "reason": reason}}} if reason else {}
    assert bool(lost_refs(detail, ["source_urls"], {"sougouwiki_film": site_state}, raw)) is held
