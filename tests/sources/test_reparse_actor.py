"""(fork) 演员资料页用存着的原文重新解析 (``sources/reparse_actor.py``). 名字、番号全是编的."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from amane.crawlers.actor.sites.sougouwiki import SougouWikiActorCrawler, page_url
from amane.crawlers.http import HttpClient, collect_details
from amane.db.models import Actor, TaskType
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.facet_rule_rerun import FacetRuleRerun
from amane.handlers.models import ActorScrapePayload
from amane.handlers.protocol import TaskResult
from amane.lineage import runtime as lineage_runtime
from amane.lineage.rule_changes import RULE_CHANGES, RuleChange
from amane.lineage.store import LineageStore
from amane.sources import runtime as sources_runtime
from amane.sources.reparse import ReplayWebClient, StoredPage
from amane.sources.reparse_actor import reparse_actor, reparse_payload
from amane.sources.store import SourcesStore

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository

NAME = "試験花子"
URL = page_url("https://seesaawiki.jp", NAME) or ""


def _page(entries: str) -> StoredPage:
    html = (
        f'<html><body><div class="user-area"><h3>{NAME}</h3>'
        f'<div class="wiki-section-body-1">{entries}</div></div></body></html>'
    )
    return StoredPage("GET", URL, URL, 200, "text/html; charset=EUC-JP", html.encode("euc_jis_2004"))


def _old(**extra: object) -> dict:
    return {
        "name": NAME,
        "source_url": URL,
        "film_numbers": ["TSTA-123"],
        "fetched_at": "2026-01-01T00:00:00+00:00",
    } | extra


ENTRY = "2021/02/19 TSTA-123<br />テスト作品の標題<br />出演者：試験花子／山川三奈<br />"


@pytest.mark.asyncio
async def test_stored_page_gives_the_new_field_and_keeps_the_fetch_time() -> None:
    outcome = await reparse_payload("sougouwiki", _old(), [_page(ENTRY)])
    assert outcome.status == "updated", outcome.reason
    assert outcome.payload is not None
    assert outcome.payload["film_costars"] == {"TSTA-123": ["山川三奈"]}
    assert outcome.payload["fetched_at"] == "2026-01-01T00:00:00+00:00"


@pytest.mark.asyncio
async def test_fewer_films_or_no_page_keeps_the_old_snapshot() -> None:
    fewer = await reparse_payload("sougouwiki", _old(film_numbers=["TSTA-123", "TSTA-999"]), [_page(ENTRY)])
    assert fewer.status == "held" and fewer.payload is None and "TSTA-999" in fewer.reason
    assert (await reparse_payload("sougouwiki", _old(), [])).status == "no_page"


async def _stored_actor(repo: Repository) -> int:
    async with repo._write_session() as session:
        actor = Actor(name=NAME, raw={"sougouwiki": _old()})
        session.add(actor)
        await session.commit()
        assert actor.id is not None
        return actor.id


@pytest.mark.asyncio
async def test_missing_pages_are_only_recorded_unless_the_rule_asks_to_refetch(
    repo: Repository, tmp_path: Path
) -> None:
    actor_id = await _stored_actor(repo)
    sources, lineage = SourcesStore(tmp_path / "sources.db"), LineageStore(tmp_path / "lineage.db")
    try:
        assert await reparse_actor(repo, sources, lineage, actor_id, ["sougouwiki"]) == []
        conn = await lineage.connection()
        async with conn.execute("SELECT reason FROM actor_reparse_checks WHERE superseded_by IS NULL") as cursor:
            assert [row[0] for row in await cursor.fetchall()] == ["没存原文, 等缓存到期"]
    finally:
        await sources.close()
        await lineage.close()


@pytest.mark.parametrize(("size", "complete", "asked"), [(200, False, True), (200, True, False), (199, False, False)])
@pytest.mark.asyncio
async def test_a_cut_short_list_that_the_stored_page_cannot_replace_is_refetched(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int, complete: bool, asked: bool
) -> None:
    """存页比快照早, 缺一部: 不丢作品, 旧快照留着; 只有被旧上限截断的才联网补抓."""
    old = _old(film_numbers=[f"TSTB-{i:03d}" for i in range(size)], films_complete=complete)
    async with repo._write_session() as session:
        actor = Actor(name=NAME, raw={"sougouwiki": old})
        session.add(actor)
        await session.commit()
        assert actor.id is not None
        actor_id = actor.id
    monkeypatch.setattr("amane.sources.reparse_actor._pages", AsyncMock(return_value=(None, [_page(ENTRY)])))
    sources, lineage = SourcesStore(tmp_path / "sources.db"), LineageStore(tmp_path / "lineage.db")
    try:
        found = await reparse_actor(repo, sources, lineage, actor_id, ["sougouwiki"], ["sougouwiki"])
    finally:
        await sources.close()
        await lineage.close()
    assert found == (["sougouwiki"] if asked else [])
    kept = await repo.get_actor(actor_id)
    assert kept is not None and (kept.raw or {})["sougouwiki"] == old


@pytest.mark.parametrize(("refetch", "queued"), [((), 0), (("sougouwiki",), 1)])
@pytest.mark.asyncio
async def test_offline_recompute_reparses_first_and_queues_only_when_asked(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refetch: tuple[str, ...], queued: int
) -> None:
    """接线: 离线演员刮削带 ``reparse_sites`` 时先重解析, 开了补抓才排一条联网刮削."""
    actor_id = await _stored_actor(repo)
    sources, lineage = SourcesStore(tmp_path / "sources.db"), LineageStore(tmp_path / "lineage.db")
    monkeypatch.setattr(sources_runtime, "get_store", lambda: sources)
    monkeypatch.setattr(lineage_runtime, "get_store", lambda: lineage)
    handler = ActorScrapeHandler(repo, MagicMock(), MagicMock(), MagicMock())
    monkeypatch.setattr(handler, "_scrape_settled", AsyncMock(return_value=TaskResult(success=True, result=None)))
    monkeypatch.setattr(handler, "_finished", AsyncMock())
    create = AsyncMock()
    monkeypatch.setattr(repo, "create_task", create)
    payload = ActorScrapePayload(
        actor_id=actor_id, offline=True, reparse_sites=["sougouwiki"], refetch_sites=list(refetch)
    )
    try:
        await handler.handle(payload)
    finally:
        await sources.close()
        await lineage.close()
    assert create.await_count == queued
    if queued:
        assert create.await_args is not None
        assert create.await_args.args[1]["refresh_sites"] == ["sougouwiki"]


@pytest.mark.asyncio
async def test_rule_rerun_passes_the_sites_to_each_actor() -> None:
    """接线: 规则重跑排演员任务时带上要重解析的站; 登记默认不带补抓."""
    repo = AsyncMock()
    repo.actors_with_truncated_films.return_value = {}
    rerun = FacetRuleRerun(repo, lambda: None)
    await rerun._queue_actors(["PR425-actor-costars"], [7])
    ((_, payload),) = repo.create_rerun_group.await_args.args[2]
    assert payload["reparse_sites"] == ["sougouwiki"] and "refetch_sites" not in payload
    asking = RuleChange(
        id="XQ-rule",
        title="t",
        effective_at=datetime(2026, 1, 1, tzinfo=UTC),
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        reparse=("avbase",),
        refetch=("avbase",),
        note="旧代码解析错了又没有原文, 约 10 次请求",
    )
    await FacetRuleRerun(repo, lambda: None, [asking])._queue_actors(["XQ-rule"], [7])
    ((_, payload),) = repo.create_rerun_group.await_args.args[2]
    assert payload["refetch_sites"] == ["avbase"]


def test_actor_rules_that_refetch_say_why() -> None:
    assert all(c.note for c in RULE_CHANGES if c.subject == "actor" and c.refetch)


@pytest.mark.asyncio
async def test_actor_page_is_captured_for_later_reparsing() -> None:
    """到期刷新走的就是这个抓取: 原文要跟着快照存下来."""
    web = ReplayWebClient([_page(ENTRY)])
    try:
        with collect_details() as collector:
            assert await SougouWikiActorCrawler(HttpClient(web=web, source="sougouwiki")).fetch(NAME) is not None
    finally:
        await web.close()
    assert [page.url for page in collector.pages] == [URL]


def test_avwiki_perfect_own_rows_shrinking_is_not_a_loss() -> None:
    """(fork) 改为只认写着页面主人的行后作品变少: 旧快照没解析过共演者的照常换上."""
    from amane.sources.reparse_actor import _lost, _own_rows_only

    old = {"name": "甲野花子", "film_numbers": ["XQ-001", "XQ-002"], "films_oldest": "2020-01-01"}
    new = {"name": "甲野花子", "film_numbers": ["XQ-001"], "films_oldest": None, "film_costars_read": True}
    assert _lost(old, new, _own_rows_only("avwiki_perfect", old, new)) == ""
    assert _lost(old, new, _own_rows_only("sougouwiki", old, new))


def test_avwiki_perfect_page_with_rows_but_none_of_hers_is_held() -> None:
    """(fork) 页面还有作品行、新作品表却空了: 多半是主人名字对不上, 不当「本来就该变少」."""
    from amane.sources.reparse_actor import _lost, _own_rows_only

    old = {"name": "甲野花子", "film_numbers": ["XQ-001"]}
    new = {"name": "甲野花子", "film_numbers": [], "film_costars_read": True}
    assert _lost(old, new, _own_rows_only("avwiki_perfect", old, new, page_has_rows=True))
    assert _lost(old, new, _own_rows_only("avwiki_perfect", old, new)) == ""


def test_fewer_costars_on_a_kept_film_is_a_loss_unless_only_labels_were_split() -> None:
    from amane.sources.reparse_actor import _lost

    old = {"film_numbers": ["XQ-001"], "film_costars": {"XQ-001": ["乙川桜\u3000妻：丙山梅", "丁田椿\u3000#4：全員"]}}
    split = {"film_numbers": ["XQ-001"], "film_costars": {"XQ-001": ["乙川桜", "丙山梅", "丁田椿"]}}
    assert _lost(old, split) == ""
    fewer = {"film_numbers": ["XQ-001"], "film_costars": {"XQ-001": ["乙川桜", "丁田椿"]}}
    assert "丙山梅" in _lost(old, fewer)


@pytest.mark.asyncio
async def test_old_costars_that_still_name_the_owner_with_a_label_are_not_a_loss() -> None:
    """(fork) 旧值是「主人　妻：乙」整串、「・」连写的: 重解析后没有主人、各人分开, 不算共演者变少."""
    old = _old(film_costars={"TSTA-123": [f"{NAME}\u3000妻：山川三奈", "海野二葉・青空一花"]})
    entry = "2021/02/19 TSTA-123<br />テスト作品の標題<br />出演者：試験花子／山川三奈／海野二葉／青空一花<br />"
    outcome = await reparse_payload("sougouwiki", old, [_page(entry)])
    assert outcome.status == "updated", outcome.reason
