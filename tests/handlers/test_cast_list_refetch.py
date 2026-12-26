"""(fork) 素人百科「补取一次」的接线: 从排任务到真的发请求 (以前答过「没有」、还在有效期内的片也要问). 名字全是编的."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from amane.db.models import TaskStatus, TaskType
from amane.db.repos.rule_reruns import RERUN_ALREADY_QUEUED, RuleRecompute
from amane.handlers import ScrapePayload
from amane.handlers.facet_rule_rerun import REFETCH_SOURCE, FacetRuleRerun, _ActorStep
from amane.handlers.rule_rerun import pending_movie_rules
from amane.lineage.rule_changes import RULE_CHANGES, RuleChange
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
    await FacetRuleRerun(repo, lambda: None)._queue_refetch({"PR425-cast2"})
    assert create.await_args is not None
    ((task_type, data),) = create.await_args.args[2]
    assert task_type is TaskType.SCRAPE
    env.reset()
    _new_task()

    await env.handler.handle(ScrapePayload.model_validate(data))

    assert wiki.calls == 1


def test_old_answers_of_the_site_no_longer_count() -> None:
    change = next(c for c in RULE_CHANGES if c.id == "PR425-cast2")
    assert invalid_before("sougouwiki_film") >= change.effective_at


@pytest.mark.asyncio(loop_scope="function")
async def test_refetch_is_queued_before_the_rule_is_marked_done(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """排补取时中断: 登记不算做完, 下次接着排."""
    recompute = RuleRecompute(1, TaskStatus.DONE, frozenset({"PR425-cast2"}), "run", None)
    monkeypatch.setattr(repo, "rule_recomputes", AsyncMock(return_value=[recompute]))
    hook = FacetRuleRerun(repo, lambda: None)
    mark = AsyncMock()
    monkeypatch.setattr(hook, "_mark", mark)
    monkeypatch.setattr(hook, "_queue_refetch", AsyncMock(side_effect=RuntimeError("中断")))

    with pytest.raises(RuntimeError):
        store: Any = SimpleNamespace(path="unused")
        await hook._advance_movies(store, {c.id for c in RULE_CHANGES if c.id != "PR425-cast2"})

    mark.assert_not_awaited()


@pytest.mark.asyncio(loop_scope="function")
async def test_refetch_is_not_queued_twice(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    """排完补取、记完成之前中断: 再走到时不重复排 (前一组做没做完都一样)."""
    films = [("MIDV-123", ContentType.CENSORED, "")]
    monkeypatch.setattr(repo, "films_waiting_for_cast_list", AsyncMock(return_value=films))
    hook = FacetRuleRerun(repo, lambda: None)

    await hook._queue_refetch({"PR425-cast2"})
    for task in await repo.rerun_tasks(REFETCH_SOURCE):
        assert task.status is TaskStatus.QUEUED
    monkeypatch.setattr(repo, "rerun_active", AsyncMock(return_value=False))
    await hook._queue_refetch({"PR425-cast2"})

    assert len(await repo.rerun_tasks(REFETCH_SOURCE)) == 1
    assert len(await repo.rerun_groups(REFETCH_SOURCE, ["PR425-cast2"])) == 1


def test_cast_rules_wait_for_the_actor_page_reparse() -> None:
    """出演名单的重算与补取读演员页重解析出的结果: 排在它之后."""
    assert "PR425-cast2" not in pending_movie_rules(set())
    assert "PR425-cast2" in pending_movie_rules({"PR425-actor-costars"})


_BOTH = {"PR425-cast2", "PR425-nagae-rental"}


def _films(monkeypatch: pytest.MonkeyPatch, repo: Repository) -> None:
    """MIDV-001 既等素人百科的名单、实体发售日又取自 nagae; MIDV-002 只缺发售日."""
    one, two = (("MIDV-001", ContentType.CENSORED, ""), ("MIDV-002", ContentType.CENSORED, ""))
    monkeypatch.setattr(repo, "films_waiting_for_cast_list", AsyncMock(return_value=[one]))
    monkeypatch.setattr(repo, "films_dated_by", AsyncMock(return_value=[one, two]))


def _change(rule_id: str) -> RuleChange:
    return next(c for c in RULE_CHANGES if c.id == rule_id)


@pytest.mark.asyncio(loop_scope="function")
async def test_two_rules_and_their_sites_are_queued_together_once(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """两条登记、几个站一次建成一组; 记完成之前中断重启, 不重排也不漏站."""
    _films(monkeypatch, repo)
    expected = {
        "MIDV-001": {*_change("PR425-cast2").refetch, *_change("PR425-nagae-rental").refetch},
        "MIDV-002": set(_change("PR425-nagae-rental").refetch),
    }
    recompute = RuleRecompute(1, TaskStatus.DONE, frozenset(_BOTH), "run", None)
    done = {c.id for c in RULE_CHANGES} - _BOTH
    store: Any = SimpleNamespace(path="unused")
    monkeypatch.setattr(repo, "rule_recomputes", AsyncMock(return_value=[recompute]))

    first = FacetRuleRerun(repo, lambda: None)
    monkeypatch.setattr(first, "_mark", AsyncMock(side_effect=RuntimeError("中断")))
    with pytest.raises(RuntimeError):
        await first._advance_movies(store, set(done))
    again = FacetRuleRerun(repo, lambda: None)
    monkeypatch.setattr(again, "_mark", AsyncMock())

    assert await again._advance_movies(store, set(done)) == _BOTH
    tasks = await repo.rerun_tasks(REFETCH_SOURCE)
    assert {t.payload["number"]: set(t.payload["only_sites"]) for t in tasks} == expected
    assert len(tasks) == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_rule_is_not_done_while_its_refetch_cannot_be_queued(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """上一组补取还没做完: 这次排不上, 登记不算做完; 做完后再走到就排上."""
    _films(monkeypatch, repo)
    hook = FacetRuleRerun(repo, lambda: None)
    assert await hook._queue_refetch({"PR425-cast2"})
    recompute = RuleRecompute(1, TaskStatus.DONE, frozenset({"PR425-nagae-rental"}), "run", None)
    done = {c.id for c in RULE_CHANGES} - {"PR425-nagae-rental"}
    store: Any = SimpleNamespace(path="unused")
    monkeypatch.setattr(repo, "rule_recomputes", AsyncMock(return_value=[recompute]))
    mark = AsyncMock()
    monkeypatch.setattr(hook, "_mark", mark)

    assert await hook._advance_movies(store, set(done)) == set()
    mark.assert_not_awaited()

    monkeypatch.setattr(repo, "create_rerun_group", AsyncMock(return_value=2))  # 上一组做完了
    assert await hook._advance_movies(store, set(done)) == {"PR425-nagae-rental"}


@pytest.mark.asyncio(loop_scope="function")
async def test_rerun_group_tells_already_queued_from_previous_still_running(repo: Repository) -> None:
    """任务全部复用了别处已排的: 返回 ``RERUN_ALREADY_QUEUED``, 当已排上; 上一组没做完: 仍返回 ``None``."""
    payload = {"actor_id": 7, "offline": True}
    await repo.create_task(TaskType.ACTOR_SCRAPE, payload)
    again = [(TaskType.ACTOR_SCRAPE, dict(payload))]

    assert await repo.create_rerun_group("actor_rule_rerun", ["r1"], again) == RERUN_ALREADY_QUEUED
    assert await repo.rerun_groups("actor_rule_rerun", ["r1"]) == []  # 不留空组
    assert await repo.create_rerun_group("x", ["r1"], [(TaskType.ACTOR_SCRAPE, {"actor_id": 8})]) is not None
    assert await repo.create_rerun_group("x", ["r2"], again) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_rerun_is_not_over_while_the_refetch_is_running(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """联网补取没做完: ``settled`` 假、``underway`` 真 (登记全记下之后也一样); 往下排演员登记不等它; 补取失败了也走得下去."""
    changes = (_change("PR425-actor-costars"),)
    done: set[str] = set()
    monkeypatch.setattr("amane.handlers.facet_rule_rerun.rerun_rule_ids", AsyncMock(side_effect=lambda _: set(done)))
    store: Any = SimpleNamespace(path="unused")
    hook = FacetRuleRerun(repo, lambda: store, changes)
    scrape = ScrapePayload(number="MIDV-001", content_type=ContentType.CENSORED, no_organize=True)
    await repo.create_rerun_group(REFETCH_SOURCE, ["r1"], [(TaskType.SCRAPE, scrape.model_dump(mode="json"))])
    actors = AsyncMock(return_value=_ActorStep(blocks=True))
    monkeypatch.setattr(hook, "_advance_actors", actors)
    await hook.on_groups([1])
    actors.assert_awaited()  # 补取在跑也照常往下排

    done.add("PR425-actor-costars")
    assert not await hook.settled()
    assert await hook.underway()
    await hook.on_groups([1])  # 全部记下: 之后不再往下排
    assert await hook.underway()

    task = await repo.claim_next_task()
    assert task is not None and task.id is not None
    await repo.fail_task(task.id, "x")
    assert await hook.settled()
    assert not await hook.underway()
