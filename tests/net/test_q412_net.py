"""Q412 / Q413: 网络层和来源库的几处回归."""

from __future__ import annotations

import asyncio
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from amane.net.browser import SolverBackend, _LocalBackend
from amane.net.egress import EgressPolicy
from amane.net.errors import EgressRejected, FailureReason
from amane.net.http import RateLimiters, WebClient, _SkippedRequest
from amane.sources.purge import _read_lineage_shas
from amane.utils.replace import write_via_unique_tmp


@pytest.mark.asyncio
async def test_download_and_head_return_instead_of_raising_when_the_gate_refuses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = WebClient(limiters=RateLimiters(default_rate=1000))

    def refuse(url: str, host: str | None) -> None:
        raise _SkippedRequest(FailureReason.RATE_LIMITED, url=url, detail="budget_exhausted")

    monkeypatch.setattr(client, "_gate_request", refuse)
    dest = tmp_path / "a.jpg"

    assert await client.download("https://a.test/a.jpg", dest) is False
    assert await client.head_info("https://a.test/a.jpg") is None
    assert not list(tmp_path.iterdir())
    await client.close()


@pytest.mark.asyncio
async def test_use_paid_permit_spends_the_outer_permit_once() -> None:
    client = WebClient(limiters=RateLimiters(default_rate=1000))
    assert client.use_paid_permit() is True  # 不在 paid_permit 块里
    with client.paid_permit():
        assert client.use_paid_permit() is True
        assert client.use_paid_permit() is False
    await client.close()


@pytest.mark.asyncio
async def test_solver_takes_a_permit_for_every_request_after_the_first() -> None:
    """页面第一个站点请求算在调用方的许可上; solver 再发的请求各取一个."""
    acquired: list[str] = []

    async def acquire(url: str) -> None:
        acquired.append(url)

    solver = SolverBackend(
        web_provider=lambda: None,  # type: ignore[arg-type,return-value]
        url="http://solver.test:8191",
        default_timeout=1000,
        acquire=acquire,
        covered=lambda: False,  # 外层许可已经被别的请求用掉
    )
    solver._request_get = AsyncMock(  # type: ignore[method-assign]
        return_value={"status": "ok", "solution": {"response": "<html></html>", "status": 200}}
    )
    solver._ensure_session = AsyncMock(return_value=None)  # type: ignore[method-assign]

    await solver.get_page("https://a.test/1", scope="a")

    assert acquired == ["https://a.test/1"]
    await solver.close()


class _Context:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class _Engine:
    def __init__(self) -> None:
        self.contexts: list[_Context] = []

    async def new_context(self, proxy: Any = None) -> _Context:
        await asyncio.sleep(0)
        self.contexts.append(_Context())
        return self.contexts[-1]


class _Local(_LocalBackend):
    async def _launch(self, stack: Any) -> Any:
        return _Engine()


@pytest.mark.asyncio
async def test_concurrent_first_requests_share_one_browser_context() -> None:
    backend = _Local(proxy=None, default_timeout=1000, idle_timeout=0)

    first, second = await asyncio.gather(backend._context("a", None), backend._context("a", None))

    assert first is second
    await backend.close()


def test_concurrent_atomic_writes_leave_one_whole_file_and_no_tmp(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    payloads = [bytes([65 + i]) * 100_000 for i in range(4)]
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda data: write_via_unique_tmp(path, data), payloads))

    assert path.read_bytes() in payloads
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


@pytest.mark.parametrize(("address", "rejected"), [("127.0.0.1", True), ("10.0.0.8", True), ("93.184.216.34", False)])
def test_connected_address_is_checked_again(address: str, rejected: bool) -> None:
    policy = EgressPolicy()
    if not rejected:
        policy.ensure_connected("https://a.test/x", address)
        return
    with pytest.raises(EgressRejected) as caught:
        policy.ensure_connected("https://a.test/x", address)
    assert caught.value.failure is not None and not caught.value.failure.permanent
    EgressPolicy(allow_private=True).ensure_connected("https://a.test/x", address)


@pytest.mark.skipif(sys.platform != "win32", reason="UNC 路径只在 Windows 上有")
def test_lineage_hashes_are_readable_from_a_unc_path(tmp_path: Path) -> None:
    import sqlite3  # 只有这条用例用到

    db = tmp_path / "lineage.db"
    conn = sqlite3.connect(db)
    for table in ("field_values", "identity_site_verdicts"):
        conn.execute(f"CREATE TABLE {table} (payload_sha256 TEXT, superseded_by INTEGER)")
    conn.execute("INSERT INTO field_values VALUES ('abc', NULL)")
    conn.commit()
    conn.close()
    drive = db.resolve().drive.rstrip(":")
    unc = Path(f"\\\\localhost\\{drive}$") / db.resolve().relative_to(db.resolve().anchor)
    if not unc.is_file():
        pytest.skip("这台机器没有开管理共享")

    assert _read_lineage_shas(unc) == {"abc"}
