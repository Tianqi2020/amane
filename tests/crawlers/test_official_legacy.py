"""官网旧版式详情页 (网页存档) 按标签文字解析. 结构照旧页裁出的最小片段, 番号与名字都是编的."""

from unittest.mock import AsyncMock

import pytest

from amane.crawlers.http import HttpClient
from amane.crawlers.sites.official import OfficialCrawler
from amane.crawlers.sites.wayback_official import WaybackOfficialCrawler
from amane.net.errors import FailureReason, SourceError

_URL = "https://www.madonna-av.com/works/detail/zzz001"


def _row(label: str, value: str) -> str:
    return f"<dl><dt>{label}</dt><dd>{value}</dd></dl>"


_MADONNA = (
    '<html><head><meta property="og:title" content="テスト作品"><title>テスト作品 - 公式サイト</title></head><body>'
    '<div class="works-detail-desc-tx"><p>紹介文。</p></div>'
    '<div class="sample"><a href="/contents/works/zzz001/zzz001-pl.jpg"><img src="/contents/works/zzz001/zzz001-ps.jpg"></a>'
    '<a href="/contents/works/zzz001/zzz001-01.jpg"><img src="/contents/works/zzz001/zzz001-01-s.jpg"></a></div>'
    + _row("出演女優", '<ul><li><a href="/actress/detail/1/">山田花子</a></li></ul>')
    + _row("監督", '<ul><li><a href="/works/list/director/2/">鈴木一郎</a></li></ul>')
    + _row("発売日", '<a href="/works/list/date/20120825/">2012年8月25日</a>')
    + _row("レーベル", "<p>----</p>")
    + _row("シリーズ", '<a href="/works/list/series/3/">テスト系列</a>')
    + _row("ジャンル", '<a href="/works/list/genre/4/"><div><p>ドラマ</p></div></a>')
    + _row("収録時間", "<ul><li><span>DVD</span>160分</li><li><span>動画</span>160分</li></ul>")
    + _row("品番", "<ul><li><span>DVD</span>ZZZ001</li><li><span>動画</span>ZZZ00001</li></ul>")
    + '<ul><li><a href="/works/detail/zzz002/"><img src="/contents/works/zzz002/zzz002-ps.jpg"></a></li></ul>'
    "</body></html>"
)


def test_label_based_parsing_of_an_old_layout() -> None:
    meta = OfficialCrawler.parse_detail_page(_MADONNA, _URL)
    assert meta is not None
    assert (meta.number, meta.title, meta.release, meta.runtime) == ("ZZZ001", "テスト作品", "2012-08-25", 160)
    assert [a.name for a in meta.actors] == ["山田花子"]
    assert (meta.directors, meta.series, meta.publisher) == (["鈴木一郎"], "テスト系列", None)
    assert (meta.tags, meta.plot) == (["ドラマ"], "紹介文。")
    assert meta.thumb_urls == ["https://www.madonna-av.com/contents/works/zzz001/zzz001-pl.jpg"]
    assert meta.poster_urls == ["https://www.madonna-av.com/contents/works/zzz001/zzz001-ps.jpg"]
    assert meta.extrafanart == ["https://www.madonna-av.com/contents/works/zzz001/zzz001-01.jpg"]


def test_number_and_runtime_next_to_the_buy_buttons() -> None:
    buy = '<div class="buy-button-info"><p>120分</p><p>品番：{}</p></div>'
    page = (
        '<meta property="og:title" content="テスト作品">'
        + buy.format("ZZZ001")
        + buy.format("ZZZ00001")
        + _row("女優", '<a href="/actress/detail/1/">山田花子</a>')
        + _row("監督", "X2")
    )
    meta = OfficialCrawler.parse_detail_page(page, _URL)
    assert meta is not None
    assert (meta.number, meta.runtime, meta.directors) == ("ZZZ001", 120, ["X2"])


@pytest.mark.parametrize(
    "body",
    [
        # 正文容器里带小标题
        '<div class="works-info-comment"><div><h3>作品コメント</h3></div><p class="works-info-comment-tx">紹介文。</p></div>',
        # 同名块分几处: 第一处是正文, 别处是口号、价格、收录时间
        '<div class="bx-detail"><p class="tx-detail">紹介文。</p></div>'
        '<div class="bx-detail"><p class="tx-detail">テストの味方ハンター</p></div>'
        '<div class="bx-detail"><p class="tx-detail">3,278円(税込)<span>収録時間：240分</span></p></div>',
        # 正文后的站方告示与规格行
        '<div class="works-detail-desc-tx"><p>紹介文。<br>※こちらの作品は発売日を延期いたしました。<br>収録時間：120分<br>2,980円+税</p></div>',
    ],
)
def test_plot_keeps_only_the_body_text(body: str) -> None:
    meta = OfficialCrawler.parse_detail_page(f"<html>{body}{_row('品番', 'ZZZ001')}</html>", _URL)
    assert meta is not None and meta.plot == "紹介文。"


def test_plot_written_in_several_paragraphs_is_kept_whole() -> None:
    body = '<div class="box-detail"><p>一段目。</p><p>二段目。</p></div>'
    meta = OfficialCrawler.parse_detail_page(f"<html>{body}{_row('品番', 'ZZZ001')}</html>", _URL)
    assert meta is not None and meta.plot == "一段目。\n二段目。"


@pytest.mark.parametrize(
    "body",
    [
        _row("品番", "ZZZ002"),  # 别的作品页
        _row("品番", "ZZZ001") + _row("品番", "ZZZ002"),  # 列表页 / 系列页
        _row("シリーズ", "テスト系列"),  # 没有品番
    ],
)
def test_only_a_detail_page_of_this_number_counts(body: str) -> None:
    assert OfficialCrawler.parse_detail_page(f"<html>{body}</html>", _URL) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (_row("品番", "ZZZ001") + _row("品番", "ZZZ002"), FailureReason.PARSE_ERROR),
        (_row("品番", "ZZZ002"), FailureReason.NOT_FOUND),
    ],
)
async def test_archived_page_listing_this_number_but_unparsed_is_a_parse_error(
    body: str, reason: FailureReason
) -> None:
    client = AsyncMock(spec=HttpClient)
    client.web_client = AsyncMock(offline_replay=True)
    client.get_bytes.return_value = f"<html><body>{body}</body></html>".encode()
    with pytest.raises(SourceError) as error:
        await WaybackOfficialCrawler(client)._scrape(f"https://web.archive.org/web/20200101000000id_/{_URL}")
    assert error.value.reason is reason


def test_expand_button_and_placeholder_are_not_values() -> None:
    """「----」加展开按钮的栏是空的; 值本身做成按钮样式的照取."""
    button = '<ul><li>----</li></ul><div class="btn-more detail-toggle-btn"><span>すべての出演女優を見る</span></div>'
    body = (
        _row("女優", button)
        + _row("監督", button)
        + _row("発売日", '<div class="btn-p-wrapper"><p class="btn-p__txt">2020/11/25</p></div>')
        + _row("品番", "ZZZ001")
    )
    meta = OfficialCrawler.parse_detail_page(f"<html>{body}</html>", _URL)
    assert meta is not None
    assert (meta.actors, meta.directors, meta.release) == ([], [], "2020-11-25")
