"""系列作品图片缓存: 占位图跳过、候选与剧照组的顺序、预算、not_found 与重试、只直出 info.json 列着的文件."""

import hashlib
import io
import json
from collections.abc import AsyncIterator, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PIL import Image

from amane.crawlers.models import SeriesWork
from amane.media.series_catalog_cache import (
    FAILED_RETRY_AFTER,
    INFO_NAME,
    JACKET_RETRY_AFTER,
    NEW_RELEASE_RETRY_AFTER,
    NEW_RELEASE_WINDOW,
    NOT_FOUND_RULE,
    RETRY_AFTER,
    ExtraCovers,
    SeriesCatalogImageCache,
    retry_delay,
    work_dir_name,
)
from amane.net.http import FAILURE_PERMANENT, FAILURE_SIZE_CAP
from tests.loop_heartbeat import heartbeat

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

    def __init__(self, status: int | None = None, failure: str | None = None) -> None:
        self.status = status
        self.failure = failure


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
            failures = kwargs.get("failure_out")
            if payload.failure is not None and isinstance(failures, list):
                failures.append(payload.failure)
            return False
        if isinstance(payload, _Redirect):
            reject = kwargs.get("reject_final_url")
            if callable(reject) and reject(payload.final_url):
                return False
            raise AssertionError("测试只模拟占位图的重定向")
        max_bytes = kwargs.get("max_bytes")
        if isinstance(max_bytes, int) and len(payload) > max_bytes:
            failures = kwargs.get("failure_out")
            if isinstance(failures, list):
                failures.append(FAILURE_SIZE_CAP)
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


@pytest.mark.parametrize(
    ("payloads", "rule", "due"),
    [
        # 旧口径 (没有 rule 键 / rule 1) 记的「确定没有」里混着 DNS 答成内网的拒绝: 不等 7 天, 立即重试一次.
        pytest.param({}, None, True, id="not-found-without-rule"),
        pytest.param({}, 1, True, id="not-found-rule-1"),
        pytest.param({}, "2", True, id="not-found-garbage-rule-reads-as-1"),
        pytest.param({}, NOT_FOUND_RULE, False, id="not-found-current-rule"),
        # 已缓存的不受口径影响.
        pytest.param({DIGITAL: _jpeg(150_000)}, None, False, id="cached-without-rule"),
    ],
)
@pytest.mark.asyncio
async def test_not_found_from_older_rule_is_retried_now(
    tmp_path: Path, payloads: dict[str, bytes | _Redirect | _Fail], rule: object, due: bool
) -> None:
    cache = _cache(tmp_path, _Client(payloads))
    await cache.fill(_work([DIGITAL]))
    path = cache.work_dir("ABC-001") / INFO_NAME
    info = json.loads(path.read_text(encoding="utf-8"))
    assert info["rule"] == NOT_FOUND_RULE
    if rule is None:
        del info["rule"]
    else:
        info["rule"] = rule
    path.write_text(json.dumps(info), encoding="utf-8")
    assert cache.due("ABC-001") is due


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
        pytest.param({DIGITAL: _Fail(failure=FAILURE_PERMANENT)}, "not_found", id="tls-or-redirect-permanent"),
        pytest.param({DIGITAL: _Fail(failure=FAILURE_SIZE_CAP), MONO: _Fail(404)}, "not_found", id="cover-over-cap"),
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
async def test_still_over_remaining_budget_stops_without_retry_loop(tmp_path: Path) -> None:
    """剧照超出剩余预算是确定结果: 停在那张, 不算不全, 过了重试间隔也不再下."""
    payloads: dict[str, bytes | _Redirect | _Fail] = {DIGITAL: _jpeg(150_000)}
    payloads |= {_still(n): _jpeg(60_000, "red") for n in range(1, 4)}
    cache = _cache(tmp_path, _Client(payloads), max_work_bytes=220_000)
    result = await cache.fill(_work([DIGITAL], [[_still(n) for n in range(1, 4)]]))
    assert result is not None and result.stills == ("still-01.jpg",)
    assert result.stills_incomplete is False and result.failures == 0
    assert cache.due("ABC-001", now=datetime.now(UTC) + FAILED_RETRY_AFTER + timedelta(minutes=1)) is False


@pytest.mark.asyncio
async def test_incomplete_stills_retry_skips_cover_download(tmp_path: Path) -> None:
    payloads: dict[str, bytes | _Redirect | _Fail] = {
        DIGITAL: _jpeg(150_000),
        _still(1): _jpeg(50_000, "red"),
        _still(2): _Fail(503),
    }
    client = _Client(payloads)
    cache = _cache(tmp_path, client)
    work = _work([DIGITAL], [[_still(1), _still(2)]])
    await cache.fill(work)
    payloads[_still(2)] = _jpeg(50_000, "green")
    client.calls.clear()
    result = await cache.fill(work, force=False) if cache.due("ABC-001") else None
    assert result is None  # 没到重试时间
    later = datetime.now(UTC) + timedelta(hours=2)
    info_path = cache.work_dir("ABC-001") / INFO_NAME
    info = json.loads(info_path.read_text(encoding="utf-8"))
    info["fetched_at"] = (later - timedelta(hours=3)).isoformat()
    info_path.write_text(json.dumps(info), encoding="utf-8")
    result = await cache.fill(work)
    assert result is not None and result.stills == ("still-01.jpg", "still-02.jpg")
    assert result.stills_incomplete is False and result.failures == 0
    assert DIGITAL not in client.calls


@pytest.mark.asyncio
async def test_failed_retry_keeps_existing_cached_files(tmp_path: Path) -> None:
    """已缓存的作品重下时封面临时失败: 原封面与剧照都还在, 页面状态仍是 cached, 只记失败次数."""
    payloads: dict[str, bytes | _Redirect | _Fail] = {DIGITAL: _jpeg(150_000), _still(1): _jpeg(50_000, "red")}
    client = _Client(payloads)
    cache = _cache(tmp_path, client)
    work = _work([DIGITAL], [[_still(1)]])
    await cache.fill(work)
    payloads[DIGITAL] = _Fail(503)
    result = await cache.fill(work, force=True)
    assert result is not None and result.status == "cached" and result.cover == "cover.jpg"
    assert result.stills == ("still-01.jpg",) and result.failures == 1
    assert cache.status("ABC-001")[0] == "cached"
    assert cache.file("ABC-001", "cover.jpg") is not None and cache.file("ABC-001", "still-01.jpg") is not None
    payloads[DIGITAL] = _Fail(404)
    result = await cache.fill(work, force=True)
    assert result is not None and result.status == "cached" and cache.file("ABC-001", "cover.jpg") is not None


@pytest.mark.asyncio
async def test_retry_failing_midway_keeps_previous_stills(tmp_path: Path) -> None:
    payloads: dict[str, bytes | _Redirect | _Fail] = {
        DIGITAL: _jpeg(150_000),
        _still(1): _jpeg(50_000, "red"),
        _still(2): _jpeg(50_000, "green"),
        _still(3): _Fail(503),
    }
    cache = _cache(tmp_path, _Client(payloads))
    work = _work([DIGITAL], [[_still(1), _still(2), _still(3)]])
    first = await cache.fill(work)
    assert first is not None and len(first.stills) == 2 and first.stills_incomplete
    payloads[_still(2)] = _Fail(503)
    again = await cache.fill(work, force=True)
    assert again is not None and again.stills == ("still-01.jpg", "still-02.jpg") and again.stills_incomplete
    assert cache.file("ABC-001", "still-02.jpg") is not None


def test_retry_delay_backs_off_and_caps() -> None:
    assert retry_delay(1) == FAILED_RETRY_AFTER
    assert retry_delay(2) == FAILED_RETRY_AFTER * 2
    assert retry_delay(3) == FAILED_RETRY_AFTER * 4
    assert retry_delay(50) == RETRY_AFTER


@pytest.mark.asyncio
async def test_repeated_failures_back_off(tmp_path: Path) -> None:
    cache = _cache(tmp_path, _Client({DIGITAL: _Fail()}))
    work = _work([DIGITAL])
    first = await cache.fill(work)
    second = await cache.fill(work, force=True)
    assert first is not None and second is not None and (first.failures, second.failures) == (1, 2)
    now = datetime.now(UTC)
    assert cache.due("ABC-001", now=now + timedelta(hours=1, minutes=1)) is False
    assert cache.due("ABC-001", now=now + timedelta(hours=2, minutes=1)) is True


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


@pytest.mark.asyncio
async def test_incomplete_stills_retry_reuses_existing_stills(tmp_path: Path) -> None:
    """补剧照: 已有的剧照直接沿用不重下, 从第一张缺的开始, 沿用的大小算进预算."""
    payloads: dict[str, bytes | _Redirect | _Fail] = {
        DIGITAL: _jpeg(150_000),
        _still(1): _jpeg(50_000, "red"),
        _still(2): _Fail(503),
        _still(3): _jpeg(50_000, "yellow"),
    }
    client = _Client(payloads)
    cache = _cache(tmp_path, client, max_work_bytes=270_000)
    work = _work([DIGITAL], [[_still(1), _still(2), _still(3)]])
    first = await cache.fill(work)
    assert first is not None and first.stills == ("still-01.jpg",) and first.stills_incomplete
    payloads[_still(2)] = _jpeg(50_000, "green")
    info_path = cache.work_dir("ABC-001") / INFO_NAME
    info = json.loads(info_path.read_text(encoding="utf-8"))
    info["fetched_at"] = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    info_path.write_text(json.dumps(info), encoding="utf-8")
    client.calls.clear()
    result = await cache.fill(work)
    assert result is not None and result.stills == ("still-01.jpg", "still-02.jpg")
    assert client.calls == [_still(2), _still(3)]  # 不重下封面与第 1 张
    # 预算 270 KB: 封面 150 + 沿用 50 + 第 2 张 50 = 250, 第 3 张 (50) 超出, 到此为止且不算不全.
    assert result.stills_incomplete is False
    assert cache.due("ABC-001", now=datetime.now(UTC) + timedelta(days=1)) is False


@pytest.mark.asyncio
async def test_incomplete_stills_retry_continues_in_same_set(tmp_path: Path) -> None:
    """上次剧照取自第 2 组: 补剧照接着第 2 组下, 不回头试第 1 组."""
    s1, s2 = (
        [_still(1, "https://x.example/a")],
        [_still(n, "https://pics.dmm.co.jp/digital/video/abc00001/abc00001jp") for n in (1, 2, 3)],
    )
    payloads: dict[str, bytes | _Redirect | _Fail] = {
        DIGITAL: _jpeg(150_000),
        s2[0]: _jpeg(50_000, "red"),
        s2[1]: _Fail(503),
        s2[2]: _jpeg(50_000, "green"),
    }
    client = _Client(payloads)
    cache = _cache(tmp_path, client)
    work = _work([DIGITAL], [s1, s2])
    first = await cache.fill(work)
    assert first is not None and first.still_set == 1 and first.stills_incomplete
    payloads[s2[1]] = _jpeg(50_000, "yellow")
    info_path = cache.work_dir("ABC-001") / INFO_NAME
    info = json.loads(info_path.read_text(encoding="utf-8"))
    info["fetched_at"] = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    info_path.write_text(json.dumps(info), encoding="utf-8")
    client.calls.clear()
    result = await cache.fill(work)
    assert result is not None and len(result.stills) == 3 and client.calls == [s2[1], s2[2]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payloads", "covers", "stills", "requests"),
    [
        # 配信封面 404, 通販封面下到; 剧照第 3 张超出预算: 每次发请求前都先等一次.
        pytest.param(
            {MONO: _jpeg(150_000)} | {_still(n): _jpeg(60_000, "red") for n in range(1, 6)},
            [DIGITAL, MONO],
            [_still(n) for n in range(1, 6)],
            [DIGITAL, MONO, _still(1), _still(2), _still(3)],
            id="every-request",
        ),
        # 封面一张都没有: 不再下剧照, 也不多等.
        pytest.param({}, [DIGITAL], [_still(1)], [DIGITAL], id="no-cover"),
    ],
)
async def test_pause_runs_before_each_request(
    tmp_path: Path,
    payloads: dict[str, bytes | _Redirect | _Fail],
    covers: list[str],
    stills: list[str],
    requests: list[str],
) -> None:
    events: list[str] = []

    class _Logged(_Client):
        async def download(self, url: str, dest: Path, **kwargs: object) -> bool:
            events.append(url)
            return await super().download(url, dest, **kwargs)

    async def pause() -> None:
        events.append("pause")

    cache = _cache(tmp_path, _Logged(payloads), max_work_bytes=300_000)
    await cache.fill(_work(covers, [stills]), pause=pause)
    assert events == [e for url in requests for e in ("pause", url)]


# --- 竖版封面换 DVD 封套 ---

JACKET = "https://pics.dmm.co.jp/mono/movie/adult/abc001dod/abc001dodpl.jpg"
STILL = "https://pics.dmm.co.jp/digital/video/abc00001/abc00001jp-1.jpg"


def _image(width: int, height: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), "green").save(buf, format="JPEG")
    return buf.getvalue() + b"\0" * 40_000


PORTRAIT, LANDSCAPE = _image(40, 60), _image(60, 40)


def _portrait_work() -> SeriesWork:
    return SeriesWork(number="ABC-001", cover_url=DIGITAL, dvd_covers=[MONO, JACKET], still_sets=[[STILL]])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payloads", "cover", "source", "landscape", "calls"),
    [
        pytest.param({DIGITAL: LANDSCAPE}, "cover.jpg", DIGITAL, True, [DIGITAL], id="横版封面不找封套"),
        pytest.param({DIGITAL: PORTRAIT, MONO: LANDSCAPE}, "jacket.jpg", MONO, True, [DIGITAL, MONO], id="竖图换封套"),
        pytest.param(
            {DIGITAL: PORTRAIT, MONO: PORTRAIT, JACKET: LANDSCAPE},
            "jacket.jpg",
            JACKET,
            True,
            [DIGITAL, MONO, JACKET],
            id="候选也是竖图就看下一个",
        ),
        pytest.param(
            {DIGITAL: PORTRAIT, MONO: _Redirect(NOW_PRINTING)},
            "cover.jpg",
            DIGITAL,
            False,
            [DIGITAL, MONO, JACKET],
            id="没出过 DVD 留竖图",
        ),
        pytest.param(
            {DIGITAL: PORTRAIT, MONO: _Fail(503), JACKET: LANDSCAPE},
            "cover.jpg",
            DIGITAL,
            None,
            [DIGITAL, MONO],
            id="临时失败下次再找",
        ),
    ],
)
async def test_portrait_cover_is_replaced_by_dvd_jacket(
    tmp_path: Path,
    payloads: dict[str, bytes | _Redirect | _Fail],
    cover: str,
    source: str,
    landscape: bool | None,
    calls: list[str],
) -> None:
    client = _Client({STILL: LANDSCAPE, **payloads})
    cache = _cache(tmp_path, client)
    got = await cache.fill(_portrait_work())
    assert got is not None
    assert (got.cover, got.cover_source, got.landscape) == (cover, source, landscape)
    assert client.calls == [*calls, STILL]
    assert got.stills == ("still-01.jpg",)
    assert {p.name for p in cache.work_dir("ABC-001").iterdir()} == {INFO_NAME, cover, "still-01.jpg"}
    assert cache.read("ABC-001") == got
    assert cache.file("ABC-001", cover) is not None
    assert cache.due("ABC-001") is (landscape is None)


async def _old_cache(tmp_path: Path, cover: bytes) -> None:
    """没记过横竖的旧缓存 (``info.json`` 没有 ``landscape``)."""
    cache = _cache(tmp_path, _Client({DIGITAL: cover, STILL: LANDSCAPE}))
    await cache.fill(_portrait_work().model_copy(update={"dvd_covers": []}))
    path = cache.work_dir("ABC-001") / INFO_NAME
    info = json.loads(path.read_text(encoding="utf-8"))
    del info["landscape"]
    path.write_text(json.dumps(info), encoding="utf-8")


@pytest.mark.asyncio
async def test_old_landscape_cache_is_only_marked(tmp_path: Path) -> None:
    await _old_cache(tmp_path, LANDSCAPE)
    client = _Client({})
    cache = _cache(tmp_path, client)
    before = cache.read("ABC-001")
    assert before is not None and before.landscape is None and cache.due("ABC-001")
    assert await cache.fill(_portrait_work()) is None
    after = cache.read("ABC-001")
    assert after == replace(before, landscape=True)
    assert client.calls == [] and not cache.due("ABC-001")


@pytest.mark.asyncio
async def test_old_portrait_cache_gets_jacket_without_redownloading_stills(tmp_path: Path) -> None:
    await _old_cache(tmp_path, PORTRAIT)
    client = _Client({MONO: LANDSCAPE})
    cache = _cache(tmp_path, client)
    got = await cache.fill(_portrait_work())
    assert got is not None and got.cover == "jacket.jpg" and got.stills == ("still-01.jpg",)
    assert client.calls == [MONO]
    assert cache.file("ABC-001", "cover.jpg") is None
    assert {p.name for p in cache.work_dir("ABC-001").iterdir()} == {INFO_NAME, "jacket.jpg", "still-01.jpg"}


@pytest.mark.asyncio
async def test_portrait_without_dvd_is_looked_up_again_later(tmp_path: Path) -> None:
    await _old_cache(tmp_path, PORTRAIT)
    cache = _cache(tmp_path, _Client({}))
    assert await cache.fill(_portrait_work()) is None
    looked = cache.read("ABC-001")
    assert looked is not None and looked.landscape is False and looked.cover == "cover.jpg"
    assert looked.fetched_at is not None
    assert not cache.due("ABC-001", now=looked.fetched_at + JACKET_RETRY_AFTER - timedelta(minutes=1))
    assert cache.due("ABC-001", now=looked.fetched_at + JACKET_RETRY_AFTER)


@pytest.mark.asyncio
async def test_failed_jacket_lookup_keeps_old_images_and_retries(tmp_path: Path) -> None:
    await _old_cache(tmp_path, PORTRAIT)
    cache = _cache(tmp_path, _Client({MONO: _Fail()}))
    assert await cache.fill(_portrait_work()) is None
    kept = cache.read("ABC-001")
    assert kept is not None and kept.cover == "cover.jpg" and kept.landscape is None and kept.stills
    assert cache.due("ABC-001")


# --- 来源的封面候选都没有: DVD 封套候选与兜底站 ---

RESCUED = "https://img.example.com/rescued.jpg"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payloads", "answers", "status", "source", "asked", "failures"),
    [
        pytest.param({DIGITAL: _Fail(503)}, [ExtraCovers((RESCUED,))], "failed", None, 0, 1, id="网络不通时不问"),
        pytest.param({MONO: LANDSCAPE}, [ExtraCovers((RESCUED,))], "cached", MONO, 0, 0, id="封套候选先试"),
        pytest.param(
            {RESCUED: LANDSCAPE},
            [ExtraCovers((RESCUED,)), ExtraCovers()],
            "cached",
            RESCUED,
            1,
            0,
            id="下到就不问下一站",
        ),
        pytest.param(
            {RESCUED: LANDSCAPE},
            [ExtraCovers(transient=True), ExtraCovers((DIGITAL, RESCUED))],
            "cached",
            RESCUED,
            2,
            0,
            id="前一站没答复不影响后一站",
        ),
        pytest.param({}, [ExtraCovers((RESCUED,))], "not_found", None, 1, 0, id="兜底站的图也没有"),
        pytest.param({}, [ExtraCovers(transient=True), ExtraCovers()], "not_found", None, 2, 1, id="有站没答复"),
        pytest.param({RESCUED: _Fail()}, [ExtraCovers((RESCUED,))], "not_found", None, 1, 1, id="兜底站的图临时下不到"),
    ],
)
async def test_missing_cover_is_looked_up_elsewhere(
    tmp_path: Path,
    payloads: dict[str, bytes | _Redirect | _Fail],
    answers: list[ExtraCovers],
    status: str,
    source: str | None,
    asked: int,
    failures: int,
) -> None:
    given: list[ExtraCovers] = []

    async def more(work: SeriesWork) -> AsyncIterator[ExtraCovers]:
        assert work.number == "ABC-001"
        for answer in answers:
            given.append(answer)
            yield answer

    client = _Client(payloads)
    cache = _cache(tmp_path, client, more_covers=more)
    got = await cache.fill(SeriesWork(number="ABC-001", cover_url=DIGITAL, dvd_covers=[MONO]))
    assert got is not None and (got.status, got.cover_source, got.failures) == (status, source, failures)
    assert len(given) == asked
    assert len(client.calls) == len(set(client.calls))  # 试过的地址不再试
    if status == "not_found":
        assert got.fetched_at is not None
        # 有站没答复的不等满 7 天
        assert cache.due("ABC-001", now=got.fetched_at + FAILED_RETRY_AFTER) is (failures > 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("days", "soon"),
    [
        pytest.param(10, True, id="还没发售"),
        pytest.param(-NEW_RELEASE_WINDOW.days + 1, True, id="刚发售"),
        pytest.param(-NEW_RELEASE_WINDOW.days - 1, False, id="发售已久"),
        pytest.param(None, False, id="没有发售日"),
    ],
)
async def test_not_found_around_the_release_is_retried_sooner(tmp_path: Path, days: int | None, soon: bool) -> None:
    release = (datetime.now(UTC).date() + timedelta(days=days)).isoformat() if days is not None else "未定"
    cache = _cache(tmp_path, _Client({}))
    got = await cache.fill(SeriesWork(number="ABC-001", cover_url=DIGITAL, release=release))
    assert got is not None and got.status == "not_found" and got.fetched_at is not None
    assert not cache.due("ABC-001", now=got.fetched_at + NEW_RELEASE_RETRY_AFTER - timedelta(minutes=1))
    assert cache.due("ABC-001", now=got.fetched_at + NEW_RELEASE_RETRY_AFTER) is soon


@pytest.mark.asyncio
async def test_loop_keeps_running_while_nothing_is_due(tmp_path: Path) -> None:
    """(fork) 整批「不用下」时逐部读 ``info.json`` 不在事件循环上."""
    client = _Client({DIGITAL: _jpeg(1000)})
    cache = _cache(tmp_path, client)
    work = _work([DIGITAL])
    assert await cache.fill(work) is not None
    calls = len(client.calls)
    async with heartbeat() as monitor:
        cache.due = monitor.guard(cache.due)  # type: ignore[method-assign]
        for _ in range(300):
            assert await cache.fill(work) is None
    assert monitor.alive == {"due": True}
    assert len(client.calls) == calls


@pytest.mark.asyncio
async def test_downloaded_image_is_read_off_the_event_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork, Q248) 下好的图整份读回来核哈希与大小: 放线程里读, 不在事件循环上读盘."""
    import threading

    on_loop: list[str] = []
    real = Path.read_bytes

    def spy(self: Path) -> bytes:
        if threading.current_thread() is threading.main_thread():
            on_loop.append(self.name)
        return real(self)

    cache = _cache(tmp_path, _Client({DIGITAL: _jpeg(150_000)}))
    monkeypatch.setattr(Path, "read_bytes", spy)
    result = await cache.fill(_work([DIGITAL]))

    assert result is not None and result.status == "cached"
    assert on_loop == []
