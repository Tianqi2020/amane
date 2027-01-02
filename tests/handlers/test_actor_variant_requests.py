"""异体字变体不放大请求: 总数有上限, 落到同一请求的只试一次; 变体命中的艺名核对不据此改名."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from amane.crawlers.actor.sites.sougouwiki import SougouWikiActorCrawler, page_url
from amane.crawlers.http import HttpClient
from amane.db.actor_lookup import build_actor_lookup_names
from amane.db.models import Actor
from amane.enums import SiteName
from amane.handlers.actor_scrape import _fetch_site
from amane.utils.jp_variants import MAX_VARIANTS_PER_ACTOR

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


async def test_worst_case_lookup_names_is_real_names_plus_variant_cap(repo: Repository) -> None:
    async with repo._write_session() as session:
        actor = Actor(name="竹內眞琴")
        session.add(actor)
        await session.commit()
        await session.refresh(actor)
    aliases = ["澤田高嶋", "濱崎德國", "邊條內真", "國條島濱", "櫻廣關龍"]
    await repo.save_actor(actor, aliases=aliases)
    async with repo._session() as session:
        names = await build_actor_lookup_names(session, actor)
    assert len(names) <= 1 + len(aliases) + MAX_VARIANTS_PER_ACTOR


async def test_sougouwiki_requests_deduplicated_by_page_url() -> None:
    """髙 编不进站点编码, 换成「高」后与真名是同一个地址: 只请求一次."""
    client = AsyncMock(spec=HttpClient)
    client.get_html.return_value = '<div class="user-area"></div>'
    crawler = SougouWikiActorCrawler(client=client)
    assert crawler.request_key("髙橋ひとみ") == crawler.request_key("高橋ひとみ")
    assert crawler.request_key("髙橋ひとみ") == page_url(crawler.base_url, "髙橋ひとみ")

    meta, cached = await _fetch_site(SiteName.SOUGOUWIKI, crawler, ["高橋ひとみ", "髙橋ひとみ", "高橋ひとみ"], {})

    assert (meta, cached) == (None, False)
    assert client.get_html.await_count == 1


async def test_variant_page_title_does_not_rename_actor(repo: Repository) -> None:
    """变体命中的页面标题只差新旧字体: 艺名核对不把展示名改成变体写法."""
    from amane.config import HotSettings
    from amane.crawlers.actor import ActorMetadata
    from amane.handlers.actor_stage_name import StageNameUpdater

    await repo.upsert_metadata("ACT-1", actors=["竹內真琴"])
    [actor] = await repo.get_actors_by_names(["竹內真琴"])
    assert actor.id is not None
    meta = ActorMetadata(name="竹内真琴", aliases=["竹内真琴"], current_name="竹内真琴", film_numbers=["ACT-1"])

    outcome = await StageNameUpdater(repo, HotSettings()).apply(actor.id, meta)

    assert outcome.renamed == 0
    saved = await repo.get_actor(actor.id)
    assert saved is not None and saved.name == "竹內真琴"
