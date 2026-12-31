"""网页存档里的 DMM 旧页: cid 网址拼法、旧版表格解析、品番核对、两步取页的请求次数."""

from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest

from amane.crawlers import archive
from amane.crawlers.http import HttpClient
from amane.crawlers.models import SearchQuery
from amane.crawlers.r18dev import R18Database
from amane.crawlers.sites.dmm import DmmCrawler
from amane.crawlers.sites.wayback_dmm import WaybackDmmCrawler, parse_archived_dmm
from amane.net.errors import FailureReason, SourceError
from amane.parsing.file_info import ContentType
from amane.plugins.models import SourceTrait

FIXTURE = Path(__file__).parent / "fixtures" / "wayback_dmm_digital_min.html"
DIGITAL = "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=tst00123/"
MONO = "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=tst123/"


@pytest.fixture(autouse=True)
def _no_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(archive, "ARCHIVE_MIN_INTERVAL", 0.0)


def _page() -> str:
    return FIXTURE.read_text(encoding="utf-8")


def _web(page: bytes = b"", cdx: list[str] | None = None) -> AsyncMock:
    """CDX 查询答一行 (``cdx`` 给出每次查询的应答), 其余网址答 ``page``."""
    answers = None if cdx is None else iter(cdx)
    web = AsyncMock()

    async def get_bytes(url: str, **_: object) -> bytes:
        if url.startswith(archive.CDX_ENDPOINT):
            return (_row("20190608123456") if answers is None else next(answers)).encode()
        return page

    web.get_bytes.side_effect = get_bytes
    return web


def _row(timestamp: str) -> str:
    return f"{timestamp} 200 20000\n"


def _crawler(web: AsyncMock) -> WaybackDmmCrawler:
    return WaybackDmmCrawler(client=HttpClient(web=web))


class TestUrls:
    @pytest.mark.parametrize(
        ("number", "expected"),
        [
            ("TST-123", [DIGITAL, MONO]),
            ("tst123", [DIGITAL, MONO]),
            ("TST-00123", [DIGITAL, MONO]),
            (
                "TST-1",
                [
                    "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=tst00001/",
                    "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=tst001/",
                ],
            ),
            (
                "TST-12345",
                [
                    "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=tst12345/",
                    "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=tst12345/",
                ],
            ),
            (
                "SSIS-0834",
                [
                    "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=ssis00834/",
                    "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=ssis834/",
                ],
            ),
            ("没有番号", []),
        ],
    )
    def test_archive_urls(self, number: str, expected: list[str]) -> None:
        assert DmmCrawler.archive_urls(number) == expected

    def test_matches_the_search_cid_rule(self) -> None:
        # 与现有爬虫的检索同一口径: 配信 cid 是 exact_ids 里的五位零填充形态.
        for number in ("TST-123", "ABC-7", "XYZ-00045"):
            digital = DmmCrawler.archive_urls(number)[0]
            cid = digital.split("cid=")[1].rstrip("/")
            assert cid in DmmCrawler._exact_ids(number)


class TestParse:
    def test_fields(self) -> None:
        meta = parse_archived_dmm(_page(), DIGITAL)
        assert meta is not None
        assert meta.number == "TST-123"
        assert meta.title == "朝の散歩と夏の約束"
        assert [a.name for a in meta.actors] == ["試験花子"]  # 名字入库前已去空白
        assert meta.directors == ["監督 太郎"]
        assert meta.studio == "テストメーカー"
        assert meta.publisher == "テストレーベル"
        assert meta.series is None  # 「----」是占位
        assert meta.tags == ["ドラマ", "独占配信", "ハイビジョン"]
        assert meta.runtime == 148
        # 配信開始日与商品発売日分开, release 取实体日.
        assert meta.release_digital == "2018-08-16"
        assert meta.release_physical == "2018-08-19"
        assert meta.release == "2018-08-19"
        assert meta.plot is not None
        assert meta.plot.startswith("朝の散歩で出会った")
        assert "配信方法" not in meta.plot
        assert meta.source_url == DIGITAL

    def test_images(self) -> None:
        meta = parse_archived_dmm(_page(), DIGITAL)
        assert meta is not None
        assert meta.thumb_urls[-1] == "https://pics.dmm.co.jp/digital/video/tst00123/tst00123pl.jpg"
        # pics 的 ps 是 147x200 小预览图, 不当海报候选
        assert meta.poster_urls == ["https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/tst00123/tst00123ps.jpg"]
        assert meta.extrafanart == [
            "https://pics.dmm.co.jp/digital/video/tst00123/tst00123jp-1.jpg",
            "https://pics.dmm.co.jp/digital/video/tst00123/tst00123jp-2.jpg",
        ]

    def test_mono_page_labels(self) -> None:
        page = _page().replace("商品発売日", "発売日").replace("配信開始日", "対応開始")
        meta = parse_archived_dmm(page, MONO.replace("tst123", "tst00123"))
        assert meta is not None
        assert meta.release_physical == "2018-08-19"
        assert meta.release_digital is None

    @pytest.mark.parametrize(
        ("block", "expected"),
        [
            # 配信页: 简介是 div 的直属文本, 免责声明 p.tx10 不算
            (None, "朝の散歩で出会った二人の、夏の一日を描いたテスト用のあらすじです。二行目のあらすじもあります。"),
            # 通販 DVD 旧页: 简介包在没闭合的 p.mg-b20 里
            (
                '<div class="mg-b20 lh4">\n<p class="mg-b20">旧版のあらすじ。<br>続きの一文。\n</div>',
                "旧版のあらすじ。\n続きの一文。",
            ),
            # 通販页: 取货说明、特典信息框、购买链接与正文套在同一块里, 只取正文
            (
                '<div class="mg-b20 lh4">\n<p class="mg-b20">\n通販ページの本文。<br>\n<br>\n'
                '<a href="https://www.dmm.co.jp/mono/book/-/list/=/article=actress/id=1/">'
                "★アダルトブック「写真集」の商品ご購入はこちらから★</a>\n"
                '<div class="mg-b20 tx12">「コンビニ受取」対象商品です。<a href="/mono/top/cvs_pickup/">詳しくはこちら</a>をご覧ください。</div>\n'
                '<div class="mg-t20 lh4 mg-b12">\n<div class="mg-b20 d-boxother">\n'
                '<div class="d-ttlnote"><span>特典・セット商品情報</span></div>\nキャンペーン実施中<br>\n'
                "※期間中でも、特典がなくなり次第終了となります。\n</div>\n</div>\n</div>",
                "通販ページの本文。",
            ),
            # 只有免责声明 / 空 div: 没有简介
            ('<div class="mg-b20 lh4"><p class="mg-t6 tx10">※ 注意書き</p></div>', None),
            ('<div class="mg-b20 lh4">\n</div>', None),
            # 2005–2006 年的通販页: 没有 div.mg-b20.lh4, 简介在跨三列的 td.text 里 (属性写法 vAlign / colSpan)
            (
                '<table><tr><td vAlign="top" colSpan="3" height="10"><img src="/images/spacer.gif"></td></tr>'
                '<tr><td class="text" vAlign="top" colSpan="3">古い通販ページのあらすじ。</td></tr></table>',
                "古い通販ページのあらすじ。",
            ),
            # 跨三列的 td 不是 text 类 / td.text 不跨三列: 不当简介
            ('<table><tr><td class="text2" colSpan="3">別の欄</td><td class="text">一列だけ</td></tr></table>', None),
        ],
    )
    def test_plot_layouts(self, block: str | None, expected: str | None) -> None:
        page = _page()
        if block is not None:
            start = page.index('<div class="mg-b20 lh4">')
            page = page[:start] + block + page[page.index("</div>", start) + len("</div>") :]
        meta = parse_archived_dmm(page, DIGITAL)
        assert meta is not None
        assert meta.plot == expected

    def test_2006_mono_layout(self) -> None:
        # 2005–2006 年的通販页: 没有 h1 / class=nw, 作品名在 <title> 方括号里, 简介在 td.text 里.
        page = (FIXTURE.parent / "wayback_dmm_mono_2006_min.html").read_text(encoding="utf-8")
        meta = parse_archived_dmm(page, MONO)
        assert meta is not None
        assert meta.number == "TST-123"
        assert meta.title == "夏の約束−\u3000海辺の一日"  # 末尾的出演者名去掉
        assert [a.name for a in meta.actors] == ["試験花子"]
        assert (meta.release, meta.release_physical, meta.runtime) == ("2005-09-07", "2005-09-07", 120)
        assert (meta.studio, meta.publisher, meta.series) == ("テストメーカー", "テストレーベル", "夏の約束")
        assert meta.tags == ["ドラマ", "単体作品"]
        assert meta.plot == "海辺の町で過ごす夏の一日を描いた、テスト用の古い通販ページのあらすじです。"
        # 封面只取本作的小图 (侧栏别片的 oth001 不取), ps 换成 pl 当封面
        assert all("oth001" not in url for url in [*meta.thumb_urls, *meta.poster_urls])
        assert any(url.endswith("/tst123/tst123pl.jpg") for url in meta.thumb_urls)

    @pytest.mark.parametrize(
        ("title_tag", "expected"),
        [
            ("DMM アダルト : [夏の約束　試験花子] DVD", "夏の約束"),
            ("DMM アダルト : [夏の約束 試験花子] DVD", "夏の約束"),
            # 末尾不是出演者 / 没有空格隔开: 原样
            ("DMM アダルト : [夏の約束　別人] DVD", "夏の約束　別人"),
            ("DMM アダルト : [夏の約束試験花子] DVD", "夏の約束試験花子"),
            # 不是这种写法的 <title>: 没有标题, 页面不收
            ("年齢認証", None),
        ],
    )
    def test_2006_title_from_title_tag(self, title_tag: str, expected: str | None) -> None:
        page = (FIXTURE.parent / "wayback_dmm_mono_2006_min.html").read_text(encoding="utf-8")
        start, end = page.index("<title>"), page.index("</title>")
        meta = parse_archived_dmm(page[: start + len("<title>")] + title_tag + page[end:], MONO)
        assert (meta.title if meta is not None else None) == expected

    def test_cid_mismatch_is_rejected(self) -> None:
        assert parse_archived_dmm(_page(), "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=tst00124/") is None

    def test_page_without_product_number_is_rejected(self) -> None:
        # 存档的 200 也可能是年龄确认页等别的页面.
        assert parse_archived_dmm("<html><body><h1>年齢認証</h1></body></html>", DIGITAL) is None
        assert parse_archived_dmm(_page().replace("品番", "型番"), DIGITAL) is None


class TestCrawler:
    def test_profile_is_a_rescue_source_on_archive_hosts(self) -> None:
        profile = WaybackDmmCrawler.profile()
        assert SourceTrait.RESCUE in profile.traits
        assert profile.base_url == "https://web.archive.org"
        assert "https://archive.org" in profile.urls

    def test_accepts_only_censored_or_untyped(self) -> None:
        crawler = _crawler(AsyncMock())
        assert crawler.accepts(SearchQuery("TST-123"))
        assert crawler.accepts(SearchQuery("TST-123", content_type=ContentType.CENSORED))
        assert not crawler.accepts(SearchQuery("TST-123", content_type=ContentType.UNCENSORED))
        assert not crawler.accepts(SearchQuery("TST-123", content_type=ContentType.FC2))
        assert not crawler.accepts(SearchQuery("no number"))

    @pytest.mark.asyncio
    async def test_digital_snapshot_costs_one_lookup_and_one_fetch(self) -> None:
        web = _web(_page().encode())
        meta = await _crawler(web).fetch(SearchQuery("TST-123"))
        assert meta is not None and meta.title == "朝の散歩と夏の約束"
        assert web.get_bytes.await_count == 2  # 一次查询 + 一次取页
        assert web.get_bytes.call_args.args[0] == f"https://web.archive.org/web/20190608123456id_/{DIGITAL}"
        # 存档页网址 (原站已下架, 点原网址打不开) 与存档时间随结果一起记下; 原网址在 archive.original_url.
        assert meta.source_url == f"https://web.archive.org/web/20190608123456/{DIGITAL}"
        assert meta.archive is not None
        assert meta.archive.model_dump() == {
            "service": "wayback",
            "url": f"https://web.archive.org/web/20190608123456/{DIGITAL}",
            "original_url": DIGITAL,
            "archived_at": "2019-06-08T12:34:56Z",
        }

    @pytest.mark.asyncio
    async def test_falls_back_to_mono_page_after_two_lookups(self) -> None:
        web = _web(_page().replace("tst00123", "tst123").encode(), ["", _row("20170101000000")])
        meta = await _crawler(web).fetch(SearchQuery("TST-123"))
        assert meta is not None and meta.number == "TST-123"
        assert web.get_bytes.await_count == 3  # 两次查询 + 一次取页
        assert web.get_bytes.call_args.args[0].endswith(f"id_/{MONO}")

    @pytest.mark.asyncio
    async def test_no_snapshot_means_no_page_request(self) -> None:
        web = _web(cdx=["", ""])
        # 存档里没有快照 = 站内查无此片: NOT_FOUND (引擎不把它记成失败站).
        with pytest.raises(SourceError) as info:
            await _crawler(web).fetch(SearchQuery("TST-123"))
        assert info.value.reason is FailureReason.NOT_FOUND
        assert web.get_bytes.await_count == 2  # 两次查询, 没有取页

    @pytest.mark.asyncio
    async def test_useless_digital_snapshots_fall_through_to_the_mono_page(self) -> None:
        age = b"<html><head><title>age check</title></head></html>"
        web = AsyncMock()
        web.get_bytes.side_effect = [
            _row("20190101000000").encode(),
            age,
            _row("20170101000000").encode(),
            _page().replace("tst00123", "tst123").encode(),
        ]
        meta = await _crawler(web).fetch(SearchQuery("TST-123"))
        assert meta is not None and meta.source_url == f"https://web.archive.org/web/20170101000000/{MONO}"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("rows", "expected_urls"),
        [
            # 镜像有配信与通販行: 两个网址都用镜像的 cid (店铺前缀推不出来)
            (
                [
                    {"content_id": "55t2800530", "service_code": "digital"},
                    {"content_id": "55t28530", "service_code": "mono"},
                    {"content_id": "55t2800530r", "service_code": "digital"},  # 较晚的再发行不用
                ],
                [
                    "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=55t2800530/",
                    "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=55t28530/",
                ],
            ),
            # 只有配信行: 通販页仍按番号推导
            (
                [{"content_id": "55t2800530", "service_code": "digital"}],
                [
                    "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=55t2800530/",
                    "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=t28530/",
                ],
            ),
            # 镜像没有这部 (或未配置): 全按番号推导
            (
                [],
                [
                    "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=t2800530/",
                    "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=t28530/",
                ],
            ),
        ],
    )
    async def test_lookup_urls_prefer_mirror_cids(
        self, monkeypatch: pytest.MonkeyPatch, rows: list[dict], expected_urls: list[str]
    ) -> None:
        web = _web(cdx=["", ""])
        crawler = _crawler(web)
        monkeypatch.setattr(crawler, "_mirror_rows", AsyncMock(return_value=rows))
        with pytest.raises(SourceError):
            await crawler.fetch(SearchQuery("T28-530"))
        looked_up = [parse_qs(urlsplit(call.args[0]).query)["url"][0] for call in web.get_bytes.await_args_list]
        assert looked_up == expected_urls  # 仍是每部最多两次查询

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("mirror", "expected_number"),
        [
            # 网址 cid 是镜像里这个番号的行: 结果记成查询番号
            ([{"content_id": "55t2800530", "service_code": "digital"}], "T28-530"),
            # 镜像没有对应关系: 保留页面品番拆出的写法, 不硬改
            ([], "T-2800530"),
        ],
    )
    async def test_store_prefixed_cid_number_follows_mirror(
        self, monkeypatch: pytest.MonkeyPatch, mirror: list[dict], expected_number: str
    ) -> None:
        web = _web(_page().replace("tst00123", "55t2800530").encode())
        crawler = _crawler(web)
        rows = mirror or [{"content_id": "55t2800530", "service_code": "digital"}]
        lookups = AsyncMock(side_effect=[rows, mirror])  # 第一次定网址, 第二次核对番号
        monkeypatch.setattr(crawler, "_mirror_rows", lookups)
        meta = await crawler.fetch(SearchQuery("T28-530"))
        assert meta is not None and meta.number == expected_number

    @pytest.mark.asyncio
    async def test_mirror_failure_falls_back_to_guessed_urls(self) -> None:
        @asynccontextmanager
        async def broken_session():
            raise RuntimeError("db down")
            yield

        database = MagicMock(spec=R18Database)
        database.session.side_effect = broken_session
        crawler = WaybackDmmCrawler(client=HttpClient(web=AsyncMock()), r18_db=database)
        assert await crawler._archive_urls("TST-123") == [DIGITAL, MONO]
        assert await crawler._archive_urls("没有番号") == []

    @pytest.mark.asyncio
    async def test_euc_jp_page_is_decoded(self) -> None:
        body = _page().split("-->", 1)[1]  # 文件头的说明注释含简体字, 不属于页面
        web = _web(body.replace('<meta charset="UTF-8">', '<meta charset="EUC-JP">').encode("euc_jp"))
        meta = await _crawler(web).fetch(SearchQuery("TST-123"))
        assert meta is not None and meta.title == "朝の散歩と夏の約束"


@pytest.mark.asyncio
async def test_m3_archived_detail_page_is_captured_but_the_lookup_is_not() -> None:
    """M3: ``get_bytes`` 取回的存档页是详情页, 要进截取器; 前面的 CDX 查询属搜索阶段, 不进."""
    from amane.crawlers.http import collect_details

    web = _web(_page().encode())
    with collect_details() as capture:
        assert await _crawler(web).fetch(SearchQuery("TST-123")) is not None
    assert [(p.method, p.url, p.http_status, p.body) for p in capture.pages] == [
        ("GET", f"https://web.archive.org/web/20190608123456id_/{DIGITAL}", 200, _page().encode())
    ]
