"""(fork) 只影响一部分存量的规则登记 (``RuleChange.targeted``): 自动重跑只算受影响的影片 / 演员. 名字全是编的."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from amane.db.models import TaskType
from amane.handlers import RecomputePayload
from amane.handlers.facet_rule_rerun import ACTOR_RERUN_SOURCE, REFETCH_SOURCE, FacetRuleRerun
from amane.handlers.rule_rerun import queue_rule_rerun
from amane.handlers.rule_targets import ACTOR_TARGETS, MOVIE_TARGETS, OLD_FILM_LIST_CAP, movie_targets
from amane.lineage.rule_changes import RULE_CHANGES, RuleChange, processed_before_latest_rule, rule_change_statuses
from amane.lineage.rule_reruns import mark_rerun, rerun_rule_ids

from .test_facet_rule_rerun import _run_actors
from .test_recompute import _first_scrape, _recompute, layers

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.lineage.store import LineageStore
    from amane.media import ResourceStore
    from amane.sources.store import SourcesStore

__all__ = ["layers"]

_AT = datetime(2026, 12, 25, tzinfo=UTC)


def _movie_rule(rule_id: str, *, targeted: bool = True) -> RuleChange:
    return RuleChange(
        id=rule_id,
        title="t",
        effective_at=_AT,
        commit="",
        subject="movie",
        rerun_task=TaskType.SCRAPE,
        targeted=targeted,
    )


def _actor_rule(rule_id: str, *, targeted: bool = True) -> RuleChange:
    return RuleChange(
        id=rule_id,
        title="t",
        effective_at=_AT,
        commit="",
        subject="actor",
        rerun_task=TaskType.ACTOR_SCRAPE,
        targeted=targeted,
    )


def _cast(*names: str) -> dict[str, object]:
    return {"number": "ZZT", "actors": [{"name": n, "gender": "female"} for n in names]}


async def _actors(repo: Repository, *raws: dict[str, Any]) -> list[int]:
    names = [f"虚构{i}" for i in range(len(raws))]
    await repo.upsert_metadata(number="ZZT-900", actors=names)
    found = {a.name: a.id for a in await repo.get_actors_by_names(names)}
    ids = [i for name in names if (i := found[name]) is not None]
    for actor_id, raw in zip(ids, raws, strict=True):
        await repo.update_actor(actor_id, raw=raw)
    return ids


def test_every_targeted_rule_says_which_objects_it_touches() -> None:
    """标了 ``targeted`` 而没写怎么挑, 自动重跑会卡住; 写了却没标, 会白算整库."""
    targeted = {
        subject: {c.id for c in RULE_CHANGES if c.targeted and c.subject == subject} for subject in ("movie", "actor")
    }
    assert targeted == {"movie": set(MOVIE_TARGETS), "actor": set(ACTOR_TARGETS)}
    assert not [c.id for c in RULE_CHANGES if c.targeted and c.subject == "facet"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("whole", "scope"), [(False, "rule_targets"), (True, "all")])
async def test_recompute_covers_the_library_only_when_some_rule_needs_it(
    repo: Repository, layers: tuple[LineageStore, SourcesStore], whole: bool, scope: str
) -> None:
    lineage, _ = layers
    await repo.upsert_metadata(number="ZZT-001")
    changes = [_movie_rule("weak-cast"), *([_movie_rule("W1", targeted=False)] if whole else [])]
    task_id = await queue_rule_rerun(repo, lineage, changes)
    assert task_id is not None
    task = await repo.get_task(task_id)
    assert task is not None and task.payload["scope"] == scope
    assert task.payload["rule_change_ids"] == [c.id for c in changes]


@pytest.mark.asyncio
async def test_records_pointing_at_missing_snapshots_are_the_ones_recomputed(
    repo: Repository, resource_store: ResourceStore, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """来源记录: 快照都对得上的不算; 有一条现行取值的快照在来源库里找不到就算这部. 一部都没有时任务照常做完."""
    lineage, _ = layers
    metadata_id = await _first_scrape(repo, resource_store)
    handler, _ = _recompute(repo, resource_store)

    async def run() -> int:
        outcome = await handler.handle(
            RecomputePayload(scope="rule_targets", rule_change_ids=["lineage-sources"], max_per_second=200)
        )
        assert outcome.success and outcome.result is not None and outcome.result.complete
        return outcome.result.total

    conn = await lineage.connection()
    await conn.execute("UPDATE field_values SET origin = 'site' WHERE field = 'poster_urls' AND origin = 'unsourced'")
    await conn.commit()
    assert await run() == 0

    await conn.execute(
        "UPDATE field_values SET payload_sha256 = 'gone' WHERE id = "
        "(SELECT MAX(id) FROM field_values WHERE superseded_by IS NULL AND payload_sha256 IS NOT NULL)"
    )
    await conn.commit()
    assert await run() == 1
    payload = RecomputePayload(scope="rule_targets", rule_change_ids=["lineage-sources"])
    assert await handler._select_scope(payload, lineage) == [metadata_id]


@pytest.mark.asyncio
async def test_weakly_backed_casts_with_a_full_list_are_recomputed_offline(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """已经存着完整演员表来源的离线重算就用得上; 没存的由联网补问处理, 不在这里."""
    lineage, sources = layers
    weak = {"javdb": _cast("甲"), "javbus": _cast("甲", "乙")}
    asked = await repo.upsert_metadata(number="ZZT-011", actors=["甲", "乙"], raw={**weak, "avbase": _cast("甲", "乙")})
    await repo.upsert_metadata(number="ZZT-012", actors=["甲", "乙"], raw=weak)
    fine = {"javdb": _cast("甲", "乙"), "javbus": _cast("甲", "乙"), "avbase": _cast("甲", "乙")}
    await repo.upsert_metadata(number="ZZT-013", actors=["甲", "乙"], raw=fine)
    assert await movie_targets(["weak-cast"], repo, lineage, sources) == {asked.id}
    with pytest.raises(ValueError, match="NOPE"):
        await movie_targets(["NOPE"], repo, lineage, sources)


@pytest.mark.asyncio
async def test_an_empty_target_set_still_moves_the_chain_on(
    repo: Repository, layers: tuple[LineageStore, SourcesStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    """一部受影响的都没有: 重算任务照排、照做完, 登记照记, 不会每次启动再排."""
    lineage, _ = layers
    await lineage.connection()  # 正式库里第二层早就建好了; 没建时不记重跑
    await repo.upsert_metadata(number="ZZT-001")
    changes = (_movie_rule("lineage-sources"),)
    rerun = FacetRuleRerun(repo, lambda: lineage, changes)
    await rerun.queue()
    [task] = await repo.find_tasks(task_types=[TaskType.RECOMPUTE])
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == task.id and claimed.id is not None
    await repo.complete_task(claimed.id, {"total": 0})
    await rerun.on_groups([])
    assert await rerun_rule_ids(lineage) == {"lineage-sources"}
    assert await repo.count_tasks(task_types=[TaskType.RECOMPUTE]) == 1


@pytest.mark.asyncio
async def test_only_affected_actors_are_queued(repo: Repository, layers: tuple[LineageStore, SourcesStore]) -> None:
    """作品表被截断的、编号与别人相同的才排; 混着一条影响全体的登记时照旧全排."""
    lineage, _ = layers
    capped = {"name": "甲", "film_numbers": [f"AAA-{i:03d}" for i in range(OLD_FILM_LIST_CAP)], "films_complete": False}
    ids = await _actors(
        repo,
        {"minnano": {"name": "甲"}, "sougouwiki": capped},
        # 「错号（正号）」存的时候拆成两个番号, 被截断的会多于旧上限
        {"minnano": {"name": "乙"}, "avwiki_perfect": {**capped, "film_numbers": [*capped["film_numbers"], "B-1"]}},
        {"minnano": {"name": "丙", "provider_ids": {"minnano": "901"}}},
        {"minnano": {"name": "丁", "provider_ids": {"minnano": "901"}}},
        {"minnano": {"name": "戊", "provider_ids": {"minnano": "902"}}},
    )
    films, shared = _actor_rule("actor-films-cap"), _actor_rule("PR-ledger-actor-shared-id")

    async def queued(*changes: RuleChange) -> list[int]:
        rerun = FacetRuleRerun(repo, lambda: lineage, changes)
        picked: list[int] = []

        async def note(rule_ids: object, actor_ids: list[int]) -> int:
            picked.extend(actor_ids)
            return 1

        rerun._queue_actors = note  # type: ignore[method-assign, assignment]
        await rerun._advance_actors(lineage, changes)
        return sorted(picked)

    assert await queued(films) == sorted(ids[:2])
    assert await queued(shared) == sorted(ids[2:4])
    assert await queued(films, shared) == sorted(ids[:4])
    assert await queued(films, _actor_rule("A9", targeted=False)) == sorted(ids)
    assert await repo.rerun_active([ACTOR_RERUN_SOURCE]) is False


@pytest.mark.asyncio
async def test_failed_actors_are_retried_even_after_their_list_was_reparsed(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """重新解析先落库、随后刮削失败的: 她已不算被截断, 下次启动仍要重试, 不能当成做完."""
    lineage, _ = layers
    await lineage.connection()
    films = [f"AAA-{i:03d}" for i in range(OLD_FILM_LIST_CAP)]

    def raw(complete: bool) -> dict[str, Any]:
        return {"minnano": {"name": "甲"}, "sougouwiki": {"film_numbers": films, "films_complete": complete}}

    ids = await _actors(repo, *(raw(False) for _ in range(12)))
    changes = (_actor_rule("actor-films-cap"),)
    first = await FacetRuleRerun(repo, lambda: lineage, changes).queue()
    assert first is not None
    await _run_actors(repo, first, set(ids[2:]))
    for actor_id in ids:
        await repo.update_actor(actor_id, raw=raw(True))
    again = await FacetRuleRerun(repo, lambda: lineage, changes).queue()  # 下次启动
    assert again is not None and again != first
    assert sorted(int(t.payload["actor_id"]) for t in await repo.find_tasks(group_id=again)) == sorted(ids[2:])
    assert await rerun_rule_ids(lineage) == set()


@pytest.mark.asyncio
async def test_a_recorded_targeted_rule_leaves_nothing_waiting(
    repo: Repository, layers: tuple[LineageStore, SourcesStore]
) -> None:
    """不受影响的片没有重算过: 记完以后不能还数成「没按它重跑」, 也不当作按旧规则处理过."""
    lineage, _ = layers
    await repo.upsert_metadata(number="ZZT-001")
    rule = _movie_rule("lineage-sources")
    (before,) = await rule_change_statuses(repo, lineage, (rule,))
    assert before.pending == 1
    await mark_rerun(lineage, [rule.id], run_id="r", task_id=None)
    (after,) = await rule_change_statuses(repo, lineage, (rule,))
    assert (after.total, after.pending) == (1, 0)
    assert processed_before_latest_rule("actor", None, (_actor_rule("actor-films-cap"),)) is False


@pytest.mark.asyncio
async def test_refetch_waits_without_scanning_while_the_previous_one_runs(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    rerun = FacetRuleRerun(repo, lambda: None)
    scan = AsyncMock(return_value=[])
    monkeypatch.setattr(rerun, "_films_weakly_cast", scan)
    monkeypatch.setattr(repo, "rerun_active", AsyncMock(return_value=True))
    assert await rerun._queue_refetch({"weak-cast"}) is False
    scan.assert_not_awaited()


@pytest.mark.asyncio
async def test_forced_refetch_does_not_force_the_sites_asked_for_a_weak_cast(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一部片既要强制重取一站、又要补问名单: 只有前一站作废旧答复."""
    from amane.parsing import ContentType

    film = ("ZZT-001", ContentType.CENSORED, "")
    rerun = FacetRuleRerun(repo, lambda: None)
    monkeypatch.setattr(rerun, "_films_weakly_cast", AsyncMock(return_value=[film]))
    monkeypatch.setattr(repo, "films_waiting_for_cast_list", AsyncMock(return_value=[film]))
    assert await rerun._queue_refetch({"weak-cast", "PR425-cast2"})
    [task] = await repo.rerun_tasks(REFETCH_SOURCE)
    assert task.payload["fresh_sites"] == ["sougouwiki_film"]
    assert set(task.payload["only_sites"]) > {"sougouwiki_film"}
