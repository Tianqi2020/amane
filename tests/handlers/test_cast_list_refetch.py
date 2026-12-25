"""(fork) 素人百科「补取一次」的接线: 从排任务到真的发请求 (以前答过「没有」、还在有效期内的片也要问). 名字全是编的."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from amane.aggregate.models import FetchAttempt
from amane.crawlers.http import CapturedPage
from amane.db.models import TaskStatus, TaskType
from amane.db.repos.rule_reruns import RuleRecompute
from amane.handlers import ScrapePayload
from amane.handlers.facet_rule_rerun import REFETCH_SOURCE, FacetRuleRerun
from amane.handlers.rule_rerun import pending_movie_rules
from amane.lineage.rule_changes import RULE_CHANGES
from amane.parsing import ContentType
from amane.sources.answered import invalid_before
from amane.sources.pages import RawPageStore
from amane.sources.store import SourcesStore

from .test_scrape_parts import _env, _new_task, _recorder, _Site

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore

__all__ = ["_recorder"]


@pytest.mark.asyncio(loop_scope="function")
async def test_queued_refetch_really_asks_the_site_that_once_said_no(
    repo: Repository, resource_store: ResourceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    wiki = _Site("wiki title")
    env = _env(repo, resource_store, monkeypatch, javdb=_Site("javdb title"))
    await env.run()
    env.factory.sites["sougouwiki_film"] = wiki  # 第一次刮削时没问到它, 库里没有它的快照
    meta = await repo.get_metadata_by_number("MIDV-123")
    assert meta is not None and meta.id is not None
    entry = {"name": "山川三奈", "status": "pending", "reason": "mirror_unchecked"}
    await repo.replace_costar_records(meta.id, [entry | {"sources": [], "groups": [], "written": {}}])

    async def remembered(payload: ScrapePayload, release: str | None) -> frozenset[str]:
        return frozenset({"sougouwiki_film"})

    monkeypatch.setattr("amane.handlers.scrape.remembered_misses", remembered)
    create = AsyncMock(return_value=1)
    monkeypatch.setattr(repo, "create_rerun_group", create)
    monkeypatch.setattr(repo, "rerun_groups", AsyncMock(return_value=[]))
    await FacetRuleRerun(repo, lambda: None)._queue_refetch({"a3-cast2"})
    assert create.await_args is not None
    ((task_type, data),) = create.await_args.args[2]
    assert task_type is TaskType.SCRAPE
    env.reset()
    _new_task()

    await env.handler.handle(ScrapePayload.model_validate(data))

    assert wiki.calls == 1


def test_old_answers_of_the_site_no_longer_count() -> None:
    change = next(c for c in RULE_CHANGES if c.id == "a3-cast2")
    assert invalid_before("sougouwiki_film") >= change.effective_at


@pytest.mark.asyncio(loop_scope="function")
async def test_refetch_is_queued_before_the_rule_is_marked_done(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """排补取时中断: 登记不算做完, 下次接着排."""
    recompute = RuleRecompute(1, TaskStatus.DONE, frozenset({"a3-cast2"}), "run", None)
    monkeypatch.setattr(repo, "rule_recomputes", AsyncMock(return_value=[recompute]))
    hook = FacetRuleRerun(repo, lambda: None)
    mark = AsyncMock()
    monkeypatch.setattr(hook, "_mark", mark)
    monkeypatch.setattr(hook, "_queue_refetch", AsyncMock(side_effect=RuntimeError("中断")))

    with pytest.raises(RuntimeError):
        store: Any = SimpleNamespace(path="unused")
        await hook._advance_movies(store, {c.id for c in RULE_CHANGES if c.id != "a3-cast2"})

    mark.assert_not_awaited()


@pytest.mark.asyncio(loop_scope="function")
async def test_refetch_is_not_queued_twice(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    """排完补取、记完成之前中断: 再走到时不重复排 (前一组做没做完都一样)."""
    films = [("MIDV-123", ContentType.CENSORED, "")]
    monkeypatch.setattr(repo, "films_waiting_for_cast_list", AsyncMock(return_value=films))
    hook = FacetRuleRerun(repo, lambda: None)

    await hook._queue_refetch({"a3-cast2"})
    for task in await repo.rerun_tasks(REFETCH_SOURCE):
        assert task.status is TaskStatus.QUEUED
    monkeypatch.setattr(repo, "rerun_active", AsyncMock(return_value=False))
    await hook._queue_refetch({"a3-cast2"})

    assert len(await repo.rerun_tasks(REFETCH_SOURCE)) == 1
    assert len(await repo.rerun_groups(REFETCH_SOURCE, ["a3-cast2"])) == 1


def test_cast_rules_wait_for_the_actor_page_reparse() -> None:
    """出演名单的重算与补取读演员页重解析出的结果: 排在它之后."""
    assert "a3-cast2" not in pending_movie_rules(set())
    assert "a3-cast2" in pending_movie_rules({"a3-actor-costars"})


@pytest.mark.asyncio(loop_scope="function")
async def test_archive_refetch_asks_films_whose_archived_page_was_not_this_film(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """存档站: 取到过原始页却记成没有的片重问一次; 没取到页的、已有快照的不问."""
    sources = SourcesStore(tmp_path / "sources.db", RawPageStore(tmp_path / "raw-pages.db"))
    try:
        for number, url in (
            ("MIDV-001", "https://web.archive.org/web/20210101000000id_/https://example.test/works/detail/midv001"),
            ("MIDV-002", "https://web.archive.org/cdx/search/cdx?url=midv002"),
        ):
            await repo.upsert_metadata(number=number, title="t")
            page = CapturedPage("GET", url, url, 200, "text/html", datetime(2026, 1, 1, tzinfo=UTC), False, False, b"x")
            attempt = FetchAttempt("wayback_official", "miss", page.fetched_at, reason="not_found", pages=[page])
            await sources.record_observations(
                subject_kind="movie", subject_key=number, observations=[], attempts=[attempt]
            )
        hook = FacetRuleRerun(repo, lambda: None, get_sources=lambda: sources)

        films = await hook._films_to_refetch("wayback_official")

        assert films == [("MIDV-001", ContentType.CENSORED, "")]
    finally:
        await sources.close()


def test_archive_rule_refetches_both_archive_sites() -> None:
    change = next(c for c in RULE_CHANGES if c.id == "wayback-snapshots")
    assert set(change.refetch) == {"wayback_official", "wayback_dmm"}


async def _waiting_films(repo: Repository, sources: SourcesStore) -> None:
    """MIDV-001 既等素人百科的名单又缺 DMM 存档页, MIDV-002 缺官网存档页."""
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    for number, site in (("MIDV-001", "wayback_dmm"), ("MIDV-002", "wayback_official")):
        await repo.upsert_metadata(number=number, title="t")
        url = f"https://web.archive.org/web/20210101000000id_/https://example.test/{number}"
        page = CapturedPage("GET", url, url, 200, "text/html", stamp, False, False, b"x")
        attempt = FetchAttempt(site, "miss", stamp, reason="not_found", pages=[page])
        await sources.record_observations(subject_kind="movie", subject_key=number, observations=[], attempts=[attempt])
    meta = await repo.get_metadata_by_number("MIDV-001")
    assert meta is not None and meta.id is not None
    entry = {"name": "山川三奈", "status": "pending", "reason": "mirror_unchecked"}
    await repo.replace_costar_records(meta.id, [entry | {"sources": [], "groups": [], "written": {}}])


async def _queued_sites(repo: Repository) -> dict[str, set[str]]:
    return {t.payload["number"]: set(t.payload["only_sites"]) for t in await repo.rerun_tasks(REFETCH_SOURCE)}


_BOTH = {"a3-cast2", "wayback-snapshots"}
_EXPECTED = {"MIDV-001": {"sougouwiki_film", "wayback_dmm"}, "MIDV-002": {"wayback_official"}}


@pytest.mark.asyncio(loop_scope="function")
async def test_two_rules_and_their_sites_are_queued_together_once(repo: Repository, tmp_path: Path) -> None:
    """两条登记、几个站一次建成一组; 记完成之前中断重启, 不重排也不漏站."""
    sources = SourcesStore(tmp_path / "sources.db", RawPageStore(tmp_path / "raw-pages.db"))
    try:
        await _waiting_films(repo, sources)
        recompute = RuleRecompute(1, TaskStatus.DONE, frozenset(_BOTH), "run", None)
        done = {c.id for c in RULE_CHANGES} - _BOTH
        store: Any = SimpleNamespace(path="unused")
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(repo, "rule_recomputes", AsyncMock(return_value=[recompute]))
            first = FacetRuleRerun(repo, lambda: None, get_sources=lambda: sources)
            patch.setattr(first, "_mark", AsyncMock(side_effect=RuntimeError("中断")))
            with pytest.raises(RuntimeError):
                await first._advance_movies(store, set(done))
            assert await _queued_sites(repo) == _EXPECTED

            again = FacetRuleRerun(repo, lambda: None, get_sources=lambda: sources)
            mark = AsyncMock()
            patch.setattr(again, "_mark", mark)
            assert await again._advance_movies(store, set(done)) == _BOTH
        assert await _queued_sites(repo) == _EXPECTED
        assert len(await repo.rerun_tasks(REFETCH_SOURCE)) == 2
    finally:
        await sources.close()


@pytest.mark.asyncio(loop_scope="function")
async def test_rule_is_not_done_while_its_refetch_cannot_be_queued(repo: Repository, tmp_path: Path) -> None:
    """上一组补取还没做完: 这次排不上, 登记不算做完; 做完后再走到就排上."""
    sources = SourcesStore(tmp_path / "sources.db", RawPageStore(tmp_path / "raw-pages.db"))
    try:
        await _waiting_films(repo, sources)
        hook = FacetRuleRerun(repo, lambda: None, get_sources=lambda: sources)
        assert await hook._queue_refetch({"a3-cast2"})
        recompute = RuleRecompute(1, TaskStatus.DONE, frozenset({"wayback-snapshots"}), "run", None)
        done = {c.id for c in RULE_CHANGES} - {"wayback-snapshots"}
        store: Any = SimpleNamespace(path="unused")
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(repo, "rule_recomputes", AsyncMock(return_value=[recompute]))
            mark = AsyncMock()
            patch.setattr(hook, "_mark", mark)
            assert await hook._advance_movies(store, set(done)) == set()
            mark.assert_not_awaited()

            patch.setattr(repo, "create_rerun_group", AsyncMock(return_value=2))  # 上一组做完了
            assert await hook._advance_movies(store, set(done)) == {"wayback-snapshots"}
    finally:
        await sources.close()


@pytest.mark.asyncio(loop_scope="function")
async def test_still_underway_while_a_rule_refetch_is_active(repo: Repository, tmp_path: Path) -> None:
    """登记还没走完、补取还在做: 等整串走完的钩子要继续等; 登记都记完了就不再等."""
    sources = SourcesStore(tmp_path / "sources.db", RawPageStore(tmp_path / "raw-pages.db"))
    try:
        await _waiting_films(repo, sources)
        store: Any = SimpleNamespace(path="unused")
        hook = FacetRuleRerun(repo, lambda: store, get_sources=lambda: sources)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(hook, "_advance", AsyncMock())  # 这一步排不出别的东西
            assert not await hook.underway()
            assert await hook._queue_refetch({"a3-cast2"})
            assert await hook.underway()
            hook._finished = True
            assert not await hook.underway()
    finally:
        await sources.close()
