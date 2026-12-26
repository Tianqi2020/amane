"""(fork) 待审页标签数字不跑落盘前推演."""

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from httpx import AsyncClient


@pytest.mark.asyncio(loop_scope="function")
async def test_blocked_count_does_not_run_preflight(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(*_: object) -> None:
        raise AssertionError("count must not run the preflight")

    monkeypatch.setattr("amane.api.routes.unresolved_reviews.organize_preflight", boom)
    resp = await client.get("reviews/unresolved/count")
    assert resp.status_code == 200 and resp.json() == {"blocked_films": 0}
