"""线上拿不到可用资源时, 整理回退到源目录里旧刮削留下的资源 (复制, 不移动)."""

from pathlib import Path
from typing import cast

import pytest
from PIL import Image

from amane.config import HotSettings
from amane.db.models import Library, MediaFile, Metadata
from amane.handlers.file import execute_file_operations
from amane.media import ResourceStore
from amane.net.http import WebClient
from amane.organize import MoveMode, PlaceOutcome, resolve_paths
from amane.organize.legacy_assets import find_legacy_assets
from amane.parsing import parse_file_info

PLACEHOLDER_URL = "https://pics.dmm.co.jp/mono/movie/adult/now_printing/now_printing.jpg"


class _Client:
    """``mode``: ok = 写蓝图; fail = 下载失败; placeholder = 终址是占位图, 与真实下载通道一样放弃."""

    def __init__(self, mode: str = "ok") -> None:
        self.mode = mode
        self.calls: list[str] = []

    async def download(self, url: str, dest: Path, **kwargs) -> bool:
        self.calls.append(url)
        if self.mode == "fail":
            return False
        if self.mode == "placeholder":
            kwargs["reject_final_url"](PLACEHOLDER_URL)
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        if url.endswith(".mp4"):
            dest.write_bytes(b"online-video")
        else:
            Image.new("RGB", (800, 538), "blue").save(dest)
        return True


def _img(path: Path, color: str = "red", size: tuple[int, int] = (800, 538)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path)


def _pixel(path: Path) -> tuple[int, int, int]:
    with Image.open(path) as img:
        return cast("tuple[int, int, int]", img.convert("RGB").getpixel((0, 0)))


def _near(path: Path, expected: tuple[int, int, int]) -> bool:
    """JPEG 有损, 逐通道容差 12."""
    return all(abs(a - b) <= 12 for a, b in zip(_pixel(path), expected, strict=True))


def _lib(root: Path, **kw) -> Library:
    return Library(
        name="t",
        path=str(root),
        video_template="{number}/{number}.{ext}",
        thumb_template="{video_dir}/{video_name}-thumb.jpg",
        poster_template="{video_dir}/{video_name}-poster.jpg",
        fanart_template="{video_dir}/{video_name}-fanart.jpg",
        trailer_template="{video_dir}/{video_name}-trailer.mp4",
        extrafanart_template="{video_dir}/extrafanart",
        extrafanart_name_template="fanart{index}.jpg",
        **kw,
    )


async def _run(store: ResourceStore, src: Path, root: Path, meta: Metadata, client: _Client | None, **kw):
    lib = _lib(root)
    mf = MediaFile(path=str(src), library_id=1)
    paths = resolve_paths(lib, meta, ext=src.suffix.lstrip("."), source_path=src)
    result = await execute_file_operations(
        media_file=mf,
        metadata=meta,
        paths=paths,
        move_mode=kw.pop("move_mode", MoveMode.COPY),
        resource_store=store,
        file_info=parse_file_info(src),
        web_client=cast("WebClient", client) if client else None,
        config=HotSettings(),
        library=lib,
        **kw,
    )
    return result, paths


def _source(tmp_path: Path, name: str = "STARS-160") -> Path:
    src = tmp_path / "src" / name / f"{name}.mp4"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"movie")
    return src


@pytest.mark.parametrize("mode", ["placeholder", "fail"])
@pytest.mark.asyncio
async def test_extrafanart_falls_back_when_online_unusable(resource_store: ResourceStore, tmp_path: Path, mode: str):
    """STARS-160: 剧照 URL 全是占位图 (或下载失败) → 复制源目录的 extrafanart\\, 源文件保留."""
    src = _source(tmp_path)
    for i in range(1, 4):
        _img(src.parent / "extrafanart" / f"fanart{i}.jpg", "red")
    meta = Metadata(number="STARS-160", extrafanart_urls={"dmm": [f"https://s/e{i}.jpg" for i in range(1, 15)]})
    client = _Client(mode)

    result, paths = await _run(resource_store, src, tmp_path / "out", meta, client)

    assert result.outcome is PlaceOutcome.PLACED
    assert sorted(p.name for p in paths.extrafanart_dir.iterdir()) == ["fanart1.jpg", "fanart2.jpg", "fanart3.jpg"]
    assert _near(paths.extrafanart_dir / "fanart1.jpg", (255, 0, 0))
    assert result.legacy_resources == ["extrafanart"]


@pytest.mark.asyncio
async def test_copy_mode_keeps_source_stills(resource_store: ResourceStore, tmp_path: Path):
    """用户定: 测试阶段原目录旧文件保留. 即便视频是移动, 旧剧照 / 预告片仍留在源目录."""
    src = _source(tmp_path)
    _img(src.parent / "extrafanart" / "fanart1.jpg")
    (src.parent / "STARS-160-trailer.mp4").write_bytes(b"old-trailer")
    meta = Metadata(number="STARS-160")

    result, paths = await _run(resource_store, src, tmp_path / "out", meta, _Client(), move_mode=MoveMode.MOVE)

    assert result.outcome is PlaceOutcome.PLACED
    assert (src.parent / "extrafanart" / "fanart1.jpg").exists()
    assert (src.parent / "STARS-160-trailer.mp4").read_bytes() == b"old-trailer"
    assert paths.trailer.read_bytes() == b"old-trailer"
    assert (paths.extrafanart_dir / "fanart1.jpg").exists()


@pytest.mark.asyncio
async def test_trailer_falls_back_when_no_url(resource_store: ResourceStore, tmp_path: Path):
    """MOON-004: 线上没有预告片 URL → 复制 ``{视频名}-trailer.mp4``, 按新模板命名."""
    src = _source(tmp_path, "MOON-004")
    (src.parent / "MOON-004-trailer.mp4").write_bytes(b"old-trailer")
    meta = Metadata(number="MOON-004")

    result, paths = await _run(resource_store, src, tmp_path / "out", meta, _Client())

    assert paths.trailer.read_bytes() == b"old-trailer"
    assert result.legacy_resources == ["trailer"]
    assert (src.parent / "MOON-004-trailer.mp4").exists()


@pytest.mark.parametrize("mode", ["placeholder", "fail"])
@pytest.mark.asyncio
async def test_images_fall_back_when_online_unusable(resource_store: ResourceStore, tmp_path: Path, mode: str):
    src = _source(tmp_path)
    for name, color in (("thumb", "red"), ("poster", "green"), ("fanart", "yellow")):
        _img(src.parent / f"STARS-160-{name}.jpg", color, (379, 538) if name == "poster" else (800, 538))
    meta = Metadata(number="STARS-160", thumb_urls=["https://s/t.jpg"], poster_urls=["https://s/p.jpg"])

    result, paths = await _run(resource_store, src, tmp_path / "out", meta, _Client(mode))

    assert _near(paths.thumb, (255, 0, 0))
    assert _near(paths.poster, (0, 128, 0))
    assert paths.fanart.exists()
    assert set(result.legacy_resources) == {"thumb", "poster"}


@pytest.mark.asyncio
async def test_mdcx_unprefixed_names(resource_store: ResourceStore, tmp_path: Path):
    """旧 MDCx 命名: poster.jpg / fanart.jpg / thumb.jpg / trailer.mp4 无前缀."""
    src = _source(tmp_path)
    _img(src.parent / "thumb.jpg", "red")
    _img(src.parent / "poster.jpg", "green", (379, 538))
    (src.parent / "trailer.mp4").write_bytes(b"mdcx-trailer")
    meta = Metadata(number="STARS-160")

    result, paths = await _run(resource_store, src, tmp_path / "out", meta, _Client("fail"))

    assert _near(paths.thumb, (255, 0, 0))
    assert _near(paths.poster, (0, 128, 0))
    assert paths.trailer.read_bytes() == b"mdcx-trailer"
    assert set(result.legacy_resources) == {"thumb", "poster", "trailer"}


@pytest.mark.asyncio
async def test_fanart_substitutes_missing_thumb(resource_store: ResourceStore, tmp_path: Path):
    src = _source(tmp_path)
    _img(src.parent / "fanart.jpg", "yellow")
    result, paths = await _run(resource_store, src, tmp_path / "out", Metadata(number="STARS-160"), None)
    assert _near(paths.thumb, (255, 255, 0))
    assert _near(paths.fanart, (255, 255, 0))
    assert result.legacy_resources == ["thumb"]


@pytest.mark.asyncio
async def test_online_resources_win_over_legacy(resource_store: ResourceStore, tmp_path: Path):
    """线上有可用资源时用线上的, 不用旧的."""
    src = _source(tmp_path)
    _img(src.parent / "STARS-160-thumb.jpg", "red")
    _img(src.parent / "STARS-160-poster.jpg", "red")
    _img(src.parent / "extrafanart" / "fanart1.jpg", "red")
    (src.parent / "STARS-160-trailer.mp4").write_bytes(b"old-trailer")
    meta = Metadata(
        number="STARS-160",
        thumb_urls=["https://s/t.jpg"],
        poster_urls=["https://s/p.jpg"],
        trailer_urls=["https://s/trailer.mp4"],
        extrafanart_urls={"dmm": ["https://s/e1.jpg", "https://s/e2.jpg"]},
    )

    result, paths = await _run(resource_store, src, tmp_path / "out", meta, _Client())

    assert _near(paths.thumb, (0, 0, 255))
    assert _near(paths.poster, (0, 0, 255))
    assert paths.trailer.read_bytes() == b"online-video"
    assert len(list(paths.extrafanart_dir.iterdir())) == 2
    assert result.legacy_resources == []


@pytest.mark.asyncio
async def test_in_place_does_not_copy_onto_itself(resource_store: ResourceStore, tmp_path: Path):
    """原地整理: 源目录就是目标目录, 同一路径的文件不自复制, 剧照目录不重复加一套."""
    root = tmp_path / "lib"
    lib = _lib(root)
    meta = Metadata(number="STARS-160")
    video = root / "STARS-160" / "STARS-160.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"movie")
    paths = resolve_paths(lib, meta, ext="mp4", source_path=video)
    _img(paths.thumb, "red")
    _img(paths.poster, "green")
    _img(paths.fanart, "yellow")
    _img(paths.extrafanart_dir / "fanart1.jpg")
    paths.trailer.write_bytes(b"trailer")
    before = sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())

    result, _ = await _run(resource_store, video, root, meta, _Client("fail"), move_mode=MoveMode.MOVE)

    after = sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file() and p.suffix != ".nfo")
    assert after == [b for b in before if not b.endswith(".nfo")]
    assert result.legacy_resources == []
    assert paths.trailer.read_bytes() == b"trailer"


@pytest.mark.asyncio
async def test_reorganize_in_place_fills_missing_from_current_dir(resource_store: ResourceStore, tmp_path: Path):
    """已整理过、新位置缺资源: 原地重整时用当前目录里别名的旧文件补 (如 MDCx 无前缀 poster.jpg), 已有的不动."""
    root = tmp_path / "lib"
    lib = _lib(root)
    meta = Metadata(number="STARS-160")
    video = root / "STARS-160" / "STARS-160.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"movie")
    paths = resolve_paths(lib, meta, ext="mp4", source_path=video)
    _img(paths.thumb, "red")
    _img(paths.fanart, "red")
    _img(video.parent / "poster.jpg", "green", (379, 538))

    result, _ = await _run(resource_store, video, root, meta, _Client("fail"), move_mode=MoveMode.MOVE)

    assert _near(paths.poster, (0, 128, 0))
    assert (video.parent / "poster.jpg").exists()
    assert _near(paths.thumb, (255, 0, 0))
    assert result.legacy_resources == ["poster"]


@pytest.mark.asyncio
async def test_existing_target_is_not_overwritten_by_legacy(resource_store: ResourceStore, tmp_path: Path):
    root = tmp_path / "lib"
    lib = _lib(root)
    meta = Metadata(number="STARS-160")
    src = _source(tmp_path)
    _img(src.parent / "poster.jpg", "green")
    paths = resolve_paths(lib, meta, ext="mp4", source_path=src)
    _img(paths.poster, "red")

    result, _ = await _run(resource_store, src, root, meta, None)

    assert _near(paths.poster, (255, 0, 0))
    assert "poster" not in result.legacy_resources


def test_source_library_templates_are_honored(tmp_path: Path):
    """按源库自己的模板找: 非常规命名 (cover.jpg) 只有源库模板认得."""
    src = _source(tmp_path)
    _img(src.parent / "cover-art.jpg")
    lib = Library(name="s", path=str(tmp_path / "src"), poster_template="{video_dir}/cover-art.jpg")
    found = find_legacy_assets(src, Metadata(number="STARS-160"), lib)
    assert found.poster == src.parent / "cover-art.jpg"
    assert find_legacy_assets(src, Metadata(number="STARS-160"), None).poster is None


def test_empty_files_are_not_legacy(tmp_path: Path):
    src = _source(tmp_path)
    (src.parent / "poster.jpg").write_bytes(b"")
    assert find_legacy_assets(src, Metadata(number="STARS-160"), None).poster is None
