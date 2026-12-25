"""(fork) 缺项补问状态: 全库盘点短时缓存, 页面不用每次等几秒."""

import asyncio
from typing import TYPE_CHECKING

import pytest

from amane.handlers import online_check

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_status_reuses_inventory(client: AsyncClient, repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    await repo.upsert_metadata("AAA-001", title="t")
    calls: list[int] = []
    real = online_check.plan_online_checks

    async def spy(*args: object, **kwargs: object) -> online_check.Plan:
        calls.append(1)
        return await real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(online_check, "plan_online_checks", spy)

    async def remaining() -> int:
        return (await client.get("online-backfill")).json()["remaining"]

    assert (await client.patch("config", json={"completeness": {"required": ["plot"]}})).status_code == 200
    assert await remaining() == 1
    await repo.upsert_metadata("AAA-002", title="t")
    assert (await remaining(), len(calls)) == (1, 1)  # 时限内不重新盘点

    # 过了时限: 先给旧数, 后台重新盘点
    monkeypatch.setattr(online_check, "INVENTORY_TTL", 0.0)
    assert await remaining() == 1
    monkeypatch.setattr(online_check, "INVENTORY_TTL", 3600.0)
    for _ in range(200):
        if await remaining() == 2:
            break
        await asyncio.sleep(0.01)
    assert (await remaining(), len(calls)) == (2, 2)

    # 重试停下的片、改了要查的项, 当次就重新盘点
    await client.post("online-backfill/retry")
    assert (await remaining(), len(calls)) == (2, 3)
    assert (await client.patch("config", json={"completeness": {"required": ["series"]}})).status_code == 200
    assert (await remaining(), len(calls)) == (2, 4)
