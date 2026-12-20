"""``GET /api/sites/pauses``: 匿名登录墙暂停状态 (只读)."""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from amane.net.anon_wall import anon_walls


@pytest.mark.asyncio
async def test_pauses_endpoint_lists_paused_site(client: AsyncClient) -> None:
    anon_walls().reset()
    anon_walls().configure(1, 10)
    try:
        assert (await client.get("sites/pauses")).json() == []
        anon_walls().note_wall("javdb")
        (row,) = (await client.get("sites/pauses")).json()
        assert row["site"] == "javdb" and row["paused"] is True and row["reason"] == "anonymous_login_wall"
        assert row["until"] > row["since"]
    finally:
        anon_walls().reset()
        anon_walls().configure(3, 30)
