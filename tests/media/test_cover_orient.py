"""封面横竖类别与主选提前."""

from pathlib import Path
from typing import cast

import pytest
from PIL import Image

from amane.config import HotSettings
from amane.media import RatioGate, ResourceStore, materialize_images
from amane.media.cover_orient import (
    Orientation,
    cached_sizes,
    comparable,
    crop_source,
    find_lift,
    lift_landscape,
    orientation_of,
    poster_crop_origin,
)
from amane.net.http import WebClient
from amane.parsing import ContentType

from .test_pipeline import FakeClient

PORTRAIT = (423, 600)
WIDE = (1920, 1080)
JACKET = (800, 538)
SQUARE = (1000, 1000)


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        (PORTRAIT, Orientation.PORTRAIT),
        ((899, 1000), Orientation.PORTRAIT),
        ((900, 1000), Orientation.SQUARE),  # 0.9 恰好不算竖
        (SQUARE, Orientation.SQUARE),
        ((1100, 1000), Orientation.SQUARE),  # 1.1 恰好不算横
        ((1101, 1000), Orientation.LANDSCAPE),
        (JACKET, Orientation.LANDSCAPE),
        (WIDE, Orientation.LANDSCAPE),
        (None, None),
        ((0, 600), None),
        ((800, -1), None),
    ],
)
def test_orientation_of(size: tuple[int, int] | None, expected: Orientation | None) -> None:
    assert orientation_of(size) is expected


def test_comparable_needs_same_known_class() -> None:
    assert comparable(JACKET, WIDE)
    assert not comparable(PORTRAIT, WIDE)
    assert not comparable(SQUARE, WIDE)
    assert not comparable(None, None)
    assert not comparable(WIDE, None)


@pytest.mark.parametrize(
    ("urls", "sizes", "excluded", "expected"),
    [
        # 竖图主选 + 后面有横图: 第一张横图 (不是方图) 提前, 其余保序, 竖图不删
        (
            ["p", "sq", "w1", "w2"],
            {"p": PORTRAIT, "sq": SQUARE, "w1": WIDE, "w2": JACKET},
            (),
            ["w1", "p", "sq", "w2"],
        ),
        # 没有横图: 不动
        (["p", "sq"], {"p": PORTRAIT, "sq": SQUARE}, (), ["p", "sq"]),
        # 首张尺寸拿不到: 不动
        (["p", "w"], {"w": WIDE}, (), ["p", "w"]),
        # 后面的横图拿不到尺寸: 不提 (尺寸已知的才提)
        (["p", "w1", "w2"], {"p": PORTRAIT, "w2": WIDE}, (), ["w2", "p", "w1"]),
        # 首张已是横图 / 方图: 不动
        (["w", "p"], {"w": WIDE, "p": PORTRAIT}, (), ["w", "p"]),
        (["sq", "w"], {"sq": SQUARE, "w": WIDE}, (), ["sq", "w"]),
        # 被换掉 (比例不符) 的横图不提
        (["p", "w1", "w2"], {"p": PORTRAIT, "w1": WIDE, "w2": JACKET}, {"w1"}, ["w2", "p", "w1"]),
        (["p", "w1"], {"p": PORTRAIT, "w1": WIDE}, {"w1"}, ["p", "w1"]),
        # 单张
        (["p"], {"p": PORTRAIT}, (), ["p"]),
    ],
)
def test_lift_landscape(
    urls: list[str], sizes: dict[str, tuple[int, int]], excluded: tuple[str, ...] | set[str], expected: list[str]
) -> None:
    out, lift = lift_landscape(urls, sizes, excluded)
    assert out == expected
    assert (lift is not None) == (out != urls)
    assert sorted(out) == sorted(urls)  # 只重排, 不增不删


def test_find_lift_reports_sizes() -> None:
    lift = find_lift(["p", "w"], {"p": PORTRAIT, "w": WIDE})
    assert lift is not None
    assert (lift.url, lift.front, lift.index, lift.size, lift.front_size) == ("w", "p", 1, WIDE, PORTRAIT)


@pytest.mark.asyncio
async def test_pipeline_lifts_landscape_over_front_cover(resource_store: ResourceStore, tmp_path: Path) -> None:
    """DTSL-001 的形态: 没有封套扫描图 (16:9 与 1:1 都不是), 竖图排第一; 横图提前, 海报取舍不变."""
    sizes = {"https://s/dmm.jpg": WIDE, "https://s/waap.jpg": SQUARE, "https://s/bus_b.jpg": PORTRAIT}
    client = FakeClient(sizes)
    out = await materialize_images(
        [],
        ["https://s/dmm.jpg", "https://s/waap.jpg", "https://s/bus_b.jpg"],
        [],
        resource_store,
        cast("WebClient", client),
        HotSettings(),
        tmp_path,
        content_type=ContentType.CENSORED,
    )
    # 竖图靠退路当选排到最前, 横图随即提到最前; 竖图不删, 方图随后
    assert out.thumb_urls == ["https://s/dmm.jpg", "https://s/bus_b.jpg", "https://s/waap.jpg"]


@pytest.mark.asyncio
async def test_pipeline_lift_leaves_order_without_landscape(resource_store: ResourceStore, tmp_path: Path) -> None:
    client = FakeClient({"https://s/a.jpg": SQUARE, "https://s/b.jpg": PORTRAIT})
    out = await materialize_images(
        [],
        ["https://s/a.jpg", "https://s/b.jpg"],
        [],
        resource_store,
        cast("WebClient", client),
        HotSettings(),
        tmp_path,
        content_type=ContentType.CENSORED,
    )
    assert out.thumb_urls == ["https://s/b.jpg", "https://s/a.jpg"]  # 没有横图: 只有 _acquire_cover 的原排序, 不再动
    assert "thumb_urls" not in out.ratio_notes


@pytest.mark.asyncio
async def test_pipeline_lifts_when_front_cover_wins(resource_store: ResourceStore, tmp_path: Path) -> None:
    """竖图 (FRONT) 靠 ``_acquire_cover`` 的退路排到了最前, 后面的 16:9 横图随即提到最前, 并留痕."""
    client = FakeClient({"https://s/w.jpg": WIDE, "https://s/f.jpg": PORTRAIT})
    out = await materialize_images(
        [],
        ["https://s/w.jpg", "https://s/f.jpg"],
        [],
        resource_store,
        cast("WebClient", client),
        HotSettings(),
        tmp_path,
        content_type=ContentType.CENSORED,
    )
    assert out.thumb_urls == ["https://s/w.jpg", "https://s/f.jpg"]
    assert any(n.startswith("cover_orient:lifted:") for n in out.ratio_notes.get("thumb_urls", []))


@pytest.mark.asyncio
async def test_cached_sizes_offline_and_unknown(resource_store: ResourceStore, tmp_path: Path) -> None:
    client = FakeClient({"https://s/a.jpg": WIDE})
    await materialize_images(
        [], ["https://s/a.jpg"], [], resource_store, cast("WebClient", client), HotSettings(), tmp_path,
        content_type=ContentType.CENSORED,
    )  # fmt: skip
    got = await cached_sizes(resource_store, ["https://s/a.jpg", "https://s/never.jpg"])
    assert got == {"https://s/a.jpg": WIDE, "https://s/never.jpg": None}


@pytest.mark.asyncio
async def test_pipeline_does_not_lift_demoted_site_landscape(resource_store: ResourceStore, tmp_path: Path) -> None:
    """降级站 (另一个商品) 的横图只作兜底, 前面没有横图时也不能被提成主选."""
    client = FakeClient({"https://s/dmm.jpg": WIDE, "https://s/bus.jpg": PORTRAIT})
    gate = RatioGate(
        thumb_sources={"https://s/dmm.jpg": "dmm", "https://s/bus.jpg": "javbus"},
        poster_sources={},
        jacket_tolerance=10.0,
        poster_tolerance=10.0,
        demoted_sites=frozenset({"dmm"}),
    )
    out = await materialize_images(
        [],
        ["https://s/dmm.jpg", "https://s/bus.jpg"],
        [],
        resource_store,
        cast("WebClient", client),
        HotSettings(),
        tmp_path,
        content_type=ContentType.CENSORED,
        ratio_gate=gate,
    )
    assert out.thumb_urls[0] == "https://s/bus.jpg"
    assert not any(n.startswith("cover_orient:lifted:") for n in out.ratio_notes.get("thumb_urls", []))


@pytest.mark.asyncio
async def test_crop_source_prefers_poster_meta_then_first_portrait_then_first(
    resource_store: ResourceStore, tmp_path: Path
) -> None:
    client = FakeClient({"https://s/w.jpg": WIDE, "https://s/p.jpg": PORTRAIT, "https://s/post.jpg": PORTRAIT})
    await materialize_images(
        [], ["https://s/w.jpg", "https://s/p.jpg"], [], resource_store, cast("WebClient", client), HotSettings(),
        tmp_path, content_type=ContentType.CENSORED,
    )  # fmt: skip
    thumbs = ["https://s/w.jpg", "https://s/p.jpg"]
    assert await crop_source(resource_store, [], thumbs) == "https://s/p.jpg"  # 第一张竖图
    assert await crop_source(resource_store, [], ["https://s/w.jpg"]) == "https://s/w.jpg"  # 没有竖图
    await resource_store.acquire("https://s/post.jpg", cast("WebClient", client))
    assert await crop_source(resource_store, ["https://s/post.jpg"], thumbs) == "https://s/p.jpg"  # 海报不是裁出来的
    assert await resource_store.patch_meta(
        "https://s/post.jpg", set_={"op": "crop", "src": "https://s/w.jpg", "args": {}}
    )
    assert await crop_source(resource_store, ["https://s/post.jpg"], thumbs) == "https://s/w.jpg"  # 用海报的裁切来源


@pytest.mark.asyncio
async def test_crop_origin_resolves_internal_poster_url_of_derived_resource(
    resource_store: ResourceStore, tmp_path: Path
) -> None:
    """生产数据的形状: poster_urls 存 ``/api/resources/<hash>``, 资源表里的 url 是 ``derived:…``; 远程海报不是裁的, 没有来源."""
    client = FakeClient({"https://s/w.jpg": WIDE, "https://s/p.jpg": PORTRAIT, "https://s/remote.jpg": PORTRAIT})
    await materialize_images(
        [], ["https://s/w.jpg", "https://s/p.jpg"], [], resource_store, cast("WebClient", client), HotSettings(),
        tmp_path, content_type=ContentType.CENSORED,
    )  # fmt: skip

    async def producer(dest: Path) -> bool:
        Image.new("RGB", (300, 400), "red").save(dest)
        return True

    derived = await resource_store.acquire_derived("https://s/w.jpg", "crop", "0.7", producer)
    assert derived is not None and derived.url.startswith("derived:")
    internal = f"/api/resources/{resource_store.url_hash(derived.url)}"
    thumbs = ["https://s/w.jpg", "https://s/p.jpg"]
    assert await poster_crop_origin(resource_store, [internal]) == "https://s/w.jpg"
    assert await crop_source(resource_store, [internal], thumbs) == "https://s/w.jpg"  # 海报是从横图裁的, 不退到竖图
    await resource_store.acquire("https://s/remote.jpg", cast("WebClient", client))
    assert await poster_crop_origin(resource_store, ["https://s/remote.jpg"]) is None  # 远程海报: 没有裁切来源
    assert await poster_crop_origin(resource_store, ["/api/resources/" + "0" * 32]) is None
    assert await poster_crop_origin(resource_store, []) is None


@pytest.mark.asyncio
async def test_crop_origin_ignores_source_the_browser_cannot_load(
    resource_store: ResourceStore, tmp_path: Path
) -> None:
    client = FakeClient({"https://s/p.jpg": PORTRAIT, "https://s/w.jpg": WIDE})
    for url in ("https://s/p.jpg", "https://s/w.jpg"):
        await resource_store.acquire(url, cast("WebClient", client))

    async def producer(dest: Path) -> bool:
        Image.new("RGB", (300, 400), "red").save(dest)
        return True

    derived = await resource_store.acquire_derived("derived:abc:crop:0.7", "crop", "x", producer)
    assert derived is not None
    internal = f"/api/resources/{resource_store.url_hash(derived.url)}"
    assert await poster_crop_origin(resource_store, [internal]) is None  # src 是 derived:…, 前端加载不了
    thumbs = ["https://s/w.jpg", "https://s/p.jpg"]
    assert await crop_source(resource_store, [internal], thumbs) == "https://s/p.jpg"  # 退到第一张竖图
