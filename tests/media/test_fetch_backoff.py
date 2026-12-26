"""(fork) 404 与连不上的图片网址隔一段时间再取 (Q235): 判据是 ``resource_fetches`` 里的历次 GET."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from amane.media import resource_store as rs
from amane.media.fetch_backoff import pending_backoff
from amane.media.rejections import retry_scope
from amane.sources import SOURCES_DB_NAME, SourcesStore
from amane.sources import runtime as sources_runtime
from tests.media.test_resource_recheck import IMG, VID, _Client, _png, _wc

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from pathlib import Path

    from amane.media import ResourceStore

NOW = datetime(2026, 6, 1, tzinfo=UTC)
H, D = timedelta(hours=1), timedelta(days=1)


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
        pytest.param([_get(H / 2, status=None)], ("unreachable", H / 2), id="连不上隔一小时"),
        pytest.param([_get(2 * H, status=None)], None, id="一小时过了"),
        pytest.param([_get(3 * H, status=None), _get(H, status=None)], ("unreachable", 3 * H), id="第二轮四小时"),
        pytest.param([_get((10 - n) * 40 * D, status=None) for n in range(10)], None, id="再多轮也不超过三十天"),
        pytest.param(
            [_get((9 - n) * 40 * D + D, status=None) for n in range(10)], ("unreachable", 29 * D), id="上限三十天"
        ),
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
    """第二次不发请求, 给调用方的结论与第一次真的失败一样; 用户要求重新取图时照旧请求."""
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

    with retry_scope():
        await resource_store.acquire(IMG, _wc(client))
    await resource_store.acquire(IMG, _wc(client), recheck_hours=0)
    assert len(client.downloads) == 3


@pytest.mark.asyncio
async def test_videos_are_not_held_back(resource_store: ResourceStore, sources: SourcesStore) -> None:
    client = _Client(_png())
    client.fail_status = [404]
    for _ in range(2):
        assert await resource_store.acquire(VID, _wc(client), kind="video") is None
    assert len(await sources.resource_fetch_history(VID)) == 2
