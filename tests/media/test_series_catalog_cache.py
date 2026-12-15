"""系列作品图片缓存: 占位图跳过、候选与剧照组的顺序、预算、not_found 与重试、只直出 info.json 列着的文件."""

import hashlib
import io
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PIL import Image

from amane.crawlers.models import SeriesWork
from amane.media.series_catalog_cache import (
    FAILED_RETRY_AFTER,
    INFO_NAME,
    RETRY_AFTER,
    SeriesCatalogImageCache,
    work_dir_name,
)

DIGITAL = "https://pics.dmm.co.jp/digital/video/abc00001/abc00001pl.jpg"
MONO = "https://pics.dmm.co.jp/mono/movie/adult/abc001/abc001pl.jpg"
OTHER_HOST = "https://img.example.com/abc001.jpg"
NOW_PRINTING = "https://imgsrc.dmm.com/pics/mono/movie/n/now_printing/now_printing.jpg?w=800"


def _jpeg(total: int, color: str = "blue") -> bytes:
    """合法 JPEG 后补零到 ``total`` 字节 (颜色不同, 哈希不同)."""
    buf = io.BytesIO()
    Image.new("RGB", (60, 40), color).save(buf, format="JPEG")
    data = buf.getvalue()
    assert total >= len(data)
    return data + b"\0" * (total - len(data))


class _Redirect:
    def __init__(self, final_url: str) -> None:
        self.final_url = final_url


class _Fail:
    """下载失败: ``status`` 为 None 是连接错误 / 超时 (没有状态码), 否则是 HTTP 错误状态."""

    def __init__(self, status: int | None = None) -> None:
        self.status = status


class _Client:
    """按网址给字节; ``_Redirect`` 模拟上游 302 到占位图 (下载通道先问 ``reject_final_url``); ``_Fail`` 模拟失败;
    没列的网址按 404 失败."""

    def __init__(self, payloads: Mapping[str, bytes | _Redirect | _Fail]) -> None:
        self.payloads = payloads
        self.calls: list[str] = []

    async def download(self, url: str, dest: Path, **kwargs: object) -> bool:
        self.calls.append(url)
        payload = self.payloads.get(url)
        if payload is None:
            payload = _Fail(404)
        if isinstance(payload, _Fail):
            statuses = kwargs.get("status_out")
            if payload.status is not None and isinstance(statuses, list):
                statuses.append(payload.status)
            return False
        if isinstance(payload, _Redirect):
            reject = kwargs.get("reject_final_url")
            if callable(reject) and reject(payload.final_url):
                return False
            raise AssertionError("测试只模拟占位图的重定向")
        max_bytes = kwargs.get("max_bytes")
        if isinstance(max_bytes, int) and len(payload) > max_bytes:
            return False
        dest.write_bytes(payload)
        return True


def _cache(tmp_path: Path, client: _Client | None, **kwargs: object) -> SeriesCatalogImageCache:
    return SeriesCatalogImageCache(tmp_path / "series-catalog", client, **kwargs)  # type: ignore[arg-type]


def _work(covers: list[str], still_sets: list[list[str]] | None = None, number: str = "ABC-001") -> SeriesWork:
    return SeriesWork(
        number=number,
        title="t",
        cover_url=covers[0] if covers else None,
        cover_candidates=covers[1:],
        still_sets=still_sets or [],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payloads", "expect_source"),
    [
        pytest.param({DIGITAL: _jpeg(150_000)}, DIGITAL, id="first-candidate-real"),
        pytest.param(
            {DIGITAL: _Redirect(NOW_PRINTING), MONO: _jpeg(150_000)}, MONO, id="digital-redirects-to-now-printing"
        ),
        pytest.param({MONO: _jpeg(150_000)}, MONO, id="digital-fails-mono-real"),
        # DMM 是实测校准过的主机: 低于封面下限 (20 KB) 的小图按占位图处理.
        pytest.param({DIGITAL: _jpeg(3_000), MONO: _jpeg(150_000)}, MONO, id="tiny-on-calibrated-host-skipped"),
        pytest.param({DIGITAL: b"<html>gone</html>" * 100, MONO: _jpeg(150_000)}, MONO, id="not-an-image-skipped"),
        # 未校准的主机不按大小判, 小图照常用.
        pytest.param({OTHER_HOST: _jpeg(3_000)}, OTHER_HOST, id="tiny-on-uncalibrated-host-kept"),
    ],
)
async def test_cover_takes_first_real_candidate(
    tmp_path: Path, payloads: dict[str, bytes | _Redirect], expect_source: str
) -> None:
    cache = _cache(tmp_path, _Client(payloads))
    covers = [DIGITAL, MONO] if expect_source != OTHER_HOST else [OTHER_HOST]
    result = await cache.fill(_work(covers))
    assert result is not None
    assert result.status == "cached"
    assert result.cover_source == expect_source
    assert cache.status("ABC-001")[0] == "cached"
    assert cache.file("ABC-001", "cover.jpg") is not None


@pytest.mark.asyncio
async def test_confirmed_placeholder_hash_is_skipped(tmp_path: Path) -> None:
    fake = _jpeg(150_000, "red")
    real = _jpeg(150_000, "green")
    cache = _cache(
        tmp_path,
        _Client({DIGITAL: fake, MONO: real}),
        confirmed_placeholder=lambda: frozenset({hashlib.sha256(fake).hexdigest()}),
    )
    result = await cache.fill(_work([DIGITAL, MONO]))
    assert result is not None and result.cover_source == MONO
    path = cache.file("ABC-001", "cover.jpg")
    assert path is not None and path.read_bytes() == real


@pytest.mark.asyncio
async def test_all_candidates_placeholder_is_not_found(tmp_path: Path) -> None:
    cache = _cache(tmp_path, _Client({DIGITAL: _Redirect(NOW_PRINTING), MONO: _jpeg(2_000)}))
    result = await cache.fill(_work([DIGITAL, MONO], [[f"{DIGITAL}-1"]]))
    assert result is not None
    assert result.status == "not_found"
    assert result.cover is None and result.stills == ()
    status, cached = cache.status("ABC-001")
    assert status == "not_found" and cached is not None
    assert cache.file("ABC-001", "cover.jpg") is None
    info = json.loads((cache.work_dir("ABC-001") / INFO_NAME).read_text(encoding="utf-8"))
    assert info["sources_tried"] == [DIGITAL, MONO]
    assert info["title"] == "t"


@pytest.mark.asyncio
async def test_no_covers_is_not_found(tmp_path: Path) -> None:
    cache = _cache(tmp_path, _Client({}))
    result = await cache.fill(_work([]))
    assert result is not None and result.status == "not_found"


def _still(n: int, base: str = "https://pics.dmm.co.jp/digital/video/abc00001/abc00001jp") -> str:
    return f"{base}-{n}.jpg"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sets", "available", "expect"),
    [
        pytest.param([[_still(1), _still(2), _still(3)]], {1, 2, 3}, 3, id="whole-set"),
        pytest.param([[_still(1), _still(2), _still(3)]], {1, 3}, 1, id="stops-at-first-gap"),
        pytest.param([[_still(1)], [_still(2), _still(3)]], {2, 3}, 2, id="first-set-gone-second-used"),
        pytest.param([[_still(1)], [_still(2)]], {1, 2}, 1, id="only-first-working-set"),
        pytest.param([], set(), 0, id="no-stills"),
    ],
)
async def test_stills_take_first_working_set(
    tmp_path: Path, sets: list[list[str]], available: set[int], expect: int
) -> None:
    payloads: dict[str, bytes | _Redirect | _Fail] = {DIGITAL: _jpeg(150_000)}
    for n in available:
        payloads[_still(n)] = _jpeg(50_000, ("red", "green", "yellow")[n % 3])
    cache = _cache(tmp_path, _Client(payloads))
    result = await cache.fill(_work([DIGITAL], sets))
    assert result is not None
    assert result.stills == tuple(f"still-{i:02d}.jpg" for i in range(1, expect + 1))
    for name in result.stills:
        assert cache.file("ABC-001", name) is not None


@pytest.mark.asyncio
async def test_budget_keeps_cover_and_stops_stills(tmp_path: Path) -> None:
    payloads: dict[str, bytes | _Redirect | _Fail] = {DIGITAL: _jpeg(150_000)}
    payloads |= {_still(n): _jpeg(60_000, "red") for n in range(1, 6)}
    cache = _cache(tmp_path, _Client(payloads), max_work_bytes=300_000)
    result = await cache.fill(_work([DIGITAL], [[_still(n) for n in range(1, 6)]]))
    assert result is not None
    assert result.cover == "cover.jpg"
    assert len(result.stills) == 2  # 150 KB + 2 x 60 KB <= 300 KB, 第 3 张超出
    total = sum(p.stat().st_size for p in cache.work_dir("ABC-001").iterdir() if p.name != INFO_NAME)
    assert total <= 300_000


@pytest.mark.asyncio
async def test_cover_over_budget_is_not_cached(tmp_path: Path) -> None:
    cache = _cache(tmp_path, _Client({DIGITAL: _jpeg(150_000)}), max_work_bytes=100_000)
    result = await cache.fill(_work([DIGITAL]))
    assert result is not None and result.cover is None


@pytest.mark.asyncio
async def test_cached_work_is_not_downloaded_again(tmp_path: Path) -> None:
    client = _Client({DIGITAL: _jpeg(150_000)})
    cache = _cache(tmp_path, client)
    assert await cache.fill(_work([DIGITAL])) is not None
    assert await cache.fill(_work([DIGITAL])) is None
    assert client.calls == [DIGITAL]
    assert await cache.fill(_work([DIGITAL]), force=True) is not None


@pytest.mark.parametrize(
    ("age", "due"),
    [
        pytest.param(timedelta(days=1), False, id="recent"),
        pytest.param(RETRY_AFTER + timedelta(minutes=1), True, id="past-retry"),
    ],
)
@pytest.mark.asyncio
async def test_not_found_is_retried_after_interval(tmp_path: Path, age: timedelta, due: bool) -> None:
    cache = _cache(tmp_path, _Client({}))
    await cache.fill(_work([DIGITAL]))
    assert cache.due("ABC-001") is False
    assert cache.due("ABC-001", now=datetime.now(UTC) + age) is due


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payloads", "status"),
    [
        pytest.param({DIGITAL: _Fail(404), MONO: _Fail(403)}, "not_found", id="all-4xx"),
        pytest.param({DIGITAL: _Redirect(NOW_PRINTING), MONO: _Fail(410)}, "not_found", id="placeholder-and-gone"),
        pytest.param({DIGITAL: _Fail(404), MONO: _Fail()}, "failed", id="one-connection-error"),
        pytest.param({DIGITAL: _Fail(503), MONO: _Fail(404)}, "failed", id="one-5xx"),
        pytest.param({DIGITAL: _Fail(429), MONO: _Redirect(NOW_PRINTING)}, "failed", id="rate-limited"),
        pytest.param({DIGITAL: _Fail(408)}, "failed", id="request-timeout"),
    ],
)
async def test_cover_status_separates_gone_from_transient(
    tmp_path: Path, payloads: dict[str, bytes | _Redirect | _Fail], status: str
) -> None:
    cache = _cache(tmp_path, _Client(payloads))
    result = await cache.fill(_work([DIGITAL, MONO]))
    assert result is not None and result.status == status and result.cover is None
    assert cache.status("ABC-001")[0] == status


@pytest.mark.asyncio
async def test_failed_is_retried_after_short_interval(tmp_path: Path) -> None:
    payloads: dict[str, bytes | _Redirect | _Fail] = {DIGITAL: _Fail()}
    cache = _cache(tmp_path, _Client(payloads))
    await cache.fill(_work([DIGITAL]))
    assert cache.due("ABC-001") is False
    assert cache.due("ABC-001", now=datetime.now(UTC) + FAILED_RETRY_AFTER + timedelta(minutes=1)) is True
    assert FAILED_RETRY_AFTER < RETRY_AFTER
    payloads[DIGITAL] = _jpeg(150_000)
    result = await cache.fill(_work([DIGITAL]), force=True)
    assert result is not None and result.status == "cached"


@pytest.mark.asyncio
async def test_transient_still_failure_keeps_cover_and_retries_stills_later(tmp_path: Path) -> None:
    payloads: dict[str, bytes | _Redirect | _Fail] = {
        DIGITAL: _jpeg(150_000),
        _still(1): _jpeg(50_000, "red"),
        _still(2): _Fail(503),
    }
    cache = _cache(tmp_path, _Client(payloads))
    result = await cache.fill(_work([DIGITAL], [[_still(1), _still(2), _still(3)]]))
    assert result is not None and result.status == "cached"
    assert result.stills == ("still-01.jpg",) and result.stills_incomplete is True
    assert cache.status("ABC-001")[0] == "cached"
    assert cache.due("ABC-001") is False
    later = datetime.now(UTC) + FAILED_RETRY_AFTER + timedelta(minutes=1)
    assert cache.due("ABC-001", now=later) is True
    payloads[_still(2)] = _jpeg(50_000, "green")
    payloads[_still(3)] = _jpeg(50_000, "yellow")
    full = await cache.fill(_work([DIGITAL], [[_still(1), _still(2), _still(3)]]), force=True)
    assert full is not None and len(full.stills) == 3 and full.stills_incomplete is False
    assert cache.due("ABC-001", now=later) is False


@pytest.mark.asyncio
async def test_still_gone_is_not_retried(tmp_path: Path) -> None:
    payloads: dict[str, bytes | _Redirect | _Fail] = {DIGITAL: _jpeg(150_000), _still(1): _Fail(404)}
    cache = _cache(tmp_path, _Client(payloads))
    result = await cache.fill(_work([DIGITAL], [[_still(1)]]))
    assert result is not None and result.stills_incomplete is False
    assert cache.due("ABC-001", now=datetime.now(UTC) + RETRY_AFTER * 2) is False


@pytest.mark.asyncio
async def test_refill_removes_files_no_longer_listed(tmp_path: Path) -> None:
    payloads: dict[str, bytes | _Redirect | _Fail] = {
        DIGITAL: _jpeg(150_000),
        _still(1): _jpeg(50_000),
        _still(2): _jpeg(50_000),
    }
    client = _Client(payloads)
    cache = _cache(tmp_path, client)
    await cache.fill(_work([DIGITAL], [[_still(1), _still(2)]]))
    del payloads[_still(2)]
    result = await cache.fill(_work([DIGITAL], [[_still(1), _still(2)]]), force=True)
    assert result is not None and result.stills == ("still-01.jpg",)
    assert not (cache.work_dir("ABC-001") / "still-02.jpg").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    ["../info.json", "info.json", "cover.exe", "still-1.jpg", "still-99.jpg", "..\\cover.jpg"],
)
async def test_file_only_serves_listed_cache_files(tmp_path: Path, name: str) -> None:
    cache = _cache(tmp_path, _Client({DIGITAL: _jpeg(150_000)}))
    await cache.fill(_work([DIGITAL]))
    assert cache.file("ABC-001", name) is None


def test_unknown_work_is_pending(tmp_path: Path) -> None:
    cache = _cache(tmp_path, None)
    assert cache.status("ABC-001") == ("pending", None)
    assert cache.due("ABC-001") is True


@pytest.mark.asyncio
async def test_without_client_fill_does_nothing(tmp_path: Path) -> None:
    cache = _cache(tmp_path, None)
    assert await cache.fill(_work([DIGITAL])) is None
    assert not cache.base_dir.exists()


def test_corrupt_info_reads_as_pending(tmp_path: Path) -> None:
    cache = _cache(tmp_path, None)
    target = cache.work_dir("ABC-001")
    target.mkdir(parents=True)
    (target / INFO_NAME).write_text("{not json", encoding="utf-8")
    assert cache.status("ABC-001") == ("pending", None)


@pytest.mark.parametrize(
    ("number", "expect"),
    [
        ("ABC-001", "ABC-001"),
        ("FC2-PPV-123", "FC2-PPV-123"),
        ("FC2-PPV-123", "FC2-PPV-123"),
    ],
)
def test_work_dir_name_keeps_plain_numbers(number: str, expect: str) -> None:
    assert work_dir_name(number) == expect


@pytest.mark.parametrize("number", ["A/B..C", "", "..", ".hidden", "ABC.", "ＡＢＣ-001", "a b"])
def test_work_dir_name_sanitized_gets_hash_suffix(number: str) -> None:
    name = work_dir_name(number)
    digest = hashlib.sha1(number.encode("utf-8"), usedforsecurity=False).hexdigest()[:8]
    assert name.endswith(f"-{digest}")
    assert not name.startswith(".") and not name.endswith(".")
    assert "/" not in name and "\\" not in name


def test_work_dir_name_does_not_collide_after_sanitizing() -> None:
    assert work_dir_name("ＡＢＣ-001") != work_dir_name("ＸＹＺ-001")
    assert work_dir_name("ABC") != work_dir_name("ABC.")
