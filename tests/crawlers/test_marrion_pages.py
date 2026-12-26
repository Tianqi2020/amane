"""MARRION / unfinished 作品页: 网址拼法与认法、两种版式的解析与品番核对.

页面样例按两站的真实版式手写, 文字全是占位内容.
"""

import pytest

from amane.crawlers.sites.marrion_pages import (
    lists_number,
    marrion_urls,
    page_number,
    parse_marrion_page,
    parse_unfinished_page,
    unfinished_url,
)

MARRION_URL = "http://marrion-av.com:80/products/mcp/mmus001/index.html"
UNFINISHED_URL = "https://unfinished-av.com/products/urkk_113.html"


def _info(*extra: str, number: str = "MMUS-001", date: str = "DVD発売日：2016年8月1日") -> str:
    rows = [
        "監督：監督太郎 (Kantoku Taro)",
        "\t  出演：試験花子 (Hanako Shiken)・試験桃子／試験 春子",
        "収録時間：135min. ",
        "DVD価格：￥2,980+tax",
        *extra,
        f" 品番：{number}",
        date,
    ]
    return "<p>" + "<br />\n".join(rows) + "</p>"


def marrion_page(info: str | None = None, *, info_first: bool = False, label: str = "テストレーベル") -> str:
    """一份 MARRION 作品页; ``info_first`` 是信息段在作品コメント前面的旧版式."""
    info = _info() if info is None else info
    comment = """<h3 class="comment">【作品コメント】</h3>
<p>散歩の一日を追った作品。<br />二行目の紹介。</p>
<p>&nbsp;</p>
<p class="txt">三段目の紹介。</p>
<p>1.朝の散歩</p>
<p>2.昼の散歩</p>
<p>特典映像</p>"""
    profile = """<p class="txt">試験花子さんプロフィール<br />身長：160cm<br />プロフィールの続き</p>"""
    spec = f"{info}\n{comment}" if info_first else f"{comment}\n{info}"
    label_image = f'<p class="label"><img src="../../../img/common/label.jpg" alt="{label}" /></p>' if label else ""
    return f"""<html><head><title>テスト作品 (MMKZ-999):公式サイト</title></head><body>
<div id="naviBlock"><h1 class="mcp">テスト作品　散歩の一日 (MMUS-001)</h1>{label_image}</div>
<div id="detail">
<div id="package"><a class="highslide" href="../../../img/products/mcp/mmus_001/package_l.jpg"><img src="s.jpg" /></a></div>
<div id="spec">{spec}
{profile}
<h3 class="price">DVD販売</h3>
<p>購入の案内</p>
</div></div></body></html>"""


def unfinished_page(*, number: str = "URKK-113", date: str = "発売日：2025/5/13", block: str = "infoBlockWide") -> str:
    return f"""<html><body><div class="contents" id="productsInfo">
<h1>テスト作品 お手伝いの一日 [URKK-113]</h1>
<div class="imgLeftBlock"><a class="highslide" href="../img/products/urkk/113/img_main_l.jpg"><img src="m.jpg" /></a></div>
<div class="{block} clearFix">
<dl><dt>テスト作品<br />税抜価格3,180円</dt><dd>紹介の一行目。<br />
紹介の二行目。</dd></dl>
<ul class="dataBlock">
<li>{date}</li>
<li>収録時間：144分</li>
<li>商品番号：{number}</li>
<li>メディア：DVD</li>
</ul></div>
<div class="set"><h3>販売のお知らせ</h3><p>出演者の下着の案内</p></div>
<div class="captureBlock"><dl><dt>注意：</dt><dd>画像の説明</dd></dl></div>
</div></body></html>"""


class TestUrls:
    def test_marrion_one_url_per_directory(self) -> None:
        assert marrion_urls("MMUS-060") == ["https://marrion-av.com/products/mcp/mmus060/"]
        assert marrion_urls("mmus60") == ["https://marrion-av.com/products/mcp/mmus060/"]
        assert marrion_urls("123MMNA-007") == [
            f"https://marrion-av.com/products/{directory}/mmna007/"
            for directory in ("nantomo", "hipmonster", "hakainomegami")
        ]
        assert marrion_urls("SSIS-001") == []
        assert marrion_urls("no number") == []

    def test_unfinished_url(self) -> None:
        assert unfinished_url("URKK-113") == UNFINISHED_URL
        assert unfinished_url("uncp10") == "https://unfinished-av.com/products/uncp_010.html"
        assert unfinished_url("no number") is None

    @pytest.mark.parametrize(
        ("url", "number"),
        [
            ("http://marrion-av.com/products/mcp/mmus060/", "MMUS-060"),
            ("https://marrion-av.com/products/mcp/mmus060", "MMUS-060"),
            (MARRION_URL, "MMUS-001"),
            (UNFINISHED_URL, "URKK-113"),
            ("http://unfinished-av.com:80/products/urvrsp_100.html", "URVRSP-100"),
            ("http://marrion-av.com/products/mcp/mmus060/detail.html", None),
            ("http://marrion-av.com/products/mcp/mmus060/review/", None),
            ("http://marrion-av.com/products/bf/index.html", None),
            ("http://unfinished-av.com/products/index.html", None),
            ("https://example.invalid/products/mcp/mmus060/", None),
        ],
    )
    def test_page_number(self, url: str, number: str | None) -> None:
        assert page_number(url) == number


class TestMarrion:
    @pytest.mark.parametrize("info_first", [False, True])
    def test_fields(self, info_first: bool) -> None:
        meta = parse_marrion_page(marrion_page(info_first=info_first), MARRION_URL)
        assert meta is not None
        assert meta.number == "MMUS-001"
        assert meta.title == "テスト作品　散歩の一日".replace("　", " ")
        assert [a.name for a in meta.actors] == ["試験花子", "試験桃子", "試験春子"]
        assert meta.directors == ["監督太郎"]
        assert meta.studio == "MARRION"
        assert meta.publisher == "テストレーベル"
        assert (meta.release, meta.release_physical, meta.release_digital) == ("2016-08-01", "2016-08-01", None)
        assert meta.runtime == 135
        assert meta.plot == "散歩の一日を追った作品。\n二行目の紹介。\n三段目の紹介。"
        assert meta.thumb_urls == ["http://marrion-av.com:80/img/products/mcp/mmus_001/package_l.jpg"]
        assert meta.extrafanart == []
        assert meta.source_url == MARRION_URL

    def test_digital_release_and_no_label(self) -> None:
        page = marrion_page(_info(date="配信開始日：2017年12月15日"), label="")
        meta = parse_marrion_page(page, "https://marrion-av.com/products/mcp/mmus001/")
        assert meta is not None
        assert (meta.release, meta.release_physical, meta.release_digital) == ("2017-12-15", None, "2017-12-15")
        assert meta.publisher is None

    def test_rejected_pages(self) -> None:
        assert parse_marrion_page(marrion_page(), "https://marrion-av.com/products/mcp/mmus002/") is None
        assert parse_marrion_page(marrion_page("<p>監督：監督太郎</p>"), MARRION_URL) is None
        assert parse_marrion_page(marrion_page().replace("テスト作品　散歩の一日 (MMUS-001)", ""), MARRION_URL) is None
        assert parse_marrion_page("<html><body>404</body></html>", MARRION_URL) is None


class TestUnfinished:
    @pytest.mark.parametrize("block", ["infoBlock", "infoBlockWide"])
    def test_fields(self, block: str) -> None:
        meta = parse_unfinished_page(unfinished_page(block=block), UNFINISHED_URL)
        assert meta is not None
        assert meta.number == "URKK-113"
        assert meta.title == "テスト作品 お手伝いの一日"
        assert meta.actors == []
        assert meta.studio == "unfinished"
        assert meta.publisher is None
        assert (meta.release, meta.release_physical, meta.release_digital) == ("2025-05-13", "2025-05-13", None)
        assert meta.runtime == 144
        assert meta.plot == "紹介の一行目。\n紹介の二行目。"
        assert meta.thumb_urls == ["https://unfinished-av.com/img/products/urkk/113/img_main_l.jpg"]
        assert meta.extrafanart == []

    def test_digital_release(self) -> None:
        meta = parse_unfinished_page(unfinished_page(date="配信開始日：2021/7/8"), UNFINISHED_URL)
        assert meta is not None
        assert (meta.release, meta.release_physical, meta.release_digital) == ("2021-07-08", None, "2021-07-08")

    def test_rejected_pages(self) -> None:
        assert parse_unfinished_page(unfinished_page(number="URKK-114"), UNFINISHED_URL) is None
        assert parse_unfinished_page(unfinished_page(number=""), UNFINISHED_URL) is None
        assert parse_unfinished_page("<html><body>404</body></html>", UNFINISHED_URL) is None


def test_lists_number_reads_the_product_number_in_any_layout() -> None:
    assert lists_number(marrion_page(), MARRION_URL)
    assert lists_number(unfinished_page(), UNFINISHED_URL)
    assert lists_number("<html><body><table><td>品番： MMUS-001</td></table></body></html>", MARRION_URL)
    assert not lists_number(unfinished_page(number="URKK-114"), UNFINISHED_URL)
    assert not lists_number("<html><body>404</body></html>", MARRION_URL)


def test_marrion_comment_heading_without_a_class() -> None:
    """更早的页面「作品コメント」标题不带 ``class``."""
    page = marrion_page().replace('<h3 class="comment">', "<h3>")
    meta = parse_marrion_page(page, MARRION_URL)
    assert meta is not None and meta.plot == "散歩の一日を追った作品。\n二行目の紹介。\n三段目の紹介。"
