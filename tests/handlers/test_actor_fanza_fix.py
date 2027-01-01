"""(fork, Q529) 库里女优编号存疑: 按它取 DMM 女优页核对; 页上不是她或取不到时记待审, 不自动换号 (复审必修 1)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from amane.aggregate.actor_identity import SiteStatus
from amane.crawlers.actor import ActorMetadata
from amane.db.models import Actor
from amane.db.repos.actor_field_reviews import FANZA_REVIEW_FIELD
from amane.enums import SiteName
from amane.handlers import rule_targets
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.facet_rule_rerun import FacetRuleRerun
from amane.handlers.models import ActorScrapePayload
from amane.handlers.protocol import TaskResult
from amane.lineage import runtime as lineage_runtime
from amane.lineage.rule_changes import RULE_CHANGES
from amane.lineage.store import LineageStore
from amane.sources import runtime as sources_runtime
from amane.sources.store import SourcesStore

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

_NAME = "展示甲"
_OLD = "页面旧名"
_STORED = "1008718"
_RULE = "actor-q529-fanza-check"


def _page(name: str, aliases: tuple[str, ...] = (), **ids: str) -> ActorMetadata:
    return ActorMetadata(name=name, aliases=list(aliases), provider_ids=ids)


async def _setup(repo: Repository, signed: list[tuple[str, str]], name: str = _NAME) -> int:
    for index, (credit, pid) in enumerate(signed):
        credits = [{"name": credit, "source_person_id": pid}]
        await repo.upsert_metadata(f"ZZF-{name}-{index:03}", actors=[name], raw={"r18dev:jp": {"actors": credits}})
    if not signed:
        await repo.upsert_metadata(f"ZZF-{name}-999", actors=[name])
    [actor] = await repo.get_actors_by_names([name])
    assert actor.id is not None
    await repo.update_actor(actor.id, provider_ids={"fanza": _STORED})
    return actor.id


async def _doubt(
    repo: Repository,
    actor_id: int,
    pages: dict[SiteName, ActorMetadata],
    accepted: list[str],
    aliases: tuple[str, ...] = (),
    *,
    offline: bool = False,
) -> Any:
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    resolution = SimpleNamespace(status=dict.fromkeys(accepted, SiteStatus.ACCEPTED))
    handler = SimpleNamespace(_repo=repo)
    return await ActorScrapeHandler._fanza_doubt(
        cast("Any", handler), actor, cast("Any", pages), cast("Any", resolution), list(aliases), offline=offline
    )


async def test_a_page_of_someone_else_is_left_for_review_and_the_id_is_not_changed(repo: Repository) -> None:
    actor_id = await _setup(repo, [(_OLD, "1061062"), (_OLD, "1061062")])
    pages = {SiteName.DMM: _page("别人", fanza=_STORED), SiteName.WIKIPEDIA: _page(_OLD, fanza=_STORED)}
    draft = await _doubt(repo, actor_id, pages, ["wikipedia"])
    assert draft is not None and draft.field == FANZA_REVIEW_FIELD and draft.resolution is None
    assert draft.kept_value == _STORED
    assert draft.candidates == {_STORED: ["wikipedia"], "1061062": ["r18dev"]}
    assert "别人" in draft.reason and "不自动换号" in draft.reason
    actor = await repo.get_actor(actor_id)
    assert actor is not None and (actor.provider_ids or {})["fanza"] == _STORED


async def test_no_page_yet_is_left_for_review_too(repo: Repository) -> None:
    """抓不到页: 核对不了, 同样记待审, 不换号."""
    actor_id = await _setup(repo, [(_NAME, "1061062")])
    draft = await _doubt(repo, actor_id, {SiteName.WIKIPEDIA: _page(_OLD)}, ["wikipedia"])
    assert draft is not None and "还没取到" in draft.reason
    other = {SiteName.DMM: _page("别人", fanza="2")}  # 按别的号取的页不算核对过库里这个号
    draft = await _doubt(repo, actor_id, other, [])
    assert draft is not None and "还没取到" in draft.reason
    # 离线重算还没取过这一页: 先不记 (另排了联网取一次), 联网取过仍没有才记
    assert await _doubt(repo, actor_id, {SiteName.WIKIPEDIA: _page(_OLD)}, ["wikipedia"], offline=True) is None


@pytest.mark.parametrize(
    ("page", "accepted", "aliases"),
    [
        (_page(_OLD, fanza=_STORED), ["wikipedia"], ()),  # 页上是身份核对通过的页面名字 (旧名)
        (_page("新名", (_OLD,), fanza=_STORED), [], (_OLD,)),  # 旧名记在她的别名里
        (_page("别人", fanza=_STORED), ["wikipedia", "dmm"], ()),  # 身份核对认了这一页
        (_page("Someone", ("べつのひと",), fanza=_STORED), ["wikipedia"], ()),  # 页上的读音是核对通过的页面别名
    ],
    ids=["verified_name", "alias", "identity_accepted", "verified_alias"],
)
async def test_her_own_page_raises_nothing(
    repo: Repository, page: ActorMetadata, accepted: list[str], aliases: tuple[str, ...]
) -> None:
    actor_id = await _setup(repo, [(_NAME, "1061062")])
    wiki = _page(_OLD, ("べつのひと",))
    assert await _doubt(repo, actor_id, {SiteName.DMM: page, SiteName.WIKIPEDIA: wiki}, accepted, aliases) is None


async def test_an_id_signed_for_her_or_with_nothing_to_compare_is_never_doubted(repo: Repository) -> None:
    actor_id = await _setup(repo, [(_NAME, "1061062"), (_NAME, _STORED)])
    assert await _doubt(repo, actor_id, {SiteName.DMM: _page("别人", fanza=_STORED)}, []) is None
    lone = await _setup(repo, [], name="展示乙")  # 没有官方署名可对照
    assert await _doubt(repo, lone, {SiteName.DMM: _page("别人", fanza=_STORED)}, []) is None


async def test_the_check_picks_only_actors_whose_stored_id_was_never_signed_to_them(repo: Repository) -> None:
    actor_id = await _setup(repo, [(_NAME, "1061062")])
    assert await rule_targets.actor_targets([_RULE], repo, [actor_id]) == [actor_id]
    await repo.upsert_metadata(
        "ZZF-900", actors=[_NAME], raw={"r18dev:jp": {"actors": [{"name": _NAME, "source_person_id": _STORED}]}}
    )
    assert await rule_targets.actor_targets([_RULE], repo, [actor_id]) == []


async def test_the_registration_asks_the_recompute_to_fetch_the_missing_page() -> None:
    """复审必修 1: 登记只带 refetch (自己不重新解析 dmm): 挑中的人排重算时要带上「没有快照就联网取一次」."""
    repo = AsyncMock()
    repo.actors_with_truncated_films.return_value = {}
    rerun = FacetRuleRerun(repo, lambda: None)
    rerun._targets[_RULE] = {7}
    await rerun._queue_actors([_RULE], [7, 8])
    payloads = {payload["actor_id"]: payload for _, payload in repo.create_rerun_group.await_args.args[2]}
    assert payloads[7]["fetch_absent_sites"] == ["dmm"] and payloads[7]["refetch_sites"] == ["dmm"]
    assert "fetch_absent_sites" not in payloads[8]  # 没挑中
    # 和要重新解析 dmm 的登记 (q529-profile-fields) 排在同一组里也一样
    rerun._targets["actor-q529-profile-fields"] = {7}
    await rerun._queue_actors([_RULE, "actor-q529-profile-fields"], [7])
    ((_, payload),) = repo.create_rerun_group.await_args.args[2]
    assert payload["fetch_absent_sites"] == ["dmm"] and "dmm" in payload["reparse_sites"]


async def test_only_this_registration_fetches_sites_it_does_not_reparse() -> None:
    """别的带 refetch 的演员登记, refetch 的站都在它自己的 reparse 里 (没存原文才补抓), 不受「没有快照就取」影响."""
    extra = {c.id for c in RULE_CHANGES if c.subject == "actor" and set(c.refetch) - set(c.reparse)}
    assert extra == {_RULE}


@pytest.mark.parametrize(("snapshot", "queued"), [(None, 1), ({"name": _NAME, "fetched_at": "2026-01-01"}, 0)])
async def test_offline_recompute_queues_one_networked_fetch_when_she_has_no_snapshot(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, snapshot: dict | None, queued: int
) -> None:
    async with repo._write_session() as session:
        actor = Actor(name=_NAME, raw={"dmm": snapshot} if snapshot else {})
        session.add(actor)
        await session.commit()
        assert actor.id is not None
        actor_id = actor.id
    sources, lineage = SourcesStore(tmp_path / "sources.db"), LineageStore(tmp_path / "lineage.db")
    monkeypatch.setattr(sources_runtime, "get_store", lambda: sources)
    monkeypatch.setattr(lineage_runtime, "get_store", lambda: lineage)
    handler = ActorScrapeHandler(repo, MagicMock(), MagicMock(), MagicMock())
    monkeypatch.setattr(handler, "_scrape_settled", AsyncMock(return_value=TaskResult(success=True, result=None)))
    monkeypatch.setattr(handler, "_finished", AsyncMock())
    create = AsyncMock()
    monkeypatch.setattr(repo, "create_task", create)
    payload = ActorScrapePayload(actor_id=actor_id, offline=True, refetch_sites=["dmm"], fetch_absent_sites=["dmm"])
    try:
        await handler.handle(payload)
        await handler.handle(payload)  # 同一代码版本只排一次
    finally:
        await sources.close()
        await lineage.close()
    assert create.await_count == queued
    if queued:
        assert create.await_args is not None
        queued_payload = create.await_args.args[1]
        assert queued_payload["only_sites"] == ["dmm"] and queued_payload["refresh_sites"] == ["dmm"]
        assert not queued_payload.get("offline")  # 联网
