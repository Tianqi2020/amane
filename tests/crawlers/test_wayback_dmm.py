"""网页存档里的 DMM 旧页: cid 网址拼法、旧版表格解析、品番核对、两步取页的请求次数."""

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amane.crawlers import archive
from amane.crawlers.http import HttpClient
from amane.crawlers.models import SearchQuery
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


def _snapshot(timestamp: str = "20190608123456") -> dict:
    return {"archived_snapshots": {"closest": {"available": True, "status": "200", "timestamp": timestamp}}}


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
        web = AsyncMock()
        web.get_json.return_value = _snapshot()
        web.get_bytes.return_value = _page().encode()
        meta = await _crawler(web).fetch(SearchQuery("TST-123"))
        assert meta is not None and meta.title == "朝の散歩と夏の約束"
        assert web.get_json.await_count == 1
        assert web.get_bytes.await_count == 1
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
        web = AsyncMock()
        web.get_json.side_effect = [{"archived_snapshots": {}}, _snapshot("20170101000000")]
        web.get_bytes.return_value = _page().replace("tst00123", "tst123").encode()
        meta = await _crawler(web).fetch(SearchQuery("TST-123"))
        assert meta is not None and meta.number == "TST-123"
        assert web.get_json.await_count == 2
        assert web.get_bytes.await_count == 1
        assert web.get_bytes.call_args.args[0].endswith(f"id_/{MONO}")

    @pytest.mark.asyncio
    async def test_no_snapshot_means_no_page_request(self) -> None:
        web = AsyncMock()
        web.get_json.return_value = {"archived_snapshots": {}}
        # 存档里没有快照 = 站内查无此片: NOT_FOUND (引擎不把它记成失败站).
        with pytest.raises(SourceError) as info:
            await _crawler(web).fetch(SearchQuery("TST-123"))
        assert info.value.reason is FailureReason.NOT_FOUND
        assert web.get_json.await_count == 2  # 每部最多两次可用性查询
        web.get_bytes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_euc_jp_page_is_decoded(self) -> None:
        web = AsyncMock()
        web.get_json.return_value = _snapshot()
        body = _page().split("-->", 1)[1]  # 文件头的说明注释含简体字, 不属于页面
        web.get_bytes.return_value = body.replace('<meta charset="UTF-8">', '<meta charset="EUC-JP">').encode("euc_jp")
        meta = await _crawler(web).fetch(SearchQuery("TST-123"))
        assert meta is not None and meta.title == "朝の散歩と夏の約束"


@pytest.mark.asyncio
async def test_m3_archived_detail_page_is_captured_but_the_lookup_is_not() -> None:
    """M3: ``get_bytes`` 取回的存档页是详情页, 要进截取器; 前面的可用性查询 (get_json) 属搜索阶段, 不进."""
    from amane.crawlers.http import collect_details

    web = AsyncMock()
    web.get_json.return_value = _snapshot()
    web.get_bytes.return_value = _page().encode()
    with collect_details() as capture:
        assert await _crawler(web).fetch(SearchQuery("TST-123")) is not None
    assert [(p.method, p.url, p.http_status, p.body) for p in capture.pages] == [
        ("GET", f"https://web.archive.org/web/20190608123456id_/{DIGITAL}", 200, _page().encode())
    ]
