"""(fork) 海报小图下限 / 高清优先 / 4:3 封套 (media/poster_pick.py 与 pipeline 的接入点)."""

from typing import TYPE_CHECKING, cast

import pytest
from PIL import Image

from amane.config import HotSettings, ScrapingConfig
from amane.config.manager import PlaceholderMinBytes
from amane.media import ResourceStore, materialize_images
from amane.media import pipeline as pipeline_mod
from amane.media.cover_check import CoverKind, assess_cover
from amane.media.poster_pick import clean_poster_candidates, padded_front_box
from amane.parsing import ContentType

from .test_pipeline import FakeClient

if TYPE_CHECKING:
    from pathlib import Path

    from amane.net.http import WebClient

AWS = "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/abc00001/abc00001ps.jpg"
PICS = "https://pics.dmm.co.jp/digital/video/abc00001/abc00001ps.jpg"
JB = "https://www.javbus.com/pics/thumb/abc.jpg"
COVER = "https://s/cover.jpg"
TIMELY = "https://cdn.up-timely.com/p.jpg"
BIG = "https://s/big.jpg"


def _cfg(**kw: object) -> HotSettings:
    zero = PlaceholderMinBytes(cover=0, poster=0, fanart=0, actor=0, other=0)
    return HotSettings(scraping=ScrapingConfig(placeholder_min_bytes=zero, **kw))  # type: ignore[arg-type]


async def _run(store, tmp_path, sizes, posters, thumbs, cfg, content_type=ContentType.CENSORED):
    client = FakeClient(sizes)
    out = await materialize_images(
        posters,
        thumbs,
        [],
        store,
        cast("WebClient", client),
        cfg,
        tmp_path,
        content_type=content_type,
    )
    return out, client


async def _crop_info(store: ResourceStore, out) -> tuple[str, tuple[int, int]]:
    url_hash = out.poster_urls[0].rsplit("/", 1)[-1]
    got = await store.get_by_url_hash(url_hash)
    assert got is not None
    res, path = got
    with Image.open(path) as img:
        return str((res.meta or {}).get("args", "")), img.size


@pytest.mark.parametrize(
    ("size", "relaxed", "expect"),
    [
        ((800, 499), False, CoverKind.JACKET),  # 1.603 是完整封套
        ((800, 494), False, CoverKind.NOT_JACKET),  # 1.62 超过严格上限
        ((800, 499), True, CoverKind.JACKET),
        ((800, 600), False, CoverKind.NOT_JACKET),  # 1.33
        ((800, 600), True, CoverKind.JACKET_PADDED),
        ((1000, 563), True, CoverKind.NOT_JACKET),  # 16:9 仍排除
        ((800, 538), True, CoverKind.JACKET),
        ((800, 800), True, CoverKind.NOT_JACKET),  # 1.0 不到 4:3 下限
        ((379, 538), True, CoverKind.FRONT),
    ],
)
def test_assess_cover_relaxed(tmp_path: Path, size: tuple[int, int], relaxed: bool, expect: CoverKind):
    path = tmp_path / "c.jpg"
    Image.new("RGB", size).save(path)
    assert assess_cover(path, poster_ratio=0.7, relaxed=relaxed) is expect


def test_assess_cover_padded_only_when_allowed(tmp_path: Path):
    path = tmp_path / "c.jpg"
    Image.new("RGB", (800, 600)).save(path)  # 1.33: 4:3 封套
    assert assess_cover(path, poster_ratio=0.7, relaxed=True, padded=True) is CoverKind.JACKET_PADDED
    assert assess_cover(path, poster_ratio=0.7, relaxed=True, padded=False) is CoverKind.NOT_JACKET  # 无码等不认


@pytest.mark.parametrize(
    ("urls", "min_height", "expect"),
    [
        ([PICS, "https://s/a.jpg"], 400, ["https://s/a.jpg"]),
        ([JB, "https://s/a.jpg"], 400, ["https://s/a.jpg", JB]),
        ([AWS, "https://s/a.jpg"], 400, [AWS, "https://s/a.jpg"]),  # aws 的 ps 不按网址判小
        ([PICS, JB, "https://s/a.jpg"], 0, [PICS, JB, "https://s/a.jpg"]),  # 关闭: 原样
        ([], 400, []),
    ],
)
def test_clean_poster_candidates(urls: list[str], min_height: int, expect: list[str]):
    assert clean_poster_candidates(urls, min_height=min_height) == expect


@pytest.mark.parametrize(
    ("size", "expect"),
    [((800, 600), (376, 537)), ((800, 538), (376, 537 - 1)), ((1000, 400), (280, 400))],
)
def test_padded_front_box_only_trims(size: tuple[int, int], expect: tuple[int, int]):
    left, top, right, bottom = padded_front_box(*size, poster_ratio=0.7)
    assert 0 <= left < right <= size[0]
    assert 0 <= top < bottom <= size[1]
    assert right == size[0] or (right - left) == pytest.approx(0.7 * size[1], abs=2)  # 只收边, 不补
    assert abs((right - left) / (bottom - top) - 0.7) < 0.02 or (right - left) / (bottom - top) < 0.7


@pytest.mark.asyncio
async def test_front_path_skips_small_poster_for_taller(resource_store: ResourceStore, tmp_path: Path):
    """封面是 16:9 宣传图 (不是封套): 排第一的 168x238 小图不当选, 换后面的 422x600."""
    sizes = {COVER: (1000, 563), "https://s/itbig.jpg": (168, 238), "https://s/pf_e.jpg": (422, 600)}
    out, _ = await _run(resource_store, tmp_path, sizes, ["https://s/itbig.jpg", "https://s/pf_e.jpg"], [COVER], _cfg())
    assert out.poster_urls[0] == "https://s/pf_e.jpg"
    assert any(n.startswith("poster_pick:skip_small:168x238") for n in out.ratio_notes["poster_urls"])


@pytest.mark.asyncio
async def test_front_path_only_small_is_fallback(resource_store: ResourceStore, tmp_path: Path):
    sizes = {COVER: (1000, 563), "https://s/itbig.jpg": (168, 238)}
    out, _ = await _run(resource_store, tmp_path, sizes, ["https://s/itbig.jpg"], [COVER], _cfg())
    assert out.poster_urls == ["https://s/itbig.jpg"]
    assert any(n.startswith("poster_pick:below_min_fallback") for n in out.ratio_notes["poster_urls"])


@pytest.mark.asyncio
async def test_padded_cover_with_tall_source_uses_source(resource_store: ResourceStore, tmp_path: Path):
    sizes = {COVER: (800, 600), AWS: (147, 200), "https://s/p540.jpg": (540, 768)}
    out, _ = await _run(resource_store, tmp_path, sizes, [AWS, "https://s/p540.jpg"], [COVER], _cfg())
    assert out.poster_urls[0] == "https://s/p540.jpg"
    assert out.origins == {}


@pytest.mark.asyncio
async def test_padded_cover_crops_right_half_when_only_small(resource_store: ResourceStore, tmp_path: Path):
    sizes = {COVER: (800, 600), AWS: (147, 200)}
    out, _ = await _run(resource_store, tmp_path, sizes, [AWS], [COVER], _cfg())
    assert out.origins and next(iter(out.origins.values())) == COVER
    args, size = await _crop_info(resource_store, out)
    assert args.endswith(":padded")
    assert size[0] < 800 * 0.5 and size[1] >= 400  # 只取右半面, 没带进书脊
    assert out.ratio_notes["poster_urls"][-1].startswith("poster_pick:crop_padded")


@pytest.mark.asyncio
async def test_wide_jacket_1_603_crops_instead_of_small_poster(resource_store: ResourceStore, tmp_path: Path):
    """800x499 (1.603) 的完整封套: 放宽后判成封套, 147x200 的小海报换成从封面裁切."""
    sizes = {COVER: (800, 499), AWS: (147, 200)}
    out, _ = await _run(resource_store, tmp_path, sizes, [AWS], [COVER], _cfg())
    assert out.origins
    _, size = await _crop_info(resource_store, out)
    assert size[1] == 499


@pytest.mark.asyncio
async def test_amateur_jacket_crops_when_all_posters_small(resource_store: ResourceStore, tmp_path: Path):
    """素人不允许自动裁切, 但封面是完整封套而来源海报全是小图: 从封套裁."""
    sizes = {COVER: (800, 538), JB: (147, 200)}
    out, _ = await _run(resource_store, tmp_path, sizes, [JB], [COVER], _cfg(), content_type=ContentType.AMATEUR)
    assert out.origins
    _, size = await _crop_info(resource_store, out)
    assert size[1] == 538


@pytest.mark.asyncio
async def test_amateur_without_jacket_cover_keeps_small(resource_store: ResourceStore, tmp_path: Path):
    """封面不是封套 (非竖图) 又不能裁: 小图照旧兜底."""
    sizes = {COVER: (1000, 563), JB: (147, 200)}
    out, _ = await _run(resource_store, tmp_path, sizes, [JB], [COVER], _cfg(), content_type=ContentType.AMATEUR)
    assert out.poster_urls == [JB]
    assert not out.origins


@pytest.mark.asyncio
async def test_only_small_portraits_leave_poster_empty(resource_store: ResourceStore, tmp_path: Path):
    """整部片只有长边不到 800 的竖图: 封套与海报都不用."""
    sizes = {COVER: (379, 538), JB: (147, 200)}
    out, _ = await _run(resource_store, tmp_path, sizes, [JB], [COVER], _cfg(), content_type=ContentType.AMATEUR)
    assert (out.poster_urls, out.thumb_urls, out.cover_missing) == ([], [], True)


@pytest.mark.asyncio
async def test_amateur_tall_source_not_cropped(resource_store: ResourceStore, tmp_path: Path):
    sizes = {COVER: (800, 538), JB: (147, 200), BIG: (400, 570)}
    out, _ = await _run(resource_store, tmp_path, sizes, [JB, BIG], [COVER], _cfg(), content_type=ContentType.AMATEUR)
    assert out.poster_urls[0] == BIG


@pytest.mark.asyncio
async def test_pics_ps_from_old_snapshot_never_downloaded(resource_store: ResourceStore, tmp_path: Path):
    sizes = {COVER: (800, 538), PICS: (147, 200), BIG: (540, 768)}
    out, client = await _run(resource_store, tmp_path, sizes, [PICS, BIG], [COVER], _cfg())
    assert PICS not in client.downloaded
    assert out.poster_urls == [BIG]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("aws_size", "expect_aws"),
    [((1032, 1468), True), ((147, 200), False), ((500, 700), False)],  # 高度要达 1.5 倍; 小图不换
)
async def test_hires_upgrade(resource_store: ResourceStore, tmp_path: Path, aws_size, expect_aws):
    sizes = {COVER: (800, 538), TIMELY: (360, 504), AWS: aws_size}
    out, _ = await _run(resource_store, tmp_path, sizes, [TIMELY, AWS], [COVER], _cfg())
    assert (out.poster_urls[0] == AWS) is expect_aws
    if expect_aws:
        assert any(n.startswith("poster_pick:hires:1032x1468") for n in out.ratio_notes["poster_urls"])


@pytest.mark.asyncio
async def test_settings_off_restores_old_behaviour(resource_store: ResourceStore, tmp_path: Path):
    """两个设置关掉: 小图照旧按顺序取第一张, 不换高清, 不丢 pics ps."""
    sizes = {COVER: (800, 494), AWS: (147, 200), TIMELY: (360, 504), BIG: (1032, 1468)}
    out, client = await _run(
        resource_store,
        tmp_path,
        sizes,
        [AWS, BIG],
        [COVER],
        _cfg(poster_min_height=0, poster_prefer_hires=False),
    )
    assert out.poster_urls[0] == AWS  # 1.62 超过严格上限, 判不成封套 → 取第一张竖版图, 旧行为
    assert "poster_urls" not in out.ratio_notes
    assert BIG not in client.downloaded
    assert pipeline_mod.RESOURCE_URL_PREFIX  # 引用保持一致


@pytest.mark.asyncio
@pytest.mark.parametrize("prefer", [True, False])
async def test_prefer_hires_switch(resource_store: ResourceStore, tmp_path: Path, prefer: bool):
    sizes = {COVER: (800, 538), TIMELY: (360, 504), AWS: (1032, 1468)}
    out, _ = await _run(resource_store, tmp_path, sizes, [TIMELY, AWS], [COVER], _cfg(poster_prefer_hires=prefer))
    assert (out.poster_urls[0] == AWS) is prefer
