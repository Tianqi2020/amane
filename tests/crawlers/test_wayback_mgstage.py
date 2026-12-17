"""网页存档里的 MGS 旧页: CDX 挑快照 (只要 HTTP 200 且够大的)、年龄确认页 / 跳转按「没有内容」处理、前缀路由、请求次数."""

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amane.crawlers import archive
from amane.crawlers.http import HttpClient
from amane.crawlers.models import SearchQuery
from amane.crawlers.sites.wayback_mgstage import WaybackMgstageCrawler, mgs_detail_url
from amane.net.errors import FailureReason, SourceError
from amane.parsing.file_info import ContentType
from amane.plugins.models import SourceTrait

FIXTURES = Path(__file__).parent / "fixtures"
URL = "https://www.mgstage.com/product/product_detail/ABP-999/"
CDX = (
    "20170516114321 200 2419\n"  # 年龄确认页
    "20170918015304 200 17765\n"
    "20171002055733 200 17973\n"
    "20180206033719 200 2421\n"
)


@pytest.fixture(autouse=True)
def _no_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(archive, "ARCHIVE_MIN_INTERVAL", 0.0)


def _page() -> bytes:
    return (FIXTURES / "wayback_mgstage_min.html").read_bytes()


def _crawler(web: AsyncMock) -> WaybackMgstageCrawler:
    return WaybackMgstageCrawler(client=HttpClient(web=web))


class TestCdx:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            (CDX, ["20171002055733", "20170918015304"]),  # 只留 200 且够大的, 新的在前
            ("20170212212413 302 385\n20170212212413 200 2419\n", []),  # 302 与年龄确认页都不算
            ("", []),
            ("乱码\n20170918015304 200 abc\n20170918015304 200\n", []),  # 行格式不对跳过
            ("2017091801530 200 99999\n", []),  # 时间戳不足 14 位
        ],
    )
    def test_parse_cdx(self, text: str, expected: list[str]) -> None:
        assert [s.timestamp for s in archive.parse_cdx(text)] == expected


class TestUrls:
    @pytest.mark.parametrize(
        ("number", "expected"),
        [
            ("ABP-999", URL),
            (" abp-999 ", URL),
            ("DUMMYX-1", None),  # 厂牌前缀不归 MGS
            ("ABP999", None),  # 拆不出站内写法
            ("没有番号", None),
        ],
    )
    def test_detail_url(self, number: str, expected: str | None) -> None:
        assert mgs_detail_url(number) == expected


class TestCrawler:
    def test_profile_is_a_rescue_source_that_only_fills_runtime(self) -> None:
        profile = WaybackMgstageCrawler.profile()
        assert SourceTrait.RESCUE in profile.traits
        assert profile.base_url == "https://web.archive.org"
        assert profile.rescue_fields is not None
        assert {str(f) for f in profile.rescue_fields} == {"runtime"}

    def test_accepts_only_mgs_prefix_and_censored(self) -> None:
        crawler = _crawler(AsyncMock())
        assert crawler.accepts(SearchQuery("ABP-999"))
        assert crawler.accepts(SearchQuery("ABP-999", content_type=ContentType.CENSORED))
        assert not crawler.accepts(SearchQuery("ABP-999", content_type=ContentType.UNCENSORED))
        assert not crawler.accepts(SearchQuery("DUMMYX-1"))  # 不属于 MGS 的片不去存档

    @pytest.mark.asyncio
    async def test_takes_runtime_from_newest_real_snapshot(self) -> None:
        web = AsyncMock()
        web.get_bytes.side_effect = [CDX.encode(), _page()]
        meta = await _crawler(web).fetch(SearchQuery("ABP-999"))
        assert meta is not None
        assert meta.runtime == 260
        assert meta.number == "ABP-999"
        assert web.get_bytes.await_count == 2  # 1 次 CDX + 1 次取页
        assert web.get_bytes.call_args.args[0] == f"https://web.archive.org/web/20171002055733id_/{URL}"
        # 来源快照带存档时间戳; 原网址在 archive.original_url, 已下架的原页不当外部 ID.
        assert meta.archive is not None
        assert meta.archive.archived_at == "2017-10-02T05:57:33Z"
        assert meta.archive.original_url == URL
        assert meta.external_id is None

    @pytest.mark.asyncio
    async def test_only_age_gates_and_redirects_means_no_page_request(self) -> None:
        web = AsyncMock()
        web.get_bytes.return_value = b"20170212212413 302 385\n20170516114321 200 2419\n"
        with pytest.raises(SourceError) as info:
            await _crawler(web).fetch(SearchQuery("ABP-999"))
        assert info.value.reason is FailureReason.NOT_FOUND  # 没有内容, 不是请求失败
        assert web.get_bytes.await_count == 1  # 只查了 CDX, 一个字节的页面都没取

    @pytest.mark.asyncio
    async def test_age_gate_page_is_no_content_not_a_failure(self) -> None:
        web = AsyncMock()
        gate = (FIXTURES / "wayback_mgstage_age_gate.html").read_bytes()
        web.get_bytes.side_effect = [CDX.encode(), gate, gate]  # 两份合格快照都解析不出
        with pytest.raises(SourceError) as info:
            await _crawler(web).fetch(SearchQuery("ABP-999"))
        assert info.value.reason is FailureReason.NOT_FOUND

    @pytest.mark.asyncio
    async def test_falls_back_to_older_snapshot_when_newest_is_unparsable(self) -> None:
        web = AsyncMock()
        gate = (FIXTURES / "wayback_mgstage_age_gate.html").read_bytes()
        web.get_bytes.side_effect = [CDX.encode(), gate, _page()]
        meta = await _crawler(web).fetch(SearchQuery("ABP-999"))
        assert meta is not None and meta.runtime == 260
        assert meta.archive is not None and meta.archive.archived_at == "2017-09-18T01:53:04Z"  # 第二新的一份
        assert web.get_bytes.await_count == 3

    @pytest.mark.asyncio
    async def test_tries_at_most_three_snapshots(self) -> None:
        web = AsyncMock()
        many = "".join(f"2017091{i}015304 200 17765\n" for i in range(1, 6))
        gate = (FIXTURES / "wayback_mgstage_age_gate.html").read_bytes()
        web.get_bytes.side_effect = [many.encode(), gate, gate, gate, gate, gate]
        with pytest.raises(SourceError) as info:
            await _crawler(web).fetch(SearchQuery("ABP-999"))
        assert info.value.reason is FailureReason.NOT_FOUND
        assert web.get_bytes.await_count == 4  # 1 次 CDX + 最多 3 次取页

    @pytest.mark.asyncio
    async def test_page_of_another_number_is_rejected(self) -> None:
        web = AsyncMock()
        other = _page().replace(b"ABP-999</td>", b"ABP-998</td>")
        web.get_bytes.side_effect = [CDX.encode(), other, other]
        with pytest.raises(SourceError) as info:
            await _crawler(web).fetch(SearchQuery("ABP-999"))
        assert info.value.reason is FailureReason.NOT_FOUND
