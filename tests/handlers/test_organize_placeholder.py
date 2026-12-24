"""整理落盘取图与刮削用同一套「疑似占位图」判据: 刮削没采用的疑似图, 整理时同样不能被取来放上 NAS."""

import io
from pathlib import Path
from typing import cast

import pytest
from PIL import Image

from amane.config import HotSettings
from amane.db.models import Library, MediaFile, Metadata
from amane.handlers.file import execute_file_operations
from amane.media import ResourceStore
from amane.media.placeholders import size_policy_from_config
from amane.net.http import WebClient
from amane.organize import MoveMode, PlaceOutcome, resolve_paths
from amane.parsing import ContentType, parse_file_info
from amane.utils.path import path_key

pytestmark = pytest.mark.placeholder_size

COVER = "https://pics.dmm.co.jp/digital/video/abc00001/abc00001pl.jpg"  # DMM: 默认下限在这个站校准过
POSTER = "https://pics.dmm.co.jp/digital/video/abc00001/abc00001ps.jpg"
FANART = "https://pics.dmm.co.jp/digital/video/abc00001/abc00001jp-1.jpg"


def _bytes(size: tuple[int, int], total: int) -> bytes:
    """合法 PNG 后补零到 ``total`` 字节 (尾部多余字节不影响解码)."""
    buf = io.BytesIO()
    Image.new("RGB", size, "blue").save(buf, format="PNG")
    data = buf.getvalue()
    assert total >= len(data)
    return data + b"\0" * (total - len(data))


class _Client:
    def __init__(self, payloads: dict[str, bytes]) -> None:
        self.payloads = payloads
        self.downloaded: list[str] = []

    async def download(self, url: str, dest: Path, **_kwargs: object) -> bool:
        self.downloaded.append(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.payloads[url])
        return True


async def _organize(store: ResourceStore, client: _Client, tmp_path: Path, meta: Metadata) -> tuple[Path, object]:
    root = tmp_path / "lib"
    root.mkdir()
    src = tmp_path / "src" / "ABC-001.mp4"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"movie")
    lib = Library(name="t", path=str(root), video_template="{number}/{number}.{ext}")
    paths = resolve_paths(lib, meta, ext="mp4", source_path=src)
    result = await execute_file_operations(
        media_file=MediaFile(path=str(src), path_key=path_key(src), library_id=1),
        metadata=meta,
        paths=paths,
        move_mode=MoveMode.COPY,
        resource_store=store,
        file_info=parse_file_info(src),
        web_client=cast("WebClient", client),
        config=HotSettings(),
        library=lib,
    )
    assert result.outcome is PlaceOutcome.PLACED
    return paths.thumb.parent, paths


@pytest.mark.asyncio
async def test_suspect_cover_rejected_at_scrape_is_not_adopted_at_organize(
    resource_store: ResourceStore, tmp_path: Path
) -> None:
    """复现 a: 刮削时小封面没被采用 (进了待审清单), 整理时又被 ``acquire`` 取来放上 NAS."""
    small = _bytes((100, 70), 3000)  # 封面 3 KB < 20000
    client = _Client({COVER: small})
    policy = size_policy_from_config(HotSettings().scraping)
    assert await resource_store.acquire(COVER, cast("WebClient", client), kind="cover", size_policy=policy) is None
    assert COVER in resource_store.ledger.snapshot()["suspects"]

    meta = Metadata(number="ABC-001", thumb_urls=[COVER])
    folder, paths = await _organize(resource_store, client, tmp_path, meta)
    assert not paths.thumb.exists()  # type: ignore[attr-defined]
    assert not paths.fanart.exists()  # type: ignore[attr-defined]
    assert await resource_store.get_by_url(COVER) is None  # 也没有进缓存
    assert folder.exists()


@pytest.mark.asyncio
async def test_small_poster_not_placed_but_normal_cover_is(resource_store: ResourceStore, tmp_path: Path) -> None:
    client = _Client({COVER: _bytes((800, 538), 150_000), POSTER: _bytes((300, 420), 2000)})
    meta = Metadata(number="ABC-001", thumb_urls=[COVER], poster_urls=[POSTER])
    _, paths = await _organize(resource_store, client, tmp_path, meta)
    assert paths.thumb.exists()  # type: ignore[attr-defined]
    assert await resource_store.get_by_url(POSTER) is None  # 海报 2 KB < 6000: 不采用
    assert POSTER not in resource_store.ledger.snapshot()["suspects"]  # ps 预览缩略图不进待审 (台账 Q212)


@pytest.mark.asyncio
async def test_suspect_extrafanart_is_not_adopted_at_organize(resource_store: ResourceStore, tmp_path: Path) -> None:
    """复现 b: ``acquire_extrafanart`` 不带判据, 小剧照被取来放进 extrafanart 目录."""
    client = _Client({COVER: _bytes((800, 538), 150_000), FANART: _bytes((400, 300), 3000)})  # 剧照 3 KB < 8000
    meta = Metadata(number="ABC-001", thumb_urls=[COVER], extrafanart_urls={"dmm": [FANART]})
    _, paths = await _organize(resource_store, client, tmp_path, meta)
    assert not paths.extrafanart_dir.exists() or not list(paths.extrafanart_dir.iterdir())  # type: ignore[attr-defined]
    assert await resource_store.get_by_url(FANART) is None
    assert FANART in resource_store.ledger.snapshot()["suspects"]


@pytest.mark.asyncio
async def test_normal_images_are_still_placed(resource_store: ResourceStore, tmp_path: Path) -> None:
    client = _Client({COVER: _bytes((800, 538), 150_000), FANART: _bytes((400, 300), 60_000)})
    meta = Metadata(number="ABC-001", thumb_urls=[COVER], extrafanart_urls={"dmm": [FANART]})
    _, paths = await _organize(resource_store, client, tmp_path, meta)
    assert paths.thumb.exists()  # type: ignore[attr-defined]
    assert len(list(paths.extrafanart_dir.iterdir())) == 1  # type: ignore[attr-defined]
    assert resource_store.ledger.snapshot()["suspects"] == {}


@pytest.mark.asyncio
async def test_trailer_is_acquired_as_video_without_size_judgement(
    resource_store: ResourceStore, tmp_path: Path
) -> None:
    """预告片 (kind=video) 不按大小判: 极小的假视频也照常取 (整理的取图路径与刮削一致)."""
    trailer = "https://cc3001.dmm.co.jp/litevideo/abc00001.mp4"
    client = _Client({COVER: _bytes((800, 538), 150_000), trailer: b"tiny-video"})
    meta = Metadata(number="ABC-001", thumb_urls=[COVER], trailer_urls=[trailer], content_type=ContentType.CENSORED)
    await _organize(resource_store, client, tmp_path, meta)
    row = await resource_store.get_by_url(trailer)
    assert row is not None  # 取到了, 没被当疑似占位
    assert resource_store.ledger.snapshot()["suspects"] == {}
