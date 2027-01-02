"""(fork) 限定范围的刮削: Q516 (只重做图片时新抓到的评分与链接)、Q625 (单站重抓保住别站的封面候选)."""

from typing import TYPE_CHECKING, Any

import pytest

from amane.crawlers.models import MediaMetadata
from amane.handlers.models import ScrapePart
from tests.handlers.test_scrape_parts import FULL, _env, _meta, _recorder, _Site  # noqa: F401

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore


class _Rated(_Site):
    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
        data = await super().fetch(query, options)
        assert data is not None
        return data.model_copy(update={"score": 9.0, "source_url": "http://example.test/rated", "external_id": "r1"})


@pytest.mark.asyncio(loop_scope="function")
async def test_q516_images_only_run_keeps_newly_fetched_score_and_link(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(repo, resource_store, monkeypatch, javdb=_Site("javdb title", thumb=None))
    await env.run()
    env.factory.sites["dmm"] = _Rated("dmm title", thumb="http://b/1.jpg")

    await env.run(parts={ScrapePart.images})

    meta = await _meta(repo)
    assert env.calls()["dmm"] == 1
    assert meta.scores == {"dmm": 9.0}
    assert meta.source_urls["dmm"] == "http://example.test/rated"
    assert meta.external_ids["dmm"] == "r1"
    assert meta.title == "译:javdb title"  # 文本字段仍在范围外


@pytest.mark.asyncio(loop_scope="function")
async def test_q625_single_site_rescrape_keeps_other_sites_cover_candidates(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env(
        repo,
        resource_store,
        monkeypatch,
        javdb=_Site("javdb title", thumb="http://a/1.jpg"),
        dmm=_Site("dmm title", thumb="http://b/1.jpg"),
    )
    await env.run()
    env.factory.sites["dmm"].thumb = None  # 这次点名的站没给图

    await env.run(only_sites=["dmm"], use_cache=FULL)

    assert "local:http://a/1.jpg" in (await _meta(repo)).thumb_urls
