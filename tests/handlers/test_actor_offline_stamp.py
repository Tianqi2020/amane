"""(审计 P3) 离线重算不给没处理的演员盖「已按规则处理」的章 (``Actor.last_scraped_at``): 没有站点快照的跳过、只有艺名核对快照的、出错的都不盖."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.crawlers.actor import ActorMetadata
from amane.enums import ActorGender, SiteName
from amane.handlers.models import ActorScrapePayload
from tests.handlers.test_actor_identity_recheck import _actor, _Crawler, _Factory, _hot, _run

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_offline_skip_without_snapshot_does_not_stamp(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲乙", "ST-1", gender=ActorGender.FEMALE)
    factory = _Factory({"minnano": _Crawler(ActorMetadata(name="甲乙", film_numbers=["ST-1"]))})
    await _run(repo, factory, _hot(SiteName.MINNANO), ActorScrapePayload(actor_id=actor_id, offline=True))
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.last_scraped_at is None


async def test_offline_with_snapshot_stamps_and_online_still_stamps(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲乙", "ST-2", gender=ActorGender.FEMALE)
    factory = _Factory({"minnano": _Crawler(ActorMetadata(name="甲乙", film_numbers=["ST-2"], films_complete=True))})
    hot = _hot(SiteName.MINNANO)
    await _run(repo, factory, hot, ActorScrapePayload(actor_id=actor_id))  # 联网刮过: 盖章 (在线补刮的节流靠它)
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.last_scraped_at is not None
    first = actor.last_scraped_at
    await _run(repo, factory, hot, ActorScrapePayload(actor_id=actor_id, offline=True))
    again = await repo.get_actor(actor_id)
    assert (
        again is not None and again.last_scraped_at is not None and again.last_scraped_at >= first
    )  # 真处理了: 记处理时刻


async def test_offline_skip_leaves_an_existing_stamp_alone(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲乙", "ST-3", gender=ActorGender.FEMALE)
    await repo.mark_actor_scraped(actor_id)
    stamped = (await repo.get_actor(actor_id)).last_scraped_at  # type: ignore[union-attr]
    factory = _Factory({"minnano": _Crawler(ActorMetadata(name="甲乙"))})
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.raw = {}  # 快照清空: 离线重算会跳过
    await repo.save_actor(actor)
    await _run(repo, factory, _hot(SiteName.MINNANO), ActorScrapePayload(actor_id=actor_id, offline=True))
    assert (await repo.get_actor(actor_id)).last_scraped_at == stamped  # type: ignore[union-attr]


async def test_provider_id_already_adopted_by_another_actor_is_not_written(repo: Repository) -> None:
    """(审计 P4) 外部编号全库唯一: 别人写着的编号先比作品证据, 再决定归谁 (占着的一方没有证据, 归有证据的)."""
    first = await _actor(repo, "甲乙", "ST-7", gender=ActorGender.FEMALE)
    other = await _actor(repo, "丙丁", "ST-8", gender=ActorGender.FEMALE)
    holder = await repo.get_actor(other)
    assert holder is not None
    holder.provider_ids = {"imdb": "nm1234567"}
    await repo.save_actor(holder)
    assert await repo.taken_provider_ids(first, {"imdb": "nm1234567", "tmdb": "9"}) == {"imdb": [other]}
    page = ActorMetadata(
        name="甲乙", film_numbers=["ST-7"], films_complete=True, provider_ids={"imdb": "nm1234567", "tmdb": "9"}
    )
    await _run(repo, _Factory({"minnano": _Crawler(page)}), _hot(SiteName.MINNANO), ActorScrapePayload(actor_id=first))
    saved = await repo.get_actor(first)
    assert saved is not None and saved.provider_ids.get("imdb") == "nm1234567" and saved.provider_ids.get("tmdb") == "9"
    holder = await repo.get_actor(other)
    assert holder is not None and "imdb" not in holder.provider_ids
