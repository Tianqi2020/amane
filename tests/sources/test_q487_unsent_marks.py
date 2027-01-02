"""(fork) Q487 验收: 程序自己的出口冷却 (请求没发出) 落库后与站点真回的 429 分得开, 并记出口."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from amane.config import HotSettings
from amane.crawlers.actor import ActorMetadata
from amane.db.repository import Repository
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload
from amane.lineage import append_only as ao
from amane.net.errors import FailureReason, SourceError
from amane.net.recording import note_exit
from amane.sources import SourcesStore
from tests.sources.test_actor_scrape_sources import _actor, _crawlers, _PageActorCrawler, hot, sources

__all__ = ["hot", "sources"]


@pytest.mark.asyncio(loop_scope="function")
async def test_q487_unsent_cooldown_is_not_stored_as_a_site_429(
    repo: Repository, hot: HotSettings, sources: SourcesStore
) -> None:
    actor_id = await _actor(repo, "Cooling")
    error = SourceError(FailureReason.RATE_LIMITED, http_status=429, detail="exits_cooling")

    class _Sent(_PageActorCrawler):
        async def fetch(self, name: str) -> ActorMetadata | None:
            note_exit(f"https://{self.site}.test/{name}", "jp1")
            return await super().fetch(name)

    handler = ActorScrapeHandler(
        repo, _crawlers(minnano=_Sent("minnano", None, error)), AsyncMock(), hot, web_client=None
    )
    await handler.handle(ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    conn = await sources.connection()
    (attempt,) = await ao.history_rows(conn, "fetch_attempts")

    assert (attempt["http_status"], attempt["note"], attempt["exit"]) == (None, "unsent: exits_cooling", "jp1")
