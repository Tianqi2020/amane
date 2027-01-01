"""测试 file ops 消费已物化 URL (内部派生 / 外部) + trailer 落盘."""

import sys
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest
from PIL import Image

from amane.config import HotSettings, MediaServerConfig, NfoConfig, ScrapingConfig, WatermarkConfig
from amane.db.models import Library, MediaFile, Metadata
from amane.enums import DownloadableResource, WatermarkTarget
from amane.handlers.file import LibraryImagePlacer, PlaceResult, _write_into_library, execute_file_operations
from amane.library import BATCH_MANIFEST_NAME, TRASH_DIRNAME, TrashBatch, TrashBatchKind, TrashBatchManifest
from amane.media import ResourceStore
from amane.organize import MoveMode, PlaceOutcome, ResolvedPaths, resolve_paths
from amane.parsing import ContentType, StereoFormat, parse_file_info
from amane.utils.path import path_key

if TYPE_CHECKING:
    from amane.net.http import WebClient


class FakeClient:
    """download 写出 ``image_size`` 的纯色图 / 视频占位."""

    def __init__(self, image_size: tuple[int, int] = (800, 538)):
        self.image_size = image_size

    async def download(self, url: str, dest: Path, **kwargs) -> bool:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if url.endswith(".mp4"):
            dest.write_bytes(b"video")
        else:
            Image.new("RGB", self.image_size, "blue").save(dest)
        return True


def _pixel(path: Path) -> tuple[int, int, int]:
    with Image.open(path) as img:
        return cast("tuple[int, int, int]", img.convert("RGB").getpixel((0, 0)))


async def _seed_trailer(store: ResourceStore) -> None:
    """预告片放进缓存: 缓存没有而库里已有预告片时整理不会重新下载, 要覆盖旧预告片须先有缓存."""
    assert await store.acquire("https://s/trailer.mp4", cast("WebClient", FakeClient())) is not None


def _paths(base: Path) -> ResolvedPaths:
    return ResolvedPaths(
        video=base / "MIDV-123" / "MIDV-123.mp4",
        thumb=base / "MIDV-123" / "thumb.jpg",
        poster=base / "MIDV-123" / "poster.jpg",
        fanart=base / "MIDV-123" / "fanart.jpg",
        extrafanart_dir=base / "MIDV-123" / "extrafanart",
        nfo=base / "MIDV-123" / "MIDV-123.nfo",
        trailer=base / "MIDV-123" / "trailer.mp4",
    )


@pytest.mark.asyncio
async def test_internal_poster_and_trailer(resource_store: ResourceStore, tmp_path: Path):
    """poster = 内部派生 URL → 从 store 取文件; trailer 下载并复制."""
    client = cast("WebClient", FakeClient())

    # 造一个裁剪派生资源, 作为 metadata 的内部 poster URL
    async def producer(dest: Path) -> bool:
        Image.new("RGB", (379, 538), "red").save(dest)
        return True

    crop = await resource_store.acquire_derived("https://s/t.jpg", "crop", "0.7", producer)
    assert crop is not None
    internal_url = f"/api/resources/{ResourceStore.url_hash(crop.url)}"

    src = tmp_path / "src" / "MIDV-123.mp4"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"movie")

    mf = MediaFile(path=str(src), path_key=path_key(src), library_id=1)
    meta = Metadata(
        number="MIDV-123",
        thumb_urls=["https://s/t.jpg"],
        poster_urls=[internal_url],
        trailer_urls=["https://s/trailer.mp4"],
    )
    out_base = tmp_path / "out"
    paths = _paths(out_base)

    result = await execute_file_operations(
        media_file=mf,
        metadata=meta,
        paths=paths,
        move_mode=MoveMode.COPY,
        resource_store=resource_store,
        file_info=parse_file_info(src),
        web_client=client,
        config=HotSettings(),
    )
    assert result.outcome is PlaceOutcome.PLACED
    assert paths.thumb.exists()  # 外部下载
    assert paths.poster.exists()  # 内部派生解析
    assert paths.trailer.exists()  # trailer 落盘
    assert paths.trailer.read_bytes() == b"video"


@pytest.mark.asyncio
async def test_target_occupied_returns_before_side_effects(resource_store: ResourceStore, tmp_path: Path):
    """目标被占用时立即返回: 不下载图片、不写 NFO、不动磁盘."""
    client = cast("WebClient", FakeClient())

    src = tmp_path / "src" / "MIDV-123.mp4"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"movie")

    paths = _paths(tmp_path / "out")
    paths.video.parent.mkdir(parents=True)
    paths.video.write_text("existing content")

    mf = MediaFile(path=str(src), path_key=path_key(src), library_id=1)
    meta = Metadata(number="MIDV-123", thumb_urls=["https://s/t.jpg"])

    result = await execute_file_operations(
        media_file=mf,
        metadata=meta,
        paths=paths,
        move_mode=MoveMode.MOVE,
        resource_store=resource_store,
        file_info=parse_file_info(src),
        web_client=client,
        config=HotSettings(),
    )

    assert result.outcome is PlaceOutcome.CONFLICT
    assert result.conflict_target == paths.video
    assert paths.video.read_text() == "existing content"
    assert src.read_bytes() == b"movie"
    assert not paths.thumb.exists()
    assert not paths.nfo.exists()


@pytest.mark.asyncio
async def test_stale_pointer_target_is_rebuilt(resource_store: ResourceStore, tmp_path: Path):
    """视频源是 .strm 指针时, 旧目标不算占用: 覆盖内容并照常写附属文件."""
    client = cast("WebClient", FakeClient())

    src = tmp_path / "src" / "MIDV-123.strm"
    src.parent.mkdir(parents=True)
    src.write_text("https://s/new\n", encoding="utf-8")

    paths = _paths(tmp_path / "out")
    paths.video.parent.mkdir(parents=True)
    dest = paths.video.with_suffix(".strm")
    dest.write_text("https://s/old\n", encoding="utf-8")

    mf = MediaFile(path=str(src), path_key=path_key(src), library_id=1)
    meta = Metadata(number="MIDV-123", thumb_urls=["https://s/t.jpg"])

    result = await execute_file_operations(
        media_file=mf,
        metadata=meta,
        paths=paths,
        move_mode=MoveMode.COPY,
        resource_store=resource_store,
        file_info=parse_file_info(src),
        web_client=client,
        config=HotSettings(),
    )

    assert result.outcome is PlaceOutcome.PLACED
    assert dest.read_text(encoding="utf-8") == "https://s/new\n"
    assert src.exists()
    assert paths.thumb.exists()
    assert paths.nfo.exists()


@pytest.mark.asyncio
async def test_unknown_target_state_returns_before_side_effects(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """读不出目标状态时立即返回并记为失败: 不下载图片、不写 NFO、不动磁盘."""
    client = cast("WebClient", FakeClient())

    src = tmp_path / "src" / "MIDV-123.mp4"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"movie")

    paths = _paths(tmp_path / "out")
    paths.video.parent.mkdir(parents=True)
    paths.video.write_text("existing content")

    def denied(self: Path, other: object) -> bool:
        raise PermissionError(13, "Permission denied", str(other))

    monkeypatch.setattr(Path, "samefile", denied)

    mf = MediaFile(path=str(src), path_key=path_key(src), library_id=1)
    meta = Metadata(number="MIDV-123", thumb_urls=["https://s/t.jpg"])

    result = await execute_file_operations(
        media_file=mf,
        metadata=meta,
        paths=paths,
        move_mode=MoveMode.MOVE,
        resource_store=resource_store,
        file_info=parse_file_info(src),
        web_client=client,
        config=HotSettings(),
    )

    assert result.outcome is PlaceOutcome.FAILED
    assert result.error is not None
    assert "Permission denied" in result.error
    assert result.conflict_target is None
    assert paths.video.read_text() == "existing content"
    assert src.read_bytes() == b"movie"
    assert not paths.thumb.exists()
    assert not paths.nfo.exists()


@pytest.mark.asyncio
async def test_copy_resources_skips_trailer(resource_store: ResourceStore, tmp_path: Path):
    """copy_resources 不含 trailer 时不落盘预告片, 仍复制封面."""
    client = cast("WebClient", FakeClient())
    src = tmp_path / "src" / "MIDV-123.mp4"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"movie")

    mf = MediaFile(path=str(src), path_key=path_key(src), library_id=1)
    meta = Metadata(number="MIDV-123", thumb_urls=["https://s/t.jpg"], trailer_urls=["https://s/trailer.mp4"])
    paths = _paths(tmp_path / "out")
    result = await execute_file_operations(
        media_file=mf,
        metadata=meta,
        paths=paths,
        move_mode=MoveMode.COPY,
        resource_store=resource_store,
        file_info=parse_file_info(src),
        web_client=client,
        config=HotSettings(),
        copy_resources=[DownloadableResource.thumb, DownloadableResource.poster],
    )
    assert result.outcome is PlaceOutcome.PLACED
    assert paths.thumb.exists()
    assert not paths.trailer.exists()


@pytest.mark.asyncio
async def test_write_nfo_false_skips_nfo(resource_store: ResourceStore, tmp_path: Path):
    client = cast("WebClient", FakeClient())
    src = tmp_path / "src" / "MIDV-123.mp4"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"movie")

    mf = MediaFile(path=str(src), path_key=path_key(src), library_id=1)
    meta = Metadata(number="MIDV-123", title="T", thumb_urls=["https://s/t.jpg"])
    paths = _paths(tmp_path / "out")
    result = await execute_file_operations(
        media_file=mf,
        metadata=meta,
        paths=paths,
        move_mode=MoveMode.COPY,
        resource_store=resource_store,
        file_info=parse_file_info(src),
        web_client=client,
        config=HotSettings(),
        write_nfo=False,
    )
    assert result.outcome is PlaceOutcome.PLACED
    assert not paths.nfo.exists()


@pytest.mark.asyncio
async def test_nfo_follows_config(resource_store: ResourceStore, tmp_path: Path):
    """整理写出的 NFO 采用 HotSettings.nfo."""
    src = tmp_path / "src" / "MIDV-123.mp4"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"movie")

    mf = MediaFile(path=str(src), path_key=path_key(src), library_id=1)
    meta = Metadata(number="MIDV-123", title="T", series="S", tags=["A"])
    paths = _paths(tmp_path / "out")
    result = await execute_file_operations(
        media_file=mf,
        metadata=meta,
        paths=paths,
        move_mode=MoveMode.COPY,
        resource_store=resource_store,
        file_info=parse_file_info(src),
        download_images=False,
        config=HotSettings(nfo=NfoConfig(write_set=False, lockdata=True)),
    )
    assert result.outcome is PlaceOutcome.PLACED
    content = paths.nfo.read_text(encoding="utf-8")
    assert "<set>" not in content
    assert "<lockdata>true</lockdata>" in content


@pytest.mark.parametrize(
    ("src_name", "has_external_subtitle", "expect_tag"),
    [
        ("MIDV-123.mp4", False, False),
        ("MIDV-123-C.mp4", False, False),  # 文件名里的 -C 不产生中字
        ("MIDV-123.mp4", True, True),
    ],
)
@pytest.mark.asyncio
async def test_nfo_has_subtitle_tag(
    resource_store: ResourceStore, tmp_path: Path, src_name: str, has_external_subtitle: bool, expect_tag: bool
):
    """整理写出的 NFO: 有判为中文的外挂字幕时带中文字幕标签, 否则不带."""
    src = tmp_path / "src" / src_name
    src.parent.mkdir(parents=True)
    src.write_bytes(b"movie")

    paths = _paths(tmp_path / "out")
    result = await execute_file_operations(
        media_file=MediaFile(path=str(src), path_key=path_key(src), library_id=1),
        metadata=Metadata(number="MIDV-123", title="T", tags=["A"]),
        paths=paths,
        move_mode=MoveMode.COPY,
        resource_store=resource_store,
        file_info=parse_file_info(src, has_subtitle=has_external_subtitle),
        download_images=False,
        config=HotSettings(nfo=NfoConfig()),
    )
    assert result.outcome is PlaceOutcome.PLACED
    content = paths.nfo.read_text(encoding="utf-8")
    assert "<genre>中文字幕</genre>" not in content  # 默认写法只写 <tag>
    assert "<tag>分辨率:" not in content  # 文件名没有分辨率标记
    assert ("<tag>中文字幕</tag>" in content) is expect_tag


@pytest.mark.parametrize(
    ("content_type", "cover_size", "verify_cover", "expected", "desc"),
    [
        (ContentType.CENSORED, (800, 538), True, True, "有码回退裁剪"),
        (ContentType.WESTERN, (800, 538), True, False, "欧美不裁剪"),
        (ContentType.CENSORED, (1600, 900), True, False, "封面是 16:9 剧照, 不裁剪"),
        (ContentType.CENSORED, (1600, 900), False, True, "关闭封面校验时照旧裁剪"),
        (ContentType.CENSORED, (379, 538), True, True, "竖版封面只有正面, 照常裁剪"),
    ],
)
@pytest.mark.asyncio
async def test_missing_internal_resource_crop_fallback(
    resource_store: ResourceStore,
    tmp_path: Path,
    content_type: ContentType,
    cover_size: tuple[int, int],
    verify_cover: bool,
    expected: bool,
    desc: str,
):
    """poster 内部 URL 指向不存在资源 → 仅允许的类型、且封面可裁切时回退从 thumb 裁剪."""
    client = cast("WebClient", FakeClient(cover_size))
    src = tmp_path / "src" / "MIDV-123.mp4"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"movie")

    mf = MediaFile(path=str(src), path_key=path_key(src), library_id=1)
    meta = Metadata(
        number="MIDV-123",
        content_type=content_type,
        thumb_urls=["https://s/t.jpg"],
        poster_urls=["/api/resources/deadbeefdeadbeef"],  # 不存在
    )
    paths = _paths(tmp_path / "out")
    result = await execute_file_operations(
        media_file=mf,
        metadata=meta,
        paths=paths,
        move_mode=MoveMode.COPY,
        resource_store=resource_store,
        file_info=parse_file_info(src),
        web_client=client,
        config=HotSettings(scraping=ScrapingConfig(verify_cover=verify_cover)),
    )
    assert result.outcome is PlaceOutcome.PLACED
    assert paths.thumb.exists(), desc
    assert paths.poster.exists() == expected, desc


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.asyncio
async def test_watermark_respects_enabled(resource_store: ResourceStore, tmp_path: Path, enabled: bool):
    client = cast("WebClient", FakeClient())
    src = tmp_path / "src" / "MIDV-123-C.mp4"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"movie")

    user_dir = tmp_path / "watermarks"
    user_dir.mkdir()
    Image.new("RGBA", (40, 20), (255, 0, 0, 255)).save(user_dir / "subtitle.png")

    mf = MediaFile(path=str(src), path_key=path_key(src), library_id=1, has_external_subtitle=True)
    meta = Metadata(number="MIDV-123", thumb_urls=["https://s/t.jpg"])
    paths = _paths(tmp_path / "out")
    result = await execute_file_operations(
        media_file=mf,
        metadata=meta,
        paths=paths,
        move_mode=MoveMode.COPY,
        resource_store=resource_store,
        file_info=parse_file_info(src, has_subtitle=mf.has_subtitle),
        web_client=client,
        config=HotSettings(watermark=WatermarkConfig(enabled=enabled, scale=0.2, targets=list(WatermarkTarget))),
        watermark_dir=user_dir,
    )
    assert result.outcome is PlaceOutcome.PLACED
    with Image.open(paths.thumb) as img:
        pixel = img.convert("RGB").getpixel((20, 20))
    assert isinstance(pixel, tuple)
    if enabled:
        assert pixel[0] > 180 and pixel[2] < 80
    else:
        assert pixel[2] > 180 and pixel[0] < 80


def _stamp_placer(tmp_path: Path, targets: list[WatermarkTarget] | None) -> LibraryImagePlacer:
    user_dir = tmp_path / "watermarks"
    user_dir.mkdir(exist_ok=True)
    Image.new("RGBA", (40, 20), (255, 0, 0, 255)).save(user_dir / "subtitle.png")
    watermark = WatermarkConfig(enabled=True, scale=0.2)
    if targets is not None:
        watermark = WatermarkConfig(enabled=True, scale=0.2, targets=targets)
    return LibraryImagePlacer(
        config=HotSettings(scraping=ScrapingConfig(verify_cover=False), watermark=watermark),
        file_info=parse_file_info(Path("MIDV-123-C.mp4"), has_subtitle=True),  # 中字只认外挂字幕判定 (Q163)
        content_type=ContentType.CENSORED,
        watermark_dir=user_dir,
        library_root=tmp_path / "lib",
        trash_batch=TrashBatch.start(TrashBatchKind.UNKNOWN),
    )


def _is_stamped(path: Path) -> bool:
    with Image.open(path) as img:
        pixel = img.convert("RGB").getpixel((20, 20))
    assert isinstance(pixel, tuple)
    return pixel[0] > 180 and pixel[2] < 80


@pytest.mark.parametrize(
    ("targets", "thumb_stamped", "poster_stamped"),
    [
        (None, False, True),  # 默认: 只打海报
        ([WatermarkTarget.THUMB], True, False),
        ([WatermarkTarget.POSTER, WatermarkTarget.THUMB], True, True),
        ([], False, False),
    ],
    ids=["default", "thumb_only", "both", "none"],
)
def test_placer_stamps_only_selected_targets(
    tmp_path: Path, targets: list[WatermarkTarget] | None, thumb_stamped: bool, poster_stamped: bool
) -> None:
    (tmp_path / "lib").mkdir()
    cover = tmp_path / "cover.jpg"
    Image.new("RGB", (800, 538), "blue").save(cover)
    thumb, poster, cropped = (tmp_path / "lib" / name for name in ("thumb.jpg", "poster.jpg", "cropped.jpg"))
    with _stamp_placer(tmp_path, targets) as placer:
        placer.place(cover, thumb, cover=WatermarkTarget.THUMB)
        placer.place(cover, poster, cover=WatermarkTarget.POSTER)
        assert placer.place_cropped_poster(cover, cropped) is PlaceResult.WRITTEN
    assert _is_stamped(thumb) is thumb_stamped
    assert _is_stamped(poster) is poster_stamped
    assert _is_stamped(cropped) is poster_stamped  # 裁出的海报与海报同口径
    if not thumb_stamped:
        assert thumb.read_bytes() == cover.read_bytes()  # 不打的图是干净的原图


@pytest.mark.parametrize(
    ("targets", "thumb_stamped", "poster_stamped"),
    [(None, False, True), ([WatermarkTarget.THUMB], True, False)],
    ids=["default", "thumb_only"],
)
@pytest.mark.asyncio
async def test_organize_targets_stamp_selected_only(
    resource_store: ResourceStore,
    tmp_path: Path,
    targets: list[WatermarkTarget] | None,
    thumb_stamped: bool,
    poster_stamped: bool,
):
    """整理端到端: 默认只给 poster 打角标; targets=thumb 时只给 thumb 打; fanart 任何情况都干净."""
    client = cast("WebClient", FakeClient())
    src = tmp_path / "src" / "MIDV-123-C.mp4"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"movie")
    user_dir = tmp_path / "watermarks"
    user_dir.mkdir()
    Image.new("RGBA", (40, 20), (255, 0, 0, 255)).save(user_dir / "subtitle.png")
    mf = MediaFile(path=str(src), path_key=path_key(src), library_id=1)
    meta = Metadata(number="MIDV-123", thumb_urls=["https://s/t.jpg"], poster_urls=["https://s/p.jpg"])
    paths = _paths(tmp_path / "out")
    watermark = WatermarkConfig(enabled=True, scale=0.2)
    if targets is not None:
        watermark = WatermarkConfig(enabled=True, scale=0.2, targets=targets)
    result = await execute_file_operations(
        media_file=mf,
        metadata=meta,
        paths=paths,
        move_mode=MoveMode.COPY,
        resource_store=resource_store,
        file_info=parse_file_info(src, has_subtitle=True),  # 中字只认外挂字幕判定 (Q163)
        web_client=client,
        config=HotSettings(watermark=watermark),
        watermark_dir=user_dir,
    )
    assert result.outcome is PlaceOutcome.PLACED
    original = await resource_store.resolve("https://s/t.jpg")
    assert original is not None
    assert paths.fanart.read_bytes() == original.read_bytes()
    assert not _is_stamped(paths.fanart)
    assert _is_stamped(paths.poster) is poster_stamped
    assert _is_stamped(paths.thumb) is thumb_stamped
    if not thumb_stamped:
        assert paths.thumb.read_bytes() == original.read_bytes()


@pytest.mark.asyncio
async def test_watermark_from_external_subtitle(resource_store: ResourceStore, tmp_path: Path):
    """文件名没有 -C 时, 库里的同目录字幕命中同样打出封面中字角标."""
    client = cast("WebClient", FakeClient())
    src = tmp_path / "src" / "MIDV-123.mp4"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"movie")

    user_dir = tmp_path / "watermarks"
    user_dir.mkdir()
    Image.new("RGBA", (40, 20), (255, 0, 0, 255)).save(user_dir / "subtitle.png")

    mf = MediaFile(path=str(src), path_key=path_key(src), library_id=1, has_external_subtitle=True)
    meta = Metadata(number="MIDV-123", thumb_urls=["https://s/t.jpg"])
    paths = _paths(tmp_path / "out")
    result = await execute_file_operations(
        media_file=mf,
        metadata=meta,
        paths=paths,
        move_mode=MoveMode.COPY,
        resource_store=resource_store,
        file_info=parse_file_info(src, has_subtitle=mf.has_subtitle),
        web_client=client,
        config=HotSettings(watermark=WatermarkConfig(enabled=True, scale=0.2, targets=list(WatermarkTarget))),
        watermark_dir=user_dir,
    )
    assert result.outcome is PlaceOutcome.PLACED
    with Image.open(paths.thumb) as img:
        pixel = img.convert("RGB").getpixel((20, 20))
    assert isinstance(pixel, tuple)
    assert pixel[0] > 180 and pixel[2] < 80


@pytest.mark.parametrize("keep", [False, True])
@pytest.mark.asyncio
async def test_in_place_existing_artifacts(resource_store: ResourceStore, tmp_path: Path, keep: bool) -> None:
    """源已在目标路径上时 NFO 总按本次元数据重写, 旧 NFO 先改名备份.

    图片与预告片: 关闭 keep 时按本次资源重写 (fanart 与 thumb 同源, 一同重写); 开启时原样保留.
    """
    client = cast("WebClient", FakeClient())

    paths = _paths(tmp_path / "out")
    paths.video.parent.mkdir(parents=True)
    paths.video.write_bytes(b"movie")
    paths.nfo.write_text("旧 NFO", encoding="utf-8")
    stale = (paths.thumb, paths.poster, paths.fanart)
    before = {}
    for image in stale:
        Image.new("RGB", (800, 538), "red").save(image)
        before[image] = _pixel(image)
    paths.trailer.write_bytes(b"old trailer")
    await _seed_trailer(resource_store)

    mf = MediaFile(path=str(paths.video), path_key=path_key(paths.video), library_id=1)
    meta = Metadata(
        number="MIDV-123",
        title="新标题",
        thumb_urls=["https://s/t.jpg"],
        poster_urls=["https://s/p.jpg"],
        trailer_urls=["https://s/trailer.mp4"],
    )

    result = await execute_file_operations(
        media_file=mf,
        metadata=meta,
        paths=paths,
        move_mode=MoveMode.MOVE,
        resource_store=resource_store,
        file_info=parse_file_info(paths.video),
        web_client=client,
        config=HotSettings(scraping=ScrapingConfig(keep_existing_images=keep)),
    )

    assert result.outcome is PlaceOutcome.PLACED
    assert result.dest == paths.video
    assert "新标题" in paths.nfo.read_text(encoding="utf-8")
    assert (paths.nfo.parent / "MIDV-123.nfo.bak").read_text(encoding="utf-8") == "旧 NFO"
    for image in stale:
        assert (_pixel(image) == before[image]) is keep
    assert paths.trailer.read_bytes() == (b"old trailer" if keep else b"video")


@pytest.mark.parametrize("pre_existing", [True, False])
@pytest.mark.asyncio
async def test_fanart_follows_thumb_selection(
    resource_store: ResourceStore, tmp_path: Path, pre_existing: bool
) -> None:
    """thumb 不在 copy_resources 时 fanart 既不重写也不补建."""
    client = cast("WebClient", FakeClient())

    paths = _paths(tmp_path / "out")
    paths.video.parent.mkdir(parents=True)
    paths.video.write_bytes(b"movie")
    if pre_existing:
        Image.new("RGB", (800, 538), "red").save(paths.fanart)
    before = _pixel(paths.fanart) if pre_existing else None

    mf = MediaFile(path=str(paths.video), path_key=path_key(paths.video), library_id=1)
    meta = Metadata(number="MIDV-123", thumb_urls=["https://s/t.jpg"], poster_urls=["https://s/p.jpg"])

    result = await execute_file_operations(
        media_file=mf,
        metadata=meta,
        paths=paths,
        move_mode=MoveMode.MOVE,
        resource_store=resource_store,
        file_info=parse_file_info(paths.video),
        web_client=client,
        config=HotSettings(),
        copy_resources=[DownloadableResource.poster],
    )

    assert result.outcome is PlaceOutcome.PLACED
    assert not paths.thumb.exists()
    assert paths.poster.exists()
    assert paths.fanart.exists() is pre_existing
    if before is not None:
        assert _pixel(paths.fanart) == before


@pytest.mark.skipif(sys.platform == "win32", reason="Windows 无 POSIX 权限位")
def test_write_into_library_takes_permissions_from_target(tmp_path: Path) -> None:
    """模式位来自目标目录, 不继承源文件."""
    source = tmp_path / "src.jpg"
    source.write_bytes(b"image")
    source.chmod(0o600)
    probe = tmp_path / "probe"
    probe.write_bytes(b"")
    target = tmp_path / "dst.jpg"

    _write_into_library(source, target)

    assert target.read_bytes() == b"image"
    assert target.stat().st_mode & 0o777 == probe.stat().st_mode & 0o777


@pytest.mark.skipif(sys.platform == "win32", reason="Windows 无 POSIX 权限位")
def test_write_into_library_rewrites_existing_artifact(tmp_path: Path) -> None:
    """目标已存在时按新文件重写, 旧产物的模式位不保留."""
    source = tmp_path / "src.jpg"
    source.write_bytes(b"new")
    probe = tmp_path / "probe"
    probe.write_bytes(b"")
    target = tmp_path / "dst.jpg"
    target.write_bytes(b"old")
    target.chmod(0o600)

    _write_into_library(source, target)

    assert target.read_bytes() == b"new"
    assert target.stat().st_mode & 0o777 == probe.stat().st_mode & 0o777


def test_write_into_library_fails_on_write_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """写入失败时带上路径记一条错误日志并上报, 不留残骸."""
    source = tmp_path / "src.jpg"
    source.write_bytes(b"image")
    target = tmp_path / "dst.jpg"
    recorded: list[tuple[str, dict[str, object]]] = []

    def reject(*args: object, **kwargs: object) -> Path:
        raise OSError(5, "Input/output error")

    def record(event: str, **fields: object) -> None:
        recorded.append((event, fields))

    monkeypatch.setattr("amane.handlers.file.fsops.copy_content", reject)
    monkeypatch.setattr("amane.handlers.file.logger.error", record)

    with pytest.raises(OSError):
        _write_into_library(source, target)

    assert not target.exists()
    assert [p.name for p in tmp_path.iterdir()] == ["src.jpg"]
    assert [(event, fields["source"], fields["target"]) for event, fields in recorded] == [
        ("library write failed", str(source), str(target))
    ]


@pytest.mark.asyncio
async def test_extrafanart_names_follow_library_template(resource_store: ResourceStore, tmp_path: Path):
    """剧照文件名按库模板逐张渲染; 宽度由本轮数量决定."""
    client = cast("WebClient", FakeClient())
    root = tmp_path / "lib"
    root.mkdir()
    src = tmp_path / "src" / "MIDV-123.mp4"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"movie")

    mf = MediaFile(path=str(src), path_key=path_key(src), library_id=1)
    meta = Metadata(
        number="MIDV-123",
        extrafanart_urls={"dmm": [f"https://s/e{i}.jpg" for i in range(1, 11)]},
    )
    lib = Library(
        name="t",
        path=str(root),
        video_template="{number}/{number}.{ext}",
        extrafanart_name_template="{number}-{index_padded}.jpg",
    )
    paths = resolve_paths(lib, meta, ext="mp4", source_path=src)

    result = await execute_file_operations(
        media_file=mf,
        metadata=meta,
        paths=paths,
        move_mode=MoveMode.COPY,
        resource_store=resource_store,
        file_info=parse_file_info(src),
        web_client=client,
        config=HotSettings(),
        library=lib,
    )

    assert result.outcome is PlaceOutcome.PLACED
    names = sorted(p.name for p in paths.extrafanart_dir.iterdir())
    assert len(names) == 10
    assert names[0] == "MIDV-123-01.jpg"
    assert names[-1] == "MIDV-123-10.jpg"


@pytest.mark.parametrize(("keep", "expected"), [(False, ["1.jpg", "2.jpg", "99.jpg"]), (True, ["99.jpg"])])
@pytest.mark.asyncio
async def test_existing_stills_in_dir_are_left_alone(
    resource_store: ResourceStore, tmp_path: Path, keep: bool, expected: list[str]
):
    """换模板或张数跨位数后旧名字留在目录里, 不清理目录. keep 时已有剧照视为一整套, 不混入新图."""
    client = cast("WebClient", FakeClient())
    root = tmp_path / "lib"
    root.mkdir()
    src = tmp_path / "src" / "MIDV-123.mp4"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"movie")

    mf = MediaFile(path=str(src), path_key=path_key(src), library_id=1)
    meta = Metadata(number="MIDV-123", extrafanart_urls={"dmm": ["https://s/e1.jpg", "https://s/e2.jpg"]})
    lib = Library(name="t", path=str(root), video_template="{number}/{number}.{ext}")
    paths = resolve_paths(lib, meta, ext="mp4", source_path=src)
    paths.extrafanart_dir.mkdir(parents=True)
    stale = paths.extrafanart_dir / "99.jpg"
    stale.write_bytes(b"old")

    result = await execute_file_operations(
        media_file=mf,
        metadata=meta,
        paths=paths,
        move_mode=MoveMode.COPY,
        resource_store=resource_store,
        file_info=parse_file_info(src),
        web_client=client,
        config=HotSettings(scraping=ScrapingConfig(keep_existing_images=keep)),
        library=lib,
    )

    assert result.outcome is PlaceOutcome.PLACED
    assert stale.exists()
    assert sorted(p.name for p in paths.extrafanart_dir.iterdir()) == expected


@pytest.mark.asyncio
async def test_extrafanart_names_fall_back_without_library(resource_store: ResourceStore, tmp_path: Path):
    """未带库列时用默认模板, 与传入路径时的默认输出一致."""
    client = cast("WebClient", FakeClient())
    root = tmp_path / "lib"
    root.mkdir()
    src = tmp_path / "src" / "MIDV-123.mp4"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"movie")

    mf = MediaFile(path=str(src), path_key=path_key(src), library_id=1)
    meta = Metadata(number="MIDV-123", extrafanart_urls={"dmm": ["https://s/e1.jpg", "https://s/e2.jpg"]})
    lib = Library(name="t", path=str(root), video_template="{number}/{number}.{ext}")
    paths = resolve_paths(lib, meta, ext="mp4", source_path=src)

    result = await execute_file_operations(
        media_file=mf,
        metadata=meta,
        paths=paths,
        move_mode=MoveMode.COPY,
        resource_store=resource_store,
        file_info=parse_file_info(src),
        web_client=client,
        config=HotSettings(),
    )

    assert result.outcome is PlaceOutcome.PLACED
    assert sorted(p.name for p in paths.extrafanart_dir.iterdir()) == ["1.jpg", "2.jpg"]


@pytest.mark.parametrize(
    ("backup_existing", "existing", "old_backup", "expected_backup"),
    [
        # 首次覆盖: 原件改名为备份.
        (True, "原件", None, "原件"),
        # 已有备份: 现有 NFO 是本程序写的, 直接覆盖, 备份保持最早的原件.
        (True, "上次写出", "原件", "原件"),
        # 没有旧 NFO 时不产生备份.
        (True, None, None, None),
        (False, "原件", None, None),
    ],
)
@pytest.mark.asyncio
async def test_nfo_backup_before_overwrite(
    resource_store: ResourceStore,
    tmp_path: Path,
    backup_existing: bool,
    existing: str | None,
    old_backup: str | None,
    expected_backup: str | None,
) -> None:
    paths = _paths(tmp_path / "out")
    paths.video.parent.mkdir(parents=True)
    paths.video.write_bytes(b"movie")
    backup = paths.nfo.with_name("MIDV-123.nfo.bak")
    if existing is not None:
        paths.nfo.write_text(existing, encoding="utf-8")
    if old_backup is not None:
        backup.write_text(old_backup, encoding="utf-8")

    result = await execute_file_operations(
        media_file=MediaFile(path=str(paths.video), path_key=path_key(paths.video), library_id=1),
        metadata=Metadata(number="MIDV-123", title="新标题"),
        paths=paths,
        move_mode=MoveMode.MOVE,
        resource_store=resource_store,
        file_info=parse_file_info(paths.video),
        download_images=False,
        config=HotSettings(nfo=NfoConfig(backup_existing=backup_existing)),
    )

    assert result.outcome is PlaceOutcome.PLACED
    assert "新标题" in paths.nfo.read_text(encoding="utf-8")
    assert (backup.read_text(encoding="utf-8") if backup.exists() else None) == expected_backup


async def _organize_images(
    resource_store: ResourceStore,
    src: Path,
    paths: ResolvedPaths,
    *,
    keep: bool,
    batch: TrashBatch | None,
    library: Library | None,
    poster_urls: list[str] | None = None,
    scraping: ScrapingConfig | None = None,
    content_type: ContentType = ContentType.WESTERN,
    watermark_dir: Path | None = None,
) -> None:
    """原地整理一次, 图片来源固定 (thumb / poster / trailer)."""
    meta = Metadata(
        number="MIDV-123",
        content_type=content_type,
        thumb_urls=["https://s/t.jpg"],
        poster_urls=["https://s/p.jpg"] if poster_urls is None else poster_urls,
        trailer_urls=["https://s/trailer.mp4"],
    )
    scraping = scraping or ScrapingConfig()
    media = MediaFile(
        path=str(src), path_key=path_key(src), library_id=1, has_external_subtitle=watermark_dir is not None
    )
    result = await execute_file_operations(
        media_file=media,
        metadata=meta,
        paths=paths,
        move_mode=MoveMode.MOVE,
        resource_store=resource_store,
        file_info=parse_file_info(src, has_subtitle=media.has_subtitle),
        web_client=cast("WebClient", FakeClient()),
        config=HotSettings(
            scraping=scraping.model_copy(update={"keep_existing_images": keep}),
            watermark=WatermarkConfig(enabled=watermark_dir is not None, scale=0.2, targets=list(WatermarkTarget)),
        ),
        library=library,
        trash_batch=batch,
        watermark_dir=watermark_dir,
    )
    assert result.outcome is PlaceOutcome.PLACED


def _library_case(tmp_path: Path) -> tuple[Path, Path, Library, ResolvedPaths]:
    root = tmp_path / "lib"
    root.mkdir()
    src = tmp_path / "src" / "MIDV-123.mp4"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"movie")
    lib = Library(name="t", path=str(root), video_template="{number}/{number}.{ext}")
    paths = resolve_paths(lib, Metadata(number="MIDV-123"), ext="mp4", source_path=src)
    paths.video.parent.mkdir(parents=True)
    # 视频已在目标路径上 (重跑整理的常态): 可以对同一目标反复整理.
    paths.video.write_bytes(b"movie")
    return root, paths.video, lib, paths


def _batch_dirs(trash: Path) -> list[Path]:
    return sorted(p for p in trash.iterdir() if p.is_dir()) if trash.is_dir() else []


@pytest.mark.parametrize("in_library", [True, False])
@pytest.mark.asyncio
async def test_replaced_images_move_to_trash(resource_store: ResourceStore, tmp_path: Path, in_library: bool) -> None:
    """关闭保留时旧图与旧预告片按批次挪进回收目录: 库内在库根下并保留相对路径, 库外在目标目录旁."""
    root, src, lib, paths = _library_case(tmp_path)
    if not in_library:
        out = tmp_path / "linktree"
        paths = _paths(out)
        paths.video.parent.mkdir(parents=True)
    stale = (paths.thumb, paths.poster, paths.fanart)
    before = {}
    for image in stale:
        Image.new("RGB", (800, 538), "red").save(image)
        before[image] = _pixel(image)
    paths.trailer.write_bytes(b"old trailer")
    await _seed_trailer(resource_store)
    batch = TrashBatch.start(TrashBatchKind.ORGANIZE)

    await _organize_images(resource_store, src, paths, keep=False, batch=batch, library=lib)

    trash = root / TRASH_DIRNAME if in_library else paths.thumb.parent / TRASH_DIRNAME
    (batch_dir,) = _batch_dirs(trash)
    assert batch_dir.name == batch.started_at.strftime("%Y%m%d-%H%M%S")
    manifest = TrashBatchManifest.model_validate_json((batch_dir / BATCH_MANIFEST_NAME).read_bytes())
    assert manifest.kind is TrashBatchKind.ORGANIZE
    base = batch_dir / "MIDV-123" if in_library else batch_dir
    for image in stale:
        assert _pixel(base / image.name) == before[image]
        assert _pixel(image) != before[image]
    assert (base / "trailer.mp4").read_bytes() == b"old trailer"
    assert paths.trailer.read_bytes() == b"video"


@pytest.mark.parametrize("keep", [True, False])
@pytest.mark.asyncio
async def test_trash_not_created_when_nothing_replaced(
    resource_store: ResourceStore, tmp_path: Path, keep: bool
) -> None:
    """keep 开启时不动旧图; 关闭但旧文件与新文件字节相同 (重跑整理) 时同样不进回收目录."""
    root, src, lib, paths = _library_case(tmp_path)
    await _organize_images(resource_store, src, paths, keep=False, batch=None, library=lib)
    if keep:
        Image.new("RGB", (800, 538), "red").save(paths.thumb)

    await _organize_images(resource_store, src, paths, keep=keep, batch=TrashBatch.start(), library=lib)

    assert not (root / TRASH_DIRNAME).exists()


@pytest.mark.asyncio
async def test_trash_name_conflict_gets_suffix(resource_store: ResourceStore, tmp_path: Path) -> None:
    """同一批次内同一路径再次被替换时, 文件名在扩展名前加序号."""
    root, src, lib, paths = _library_case(tmp_path)
    batch = TrashBatch.start(TrashBatchKind.ORGANIZE)
    for color in ("red", "green"):
        Image.new("RGB", (800, 538), color).save(paths.thumb)
        await _organize_images(resource_store, src, paths, keep=False, batch=batch, library=lib)

    (batch_dir,) = _batch_dirs(root / TRASH_DIRNAME)
    names = sorted(p.name for p in (batch_dir / "MIDV-123").glob("thumb*"))
    assert names == ["thumb (1).jpg", "thumb.jpg"]
    assert _pixel(batch_dir / "MIDV-123" / "thumb.jpg")[0] > 200
    assert _pixel(batch_dir / "MIDV-123" / "thumb (1).jpg")[1] > 100


@pytest.mark.asyncio
async def test_replaced_poster_crop_moves_old_poster(resource_store: ResourceStore, tmp_path: Path) -> None:
    """海报由封面裁切覆盖时, 不比较内容, 旧海报直接挪进回收目录."""
    root, src, lib, paths = _library_case(tmp_path)
    Image.new("RGB", (379, 538), "red").save(paths.poster)

    await _organize_images(
        resource_store,
        src,
        paths,
        keep=False,
        batch=TrashBatch.start(),
        library=lib,
        poster_urls=[],
        scraping=ScrapingConfig(verify_cover=False),
        content_type=ContentType.CENSORED,
    )

    (batch_dir,) = _batch_dirs(root / TRASH_DIRNAME)
    assert _pixel(batch_dir / "MIDV-123" / "poster.jpg")[0] > 200
    assert _pixel(paths.poster)[2] > 200


@pytest.mark.asyncio
async def test_trash_move_failure_keeps_original(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """挪进回收目录失败时抛错, 原图保持不变."""
    _root, src, lib, paths = _library_case(tmp_path)
    Image.new("RGB", (800, 538), "red").save(paths.thumb)

    def broken(source: Path, dest: Path) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr("amane.library.trash._move", broken)

    with pytest.raises(OSError, match="denied"):
        await _organize_images(resource_store, src, paths, keep=False, batch=TrashBatch.start(), library=lib)

    assert _pixel(paths.thumb)[0] > 200


@pytest.mark.parametrize("cropped", [False, True])
@pytest.mark.asyncio
async def test_rerun_does_not_pile_up_trash(resource_store: ResourceStore, tmp_path: Path, cropped: bool) -> None:
    """水印开启或海报由封面裁切时, 重跑整理产物逐字节不变: 不进回收目录, 水印也只有一层."""
    root, src, lib, paths = _library_case(tmp_path)
    user_dir = tmp_path / "watermarks"
    user_dir.mkdir()
    Image.new("RGBA", (40, 20), (255, 0, 0, 255)).save(user_dir / "subtitle.png")
    options: dict = {"watermark_dir": user_dir}
    if cropped:
        options |= {
            "poster_urls": [],
            "scraping": ScrapingConfig(verify_cover=False),
            "content_type": ContentType.CENSORED,
        }

    snapshots = []
    for _ in range(3):
        await _organize_images(resource_store, src, paths, keep=False, batch=TrashBatch.start(), library=lib, **options)
        snapshots.append((paths.thumb.read_bytes(), paths.poster.read_bytes()))

    assert not (root / TRASH_DIRNAME).exists()
    assert snapshots[0] == snapshots[1] == snapshots[2]
    with Image.open(paths.thumb) as img:
        stamped = img.convert("RGB").getpixel((20, 20))
    assert isinstance(stamped, tuple)
    assert stamped[0] > 180  # 水印确实打上了


@pytest.mark.asyncio
async def test_poster_crop_failure_keeps_existing_poster(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """裁切返回失败时旧海报原样留在库内, 不进回收目录, 也不写出半成品."""
    root, src, lib, paths = _library_case(tmp_path)
    Image.new("RGB", (379, 538), "red").save(paths.poster)
    old = paths.poster.read_bytes()
    monkeypatch.setattr("amane.handlers.file.crop_poster", lambda *args, **kwargs: False)

    await _organize_images(
        resource_store,
        src,
        paths,
        keep=False,
        batch=TrashBatch.start(),
        library=lib,
        poster_urls=[],
        scraping=ScrapingConfig(verify_cover=False),
        content_type=ContentType.CENSORED,
    )

    assert paths.poster.read_bytes() == old
    assert not (root / TRASH_DIRNAME).exists()


@pytest.mark.asyncio
async def test_write_failure_restores_replaced_file(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧文件已挪进回收目录后写入新文件失败: 旧文件放回原位, 异常继续抛出."""
    _root, src, lib, paths = _library_case(tmp_path)
    Image.new("RGB", (800, 538), "red").save(paths.thumb)
    old = paths.thumb.read_bytes()

    def broken(source: Path, target: Path, library_root: Path | None = None, kind: object = None) -> None:
        target.unlink(missing_ok=True)
        target.write_bytes(b"partial")
        raise OSError("disk full")

    monkeypatch.setattr("amane.handlers.file._write_into_library", broken)

    with pytest.raises(OSError, match="disk full"):
        await _organize_images(resource_store, src, paths, keep=False, batch=TrashBatch.start(), library=lib)

    assert paths.thumb.read_bytes() == old


@pytest.mark.parametrize(("name", "label"), [("MIDV-123-1080p.mp4", "1080P"), ("MIDV-123-4K.mp4", "2160P")])
@pytest.mark.asyncio
async def test_nfo_has_definition_tag(resource_store: ResourceStore, tmp_path: Path, name: str, label: str):
    """整理写出的 NFO 带文件名里检出的分辨率显示档位."""
    src = tmp_path / "src" / name
    src.parent.mkdir(parents=True)
    src.write_bytes(b"movie")

    paths = _paths(tmp_path / "out")
    result = await execute_file_operations(
        media_file=MediaFile(path=str(src), path_key=path_key(src), library_id=1),
        metadata=Metadata(number="MIDV-123", title="T"),
        paths=paths,
        move_mode=MoveMode.COPY,
        resource_store=resource_store,
        file_info=parse_file_info(src),
        download_images=False,
        config=HotSettings(nfo=NfoConfig()),
    )
    assert result.outcome is PlaceOutcome.PLACED
    assert f"<tag>分辨率:{label}</tag>" in paths.nfo.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("fps", "tags", "size", "manual", "expect_fps", "expect_3d"),
    [
        (None, [], None, None, None, None),
        (23.976, [], None, None, "帧率:24fps", None),
        (59.94, [], (1920, 1080), None, "帧率:60fps", None),  # 2D 不猜测 3D
        (30.0, ["VR"], (3840, 1920), None, "帧率:30fps", None),  # 程序猜的不写 (用户 12-08: 手动选)
        (30.0, ["VR"], (3840, 1920), StereoFormat.FSBS, "帧率:30fps", "FSBS"),  # 手动选的写
        (30.0, ["VR"], (1920, 1080), None, "帧率:30fps", None),  # 比例不像立体
        (30.0, ["VR"], (3840, 1920), StereoFormat.NONE, "帧率:30fps", None),  # 手动 NONE 不写
        (30.0, [], None, StereoFormat.HTAB, "帧率:30fps", "HTAB"),  # 手动值不依赖 VR
        (0.0, [], None, None, None, None),  # 非正帧率无标称值
    ],
)
@pytest.mark.asyncio
async def test_nfo_has_frame_rate_and_format3d(
    resource_store: ResourceStore,
    tmp_path: Path,
    fps: float | None,
    tags: list[str],
    size: tuple[int, int] | None,
    manual: StereoFormat | None,
    expect_fps: str | None,
    expect_3d: str | None,
):
    """整理写出的 NFO 带实测帧率标签与有效 3D 格式 (手动值优先, VR 才猜测, NONE 不写)."""
    src = tmp_path / "src" / "MIDV-123.mp4"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"movie")

    paths = _paths(tmp_path / "out")
    media = MediaFile(
        path=str(src),
        path_key=path_key(src),
        library_id=1,
        video_frame_rate=fps,
        video_width=size[0] if size else None,
        video_height=size[1] if size else None,
        stereo_format=manual,
    )
    result = await execute_file_operations(
        media_file=media,
        metadata=Metadata(number="MIDV-123", title="T", tags=tags),
        paths=paths,
        move_mode=MoveMode.COPY,
        resource_store=resource_store,
        file_info=parse_file_info(src),
        download_images=False,
        config=HotSettings(nfo=NfoConfig()),
    )
    assert result.outcome is PlaceOutcome.PLACED
    content = paths.nfo.read_text(encoding="utf-8")
    assert (f"<tag>{expect_fps}</tag>" in content) if expect_fps else ("<tag>帧率:" not in content)
    assert (f"<format3d>{expect_3d}</format3d>" in content) if expect_3d else ("<format3d>" not in content)


def _placer(tmp_path: Path, *, keep: bool = False, content_type: ContentType = ContentType.CENSORED, **scraping):
    return LibraryImagePlacer(
        config=HotSettings(scraping=ScrapingConfig(verify_cover=False, **scraping)),
        file_info=None,
        content_type=content_type,
        watermark_dir=None,
        library_root=tmp_path / "lib",
        trash_batch=TrashBatch.start(TrashBatchKind.UNKNOWN),
        keep=keep,
    )


def test_placer_place_results(tmp_path: Path) -> None:
    """place: 新目标写入; 相同不动; 不同则旧图进回收批次; keep 时已存在的原样保留."""
    (tmp_path / "lib").mkdir()
    blue, red = tmp_path / "blue.jpg", tmp_path / "red.jpg"
    Image.new("RGB", (40, 30), "blue").save(blue)
    Image.new("RGB", (40, 30), "red").save(red)
    target = tmp_path / "lib" / "a" / "thumb.jpg"
    with _placer(tmp_path) as placer:
        assert placer.place(blue, target) is PlaceResult.WRITTEN
        assert placer.place(blue, target) is PlaceResult.UNCHANGED
        assert placer.place(red, target) is PlaceResult.WRITTEN
    assert target.read_bytes() == red.read_bytes()
    with _placer(tmp_path, keep=True) as placer:
        assert placer.place(blue, target) is PlaceResult.KEPT
    assert target.read_bytes() == red.read_bytes()


@pytest.mark.parametrize(
    ("content_type", "crop_poster_on", "cover_size", "expected"),
    [
        (ContentType.CENSORED, True, (800, 538), PlaceResult.WRITTEN),
        (ContentType.CENSORED, False, (800, 538), PlaceResult.NOT_CROPPABLE),
        (ContentType.WESTERN, True, (800, 538), PlaceResult.NOT_CROPPABLE),
    ],
)
def test_placer_cropped_poster_results(
    tmp_path: Path, content_type: ContentType, crop_poster_on: bool, cover_size: tuple[int, int], expected: PlaceResult
) -> None:
    (tmp_path / "lib").mkdir()
    thumb = tmp_path / "thumb.jpg"
    Image.new("RGB", cover_size, "blue").save(thumb)
    target = tmp_path / "lib" / "poster.jpg"
    with _placer(tmp_path, content_type=content_type, crop_poster=crop_poster_on) as placer:
        assert placer.place_cropped_poster(thumb, target) is expected
        if expected is PlaceResult.WRITTEN:
            assert placer.place_cropped_poster(thumb, target) is PlaceResult.UNCHANGED
    assert target.exists() is (expected is PlaceResult.WRITTEN)


def test_placer_cropped_poster_failure_keeps_existing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "lib").mkdir()
    thumb = tmp_path / "thumb.jpg"
    Image.new("RGB", (800, 538), "blue").save(thumb)
    target = tmp_path / "lib" / "poster.jpg"
    target.write_bytes(b"old")
    monkeypatch.setattr("amane.handlers.file.crop_poster", lambda *args, **kwargs: False)
    with _placer(tmp_path) as placer:
        assert placer.place_cropped_poster(thumb, target) is PlaceResult.CROP_FAILED
    assert target.read_bytes() == b"old"


# --- 预告片缓存: 写进库并校验无误后清掉 ---

TRAILER_URL = "https://s/trailer.mp4"


class _CountingClient(FakeClient):
    def __init__(self) -> None:
        super().__init__()
        self.downloads: list[str] = []

    async def download(self, url: str, dest: Path, **kwargs) -> bool:
        self.downloads.append(url)
        return await super().download(url, dest, **kwargs)


async def _organize_trailer(
    store: ResourceStore,
    tmp_path: Path,
    *,
    keep: bool = False,
    seed: bool = True,
    existing: bytes | None = None,
    client: _CountingClient | None = None,
) -> tuple[ResolvedPaths, _CountingClient, PlaceOutcome]:
    client = client or _CountingClient()
    if seed:
        assert await store.acquire(TRAILER_URL, cast("WebClient", FakeClient())) is not None
    src = tmp_path / "src" / "MIDV-123.mp4"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"movie")
    paths = _paths(tmp_path / "out")
    if existing is not None:
        paths.trailer.parent.mkdir(parents=True)
        paths.trailer.write_bytes(existing)
    result = await execute_file_operations(
        media_file=MediaFile(path=str(src), path_key=path_key(src), library_id=1),
        metadata=Metadata(number="MIDV-123", thumb_urls=["https://s/t.jpg"], trailer_urls=[TRAILER_URL]),
        paths=paths,
        move_mode=MoveMode.COPY,
        resource_store=store,
        file_info=parse_file_info(src),
        web_client=cast("WebClient", client),
        config=HotSettings(scraping=ScrapingConfig(keep_existing_images=keep)),
    )
    return paths, client, result.outcome


async def _cached(store: ResourceStore) -> bool:
    return await store.get_by_url(TRAILER_URL) is not None


@pytest.mark.parametrize(
    ("existing", "keep", "placed", "expected"),
    [
        pytest.param(None, False, True, b"video", id="written"),
        pytest.param(b"video", False, True, b"video", id="unchanged"),
        pytest.param(b"old trailer", False, True, b"video", id="replaced"),
        pytest.param(b"old trailer", True, False, b"old trailer", id="kept"),
    ],
)
@pytest.mark.asyncio
async def test_trailer_cache_kept_and_marked_after_verified_placement(
    resource_store: ResourceStore,
    tmp_path: Path,
    existing: bytes | None,
    keep: bool,
    placed: bool,
    expected: bytes,
) -> None:
    """WRITTEN / UNCHANGED 校验后: 本机文件与记录都还在, 只在 meta 记下库内位置 (到期再清); KEPT 不记."""
    cache_file = await resource_store.acquire(TRAILER_URL, cast("WebClient", FakeClient()))
    assert cache_file is not None
    paths, _, outcome = await _organize_trailer(resource_store, tmp_path, keep=keep, seed=False, existing=existing)
    assert outcome is PlaceOutcome.PLACED
    assert paths.trailer.read_bytes() == expected
    record = await resource_store.get_by_url(TRAILER_URL)
    assert record is not None
    assert cache_file.exists()
    assert bool(record.meta.get("placed")) is placed
    if placed:
        assert [p["path"] for p in record.meta["placed"]] == [str(paths.trailer)]


@pytest.mark.parametrize("written", [b"VIDEO", b"vid", b""], ids=["same-size-other-hash", "other-size", "empty"])
@pytest.mark.asyncio
async def test_trailer_cache_kept_when_library_file_differs(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: bytes
) -> None:
    """库内文件与缓存大小或哈希不一致时不清缓存."""

    def corrupt(source: Path, target: Path, library_root: Path | None = None, kind: object = None) -> None:
        target.write_bytes(written if target.name == "trailer.mp4" else source.read_bytes())

    monkeypatch.setattr("amane.handlers.file._write_into_library", corrupt)
    paths, _, outcome = await _organize_trailer(resource_store, tmp_path)
    assert outcome is PlaceOutcome.PLACED
    assert paths.trailer.read_bytes() == written
    assert await _cached(resource_store)


@pytest.mark.parametrize(
    ("existing", "downloads"),
    [
        pytest.param(b"old trailer", 0, id="already-in-library"),
        pytest.param(None, 1, id="not-in-library"),
        pytest.param(b"", 1, id="empty-in-library"),
    ],
)
@pytest.mark.asyncio
async def test_trailer_not_downloaded_again_when_already_in_library(
    resource_store: ResourceStore, tmp_path: Path, existing: bytes | None, downloads: int
) -> None:
    """缓存没有时: 库内已有非空预告片则不下载并原样保留, 没有或为空才下载 (随后清缓存)."""
    paths, client, outcome = await _organize_trailer(resource_store, tmp_path, seed=False, existing=existing)
    assert outcome is PlaceOutcome.PLACED
    assert len(client.downloads) == downloads + 1  # 另有一次是封面
    assert (TRAILER_URL in client.downloads) is bool(downloads)
    assert paths.trailer.read_bytes() == (existing if downloads == 0 else b"video")
    assert paths.thumb.exists()
    # 库里已有时没有下载也没有记录; 现场下载的则保留记录与本机文件, 等到期清理.
    assert (await _cached(resource_store)) is bool(downloads)


@pytest.mark.asyncio
async def test_trailer_vanished_cache_only_skips_trailer(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """放置时缓存文件已被并发任务清掉: 只跳过预告片, 封面照常, 任务不失败."""
    original = LibraryImagePlacer.place

    def place(
        self: LibraryImagePlacer,
        source: Path,
        target: Path,
        *,
        cover: WatermarkTarget | None = None,
        kind: object = None,
    ) -> PlaceResult:
        if target.name == "trailer.mp4":
            source.unlink()
        return original(self, source, target, cover=cover)

    monkeypatch.setattr(LibraryImagePlacer, "place", place)
    paths, _, outcome = await _organize_trailer(resource_store, tmp_path)
    assert outcome is PlaceOutcome.PLACED
    assert not paths.trailer.exists()
    assert paths.thumb.exists()


@pytest.mark.asyncio
async def test_trailer_mark_failure_does_not_fail_organize(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """记落盘位置出错只记 warning, 整理照常成功."""
    calls: list[str] = []

    async def boom(url: str, path: object, **_kwargs: object) -> None:
        calls.append(url)
        raise PermissionError("file in use")

    monkeypatch.setattr(resource_store, "mark_placed", boom)
    paths, _, outcome = await _organize_trailer(resource_store, tmp_path)
    assert outcome is PlaceOutcome.PLACED
    assert paths.trailer.read_bytes() == b"video"
    assert calls == [TRAILER_URL]


@pytest.mark.asyncio
async def test_organize_image_downloads_carry_subject_and_site(resource_store: ResourceStore, tmp_path: Path):
    """建议 8: 整理时补下载的图包也记下载记录, 带这部片 (番号、metadata_id) 与网址出自的站, 不是无主的."""
    from amane.lineage import append_only as ao
    from amane.sources import runtime as sources_runtime
    from amane.sources.store import SourcesStore

    store = SourcesStore(tmp_path / "sources.db")
    sources_runtime.set_store(store)
    try:
        src = tmp_path / "src" / "MIDV-123.mp4"
        src.parent.mkdir(parents=True)
        src.write_bytes(b"movie")
        meta = Metadata(
            id=42,
            number="MIDV-123",
            thumb_urls=["https://s/t.jpg"],
            raw={"dmm": {"thumb_urls": ["https://s/t.jpg"]}},
        )
        result = await execute_file_operations(
            media_file=MediaFile(path=str(src), path_key=path_key(src), library_id=1),
            metadata=meta,
            paths=_paths(tmp_path / "out"),
            move_mode=MoveMode.COPY,
            resource_store=resource_store,
            file_info=parse_file_info(src),
            web_client=cast("WebClient", FakeClient()),
            config=HotSettings(),
        )
        assert result.outcome is PlaceOutcome.PLACED
        await store.flush()
        rows = await ao.history_rows(await store.connection(), "resource_fetches", {"url": "https://s/t.jpg"})
        assert rows and all(
            (r["subject_kind"], r["subject_key"], r["metadata_id"], r["site_key"]) == ("movie", "MIDV-123", 42, "dmm")
            for r in rows
        )
    finally:
        sources_runtime.set_store(None)
        await store.close()


_BIF_NAMES = ("old-name-320-10.bif", "OLD-NAME-640-5.BIF", "old-name2-320-10.bif", "old-name.bif", "other-320-10.bif")
"""前两个属于 old-name.mp4; 其余是另一部片 / 不是缩略图轨的写法, 不能被带走."""


@pytest.mark.parametrize(
    ("carry", "mode", "occupied", "carried", "left"),
    [
        # 关闭: 一个都不动.
        (False, MoveMode.MOVE, False, (), _BIF_NAMES),
        # 移动: 属于它的两个按新名落到视频旁, 宽度与间隔段原样保留, 源目录不再有.
        (
            True,
            MoveMode.MOVE,
            False,
            ("MIDV-123-320-10.bif", "MIDV-123-640-5.BIF"),
            ("old-name2-320-10.bif", "old-name.bif", "other-320-10.bif"),
        ),
        # 复制: 新位置有一份, 源目录原样.
        (True, MoveMode.COPY, False, ("MIDV-123-320-10.bif", "MIDV-123-640-5.BIF"), _BIF_NAMES),
        # 目标已被占用: 不覆盖, 源文件留在原处, 整理仍算成功.
        (
            True,
            MoveMode.MOVE,
            True,
            ("MIDV-123-640-5.BIF",),
            ("old-name-320-10.bif", "old-name2-320-10.bif", "old-name.bif", "other-320-10.bif"),
        ),
    ],
)
@pytest.mark.asyncio
async def test_bif_follows_video(
    resource_store: ResourceStore,
    tmp_path: Path,
    carry: bool,
    mode: MoveMode,
    occupied: bool,
    carried: tuple[str, ...],
    left: tuple[str, ...],
) -> None:
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    src = src_dir / "old-name.mp4"
    src.write_bytes(b"movie")
    for name in _BIF_NAMES:
        (src_dir / name).write_bytes(name.encode())
    paths = _paths(tmp_path / "out")
    if occupied:
        paths.video.parent.mkdir(parents=True)
        (paths.video.parent / "MIDV-123-320-10.bif").write_bytes(b"emby made it again")

    result = await execute_file_operations(
        media_file=MediaFile(path=str(src), path_key=path_key(src), library_id=1),
        metadata=Metadata(number="MIDV-123", title="T"),
        paths=paths,
        move_mode=mode,
        resource_store=resource_store,
        file_info=parse_file_info(src),
        web_client=cast("WebClient", FakeClient()),
        config=HotSettings(media_server=MediaServerConfig(carry_bif=carry)),
        download_images=False,
        write_nfo=False,
    )

    assert result.outcome is PlaceOutcome.PLACED
    out_bifs = {p.name for p in paths.video.parent.iterdir() if p.suffix.lower() == ".bif"}
    expected_out = set(carried) | ({"MIDV-123-320-10.bif"} if occupied else set())
    assert out_bifs == expected_out
    assert {p.name for p in src_dir.iterdir() if p.suffix.lower() == ".bif"} == set(left)
    origin = {"MIDV-123-320-10.bif": "old-name-320-10.bif", "MIDV-123-640-5.BIF": "OLD-NAME-640-5.BIF"}
    for name in carried:
        assert (paths.video.parent / name).read_bytes() == origin[name].encode()
    if occupied:
        assert (paths.video.parent / "MIDV-123-320-10.bif").read_bytes() == b"emby made it again"
