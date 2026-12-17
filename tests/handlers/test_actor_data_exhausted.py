"""「各站已查、来源没有资料」(Actor.data_exhausted_at): 站点身份核对通过但头像、生日、简介都空时记时间; 期内不重抓, 有资料后清掉."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from amane.crawlers.actor import ActorMetadata
from amane.db.models import Actor
from amane.enums import ActorGender, SiteName
from amane.handlers.models import ActorScrapePayload
from tests.handlers.test_actor_identity_recheck import _actor, _Crawler, _Factory, _hot, _run

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


def _bare_page() -> ActorMetadata:
    return ActorMetadata(
        name="甲乙", film_numbers=["EX-1"], films_complete=True
    )  # 只有名字和作品, 没有头像 / 生日 / 简介


async def test_bare_accepted_page_marks_the_actor_as_data_exhausted(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲乙", "EX-1", gender=ActorGender.FEMALE)
    factory = _Factory({"minnano": _Crawler(_bare_page())})
    await _run(repo, factory, _hot(SiteName.MINNANO), ActorScrapePayload(actor_id=actor_id))
    actor = await repo.get_actor(actor_id)
    assert actor is not None and actor.data_exhausted_at is not None


async def test_actor_with_a_birthday_is_not_marked_and_the_mark_is_cleared(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲乙", "EX-2", gender=ActorGender.FEMALE)
    factory = _Factory({"minnano": _Crawler(_bare_page().model_copy(update={"film_numbers": ["EX-2"]}))})
    hot = _hot(SiteName.MINNANO, max_age=0)
    await _run(repo, factory, hot, ActorScrapePayload(actor_id=actor_id))
    assert (await repo.get_actor(actor_id)).data_exhausted_at is not None  # type: ignore[union-attr]
    page = _bare_page().model_copy(update={"film_numbers": ["EX-2"], "birthday": "1990-01-01"})
    factory = _Factory({"minnano": _Crawler(page)})
    await _run(repo, factory, hot, ActorScrapePayload(actor_id=actor_id, use_cache=set()))
    assert (await repo.get_actor(actor_id)).data_exhausted_at is None  # type: ignore[union-attr]


async def test_exhausted_within_the_window_is_not_refetched_and_after_it_is(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲乙", "EX-3", gender=ActorGender.FEMALE)
    crawler = _Crawler(_bare_page().model_copy(update={"film_numbers": ["EX-3"]}))
    factory = _Factory({"minnano": crawler})
    hot = _hot(SiteName.MINNANO)
    await _run(repo, factory, hot, ActorScrapePayload(actor_id=actor_id))
    first = crawler.calls
    # 快照没有取得时间时按过期算, 但「已查、没有资料」期内不重抓
    await _run(repo, factory, hot, ActorScrapePayload(actor_id=actor_id))
    assert crawler.calls == first
    async with repo._write_session() as session:  # 满 30 天: 照常重查
        row = await session.get(Actor, actor_id)
        assert row is not None
        row.data_exhausted_at = datetime.now(UTC) - timedelta(days=31)
        session.add(row)
        await session.commit()
    await _run(repo, factory, hot, ActorScrapePayload(actor_id=actor_id))
    assert crawler.calls > first


async def test_offline_recompute_applies_the_same_rule_without_requests(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲乙", "EX-4", gender=ActorGender.FEMALE)
    crawler = _Crawler(_bare_page().model_copy(update={"film_numbers": ["EX-4"]}))
    factory = _Factory({"minnano": crawler})
    hot = _hot(SiteName.MINNANO)
    await _run(repo, factory, hot, ActorScrapePayload(actor_id=actor_id))
    await repo.set_actor_data_exhausted(actor_id, False)  # 存量: 还没有这个状态
    before = crawler.calls
    await _run(repo, factory, hot, ActorScrapePayload(actor_id=actor_id, offline=True))
    assert crawler.calls == before
    # (B14) 离线重算没联网查过, 不能新写「已查、没有资料」; 只有联网刮过的才记
    assert (await repo.get_actor(actor_id)).data_exhausted_at is None  # type: ignore[union-attr]


async def test_offline_recompute_keeps_existing_mark_and_clears_it_once_data_exists(repo: Repository) -> None:
    """B14: 联网查过记下的标记, 离线重算原样保留 (不刷新时间); 快照有了资料时离线重算会清掉它."""
    actor_id = await _actor(repo, "甲乙", "EX-9", gender=ActorGender.FEMALE)
    crawler = _Crawler(_bare_page().model_copy(update={"film_numbers": ["EX-9"]}))
    factory = _Factory({"minnano": crawler})
    hot = _hot(SiteName.MINNANO)
    await _run(repo, factory, hot, ActorScrapePayload(actor_id=actor_id))  # 联网查过: 记下
    marked = (await repo.get_actor(actor_id)).data_exhausted_at  # type: ignore[union-attr]
    assert marked is not None
    await _run(repo, factory, hot, ActorScrapePayload(actor_id=actor_id, offline=True))
    assert (await repo.get_actor(actor_id)).data_exhausted_at == marked  # type: ignore[union-attr]
    # 快照里有了生日: 离线重算清掉标记
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.raw = {"minnano": {**dict(actor.raw["minnano"]), "birthday": "2000-01-01"}}
    await repo.save_actor(actor)
    await _run(repo, factory, hot, ActorScrapePayload(actor_id=actor_id, offline=True))
    assert (await repo.get_actor(actor_id)).data_exhausted_at is None  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("payload_kwargs", "expect_requeue"),
    [
        ({}, True),  # 用户手动发起的演员刮削保持原样
        ({"offline": True}, False),  # 离线重算
        ({"no_organize": True}, False),  # actor_retry / 补抓
        ({"only_sites": ["minnano"], "no_organize": True}, False),
    ],
)
async def test_automatic_actor_tasks_do_not_requeue_organize(
    repo: Repository,
    monkeypatch: pytest.MonkeyPatch,
    payload_kwargs: dict[str, object],
    expect_requeue: bool,
) -> None:
    """B7: 自动排出的演员刮削 (离线重算 / 站点重试 / 补抓) 结束时不补排整理; 手动的照旧补排."""
    calls: list[int] = []

    async def spy(_repo: object, _config: object, actor_id: int) -> None:
        calls.append(actor_id)

    monkeypatch.setattr("amane.handlers.actor_scrape.requeue_organize_for_actor", spy)
    actor_id = await _actor(repo, "甲乙", "EX-7", gender=ActorGender.FEMALE)
    crawler = _Crawler(_bare_page().model_copy(update={"film_numbers": ["EX-7"]}))
    factory = _Factory({"minnano": crawler})
    hot = _hot(SiteName.MINNANO)
    if payload_kwargs.get("offline"):
        await _run(repo, factory, hot, ActorScrapePayload(actor_id=actor_id))  # 先有快照可供离线重算
        calls.clear()
    await _run(repo, factory, hot, ActorScrapePayload(actor_id=actor_id, **payload_kwargs))  # type: ignore[arg-type]
    assert calls == ([actor_id] if expect_requeue else [])


async def test_placeholder_named_actor_is_skipped_without_requests(repo: Repository) -> None:
    """Q236: 占位名演员 (``-``) 即使被手动 / 旧任务排上, 处理器也直接跳过、不发请求."""
    from amane.db.models import Actor

    async with repo._write_session() as session:
        session.add(Actor(name="-", gender=ActorGender.FEMALE))
        await session.commit()
    [actor] = await repo.get_actors_by_names(["-"])
    assert actor.id is not None
    crawler = _Crawler(_bare_page())
    from unittest.mock import AsyncMock

    from amane.handlers.actor_scrape import ActorScrapeHandler

    handler = ActorScrapeHandler(
        repo, _Factory({"minnano": crawler}), AsyncMock(), _hot(SiteName.MINNANO), web_client=None
    )
    result = await handler.handle(ActorScrapePayload(actor_id=actor.id))
    assert crawler.calls == 0
    assert result.success and result.result is not None and result.result.skipped
