"""封面水印: 带水印来源的判定、排序、本地图是不是带水印那张的副本."""

import random
from importlib.resources import files
from io import BytesIO
from pathlib import Path
from typing import cast

import numpy as np
import pytest
from PIL import Image, ImageDraw

from amane.config import HotSettings
from amane.media import ResourceStore, materialize_images
from amane.media.cover_watermark import (
    STAMP_SCORE_MIN,
    STAMP_TEMPLATE,
    carries_stamp,
    clean_first,
    has_watermark,
    is_watermarked_copy,
    is_watermarked_url,
    stamp_score,
)
from amane.media.placeholders import SizePolicy
from amane.media.stills_round import VERDICT_STAMPED, ExtrafanartReport, acquire_probe_first, drop_stamped
from amane.net.http import WebClient
from amane.parsing import ContentType

from .test_extrafanart_gone import FakeWeb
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
    assert out.thumb_urls[0] == JDB  # 干净的没下到, javdb 封面核过没有水印字样, 当主选


def _template() -> np.ndarray:
    with files("amane.data").joinpath(STAMP_TEMPLATE).open("rb") as fh, Image.open(fh) as opened:
        return np.asarray(opened.convert("L"), dtype=np.float64) - 128.0


def _gradient(size: tuple[int, int]) -> Image.Image:
    across = np.linspace(40, 200, size[0])[None, :]
    down = np.linspace(0, 40, size[1])[:, None]
    return Image.fromarray((across + down).astype(np.uint8))


def _noisy(size: tuple[int, int]) -> Image.Image:
    base = np.asarray(_gradient(size), dtype=np.float64) + np.random.default_rng(3).normal(0, 12, (size[1], size[0]))
    return Image.fromarray(np.clip(base, 0, 255).astype(np.uint8))


def _stamped(image: Image.Image, at: tuple[int, int]) -> Image.Image:
    """把水印字样按模板叠到 ``at`` (左上角), 同 javdb 的半透明压字."""
    values = np.asarray(image.convert("L"), dtype=np.float64)
    template = _template()
    left, top = at
    values[top : top + template.shape[0], left : left + template.shape[1]] += template
    return Image.fromarray(np.clip(values, 0, 255).astype(np.uint8))


def _jpeg(image: Image.Image) -> bytes:
    buf = BytesIO()
    image.convert("RGB").save(buf, "JPEG", quality=85)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("image", "at"),
    [
        (_picture(1), (239, 231)),  # 封面: 正中
        (_picture(2), (350, 259)),  # 剧照: 偏右下
        (_gradient((800, 450)), (100, 300)),
        (_noisy((700, 525)), (60, 40)),  # 别的尺寸、有噪点: 字样大小不变
    ],
)
def test_stamp_score_tells_stamped_from_clean(tmp_path: Path, image: Image.Image, at: tuple[int, int]) -> None:
    clean, marked = tmp_path / "clean.jpg", tmp_path / "marked.jpg"
    clean.write_bytes(_jpeg(image))
    marked.write_bytes(_jpeg(_stamped(image, at)))
    clean_score, marked_score = stamp_score(clean), stamp_score(marked)
    assert clean_score is not None and clean_score < STAMP_SCORE_MIN
    assert marked_score is not None and marked_score >= STAMP_SCORE_MIN
    assert carries_stamp(clean) == (False, clean_score)
    assert carries_stamp(marked) == (True, marked_score)


@pytest.mark.parametrize(
    ("content", "why"),
    [
        (_jpeg(_gradient((200, 60))), "比字样还小"),
        (b"not an image", "读不出"),
    ],
)
def test_stamp_unjudgeable_counts_as_stamped(tmp_path: Path, content: bytes, why: str) -> None:
    path = tmp_path / "x.jpg"
    path.write_bytes(content)
    assert stamp_score(path) is None, why
    assert carries_stamp(path) == (True, None)
    assert carries_stamp(tmp_path / "missing.jpg") == (True, None)


JDB_STILL = "https://c0.jdbstatic.com/samples/ab/abcd_l_{}.jpg"
STAMPED_STILL = _jpeg(_stamped(_picture(4), (300, 250)))
CLEAN_STILL = _jpeg(_picture(5))


@pytest.mark.asyncio
async def test_stamped_download_is_not_adopted(resource_store: ResourceStore) -> None:
    url = JDB_STILL.format(0)
    verdicts: list[str] = []
    path = await resource_store.acquire(url, cast("WebClient", FakeWeb({url: STAMPED_STILL})), verdict_out=verdicts)
    assert path is None
    assert VERDICT_STAMPED in verdicts
    assert await resource_store.get_by_url(url) is None  # 不采用: 不写资源行


@pytest.mark.asyncio
async def test_other_hosts_are_not_checked(resource_store: ResourceStore) -> None:
    url = "https://img.example.test/a.jpg"
    path = await resource_store.acquire(url, cast("WebClient", FakeWeb({url: STAMPED_STILL})))
    assert path is not None  # 只查带水印的来源 (javdb)


@pytest.mark.asyncio
async def test_cached_row_is_checked_once_and_stamped_rows_are_dropped(
    resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    clean_url, stamped_url = JDB_STILL.format(1), JDB_STILL.format(2)
    web = cast("WebClient", FakeWeb({clean_url: CLEAN_STILL, stamped_url: STAMPED_STILL}))
    assert await resource_store.acquire(clean_url, web) is not None
    # 存量行: 下载时还没有水印检查
    monkeypatch.setattr("amane.media.resource_store.carries_stamp", lambda _path: (False, 0.0))
    assert await resource_store.acquire(stamped_url, web) is not None
    monkeypatch.undo()

    assert await resource_store.acquire(clean_url, web) is not None
    clean_row = await resource_store.get_by_url(clean_url)
    assert clean_row is not None and "score" in (clean_row.meta or {})["stamp"]  # 核过一次, 记下得分

    verdicts: list[str] = []
    assert await resource_store.acquire(stamped_url, web, verdict_out=verdicts) is None
    assert VERDICT_STAMPED in verdicts
    assert await resource_store.resolve(stamped_url) is None
    stamped_row = await resource_store.get_by_url(stamped_url)
    assert stamped_row is not None and "stamp" in (stamped_row.meta or {})["placeholder"]


@pytest.mark.asyncio
async def test_stamped_stills_do_not_end_the_site_and_are_reported(resource_store: ResourceStore) -> None:
    """前两张带水印不等于这个站的剧照已下架: 照常下其余, 带水印的记进报告."""
    urls = [JDB_STILL.format(i) for i in range(3)]
    plan: dict[str, bytes] = {urls[0]: STAMPED_STILL, urls[1]: STAMPED_STILL, urls[2]: CLEAN_STILL}
    report = ExtrafanartReport()
    paths = await resource_store.acquire_extrafanart(
        {"javdb": urls}, ["javdb"], cast("WebClient", FakeWeb(plan)), size_policy=SizePolicy(), report=report
    )
    assert len(paths) == 1
    assert sorted(report.stamped) == urls[:2]  # 记录顺序随下载完成先后
    assert report.winner == "javdb"


@pytest.mark.asyncio
async def test_probe_first_skips_stamped_head(resource_store: ResourceStore) -> None:
    urls = [JDB_STILL.format(i) for i in range(3)]
    plan: dict[str, bytes] = {urls[0]: STAMPED_STILL, urls[1]: CLEAN_STILL, urls[2]: CLEAN_STILL}
    stamped: list[str] = []
    paths = await acquire_probe_first(resource_store, urls, cast("WebClient", FakeWeb(plan)), stamped_out=stamped)
    assert len(paths) == 2
    assert stamped == urls[:1]


@pytest.mark.parametrize(
    ("groups", "stamped", "expected"),
    [
        ({"javdb": ["a", "b"], "dmm": ["c"]}, ["a"], {"javdb": ["b"], "dmm": ["c"]}),
        ({"javdb": ["a"], "dmm": ["c"]}, ["a"], {"dmm": ["c"]}),  # 去空的站键随之去掉
        ({"javdb": ["a"]}, ["x"], None),  # 没有要去的
        ({"javdb": ["a"]}, [], None),
        (None, ["a"], None),
    ],
)
def test_drop_stamped(
    groups: dict[str, list[str]] | None, stamped: list[str], expected: dict[str, list[str]] | None
) -> None:
    assert drop_stamped(groups, stamped) == expected
