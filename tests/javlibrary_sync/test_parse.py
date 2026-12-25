"""列表页 / 详情页 / 检索页解析: 用真实页面存档 (``fixtures/``) 与按存档改出的变体."""

import pytest

from amane.crawlers.models import MediaMetadata
from amane.crawlers.sites.javlibrary import JavLibraryCrawler
from amane.javlibrary_sync.codes import number_key, video_code_from_url
from amane.javlibrary_sync.parse import (
    DetailState,
    NotAListPage,
    NotASearchPage,
    SearchHit,
    number_from_title,
    parse_detail_state,
    parse_list_page,
    parse_search_result,
)
from tests.javlibrary_sync.conftest import load_fixture


def test_wanted_list_page_fixture() -> None:
    page = parse_list_page(load_fixture("wanted.html"))

    assert len(page.entries) == 20
    assert (page.entries[0].number, page.entries[0].video_code) == ("SVCAO-020", "javmeyiyzi")
    assert page.entries[2].number == "ADN-711"
    assert page.total == 456
    assert page.last_page == 23
    assert len({e.video_code for e in page.entries}) == 20


def test_watched_list_page_single_page_without_pager() -> None:
    page = parse_list_page(load_fixture("watched.html"))

    assert [(e.number, e.video_code) for e in page.entries] == [("AKDLD-099", "javmenzczq")]
    assert (page.total, page.last_page) == (1, 1)


def test_empty_list_page_is_valid() -> None:
    page = parse_list_page(load_fixture("owned.html"))

    assert page.entries == ()
    assert (page.total, page.last_page) == (0, 1)


_LOGIN_PAGE = (
    "<html><head><title>登入 - JAVLibrary</title></head><body><table>"
    '<tr><td><input type="text" id="userid" class="txtbx_id"/></td></tr>'
    '<tr><td><input type="password" id="password" class="txtbx_id"/></td></tr></table></body></html>'
)


@pytest.mark.parametrize(
    ("html", "logged_out"),
    [
        (_LOGIN_PAGE, True),
        ("<html><body>Just a moment...</body></html>", False),
        ("", False),
        (load_fixture("detail.html"), False),
    ],
    ids=["login-page", "challenge-like", "empty", "detail-page"],
)
def test_non_list_pages_are_rejected_with_login_flag(html: str, logged_out: bool) -> None:
    with pytest.raises(NotAListPage) as raised:
        parse_list_page(html)
    assert raised.value.logged_out is logged_out


def test_list_rows_without_number_or_code_are_dropped() -> None:
    html = (
        '<div class="boxtitle">我想要的影片: 3</div><table class="videotextlist">'
        '<tr><td class="title"><a href="./javok1.html" title="ABC-001 标题">x</a></td></tr>'
        '<tr><td class="title"><a href="./nothing.php" title="ABC-002 标题">x</a></td></tr>'
        '<tr><td class="title"><a href="./javok3.html" title=""></a></td></tr></table>'
    )
    page = parse_list_page(html)

    assert [(e.number, e.video_code) for e in page.entries] == [("ABC-001", "javok1")]
    assert page.total == 3


def test_detail_fixture_state_and_ids() -> None:
    state = parse_detail_state(load_fixture("detail.html"))

    assert state == DetailState(
        video_code="javmembxy4", ajax_id="585446", number="SSIS-961", subscribed=False, watched=False, owned=False
    )


@pytest.mark.parametrize(
    ("on", "expected"),
    [
        ("subscribed", (True, False, False)),
        ("watched", (False, True, False)),
        ("owned", (False, False, True)),
    ],
)
def test_detail_state_reads_the_visible_dark_button(on: str, expected: tuple[bool, bool, bool]) -> None:
    html = load_fixture("detail.html")
    marker = f'<span id="{on}" class="favoritetype"><button type="button" class="smalldarkbutton hidden"'
    assert marker in html
    html = html.replace(marker, marker.replace("smalldarkbutton hidden", "smalldarkbutton"))

    state = parse_detail_state(html)

    assert state is not None
    assert (state.subscribed, state.watched, state.owned) == expected


def test_detail_state_none_for_other_pages_and_missing_ajax_id() -> None:
    assert parse_detail_state("<html><body>nope</body></html>") is None
    stripped = load_fixture("detail.html").replace('var $ajaxid = "585446";', "")
    state = parse_detail_state(stripped)
    assert state is not None and state.ajax_id is None


def test_search_result_unique_hit_is_detail_page_and_checks_number() -> None:
    html = load_fixture("detail.html")

    assert parse_search_result(html, "SSIS-961").detail is not None
    # 相近番号也会被站点重定向到详情页: 番号对不上不能采用
    assert parse_search_result(html, "SSIS-96") == SearchHit()


def test_search_result_list_picks_exact_number_only() -> None:
    html = (
        '<div class="video"><a href="./?v=javaaa" title="ABC-1234 别的片"></a></div>'
        '<div class="video"><a href="./?v=javbbb" title="ABC-123 要找的片"></a></div>'
    )

    assert parse_search_result(html, "abc-123") == SearchHit(video_code="javbbb")
    assert parse_search_result(html, "ZZZ-999") == SearchHit()


def test_search_result_without_hits_is_not_found_but_an_unknown_page_is_an_error() -> None:
    empty = '<div class="videothumblist"><div class="videos"></div></div><p><em>搜寻没有结果。</em></p>'

    assert parse_search_result(empty, "ABC-123") == SearchHit()
    for page in ("", "<html><body>Internal Error</body></html>"):
        with pytest.raises(NotASearchPage):
            parse_search_result(page, "ABC-123")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("./javmeyiyzi.html", "javmeyiyzi"),
        ("/cn/javmembxy4.html", "javmembxy4"),
        ("https://www.javlibrary.com/cn/?v=javmembxy4", "javmembxy4"),
        ("./?v=javx&page=2", "javx"),
        ("//www.javlibrary.com/cn/javmembxy4.html#top", "javmembxy4"),
        ("./vl_genre.php?g=abcd", None),
        ("", None),
    ],
)
def test_video_code_from_url(url: str, expected: str | None) -> None:
    assert video_code_from_url(url) == expected


@pytest.mark.parametrize(
    ("title", "number"),
    [("SVCAO-020 催淫ミスト", "SVCAO-020"), ("  X-1  ", "X-1"), ("", "")],
)
def test_number_from_title_and_key(title: str, number: str) -> None:
    assert number_from_title(title) == number
    assert number_key(" ssis-961 ") == "SSIS-961"


class _Client:
    def __init__(self, page: str) -> None:
        self._page = page

    async def get_html(self, url: str) -> str:
        return self._page


@pytest.mark.asyncio
async def test_crawler_records_ajax_id_in_raw_snapshot_without_touching_other_fields() -> None:
    page = load_fixture("detail.html")
    crawler = JavLibraryCrawler(_Client(page))  # type: ignore[arg-type]

    meta = await crawler._scrape("https://www.javlibrary.com/cn/?v=javmembxy4")

    assert isinstance(meta, MediaMetadata)
    assert meta.ajax_id == "585446"
    assert meta.number == "SSIS-961"
    # 没有该脚本 (被拦截页 / 改版) 时只是没有这个值, 其余照常
    stripped = JavLibraryCrawler(_Client(page.replace('var $ajaxid = "585446";', "")))  # type: ignore[arg-type]
    other = await stripped._scrape("https://www.javlibrary.com/cn/?v=javmembxy4")
    assert other is not None and other.ajax_id is None and other.number == "SSIS-961"
