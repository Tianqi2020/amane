"""规则变更登记表 (``GET /api/lineage/rule-changes``): 每条规则还有多少对象没按新规则重跑过."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from amane.db.models import Actor, Metadata, Task, TaskStatus, TaskType
from amane.db.repos.processing_holds import HoldEntry
from amane.lineage import recompute as store_api
from amane.lineage.rule_changes import (
    RULE_CHANGES,
    RuleChange,
    Subject,
    processed_before_latest_rule,
    rule_change_statuses,
)
from amane.lineage.rule_reruns import mark_rerun

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient as HttpxClient

_EFFECTIVE = datetime(2026, 12, 12, 0, 0, tzinfo=UTC)
_MOVIE = RuleChange(
    id="T-MOVIE", title="t", effective_at=_EFFECTIVE, commit="abc", subject="movie", rerun_task=TaskType.SCRAPE
)
_ACTOR = RuleChange(
    id="T-ACTOR", title="t", effective_at=_EFFECTIVE, commit="abc", subject="actor", rerun_task=TaskType.ACTOR_SCRAPE
)


@pytest.mark.parametrize(
    ("subject", "processed_at", "changes", "expected"),
    [
        pytest.param("actor", None, (_ACTOR,), True, id="never-processed"),
        pytest.param("actor", _EFFECTIVE - timedelta(seconds=1), (_ACTOR,), True, id="just-before"),
        pytest.param("actor", _EFFECTIVE, (_ACTOR,), False, id="at-the-change"),
        pytest.param("actor", _EFFECTIVE.replace(tzinfo=None) - timedelta(hours=1), (_ACTOR,), True, id="naive-is-utc"),
        pytest.param("actor", _EFFECTIVE.replace(tzinfo=None), (_ACTOR,), False, id="naive-at-the-change"),
        pytest.param("actor", None, (_MOVIE,), False, id="no-rule-for-this-subject"),
        pytest.param("actor", None, (), False, id="empty-registry"),
        pytest.param(
            "movie",
            _EFFECTIVE + timedelta(days=1),
            (_MOVIE, replace(_MOVIE, id="T2", effective_at=_EFFECTIVE + timedelta(days=2))),
            True,
            id="the-latest-of-several-counts",
        ),
    ],
)
def test_processed_before_latest_rule(
    subject: Subject,
    processed_at: datetime | None,
    changes: tuple[RuleChange, ...],
    expected: bool,
) -> None:
    assert processed_before_latest_rule(subject, processed_at, changes) is expected


async def _movie(app: FastAPI, number: str, *, judged_at: datetime | None, discarded: bool = False) -> int:
    runtime = app.state.runtime
    async with runtime.repo._write_session() as session:
        row = Metadata(number=number, discarded_at=datetime.now(UTC) if discarded else None)
        session.add(row)
        await session.commit()
        await session.refresh(row)
        assert row.id is not None
        movie_id = row.id
    if judged_at is not None:
        conn = await runtime.lineage_store.connection()
        await conn.execute(
            "INSERT INTO identity_judgments (metadata_id, number, variant, created_at, code_version, source) "
            "VALUES (?, ?, '', ?, 'test', 'scrape')",
            (movie_id, number, judged_at.isoformat(timespec="seconds")),
        )
        await conn.commit()
    return movie_id


async def _actor(app: FastAPI, name: str, *, scraped_at: datetime | None, site: str = "minnano") -> int:
    async with app.state.runtime.repo._write_session() as session:
        actor = Actor(name=name, raw={site: {"name": name}})
        session.add(actor)
        await session.commit()
        await session.refresh(actor)
        assert actor.id is not None
        actor_id = actor.id
        if scraped_at is not None:
            actor.last_scraped_at = scraped_at
            session.add(actor)
            await session.commit()
    return actor_id


@pytest.mark.asyncio(loop_scope="function")
async def test_movie_pending_counts_by_last_judgment(client: HttpxClient, app: FastAPI) -> None:
    runtime = app.state.runtime
    await _movie(app, "OLD-001", judged_at=_EFFECTIVE - timedelta(days=1))
    await _movie(app, "NEW-001", judged_at=_EFFECTIVE + timedelta(days=1))
    await _movie(app, "NONE-001", judged_at=None)  # 没有判定记录: 算没重跑
    await _movie(app, "GONE-001", judged_at=None, discarded=True)  # 已弃置的不计
    # 同一部片先后两次判定: 以最近一次为准
    both = await _movie(app, "BOTH-001", judged_at=_EFFECTIVE - timedelta(days=2))
    conn = await runtime.lineage_store.connection()
    await conn.execute(
        "INSERT INTO identity_judgments (metadata_id, number, variant, created_at, code_version, source) "
        "VALUES (?, 'BOTH-001', '', ?, 'test', 'scrape')",
        (both, (_EFFECTIVE + timedelta(hours=1)).isoformat(timespec="seconds")),
    )
    await conn.commit()

    (status,) = await rule_change_statuses(runtime.repo, runtime.lineage_store, (_MOVIE,))
    assert (status.total, status.pending) == (4, 2)  # OLD-001 与 NONE-001


@pytest.mark.asyncio(loop_scope="function")
async def test_paused_movies_are_not_counted_as_waiting_for_a_rerun(client: HttpxClient, app: FastAPI) -> None:
    """(fork) 暂停处理的片重算会跳过: 不进总数与「没重跑」, 另给部数."""
    runtime = app.state.runtime
    await _movie(app, "NONE-001", judged_at=None)
    await _movie(app, "HELD-001", judged_at=None)
    await runtime.repo.add_processing_holds([HoldEntry("HELD-001")], initialize=True)

    (status,) = await rule_change_statuses(runtime.repo, runtime.lineage_store, (_MOVIE,))
    assert (status.total, status.pending, status.paused) == (1, 1, 1)


@pytest.mark.asyncio(loop_scope="function")
async def test_movie_with_a_current_same_recompute_result_after_the_rule_counts_as_rerun(
    client: HttpxClient, app: FastAPI
) -> None:
    """(fork) 判定早于规则、但之后离线重算的当前结果是「相同」: 按新规则算过且与库里一致, 不算待重跑; 「有差异」或已被取代的「相同」照旧算."""
    runtime = app.state.runtime
    store = runtime.lineage_store
    before = _EFFECTIVE - timedelta(days=1)
    same, differs, superseded = [await _movie(app, n, judged_at=before) for n in ("SAME-001", "DIFF-001", "SUPE-001")]
    await store_api.save_results(
        store,
        [
            store_api.result_row(run_id="r1", metadata_id=same, number="SAME-001", variant="", status="same"),
            store_api.result_row(run_id="r1", metadata_id=differs, number="DIFF-001", variant="", status="differs"),
            store_api.result_row(run_id="r1", metadata_id=superseded, number="SUPE-001", variant="", status="same"),
        ],
    )
    await store_api.save_results(
        store,
        [
            store_api.result_row(
                run_id="r2", metadata_id=superseded, number="SUPE-001", variant="", status="needs_model"
            )
        ],
    )
    conn = await store.connection()  # 结果行写在规则生效之后
    await conn.execute("UPDATE recompute_results SET created_at = ?", ((_EFFECTIVE + timedelta(hours=1)).isoformat(),))
    await conn.commit()

    (status,) = await rule_change_statuses(runtime.repo, store, (_MOVIE,))
    assert (status.total, status.pending) == (3, 2)  # DIFF-001 与 SUPE-001


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_pending_counts_by_last_scraped_at(client: HttpxClient, app: FastAPI) -> None:
    runtime = app.state.runtime
    await _actor(app, "旧", scraped_at=_EFFECTIVE - timedelta(days=1))
    await _actor(app, "新", scraped_at=_EFFECTIVE + timedelta(days=1))
    await _actor(app, "没刮过", scraped_at=None)

    (status,) = await rule_change_statuses(runtime.repo, runtime.lineage_store, (_ACTOR,))
    assert (status.total, status.pending) == (3, 2)


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_pending_reaches_zero(client: HttpxClient, app: FastAPI) -> None:
    """没有资料站快照的演员离线重算处理不了, 不数; 整批重跑记过之后, 没盖处理时刻的 (被跳过的) 也不再算没跑完."""
    runtime = app.state.runtime
    await _actor(app, "旧", scraped_at=None)
    await _actor(app, "没有快照", scraped_at=None, site="sougouwiki")
    (status,) = await rule_change_statuses(runtime.repo, runtime.lineage_store, (_ACTOR,))
    assert (status.total, status.pending) == (1, 1)
    await mark_rerun(runtime.lineage_store, [_ACTOR.id], run_id="group:1", task_id=None)
    (status,) = await rule_change_statuses(runtime.repo, runtime.lineage_store, (_ACTOR,))
    assert (status.total, status.pending) == (1, 0)


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_pending_survives_task_cleanup(client: HttpxClient, app: FastAPI) -> None:
    """任务记录被清掉 (清除任务 / 保留期清理) 后, 演员的已重跑数不变: 依据是 ``Actor.last_scraped_at``, 不是任务表."""
    runtime = app.state.runtime
    await _actor(app, "新", scraped_at=_EFFECTIVE + timedelta(days=1))
    await _actor(app, "旧", scraped_at=_EFFECTIVE - timedelta(days=1))
    async with runtime.repo._write_session() as session:
        for index in range(3):  # 只剩与演员无关的任务行; 演员刮削任务一条不留
            session.add(Task(type=TaskType.ACTOR_SCRAPE, status=TaskStatus.DONE, payload={"actor_id": 9000 + index}))
        await session.commit()
    (status,) = await rule_change_statuses(runtime.repo, runtime.lineage_store, (_ACTOR,))
    assert (status.total, status.pending) == (2, 1)


@pytest.mark.asyncio(loop_scope="function")
async def test_rule_changes_endpoint_lists_registered_rules(client: HttpxClient, app: FastAPI) -> None:
    await _movie(app, "OLD-002", judged_at=datetime(2026, 12, 1, tzinfo=UTC))
    resp = await client.get("lineage/rule-changes")
    assert resp.status_code == 200, resp.text
    items = {i["id"]: i for i in resp.json()["items"]}
    assert (
        set(items)
        == {c.id for c in RULE_CHANGES}
        >= {"PR125", "PR142", "PR313", "PR319", "PR321", "PR332", "PR343", "PR351", "PR366"}
    )
    assert items["PR142"]["subject"] == "movie" and items["PR142"]["rerun_task"] == "scrape"
    assert items["PR142"]["total"] == 1 and items["PR142"]["pending"] == 1
    assert items["PR125"]["subject"] == "actor" and items["PR125"]["pending"] == 0
    assert items["PR125"]["effective_at"].startswith("2026-12-10T05:04")


@pytest.mark.asyncio(loop_scope="function")
async def test_movie_rule_waiting_for_actors_is_pending_until_recorded(client: HttpxClient, app: FastAPI) -> None:
    """(审查第 3 轮) 要等演员做完的影片登记: 之前那遍重算不算数, 记了已重跑才按时间看."""
    runtime = app.state.runtime
    await _movie(app, "WAIT-001", judged_at=_EFFECTIVE + timedelta(hours=1))
    waits = replace(_MOVIE, id="T-WAIT", after=("T-ACTOR",))
    (plain, status) = await rule_change_statuses(runtime.repo, runtime.lineage_store, (_MOVIE, waits))
    assert (plain.pending, status.pending) == (0, 1)
    await mark_rerun(runtime.lineage_store, ["T-WAIT"], run_id="r", task_id=None)
    (status,) = await rule_change_statuses(runtime.repo, runtime.lineage_store, (waits,))
    assert status.pending == 0
