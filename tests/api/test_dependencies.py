"""(fork) 「依赖项」页的接口: 列表、检查、开始操作与冲突、日志."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.dependencies.test_service import Bench

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import FastAPI
    from httpx2 import AsyncClient

pytestmark = pytest.mark.asyncio(loop_scope="function")


@pytest.fixture
def bench(app: FastAPI, client: AsyncClient, tmp_path: Path) -> Bench:
    """换成假的依赖项: 不联网, 也不碰本机装着的程序."""
    bench = Bench(tmp_path / "bench")
    app.state.runtime.dependencies = bench.service
    return bench


async def test_real_items_are_listed(client: AsyncClient) -> None:
    rows = {row["name"]: row for row in (await client.get("dependencies")).json()["rows"]}
    assert {"mihomo", "ollama", "waifu2x", "winrar", "claude"} <= set(rows)
    assert rows["mihomo"]["probe"]["state"] == "missing" and rows["mihomo"]["auto_update"] is False
    assert rows["winrar"]["auto_update"] is None  # 只提醒, 不能由本程序更新
    packages = (await client.get("dependencies/packages")).json()
    assert {"fastapi", "sqlmodel"} <= {item["name"] for item in packages["packages"]}


async def test_check_update_and_log(client: AsyncClient, bench: Bench, tmp_path: Path) -> None:
    item = bench.add("mihomo", "2.0")
    assert (await client.get("dependencies/updates")).json() == []
    assert (await client.post("dependencies/check")).json()["rows"][0]["newer"] is True
    assert (await client.get("dependencies/updates")).json() == ["mihomo"]

    item.release.clear()
    assert (await client.post("dependencies/mihomo/update")).status_code == 202
    busy = await client.post("dependencies/mihomo/update")
    assert busy.status_code == 409 and busy.json()["detail"] == "上一个操作还没做完"
    item.release.set()
    await bench.settled()
    row = (await client.get("dependencies")).json()["rows"][0]
    assert (row["probe"]["version"], row["operation"]["ok"], row["newer"]) == ("2.0", True, False)

    log = (await client.get("dependencies/mihomo/log")).json()
    assert [entry["text"] for entry in log["entries"]][-1] == "已从 1.0 更新到 2.0"
    assert log["output"] is None


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        ("POST", "dependencies/nope/update", 404),
        ("POST", "dependencies/mihomo/format", 422),
        ("GET", "dependencies/nope/log", 404),
        ("GET", "dependencies/mihomo/log?lines=0", 422),
    ],
)
async def test_bad_requests(client: AsyncClient, bench: Bench, method: str, path: str, status: int) -> None:
    item = bench.add()
    assert (await client.request(method, path)).status_code == status
    assert item.tried == []
