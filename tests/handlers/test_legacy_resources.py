"""线上拿不到可用资源时, 整理回退到源目录里旧刮削留下的资源 (复制, 不移动)."""

from pathlib import Path
from typing import cast

import pytest
from PIL import Image
from structlog.testing import capture_logs

from amane import task_issues
from amane.config import HotSettings, ScrapingConfig, WatermarkConfig
from amane.db.models import Library, MediaFile, Metadata
from amane.enums import WatermarkTarget
from amane.handlers.file import execute_file_operations
from amane.media import ResourceStore
from amane.net.http import WebClient
from amane.organize import MoveMode, PlaceOutcome, legacy_assets, resolve_paths
from amane.organize.legacy_assets import LegacyContext, find_legacy_assets, snapshot_titles, sole_title, title_keys
from amane.parsing import ContentType, parse_file_info
from amane.utils.path import path_key

_KEEP = [False]


@pytest.fixture(autouse=True, params=[False, True], ids=["keep_off", "keep_on"])
def _keep_mode(request: pytest.FixtureRequest) -> None:
    """每个用例按「保留已有图片」关 / 开各跑一遍 (用户实际是关)."""
    _KEEP[0] = request.param


def _hot(**kw) -> HotSettings:
    # 纯色测试图过不了封套扫描图校验, 关掉它才会真的走裁海报.
    return HotSettings(scraping=ScrapingConfig(keep_existing_images=_KEEP[0], verify_cover=False), **kw)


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
    mf = MediaFile(path=str(src), path_key=path_key(src), library_id=1)
    paths = resolve_paths(lib, meta, ext=src.suffix.lstrip("."), source_path=src)
    result = await execute_file_operations(
        media_file=mf,
        metadata=meta,
        paths=paths,
        move_mode=kw.pop("move_mode", MoveMode.COPY),
        resource_store=store,
        file_info=parse_file_info(src),
        web_client=cast("WebClient", client) if client else None,
        config=kw.pop("config", None) or _hot(),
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


def test_actress_template_uses_actor_genders(tmp_path: Path):
    """源库模板里的 {actress} 按传入的性别表跳过男优."""
    from amane.enums import ActorGender

    src = _source(tmp_path)
    _img(src.parent / "FemaleName.jpg")
    lib = Library(name="s", path=str(tmp_path / "src"), poster_template="{video_dir}/{actress}.jpg")
    meta = Metadata(number="STARS-160", actors=["MaleName", "FemaleName"])
    assert find_legacy_assets(src, meta, lib).poster is None
    genders = {"MaleName": ActorGender.MALE}
    assert find_legacy_assets(src, meta, lib, actor_genders=genders).poster == src.parent / "FemaleName.jpg"


@pytest.mark.asyncio
async def test_organize_passes_actor_genders_to_legacy_lookup(resource_store: ResourceStore, tmp_path: Path):
    """整理时源库模板的 {actress} 用调用方给的性别表: execute_file_operations 一路传到旧资源查找."""
    from amane.enums import ActorGender

    src = _source(tmp_path)
    _img(src.parent / "FemaleName.jpg", "green", (379, 538))
    source_lib = Library(name="s", path=str(tmp_path / "src"), poster_template="{video_dir}/{actress}.jpg")
    meta = Metadata(number="STARS-160", actors=["MaleName", "FemaleName"], poster_urls=["https://s/p.jpg"])

    result, paths = await _run(
        resource_store,
        src,
        tmp_path / "out",
        meta,
        _Client("fail"),
        source_library=source_lib,
        actor_genders={"MaleName": ActorGender.MALE},
    )

    assert "poster" in result.legacy_resources
    assert _near(paths.poster, (0, 128, 0))


def test_empty_files_are_not_legacy(tmp_path: Path):
    src = _source(tmp_path)
    (src.parent / "poster.jpg").write_bytes(b"")
    assert find_legacy_assets(src, Metadata(number="STARS-160"), None).poster is None


# ---- 评审补充 ----


@pytest.mark.asyncio
async def test_legacy_thumb_does_not_replace_existing_poster(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """H1: 新位置已有海报、缺封面, 用旧封面补封面, 不裁海报覆盖已有的, 不进回收站, 不打水印."""
    stamped: list[Path] = []
    monkeypatch.setattr(
        "amane.handlers.file.LibraryImagePlacer._apply_watermark", lambda self, path: stamped.append(path)
    )
    root = tmp_path / "out"
    src = _source(tmp_path)
    _img(src.parent / "STARS-160-thumb.jpg", "red")
    meta = Metadata(number="STARS-160", content_type=ContentType.CENSORED, thumb_urls=["https://s/t.jpg"])
    paths = resolve_paths(_lib(root), meta, ext="mp4", source_path=src)
    _img(paths.poster, "green", (379, 538))

    result, _ = await _run(
        resource_store, src, root, meta, _Client("fail"), config=_hot(watermark=WatermarkConfig(enabled=True))
    )

    assert _near(paths.poster, (0, 128, 0))
    assert _near(paths.thumb, (255, 0, 0))
    assert not (root / ".amane_trash").exists()
    assert stamped == []
    assert result.legacy_resources == ["thumb"]


@pytest.mark.asyncio
async def test_poster_cropped_from_legacy_thumb_has_no_watermark(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """H1: 新位置缺海报、旧目录也没有旧海报时才用旧封面裁, 裁出的不打水印."""
    stamped: list[Path] = []
    monkeypatch.setattr(
        "amane.handlers.file.LibraryImagePlacer._apply_watermark", lambda self, path: stamped.append(path)
    )
    src = _source(tmp_path)
    _img(src.parent / "STARS-160-thumb.jpg", "red")
    meta = Metadata(number="STARS-160", content_type=ContentType.CENSORED)

    _, paths = await _run(
        resource_store, src, tmp_path / "out", meta, None, config=_hot(watermark=WatermarkConfig(enabled=True))
    )

    assert paths.poster.exists()
    assert stamped == []


@pytest.mark.asyncio
async def test_legacy_poster_preferred_over_cropping_legacy_thumb(resource_store: ResourceStore, tmp_path: Path):
    src = _source(tmp_path)
    _img(src.parent / "STARS-160-thumb.jpg", "red")
    _img(src.parent / "STARS-160-poster.jpg", "green", (379, 538))
    _, paths = await _run(resource_store, src, tmp_path / "out", Metadata(number="STARS-160"), None)
    assert _near(paths.poster, (0, 128, 0))


@pytest.mark.asyncio
async def test_existing_thumb_feeds_missing_fanart(resource_store: ResourceStore, tmp_path: Path):
    """L5: 新位置已有 thumb、缺 fanart, fanart 用新位置的 thumb, 不用源目录旧 thumb."""
    root = tmp_path / "out"
    src = _source(tmp_path)
    _img(src.parent / "STARS-160-thumb.jpg", "yellow")
    meta = Metadata(number="STARS-160")
    paths = resolve_paths(_lib(root), meta, ext="mp4", source_path=src)
    _img(paths.thumb, "red")
    _img(paths.poster, "green")

    result, _ = await _run(resource_store, src, root, meta, None)

    assert _near(paths.fanart, (255, 0, 0))
    assert _near(paths.thumb, (255, 0, 0))
    assert result.legacy_resources == []


@pytest.mark.asyncio
async def test_multi_title_directory_ignores_shared_files(resource_store: ResourceStore, tmp_path: Path):
    """H2: 同目录两部片时, 无前缀的 poster / thumb / 共用 extrafanart\\ 不被任何一部认领; 带片名前缀的只属于自己."""
    d = tmp_path / "src" / "mixed"
    d.mkdir(parents=True)
    (d / "AAA-001.mp4").write_bytes(b"a")
    (d / "BBB-002.mp4").write_bytes(b"b")
    _img(d / "poster.jpg", "green")
    _img(d / "thumb.jpg", "green")
    _img(d / "extrafanart" / "fanart1.jpg")
    _img(d / "AAA-001-poster.jpg", "red", (379, 538))

    result, paths = await _run(resource_store, d / "AAA-001.mp4", tmp_path / "out", Metadata(number="AAA-001"), None)
    assert _near(paths.poster, (255, 0, 0))
    assert not paths.thumb.exists() or result.legacy_resources == ["poster"]
    assert not paths.extrafanart_dir.exists()
    assert result.legacy_resources == ["poster"]

    result_b, paths_b = await _run(
        resource_store, d / "BBB-002.mp4", tmp_path / "out", Metadata(number="BBB-002"), None
    )
    assert not paths_b.poster.exists()
    assert result_b.legacy_resources == []


@pytest.mark.asyncio
async def test_cd_segments_count_as_one_title(resource_store: ResourceStore, tmp_path: Path):
    d = tmp_path / "src" / "cd"
    d.mkdir(parents=True)
    (d / "STARS-160-CD1.mp4").write_bytes(b"a")
    (d / "STARS-160-CD2.mp4").write_bytes(b"b")
    _img(d / "poster.jpg", "green", (379, 538))
    result, paths = await _run(
        resource_store, d / "STARS-160-CD1.mp4", tmp_path / "out", Metadata(number="STARS-160"), None
    )
    assert _near(paths.poster, (0, 128, 0))
    assert "poster" in result.legacy_resources


def test_multi_title_shared_template_path_skipped(tmp_path: Path):
    """H2: 源库模板渲染出不含片名的路径 ({video_dir}/poster.jpg) 同样只在单片目录里认领."""
    d = tmp_path / "src" / "mixed"
    d.mkdir(parents=True)
    (d / "AAA-001.mp4").write_bytes(b"a")
    (d / "BBB-002.mp4").write_bytes(b"b")
    _img(d / "cover-art.jpg")
    lib = Library(name="s", path=str(tmp_path / "src"), poster_template="{video_dir}/cover-art.jpg")
    assert find_legacy_assets(d / "AAA-001.mp4", Metadata(number="AAA-001"), lib).poster is None
    (d / "BBB-002.mp4").unlink()
    assert find_legacy_assets(d / "AAA-001.mp4", Metadata(number="AAA-001"), lib).poster == d / "cover-art.jpg"


@pytest.mark.asyncio
async def test_trailer_with_other_extension_does_not_overwrite_existing(resource_store: ResourceStore, tmp_path: Path):
    """M1: 旧预告片是 .mkv, 新位置已有同名 .mkv 预告片时不覆盖."""
    root = tmp_path / "out"
    src = _source(tmp_path)
    (src.parent / "STARS-160-trailer.mkv").write_bytes(b"old-mkv")
    meta = Metadata(number="STARS-160")
    paths = resolve_paths(_lib(root), meta, ext="mp4", source_path=src)
    mkv = paths.trailer.with_suffix(".mkv")
    mkv.parent.mkdir(parents=True)
    mkv.write_bytes(b"already-there")

    result, _ = await _run(resource_store, src, root, meta, None)

    assert mkv.read_bytes() == b"already-there"
    assert not paths.trailer.exists()
    assert result.legacy_resources == []


@pytest.mark.asyncio
async def test_trailer_with_other_extension_copied_keeping_extension(resource_store: ResourceStore, tmp_path: Path):
    src = _source(tmp_path)
    (src.parent / "STARS-160-trailer.mkv").write_bytes(b"old-mkv")
    result, paths = await _run(resource_store, src, tmp_path / "out", Metadata(number="STARS-160"), None)
    assert paths.trailer.with_suffix(".mkv").read_bytes() == b"old-mkv"
    assert result.legacy_resources == ["trailer"]


class _PartialClient(_Client):
    async def download(self, url: str, dest: Path, **kwargs) -> bool:
        if url.endswith(("e2.jpg", "e3.jpg")):
            return False
        return await super().download(url, dest, **kwargs)


@pytest.mark.asyncio
async def test_partial_online_stills_do_not_mix_in_legacy(resource_store: ResourceStore, tmp_path: Path):
    """L2: 线上剧照只下成功一部分也算「线上有」, 不用旧剧照."""
    src = _source(tmp_path)
    for i in range(1, 4):
        _img(src.parent / "extrafanart" / f"old{i}.jpg", "red")
    meta = Metadata(number="STARS-160", extrafanart_urls={"dmm": [f"https://s/e{i}.jpg" for i in range(1, 4)]})

    result, paths = await _run(resource_store, src, tmp_path / "out", meta, _PartialClient())

    assert len(list(paths.extrafanart_dir.iterdir())) == 1
    assert _near(next(paths.extrafanart_dir.iterdir()), (0, 0, 255))
    assert result.legacy_resources == []


@pytest.mark.asyncio
async def test_no_client_uses_cached_online_resources(resource_store: ResourceStore, tmp_path: Path):
    """L1: 没有 web_client 时线上缓存里有的资源照用, 不用旧的."""
    assert await resource_store.acquire("https://s/t.jpg", cast("WebClient", _Client())) is not None
    src = _source(tmp_path)
    _img(src.parent / "STARS-160-thumb.jpg", "red")
    meta = Metadata(number="STARS-160", thumb_urls=["https://s/t.jpg"])

    result, paths = await _run(resource_store, src, tmp_path / "out", meta, None)

    assert _near(paths.thumb, (0, 0, 255))
    assert "thumb" not in result.legacy_resources


@pytest.mark.asyncio
async def test_legacy_stills_skip_hidden_and_non_images_and_keep_extension(
    resource_store: ResourceStore, tmp_path: Path
):
    """L3 / L4: ._xxx 与伪装成图片的非图片不复制; png 保持 .png."""
    src = _source(tmp_path)
    d = src.parent / "extrafanart"
    d.mkdir()
    (d / "._fanart1.jpg").write_bytes(b"appledouble")
    (d / "fake.jpg").write_text("not an image")
    Image.new("RGB", (100, 80), "red").save(d / "a.png")
    _img(d / "b.jpg")

    result, paths = await _run(resource_store, src, tmp_path / "out", Metadata(number="STARS-160"), None)

    assert sorted(p.name for p in paths.extrafanart_dir.iterdir()) == ["fanart1.png", "fanart2.jpg"]
    assert result.legacy_resources == ["extrafanart"]


@pytest.mark.asyncio
async def test_second_run_does_not_report_legacy(resource_store: ResourceStore, tmp_path: Path):
    """L6: 新位置已齐全 (重跑 / 原地) 时不误报用了旧资源."""
    src = _source(tmp_path)
    _img(src.parent / "STARS-160-poster.jpg", "green", (379, 538))
    meta = Metadata(number="STARS-160")
    first, _ = await _run(resource_store, src, tmp_path / "out", meta, None)
    assert first.legacy_resources == ["poster"]
    second, _ = await _run(resource_store, src, tmp_path / "out", meta, None, move_mode=MoveMode.COPY)
    assert second.legacy_resources == []


@pytest.mark.skipif(__import__("sys").platform != "win32", reason="只在大小写不敏感的文件系统上成立")
@pytest.mark.asyncio
async def test_in_place_case_only_difference(resource_store: ResourceStore, tmp_path: Path):
    root = tmp_path / "lib"
    meta = Metadata(number="STARS-160")
    video = root / "STARS-160" / "STARS-160.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"movie")
    paths = resolve_paths(_lib(root), meta, ext="mp4", source_path=video)
    _img(video.parent / paths.poster.name.lower(), "green", (379, 538))
    _img(paths.thumb)
    _img(paths.fanart)

    result, _ = await _run(resource_store, video, root, meta, None, move_mode=MoveMode.MOVE)

    assert result.legacy_resources == []
    assert len([p for p in video.parent.iterdir() if p.name.lower().endswith("-poster.jpg")]) == 1


@pytest.mark.asyncio
async def test_test_mode_journals_legacy_copies_and_undo_restores(
    resource_store: ResourceStore, tmp_path: Path, test_mode_journal
):
    """测试模式: 旧资源复制进账本; 全部还原后新位置清掉, 源文件还在."""
    from amane.library.undo import undo_fs_entry

    src = _source(tmp_path)
    _img(src.parent / "STARS-160-poster.jpg", "green", (379, 538))
    (src.parent / "STARS-160-trailer.mp4").write_bytes(b"old-trailer")
    _img(src.parent / "extrafanart" / "fanart1.jpg")
    root = tmp_path / "out"

    result, paths = await _run(resource_store, src, root, Metadata(number="STARS-160"), None)

    assert result.outcome is PlaceOutcome.PLACED
    recorded = {Path(str(e.path)).name for e in test_mode_journal.effective_entries() if getattr(e, "path", None)}
    assert {paths.poster.name, paths.trailer.name, "fanart1.jpg"} <= recorded

    for entry in reversed(test_mode_journal.effective_entries()):
        undo_fs_entry(entry)

    assert not paths.poster.exists()
    assert not paths.trailer.exists()
    assert not (paths.extrafanart_dir / "fanart1.jpg").exists()
    assert (src.parent / "STARS-160-poster.jpg").exists()
    assert (src.parent / "STARS-160-trailer.mp4").read_bytes() == b"old-trailer"
    assert (src.parent / "extrafanart" / "fanart1.jpg").exists()


# ---- 第 2 轮 ----


def test_traces_of_moved_title_still_count(tmp_path: Path):
    """H2 遗留: 另一部片的视频已被移走, 它的 .nfo / 带前缀的图 / 字幕还在, 目录里就不是「只有这一部」."""
    d = tmp_path / "src" / "flat"
    d.mkdir(parents=True)
    (d / "BBB-002.mp4").write_bytes(b"b")
    _img(d / "poster.jpg", "green")
    meta = Metadata(number="BBB-002")
    assert find_legacy_assets(d / "BBB-002.mp4", meta, None).poster == d / "poster.jpg"
    for trace in ("AAA-001.nfo", "AAA-001-poster.jpg", "AAA-001.zh.srt", "AAA-001-trailer.mp4"):
        for other in d.glob("AAA-001*"):
            other.unlink()
        (d / trace).write_bytes(b"x")
        assert find_legacy_assets(d / "BBB-002.mp4", meta, None).poster is None, trace


@pytest.mark.asyncio
async def test_move_mode_sequential_titles_do_not_claim_shared_poster(resource_store: ResourceStore, tmp_path: Path):
    """移动模式依次整理同目录两部片: A 走后目录只剩 B, B 也不认领共用 poster.jpg (快照 + 痕迹)."""
    d = tmp_path / "src" / "flat"
    d.mkdir(parents=True)
    a, b = d / "AAA-001.mp4", d / "BBB-002.mp4"
    a.write_bytes(b"a")
    b.write_bytes(b"b")
    _img(d / "poster.jpg", "green")
    snapshot = snapshot_titles({d}, [".mp4"])
    ctx = LegacyContext(frozenset({".mp4"}), snapshot)

    for video, number in ((a, "AAA-001"), (b, "BBB-002")):
        result, paths = await _run(
            resource_store,
            video,
            tmp_path / "out",
            Metadata(number=number),
            None,
            move_mode=MoveMode.MOVE,
            legacy_context=ctx,
        )
        assert result.outcome is PlaceOutcome.PLACED
        assert not paths.poster.exists()
        assert result.legacy_resources == []
    assert not a.exists() and not b.exists()


def test_snapshot_alone_blocks_claim(tmp_path: Path):
    """没有任何痕迹时, 任务开始时的快照也足以挡住共用文件."""
    d = tmp_path / "src" / "flat"
    d.mkdir(parents=True)
    (d / "BBB-002.mp4").write_bytes(b"b")
    _img(d / "poster.jpg")
    meta = Metadata(number="BBB-002")
    known = {k: frozenset({"aaa-001", "bbb-002"}) for k in snapshot_titles({d})}
    assert find_legacy_assets(d / "BBB-002.mp4", meta, None, known_titles=known).poster is None
    assert find_legacy_assets(d / "BBB-002.mp4", meta, None).poster is not None


def test_segment_suffix_needs_separator_or_digit(tmp_path: Path):
    d = tmp_path / "x"
    d.mkdir()
    (d / "abcd123.mp4").write_bytes(b"1")
    (d / "abcd456.mp4").write_bytes(b"2")
    assert not sole_title(d, d / "abcd123.mp4")
    (d / "abcd456.mp4").unlink()
    (d / "abcd123.mp4").unlink()
    (d / "ABC-123.mp4").write_bytes(b"1")
    (d / "ABC-123cd2.mp4").write_bytes(b"2")
    (d / "ABC-123-CD3.mp4").write_bytes(b"3")
    assert sole_title(d, d / "ABC-123.mp4")


def test_configured_video_extensions_count(tmp_path: Path):
    d = tmp_path / "x"
    d.mkdir()
    (d / "AAA-001.mp4").write_bytes(b"1")
    (d / "BBB-002.xyzv").write_bytes(b"2")
    assert sole_title(d, d / "AAA-001.mp4")
    assert not sole_title(d, d / "AAA-001.mp4", [".xyzv"])
    assert title_keys(d, [".xyzv"]) == {"aaa-001", "bbb-002"}


@pytest.mark.asyncio
async def test_existing_thumb_prefers_legacy_fanart(resource_store: ResourceStore, tmp_path: Path):
    """L-c: 新位置有 thumb 缺 fanart 时, 有旧 fanart 就用旧 fanart."""
    root = tmp_path / "out"
    src = _source(tmp_path)
    _img(src.parent / "STARS-160-fanart.jpg", "yellow")
    meta = Metadata(number="STARS-160")
    paths = resolve_paths(_lib(root), meta, ext="mp4", source_path=src)
    _img(paths.thumb, "red")
    _img(paths.poster, "green")
    result, _ = await _run(resource_store, src, root, meta, None)
    assert _near(paths.fanart, (255, 255, 0))
    assert _near(paths.thumb, (255, 0, 0))
    assert result.legacy_resources == ["fanart"]


@pytest.mark.asyncio
async def test_existing_thumb_fanart_follows_watermark_setting(resource_store: ResourceStore, tmp_path: Path):
    """L-c: 没有旧 fanart 时, 只有没开水印才用新位置的 thumb 补 fanart.

    只有水印总开关关着才补 (库里的 thumb 可能是旧版本打过角标的, 开着水印时一律不用它补, 不看 targets)."""
    cases = [
        ("off", WatermarkConfig(enabled=False, targets=[WatermarkTarget.THUMB]), True),
        ("poster_only", WatermarkConfig(enabled=True), False),
        ("thumb", WatermarkConfig(enabled=True, targets=[WatermarkTarget.THUMB]), False),
        ("both", WatermarkConfig(enabled=True, targets=list(WatermarkTarget)), False),
    ]
    for name, watermark, expect_fanart in cases:
        root = tmp_path / f"out{name}"
        src = tmp_path / f"s{name}" / "STARS-160" / "STARS-160.mp4"
        src.parent.mkdir(parents=True)
        src.write_bytes(b"movie")
        meta = Metadata(number="STARS-160")
        paths = resolve_paths(_lib(root), meta, ext="mp4", source_path=src)
        _img(paths.thumb, "red")
        _img(paths.poster, "green")
        await _run(resource_store, src, root, meta, None, config=_hot(watermark=watermark))
        assert paths.fanart.exists() is expect_fanart, name


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["PNG", "WEBP"])
async def test_legacy_non_jpeg_images_converted_to_jpeg(resource_store: ResourceStore, tmp_path: Path, fmt: str):
    src = _source(tmp_path)
    Image.new("RGB", (800, 538), "red").save(src.parent / f"STARS-160-thumb.{fmt.lower()}", fmt)
    Image.new("RGB", (379, 538), "green").save(src.parent / f"STARS-160-poster.{fmt.lower()}", fmt)

    result, paths = await _run(resource_store, src, tmp_path / "out", Metadata(number="STARS-160"), None)

    for target in (paths.thumb, paths.poster, paths.fanart):
        with Image.open(target) as img:
            assert img.format == "JPEG"
    assert (src.parent / f"STARS-160-thumb.{fmt.lower()}").exists()
    assert set(result.legacy_resources) == {"thumb", "poster"}


# ---- 第 3 轮 ----


def _truncated_png(path: Path) -> None:
    good = path.with_name("good.png")
    Image.new("RGB", (800, 538), "red").save(good)
    data = good.read_bytes()
    good.unlink()
    path.write_bytes(data[: len(data) // 2])


@pytest.mark.asyncio
async def test_truncated_legacy_png_skipped_not_fatal(
    resource_store: ResourceStore, tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    """截断的旧 png 不让整理失败: 该类资源没写、不计入 legacy_resources, 记警告, 其余照常."""
    src = _source(tmp_path)
    _truncated_png(src.parent / "STARS-160-poster.png")
    _img(src.parent / "extrafanart" / "fanart1.jpg")
    with capture_logs() as logs:
        result, paths = await _run(resource_store, src, tmp_path / "out", Metadata(number="STARS-160"), None)

    assert result.outcome is PlaceOutcome.PLACED
    assert not paths.poster.exists()
    assert "poster" not in result.legacy_resources
    assert result.legacy_resources == ["extrafanart"]
    assert any(e.get("log_level") == "warning" and "unreadable" in e.get("event", "") for e in logs)
    assert paths.video.exists()


@pytest.mark.asyncio
async def test_truncated_legacy_thumb_skips_thumb_and_poster_crop(resource_store: ResourceStore, tmp_path: Path):
    src = _source(tmp_path)
    _truncated_png(src.parent / "STARS-160-thumb.png")
    result, paths = await _run(
        resource_store, src, tmp_path / "out", Metadata(number="STARS-160", content_type=ContentType.CENSORED), None
    )
    assert result.outcome is PlaceOutcome.PLACED
    assert not paths.thumb.exists()
    assert result.legacy_resources == []


@pytest.mark.asyncio
async def test_unreadable_legacy_file_skipped(resource_store: ResourceStore, tmp_path: Path, monkeypatch):
    """复制旧资源时读不了 (权限等) 同样按资源跳过."""
    src = _source(tmp_path)
    (src.parent / "STARS-160-trailer.mp4").write_bytes(b"old")
    real_open = Path.open

    def fake_open(self: Path, *a, **kw):
        if self.name.endswith("-trailer.mp4") and self.parent == src.parent:
            raise PermissionError("denied")
        return real_open(self, *a, **kw)

    monkeypatch.setattr(Path, "open", fake_open)
    result, paths = await _run(resource_store, src, tmp_path / "out", Metadata(number="STARS-160"), None)
    assert result.outcome is PlaceOutcome.PLACED
    assert not paths.trailer.exists()
    assert result.legacy_resources == []


def test_stars_160_real_layout_is_single_title(tmp_path: Path):
    """Q93 主场景: 视频 + .chs.srt + 带前缀图片 + extrafanart\ + .bif + mediainfo.xml 判为单片."""
    d = tmp_path / "src" / "STARS-160"
    d.mkdir(parents=True)
    (d / "STARS-160.mp4").write_bytes(b"v")
    (d / "STARS-160.chs.srt").write_text("x")
    (d / "STARS-160.zh.forced.srt").write_text("x")
    (d / "STARS-160-320-10.bif").write_bytes(b"b")
    (d / "STARS-160-mediainfo.xml").write_text("<x/>")
    (d / "movie.nfo").write_text("<movie/>")
    (d / "folder.nfo").write_text("<movie/>")
    _img(d / "STARS-160-poster.jpg", "green", (379, 538))
    _img(d / "STARS-160-thumb.jpg")
    _img(d / "STARS-160-fanart.jpg")
    for i in range(1, 4):
        _img(d / "extrafanart" / f"fanart{i}.jpg")
    assert sole_title(d, d / "STARS-160.mp4")
    assert title_keys(d) == {"stars-160"}
    found = find_legacy_assets(d / "STARS-160.mp4", Metadata(number="STARS-160"), None)
    assert len(found.extrafanart) == 3


@pytest.mark.asyncio
async def test_stars_160_layout_extrafanart_fallback(resource_store: ResourceStore, tmp_path: Path):
    d = tmp_path / "src" / "STARS-160"
    d.mkdir(parents=True)
    (d / "STARS-160.mp4").write_bytes(b"v")
    (d / "STARS-160.chs.srt").write_text("x")
    _img(d / "STARS-160-poster.jpg", "green", (379, 538))
    _img(d / "extrafanart" / "fanart1.jpg")
    result, paths = await _run(
        resource_store, d / "STARS-160.mp4", tmp_path / "out", Metadata(number="STARS-160"), None
    )
    assert (paths.extrafanart_dir / "fanart1.jpg").exists()
    assert "extrafanart" in result.legacy_resources


def test_subtitle_of_another_title_still_counts(tmp_path: Path):
    d = tmp_path / "x"
    d.mkdir()
    (d / "AAA-001.mp4").write_bytes(b"v")
    (d / "BBB-002.chs.srt").write_text("x")
    assert not sole_title(d, d / "AAA-001.mp4")


def test_library_subtitle_extensions_count(tmp_path: Path):
    d = tmp_path / "x"
    d.mkdir()
    (d / "AAA-001.mp4").write_bytes(b"v")
    (d / "BBB-002.xsub").write_text("x")
    assert sole_title(d, d / "AAA-001.mp4")
    assert not sole_title(d, d / "AAA-001.mp4", subtitle_extensions=["xsub"])


# --- (fork) 兜底来源 / 存档兜底的剧照: 源目录有旧剧照就不用 (H2) ---

_DMM_STILL = "https://pics.dmm.co.jp/digital/video/stars160/stars160jp-1.jpg"
_RESCUE_STILL = "https://pic.duga.jp/unsecure/stars/0160/cap/0001.jpg"


class _MainGoneClient(_Client):
    """DMM 的地址下不到 (占位图), 其余照常下到."""

    async def download(self, url: str, dest: Path, **kwargs) -> bool:
        if "dmm.co.jp" in url:
            kwargs["reject_final_url"](PLACEHOLDER_URL)
            return False
        return await super().download(url, dest, **kwargs)


def _archive_spy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[int]:
    calls: list[int] = []

    async def fake(store, urls_by_site, client, **kw):
        calls.append(1)
        p = tmp_path / "archived.jpg"
        Image.new("RGB", (800, 538), "green").save(p)
        return [p]

    monkeypatch.setattr("amane.media.archive_still.acquire_archived_stills", fake)
    return calls


def _archive_config() -> HotSettings:
    return HotSettings(
        scraping=ScrapingConfig(keep_existing_images=_KEEP[0], verify_cover=False, extrafanart_archive_fallback=True)
    )


@pytest.mark.asyncio
async def test_archive_fallback_not_used_when_source_has_legacy_stills(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    src = _source(tmp_path)
    for i in range(1, 4):
        _img(src.parent / "extrafanart" / f"fanart{i}.jpg", "red")
    meta = Metadata(number="STARS-160", extrafanart_urls={"dmm": [_DMM_STILL]})
    calls = _archive_spy(monkeypatch, tmp_path)

    result, paths = await _run(resource_store, src, tmp_path / "out", meta, _MainGoneClient(), config=_archive_config())

    assert calls == []  # 不调存档兜底
    assert sorted(p.name for p in paths.extrafanart_dir.iterdir()) == ["fanart1.jpg", "fanart2.jpg", "fanart3.jpg"]
    assert _near(paths.extrafanart_dir / "fanart1.jpg", (255, 0, 0))
    assert result.legacy_resources == ["extrafanart"]


@pytest.mark.asyncio
async def test_archive_fallback_used_when_source_has_no_legacy_stills(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    src = _source(tmp_path)
    meta = Metadata(number="STARS-160", extrafanart_urls={"dmm": [_DMM_STILL]})
    calls = _archive_spy(monkeypatch, tmp_path)

    result, paths = await _run(resource_store, src, tmp_path / "out", meta, _MainGoneClient(), config=_archive_config())

    assert calls == [1]
    assert [p.name for p in paths.extrafanart_dir.iterdir()] == ["fanart1.jpg"]
    assert _near(paths.extrafanart_dir / "fanart1.jpg", (0, 128, 0))
    assert result.legacy_resources == []


@pytest.mark.asyncio
async def test_in_place_existing_stills_block_archive_fallback(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """原地整理: 目标剧照目录里已有 12 张旧图 (旧剧照查找因此不再收), 存档兜底也不往里混 (否则新旧混在一起)."""
    root = tmp_path / "lib"
    lib = _lib(root)
    meta = Metadata(number="STARS-160", extrafanart_urls={"dmm": [_DMM_STILL]})
    video = root / "STARS-160" / "STARS-160.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"movie")
    paths = resolve_paths(lib, meta, ext="mp4", source_path=video)
    for i in range(1, 13):
        _img(paths.extrafanart_dir / f"fanart{i}.jpg", "red")
    calls = _archive_spy(monkeypatch, tmp_path)

    await _run(resource_store, video, root, meta, _MainGoneClient(), move_mode=MoveMode.MOVE, config=_archive_config())

    assert calls == []
    assert len(list(paths.extrafanart_dir.iterdir())) == 12
    assert all(_near(p, (255, 0, 0)) for p in paths.extrafanart_dir.iterdir())


@pytest.mark.asyncio
async def test_rescue_site_stills_not_used_when_source_has_legacy_stills(resource_store: ResourceStore, tmp_path: Path):
    src = _source(tmp_path)
    _img(src.parent / "extrafanart" / "fanart1.jpg", "red")
    meta = Metadata(
        number="STARS-160",
        extrafanart_urls={"dmm": [_DMM_STILL], "avbase": [_RESCUE_STILL]},
        raw={"avbase": {"_rescue": True, "verified_stills": [_RESCUE_STILL]}},
    )
    client = _MainGoneClient()

    result, paths = await _run(resource_store, src, tmp_path / "out", meta, client)

    assert _RESCUE_STILL not in client.calls  # 兜底站的图不请求
    assert [p.name for p in paths.extrafanart_dir.iterdir()] == ["fanart1.jpg"]
    assert _near(paths.extrafanart_dir / "fanart1.jpg", (255, 0, 0))
    assert result.legacy_resources == ["extrafanart"]


@pytest.mark.asyncio
async def test_rescue_site_stills_used_when_source_has_no_legacy_stills(resource_store: ResourceStore, tmp_path: Path):
    src = _source(tmp_path)
    meta = Metadata(
        number="STARS-160",
        extrafanart_urls={"dmm": [_DMM_STILL], "avbase": [_RESCUE_STILL]},
        raw={"avbase": {"_rescue": True, "verified_stills": [_RESCUE_STILL]}},
    )
    client = _MainGoneClient()

    result, paths = await _run(resource_store, src, tmp_path / "out", meta, client)

    assert _RESCUE_STILL in client.calls
    assert [p.name for p in paths.extrafanart_dir.iterdir()] == ["fanart1.jpg"]
    assert _near(paths.extrafanart_dir / "fanart1.jpg", (0, 0, 255))
    assert result.legacy_resources == []


def test_unusable_source_templates_are_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """(G06b-05) 源库模板渲染不了时记进任务问题, 不只写日志."""

    def broken(*_args: object, **_kwargs: object) -> None:
        raise ValueError("bad template")

    warned: list[str] = []
    monkeypatch.setattr(legacy_assets, "resolve_companion_paths", broken)
    monkeypatch.setattr(task_issues, "warn", lambda step, *_args, **_kwargs: warned.append(step))
    src = _source(tmp_path)

    find_legacy_assets(src, Metadata(number="STARS-160"), Library(name="s", path=str(tmp_path / "src")))

    assert warned == ["找旧图 (源库模板用不了, 只按常见文件名找)"]
