"""JavLibrary 同步接口: 状态、手动触发 (开关 / 去重)、「删掉的片」设置、想要清单分页."""

import json
from typing import TYPE_CHECKING

import pytest

from amane.db.models import TaskType
from amane.db.repos import LedgerEntry

if TYPE_CHECKING:
    from pathlib import Path

    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _enable(client: AsyncClient) -> None:
    assert (await client.patch("config", json={"javlibrary_sync": {"enabled": True}})).status_code == 200


async def test_a(client: AsyncClient, stop_worker: None) -> None:
    await _enable(client)


async def test_b(client: AsyncClient, stop_worker: None) -> None:
    await _enable(client)
    assert (await client.post("javlibrary-sync/run")).status_code == 202


async def test_c(client: AsyncClient, stop_worker: None) -> None:
    await _enable(client)
    assert (await client.post("javlibrary-sync/run")).status_code == 202
    assert (await client.post("javlibrary-sync/run")).status_code == 409


async def test_d(client: AsyncClient, stop_worker: None) -> None:
    await _enable(client)
    assert (await client.post("javlibrary-sync/run")).status_code == 202
    assert (await client.get("javlibrary-sync/status")).json()["running"] is True


async def test_e(client: AsyncClient, stop_worker: None) -> None:
    import asyncio

    await _enable(client)
    assert (await client.post("javlibrary-sync/run")).status_code == 202
    assert (await client.get("javlibrary-sync/status")).json()["running"] is True
    for t in asyncio.all_tasks():
        print("TASK", t.get_coro(), flush=True)
