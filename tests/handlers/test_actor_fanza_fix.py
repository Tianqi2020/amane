"""(fork, Q529) 库里女优编号换不换: 只有按它取到的 DMM 女优页是别人时才换, 换成她影片里以本人名字署名的唯一官方号."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from amane.aggregate.actor_identity import SiteStatus
from amane.crawlers.actor import ActorMetadata
from amane.enums import SiteName
from amane.handlers import rule_targets
from amane.handlers.actor_scrape import ActorScrapeHandler

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

_NAME = "展示甲"
_OLD = "页面旧名"
_STORED = "1008718"


def _page(name: str, **ids: str) -> ActorMetadata:
    return ActorMetadata(name=name, provider_ids=ids)


async def _setup(repo: Repository, signed: list[tuple[str, str]]) -> int:
    for index, (name, pid) in enumerate(signed):
        credits = [{"name": name, "source_person_id": pid}]
        await repo.upsert_metadata(f"ZZF-{index:03}", actors=[_NAME], raw={"r18dev:jp": {"actors": credits}})
    [actor] = await repo.get_actors_by_names([_NAME])
    assert actor.id is not None
    await repo.update_actor(actor.id, provider_ids={"fanza": _STORED})
    return actor.id


async def _fix(
    repo: Repository, actor_id: int, pages: dict[SiteName, ActorMetadata], accepted: list[str]
) -> str | None:
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    resolution = SimpleNamespace(status=dict.fromkeys(accepted, SiteStatus.ACCEPTED))
    handler = SimpleNamespace(_repo=repo)
    return await ActorScrapeHandler._foreign_fanza_fix(
        cast("Any", handler), actor, cast("Any", pages), cast("Any", resolution), []
    )


async def test_foreign_id_is_replaced_by_the_one_signed_with_a_verified_page_name(repo: Repository) -> None:
    actor_id = await _setup(repo, [(_OLD, "1061062"), (_OLD, "1061062")])
    pages = {SiteName.DMM: _page("别人", fanza=_STORED), SiteName.WIKIPEDIA: _page(_OLD)}
    assert await _fix(repo, actor_id, pages, ["wikipedia"]) == "1061062"
    assert await _fix(repo, actor_id, pages, []) is None  # 页面名没核对通过: 不知道换成哪个


async def test_her_own_id_under_an_old_name_is_never_replaced(repo: Repository) -> None:
    actor_id = await _setup(repo, [(_NAME, "1061062")])
    pages = {SiteName.DMM: _page(_OLD, fanza=_STORED), SiteName.WIKIPEDIA: _page(_OLD)}
    assert await _fix(repo, actor_id, pages, ["wikipedia"]) is None  # DMM 页上是她的旧名
    assert await _fix(repo, actor_id, {SiteName.WIKIPEDIA: _page(_OLD)}, ["wikipedia"]) is None  # 没有女优页


async def test_two_candidates_change_nothing(repo: Repository) -> None:
    actor_id = await _setup(repo, [(_NAME, "1"), (_OLD, "2")])
    pages = {SiteName.DMM: _page("别人", fanza=_STORED), SiteName.WIKIPEDIA: _page(_OLD)}
    assert await _fix(repo, actor_id, pages, ["wikipedia"]) is None


async def test_the_check_picks_only_actors_whose_stored_id_was_never_signed_to_them(repo: Repository) -> None:
    actor_id = await _setup(repo, [(_NAME, "1061062")])
    assert await rule_targets.actor_targets(["actor-q529-fanza-check"], repo, [actor_id]) == [actor_id]
    await repo.upsert_metadata(
        "ZZF-900", actors=[_NAME], raw={"r18dev:jp": {"actors": [{"name": _NAME, "source_person_id": _STORED}]}}
    )
    assert await rule_targets.actor_targets(["actor-q529-fanza-check"], repo, [actor_id]) == []
