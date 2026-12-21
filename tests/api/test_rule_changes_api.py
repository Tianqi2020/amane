"""规则变更登记表 (``GET /api/lineage/rule-changes``): 每条规则还有多少对象没按新规则重跑过."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from amane.db.models import Actor, Metadata, Task, TaskStatus, TaskType
from amane.lineage import recompute as store_api
from amane.lineage.rule_changes import RULE_CHANGES, RuleChange, rule_change_statuses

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


async def _actor(app: FastAPI, name: str, *, scraped_at: datetime | None) -> int:
    async with app.state.runtime.repo._write_session() as session:
        actor = Actor(name=name)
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
    assert set(items) == {c.id for c in RULE_CHANGES} >= {"PR125", "PR142"}
    assert items["PR142"]["subject"] == "movie" and items["PR142"]["rerun_task"] == "scrape"
    assert items["PR142"]["total"] == 1 and items["PR142"]["pending"] == 1
    assert items["PR125"]["subject"] == "actor" and items["PR125"]["pending"] == 0
    assert items["PR125"]["effective_at"].startswith("2026-12-10T05:04")
