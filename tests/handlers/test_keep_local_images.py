"""封面待审里选了「保留本地图」: 整理时封面 / fanart 一定是本地的图 (按图片字节断言), 搬到新文件夹和原地整理都一样."""

from pathlib import Path

import pytest

from amane.config import HotSettings, ScrapingConfig
from amane.db.models import Metadata
from amane.handlers.file import PREFER_LOCAL_IMAGES
from amane.media import ResourceStore
from amane.organize import MoveMode, resolve_paths
from tests.handlers.test_legacy_resources import _Client, _img, _lib, _near, _run, _source


def _hot(*, keep: bool) -> HotSettings:
    return HotSettings(scraping=ScrapingConfig(keep_existing_images=keep, verify_cover=False))


@pytest.fixture
def prefer_local():
    token = PREFER_LOCAL_IMAGES.set(True)
    yield
    PREFER_LOCAL_IMAGES.reset(token)


@pytest.mark.parametrize("keep", [False, True])
@pytest.mark.asyncio
async def test_move_to_new_folder_places_the_local_images(
    resource_store: ResourceStore, tmp_path: Path, keep: bool, prefer_local: None
):
    """搬到新文件夹 (目标位置没有图): 线上取得到蓝图, 也要放源目录里的本地红图."""
    src = _source(tmp_path)
    _img(src.parent / "STARS-160-thumb.jpg", "red")
    _img(src.parent / "STARS-160-fanart.jpg", "yellow")
    _img(src.parent / "STARS-160-poster.jpg", "green", (379, 538))
    meta = Metadata(number="STARS-160", thumb_urls=["https://s/t.jpg"], poster_urls=["https://s/p.jpg"])
    client = _Client("ok")

    _, paths = await _run(resource_store, src, tmp_path / "out", meta, client, config=_hot(keep=keep))

    for name, target in ("thumb", paths.thumb), ("fanart", paths.fanart):
        local = src.parent / f"STARS-160-{name}.jpg"
        assert target.read_bytes() == local.read_bytes(), name
    assert _near(paths.thumb, (255, 0, 0))
    assert _near(paths.fanart, (255, 255, 0))
    assert _near(paths.poster, (0, 128, 0))


@pytest.mark.asyncio
async def test_without_the_choice_new_images_replace_local_when_moving(resource_store: ResourceStore, tmp_path: Path):
    """对照: 没选保留本地图时线上的新图 (蓝) 照常取代源目录的旧图."""
    src = _source(tmp_path)
    _img(src.parent / "STARS-160-thumb.jpg", "red")
    meta = Metadata(number="STARS-160", thumb_urls=["https://s/t.jpg"])
    _, paths = await _run(resource_store, src, tmp_path / "out", meta, _Client("ok"), config=_hot(keep=True))
    assert _near(paths.thumb, (0, 0, 255))


@pytest.mark.parametrize("keep", [False, True])
@pytest.mark.asyncio
async def test_in_place_keeps_the_local_images_byte_for_byte(
    resource_store: ResourceStore, tmp_path: Path, keep: bool, prefer_local: None
):
    root = tmp_path / "lib"
    lib = _lib(root)
    meta = Metadata(number="STARS-160", thumb_urls=["https://s/t.jpg"], poster_urls=["https://s/p.jpg"])
    video = root / "STARS-160" / "STARS-160.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"movie")
    paths = resolve_paths(lib, meta, ext="mp4", source_path=video)
    _img(paths.thumb, "red")
    _img(paths.fanart, "yellow")
    _img(paths.poster, "green", (379, 538))
    before = {p: p.read_bytes() for p in (paths.thumb, paths.fanart, paths.poster)}

    await _run(resource_store, video, root, meta, _Client("ok"), move_mode=MoveMode.MOVE, config=_hot(keep=keep))

    assert {p.name: p.read_bytes() == b for p, b in before.items()} == dict.fromkeys((p.name for p in before), True)
