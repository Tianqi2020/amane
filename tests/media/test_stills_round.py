"""(fork) 下架片剧照兜底的下载层 (``media/stills_round``): 剧照下载结果统计 (触发条件) 与回合里的「首张下不到就弃该站」.

假网络沿用 ``test_archive_still.FakeWeb`` (DMM 占位图重定向 / 404 / 无状态码失败); 图片字节是测试里现生成的.
"""

from pathlib import Path

import pytest

from amane.config import HotSettings, ScrapingConfig
from amane.enums import DownloadableResource
from amane.media import ResourceStore, materialize_images
from amane.media.placeholders import SizePolicy
from amane.media.stills_round import VERDICT_TRANSIENT, ExtrafanartReport, acquire_probe_first, classify
from amane.parsing import ContentType
from tests.media.test_archive_still import FakeWeb, noise_png, pics, web_of

DUGA = [f"https://pic.duga.jp/unsecure/tst/0123/cap/000{n}.jpg" for n in (1, 2, 3)]


async def _report(store: ResourceStore, fake: FakeWeb, urls: dict[str, list[str]], **kw: object) -> ExtrafanartReport:
    report = ExtrafanartReport()
    await store.acquire_extrafanart(urls, list(urls), web_of(fake), size_policy=SizePolicy(), report=report, **kw)  # type: ignore[arg-type]
    return report


class TestClassify:
    def test_values(self) -> None:
        assert classify(Path("/x"), []) == "obtained"
        assert classify(None, ["source_gone"]) == "gone"
        assert classify(None, ["changed_unfetched"]) == "gone"  # 疑似占位 / 太小 / 不是图片
        assert classify(None, ["changed_unfetched", VERDICT_TRANSIENT]) == "transient"
        assert classify(None, []) == "transient"  # 没有结论: 当瞬时失败, 不触发


class TestReport:
    @pytest.mark.asyncio
    async def test_all_placeholder_is_all_gone(self, resource_store: ResourceStore) -> None:
        report = await _report(resource_store, FakeWeb(), {"dmm": [pics("tst00123", n) for n in range(1, 6)]})
        assert report.all_gone
        assert report.obtained == 0
        assert len(report.gone) == 5  # 整站提前停跳过的 3 张也按已下架计

    @pytest.mark.asyncio
    async def test_404_is_all_gone(self, resource_store: ResourceStore) -> None:
        report = await _report(resource_store, FakeWeb(dmm="gone"), {"dmm": [pics("tst00123", 1)]})
        assert report.all_gone

    @pytest.mark.asyncio
    async def test_network_error_does_not_trigger(self, resource_store: ResourceStore) -> None:
        """没有状态码的下载失败 (连接失败 / 超时) 不算已下架."""
        report = await _report(
            resource_store, FakeWeb(dmm="timeout"), {"dmm": [pics("tst00123", 1), pics("tst00123", 2)]}
        )
        assert not report.all_gone
        assert len(report.transient) == 2

    @pytest.mark.asyncio
    async def test_mixed_gone_and_transient_does_not_trigger(self, resource_store: ResourceStore) -> None:
        fake = FakeWeb()
        original = fake.download

        async def download(url: str, dest: Path, **kw: object) -> bool:
            if "jdbstatic" in url:
                return False  # 无状态码: 瞬时失败
            return await original(url, dest, **kw)  # type: ignore[arg-type]

        fake.download = download  # type: ignore[method-assign]
        report = await _report(
            resource_store,
            fake,
            {"dmm": [pics("tst00123", 1)], "javdb": ["https://c0.jdbstatic.com/samples/x_l_1.jpg"]},
        )
        assert report.gone and report.transient and not report.all_gone

    @pytest.mark.asyncio
    async def test_real_image_does_not_trigger(self, resource_store: ResourceStore) -> None:
        fake = FakeWeb()

        async def download(url: str, dest: Path, **_kw: object) -> bool:
            dest.write_bytes(fake.image)
            return True

        fake.download = download  # type: ignore[method-assign]
        report = await _report(resource_store, fake, {"javdb": ["https://c0.jdbstatic.com/samples/x_l_1.jpg"]})
        assert report.obtained == 1 and not report.all_gone

    @pytest.mark.asyncio
    async def test_archive_copy_counts_as_obtained(self, resource_store: ResourceStore) -> None:
        report = await _report(resource_store, FakeWeb(), {"dmm": [pics("rbk00012", 1)]}, archive_fallback=True)
        assert report.archived == 1 and report.obtained == 1 and not report.all_gone

    @pytest.mark.asyncio
    async def test_materialize_returns_report(self, resource_store: ResourceStore, tmp_path: Path) -> None:
        cfg = HotSettings(
            scraping=ScrapingConfig(
                download_resources=[DownloadableResource.extrafanart], extrafanart_archive_fallback=False
            )
        )
        out = await materialize_images(
            [], [], [], resource_store, web_of(FakeWeb()), cfg, tmp_path,
            content_type=ContentType.CENSORED, extrafanart_urls={"dmm": [pics("tst00123", 1)]},
        )  # fmt: skip
        assert out.extrafanart_report is not None and out.extrafanart_report.all_gone
        none = await materialize_images(
            [], [], [], resource_store, web_of(FakeWeb()), cfg, tmp_path, content_type=ContentType.CENSORED
        )
        assert none.extrafanart_report is None  # 没有剧照地址: 不统计, 不会触发


class TestWinnerSiteFirst:
    """剧照像海报一样记下实际下到图的那一组 (Q208): 第一组下不到、换了下一组时, 返回值把该组排到最前, 其余保序."""

    JDB = "https://c0.jdbstatic.com/samples/x_l_1.jpg"

    async def _materialize(
        self, store: ResourceStore, tmp_path: Path, groups: dict[str, list[str]], *, dmm: str = "gone"
    ) -> object:
        fake = FakeWeb(dmm=dmm)
        original = fake.download

        async def download(url: str, dest: Path, **kw: object) -> bool:
            if "jdbstatic" in url:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(fake.image)
                return True
            return await original(url, dest, **kw)  # type: ignore[arg-type]

        fake.download = download  # type: ignore[method-assign]
        cfg = HotSettings(
            scraping=ScrapingConfig(
                download_resources=[DownloadableResource.extrafanart], extrafanart_archive_fallback=False
            )
        )
        return await materialize_images(
            [], [], [], store, web_of(fake), cfg, tmp_path, content_type=ContentType.CENSORED, extrafanart_urls=groups
        )  # fmt: skip

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("groups", "expected"),
        [
            ({"dmm": [pics("tst00123", 1)], "javdb": [JDB]}, ["javdb", "dmm"]),  # 第一组 404, 换了第二组
            ({"dmm": [pics("tst00123", 1)], "javdb": [JDB], "x": ["https://x/1.jpg"]}, ["javdb", "dmm", "x"]),
            ({"javdb": [JDB], "dmm": [pics("tst00123", 1)]}, None),  # 第一组本来就下到了: 不用动
            ({"dmm": [pics("tst00123", 1)]}, None),  # 没有任何一组下到: 保持原样
        ],
    )
    async def test_order(
        self, resource_store: ResourceStore, tmp_path: Path, groups: dict[str, list[str]], expected: list[str] | None
    ) -> None:
        out = await self._materialize(resource_store, tmp_path, groups)
        got = out.extrafanart_urls  # type: ignore[attr-defined]
        assert (list(got) if got is not None else None) == expected
        if got is not None:
            assert all(got[k] == groups[k] for k in got)  # 每组内容不变


class GoneFirstWeb(FakeWeb):
    """duga 风格的地址: ``first_gone`` 时第一张 404, 其余都能下到; 记下请求过的地址."""

    def __init__(self, *, first_gone: bool) -> None:
        super().__init__()
        self.first_gone = first_gone
        self.requested: list[str] = []

    async def download(self, url: str, dest: Path, *, status_out: list[int] | None = None, **_kw: object) -> bool:
        self.requested.append(url)
        if self.first_gone and url == DUGA[0]:
            if status_out is not None:
                status_out.append(404)
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(noise_png(864, 480))
        return True


class TestProbeFirst:
    @pytest.mark.asyncio
    async def test_first_404_drops_the_whole_site(self, resource_store: ResourceStore) -> None:
        fake = GoneFirstWeb(first_gone=True)
        assert await acquire_probe_first(resource_store, DUGA, web_of(fake), size_policy=SizePolicy()) == []
        assert fake.requested == [DUGA[0]]  # 其余不再请求

    @pytest.mark.asyncio
    async def test_first_ok_downloads_the_rest(self, resource_store: ResourceStore) -> None:
        fake = GoneFirstWeb(first_gone=False)
        paths = await acquire_probe_first(resource_store, DUGA, web_of(fake), size_policy=SizePolicy())
        assert len(paths) == 3
        assert sorted(fake.requested) == sorted(DUGA)

    @pytest.mark.asyncio
    async def test_already_downloaded_real_image_is_kept(self, resource_store: ResourceStore) -> None:
        """只补不覆盖: 已下好的真图命中缓存, 不重下也不被换掉."""
        fake = GoneFirstWeb(first_gone=False)
        first = await acquire_probe_first(resource_store, DUGA, web_of(fake), size_policy=SizePolicy())
        fake.requested.clear()
        again = await acquire_probe_first(resource_store, DUGA, web_of(fake), size_policy=SizePolicy())
        assert again == first
        assert fake.requested == []


class TestThrottledRedownload:
    """重下被节流的路径 (本地文件丢了, 上次重下被拒): 上次是瞬时失败 (``detail.download == "failed"``) 要带瞬时标记, 免得误判成已下架触发回合."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("detail", "transient"), [({"download": "failed", "status": None}, True), ({"suspect": "x"}, False)]
    )
    async def test_verdict_marks_transient(
        self, resource_store: ResourceStore, detail: dict[str, object], transient: bool
    ) -> None:
        url = DUGA[0]
        record = await _seed_row(resource_store, url)
        path = resource_store.full_path(record)
        path.unlink()  # 本地文件丢了
        from datetime import UTC, datetime

        await resource_store.patch_meta(
            url,
            set_={
                "remote": {"checked_at": datetime.now(UTC).isoformat(), "check": "changed_unfetched", "detail": detail}
            },
        )
        verdicts: list[str] = []

        got = await resource_store.acquire(
            url, web_of(GoneFirstWeb(first_gone=False)), kind="fanart", verdict_out=verdicts
        )

        assert got is None  # 节流: 不发请求
        assert ("transient" in verdicts) is transient
        assert "changed_unfetched" in verdicts


async def _seed_row(store: ResourceStore, url: str):
    web = GoneFirstWeb(first_gone=False)
    assert await store.acquire(url, web_of(web), kind="fanart") is not None
    record = await store.get_by_url(url)
    assert record is not None
    return record


def test_source_gone_constant_matches_resource_store() -> None:
    from amane.media import resource_store, stills_round

    assert stills_round._SOURCE_GONE == resource_store.CHECK_SOURCE_GONE
