"""封面水印: 带水印来源的判定、排序、本地图是不是带水印那张的副本."""

import random
from pathlib import Path
from typing import cast

import pytest
from PIL import Image, ImageDraw

from amane.config import HotSettings
from amane.media import ResourceStore, materialize_images
from amane.media.cover_watermark import clean_first, has_watermark, is_watermarked_copy, is_watermarked_url
from amane.net.http import WebClient
from amane.parsing import ContentType

from .test_pipeline import FakeClient

JDB = "https://c0.jdbstatic.com/covers/eb/Ebb419.jpg"
CLEAN = "https://pics.example.com/a.jpg"
WIDE = (800, 565)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (JDB, True),
        ("https://jdbstatic.com/x.jpg", True),
        ("https://www.javdb.com/x.jpg", True),
        ("https://www.javbus.com/pics/cover/appz_b.jpg", False),
        ("https://notjdbstatic.com/x.jpg", False),
        ("/api/resources/abc", False),
        ("https://c0.jdbstatic.com/images/noimage_600x404.jpg", False),  # 占位图不是封面
    ],
)
def test_is_watermarked_url(url: str, expected: bool) -> None:
    assert is_watermarked_url(url) is expected


def test_clean_first_moves_watermarked_behind_clean_ones() -> None:
    assert clean_first([JDB, CLEAN]) == [CLEAN, JDB]
    assert clean_first([JDB, "https://x/b.jpg", CLEAN]) == ["https://x/b.jpg", CLEAN, JDB]
    assert clean_first([CLEAN]) == [CLEAN]
    assert clean_first([JDB]) == [JDB]  # 只有带水印的: 照旧
    assert clean_first([]) == []


def _picture(seed: int) -> Image.Image:
    rng = random.Random(seed)
    image = Image.new("RGB", WIDE)
    for x in range(0, WIDE[0], 16):
        for y in range(0, WIDE[1], 16):
            image.paste((rng.randrange(256), rng.randrange(256), rng.randrange(256)), (x, y, x + 16, y + 16))
    return image


def _watermark(image: Image.Image) -> Image.Image:
    marked = image.copy()
    draw = ImageDraw.Draw(marked)
    for i in range(6):  # 中央一行细字
        draw.rectangle((250 + i * 50, 262, 262 + i * 50, 312), fill=(255, 255, 255))
    return marked


def test_watermarked_copy_vs_clean_version(tmp_path: Path) -> None:
    base = _picture(1)
    remote, copy, clean, other = (tmp_path / n for n in ("remote.jpg", "copy.jpg", "clean.jpg", "other.jpg"))
    _watermark(base).save(remote, "JPEG", quality=92)
    Image.open(remote).resize((1000, 706)).save(copy, "JPEG", quality=85)  # 连水印一起: 换尺寸、重压
    base.save(clean, "JPEG", quality=92)
    _picture(2).save(other, "JPEG", quality=92)
    assert is_watermarked_copy(copy, remote) is True
    assert is_watermarked_copy(clean, remote) is False  # 干净版: 水印带里有差
    assert is_watermarked_copy(other, remote) is False
    assert is_watermarked_copy(tmp_path / "missing.jpg", remote) is False
    # 对照确认: 带水印的与干净版比水印带里有差; 干净版自己、别的图、宽高比不同的图都不算有水印
    assert has_watermark(remote, clean) is True
    assert has_watermark(clean, clean) is False
    assert has_watermark(remote, other) is False
    narrow = tmp_path / "narrow.jpg"
    base.resize((600, 565)).save(narrow, "JPEG", quality=92)
    assert has_watermark(remote, narrow) is False


@pytest.mark.asyncio
async def test_pipeline_defers_watermarked_cover_when_clean_one_exists(
    resource_store: ResourceStore, tmp_path: Path
) -> None:
    client = FakeClient({JDB: WIDE, CLEAN: WIDE})
    out = await materialize_images(
        [], [JDB, CLEAN], [], resource_store, cast("WebClient", client), HotSettings(), tmp_path,
        content_type=ContentType.CENSORED,
    )  # fmt: skip
    assert out.thumb_urls == [CLEAN, JDB]
    assert any(n.startswith("cover_watermark:deferred:") for n in out.ratio_notes.get("thumb_urls", []))


@pytest.mark.asyncio
async def test_pipeline_keeps_watermarked_cover_when_it_is_the_only_one(
    resource_store: ResourceStore, tmp_path: Path
) -> None:
    client = FakeClient({JDB: WIDE, CLEAN: WIDE}, fail={CLEAN})
    out = await materialize_images(
        [], [CLEAN, JDB], [], resource_store, cast("WebClient", client), HotSettings(), tmp_path,
        content_type=ContentType.CENSORED,
    )  # fmt: skip
    assert out.thumb_urls[0] == JDB  # 干净的没下到, 水印图当主选 (比没有强)
