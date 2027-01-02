"""封面横竖类别与主选提前."""

from collections.abc import Mapping
from pathlib import Path
from typing import cast

import pytest
from PIL import Image, ImageDraw

from amane.config import HotSettings
from amane.media import RatioGate, ResourceStore, materialize_images
from amane.media.cover_orient import (
    Orientation,
    arrange_cover,
    cached_sizes,
    comparable,
    crop_source,
    find_lift,
    hd_first,
    is_promo_banner,
    lift_landscape,
    orientation_of,
    pick_portrait,
    placeholder_urls,
    poster_crop_origin,
)
from amane.media.pipeline import _hd_candidates_first
from amane.media.placeholders import size_policy_from_config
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
        # 竖图主选 + 后面有横图: DVD 封套比例的横图 (不是方图) 先于更宽的提前, 其余保序, 竖图不删
        (
            ["p", "sq", "w1", "w2"],
            {"p": PORTRAIT, "sq": SQUARE, "w1": WIDE, "w2": JACKET},
            (),
            ["w2", "p", "sq", "w1"],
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
    assert out.thumb_urls == ["https://s/a.jpg"]  # 没有横图: 竖图退出封套候选, 方图照旧
    assert "thumb_urls" not in out.ratio_notes
    assert not out.cover_missing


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
async def test_pipeline_uses_demoted_landscape_over_portrait(resource_store: ResourceStore, tmp_path: Path) -> None:
    """降级站 (另一个商品) 的横图只作兜底: 别的只有竖图时它是唯一的横图, 用它 (竖图不当封套)."""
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
    assert out.thumb_urls[0] == "https://s/dmm.jpg"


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


BIG = (1524, 2161)
BIG_2 = (1537, 2184)
SMALL = (423, 600)
FULL_800 = (800, 499)


def test_pick_portrait_takes_largest_usable() -> None:
    sizes = {"s": SMALL, "a": BIG, "b": BIG_2, "edge": (564, 800), "w": WIDE, "x": None}
    assert pick_portrait(["s", "a", "b", "w", "x"], sizes) == "b"
    assert pick_portrait(["s", "edge"], sizes) == "edge"  # 长边恰好 800 可用
    assert pick_portrait(["s", "w", "x"], sizes) is None
    assert pick_portrait(["a", "b"], sizes, barred={"b"}) == "a"
    assert pick_portrait(["b"], sizes, barred={"b"}) == "b"  # 没有别的可选


def test_arrange_cover_square_stays_and_leading_landscape_untouched() -> None:
    sizes = {"p": BIG, "sq": SQUARE, "w": WIDE}
    got = arrange_cover(["p", "sq"], [], sizes)
    assert (got.thumbs, got.posters, got.no_cover) == (["sq"], ["p"], False)
    got = arrange_cover(["w", "p"], ["x"], sizes)
    assert (got.thumbs, got.lift, got.posters, got.no_cover) == (["w", "p"], None, None, False)


class _PictureClient(FakeClient):
    """下载到的是同一幅带明暗块的画缩放成各自尺寸 (纯色图比不出是不是同一张); ``other`` 里的网址是另一幅画."""

    def __init__(self, sizes: dict[str, tuple[int, int]], other: frozenset[str] = frozenset()) -> None:
        super().__init__(sizes)
        self.other = other

    async def download(self, url: str, dest: Path, **kwargs) -> bool:
        ok = await super().download(url, dest, **kwargs)
        if ok and url in self._sizes:
            picture = _picture()
        if url in self.other:
            picture = picture.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        picture.resize(self._sizes[url]).save(dest, quality=92)
        return ok


def _picture() -> Image.Image:
    base = Image.new("RGB", (1600, 1076), (200, 190, 180))
    draw = ImageDraw.Draw(base)
    for i in range(12):
        for j in range(8):
            tone = (i * 37 + j * 91) % 200
            draw.rectangle((i * 133, j * 134, i * 133 + 110, j * 134 + 112), fill=(tone, 255 - tone, (tone * 3) % 255))
            draw.line((i * 133, j * 134, i * 133 + 110, j * 134 + 112), fill="white", width=14)
    return base


async def _materialize(
    store: ResourceStore,
    tmp_path: Path,
    posters: list[str],
    thumbs: list[str],
    sizes: Mapping[str, tuple[int, int]],
    content_type: ContentType = ContentType.CENSORED,
    other: frozenset[str] = frozenset(),
):
    return await materialize_images(
        posters, thumbs, [], store, cast("WebClient", _PictureClient(dict(sizes), other)), HotSettings(), tmp_path,
        content_type=content_type,
    )  # fmt: skip


@pytest.mark.parametrize("content_type", [ContentType.CENSORED, ContentType.UNCENSORED])
@pytest.mark.asyncio
async def test_pipeline_all_portraits_leaves_cover_empty(
    resource_store: ResourceStore, tmp_path: Path, content_type: ContentType
) -> None:
    sizes = {"https://s/small.jpg": SMALL, "https://s/big.jpg": BIG, "https://s/bigger.jpg": BIG_2}
    out = await _materialize(
        resource_store, tmp_path, ["https://s/small.jpg"], list(sizes), sizes, content_type=content_type
    )
    assert out.thumb_urls == ["https://s/bigger.jpg"]  # 没有横版: 海报那张大竖图兜底 (清单 A-10)
    assert out.cover_missing
    assert out.poster_urls == ["https://s/bigger.jpg"]  # 最大的竖图; 小竖图不要


@pytest.mark.asyncio
async def test_pipeline_only_small_portraits_gives_neither(resource_store: ResourceStore, tmp_path: Path) -> None:
    sizes = {"https://s/small.jpg": SMALL, "https://s/ps.jpg": (300, 420)}
    out = await _materialize(resource_store, tmp_path, ["https://s/ps.jpg"], ["https://s/small.jpg"], sizes)
    assert (out.thumb_urls, out.poster_urls, out.cover_missing) == ([], [], True)


@pytest.mark.asyncio
async def test_known_placeholder_leaves_cover_with_portraits(resource_store: ResourceStore, tmp_path: Path) -> None:
    client = FakeClient({"https://s/none.jpg": WIDE})
    await resource_store.acquire("https://s/none.jpg", cast("WebClient", client))
    assert await resource_store.patch_meta("https://s/none.jpg", set_={"placeholder": {"stamp": 0.7}})
    urls = ["https://s/big.jpg", "https://s/none.jpg", "https://s/failed.jpg"]
    placeholders = await placeholder_urls(resource_store, urls)
    assert placeholders == {"https://s/none.jpg"}
    got = arrange_cover(urls, [], {"https://s/big.jpg": BIG}, placeholders=placeholders)
    # 占位图退出; 一时没下到的照旧留着, 但不算有封套
    assert (got.thumbs, got.posters, got.no_cover) == (["https://s/failed.jpg"], ["https://s/big.jpg"], True)


@pytest.mark.asyncio
async def test_pipeline_rejected_candidate_does_not_fill_empty_cover(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """补查重刮时库里快照带着 javdb 封面: 下到发现带水印而不采用, 不能因为取不到尺寸就顶进空出来的封套."""
    stamped = "https://c0.jdbstatic.com/covers/ab/abcde.jpg"
    monkeypatch.setattr("amane.media.resource_store.carries_stamp", lambda _path: (True, 0.9))
    sizes = {"https://s/dmm.jpg": BIG, "https://s/bus.jpg": PORTRAIT, stamped: JACKET}
    for _ in range(2):  # 第二次沿用拒收记录, 不再下载
        out = await _materialize(resource_store, tmp_path, [], list(sizes), sizes)
        assert out.thumb_urls == ["https://s/dmm.jpg"]  # 竖图兜底; 拒收的 javdb 图不进封套
        assert out.cover_missing
        assert out.poster_urls == ["https://s/dmm.jpg"]
    assert resource_store.not_adopted(stamped)
    assert not resource_store.not_adopted("https://s/never.jpg")


@pytest.mark.asyncio
async def test_pipeline_uses_landscape_behind_portrait(resource_store: ResourceStore, tmp_path: Path) -> None:
    sizes = {"https://s/p.jpg": BIG, "https://s/w.jpg": (840, 472)}
    out = await _materialize(resource_store, tmp_path, ["https://s/p.jpg"], list(sizes), sizes)
    assert out.thumb_urls == ["https://s/w.jpg", "https://s/p.jpg"]
    assert not out.cover_missing
    assert out.poster_urls[0] == "https://s/p.jpg"


@pytest.mark.asyncio
async def test_pipeline_800x499_is_a_normal_jacket(resource_store: ResourceStore, tmp_path: Path) -> None:
    sizes = {"https://s/j.jpg": FULL_800}
    out = await _materialize(resource_store, tmp_path, [], list(sizes), sizes)
    assert out.thumb_urls == ["https://s/j.jpg"]
    assert not out.cover_missing
    assert out.poster_urls and out.poster_urls[0].startswith("/api/resources/")  # 从封套裁海报


@pytest.mark.asyncio
async def test_cached_sizes_reports_size_before_in_place_upscale(resource_store: ResourceStore, tmp_path: Path) -> None:
    await resource_store.acquire("https://s/u.jpg", cast("WebClient", FakeClient({"https://s/u.jpg": BIG})))
    assert await resource_store.patch_meta("https://s/u.jpg", set_={"sr": {"scale": 4}})
    assert await cached_sizes(resource_store, ["https://s/u.jpg"]) == {"https://s/u.jpg": (381, 540)}


@pytest.mark.parametrize(
    ("urls", "barred", "expected"),
    [
        (["w", "j"], (), "j"),  # 16:9 在前, 后面有 DVD 封套: 换成封套
        (["p", "w", "j"], (), "j"),
        (["w"], (), "w"),
        (["p", "w"], (), "w"),
        (["w", "j"], ("j",), "w"),  # 比例被换掉 / 降级站的「封套」(拼出来的) 不顶替 16:9
        (["w", "j2", "j"], (), "j2"),  # 同一档保持原顺序
    ],
)
def test_arrange_cover_prefers_dvd_jacket(urls: list[str], barred: tuple[str, ...], expected: str) -> None:
    sizes = {"w": WIDE, "j": JACKET, "j2": FULL_800, "p": BIG}
    got = arrange_cover(urls, [], sizes, thumb_barred=barred)
    assert got.thumbs[0] == expected
    assert sorted(got.thumbs) == sorted(urls)


@pytest.mark.parametrize("content_type", [ContentType.CENSORED, ContentType.UNCENSORED])
@pytest.mark.asyncio
async def test_pipeline_dvd_jacket_over_16_9(
    resource_store: ResourceStore, tmp_path: Path, content_type: ContentType
) -> None:
    sizes = {"https://s/w.jpg": WIDE, "https://s/j.jpg": JACKET}
    out = await _materialize(resource_store, tmp_path, [], list(sizes), sizes, content_type=content_type)
    assert out.thumb_urls == ["https://s/j.jpg", "https://s/w.jpg"]


@pytest.mark.asyncio
async def test_pipeline_only_16_9_is_used(resource_store: ResourceStore, tmp_path: Path) -> None:
    sizes = {"https://s/w.jpg": WIDE}
    out = await _materialize(resource_store, tmp_path, [], list(sizes), sizes)
    assert (out.thumb_urls, out.cover_missing) == (["https://s/w.jpg"], False)


_AWS = "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/abc00001"
_PICS = "https://pics.dmm.co.jp/digital/video/abc00001"
HD_J, HD_W, HD_P = (2184, 1468), (2184, 1227), (1524, 2161)


def test_hd_first_stays_within_tier() -> None:
    sizes = {
        "https://s/j.jpg": JACKET,
        f"{_PICS}/abc00001pl.jpg": JACKET,
        f"{_AWS}/abc00001pl.jpg": HD_J,
        "https://pic.duga.jp/w.jpg": HD_W,
    }
    urls = list(sizes)
    # 同档 (DVD 封套) 里 aws 排最前; DUGA 的 16:9 没有同档 DMM 普通图可比, 位置不动
    assert hd_first(urls, sizes) == [urls[2], urls[0], urls[1], urls[3]]
    assert hd_first(urls, sizes, excluded={urls[2]}) == urls
    small = {**sizes, urls[2]: JACKET}
    assert hd_first(urls, small) == urls  # 不比普通图大就不算高清


@pytest.mark.parametrize(
    ("thumbs", "expected"),
    [
        ({f"{_PICS}/abc00001pl.jpg": JACKET, f"{_AWS}/abc00001pl.jpg": HD_J}, f"{_AWS}/abc00001pl.jpg"),
        # aws 只有 16:9, DMM 普通图是 DVD 封套: 选 DVD 封套 (HD_BEATS_DVD_TIER 默认关)
        ({f"{_AWS}/abc00001pl.jpg": HD_W, f"{_PICS}/abc00001pl.jpg": JACKET}, f"{_PICS}/abc00001pl.jpg"),
        # 两边都是 16:9: 选高清的
        ({f"{_PICS}/abc00001pl.jpg": (800, 449), f"{_AWS}/abc00001pl.jpg": HD_W}, f"{_AWS}/abc00001pl.jpg"),
    ],
)
@pytest.mark.asyncio
async def test_pipeline_prefers_hd_cover(
    resource_store: ResourceStore, tmp_path: Path, thumbs: dict[str, tuple[int, int]], expected: str
) -> None:
    out = await _materialize(resource_store, tmp_path, [], list(thumbs), thumbs)
    assert out.thumb_urls[0] == expected
    assert sorted(out.thumb_urls) == sorted(thumbs)


@pytest.mark.parametrize("small", [f"{_PICS}/abc00001ps.jpg", "https://s/small.jpg"])
@pytest.mark.asyncio
async def test_pipeline_prefers_hd_poster(resource_store: ResourceStore, tmp_path: Path, small: str) -> None:
    hd = f"{_AWS}/abc00001ps.jpg"
    sizes = {small: (147, 200), f"{_PICS}/abc00001pl.jpg": (564, 800), hd: HD_P}
    out = await _materialize(resource_store, tmp_path, [small, f"{_PICS}/abc00001pl.jpg", hd], [], sizes)
    assert out.poster_urls[0] == hd


def test_hd_first_only_swaps_in_the_same_picture() -> None:
    pics, aws = f"{_PICS}/abc00001pl.jpg", f"{_AWS}/abc00001pl.jpg"
    sizes = {pics: JACKET, aws: (2184, 1638)}  # 只有封底的那张是 4:3
    assert hd_first([pics, aws], sizes, same_picture=lambda *_: False) == [pics, aws]
    assert hd_first([pics, aws], sizes, same_picture=lambda *_: True) == [aws, pics]
    # 现用的不是标准封套 (4:3) 时不比: 高清的那张可能才是完整封套
    loose = {pics: (800, 600), aws: HD_J}
    assert hd_first([pics, aws], loose, same_picture=lambda *_: False) == [aws, pics]


@pytest.mark.parametrize(
    ("size", "other", "swapped"),
    [(HD_J, False, True), (HD_J, True, False), ((2184, 1638), True, False)],
)
@pytest.mark.asyncio
async def test_pipeline_swaps_only_for_the_same_picture(
    resource_store: ResourceStore, tmp_path: Path, size: tuple[int, int], other: bool, swapped: bool
) -> None:
    pics, aws = f"{_PICS}/abc00001pl.jpg", f"{_AWS}/abc00001pl.jpg"
    out = await _materialize(
        resource_store, tmp_path, [], [pics, aws], {pics: JACKET, aws: size},
        other=frozenset({aws}) if other else frozenset(),
    )  # fmt: skip
    assert out.thumb_urls[0] == (aws if swapped else pics)
    assert out.hd_compared


BANNER = "https://image.mgstage.com/images/a/pb_e_abc-1.jpg"


def test_promo_banner_rule_needs_address_and_size() -> None:
    assert is_promo_banner(BANNER, (840, 472))
    assert not is_promo_banner(BANNER, (840, 560))
    assert not is_promo_banner("https://image.mgstage.com/images/a/pf_abc-1.jpg", (840, 472))
    assert not is_promo_banner("https://img.example.test/pb_e_abc.jpg", (840, 472))
    assert not is_promo_banner(BANNER, None)


def test_arrange_cover_never_uses_the_promo_banner() -> None:
    sizes = {"p": (1539, 2184), BANNER: (840, 472), "j": JACKET}
    # 除它以外只有竖图: 封套留空, 竖图当海报
    got = arrange_cover(["p", BANNER], ["p"], sizes)
    assert (got.thumbs, got.lift, got.posters, got.no_cover) == ([], None, ["p"], True)
    # 只剩它
    got = arrange_cover([BANNER], [], sizes)
    assert (got.thumbs, got.no_cover) == ([], True)
    # 排在首位而后面有封套: 用封套
    assert arrange_cover([BANNER, "j"], [], sizes).thumbs == ["j"]
    assert arrange_cover(["p", BANNER, "j"], [], sizes).thumbs == ["j", "p"]


def test_hd_first_never_swaps_in_a_smaller_image() -> None:
    pics, aws = "https://pics.dmm.co.jp/a.jpg", "https://awsimgsrc.dmm.co.jp/a.jpg"
    other = "https://img.example.test/a.jpg"
    sizes = {other: (3000, 2017), pics: (800, 538), aws: (2184, 1468)}
    assert hd_first([other, pics, aws], sizes) == [other, pics, aws]
    assert hd_first([other, pics, aws], {**sizes, other: (2184, 1468)}) == [aws, other, pics]
    # 首张本来就不提前 (降级 / 带水印) 时不拿它当现用图
    assert hd_first([other, pics, aws], sizes, excluded={other}) == [aws, other, pics]


@pytest.mark.parametrize("excluded", [True, False])
@pytest.mark.asyncio
async def test_hd_pass_does_not_fetch_an_excluded_first_cover(resource_store: ResourceStore, excluded: bool) -> None:
    first = "https://img.example.test/a.jpg"
    urls = [first, f"{_PICS}/abc00001pl.jpg", f"{_AWS}/abc00001pl.jpg"]
    client = FakeClient({first: JACKET, urls[1]: JACKET, urls[2]: HD_J})

    await _hd_candidates_first(
        urls,
        resource_store,
        cast("WebClient", client),
        kind="cover",
        size_policy=size_policy_from_config(HotSettings().scraping),
        excluded={first} if excluded else set(),
        front_ratio=HotSettings().scraping.poster_ratio,
        jacket_tolerance=HotSettings().scraping.cover_ratio_tolerance,
    )

    assert set(client.downloaded) == set(urls[1:] if excluded else urls)


@pytest.mark.asyncio
async def test_pipeline_keeps_the_larger_first_cover(resource_store: ResourceStore, tmp_path: Path) -> None:
    other = "https://img.example.test/a.jpg"
    sizes = {other: (3000, 2017), f"{_PICS}/abc00001pl.jpg": JACKET, f"{_AWS}/abc00001pl.jpg": HD_J}
    out = await _materialize(resource_store, tmp_path, [], list(sizes), sizes)
    assert out.thumb_urls[0] == other


@pytest.mark.asyncio
async def test_pipeline_banner_after_a_jacket_stays_listed(resource_store: ResourceStore, tmp_path: Path) -> None:
    sizes = {"https://s/j.jpg": JACKET, BANNER: (840, 472)}
    out = await _materialize(resource_store, tmp_path, [], list(sizes), sizes)
    assert out.thumb_urls == ["https://s/j.jpg", BANNER]


@pytest.mark.parametrize("content_type", [ContentType.CENSORED, ContentType.UNCENSORED])
@pytest.mark.asyncio
async def test_pipeline_promo_banner_is_not_a_cover(
    resource_store: ResourceStore, tmp_path: Path, content_type: ContentType
) -> None:
    sizes = {"https://s/p.jpg": BIG, BANNER: (840, 472)}
    out = await _materialize(
        resource_store, tmp_path, ["https://s/p.jpg"], list(sizes), sizes, content_type=content_type
    )
    assert (out.thumb_urls, out.poster_urls[:1], out.cover_missing) == (["https://s/p.jpg"], ["https://s/p.jpg"], True)


@pytest.mark.parametrize("missing", [None, "first", "dvd"])
@pytest.mark.asyncio
async def test_pipeline_dvd_comparison_missing_a_download_does_not_count(
    resource_store: ResourceStore, tmp_path: Path, missing: str | None
) -> None:
    """配信版首张或普通尺寸 DVD 封套一时没下到: 这次没比成, 不记比对记录."""
    digital = f"{_PICS}/abc00001pl.jpg"
    dvd = "https://pics.dmm.co.jp/mono/movie/adult/abc001/abc001pl.jpg"
    sizes = {digital: JACKET, dvd: JACKET}
    fail = {None: set(), "first": {digital}, "dvd": {dvd}}[missing]
    out = await materialize_images(
        [], list(sizes), [], resource_store, cast("WebClient", FakeClient(dict(sizes), fail=fail)), HotSettings(),
        tmp_path, content_type=ContentType.CENSORED,
    )  # fmt: skip
    assert out.hd_compared is (missing is None)


@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.asyncio
async def test_pipeline_hd_comparison_missing_the_normal_reference_does_not_count(
    resource_store: ResourceStore, tmp_path: Path, missing: bool
) -> None:
    """只做高清比较 (首张不是配信版): 作参照的 DMM 普通图一时没下到, 这次没比成."""
    normal = f"{_PICS}/abc00001pl.jpg"
    sizes = {"https://s/j.jpg": JACKET, normal: JACKET, f"{_AWS}/abc00001pl.jpg": HD_J}
    out = await materialize_images(
        [], list(sizes), [], resource_store,
        cast("WebClient", FakeClient(dict(sizes), fail={normal} if missing else set())), HotSettings(),
        tmp_path, content_type=ContentType.CENSORED,
    )  # fmt: skip
    assert out.hd_compared is (not missing)


@pytest.mark.parametrize(
    ("new_size", "other", "kept"),
    [
        pytest.param((400, 565), False, True, id="同一画面明显更小-留用现用"),
        pytest.param((400, 565), True, False, id="画面不同-照换"),
        pytest.param((780, 1102), False, False, id="大小相当-照换"),
    ],
)
@pytest.mark.asyncio
async def test_pipeline_does_not_downgrade_current_poster(
    resource_store: ResourceStore, tmp_path: Path, new_size: tuple[int, int], other: bool, kept: bool
) -> None:
    current, new = "https://s/current.jpg", "https://s/new.jpg"
    client = cast("WebClient", _PictureClient({current: (800, 1130), new: new_size}, frozenset({new} if other else ())))
    assert await resource_store.acquire(current, client) is not None

    out = await materialize_images(
        [new], [], [], resource_store, client, HotSettings(), tmp_path,
        content_type=ContentType.CENSORED, current_poster=current,
    )  # fmt: skip

    assert out.poster_urls == ([current, new] if kept else [new])
