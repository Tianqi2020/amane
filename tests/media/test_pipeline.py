"""测试刮削期资源管线 materialize_images (选源/裁剪/就地超分)."""

from typing import TYPE_CHECKING, Any, cast

import pytest
from PIL import Image

from amane.config import HotSettings, ScrapingConfig, SrConfig
from amane.enums import DownloadableResource
from amane.media import CropRotation, ResourceStore, UpscaleOutcome, manual_crop_image, materialize_images
from amane.media import pipeline as pipeline_mod
from amane.parsing import ContentType

if TYPE_CHECKING:
    from pathlib import Path

    from amane.net.http import WebClient


class FakeClient:
    """伪 WebClient: download 按 url 写出预设尺寸的图片 (或视频占位); fail 集合内 URL 下载失败."""

    def __init__(
        self,
        sizes: dict[str, tuple[int, int]],
        fail: set[str] | None = None,
        orientations: dict[str, int] | None = None,
    ):
        self._sizes = sizes
        self.fail = fail or set()
        self.orientations = orientations or {}
        self.downloaded: list[str] = []

    async def head_info(self, url: str, **kwargs):
        return None  # 不支持核对: 记 unverifiable

    async def download(self, url: str, dest: Path, **kwargs) -> bool:
        self.downloaded.append(url)
        if url in self.fail:
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        size = self._sizes.get(url)
        if size is None:
            dest.write_bytes(b"video-bytes")  # trailer 等非图
            return True
        img = Image.new("RGB", size, "blue")
        orientation = self.orientations.get(url)
        if orientation is None:
            img.save(dest)
        else:
            exif = img.getexif()
            exif[274] = orientation
            img.save(dest, exif=exif)
        return True


@pytest.mark.asyncio
async def test_poster_cropped_when_candidate_small(resource_store: ResourceStore, tmp_path: Path):
    """poster 候选偏矮 → 从 thumb 按配置 poster_ratio 靠右裁, 不用候选长宽比."""
    client = FakeClient(
        {
            "https://s/t.jpg": (800, 538),
            "https://s/p.jpg": (300, 420),  # b/h=0.78 < 0.9 → 裁; 候选比 ≈0.714 ≠ 配置 0.7
        }
    )
    cfg = HotSettings()  # sr.enabled 默认 False; poster_ratio 默认 0.7
    out = await materialize_images(
        ["https://s/p.jpg"],
        ["https://s/t.jpg"],
        [],
        resource_store,
        cast("WebClient", client),
        cfg,
        tmp_path,
        content_type=ContentType.CENSORED,
    )
    assert out.thumb_urls == ["https://s/t.jpg"]  # 外部列表原样
    assert len(out.poster_urls) == 1
    assert out.poster_urls[0].startswith(pipeline_mod.RESOURCE_URL_PREFIX)  # 内部派生
    # 派生 args 为配置比例, 非候选 300/420
    url_hash = out.poster_urls[0].rsplit("/", 1)[-1]
    got = await resource_store.get_by_url_hash(url_hash)
    assert got is not None
    crop_res, crop_path = got
    assert crop_res.meta is not None
    assert crop_res.meta.get("args") == "0.7000"
    poster = Image.open(crop_path)
    assert poster.size == (376, 538)  # int(538 * 0.7), 非 int(538 * 300/420)=384


@pytest.mark.asyncio
async def test_poster_candidate_taller_later_in_priority_wins(resource_store: ResourceStore, tmp_path: Path):
    """首位候选偏矮时按优先级继续找: 字段优先级只决定尝试顺序, 不保证首位就是够高的那张.

    封面 1000x706, 阈值 0.5: 首位的 300x300 偏矮 (0.42), 第二位的 422x600 (0.85) 才够高.
    """
    client = FakeClient(
        {
            "https://s/t.jpg": (1000, 706),
            "https://s/p1.jpg": (300, 300),
            "https://s/p2.jpg": (422, 600),
        }
    )
    cfg = HotSettings(scraping=ScrapingConfig(field_priority={}, poster_crop_skip_ratio=0.5))

    out = await materialize_images(
        ["https://s/p1.jpg", "https://s/p2.jpg"],
        ["https://s/t.jpg"],
        [],
        resource_store,
        cast("WebClient", client),
        cfg,
        tmp_path,
        content_type=ContentType.CENSORED,
    )

    assert out.poster_urls == ["https://s/p2.jpg", "https://s/p1.jpg"]  # 够高的那张前置, 没有退回裁切


@pytest.mark.asyncio
async def test_poster_candidates_all_short_still_crop(resource_store: ResourceStore, tmp_path: Path):
    """全部候选都偏矮时照旧裁切封面; 逐个比过一遍不等于总能挑出一张."""
    client = FakeClient(
        {
            "https://s/t.jpg": (1000, 706),
            "https://s/p1.jpg": (300, 300),
            "https://s/p2.jpg": (300, 340),
        }
    )
    cfg = HotSettings(scraping=ScrapingConfig(field_priority={}, poster_crop_skip_ratio=0.5))

    out = await materialize_images(
        ["https://s/p1.jpg", "https://s/p2.jpg"],
        ["https://s/t.jpg"],
        [],
        resource_store,
        cast("WebClient", client),
        cfg,
        tmp_path,
        content_type=ContentType.CENSORED,
    )

    assert len(out.poster_urls) == 1
    assert out.poster_urls[0].startswith(pipeline_mod.RESOURCE_URL_PREFIX)


@pytest.mark.asyncio
async def test_poster_external_when_candidate_tall(resource_store: ResourceStore, tmp_path: Path):
    """poster 候选够高 → 不裁剪, poster 记外部 URL."""
    client = FakeClient(
        {
            "https://s/t.jpg": (800, 538),
            "https://s/p.jpg": (379, 538),  # b/h=1.0 ≥ 0.9 → 不裁
        }
    )
    out = await materialize_images(
        ["https://s/p.jpg"],
        ["https://s/t.jpg"],
        [],
        resource_store,
        cast("WebClient", client),
        HotSettings(),
        tmp_path,
        content_type=ContentType.CENSORED,
    )
    assert out.poster_urls == ["https://s/p.jpg"]  # 外部列表原样


@pytest.mark.asyncio
async def test_no_poster_source_crops_from_thumb(resource_store: ResourceStore, tmp_path: Path):
    """无 poster 候选 → 从 thumb 裁剪 (内部 URL)."""
    client = FakeClient({"https://s/t.jpg": (800, 538)})
    out = await materialize_images(
        [],
        ["https://s/t.jpg"],
        [],
        resource_store,
        cast("WebClient", client),
        HotSettings(),
        tmp_path,
        content_type=ContentType.CENSORED,
    )
    assert len(out.poster_urls) == 1
    assert out.poster_urls[0].startswith(pipeline_mod.RESOURCE_URL_PREFIX)


@pytest.mark.parametrize(
    ("content_type", "expect_crop", "desc"),
    [
        (ContentType.CENSORED, True, "有码"),
        (ContentType.UNCENSORED, True, "无码"),
        (ContentType.WESTERN, False, "欧美"),
        (ContentType.FC2, False, "FC2"),
    ],
)
@pytest.mark.asyncio
async def test_poster_crop_gated_by_content_type(
    resource_store: ResourceStore,
    tmp_path: Path,
    content_type: ContentType,
    expect_crop: bool,
    desc: str,
):
    """只对允许的类型裁切; 不允许时也不为裁切临时下载 thumb."""
    cfg = HotSettings(scraping=ScrapingConfig(download_resources=[DownloadableResource.poster]))
    client = FakeClient({"https://s/t.jpg": (800, 538)})
    out = await materialize_images(
        [],
        ["https://s/t.jpg"],
        [],
        resource_store,
        cast("WebClient", client),
        cfg,
        tmp_path,
        content_type=content_type,
    )
    if expect_crop:
        assert len(out.poster_urls) == 1, desc
        assert out.poster_urls[0].startswith(pipeline_mod.RESOURCE_URL_PREFIX), desc
        assert "https://s/t.jpg" in client.downloaded, desc
    else:
        assert out.poster_urls == [], desc
        assert "https://s/t.jpg" not in client.downloaded, desc


@pytest.mark.asyncio
async def test_trailer_downloaded_external_url(resource_store: ResourceStore, tmp_path: Path):
    client = FakeClient({"https://s/t.jpg": (800, 538)})
    settings = HotSettings()
    settings.scraping.download_resources.append(DownloadableResource.trailer)
    out = await materialize_images(
        [],
        ["https://s/t.jpg"],
        ["https://s/trailer.mp4"],
        resource_store,
        cast("WebClient", client),
        settings,
        tmp_path,
        content_type=ContentType.CENSORED,
    )
    assert out.trailer_urls == ["https://s/trailer.mp4"]
    assert "https://s/trailer.mp4" in client.downloaded  # 已下载到本地


@pytest.mark.asyncio
async def test_empty_sources(resource_store: ResourceStore, tmp_path: Path):
    out = await materialize_images(
        [],
        [],
        [],
        resource_store,
        cast("WebClient", FakeClient({})),
        HotSettings(),
        tmp_path,
        content_type=ContentType.CENSORED,
    )
    assert out.poster_urls == []
    assert out.thumb_urls == []
    assert out.trailer_urls == []


async def _upscale_2x(store: ResourceStore, locator: str) -> None:
    """模拟批量超分任务对一份资源的就地放大 (2x, 记 sr 标记)."""
    record = await store.get_by_url(locator)
    assert record is not None

    async def producer(src: Path, out: Path) -> bool:
        with Image.open(src) as img:
            Image.new("RGB", (img.width * 2, img.height * 2), "green").save(out)
        return True

    assert await store.upscale_in_place(record, {"scale": 2}, producer) is UpscaleOutcome.UPSCALED


@pytest.mark.asyncio
async def test_scrape_never_upscales(resource_store: ResourceStore, tmp_path: Path):
    """刮削主流程不再超分: 即使 sr.enabled, 低质图也原样落盘, 不打 sr 标记 (由 poster_upscale 任务补做)."""
    client = FakeClient({"https://s/t.jpg": (800, 538), "https://s/p.jpg": (400, 600)})
    cfg = HotSettings(sr=SrConfig(enabled=True))
    out = await materialize_images(
        ["https://s/p.jpg"],
        ["https://s/t.jpg"],
        [],
        resource_store,
        cast("WebClient", client),
        cfg,
        tmp_path,
        content_type=ContentType.CENSORED,
    )
    assert out.thumb_urls == ["https://s/t.jpg"]
    for url, size in (("https://s/t.jpg", (800, 538)), ("https://s/p.jpg", (400, 600))):
        record = await resource_store.get_by_url(url)
        assert record is not None and "sr" not in record.meta
        assert Image.open(resource_store.full_path(record)).size == size
    assert not hasattr(pipeline_mod, "run_SR")


@pytest.mark.asyncio
async def test_posters_cached_after_upscale_still_skip_crop(resource_store: ResourceStore, tmp_path: Path):
    """缓存回来的已超分封面仍按超分前的尺寸判定, 判据不能只在首次刮削成立.

    封面 1000x706 会被超分 (最长边 < 1200), 海报 700x1200 不会. 第二轮起封面在盘上已是
    2000x1412, 若只量盘上那份, 1200/1412 ≈ 0.85 会被判成偏矮而裁切.
    """
    client = FakeClient({"https://s/t.jpg": (1000, 706), "https://s/p.jpg": (700, 1200)})
    cfg = HotSettings(
        sr=SrConfig(enabled=True),
        scraping=ScrapingConfig(field_priority={}, poster_crop_skip_ratio=0.9),
    )

    for rnd in range(2):
        if rnd == 1:
            await _upscale_2x(resource_store, "https://s/t.jpg")  # 两轮之间任务把封面放大
        out = await materialize_images(
            ["https://s/p.jpg"],
            ["https://s/t.jpg"],
            [],
            resource_store,
            cast("WebClient", client),
            cfg,
            tmp_path,
            content_type=ContentType.CENSORED,
        )
        assert out.poster_urls == ["https://s/p.jpg"]  # 两轮都保留来源海报

    thumb = await resource_store.get_by_url("https://s/t.jpg")
    assert thumb is not None and thumb.meta is not None
    assert thumb.meta["sr"]["scale"] == 2  # 判裁切据它从盘上尺寸除回


@pytest.mark.asyncio
async def test_short_poster_cached_after_upscale_still_crops(resource_store: ResourceStore, tmp_path: Path):
    """候选已被超分并缓存时仍按超分前的尺寸判矮: 盘上放大版会让它冒充够高而漏裁.

    首轮没有封面, 候选 400x600 走到「不裁」分支被超分成 800x1200 并缓存. 次轮来了一张
    1300x900 的封面 (最长边 ≥ 1200, 不超分): 判据若量盘上那份, 1200/900 ≈ 1.33 判成够高,
    而来源比例 600/900 ≈ 0.67 本该裁切.
    """
    client = FakeClient({"https://s/t.jpg": (1300, 900), "https://s/p.jpg": (400, 600)})
    cfg = HotSettings(
        sr=SrConfig(enabled=True),
        scraping=ScrapingConfig(field_priority={}, poster_crop_skip_ratio=0.9),
    )

    # 首轮无封面: 无判据可依, 候选原样保留并被超分.
    await materialize_images(
        ["https://s/p.jpg"],
        [],
        [],
        resource_store,
        cast("WebClient", client),
        cfg,
        tmp_path,
        content_type=ContentType.CENSORED,
    )
    await _upscale_2x(resource_store, "https://s/p.jpg")
    poster = await resource_store.get_by_url("https://s/p.jpg")
    assert poster is not None and poster.meta is not None
    assert poster.meta["sr"]["scale"] == 2
    assert Image.open(resource_store.full_path(poster)).size == (400, 600)  # 盘上仍是原图, 成品另存
    product = resource_store.sr_path(poster)
    assert product is not None and Image.open(product).size == (800, 1200)

    # 次轮封面到位, 候选命中缓存: 判据须用来源比例而不是盘上放大版.
    out = await materialize_images(
        ["https://s/p.jpg"],
        ["https://s/t.jpg"],
        [],
        resource_store,
        cast("WebClient", client),
        cfg,
        tmp_path,
        content_type=ContentType.CENSORED,
    )
    assert len(out.poster_urls) == 1
    assert out.poster_urls[0].startswith(pipeline_mod.RESOURCE_URL_PREFIX)  # 从封面裁, 没有留下放大版候选


@pytest.mark.asyncio
async def test_download_resources_extrafanart_only_skips_thumb(resource_store: ResourceStore, tmp_path: Path):
    """只选剧照时不下载 thumb: 兜底 acquire 的 thumb 只服务于裁切, 而裁切要 poster 一起参与."""
    from amane.config import DownloadableResource

    client = FakeClient({"https://s/t.jpg": (800, 538), "https://s/p.jpg": (400, 600)})
    cfg = HotSettings(scraping=ScrapingConfig(download_resources=[DownloadableResource.extrafanart], field_priority={}))

    await materialize_images(
        ["https://s/p.jpg"],
        ["https://s/t.jpg"],
        [],
        resource_store,
        cast("WebClient", client),
        cfg,
        tmp_path,
        content_type=ContentType.CENSORED,
    )

    assert client.downloaded == []
    assert await resource_store.get_by_url("https://s/t.jpg") is None


@pytest.mark.asyncio
async def test_download_resources_gates_acquire(resource_store: ResourceStore, tmp_path: Path):
    """未选中的类型不写入 Resource."""
    from amane.config import DownloadableResource, ScrapingConfig

    client = FakeClient(
        {
            "https://s/t.jpg": (800, 538),
            "https://s/p.jpg": (400, 600),
            "https://s/trailer.mp4": (1, 1),
        }
    )
    cfg = HotSettings(scraping=ScrapingConfig(download_resources=[DownloadableResource.thumb], field_priority={}))
    await materialize_images(
        ["https://s/p.jpg"],
        ["https://s/t.jpg"],
        ["https://s/trailer.mp4"],
        resource_store,
        cast("WebClient", client),
        cfg,
        tmp_path,
        content_type=ContentType.CENSORED,
        extrafanart_urls={"javdb": ["https://s/e1.jpg"]},
    )
    assert await resource_store.get_by_url("https://s/t.jpg") is not None
    assert await resource_store.get_by_url("https://s/p.jpg") is None
    assert await resource_store.get_by_url("https://s/trailer.mp4") is None
    assert "https://s/t.jpg" in client.downloaded
    assert "https://s/p.jpg" not in client.downloaded
    assert "https://s/trailer.mp4" not in client.downloaded


@pytest.mark.asyncio
async def test_redundant_candidate_not_downloaded(resource_store: ResourceStore, tmp_path: Path):
    """首选候选成功即停: 同一张图的后续地址不下载, 只在元数据里留作回退."""
    client = FakeClient(sizes={"https://s/hi.jpg": (800, 538), "https://s/std.jpg": (800, 538)})
    out = await materialize_images(
        ["https://s/hi.jpg", "https://s/std.jpg"],
        [],
        [],
        resource_store,
        cast("WebClient", client),
        HotSettings(),
        tmp_path,
        content_type=ContentType.CENSORED,
    )
    assert out.poster_urls == ["https://s/hi.jpg", "https://s/std.jpg"]
    assert client.downloaded == ["https://s/hi.jpg"]
    assert await resource_store.get_by_url("https://s/std.jpg") is None


@pytest.mark.asyncio
async def test_poster_reordered_when_first_url_dead(resource_store: ResourceStore, tmp_path: Path):
    """poster 首位 URL 下载失败 → 成功者前置 (无 thumb 不触发裁剪)."""
    client = FakeClient(sizes={"https://s/live.jpg": (400, 600)}, fail={"https://s/dead.jpg"})
    out = await materialize_images(
        ["https://s/dead.jpg", "https://s/live.jpg"],
        [],
        [],
        resource_store,
        cast("WebClient", client),
        HotSettings(),
        tmp_path,
        content_type=ContentType.CENSORED,
    )
    assert out.poster_urls == ["https://s/live.jpg", "https://s/dead.jpg"]
    assert "https://s/dead.jpg" in client.downloaded  # 死 URL 仍尝试下载


@pytest.mark.asyncio
async def test_thumb_trailer_reordered_when_first_dead(resource_store: ResourceStore, tmp_path: Path):
    """thumb/trailer 首位 URL 下载失败 → 成功者前置."""
    client = FakeClient(sizes={"https://s/live.jpg": (800, 538)}, fail={"https://s/dead.jpg", "https://s/dead.mp4"})
    settings = HotSettings()
    settings.scraping.download_resources.append(DownloadableResource.trailer)
    out = await materialize_images(
        [],
        ["https://s/dead.jpg", "https://s/live.jpg"],
        ["https://s/dead.mp4", "https://s/trailer.mp4"],
        resource_store,
        cast("WebClient", client),
        settings,
        tmp_path,
        content_type=ContentType.CENSORED,
    )
    assert out.thumb_urls == ["https://s/live.jpg", "https://s/dead.jpg"]
    assert out.trailer_urls == ["https://s/trailer.mp4", "https://s/dead.mp4"]


@pytest.mark.asyncio
async def test_manual_crop_image_external_source(resource_store: ResourceStore, tmp_path: Path):
    client = FakeClient({"https://s/a.jpg": (800, 538)})

    url = await manual_crop_image(
        "https://s/a.jpg",
        (0, 0, 400, 538),
        resource_store,
        cast("WebClient", client),
        HotSettings(),
        tmp_path,
        subject="头像",
    )

    assert url.startswith(pipeline_mod.RESOURCE_URL_PREFIX)
    got = await resource_store.get_by_url_hash(url.rsplit("/", 1)[-1])
    assert got is not None
    record, path = got
    assert record.meta == {"op": "crop", "src": "https://s/a.jpg", "args": "box:0,0,400,538"}
    assert Image.open(path).size == (400, 538)


@pytest.mark.asyncio
async def test_manual_crop_image_rotation_records_args_and_dims(resource_store: ResourceStore, tmp_path: Path):
    """旋转后按互换的宽高校验并裁切; 派生键带角度, 与不转的结果分开."""
    client = FakeClient({"https://s/a.jpg": (800, 538)})
    common = (resource_store, cast("WebClient", client), HotSettings(), tmp_path)

    rotated = await manual_crop_image("https://s/a.jpg", (0, 0, 538, 538), *common, subject="封面图", rotation=90)
    got = await resource_store.get_by_url_hash(rotated.rsplit("/", 1)[-1])
    assert got is not None
    record, path = got
    assert record.meta == {"op": "crop", "src": "https://s/a.jpg", "args": "box:0,0,538,538:r90"}
    assert Image.open(path).size == (538, 538)

    plain = await manual_crop_image("https://s/a.jpg", (0, 0, 538, 538), *common, subject="封面图")
    assert plain != rotated
    again = await manual_crop_image("https://s/a.jpg", (0, 0, 538, 538), *common, subject="封面图", rotation=90)
    assert again == rotated  # 同角度同框命中缓存


@pytest.mark.asyncio
async def test_manual_crop_image_exif_source_uses_oriented_size(resource_store: ResourceStore, tmp_path: Path):
    """方向 6 的源图 (400x300) 按转正后 300x400 校验与裁切."""
    client = FakeClient({"https://s/o6.jpg": (400, 300)}, orientations={"https://s/o6.jpg": 6})
    args = (resource_store, cast("WebClient", client), HotSettings(), tmp_path)

    url = await manual_crop_image("https://s/o6.jpg", (0, 0, 300, 400), *args, subject="头像")
    got = await resource_store.get_by_url_hash(url.rsplit("/", 1)[-1])
    assert got is not None
    record, path = got
    assert record.meta == {"op": "crop", "src": "https://s/o6.jpg", "args": "box:0,0,300,400"}
    assert Image.open(path).size == (300, 400)

    with pytest.raises(ValueError, match="裁切区域无效"):
        await manual_crop_image("https://s/o6.jpg", (0, 0, 400, 300), *args, subject="头像")


@pytest.mark.asyncio
async def test_manual_crop_image_internal_source_records_locator(resource_store: ResourceStore, tmp_path: Path):
    async def producer(dest: Path) -> bool:
        Image.new("RGB", (400, 538), "blue").save(dest)
        return True

    seed = await resource_store.acquire_derived("https://s/orig.jpg", "crop", "box:0,0,400,538", producer)
    assert seed is not None
    internal = f"{pipeline_mod.RESOURCE_URL_PREFIX}/{ResourceStore.url_hash(seed.url)}"

    class _ExplodingClient:
        async def download(self, url: str, dest: Path, **kwargs: object) -> bool:
            raise AssertionError("内部源不应触网")

    url = await manual_crop_image(
        internal,
        (0, 0, 200, 269),
        resource_store,
        cast("WebClient", _ExplodingClient()),
        HotSettings(),
        tmp_path,
        subject="头像",
    )

    got = await resource_store.get_by_url_hash(url.rsplit("/", 1)[-1])
    assert got is not None
    record, path = got
    assert record.meta is not None
    assert record.meta["src"] == seed.url  # 底层 locator, 而非内部 URL
    assert Image.open(path).size == (200, 269)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_url", "box", "rotation", "message"),
    [
        ("https://s/missing.jpg", (0, 0, 10, 10), 0, "无法获取头像"),
        ("data:image/png;base64,AAAA", (0, 0, 10, 10), 0, "无法获取头像"),
        ("https://s/video.mp4", (0, 0, 10, 10), 0, "头像无法读取"),
        ("https://s/a.jpg", (10, 0, 5, 10), 0, "裁切区域无效"),
        ("https://s/a.jpg", (0, 0, 800, 538), 90, "裁切区域无效"),
    ],
)
async def test_manual_crop_image_invalid_inputs(
    resource_store: ResourceStore,
    tmp_path: Path,
    source_url: str,
    box: tuple[int, int, int, int],
    rotation: CropRotation,
    message: str,
):
    client = FakeClient({"https://s/a.jpg": (800, 538)}, fail={"https://s/missing.jpg"})
    with pytest.raises(ValueError, match=message):
        await manual_crop_image(
            source_url,
            box,
            resource_store,
            cast("WebClient", client),
            HotSettings(),
            tmp_path,
            subject="头像",
            rotation=rotation,
        )


@pytest.mark.asyncio
async def test_all_urls_fail_keeps_order(resource_store: ResourceStore, tmp_path: Path):
    """全部 URL 下载失败 → 列表保持原序 (死 URL 留尾供来源恢复后重试)."""
    client = FakeClient(sizes={}, fail={"https://s/a.jpg", "https://s/b.jpg"})
    out = await materialize_images(
        ["https://s/a.jpg", "https://s/b.jpg"],
        [],
        [],
        resource_store,
        cast("WebClient", client),
        HotSettings(),
        tmp_path,
        content_type=ContentType.CENSORED,
    )
    assert out.poster_urls == ["https://s/a.jpg", "https://s/b.jpg"]


@pytest.mark.asyncio
async def test_unselected_kind_not_reordered(resource_store: ResourceStore, tmp_path: Path):
    """未选中下载的类型不重排 (无逐 URL 成败信息)."""
    from amane.config import DownloadableResource, ScrapingConfig

    cfg = HotSettings(scraping=ScrapingConfig(download_resources=[DownloadableResource.thumb], field_priority={}))
    client = FakeClient(sizes={"https://s/t.jpg": (800, 538)})
    out = await materialize_images(
        ["https://s/p1.jpg", "https://s/p2.jpg"],
        ["https://s/t.jpg"],
        [],
        resource_store,
        cast("WebClient", client),
        cfg,
        tmp_path,
        content_type=ContentType.CENSORED,
    )
    assert out.poster_urls == ["https://s/p1.jpg", "https://s/p2.jpg"]


@pytest.mark.asyncio
async def test_cache_hit_counts_as_success(resource_store: ResourceStore, tmp_path: Path):
    """Resource 缓存命中计成功: 已缓存 URL 前置, 且不重复下载."""
    seed = FakeClient(sizes={"https://s/live.jpg": (800, 538)})
    assert await resource_store.acquire("https://s/live.jpg", cast("WebClient", seed)) is not None

    client = FakeClient(sizes={}, fail={"https://s/dead.jpg"})
    out = await materialize_images(
        ["https://s/dead.jpg", "https://s/live.jpg"],
        [],
        [],
        resource_store,
        cast("WebClient", client),
        HotSettings(),
        tmp_path,
        content_type=ContentType.CENSORED,
    )
    assert out.poster_urls == ["https://s/live.jpg", "https://s/dead.jpg"]
    assert "https://s/live.jpg" not in client.downloaded  # 缓存命中, 无网络请求
    assert "https://s/dead.jpg" in client.downloaded


@pytest.mark.parametrize(
    ("thumb_sizes", "poster_sizes", "verify_cover", "expect_thumbs", "expect_poster", "expect_downloaded", "desc"),
    [
        (
            {"https://s/still.jpg": (1600, 900), "https://s/jacket.jpg": (800, 538)},
            {},
            True,
            ["https://s/jacket.jpg", "https://s/still.jpg"],
            "crop",
            ["https://s/still.jpg", "https://s/jacket.jpg"],
            "首张是剧照 → 换下一张封套当封面并从它裁切",
        ),
        (
            {"https://s/jacket.jpg": (800, 538), "https://s/still.jpg": (1600, 900)},
            {},
            True,
            ["https://s/jacket.jpg", "https://s/still.jpg"],
            "crop",
            ["https://s/jacket.jpg"],
            "首张合格 → 不下载后面的候选",
        ),
        (
            {"https://s/still.jpg": (1600, 900), "https://s/front.jpg": (379, 538)},
            {},
            True,
            ["https://s/still.jpg", "https://s/front.jpg"],
            "https://s/front.jpg",
            ["https://s/still.jpg", "https://s/front.jpg"],
            "都不是封套 → 只有正面的直接当海报 (不从竖图裁), 但 fanart 主选是横图: 横图提到最前",
        ),
        (
            {"https://s/still.jpg": (1600, 900), "https://s/banner.jpg": (1200, 300)},
            {},
            True,
            ["https://s/still.jpg", "https://s/banner.jpg"],
            None,
            ["https://s/still.jpg", "https://s/banner.jpg"],
            "都不是封套又无海报候选 → 封面退回首张, 不裁切",
        ),
        (
            {"https://s/still.jpg": (1600, 900)},
            {"https://s/p.jpg": (147, 200)},
            True,
            ["https://s/still.jpg"],
            "https://s/p.jpg",
            ["https://s/still.jpg", "https://s/p.jpg"],
            "封面不是封套 → 用来源海报, 再矮也不从剧照裁",
        ),
        (
            {"https://s/still.jpg": (1600, 900), "https://s/jacket.jpg": (800, 538)},
            {},
            False,
            ["https://s/still.jpg", "https://s/jacket.jpg"],
            "crop",
            ["https://s/still.jpg"],
            "关闭封面校验 → 首张能下载即用, 照旧裁切",
        ),
    ],
)
@pytest.mark.asyncio
async def test_cover_verified_before_crop(
    resource_store: ResourceStore,
    tmp_path: Path,
    thumb_sizes: dict[str, tuple[int, int]],
    poster_sizes: dict[str, tuple[int, int]],
    verify_cover: bool,
    expect_thumbs: list[str],
    expect_poster: str | None,
    expect_downloaded: list[str],
    desc: str,
):
    """封面要先判是不是封套扫描图: 不是的换下一个来源, 都不是就不从它裁海报."""
    client = FakeClient({**thumb_sizes, **poster_sizes})
    cfg = HotSettings(scraping=ScrapingConfig(verify_cover=verify_cover))
    out = await materialize_images(
        list(poster_sizes),
        list(thumb_sizes),
        [],
        resource_store,
        cast("WebClient", client),
        cfg,
        tmp_path,
        content_type=ContentType.CENSORED,
    )
    assert out.thumb_urls == expect_thumbs, desc
    assert client.downloaded == expect_downloaded, desc
    if expect_poster is None:
        assert out.poster_urls == [], desc
    elif expect_poster == "crop":
        assert len(out.poster_urls) == 1, desc
        assert out.poster_urls[0].startswith(pipeline_mod.RESOURCE_URL_PREFIX), desc
        url_hash = out.poster_urls[0].rsplit("/", 1)[-1]
        got = await resource_store.get_by_url_hash(url_hash)
        assert got is not None, desc
        crop_res, _ = got
        assert crop_res.meta is not None and crop_res.meta.get("src") == expect_thumbs[0], desc
    else:
        assert out.poster_urls == [expect_poster], desc


@pytest.mark.asyncio
async def test_cover_check_skipped_for_types_without_jacket(resource_store: ResourceStore, tmp_path: Path):
    """欧美等类型的封面本就是横版剧照: 不校验, 首张能下载即用."""
    client = FakeClient({"https://s/still.jpg": (1600, 900), "https://s/other.jpg": (800, 538)})
    out = await materialize_images(
        [],
        ["https://s/still.jpg", "https://s/other.jpg"],
        [],
        resource_store,
        cast("WebClient", client),
        HotSettings(),
        tmp_path,
        content_type=ContentType.WESTERN,
    )
    assert out.thumb_urls == ["https://s/still.jpg", "https://s/other.jpg"]
    assert client.downloaded == ["https://s/still.jpg"]


_DMM_PICS = "https://pics.dmm.co.jp/digital/video/abc00123"


@pytest.mark.parametrize(
    ("samples", "poster_sizes", "expect_poster", "desc"),
    [
        (
            {"dmm": ["https://s/jp-1.jpg", "https://s/jp-2.jpg"]},
            {"https://s/ps.jpg": (1500, 2126)},
            "https://s/jp-1.jpg",
            "AIAV-001: 剧照首张 jp-1 是竖版 → 先于来源海报",
        ),
        (
            {"dmm": ["https://s/still-1.jpg"], "javbus": [f"{_DMM_PICS}/front-1.jpg"]},
            {},
            f"{_DMM_PICS}/front-1.jpg",
            "高优先级站的剧照首张是横版 → 看下一站的首张 (javbus 转载的 DMM 图床地址)",
        ),
        (
            {"dmm": ["https://s/still-1.jpg"], "mgstage": ["https://s/cap_e_0.jpg"]},
            {"https://s/pf_e.jpg": (423, 600)},
            "https://s/pf_e.jpg",
            "MMGH-210: MGS 剧照首张是演员定妆照 (竖版) → 不借, 用来源海报 (MGS 正面 pf_e)",
        ),
        (
            {"dmm": ["https://s/still-1.jpg"]},
            {"https://s/ps.jpg": (147, 200)},
            "https://s/ps.jpg",
            "剧照首张都是横版 → 退回来源海报",
        ),
        (
            {"dmm": ["https://s/still-1.jpg"]},
            {},
            None,
            "没有竖版图 → 海报留空, 不从横版图裁",
        ),
    ],
)
@pytest.mark.asyncio
async def test_poster_from_samples_when_cover_rejected(
    resource_store: ResourceStore,
    tmp_path: Path,
    samples: dict[str, list[str]],
    poster_sizes: dict[str, tuple[int, int]],
    expect_poster: str | None,
    desc: str,
):
    """封面不是封套 (仍当 fanart) → 海报取剧照首张或来源海报中的竖版图."""
    sizes = {
        "https://s/cover.jpg": (1920, 1080),
        "https://s/jp-1.jpg": (564, 800),
        "https://s/jp-2.jpg": (800, 450),
        "https://s/still-1.jpg": (800, 450),
        f"{_DMM_PICS}/front-1.jpg": (600, 860),
        "https://s/cap_e_0.jpg": (560, 840),
        **poster_sizes,
    }
    client = FakeClient(sizes)
    out = await materialize_images(
        list(poster_sizes),
        ["https://s/cover.jpg"],
        [],
        resource_store,
        cast("WebClient", client),
        # 不下载剧照, 才能看出海报只取了各站首张.
        HotSettings(
            scraping=ScrapingConfig(download_resources=[DownloadableResource.thumb, DownloadableResource.poster])
        ),
        tmp_path,
        content_type=ContentType.CENSORED,
        extrafanart_urls=samples,
    )
    assert out.thumb_urls == ["https://s/cover.jpg"], desc  # 不规范封面仍当 fanart
    if expect_poster is None:
        assert out.poster_urls == list(poster_sizes), desc
    else:
        assert out.poster_urls[0] == expect_poster, desc
    assert "https://s/jp-2.jpg" not in client.downloaded, desc  # 只看各站首张


_FALLBACK = ["https://demoted/p.jpg"]


@pytest.mark.asyncio
async def test_demoted_poster_not_used_when_crop_succeeds(resource_store: ResourceStore, tmp_path: Path):
    """裁切成功: 海报是裁出的内部地址, 降级站 (另一个商品) 的海报连下载都不试."""
    client = FakeClient({"https://s/t.jpg": (800, 538), "https://demoted/p.jpg": (300, 420)})
    out = await materialize_images(
        [],
        ["https://s/t.jpg"],
        [],
        resource_store,
        cast("WebClient", client),
        HotSettings(),
        tmp_path,
        content_type=ContentType.CENSORED,
        fallback_poster_urls=_FALLBACK,
    )
    assert len(out.poster_urls) == 1 and out.poster_urls[0].startswith(pipeline_mod.RESOURCE_URL_PREFIX)
    assert "https://demoted/p.jpg" not in client.downloaded


@pytest.mark.asyncio
async def test_demoted_poster_is_last_resort_when_crop_fails(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """裁切失败 (没产出文件): 用降级站的海报作最后的候选."""
    monkeypatch.setattr(pipeline_mod, "crop_poster", lambda *args, **kwargs: False)
    client = FakeClient({"https://s/t.jpg": (800, 538), "https://demoted/p.jpg": (300, 420)})
    out = await materialize_images(
        [],
        ["https://s/t.jpg"],
        [],
        resource_store,
        cast("WebClient", client),
        HotSettings(),
        tmp_path,
        content_type=ContentType.CENSORED,
        fallback_poster_urls=_FALLBACK,
    )
    assert out.poster_urls == _FALLBACK
    assert "https://demoted/p.jpg" in client.downloaded
    assert out.origins == {}


@pytest.mark.asyncio
async def test_demoted_poster_is_last_resort_when_crop_poster_is_off(resource_store: ResourceStore, tmp_path: Path):
    cfg = HotSettings(scraping=ScrapingConfig(crop_poster=False))
    client = FakeClient({"https://s/t.jpg": (800, 538), "https://demoted/p.jpg": (300, 420)})
    out = await materialize_images(
        [],
        ["https://s/t.jpg"],
        [],
        resource_store,
        cast("WebClient", client),
        cfg,
        tmp_path,
        content_type=ContentType.CENSORED,
        fallback_poster_urls=_FALLBACK,
    )
    assert out.poster_urls == _FALLBACK


@pytest.mark.asyncio
async def test_demoted_poster_never_replaces_a_real_poster_and_stays_in_order_when_dead(
    resource_store: ResourceStore, tmp_path: Path
):
    """来源有海报时不碰降级站; 降级站的海报下载失败也保留地址 (供来源恢复后重试)."""
    cfg = HotSettings(scraping=ScrapingConfig(crop_poster=False))
    client = FakeClient({"https://s/p.jpg": (300, 420)}, fail={"https://demoted/p.jpg"})
    with_poster = await materialize_images(
        ["https://s/p.jpg"],
        [],
        [],
        resource_store,
        cast("WebClient", client),
        cfg,
        tmp_path,
        content_type=ContentType.CENSORED,
        fallback_poster_urls=_FALLBACK,
    )
    assert with_poster.poster_urls == ["https://s/p.jpg"]
    assert "https://demoted/p.jpg" not in client.downloaded
    dead = await materialize_images(
        [],
        [],
        [],
        resource_store,
        cast("WebClient", client),
        cfg,
        tmp_path,
        content_type=ContentType.CENSORED,
        fallback_poster_urls=_FALLBACK,
    )
    assert dead.poster_urls == _FALLBACK


@pytest.mark.asyncio
async def test_demoted_poster_given_as_is_when_poster_download_is_off(resource_store: ResourceStore, tmp_path: Path):
    """没开海报下载: 海报为空又有降级站的海报时, 原样给地址, 不下载 (与没物化成的路径一致)."""
    cfg = HotSettings(scraping=ScrapingConfig(download_resources=[DownloadableResource.thumb]))
    client = FakeClient({"https://s/t.jpg": (800, 538), "https://demoted/p.jpg": (300, 420)})
    out = await materialize_images(
        [],
        ["https://s/t.jpg"],
        [],
        resource_store,
        cast("WebClient", client),
        cfg,
        tmp_path,
        content_type=ContentType.CENSORED,
        fallback_poster_urls=_FALLBACK,
    )
    assert out.poster_urls == _FALLBACK
    assert "https://demoted/p.jpg" not in client.downloaded


@pytest.mark.asyncio
async def test_resource_recheck_hours_reaches_store(resource_store: ResourceStore, tmp_path: Path):
    """``scraping.resource_recheck_hours`` 原样交给 store.acquire (0 即每次都核对)."""
    seen: list[float | None] = []
    real = resource_store.acquire

    async def spy(url: str, client: object, **kwargs: object):
        seen.append(cast("float | None", kwargs.get("recheck_hours")))
        return await real(url, client, **kwargs)  # type: ignore[arg-type]

    resource_store.acquire = spy  # type: ignore[method-assign]
    client = FakeClient({"https://s/t.jpg": (800, 538)})
    cfg = HotSettings(
        scraping=ScrapingConfig(
            download_resources=[DownloadableResource.thumb], resource_recheck_hours=7, verify_cover=False
        )
    )
    await materialize_images(
        [],
        ["https://s/t.jpg"],
        [],
        resource_store,
        cast("WebClient", client),
        cfg,
        tmp_path,
        content_type=ContentType.CENSORED,
    )
    assert seen == [7]


@pytest.mark.asyncio
async def test_trailer_known_offloaded_stops_candidate_chain(resource_store: ResourceStore, tmp_path: Path):
    """预告片已被主动清掉本机文件: 不重下, 也不去下一个候选网址; 网址原样保留, 已知的排前."""
    client = FakeClient({})
    cfg = HotSettings(scraping=ScrapingConfig(download_resources=[DownloadableResource.trailer]))
    urls = ["https://s/t1.mp4", "https://s/t2.mp4"]
    assert await resource_store.acquire(urls[0], cast("WebClient", client), kind="video") is not None
    row = await resource_store.get_by_url(urls[0])
    assert row is not None
    async with resource_store._write_session() as session:
        assert await resource_store._offload_locked(session, row, "age") is not None
    client.downloaded.clear()
    out = await materialize_images(
        [], [], urls, resource_store, cast("WebClient", client), cfg, tmp_path, content_type=ContentType.CENSORED
    )
    assert client.downloaded == []
    assert out.trailer_urls == urls
    assert await resource_store.get_by_url(urls[1]) is None


class _SlowClient(FakeClient):
    """每次下载睡 ``delay`` 秒, 记下最大同时在途数."""

    def __init__(self, sizes: dict[str, tuple[int, int]], delay: float) -> None:
        super().__init__(sizes)
        self.delay = delay
        self.inflight = 0
        self.peak = 0

    async def download(self, url: str, dest: Path, **kwargs) -> bool:
        import asyncio

        self.inflight += 1
        self.peak = max(self.peak, self.inflight)
        try:
            await asyncio.sleep(self.delay)
            return await super().download(url, dest, **kwargs)
        finally:
            self.inflight -= 1


@pytest.mark.asyncio
async def test_trailer_and_extrafanart_download_in_parallel_with_cover(resource_store: ResourceStore, tmp_path: Path):
    """预告片 / 剧照与封面 / 海报并行取, 在途数大于 1 (不比墙钟), 请求数不变."""
    sizes = {"https://s/t.jpg": (800, 538), "https://s/p.jpg": (379, 538)}
    fans = [f"https://s/f{i}.jpg" for i in range(8)]
    sizes.update(dict.fromkeys(fans, (400, 300)))
    client = _SlowClient(sizes, delay=0.1)
    cfg = HotSettings(
        scraping=ScrapingConfig(
            field_priority={},
            download_resources=[
                DownloadableResource.thumb,
                DownloadableResource.poster,
                DownloadableResource.trailer,
                DownloadableResource.extrafanart,
            ],
        )
    )

    out = await materialize_images(
        ["https://s/p.jpg"],
        ["https://s/t.jpg"],
        ["https://s/trailer.mp4"],
        resource_store,
        cast("WebClient", client),
        cfg,
        tmp_path,
        content_type=ContentType.CENSORED,
        extrafanart_urls={"dmm": fans},
    )

    assert len(client.downloaded) == 11  # 封面 + 海报 + 预告片 + 8 张剧照, 一张不多
    assert out.trailer_urls == ["https://s/trailer.mp4"]
    assert client.peak > 1


@pytest.mark.asyncio
async def test_background_downloads_cancelled_when_main_flow_fails(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """主流程抛错时并行的预告片 / 剧照任务被取消, 不留悬空任务."""
    import asyncio

    client = _SlowClient({"https://s/t.jpg": (800, 538)}, delay=0.2)
    cfg = HotSettings(
        scraping=ScrapingConfig(
            field_priority={}, download_resources=[DownloadableResource.thumb, DownloadableResource.trailer]
        )
    )

    async def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(pipeline_mod, "_acquire_cover", boom)
    before = len(asyncio.all_tasks())
    with pytest.raises(RuntimeError):
        await materialize_images(
            [],
            ["https://s/t.jpg"],
            ["https://s/trailer.mp4"],
            resource_store,
            cast("WebClient", client),
            cfg,
            tmp_path,
            content_type=ContentType.CENSORED,
        )
    assert len(asyncio.all_tasks()) == before


@pytest.mark.asyncio
async def test_cover_twin_of_rejected_dmm_image_not_downloaded_again(resource_store: ResourceStore, tmp_path: Path):
    """高清图被判不是封套扫描图时, 同一张图的标准图床地址不再下载; 别的来源的候选照旧尝试."""
    aws = "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/abc00001/abc00001pl.jpg"
    pics = "https://pics.dmm.co.jp/digital/video/abc00001/abc00001pl.jpg"
    other = "https://other.example/c.jpg"
    client = FakeClient({aws: (500, 700), pics: (500, 700), other: (800, 538)})  # 竖版不是封套扫描图
    await materialize_images(
        [],
        [aws, pics, other],
        [],
        resource_store,
        cast("WebClient", client),
        HotSettings(),
        tmp_path,
        content_type=ContentType.CENSORED,
    )
    assert pics not in client.downloaded
    assert aws in client.downloaded
    assert other in client.downloaded


def _jpeg_bytes(size: tuple[int, int]) -> bytes:
    import io

    buf = io.BytesIO()
    Image.new("RGB", size, "red").save(buf, format="JPEG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_pinned_thumb_used_as_is_and_poster_cropped_from_it(resource_store: ResourceStore, tmp_path: Path):
    """(fork) 封面锁定: 只用首张 (用户导入), 不换成后面的来源图; 海报不用来源海报, 从这张封面裁."""
    record = await resource_store.import_user_image(_jpeg_bytes((800, 538)), filename="a.jpg", kind="thumb")
    user_url = f"{pipeline_mod.RESOURCE_URL_PREFIX}/{resource_store.url_hash(record.url)}"
    client = FakeClient({"https://s/t.jpg": (800, 538), "https://s/p.jpg": (379, 538)})
    out = await materialize_images(
        ["https://s/p.jpg"],
        [user_url, "https://s/t.jpg"],
        [],
        resource_store,
        cast("WebClient", client),
        HotSettings(),
        tmp_path,
        content_type=ContentType.CENSORED,
        pin_thumb=True,
    )
    assert out.thumb_urls == [user_url, "https://s/t.jpg"]
    assert "https://s/t.jpg" not in client.downloaded
    assert out.poster_urls[0].startswith(pipeline_mod.RESOURCE_URL_PREFIX)
    got = await resource_store.get_by_url_hash(out.poster_urls[0].rsplit("/", 1)[-1])
    assert got is not None and got[0].meta.get("src") == record.url


@pytest.mark.asyncio
async def test_pinned_poster_not_cropped_or_replaced(resource_store: ResourceStore, tmp_path: Path):
    """(fork) 海报锁定: 原样保留, 即使偏矮也不从封面裁."""
    client = FakeClient(
        {"https://s/t.jpg": (800, 538), "https://s/small.jpg": (100, 140), "https://s/p2.jpg": (379, 538)}
    )
    out = await materialize_images(
        ["https://s/small.jpg", "https://s/p2.jpg"],
        ["https://s/t.jpg"],
        [],
        resource_store,
        cast("WebClient", client),
        HotSettings(),
        tmp_path,
        content_type=ContentType.CENSORED,
        pin_poster=True,
    )
    assert out.poster_urls == ["https://s/small.jpg", "https://s/p2.jpg"]
    assert "https://s/p2.jpg" not in client.downloaded


@pytest.mark.asyncio
async def test_user_import_protected_from_purge(resource_store: ResourceStore):
    """(fork) 用户导入的原件: 同字节只存一份, 不被未引用清理删掉, 不是图片时拒收."""
    data = _jpeg_bytes((300, 400))
    first = await resource_store.import_user_image(data, filename="x.jpg", kind="poster")
    again = await resource_store.import_user_image(data, filename="y.jpg", kind="poster")
    assert first.url == again.url and again.meta["filename"] == "x.jpg"
    assert first.meta["op"] == "user_import" and first.meta["imported_at"]
    assert await resource_store.purge_unreferenced(set(), set()) == 0
    assert resource_store.full_path(first).exists()
    with pytest.raises(ValueError, match="图片"):
        await resource_store.import_user_image(b"not an image", filename="z.txt", kind="poster")


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned", [True, False])
async def test_pinned_images_are_not_revalidated(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pinned: bool
):
    """(fork) 锁定的封面 / 海报不做远端核对: 同网址换了内容也不自动替换."""
    client = FakeClient({"https://s/t.jpg": (800, 538), "https://s/p.jpg": (379, 538)})
    seen: dict[str, object] = {}
    real = resource_store.acquire

    async def spy(url: str, *args: Any, **kwargs: Any):
        seen[url] = kwargs.get("recheck_hours")
        return await real(url, *args, **kwargs)

    monkeypatch.setattr(resource_store, "acquire", spy)
    await materialize_images(
        ["https://s/p.jpg"],
        ["https://s/t.jpg"],
        [],
        resource_store,
        cast("WebClient", client),
        HotSettings(),
        tmp_path,
        content_type=ContentType.CENSORED,
        pin_poster=pinned,
        pin_thumb=pinned,
        revalidate_remote=True,
    )
    assert set(seen) >= {"https://s/t.jpg", "https://s/p.jpg"}
    assert all((value is None) is pinned for value in seen.values())
