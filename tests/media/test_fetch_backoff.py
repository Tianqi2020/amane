"""(fork) 404 与连不上的图片网址隔一段时间再取 (Q235): 判据是 ``resource_fetches`` 里的历次 GET."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from amane.media import resource_store as rs
from amane.media.fetch_backoff import pending_backoff
from amane.media.rejections import release_scope, retry_scope
from amane.sources import SOURCES_DB_NAME, SourcesStore
from amane.sources import runtime as sources_runtime
from tests.media.test_resource_recheck import IMG, VID, _Client, _png, _wc

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from pathlib import Path

    from amane.media import ResourceStore

NOW = datetime(2026, 6, 1, tzinfo=UTC)
M, H, D = timedelta(minutes=1), timedelta(hours=1), timedelta(days=1)


def _get(ago: timedelta, outcome: str = "http_error", status: int | None = 404, **detail: object) -> dict[str, Any]:
    if status is None:
        detail = {"download": "failed", **detail}
    return {"fetched_at": (NOW - ago).isoformat(), "outcome": outcome, "http_status": status, "detail": detail}


@pytest.mark.parametrize(
    ("history", "expected"),
    [
        pytest.param([], None, id="没取过"),
        pytest.param([_get(H)], ("gone", D - H), id="第一次 404 隔一天"),
        pytest.param([_get(2 * D)], None, id="过了一天"),
        pytest.param([_get(3 * D), _get(3 * D - H), _get(3 * D - 2 * H)], None, id="一天内连着几次只算一次"),
        pytest.param([_get(5 * D), _get(2 * D)], ("gone", 28 * D), id="隔一天以上又 404 过: 隔三十天"),
        pytest.param([_get(40 * D), _get(31 * D)], None, id="三十天到了"),
        pytest.param([_get(5 * D, status=410), _get(2 * D)], ("gone", 28 * D), id="410 同样"),
        pytest.param([_get(5 * D), _get(3 * D, "ok", 200), _get(H)], ("gone", D - H), id="取到过就从头算"),
        pytest.param(
            [_get(5 * D), _get(3 * D, "placeholder_rejected", 200), _get(H)], ("gone", D - H), id="占位图清零"
        ),
        pytest.param([_get(M, status=None)], ("unreachable", 4 * M), id="连不上先隔五分钟"),
        pytest.param([_get(6 * M, status=None)], None, id="五分钟过了"),
        pytest.param([_get(8 * M, status=None), _get(M, status=None)], ("unreachable", 19 * M), id="第二轮二十分钟"),
        pytest.param([_get((10 - n) * 10 * D, status=None) for n in range(10)], None, id="再多轮也不超过七天"),
        pytest.param(
            [_get((9 - n) * 10 * D + D, status=None) for n in range(10)], ("unreachable", 6 * D), id="上限七天"
        ),
        pytest.param([_get(M, status=None, failure="size_cap")], None, id="超过大小上限不算连不上"),
        pytest.param([_get(M, status=None, failure="local_write")], None, id="写盘失败不算"),
        pytest.param([_get(M, status=None, failure="length")], None, id="长度不符不算"),
        pytest.param([_get(M, status=None, failure="permanent")], ("unreachable", 4 * M), id="证书错误算连不上"),
        pytest.param([_get(H, status=429)], None, id="429 不计"),
        pytest.param([_get(H, status=403)], None, id="403 不计"),
        pytest.param([_get(H, status=503)], None, id="5xx 不计"),
        pytest.param([_get(2 * H), _get(H, status=403)], ("gone", D - 2 * H), id="403 不清零"),
        pytest.param([_get(H, "not_image", None, defect="truncated")], None, id="下到了坏内容不算连不上"),
    ],
)
def test_pending_backoff(history: list[dict[str, Any]], expected: tuple[str, timedelta] | None) -> None:
    got = pending_backoff(history, now=NOW)
    assert (None if got is None else (got.cause, got.until - NOW)) == expected


@pytest_asyncio.fixture
async def sources(tmp_path: Path) -> AsyncGenerator[SourcesStore]:
    store = SourcesStore(tmp_path / SOURCES_DB_NAME)
    sources_runtime.set_store(store)
    yield store
    sources_runtime.set_store(None)
    await store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("statuses", "verdicts", "cause", "status"),
    [
        ([404], [rs.CHECK_SOURCE_GONE], "gone", 404),
        ([], [rs.CHECK_CHANGED_UNFETCHED, rs.VERDICT_TRANSIENT], "network", None),
    ],
)
async def test_skipped_download_reports_like_a_failed_one(
    resource_store: ResourceStore,
    sources: SourcesStore,
    statuses: list[int],
    verdicts: list[str],
    cause: str,
    status: int | None,
) -> None:
    """第二次不发请求, 给调用方的结论与第一次真的失败一样; 用户要求重新取图时照旧请求.

    连不上的两次都带着同一个再取时刻 (第一次失败时就起了间隔, 自动重试据此排在它之后); 「上游没有」的不自动重试, 不带."""
    client = _Client(_png())
    client.fail_status = statuses
    seen: list[tuple[list[str], rs.DownloadProblem | None]] = []
    for _ in range(2):
        out: list[str] = []
        assert await resource_store.acquire(IMG, _wc(client), verdict_out=out) is None
        seen.append((out, resource_store.problem(IMG)))
    assert len(client.downloads) == 1
    assert seen[0] == seen[1]
    assert seen[0][0] == verdicts
    assert (problem := seen[0][1]) is not None and (problem.cause, problem.status) == (cause, status)
    assert (problem.held_until is not None) is (cause == "network")

    with retry_scope():
        await resource_store.acquire(IMG, _wc(client))
    await resource_store.acquire(IMG, _wc(client), recheck_hours=0)
    assert len(client.downloads) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(("statuses", "requests"), [([404], 1), ([], 2)])
async def test_videos_are_held_back_only_when_gone(
    resource_store: ResourceStore, sources: SourcesStore, statuses: list[int], requests: int
) -> None:
    """预告片 404 与图片一样隔一段时间再取; 连不上照旧每次都取. 用户要求重新取时照旧请求."""
    client = _Client(_png())
    client.fail_status = statuses
    out: list[str] = []
    for _ in range(2):
        out.clear()
        assert await resource_store.acquire(VID, _wc(client), kind="video", verdict_out=out) is None
    assert len(await sources.resource_fetch_history(VID)) == requests
    assert out[0] == (rs.CHECK_SOURCE_GONE if statuses else rs.CHECK_CHANGED_UNFETCHED)

    with retry_scope():
        await resource_store.acquire(VID, _wc(client), kind="video")
    assert len(await sources.resource_fetch_history(VID)) == requests + 1


@pytest.mark.parametrize(
    ("release", "expected"),
    [("2020-01-01", 30 * D), ("", 3 * D), (datetime.now(UTC).date().isoformat(), 3 * D)],
)
@pytest.mark.asyncio
async def test_second_gone_interval_follows_the_release_date(
    resource_store: ResourceStore,
    sources: SourcesStore,
    monkeypatch: pytest.MonkeyPatch,
    release: str,
    expected: timedelta,
) -> None:
    """第二轮起的 404 与占位图同一间隔: 新片或发行日不详 3 天, 其余 30 天."""
    rows = [_get(5 * D), _get(2 * D)]
    seen: list[timedelta] = []

    async def history(url: str) -> list[dict[str, Any]]:
        return rows

    def spy(history: list[dict[str, Any]], *, again: timedelta) -> None:
        seen.append(again)

    monkeypatch.setattr(rs.rc, "fetch_history", history)
    monkeypatch.setattr(rs, "pending_backoff", spy)
    with release_scope(release):
        await resource_store.acquire(IMG, _wc(_Client(_png())))
    assert seen == [expected]
    got = pending_backoff(rows, now=NOW, again=expected)
    assert got is not None and got.until - NOW == expected - 2 * D


@pytest.mark.asyncio
async def test_local_failures_do_not_hold_the_url(resource_store: ResourceStore, sources: SourcesStore) -> None:
    class _Capped(_Client):
        async def download(self, url: str, dest: Path, **kwargs: Any) -> bool:
            self.downloads.append(url)
            kwargs["failure_out"].append("size_cap")
            return False

    client = _Capped(_png())
    for _ in range(2):
        assert await resource_store.acquire(IMG, _wc(client)) is None
    assert len(client.downloads) == 2
