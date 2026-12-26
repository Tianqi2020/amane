"""封面 / 海报来源取舍 (``media/cover_ratio.py`` 与 ``pipeline`` 的接线): 排在 DMM 前面的来源, 宽高比要与 DMM 同种图一致."""

from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
from PIL import Image

from amane.config import HotSettings, ScrapingConfig
from amane.enums import DownloadableResource
from amane.media import RatioGate, ResourceStore, materialize_images
from amane.media import cover_ratio as cr
from amane.media.cover_ratio import (
    BASIS_DMM_RATIO,
    BASIS_IS_DMM,
    BASIS_SIZE_UNAVAILABLE,
    BASIS_STANDARD,
    BASIS_USED_REJECTED_FALLBACK,
    PEEK_BYTES,
    PEEK_BYTES_RETRY,
    RatioJudge,
    RatioKind,
    RatioTrace,
    RejectReason,
    SizeReader,
    SizeResult,
    SizeStatus,
    is_dmm,
)
from amane.media.duga_cover import CoverComparison
from amane.media.resource_store import IMAGE_FETCH_EGRESS
from amane.net.http import PeekResult
from amane.observability import provenance
from amane.parsing import ContentType
from tests.media.test_pipeline import FakeClient
from tests.net.test_http import _blocked_client, _StubResponse, _StubSession

if TYPE_CHECKING:
    from amane.net.http import WebClient

Size = tuple[int, int]

OFFICIAL_T = "https://official.example/c.jpg"
OFFICIAL_P = "https://official.example/p.jpg"
THIRD_T = "https://third.example/c.jpg"
DMM_T = "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/abc00001/abc00001pl.jpg"
DMM_T2 = "https://pics.dmm.co.jp/mono/movie/abc00001/abc00001pl.jpg"
DMM_P = "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/abc00001/abc00001ps.jpg"
TOL = 0.03
PTOL = 0.05


class StubReader:
    """替身尺寸读取器: 按网址给结果 (``Size`` 即读到了; ``SizeStatus`` 即这种失败), 记下被问过的网址."""

    def __init__(self, results: dict[str, Size | SizeStatus]) -> None:
        self.results = results
        self.calls: list[str] = []

    async def read(self, url: str) -> SizeResult:
        self.calls.append(url)
        value = self.results.get(url, SizeStatus.MISSING)
        if isinstance(value, SizeStatus):
            return SizeResult(None, value)
        return SizeResult(value, SizeStatus.OK, "peek")


def _judge(
    kind: RatioKind,
    urls: list[str],
    sources: dict[str, str],
    reader: StubReader,
    *,
    tol: float = TOL,
    poster_ratio: float = 0.7,
) -> RatioJudge:
    return RatioJudge(kind, urls, sources, reader, tolerance=tol, poster_ratio=poster_ratio)


J, P = RatioKind.JACKET, RatioKind.POSTER
SRC_T = {OFFICIAL_T: "mgs", DMM_T: "dmm", DMM_T2: "dmm"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "urls", "sources", "refs", "size", "accept", "basis", "reason"),
    [
        # 官网与 DMM 比例一致 -> 官网
        (J, [OFFICIAL_T, DMM_T], SRC_T, {DMM_T: (800, 538)}, (1600, 1076), True, BASIS_DMM_RATIO, None),
        # 不一致 -> 拒
        (J, [OFFICIAL_T, DMM_T], SRC_T, {DMM_T: (800, 538)}, (1920, 1080), False, None, RejectReason.RATIO_MISMATCH),
        # 官网 1.55 在夹页标准范围内, 但有 DMM 参照时以参照为准
        (J, [OFFICIAL_T, DMM_T], SRC_T, {DMM_T: (800, 538)}, (1550, 1000), False, None, RejectReason.RATIO_MISMATCH),
        # 没有 DMM: 与夹页标准比
        (J, [OFFICIAL_T, THIRD_T], {OFFICIAL_T: "mgs"}, {}, (800, 538), True, BASIS_STANDARD, None),
        (
            J,
            [OFFICIAL_T, THIRD_T],
            {OFFICIAL_T: "mgs"},
            {},
            (1920, 1080),
            False,
            None,
            RejectReason.NO_DMM_STANDARD_FAIL,
        ),
        # 候选自己读不出尺寸 -> 拒
        (J, [OFFICIAL_T, DMM_T], SRC_T, {DMM_T: (800, 538)}, None, False, None, RejectReason.SIZE_UNKNOWN),
        # DMM 参照读不出 / 不在那里 -> 退而与标准比
        (J, [OFFICIAL_T, DMM_T], SRC_T, {DMM_T: SizeStatus.UNREADABLE}, (800, 538), True, BASIS_STANDARD, None),
        (
            J,
            [OFFICIAL_T, DMM_T],
            SRC_T,
            {DMM_T: SizeStatus.MISSING},
            (1920, 1080),
            False,
            None,
            RejectReason.DMM_SIZE_UNKNOWN_STANDARD_FAIL,
        ),
        # 参照碰上网络问题: 无从判断, 照原顺序采用
        (
            J,
            [OFFICIAL_T, DMM_T],
            SRC_T,
            {DMM_T: SizeStatus.UNAVAILABLE},
            (1920, 1080),
            True,
            BASIS_SIZE_UNAVAILABLE,
            None,
        ),
        # 先试的 DMM 地址 404, 换下一个 (L2)
        (
            J,
            [OFFICIAL_T, DMM_T, DMM_T2],
            SRC_T,
            {DMM_T: SizeStatus.MISSING, DMM_T2: (800, 538)},
            (1600, 1076),
            True,
            BASIS_DMM_RATIO,
            None,
        ),
        (
            J,
            [OFFICIAL_T, DMM_T, DMM_T2],
            SRC_T,
            {DMM_T: SizeStatus.MISSING, DMM_T2: (800, 538)},
            (1920, 1080),
            False,
            None,
            RejectReason.RATIO_MISMATCH,
        ),
        # 候选自己是 DMM -> 直接采用
        (J, [DMM_T, OFFICIAL_T], SRC_T, {}, (1920, 1080), True, BASIS_IS_DMM, None),
        # 竖版海报同样走这一套: 参照图够大时比 DMM
        (
            P,
            [OFFICIAL_P, DMM_P],
            {OFFICIAL_P: "mgs", DMM_P: "dmm"},
            {DMM_P: (500, 700)},
            (1500, 2100),
            True,
            BASIS_DMM_RATIO,
            None,
        ),
        (
            P,
            [OFFICIAL_P, DMM_P],
            {OFFICIAL_P: "mgs", DMM_P: "dmm"},
            {DMM_P: (500, 700)},
            (600, 900),
            False,
            None,
            RejectReason.RATIO_MISMATCH,
        ),
        # DMM 的 ps 小图不作参照 (M1), 改与 poster_ratio 标准比
        (
            P,
            [OFFICIAL_P, DMM_P],
            {OFFICIAL_P: "mgs", DMM_P: "dmm"},
            {DMM_P: (147, 200)},
            (1500, 2125),
            True,
            BASIS_STANDARD,
            None,
        ),
        (
            P,
            [OFFICIAL_P, DMM_P],
            {OFFICIAL_P: "mgs", DMM_P: "dmm"},
            {DMM_P: (147, 200)},
            (800, 450),
            False,
            None,
            RejectReason.DMM_REF_TOO_SMALL_STANDARD_FAIL,
        ),
        (P, [OFFICIAL_P], {OFFICIAL_P: "mgs"}, {}, (700, 1000), True, BASIS_STANDARD, None),
        (P, [OFFICIAL_P], {OFFICIAL_P: "mgs"}, {}, (800, 450), False, None, RejectReason.NO_DMM_STANDARD_FAIL),
    ],
    ids=[
        "jacket_same_ratio",
        "jacket_mismatch",
        "jacket_in_standard_but_not_dmm_ratio",
        "jacket_no_dmm_ok",
        "jacket_no_dmm_fail",
        "jacket_size_unknown",
        "jacket_dmm_unreadable_standard_ok",
        "jacket_dmm_missing_standard_fail",
        "jacket_dmm_network_unjudged",
        "jacket_second_dmm_url_ok",
        "jacket_second_dmm_url_mismatch",
        "jacket_candidate_is_dmm",
        "poster_same_ratio",
        "poster_mismatch",
        "poster_small_ref_standard_ok",
        "poster_small_ref_standard_fail",
        "poster_no_dmm_ok",
        "poster_no_dmm_fail",
    ],
)
async def test_judge(kind, urls, sources, refs, size, accept, basis, reason):
    reader = StubReader(refs)
    verdict = await _judge(kind, urls, sources, reader).judge(urls[0], size)
    assert (verdict.accept, verdict.basis, verdict.reason) == (accept, basis, reason)
    if basis == BASIS_IS_DMM:
        assert reader.calls == []  # 候选自己是 DMM: 不读参照图


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("site", "url", "expected"),
    [
        ("dmm", OFFICIAL_T, True),
        ("dmm:x", OFFICIAL_T, True),
        ("mgs", OFFICIAL_T, False),
        ("wayback_dmm", DMM_T, True),  # 网址在 DMM 图床上, 不论站键
        ("r18dev:zh_cn", DMM_T2, True),
        ("wayback_dmm", "https://web.archive.org/web/2020/https://x/c.jpg", False),
        (None, None, False),
    ],
)
async def test_is_dmm_by_site_or_cdn_url(site, url, expected):
    assert is_dmm(site, url) is expected


@pytest.mark.asyncio
async def test_cdn_url_candidate_from_other_site_needs_no_peek():
    reader = StubReader({})
    judge = _judge(J, [DMM_T], {DMM_T: "r18dev:zh_cn"}, reader)
    assert (await judge.judge(DMM_T, (800, 538))).basis == BASIS_IS_DMM
    assert reader.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "poster_ratio", "ref", "just_inside", "just_outside"),
    [
        # 容差取 0.25, 比值 2.5 / 2.0 = 1.25 正好落在边界上 (二进制可精确表示)
        (J, 0.7, (1000, 500), (1250, 500), (1251, 500)),
        # 没有参照时海报标准: 0.625 / 0.5 = 1.25 正好落在边界上
        (P, 0.5, None, (625, 1000), (626, 1000)),
    ],
)
async def test_tolerance_boundary_is_inclusive(kind, poster_ratio, ref, just_inside, just_outside):
    results = {DMM_T: ref} if ref else {}
    sources = {OFFICIAL_T: "mgs", DMM_T: "dmm"} if ref else {OFFICIAL_T: "mgs"}
    urls = [OFFICIAL_T, DMM_T] if ref else [OFFICIAL_T]
    judge = _judge(kind, urls, sources, StubReader(results), tol=0.25, poster_ratio=poster_ratio)
    assert (await judge.judge(OFFICIAL_T, just_inside)).accept is True
    assert (await judge.judge(OFFICIAL_T, just_outside)).accept is False


@pytest.mark.asyncio
async def test_reference_is_read_once_and_skipped_for_dmm_first():
    reader = StubReader({DMM_T: (800, 538)})
    judge = _judge(J, [OFFICIAL_T, THIRD_T, DMM_T], {OFFICIAL_T: "a", THIRD_T: "b", DMM_T: "dmm"}, reader)
    await judge.judge(OFFICIAL_T, (1920, 1080))
    await judge.judge(THIRD_T, (1600, 1076))
    assert reader.calls == [DMM_T]


def test_trace_notes_only_describe_the_final_url():
    judge = _judge(J, [OFFICIAL_T, DMM_T], SRC_T, StubReader({}))
    trace = RatioTrace(J)
    assert trace.notes(DMM_T) == []
    trace.use(judge, DMM_T, (800, 538), BASIS_IS_DMM)
    assert trace.notes(DMM_T) == []  # 没有被拒的、用的就是 DMM: 没做过取舍
    verdict = cr.Verdict(False, reason=RejectReason.RATIO_MISMATCH, ref_url=DMM_T, ref_size=(800, 538))
    trace.reject(judge, OFFICIAL_T, (1920, 1080), verdict)
    notes = trace.notes(DMM_T)
    assert notes[0] == f"ratio_gate:used:dmm:is_dmm:800x538:{cr.short_hash(DMM_T)}"
    assert notes[1] == f"ratio_gate:rejected:mgs:ratio_mismatch:1920x1080:vs:dmm:800x538:{cr.short_hash(OFFICIAL_T)}"
    assert trace.notes(OFFICIAL_T) == []  # 最终用的不是判过的那张 (走了裁切 / 别的来源): 不写
    assert trace.notes(None) == []


# --- 读尺寸 ---


def _jpeg(size: Size, *, exif_orientation: int | None = None, icc_pad: int = 0) -> bytes:
    """``icc_pad`` > 0 时在帧头之前塞一段这么长的色彩配置, 把尺寸信息推到文件后面."""
    buf = BytesIO()
    img = Image.new("RGB", size, "blue")
    save_args: dict[str, object] = {}
    if exif_orientation is not None:
        exif = img.getexif()
        exif[274] = exif_orientation
        save_args["exif"] = exif
    if icc_pad:
        save_args["icc_profile"] = b"\0" * icc_pad
    img.save(buf, "JPEG", **save_args)
    return buf.getvalue()


class _PeekClient:
    """替身客户端: 每个网址按次给 ``PeekResult`` (用尽后重复最后一个), 记下 (网址, limit)."""

    def __init__(self, script: dict[str, list[PeekResult]]) -> None:
        self.script = script
        self.calls: list[tuple[str, int]] = []

    async def peek_bytes(self, url: str, limit: int, **_kw: object) -> PeekResult:
        self.calls.append((url, limit))
        steps = self.script[url]
        index = min(sum(1 for u, _ in self.calls if u == url) - 1, len(steps) - 1)
        step = steps[index]
        return PeekResult(
            None if step.data is None else step.data[:limit], step.status, step.final_url or url, step.error
        )


def _ok(data: bytes) -> PeekResult:
    return PeekResult(data, 206, None)


NO_ANSWER = PeekResult(None, None, None, "timeout")


@pytest.fixture
def no_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cr, "PEEK_RETRY_DELAY", 0)


@pytest.fixture
def noted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, dict]]:
    calls: list[tuple[str, str, dict]] = []

    async def fake_note(url: str, outcome: str, **fields: object) -> None:
        calls.append((url, outcome, dict(fields)))

    monkeypatch.setattr(cr.rc, "note_resource_fetch", fake_note)
    return calls


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_delay")
async def test_size_reader_reads_header_and_notes_the_probe(resource_store: ResourceStore, noted):
    big = _jpeg((3000, 2000)) + b"\0" * (PEEK_BYTES * 3)
    rot = _jpeg((300, 500), exif_orientation=6)
    client = _PeekClient({"https://a/1.jpg": [_ok(big)], "https://a/rot.jpg": [_ok(rot)]})
    reader = SizeReader(resource_store, cast("WebClient", client))
    assert (await reader.read("https://a/1.jpg")).size == (3000, 2000)
    assert (await reader.read("https://a/rot.jpg")).size == (500, 300)  # 按 EXIF 转正
    await reader.read("https://a/1.jpg")  # 同一网址只读一次
    assert client.calls == [("https://a/1.jpg", PEEK_BYTES), ("https://a/rot.jpg", PEEK_BYTES)]
    url, outcome, fields = noted[0]
    assert (url, outcome, fields["method"], fields["kind"], fields["http_status"]) == (
        "https://a/1.jpg",
        "size_read",
        "PEEK",
        "size_probe",
        206,
    )
    assert fields["detail"] == {"width": 3000, "height": 2000, "status": "ok", "final_url": "https://a/1.jpg"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_delay")
async def test_size_reader_rereads_larger_prefix_for_big_exif(resource_store: ResourceStore, noted):
    data = _jpeg((640, 480), icc_pad=PEEK_BYTES + 5000)
    assert len(data) > PEEK_BYTES
    client = _PeekClient({"https://a/big.jpg": [_ok(data)]})
    result = await SizeReader(resource_store, cast("WebClient", client)).read("https://a/big.jpg")
    assert result.size == (640, 480)
    assert client.calls == [("https://a/big.jpg", PEEK_BYTES), ("https://a/big.jpg", PEEK_BYTES_RETRY)]


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_delay")
@pytest.mark.parametrize(
    ("script", "status", "calls"),
    [
        ([NO_ANSWER, NO_ANSWER], SizeStatus.UNAVAILABLE, 2),  # 网络问题: 重试一次仍失败
        ([PeekResult(None, 503, None, "x"), PeekResult(None, 500, None, "x")], SizeStatus.UNAVAILABLE, 2),
        ([PeekResult(None, 404, None, "x")], SizeStatus.MISSING, 1),  # 4xx 不重试
        ([_ok(b"not an image")], SizeStatus.UNREADABLE, 1),  # 拿到字节但读不出尺寸
        (
            [PeekResult(_jpeg((800, 800)), 200, "https://imgsrc.dmm.com/x/now_printing/now_printing.jpg")],
            SizeStatus.UNREADABLE,  # 字节本身是能读出尺寸的真图, 但终址是占位图: 当读不到
            1,
        ),
    ],
    ids=["network_twice", "5xx_twice", "404", "bytes_unreadable", "placeholder_final_url"],
)
async def test_size_reader_failure_classes(resource_store: ResourceStore, noted, script, status, calls):
    client = _PeekClient({"https://a/x.jpg": script})
    result = await SizeReader(resource_store, cast("WebClient", client)).read("https://a/x.jpg")
    assert (result.size, result.status) == (None, status)
    assert len(client.calls) == calls
    assert noted[0][2]["detail"]["status"] == status


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_delay")
async def test_size_reader_retries_network_failure_once(resource_store: ResourceStore, noted):
    client = _PeekClient({"https://a/x.jpg": [NO_ANSWER, _ok(_jpeg((640, 480)))]})
    result = await SizeReader(resource_store, cast("WebClient", client)).read("https://a/x.jpg")
    assert (result.size, result.status) == ((640, 480), SizeStatus.OK)
    assert len(client.calls) == 2


@pytest.mark.asyncio
async def test_size_reader_exception_means_unavailable(resource_store: ResourceStore, noted):
    class _Broken:
        async def peek_bytes(self, *_a: object, **_k: object) -> PeekResult:
            raise RuntimeError("boom")

    result = await SizeReader(resource_store, cast("WebClient", _Broken())).read("https://a/x.jpg")
    assert result.status is SizeStatus.UNAVAILABLE


@pytest.mark.asyncio
async def test_size_reader_prefers_local_resource(resource_store: ResourceStore, noted):
    """资源库里已有这个网址的本地文件时直接量, 不发请求、也不记读尺寸."""
    url = "https://a/local.jpg"
    await resource_store.acquire(url, cast("WebClient", FakeClient({url: (640, 480)})))
    client = _PeekClient({})
    result = await SizeReader(resource_store, cast("WebClient", client)).read(url)
    assert (result.size, result.source) == ((640, 480), "local")
    assert client.calls == []
    assert [c for c in noted if c[2].get("method") == "PEEK"] == []


# --- 接线: materialize_images ---


def _gate(
    reader: StubReader,
    *,
    thumb: dict[str, str] | None = None,
    poster: dict[str, str] | None = None,
    jacket_tolerance: float = TOL,
    poster_tolerance: float = PTOL,
) -> RatioGate:
    return RatioGate(
        thumb_sources=thumb if thumb is not None else {OFFICIAL_T: "mgs", DMM_T: "dmm"},
        poster_sources=poster if poster is not None else {OFFICIAL_P: "mgs", DMM_P: "dmm"},
        jacket_tolerance=jacket_tolerance,
        poster_tolerance=poster_tolerance,
        reader=reader,
    )


async def _run(
    resource_store: ResourceStore,
    tmp_path: Path,
    sizes: dict[str, Size],
    gate: RatioGate,
    *,
    thumbs: list[str] | None = None,
    posters: list[str] | None = None,
    config: HotSettings | None = None,
    client: FakeClient | None = None,
):
    return await materialize_images(
        posters if posters is not None else [OFFICIAL_P, DMM_P],
        thumbs if thumbs is not None else [OFFICIAL_T, DMM_T],
        [],
        resource_store,
        cast("WebClient", client or FakeClient(sizes)),
        config or HotSettings(),
        tmp_path,
        content_type=ContentType.CENSORED,
        ratio_gate=gate,
    )


@pytest.mark.asyncio
async def test_default_settings_official_kept_and_notes_match_final_urls(resource_store: ResourceStore, tmp_path: Path):
    """默认设置: 封面官网 1600x1076 对 DMM 800x538 比例一致, 海报官网 1500x2125 (DMM 的 147x200 太小不作参照, 比标准) -> 都用官网,
    留痕记的就是 ``out.*_urls[0]``."""
    sizes = {OFFICIAL_T: (1600, 1076), OFFICIAL_P: (1500, 2125), DMM_T: (800, 538), DMM_P: (147, 200)}
    reader = StubReader({DMM_T: (800, 538), DMM_P: (147, 200)})
    out = await _run(resource_store, tmp_path, sizes, _gate(reader))
    assert out.thumb_urls[0] == OFFICIAL_T and out.poster_urls[0] == OFFICIAL_P
    assert (
        out.ratio_notes["thumb_urls"][0] == f"ratio_gate:used:mgs:dmm_ratio_match:1600x1076:{cr.short_hash(OFFICIAL_T)}"
    )
    assert (
        out.ratio_notes["poster_urls"][0] == f"ratio_gate:used:mgs:standard_match:1500x2125:{cr.short_hash(OFFICIAL_P)}"
    )
    assert all("rejected" not in n for notes in out.ratio_notes.values() for n in notes)


@pytest.mark.asyncio
async def test_mismatch_falls_to_dmm_and_rejected_goes_last(resource_store: ResourceStore, tmp_path: Path):
    sizes = {OFFICIAL_T: (1920, 1080), DMM_T: (800, 538), OFFICIAL_P: (1500, 2125), DMM_P: (500, 700)}
    reader = StubReader({DMM_T: (800, 538), DMM_P: (500, 700)})
    client = FakeClient(sizes)
    out = await _run(resource_store, tmp_path, sizes, _gate(reader), client=client)
    assert out.thumb_urls == [DMM_T, OFFICIAL_T]
    assert out.ratio_notes["thumb_urls"] == [
        f"ratio_gate:used:dmm:is_dmm:800x538:{cr.short_hash(DMM_T)}",
        f"ratio_gate:rejected:mgs:ratio_mismatch:1920x1080:vs:dmm:800x538:{cr.short_hash(OFFICIAL_T)}",
    ]
    # 海报官网 0.706 对 DMM 0.714 在 5% 内 -> 官网
    assert out.poster_urls[0] == OFFICIAL_P


@pytest.mark.asyncio
@pytest.mark.parametrize("dmm_fails", ["download", "placeholder"])
async def test_rejected_candidate_is_used_when_dmm_cannot_be_downloaded(
    resource_store: ResourceStore, tmp_path: Path, dmm_fails: str
):
    """合格候选 (DMM) 下载失败 / 是占位图, 才轮到被拒的官网图, 留痕 used_rejected_fallback, 且与最终用的一致."""
    sizes = {OFFICIAL_T: (1920, 1080), DMM_T: (800, 538)}

    class _Client(FakeClient):
        async def download(self, url: str, dest: Path, **kwargs) -> bool:
            reject = kwargs.get("reject_final_url")
            if dmm_fails == "placeholder" and url == DMM_T and reject is not None:
                reject("https://imgsrc.dmm.com/x/now_printing/now_printing.jpg")
                return False
            return await super().download(url, dest, **kwargs)

    client = _Client(sizes, fail={DMM_T} if dmm_fails == "download" else set())
    reader = StubReader({DMM_T: (800, 538)})
    out = await _run(resource_store, tmp_path, sizes, _gate(reader), posters=[], client=client)
    assert out.thumb_urls[0] == OFFICIAL_T
    assert out.ratio_notes["thumb_urls"][0] == (
        f"ratio_gate:used:mgs:{BASIS_USED_REJECTED_FALLBACK}:1920x1080:{cr.short_hash(OFFICIAL_T)}"
    )
    assert out.ratio_notes["thumb_urls"][1].startswith("ratio_gate:rejected:mgs:ratio_mismatch:1920x1080")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dmm_size", "first", "note"),
    [
        # DMM 自己给的是 16:9 宣传图 (只在流媒体上架): 与它比例一致的官网宽图排在被拒的「封套」前面
        ((1920, 1080), OFFICIAL_T, f"ratio_gate:used:waap:dmm_ratio_match:1000x563:{cr.short_hash(OFFICIAL_T)}"),
        # DMM 只有竖版正面图: 它说明不了这部片没有封套, 被拒的封套照旧兜底
        ((423, 600), THIRD_T, f"ratio_gate:used:mgs:{BASIS_USED_REJECTED_FALLBACK}:840x566:{cr.short_hash(THIRD_T)}"),
        # DMM 是 4:3 留白封套: 不是宽图, 被拒的封套照旧兜底
        ((800, 600), THIRD_T, f"ratio_gate:used:mgs:{BASIS_USED_REJECTED_FALLBACK}:840x566:{cr.short_hash(THIRD_T)}"),
    ],
)
async def test_wide_cover_matching_dmm_beats_rejected_jacket(
    resource_store: ResourceStore, tmp_path: Path, dmm_size: Size, first: str, note: str
):
    """排第一的封套比例图与 DMM 不符被拒; 后面有与 DMM 比例一致的 16:9 宽图时用宽图, 否则仍用被拒的封套兜底."""
    sizes = {THIRD_T: (840, 566), OFFICIAL_T: (1000, 563), DMM_T: dmm_size}
    reader = StubReader({DMM_T: dmm_size})
    gate = _gate(reader, thumb={THIRD_T: "mgs", OFFICIAL_T: "waap", DMM_T: "dmm"})
    out = await _run(resource_store, tmp_path, sizes, gate, thumbs=[THIRD_T, OFFICIAL_T, DMM_T], posters=[])
    assert out.thumb_urls[0] == first
    assert out.ratio_notes["thumb_urls"][0] == note
    assert any(n.startswith("ratio_gate:rejected:mgs:ratio_mismatch:840x566") for n in out.ratio_notes["thumb_urls"])


@pytest.mark.asyncio
async def test_short_first_poster_is_replaced_by_a_tall_qualified_one_and_stays_in_the_list(
    resource_store: ResourceStore, tmp_path: Path
):
    """海报: 官网 600x900 偏矮, 先换成够高的另一站 (与 DMM 比例一致): 用它, 官网留在表里 DMM 之后不再抢位."""
    other = "https://other.example/p.jpg"
    sizes = {
        OFFICIAL_T: (1600, 1076),
        DMM_T: (800, 538),
        OFFICIAL_P: (600, 900),
        other: (1000, 1420),
        DMM_P: (500, 700),
    }
    reader = StubReader({DMM_T: (800, 538), DMM_P: (500, 700)})
    gate = _gate(reader, poster={OFFICIAL_P: "mgs", other: "javdb", DMM_P: "dmm"})
    out = await _run(resource_store, tmp_path, sizes, gate, posters=[OFFICIAL_P, other, DMM_P])
    assert out.poster_urls == [other, OFFICIAL_P, DMM_P]
    assert out.ratio_notes["poster_urls"][0].startswith("ratio_gate:used:javdb:dmm_ratio_match:1000x1420")


@pytest.mark.asyncio
async def test_cropped_poster_is_not_judged_and_has_no_note(resource_store: ResourceStore, tmp_path: Path):
    """来源海报偏矮要从封面裁切: 不判海报、不读海报的参照图、不写海报留痕."""
    sizes = {OFFICIAL_T: (1600, 1076), DMM_T: (800, 538), OFFICIAL_P: (300, 420), DMM_P: (500, 700)}
    reader = StubReader({DMM_T: (800, 538), DMM_P: (500, 700)})
    out = await _run(resource_store, tmp_path, sizes, _gate(reader))
    assert out.poster_urls[0].startswith("/api/resources/")  # 裁切出来的
    assert "poster_urls" not in out.ratio_notes
    assert DMM_P not in reader.calls


@pytest.mark.asyncio
async def test_poster_switching_to_a_short_dmm_poster_ends_in_crop_without_poster_note(
    resource_store: ResourceStore, tmp_path: Path
):
    """官网海报够高 (本来不裁切) 但比例不符被拒, 换成的 DMM 小海报偏矮 -> 改走裁切; 海报留痕不写 (用的不是判过的那张)."""
    sizes = {OFFICIAL_T: (1600, 1076), DMM_T: (800, 538), OFFICIAL_P: (800, 450 * 2), DMM_P: (147, 200)}
    reader = StubReader({DMM_T: (800, 538), DMM_P: (147, 200)})
    out = await _run(resource_store, tmp_path, sizes, _gate(reader))
    assert out.poster_urls[0].startswith("/api/resources/")
    assert "poster_urls" not in out.ratio_notes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kinds", "asked"),
    [
        ({DownloadableResource.poster}, {DMM_P}),  # 没开封面下载: 封面不判、不读它的参照图
        ({DownloadableResource.thumb}, {DMM_T}),  # 没开海报下载: 海报不判
    ],
)
async def test_gate_skips_kinds_that_are_not_downloaded(
    resource_store: ResourceStore, tmp_path: Path, kinds: set[DownloadableResource], asked: set[str]
):
    sizes = {OFFICIAL_T: (1920, 1080), DMM_T: (800, 538), OFFICIAL_P: (1500, 2125), DMM_P: (500, 700)}
    reader = StubReader({DMM_T: (800, 538), DMM_P: (500, 700)})
    config = HotSettings(scraping=ScrapingConfig(download_resources=sorted(kinds), crop_poster=False))
    out = await _run(resource_store, tmp_path, sizes, _gate(reader), config=config)
    assert set(reader.calls) <= asked
    if DownloadableResource.poster not in kinds:
        assert "poster_urls" not in out.ratio_notes
    if DownloadableResource.thumb not in kinds:
        assert out.thumb_urls == [OFFICIAL_T, DMM_T] and "thumb_urls" not in out.ratio_notes


@pytest.mark.asyncio
async def test_verify_cover_off_disables_gate(resource_store: ResourceStore, tmp_path: Path):
    sizes = {OFFICIAL_T: (1920, 1080), DMM_T: (800, 538)}
    reader = StubReader({DMM_T: (800, 538)})
    config = HotSettings(scraping=ScrapingConfig(verify_cover=False))
    out = await _run(resource_store, tmp_path, sizes, _gate(reader), posters=[], config=config)
    assert out.thumb_urls[0] == OFFICIAL_T and out.ratio_notes == {} and reader.calls == []


@pytest.mark.asyncio
async def test_cover_tolerance_decides(resource_store: ResourceStore, tmp_path: Path):
    """scraping.cover_ratio_tolerance: 官网 1.55 对 DMM 1.487 差约 4.2%, 容差 3% 换回 DMM, 5% 采用官网."""
    sizes = {OFFICIAL_T: (1550, 1000), DMM_T: (800, 538)}
    firsts = {}
    for tol in (0.03, 0.05):
        config = HotSettings(scraping=ScrapingConfig(cover_ratio_tolerance=tol))
        gate = _gate(
            StubReader({DMM_T: (800, 538)}),
            jacket_tolerance=config.scraping.cover_ratio_tolerance,
            poster_tolerance=config.scraping.poster_ratio_tolerance,
        )
        out = await _run(resource_store, tmp_path / str(tol), sizes, gate, posters=[], config=config)
        firsts[tol] = out.thumb_urls[0]
    assert firsts == {0.03: DMM_T, 0.05: OFFICIAL_T}


@pytest.mark.asyncio
async def test_poster_tolerance_decides(resource_store: ResourceStore, tmp_path: Path):
    """scraping.poster_ratio_tolerance: 官网海报 0.667 对 DMM 0.714 差约 6.7%, 容差 5% 换回 DMM, 10% 采用官网."""
    sizes = {OFFICIAL_T: (800, 538), DMM_T: (800, 538), OFFICIAL_P: (800, 1200), DMM_P: (500, 700)}
    firsts = {}
    for tol in (0.05, 0.1):
        config = HotSettings(scraping=ScrapingConfig(poster_ratio_tolerance=tol))
        gate = _gate(
            StubReader({DMM_T: (800, 538), DMM_P: (500, 700)}),
            jacket_tolerance=config.scraping.cover_ratio_tolerance,
            poster_tolerance=config.scraping.poster_ratio_tolerance,
        )
        out = await _run(resource_store, tmp_path / str(tol), sizes, gate, config=config)
        firsts[tol] = out.poster_urls[0]
    assert firsts == {0.05: DMM_P, 0.1: OFFICIAL_P}


def test_new_settings_are_registered_as_image_provenance():
    stage = provenance.STAGE_RULES[provenance.ProvenanceStage.IMAGES]
    assert {"scraping.cover_ratio_tolerance", "scraping.poster_ratio_tolerance"} <= set(stage)


# --- 第 2 轮: 海报不推翻够高的来源海报 ---

DMM_P_TALL = "https://awsimgsrc.dmm.co.jp/pics_dig/mono/movie/abc00001/abc00001ps.jpg"
DEAD_P = "https://dead.example/p.jpg"


@pytest.mark.asyncio
async def test_tall_source_poster_is_kept_over_a_short_first_one(resource_store: ResourceStore, tmp_path: Path):
    """官网海报 300x428 排前面 (偏矮, 本来要换成够高的 DMM 800x1120), 官网封面 1600x1076: 海报仍用 DMM 800x1120, 不改走裁切;
    表里的死链只请求一次."""
    sizes = {OFFICIAL_T: (1600, 1076), DMM_T: (800, 538), OFFICIAL_P: (300, 428), DMM_P: (800, 1120)}
    reader = StubReader({DMM_T: (800, 538), DMM_P: (800, 1120)})
    client = FakeClient(sizes, fail={DEAD_P})
    out = await _run(
        resource_store,
        tmp_path,
        sizes,
        _gate(reader, poster={OFFICIAL_P: "mgs", DEAD_P: "x", DMM_P: "dmm"}),
        posters=[OFFICIAL_P, DEAD_P, DMM_P],
        client=client,
    )
    assert out.poster_urls[0] == DMM_P
    assert client.downloaded.count(DEAD_P) == 1
    assert "poster_urls" not in out.ratio_notes  # DMM 排首位之外的取舍里没有被拒的, 用的又是 DMM


@pytest.mark.asyncio
async def test_rejected_tall_poster_moves_on_to_a_later_tall_one(resource_store: ResourceStore, tmp_path: Path):
    """够高的官网海报比例不符被拒: 往后找够高又合格的 (DMM), 不回头收偏矮的."""
    short = "https://short.example/p.jpg"
    sizes = {
        OFFICIAL_T: (1600, 1076),
        DMM_T: (800, 538),
        short: (300, 428),
        OFFICIAL_P: (800, 1200),
        DMM_P: (500, 1000),
    }
    reader = StubReader({DMM_T: (800, 538), DMM_P: (500, 1000)})
    gate = _gate(reader, poster={short: "a", OFFICIAL_P: "mgs", DMM_P: "dmm"})
    out = await _run(resource_store, tmp_path, sizes, gate, posters=[short, OFFICIAL_P, DMM_P])
    assert out.poster_urls[0] == DMM_P
    assert out.ratio_notes["poster_urls"][0].startswith("ratio_gate:used:dmm:is_dmm:500x1000")


@pytest.mark.asyncio
async def test_nothing_qualifies_then_crop_when_crop_is_possible(resource_store: ResourceStore, tmp_path: Path):
    """够高的候选都被拒、其余偏矮: 开着裁切就从封面裁 (不拿被拒的), 海报不写留痕."""
    sizes = {OFFICIAL_T: (1600, 1076), DMM_T: (800, 538), OFFICIAL_P: (800, 1200), DMM_P: (300, 428)}
    reader = StubReader({DMM_T: (800, 538), DMM_P: (500, 700)})
    out = await _run(resource_store, tmp_path, sizes, _gate(reader))
    assert out.poster_urls[0].startswith("/api/resources/")
    assert "poster_urls" not in out.ratio_notes


# --- 补: 变异检验里活下来的情形 ---


@pytest.mark.asyncio
async def test_jacket_shaped_but_mismatched_cover_is_used_when_dmm_cannot_be_downloaded(
    resource_store: ResourceStore, tmp_path: Path
):
    """R13: 官网封面 1.55 落在封套范围内、但与 DMM 1.487 差 4.2% 被拒; DMM 下载失败 -> 回退用被拒的封套图."""
    sizes = {OFFICIAL_T: (1550, 1000), DMM_T: (800, 538)}
    reader = StubReader({DMM_T: (800, 538)})
    client = FakeClient(sizes, fail={DMM_T})
    out = await _run(resource_store, tmp_path, sizes, _gate(reader), posters=[], client=client)
    assert out.thumb_urls[0] == OFFICIAL_T
    assert out.ratio_notes["thumb_urls"][0].startswith(f"ratio_gate:used:mgs:{BASIS_USED_REJECTED_FALLBACK}:1550x1000")
    assert out.ratio_notes["thumb_urls"][1].startswith("ratio_gate:rejected:mgs:ratio_mismatch:1550x1000")


@pytest.mark.asyncio
async def test_all_posters_rejected_falls_back_to_the_first_rejected(resource_store: ResourceStore, tmp_path: Path):
    """R17: 不能裁切 (关了裁切) 且来源海报都不合格 (DMM 的海报下载失败): 用第一张被拒的."""
    other = "https://other.example/p.jpg"
    sizes = {OFFICIAL_T: (800, 538), DMM_T: (800, 538), OFFICIAL_P: (800, 1200), other: (900, 1500), DMM_P: (500, 700)}
    reader = StubReader({DMM_T: (800, 538), DMM_P: (500, 700)})
    gate = _gate(reader, poster={OFFICIAL_P: "mgs", other: "javdb", DMM_P: "dmm"})
    config = HotSettings(scraping=ScrapingConfig(crop_poster=False))
    out = await _run(
        resource_store,
        tmp_path,
        sizes,
        gate,
        posters=[OFFICIAL_P, other, DMM_P],
        config=config,
        client=FakeClient(sizes, fail={DMM_P}),
    )
    assert out.poster_urls[0] == OFFICIAL_P
    assert out.ratio_notes["poster_urls"][0].startswith(f"ratio_gate:used:mgs:{BASIS_USED_REJECTED_FALLBACK}:800x1200")
    assert [n.split(":")[2] for n in out.ratio_notes["poster_urls"][1:]] == ["mgs", "javdb"]


@pytest.mark.asyncio
async def test_poster_path_for_a_non_jacket_cover_only_takes_portrait_images(
    resource_store: ResourceStore, tmp_path: Path
):
    """R18: 封面不是封套图 (不裁切, 用来源海报): 第一张竖版海报被拒后, 后面横版的即使与参照比例一致也不能收; 用被拒的竖版那张."""
    port, land = "https://port.example/p.jpg", "https://land.example/p.jpg"
    sizes = {OFFICIAL_T: (1920, 1080), port: (600, 1000), land: (900, 600), DMM_P: (900, 600)}
    reader = StubReader({DMM_P: (900, 600)})
    gate = _gate(reader, thumb={OFFICIAL_T: "mgs"}, poster={port: "a", land: "b", DMM_P: "dmm"})
    out = await _run(resource_store, tmp_path, sizes, gate, thumbs=[OFFICIAL_T], posters=[port, land, DMM_P])
    assert out.poster_urls[0] == port
    assert out.ratio_notes["poster_urls"][0].startswith(f"ratio_gate:used:a:{BASIS_USED_REJECTED_FALLBACK}:600x1000")


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_retry_delay")
async def test_size_reader_without_egress_override_refuses_private_addresses(
    resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch, noted
):
    """R25: 读尺寸固定带图片下载的出站策略, 内网地址一个请求也不发."""
    session = _StubSession(_StubResponse(url="http://127.0.0.1/a.jpg", content=b"abc", stream=True))
    client = _blocked_client(monkeypatch, session)
    result = await SizeReader(resource_store, client).read("http://127.0.0.1/a.jpg")
    assert result.status is SizeStatus.UNAVAILABLE
    assert session.calls == []
    assert IMAGE_FETCH_EGRESS is not None


@pytest.mark.asyncio
async def test_local_placeholder_file_is_not_used_as_size(resource_store: ResourceStore, noted):
    """本地那份是已知占位图 (``meta["placeholder"]``): 不拿它量尺寸, 改读远端."""
    url = "https://a/ph.jpg"
    await resource_store.acquire(url, cast("WebClient", FakeClient({url: (111, 222)})))
    await resource_store.patch_meta(url, set_={"placeholder": {"sha256": "x"}})
    client = _PeekClient({url: [_ok(_jpeg((640, 480)))]})
    result = await SizeReader(resource_store, cast("WebClient", client)).read(url)
    assert (result.size, result.source) == ((640, 480), "peek")


@pytest.mark.asyncio
async def test_cache_hit_judging_passes_recheck_hours_to_acquire(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """判海报时往后找的候选也带 ``recheck_hours`` 去 acquire (命中缓存时按 ``checked_at`` 到期才发 HEAD 复核)."""
    sizes = {OFFICIAL_T: (1600, 1076), DMM_T: (800, 538), OFFICIAL_P: (800, 1200), DMM_P: (500, 1000)}
    reader = StubReader({DMM_T: (800, 538), DMM_P: (500, 1000)})
    seen: dict[str, float | None] = {}
    real = resource_store.acquire

    async def spy(url: str, client: WebClient, **kwargs: Any):
        if kwargs.get("kind") == "poster":
            seen[url] = kwargs.get("recheck_hours")
        return await real(url, client, **kwargs)

    monkeypatch.setattr(resource_store, "acquire", spy)
    config = HotSettings()
    config.scraping.resource_recheck_hours = 12
    out = await _run(resource_store, tmp_path, sizes, _gate(reader), config=config)
    assert out.poster_urls[0] == DMM_P
    assert seen == {OFFICIAL_P: 12, DMM_P: 12}


@pytest.mark.asyncio
async def test_failed_crop_after_all_posters_rejected_restores_the_tall_one_first(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """够高的官网海报被拒、其余偏矮 -> 改走裁切; 裁切失败时把原先够高的那张放回首位."""
    sizes = {OFFICIAL_T: (1600, 1076), DMM_T: (800, 538), OFFICIAL_P: (800, 1200), DMM_P: (300, 428)}
    reader = StubReader({DMM_T: (800, 538), DMM_P: (500, 700)})
    monkeypatch.setattr("amane.media.pipeline.crop_poster", lambda *a, **k: False)
    out = await _run(resource_store, tmp_path, sizes, _gate(reader))
    assert out.poster_urls == [OFFICIAL_P, DMM_P]


DUGA_T = "https://pic.duga.jp/unsecure/maker/0001/noauth/jacket.jpg"


@pytest.mark.asyncio
@pytest.mark.parametrize(("duga_size", "used"), [((1000, 672), True), ((800, 538), False), (None, False)])
async def test_larger_duga_cover_replaces_the_picked_cover(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, duga_size, used
):
    """(fork) 挑出 DMM 封面后, 同一张更大的 DUGA 图换上来, 没有来源海报时海报从它裁; 不更大 / 下不到就照旧."""
    monkeypatch.setattr("amane.media.duga_cover.compare_covers", lambda *_: CoverComparison(0.0))  # 假图是纯色的
    sizes = {DMM_T: (800, 538), **({DUGA_T: duga_size} if duga_size else {})}
    out = await materialize_images(
        [],
        [DMM_T],
        [],
        resource_store,
        cast("WebClient", FakeClient(sizes)),
        HotSettings(),
        tmp_path,
        content_type=ContentType.CENSORED,
        ratio_gate=_gate(StubReader({DMM_T: (800, 538)}), thumb={DMM_T: "dmm"}, poster={}),
        duga_covers=[DUGA_T],
    )
    cover = DUGA_T if used else DMM_T
    assert out.thumb_urls == ([DUGA_T, DMM_T] if used else [DMM_T])
    assert list(out.origins.values()) == [cover]
    assert any(n.startswith(f"duga_cover:{'used' if used else 'rejected'}:") for n in out.ratio_notes["thumb_urls"])


@pytest.mark.asyncio
async def test_duga_cover_does_not_change_the_poster_choice(
    resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """(fork) 来源海报和原封面一样高时照用来源海报: 换上更高的 DUGA 封面不让它变成「偏矮」而改走裁切."""
    monkeypatch.setattr("amane.media.duga_cover.compare_covers", lambda *_: CoverComparison(0.0))
    sizes = {DMM_T: (800, 538), DMM_P: (379, 538), DUGA_T: (1000, 672)}
    out = await materialize_images(
        [DMM_P],
        [DMM_T],
        [],
        resource_store,
        cast("WebClient", FakeClient(sizes)),
        HotSettings(),
        tmp_path,
        content_type=ContentType.CENSORED,
        ratio_gate=_gate(StubReader({DMM_T: (800, 538)}), thumb={DMM_T: "dmm"}, poster={DMM_P: "dmm"}),
        duga_covers=[DUGA_T],
    )
    assert out.thumb_urls[0] == DUGA_T and out.poster_urls[0] == DMM_P


MAKER_T = "https://maker.example.com/pb_abc-001.jpg"
MAKER_P = "https://maker.example.com/pf_abc-001.jpg"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cover_size", "poster_size", "cover_used", "poster_used"),
    [
        ((1600, 1076), (700, 994), True, True),
        ((1600, 1076), (390, 554), True, False),  # 官网海报大不出 1.1 倍
        ((800, 538), (700, 994), False, False),
    ],
)
async def test_larger_edition_cover_and_its_poster(
    resource_store: ResourceStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cover_size,
    poster_size,
    cover_used,
    poster_used,
):
    """(fork) 版次官网的同一张大封面换上, 来源海报比官网海报小就一起换; 之后的 DUGA 图不更大不再换."""
    monkeypatch.setattr("amane.media.duga_cover.compare_covers", lambda *_: CoverComparison(0.0))
    sizes = {DMM_T: (800, 538), DMM_P: (379, 538), MAKER_T: cover_size, MAKER_P: poster_size, DUGA_T: (1000, 672)}
    out = await materialize_images(
        [DMM_P],
        [DMM_T],
        [],
        resource_store,
        cast("WebClient", FakeClient(sizes)),
        HotSettings(),
        tmp_path,
        content_type=ContentType.CENSORED,
        ratio_gate=_gate(StubReader({DMM_T: (800, 538)}), thumb={DMM_T: "dmm"}, poster={DMM_P: "dmm"}),
        duga_covers=[DUGA_T],
        edition_covers=[MAKER_T],
        edition_posters={MAKER_T: MAKER_P},
    )
    assert out.thumb_urls == ([MAKER_T, DMM_T] if cover_used else [DUGA_T, DMM_T])
    assert out.poster_urls[0] == (MAKER_P if poster_used else DMM_P)
