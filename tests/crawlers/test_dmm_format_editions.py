"""DMM 蓝光 / 租赁商品 (SNIS-166 / ABP-937 / MUGE-003): 有通常版时不选它们; 只剩它们时标上版次, 聚合降级并去掉标题里的格式标记."""

import json
from unittest.mock import AsyncMock

import pytest

from amane.aggregate.edition_decision import EditionFacts, decide, snapshot_kinds
from amane.aggregate.release_dates import has_reissue_suffix
from amane.crawlers.editions import (
    FORMAT_KINDS,
    REISSUE_SUFFIXES,
    EditionKind,
    cid_edition_kind,
    cid_format_kind,
    marker_kind,
    strip_edition_markers,
    url_format_kind,
)
from amane.crawlers.http import HttpClient
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.crawlers.sites.dmm import DmmCrawler, _same_number_cid

K = EditionKind


def _search_page(*urls: str) -> str:
    return "<script>" + ",".join(f'"detailUrl":{json.dumps(u)}' for u in urls) + "</script>"


@pytest.mark.parametrize(
    ("cid", "url", "kind"),
    [
        ("118abp00937bod", None, K.BLURAY),
        ("118abp00937bodr", None, K.BLURAY),
        ("118abp937r", None, K.RENTAL),
        ("6snis166", "https://www.dmm.co.jp/rental/ppr/-/detail/=/cid=6snis166/", K.RENTAL),
        ("118abp937", "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=118abp937/", None),
        ("1sdde00733v", None, None),
        ("7gvg268so", None, None),
    ],
)
def test_format_kind_of_cid_and_url(cid: str, url: str | None, kind: EditionKind | None) -> None:
    assert cid_format_kind(cid, url) is kind
    assert (url_format_kind(url) is K.RENTAL) == ("/rental/" in (url or ""))


def test_bod_is_a_bluray_not_a_reissue() -> None:
    """ABP-937 的 118abp00937bod 是蓝光 (标题带「（ブルーレイディスク）」), 不在再版后缀表里."""
    assert "bod" not in REISSUE_SUFFIXES
    assert cid_edition_kind("118abp00937bod") is K.BLURAY
    snap = MediaMetadata(
        number="ABP-937", title="タイトル", thumb_urls=["https://x/mono/movie/118abp00937bod/118abp00937bodpl.jpg"]
    )
    assert not has_reissue_suffix("dmm", snap)
    assert snapshot_kinds({"dmm": snap})["dmm"] is K.BLURAY


def test_bluray_title_marker_and_stripping() -> None:
    title = "秘密捜査官の女 巨乳エージェント恥辱の報酬 （ブルーレイディスク）"
    assert marker_kind(title) is K.BLURAY
    assert strip_edition_markers(title) == "秘密捜査官の女 巨乳エージェント恥辱の報酬"
    assert marker_kind("普通のタイトル") is None


def _snap(**kw: object) -> MediaMetadata:
    return MediaMetadata(number="SNIS-166", runtime=120, **kw)  # type: ignore[arg-type]


def test_snis166_bluray_snapshot_is_demoted_against_the_mirror() -> None:
    """蓝光页 (租赁柜台, 标题带蓝光标记) 排在镜像之后: 商品级字段与封面取普通版快照."""
    bluray = _snap(
        title="タイトル （ブルーレイディスク）",
        source_url="https://www.dmm.co.jp/rental/ppr/-/detail/=/cid=6snis166/",
        thumb_urls=["https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/6snis166/6snis166pl.jpg"],
    )
    mirror = _snap(
        title="タイトル", thumb_urls=["https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/snis00166/snis00166pl.jpg"]
    )
    decision = decide({"dmm": bluray, "r18dev:jp": mirror}, EditionFacts())
    assert decision.kinds == {"dmm": K.BLURAY, "r18dev:jp": K.STANDARD}
    assert decision.target is K.STANDARD and decision.demoted == {"dmm"}
    assert K.BLURAY in FORMAT_KINDS and K.RENTAL in FORMAT_KINDS


def test_rental_page_without_suffix_is_detected_by_url() -> None:
    rental = _snap(title="タイトル", source_url="https://www.dmm.co.jp/rental/ppr/-/detail/=/cid=2muge003/")
    assert snapshot_kinds({"dmm": rental})["dmm"] is K.RENTAL


def test_same_number_cid_ignores_zero_padding() -> None:
    exact = DmmCrawler._exact_ids("MUGE-003")
    assert (
        _same_number_cid("muge0003", exact)
        and _same_number_cid("2muge003", exact)
        and _same_number_cid("muge00003", exact)
    )
    assert not _same_number_cid("muge0004", exact) and not _same_number_cid("muge00030", exact)
    assert not _same_number_cid("118abp00937bod", DmmCrawler._exact_ids("ABP-937"))


def test_selection_prefers_plain_over_bluray_and_rental() -> None:
    exact = DmmCrawler._exact_ids("ABP-937")
    plain = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=118abp937/"
    bluray = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=118abp00937bod/"
    rental = "https://www.dmm.co.jp/rental/ppr/-/detail/=/cid=118abp937r/"
    ordered = sorted([rental, bluray, plain], key=lambda u: DmmCrawler._selection_key(u, exact), reverse=True)
    assert ordered[0] == plain


def test_selection_prefers_zero_padded_mono_over_exact_rental() -> None:
    """MUGE-003: 通販 DVD 的 cid 是四位 (muge0003), 租赁页 2muge003 原先因字符串「精确命中」排在它前面."""
    exact = DmmCrawler._exact_ids("MUGE-003")
    rental = "https://www.dmm.co.jp/rental/ppr/-/detail/=/cid=2muge003/"
    mono = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=muge0003/"
    assert DmmCrawler._selection_key(mono, exact) > DmmCrawler._selection_key(rental, exact)


@pytest.mark.asyncio
async def test_search_finds_zero_padded_mono_and_ranks_it_first() -> None:
    client = AsyncMock(spec=HttpClient)
    client.get_html.return_value = _search_page(
        "https://www.dmm.co.jp/rental/ppr/-/detail/=/cid=2muge003/?i3_ref=search&i3_ord=1",
        "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=muge0003/?i3_ref=search&i3_ord=2",
    )
    urls = await DmmCrawler(client)._search_urls(SearchQuery("MUGE-003"))
    assert urls[0].startswith("https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=muge0003/")
    assert len(urls) == 2


@pytest.mark.asyncio
async def test_only_bluray_page_is_labeled_with_its_edition() -> None:
    """SNIS-166: DMM 只剩租赁柜台的蓝光页. 仍然刮它, 但快照标上蓝光版次 (聚合据此降级, 不改第一层原貌)."""
    page = MediaMetadata(number="SNIS-166", title="タイトル （ブルーレイディスク）", runtime=120)
    url = "https://www.dmm.co.jp/rental/ppr/-/detail/=/cid=6snis166/?i3_ref=search&i3_ord=1"
    labeled = DmmCrawler._label_suffix_edition(page, url)
    assert labeled is not None and labeled.edition is not None
    assert labeled.edition.kind is K.BLURAY and labeled.edition.product_id == "6snis166"
    assert labeled.title == page.title
    plain = DmmCrawler._label_suffix_edition(
        MediaMetadata(number="X-1", title="タイトル"), "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=118abp937/"
    )
    assert plain is not None and plain.edition is None


def test_bluray_only_title_loses_the_format_marker_even_when_not_demoted() -> None:
    """只有蓝光页给标题 (别的站都没有): 标题仍去掉「（ブルーレイディスク）」; 版次一致的普通标题不动."""
    from types import SimpleNamespace

    from amane.aggregate.edition_decision import EditionDecision
    from amane.aggregate.engine import _strip_foreign_edition
    from amane.enums import MetadataField

    state = SimpleNamespace(
        edition=EditionDecision(kinds={"dmm": K.BLURAY, "javbus": K.STANDARD}),
        result=SimpleNamespace(title="タイトル （ブルーレイディスク）"),
    )
    _strip_foreign_edition(state, MetadataField.TITLE, "dmm")  # type: ignore[arg-type]
    assert state.result.title == "タイトル"
    state.result.title = "タイトル （ブルーレイディスク）"
    # (fork) Q533: 影片库站快照不算蓝光版次, 文件也不是蓝光版时, 它带的蓝光标记照样去掉; 文件本身是蓝光版时保留
    _strip_foreign_edition(state, MetadataField.TITLE, "javbus")  # type: ignore[arg-type]
    assert state.result.title == "タイトル"
    state.edition = EditionDecision(kinds={"javbus": K.STANDARD}, target=K.BLURAY)
    state.result.title = "タイトル （ブルーレイディスク）"
    _strip_foreign_edition(state, MetadataField.TITLE, "javbus")  # type: ignore[arg-type]
    assert state.result.title == "タイトル （ブルーレイディスク）"


def test_bluray_title_marker_only_counts_on_product_pages() -> None:
    """影片库站 (javlibrary / javdb) 与旧 NFO 的标题带蓝光标记只是标题写法: 不降级, 否则它们的链接会从 source_urls 里丢掉."""
    marked = _snap(title="タイトル （ブルーレイディスク）")
    kinds = snapshot_kinds({"dmm": marked, "javlibrary": marked, "javdb": marked, "local_nfo": marked})
    assert kinds["dmm"] is K.BLURAY
    assert kinds["javlibrary"] is kinds["javdb"] is kinds["local_nfo"] is K.STANDARD


def test_outlet_title_marks_a_reissue_and_is_stripped() -> None:
    """GVG-450: 通販页 7gvg450 的标题带「【アウトレット】」(廉价再发版): 是再版标记, 取标题时整段去掉."""
    assert marker_kind("【アウトレット】タイトル 出演者") is K.REISSUE
    assert strip_edition_markers("【アウトレット】タイトル 出演者") == "タイトル 出演者"
    assert marker_kind("アウトレットモールで会った人妻") is None  # 正文里的词不是商品标注


@pytest.mark.asyncio
async def test_regular_mono_page_goes_before_the_outlet_page() -> None:
    """GVG-450: 13gvg450 (普通版) 与 7gvg450 (封面在 7gvg450so 目录下、标题带「アウトレット」) 都精确同号, 原来靠网址字典序取了廉价版."""
    regular = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=13gvg450/"
    outlet = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=7gvg450/"
    pages = {
        "MONO:13gvg450": MediaMetadata(
            number="GVG-450",
            title="タイトル 西田カリナ",
            thumb_urls=["https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/13gvg450/13gvg450pl.jpg"],
        ),
        "MONO:7gvg450": MediaMetadata(
            number="GVG-450",
            title="【アウトレット】タイトル 西田カリナ",
            thumb_urls=["https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/7gvg450so/7gvg450sopl.jpg"],
        ),
    }
    crawler = DmmCrawler(AsyncMock(spec=HttpClient))
    crawler._scrape_cached = AsyncMock(side_effect=lambda url, options, cache: pages[crawler._cache_key(url)])  # type: ignore[method-assign]
    exact = DmmCrawler._exact_ids("GVG-450")
    assert DmmCrawler._selection_key(outlet, exact) > DmmCrawler._selection_key(
        regular, exact
    )  # 原顺序: 字典序取了廉价版
    ordered = await crawler._regular_before_reissue([outlet, regular], exact, None, {})
    assert ordered == [regular, outlet]
    # 封面在 so 目录下但标题没写标记: 也认 (封面目录带再版后缀而编号本身没有)
    pages["MONO:7gvg450"] = pages["MONO:7gvg450"].model_copy(update={"title": "タイトル 西田カリナ"})
    assert await crawler._regular_before_reissue([outlet, regular], exact, None, {}) == [regular, outlet]
    # 只有一个候选 / 两个都普通: 顺序不变, 不多抓页
    assert await crawler._regular_before_reissue([outlet], exact, None, {}) == [outlet]
    pages["MONO:7gvg450"] = pages["MONO:13gvg450"]
    assert await crawler._regular_before_reissue([outlet, regular], exact, None, {}) == [outlet, regular]
