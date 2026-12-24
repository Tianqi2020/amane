"""(fork) 素人百科「补取一次」的接线: 从排任务到真的发请求 (以前答过「没有」、还在有效期内的片也要问). 名字全是编的."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from amane.db.models import TaskStatus, TaskType
from amane.db.repos.rule_reruns import RuleRecompute
from amane.handlers import ScrapePayload
from amane.handlers.facet_rule_rerun import REFETCH_SOURCE, FacetRuleRerun
from amane.handlers.rule_rerun import pending_movie_rules
from amane.lineage.rule_changes import RULE_CHANGES
from amane.parsing import ContentType
from amane.sources.answered import invalid_before

from .test_scrape_parts import _env, _new_task, _recorder, _Site

if TYPE_CHECKING:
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
