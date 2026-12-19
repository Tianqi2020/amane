"""(fork) 演员来源站采信、整批还原不可信来源回撤的接口."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from amane.crawlers.actor import ActorMetadata
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload
from tests.handlers.test_actor_scrape import _FakeActorCrawler, _FakeFactory
from tests.handlers.test_actor_withdraw import _WRONG, _hot, _seed

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


async def _withdrawn(repo: Repository) -> tuple[int, str]:
    actor_id = await _seed(repo)
    factory = _FakeFactory(
        {
            "minnano": _FakeActorCrawler({"アンナ": _WRONG}),
            "wikipedia": _FakeActorCrawler({"アンナ": _WRONG}),  # 两个没锚定的页面互相报同一个人不算佐证
            "gfriends": _FakeActorCrawler({"アンナ": ActorMetadata(name="アンナ")}),
        }
    )
    handler = ActorScrapeHandler(repo, factory, AsyncMock(), _hot(withdraw=True), web_client=None)
    out = await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    assert out.result is not None and out.result.withdraw_batch_id is not None
    return actor_id, out.result.withdraw_batch_id


@pytest.mark.asyncio(loop_scope="function")
async def test_revert_batch_endpoint_restores_withdrawn_data(client: AsyncClient, repo: Repository) -> None:
    actor_id, batch = await _withdrawn(repo)
    assert await repo.get_actor_aliases(actor_id) == ["手動"]
    resp = await client.post(f"actors/withdraw-batches/{batch}/revert")
    assert resp.status_code == 200
    assert resp.json() == {"reverted": 3, "skipped": []}
    assert "桃谷りり" in await repo.get_actor_aliases(actor_id)
    again = await client.post(f"actors/withdraw-batches/{batch}/revert")
    assert again.json()["reverted"] == 0  # 重复还原不再有可还原的项


@pytest.mark.asyncio(loop_scope="function")
async def test_trust_site_restores_and_is_listed_and_removable(client: AsyncClient, repo: Repository) -> None:
    actor_id, _batch = await _withdrawn(repo)
    assert (await client.get(f"actors/{actor_id}/trusted-sites")).json() == {"sites": []}
    resp = await client.post(f"actors/{actor_id}/trusted-sites", json={"site": "minnano", "note": "核对过"})
    assert resp.status_code == 200
    assert resp.json() == {"trusted": True, "newly_trusted": True, "reverted": 3, "skipped": []}
    assert "桃谷りり" in await repo.get_actor_aliases(actor_id)
    again = await client.post(f"actors/{actor_id}/trusted-sites", json={"site": "minnano"})
    assert again.json()["newly_trusted"] is False
    assert (await client.get(f"actors/{actor_id}/trusted-sites")).json() == {"sites": ["minnano"]}
    assert (await client.delete(f"actors/{actor_id}/trusted-sites/minnano")).json() == {"sites": []}
    assert (await client.delete(f"actors/{actor_id}/trusted-sites/minnano")).status_code == 404


@pytest.mark.asyncio(loop_scope="function")
async def test_trust_unknown_actor_is_404(client: AsyncClient) -> None:
    assert (await client.post("actors/999999/trusted-sites", json={"site": "minnano"})).status_code == 404
    assert (await client.get("actors/999999/trusted-sites")).status_code == 404
