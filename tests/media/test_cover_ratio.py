"""封面 / 海报来源取舍 (``media/cover_ratio.py``): 排在 DMM 前面的来源, 宽高比要与 DMM 同种图一致."""

from io import BytesIO
from typing import TYPE_CHECKING, cast

import pytest
from PIL import Image

from amane.config import HotSettings
from amane.media import RatioGate, ResourceStore, materialize_images
from amane.media.cover_ratio import (
    BASIS_ALL_REJECTED,
    BASIS_DMM_RATIO,
    BASIS_FIRST_IS_DMM,
    BASIS_IS_DMM,
    BASIS_STANDARD,
    PEEK_BYTES,
    RatioKind,
    RejectReason,
    Size,
    SizeReader,
    choose_by_ratio,
)
from amane.parsing import ContentType

if TYPE_CHECKING:
    from pathlib import Path

    from amane.net.http import WebClient

OFFICIAL = "https://official/c.jpg"
DMM = "https://pics.dmm.co.jp/c.jpg"
THIRD = "https://third/c.jpg"
TOL = 0.03

JACKET_DMM = (800, 538)  # 1.487
POSTER_DMM = (379, 538)  # 0.704


def _sizer(sizes: dict[str, Size | None]):
    calls: list[str] = []

    async def sizer(url: str) -> Size | None:
        calls.append(url)
        return sizes.get(url)

    sizer.calls = calls  # type: ignore[attr-defined]
    return sizer


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "urls", "sources", "sizes", "chosen", "basis", "reasons"),
    [
        # 官网与 DMM 比例一致 -> 官网
        (
            RatioKind.JACKET,
            [OFFICIAL, DMM],
            {OFFICIAL: "mgs", DMM: "dmm"},
            {OFFICIAL: (1600, 1076), DMM: JACKET_DMM},
            OFFICIAL,
            BASIS_DMM_RATIO,
            [],
        ),
        # 差在容差内 (1.50 vs 1.487, 0.9%) 仍用官网
        (
            RatioKind.JACKET,
            [OFFICIAL, DMM],
            {OFFICIAL: "mgs", DMM: "dmm"},
            {OFFICIAL: (1500, 1000), DMM: JACKET_DMM},
            OFFICIAL,
            BASIS_DMM_RATIO,
            [],
        ),
        # 不一致 -> 退回 DMM, 官网移到表尾
        (
            RatioKind.JACKET,
            [OFFICIAL, DMM],
            {OFFICIAL: "mgs", DMM: "dmm"},
            {OFFICIAL: (1920, 1080), DMM: JACKET_DMM},
            DMM,
            BASIS_IS_DMM,
            [RejectReason.RATIO_MISMATCH],
        ),
        # 官网 1.55 在标准夹页范围内, 但与 DMM 不一致: 有 DMM 时以 DMM 为准
        (
            RatioKind.JACKET,
            [OFFICIAL, DMM],
            {OFFICIAL: "mgs", DMM: "dmm"},
            {OFFICIAL: (1550, 1000), DMM: JACKET_DMM},
            DMM,
            BASIS_IS_DMM,
            [RejectReason.RATIO_MISMATCH],
        ),
        # 没有 DMM, 官网符合标准 -> 官网
        (
            RatioKind.JACKET,
            [OFFICIAL, THIRD],
            {OFFICIAL: "mgs", THIRD: "javdb"},
            {OFFICIAL: (800, 538), THIRD: (800, 450)},
            OFFICIAL,
            BASIS_STANDARD,
            [],
        ),
        # 没有 DMM, 官网不符合标准 -> 下一个来源
        (
            RatioKind.JACKET,
            [OFFICIAL, THIRD],
            {OFFICIAL: "mgs", THIRD: "javdb"},
            {OFFICIAL: (1920, 1080), THIRD: (800, 538)},
            THIRD,
            BASIS_STANDARD,
            [RejectReason.NO_DMM_STANDARD_FAIL],
        ),
        # 读不到官网尺寸 -> 下一个来源
        (
            RatioKind.JACKET,
            [OFFICIAL, DMM],
            {OFFICIAL: "mgs", DMM: "dmm"},
            {OFFICIAL: None, DMM: JACKET_DMM},
            DMM,
            BASIS_IS_DMM,
            [RejectReason.SIZE_UNKNOWN],
        ),
        (
            RatioKind.JACKET,
            [OFFICIAL, THIRD],
            {OFFICIAL: "mgs", THIRD: "javdb"},
            {OFFICIAL: None, THIRD: (800, 538)},
            THIRD,
            BASIS_STANDARD,
            [RejectReason.SIZE_UNKNOWN],
        ),
        # DMM 有同种图但读不到它的尺寸 -> 退而与标准比
        (
            RatioKind.JACKET,
            [OFFICIAL, DMM],
            {OFFICIAL: "mgs", DMM: "dmm"},
            {OFFICIAL: (1920, 1080), DMM: None},
            DMM,
            BASIS_IS_DMM,
            [RejectReason.DMM_SIZE_UNKNOWN_STANDARD_FAIL],
        ),
        (
            RatioKind.JACKET,
            [OFFICIAL, DMM],
            {OFFICIAL: "mgs", DMM: "dmm"},
            {OFFICIAL: (800, 538), DMM: None},
            OFFICIAL,
            BASIS_STANDARD,
            [],
        ),
        # 竖版海报同样走这一套
        (
            RatioKind.POSTER,
            [OFFICIAL, DMM],
            {OFFICIAL: "mgs", DMM: "dmm"},
            {OFFICIAL: (700, 995), DMM: POSTER_DMM},
            OFFICIAL,
            BASIS_DMM_RATIO,
            [],
        ),
        (
            RatioKind.POSTER,
            [OFFICIAL, DMM],
            {OFFICIAL: "mgs", DMM: "dmm"},
            {OFFICIAL: (600, 800), DMM: POSTER_DMM},
            DMM,
            BASIS_IS_DMM,
            [RejectReason.RATIO_MISMATCH],
        ),
        (
            RatioKind.POSTER,
            [OFFICIAL, THIRD],
            {OFFICIAL: "mgs", THIRD: "javdb"},
            {OFFICIAL: (700, 1000), THIRD: (600, 800)},
            OFFICIAL,
            BASIS_STANDARD,
            [],
        ),
        (
            RatioKind.POSTER,
            [OFFICIAL, THIRD],
            {OFFICIAL: "mgs", THIRD: "javdb"},
            {OFFICIAL: (800, 450), THIRD: (700, 1000)},
            THIRD,
            BASIS_STANDARD,
            [RejectReason.NO_DMM_STANDARD_FAIL],
        ),
        # 没有一张合格且没有 DMM: 保持原顺序, 留痕
        (
            RatioKind.JACKET,
            [OFFICIAL, THIRD],
            {OFFICIAL: "mgs", THIRD: "javdb"},
            {OFFICIAL: (1920, 1080), THIRD: (1000, 1000)},
            OFFICIAL,
            BASIS_ALL_REJECTED,
            [RejectReason.NO_DMM_STANDARD_FAIL, RejectReason.NO_DMM_STANDARD_FAIL],
        ),
        # 官网排在 DMM 后面时不判 (DMM 的来源站键可带版次后缀)
        (
            RatioKind.JACKET,
            [DMM, OFFICIAL],
            {OFFICIAL: "mgs", DMM: "dmm:x"},
            {OFFICIAL: (1920, 1080), DMM: JACKET_DMM},
            DMM,
            BASIS_FIRST_IS_DMM,
            [],
        ),
        # 存档站 wayback_dmm 不算 DMM
        (
            RatioKind.JACKET,
            [OFFICIAL, DMM],
            {OFFICIAL: "mgs", DMM: "wayback_dmm"},
            {OFFICIAL: (1920, 1080), DMM: JACKET_DMM},
            DMM,
            BASIS_STANDARD,
            [RejectReason.NO_DMM_STANDARD_FAIL],
        ),
    ],
    ids=[
        "jacket_same_ratio_official",
        "jacket_within_tolerance",
        "jacket_mismatch_falls_to_dmm",
        "jacket_in_standard_but_not_dmm_ratio",
        "jacket_no_dmm_standard_ok",
        "jacket_no_dmm_standard_fail",
        "jacket_size_unknown_to_dmm",
        "jacket_size_unknown_no_dmm",
        "jacket_dmm_size_unknown_fail",
        "jacket_dmm_size_unknown_ok",
        "poster_same_ratio",
        "poster_mismatch",
        "poster_no_dmm_ok",
        "poster_no_dmm_fail",
        "all_rejected_keep_order",
        "dmm_first_untouched",
        "wayback_dmm_is_not_dmm",
    ],
)
async def test_choose_by_ratio(kind, urls, sources, sizes, chosen, basis, reasons):
    sizer = _sizer(sizes)
    out = await choose_by_ratio(kind, urls, sources, sizer, tolerance=TOL, poster_ratio=0.7)
    # wayback 例: 没有真 DMM, 全部不合格, 保持原顺序 (首位是官网)
    expected_first = urls[0] if basis == BASIS_ALL_REJECTED else chosen
    assert out.urls[0] == expected_first
    assert out.basis == basis
    assert [r.reason for r in out.rejected] == reasons
    assert sorted(out.urls) == sorted(urls)  # 候选一个不丢
    if basis == BASIS_FIRST_IS_DMM:
        assert sizer.calls == []  # DMM 排第一: 一次尺寸也不读


@pytest.mark.asyncio
async def test_rejected_moves_to_tail_and_notes_record_both_sizes():
    sizer = _sizer({OFFICIAL: (1920, 1080), DMM: JACKET_DMM})
    out = await choose_by_ratio(
        RatioKind.JACKET, [OFFICIAL, DMM], {OFFICIAL: "mgs", DMM: "dmm"}, sizer, tolerance=TOL, poster_ratio=0.7
    )
    assert out.urls == [DMM, OFFICIAL]
    assert out.notes() == [
        "ratio_gate:chosen:dmm:is_dmm:800x538",
        "ratio_gate:rejected:mgs:ratio_mismatch:1920x1080:vs:dmm:800x538",
    ]


@pytest.mark.asyncio
async def test_empty_and_duplicate_candidates():
    sizer = _sizer({})
    empty = await choose_by_ratio(RatioKind.JACKET, [], {}, sizer, tolerance=TOL, poster_ratio=0.7)
    assert empty.urls == [] and empty.notes() == []
    dup = await choose_by_ratio(RatioKind.JACKET, [DMM, DMM, ""], {DMM: "dmm"}, sizer, tolerance=TOL, poster_ratio=0.7)
    assert dup.urls == [DMM]


@pytest.mark.asyncio
async def test_tolerance_decides():
    """容差是相对差: 1.55 对 1.487 约 4.2%, 3% 不通过, 5% 通过."""
    sizes = {OFFICIAL: (1550, 1000), DMM: JACKET_DMM}
    results = {}
    for tol in (0.03, 0.05):
        out = await choose_by_ratio(
            RatioKind.JACKET,
            [OFFICIAL, DMM],
            {OFFICIAL: "mgs", DMM: "dmm"},
            _sizer(sizes),
            tolerance=tol,
            poster_ratio=0.7,
        )
        results[tol] = out.urls[0]
    assert results == {0.03: DMM, 0.05: OFFICIAL}


class _PeekClient:
    def __init__(self, bodies: dict[str, bytes | None]):
        self.bodies = bodies
        self.calls: list[tuple[str, int]] = []

    async def peek_bytes(self, url: str, limit: int, **_kw: object) -> bytes | None:
        self.calls.append((url, limit))
        body = self.bodies.get(url)
        return None if body is None else body[:limit]


def _jpeg(size: Size, *, exif_orientation: int | None = None) -> bytes:
    buf = BytesIO()
    img = Image.new("RGB", size, "blue")
    if exif_orientation is None:
        img.save(buf, "JPEG")
    else:
        exif = img.getexif()
        exif[274] = exif_orientation
        img.save(buf, "JPEG", exif=exif)
    return buf.getvalue()


@pytest.mark.asyncio
async def test_size_reader_reads_header_only(resource_store: ResourceStore):
    big = _jpeg((3000, 2000)) + b"\0" * (PEEK_BYTES * 3)  # 头之后全是填充: 取前 64K 就够
    client = _PeekClient(
        {
            "https://a/1.jpg": big,
            "https://a/rot.jpg": _jpeg((300, 500), exif_orientation=6),
            "https://a/bad.jpg": b"nope",
        }
    )
    reader = SizeReader(resource_store, cast("WebClient", client))
    assert await reader("https://a/1.jpg") == (3000, 2000)
    assert await reader("https://a/rot.jpg") == (500, 300)  # 按 EXIF 转正
    assert await reader("https://a/bad.jpg") is None
    assert await reader("https://a/none.jpg") is None
    await reader("https://a/1.jpg")  # 同一网址只读一次
    assert [u for u, _ in client.calls].count("https://a/1.jpg") == 1
    assert all(limit <= PEEK_BYTES for u, limit in client.calls if u == "https://a/1.jpg")


@pytest.mark.asyncio
async def test_size_reader_prefers_local_resource(resource_store: ResourceStore, tmp_path: Path):
    """资源库里已有这个网址的本地文件时直接量, 不发请求."""
    from tests.media.test_pipeline import FakeClient

    url = "https://a/local.jpg"
    await resource_store.acquire(url, cast("WebClient", FakeClient({url: (640, 480)})))
    client = _PeekClient({})
    assert await SizeReader(resource_store, cast("WebClient", client))(url) == (640, 480)
    assert client.calls == []


@pytest.mark.asyncio
async def test_materialize_reorders_and_notes(resource_store: ResourceStore, tmp_path: Path):
    """接入 materialize_images: 官网封面比例不对 -> DMM 排首位并成为下载的那张, 留痕进 ratio_notes; 关了 verify_cover 不介入."""
    from tests.media.test_pipeline import FakeClient

    sizes = {OFFICIAL: (1920, 1080), DMM: JACKET_DMM}
    gate = RatioGate(
        thumb_sources={OFFICIAL: "mgs", DMM: "dmm"},
        poster_sources={},
        tolerance=TOL,
        sizer=_sizer(sizes),
    )
    client = FakeClient(sizes)
    out = await materialize_images(
        [],
        [OFFICIAL, DMM],
        [],
        resource_store,
        cast("WebClient", client),
        HotSettings(),
        tmp_path / "on",
        content_type=ContentType.CENSORED,
        ratio_gate=gate,
    )
    assert out.thumb_urls == [DMM, OFFICIAL]
    assert client.downloaded[0] == DMM
    assert out.ratio_notes["thumb_urls"][1].startswith("ratio_gate:rejected:mgs:ratio_mismatch:1920x1080")
    assert "poster_urls" not in out.ratio_notes

    off = HotSettings.model_validate({"scraping": {"verify_cover": False}})
    out2 = await materialize_images(
        [],
        [OFFICIAL, DMM],
        [],
        resource_store,
        cast("WebClient", FakeClient(sizes)),
        off,
        tmp_path / "off",
        content_type=ContentType.CENSORED,
        ratio_gate=gate,
    )
    assert out2.thumb_urls[0] == OFFICIAL
    assert out2.ratio_notes == {}


@pytest.mark.asyncio
async def test_size_reader_failure_means_unknown(resource_store: ResourceStore):
    """客户端抛异常 (或不支持读头) 按读不到处理, 不外抛."""

    class _Broken:
        async def peek_bytes(self, *_a: object, **_k: object) -> bytes:
            raise RuntimeError("boom")

    assert await SizeReader(resource_store, cast("WebClient", _Broken()))("https://a/x.jpg") is None
