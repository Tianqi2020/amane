"""(整批审查 修补) 规则合入后的自动重跑, 从启动到过期检查端到端跑一遍: 真起应用 (lifespan)、真 worker、真处理器, 小库造数, 不联网.

启动 → 影片离线重算并采用 → 演员离线重算 → 要等演员的影片登记再重算一遍 → 分类查重 → NFO 过期检查. 中途分别插入重启、改设置、一条演员任务失败, 都要能收尾、
每一步只跑一次、不写媒体库.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy import delete
from sqlmodel import col, select

import amane.app.bootstrap as bootstrap_module
import amane.app.runtime as runtime_module
from amane.api.routes import API_PREFIX
from amane.config import HotSettings
from amane.config.manager import WorkerConfig
from amane.db.models import Actor, Metadata, Studio, Task, TaskGroup, TaskGroupKind, TaskStatus, TaskType
from amane.enums import GenreMappingAction, GenreMappingOrigin
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.facet_rule_rerun import ACTOR_RERUN_SOURCE, FACET_RERUN_SOURCE
from amane.handlers.recompute import RecomputeHandler
from amane.lineage import runtime as lineage_runtime
from amane.lineage.rule_changes import RULE_CHANGES
from amane.lineage.rule_reruns import rerun_rule_ids
from amane.parsing import ContentType
from amane.parsing.genre_canon import load_genres
from tests.aggregate.moon_data import yonaka
from tests.api import conftest as api_conftest
from tests.handlers.sandbox_support import Factory, hot
from tests.scheduler.test_outputs_stale_auto import _make_store

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from amane.app.runtime import AppRuntime
    from amane.db.repository import Repository

FILMS = [f"MOON-{i:03d}" for i in range(1, 7)]
ACTORS = [f"虚构演员{i}" for i in "甲乙丙丁"]
WRITES_LIBRARY = (TaskType.NFO_FIELD_SYNC, TaskType.ORGANIZE, TaskType.FILE_MARKS)


@dataclass
class Probe:
    """套在真处理器外面: 数每位演员跑了几次、让点名的演员失败、把某类任务拦在门口等放行."""

    failing: set[int] = field(default_factory=set)
    hold: TaskType | None = None
    reached: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    runs: Counter[int] = field(default_factory=Counter)
    recomputed: list[int] = field(default_factory=list)
    """每次重算处理的片 (按先后)."""
    hold_after_films: int = 0
    recheck: int | None = None
    """这位演员的连带重核由第一条演员重算引出, 排在别的分组里."""
    hold_recheck: bool = False
    fail_recheck: bool = False

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        original = runtime_module.build_handlers

        def wrapped(*args: Any, **kwargs: Any) -> dict[TaskType, Any]:
            handlers = original(*args, **kwargs)
            actor = handlers[TaskType.ACTOR_SCRAPE]
            actor_handle = actor.handle

            async def scrape(payload: Any) -> Any:
                await self.gate(TaskType.ACTOR_SCRAPE)
                if payload.recheck:
                    if self.hold_recheck:
                        self.reached.set()
                        await self.release.wait()
                    if self.fail_recheck:
                        raise RuntimeError("造的失败")
                elif self.recheck is not None:
                    other, self.recheck = self.recheck, None
                    await _queue_recheck(actor._repo, other)
                self.runs[payload.actor_id] += 1
                if payload.actor_id in self.failing:
                    raise RuntimeError("造的失败")
                return await actor_handle(payload)

            actor.handle = scrape
            dedup = handlers[TaskType.FACET_DEDUP]
            dedup_handle = dedup.handle

            async def deduping(payload: Any) -> Any:
                if payload.kind == "tag":  # 只拦一类: 别的几类有的做完有的没做完
                    await self.gate(TaskType.FACET_DEDUP)
                return await dedup_handle(payload)

            dedup.handle = deduping
            recompute = handlers[TaskType.RECOMPUTE]
            assert isinstance(recompute, RecomputeHandler)
            handle, compute = recompute.handle, recompute.compute

            async def small_batches(payload: Any) -> Any:
                return await handle(payload.model_copy(update={"batch": 2, "processes": 1}))

            async def computing(ids: Any, *rest: Any, **named: Any) -> Any:
                if self.hold_after_films and len(self.recomputed) >= self.hold_after_films:
                    await self.gate(TaskType.RECOMPUTE)
                rows = await compute(ids, *rest, **named)
                self.recomputed.extend(ids)
                return rows

            recompute.handle, recompute.compute = small_batches, computing  # type: ignore[method-assign]
            return handlers

        monkeypatch.setattr(runtime_module, "build_handlers", wrapped)
        monkeypatch.setattr(bootstrap_module, "build_handlers", wrapped)

    async def gate(self, task_type: TaskType) -> None:
        if self.hold is task_type:
            self.reached.set()
            await self.release.wait()


async def _queue_recheck(repo: Repository, actor_id: int) -> None:
    async with repo._write_session() as session:
        group = TaskGroup(kind=TaskGroupKind.BATCH_SUBMIT, title="别处的批量")
        session.add(group)
        await session.commit()
        await session.refresh(group)
    payload = {"actor_id": actor_id, "offline": True, "no_organize": True, "recheck": 1}
    await repo.create_task(TaskType.ACTOR_SCRAPE, payload, -5, group_id=group.id)


@pytest.fixture(autouse=True)
def _offline_app(monkeypatch: pytest.MonkeyPatch) -> None:
    """不联网: 启动时补抓资料站 / 没刮过的演员那两步会排联网任务, 与这里要看的无关, 关掉. 重启时保留数据库."""

    async def nothing(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(bootstrap_module, "sweep_unscraped_actors", nothing)
    monkeypatch.setattr(bootstrap_module, "sync_new_profile_sites", nothing)
    copy = api_conftest.copy_schema
    monkeypatch.setattr(api_conftest, "copy_schema", lambda path: None if path.exists() else copy(path))


@asynccontextmanager
async def _running(tmp_path: Path) -> AsyncIterator[tuple[AsyncClient, AppRuntime]]:
    """起一次应用; 同一个 ``tmp_path`` 再起一次就是重启."""
    settings = HotSettings(worker=WorkerConfig(shutdown_timeout=0, resume_on_start="continue", start_interval=0))
    app = api_conftest.make_app(settings, tmp_path / "data", tmp_path / "logs", tmp_path / "files")
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url=f"http://test{API_PREFIX}/", headers=await api_conftest.ui_headers(app)
        ) as client:
            yield client, app.state.runtime


async def _seed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """造库: 6 部有网上快照的片 (规则改过, 标签会变)、2 部只差全半角的片商、4 位有快照的演员、1 位没有快照的. 返回演员名 → id."""
    with monkeypatch.context() as patch:
        # 造库这次启动不排重跑 (登记都还没记, 留给被测的那次)
        async def nothing(*_args: object, **_kwargs: object) -> None:
            return None

        patch.setattr(bootstrap_module.FacetRuleRerun, "queue", nothing)
        patch.setattr(bootstrap_module.FacetRuleRerun, "on_groups", nothing)
        patch.setattr(bootstrap_module.FacetRuleRerun, "underway", nothing)
        patch.setattr(bootstrap_module.PostBatchDedup, "on_groups", nothing)
        async with _running(tmp_path) as (_client, runtime):
            runtime.worker.set_paused(True)
            repo = runtime.repo
            for number in FILMS:
                scrape = ScrapeHandler(
                    repo=repo,
                    factory=Factory(  # type: ignore[arg-type]
                        {"dmm": yonaka(number=number, tags=["羞辱", "巨乳"], plot="あらすじ", actors=[])}
                    ),
                    resource_store=runtime.resource_store,
                    pipeline_config=hot(["dmm"]),
                )
                done = await scrape.handle(ScrapePayload(number=number, content_type=ContentType.CENSORED))
                assert done.success, done.error
            code = next(g.code for g in load_genres() if g.ja == "尻フェチ")
            await repo.set_genre_mapping("巨乳", GenreMappingAction.MAP, GenreMappingOrigin.MANUAL, code=code)
            old = datetime(2026, 12, 1, tzinfo=UTC)
            async with repo._write_session() as session:
                films = [Metadata(number=f"OLD-{i}", studio=n) for i, n in enumerate(("甲社（甲）", "甲社(甲)"))]
                session.add_all([*(Studio(name=f.studio or "", created_at=old) for f in films), *films])
                actors = [
                    Actor(name=n, raw={"minnano": {"name": n, "birthday": "1999-01-02"}}, last_scraped_at=old)
                    for n in ACTORS
                ]
                actors.append(Actor(name="没有快照的", raw={}, last_scraped_at=old))
                session.add_all(actors)
                await session.commit()
                for row in [*films, *actors]:
                    await session.refresh(row)
                ids = {a.name: a.id for a in actors if a.id is not None}
                film_ids = [f.id for f in films]
                await session.exec(delete(Task))  # 新建影片 / 演员时自动排的 (联网刮演员等)
                await session.commit()
    outputs = tmp_path / "data" / "outputs.db"
    outputs.unlink(missing_ok=True)
    _make_store(outputs, with_nfo=False).close()
    conn = sqlite3.connect(outputs)
    for i in film_ids:
        conn.execute(
            "INSERT INTO outputs (at, path, path_key, kind, action, code_version, metadata_id) "
            "VALUES ('t', ?, ?, 'nfo', 'create', 'v', ?)",
            (f"/lib/{i}.nfo", f"/lib/{i}.nfo", i),
        )
    conn.commit()
    conn.close()
    return ids


async def _tasks(runtime: AppRuntime) -> list[Task]:
    async with runtime.repo._session() as session:
        return list((await session.exec(select(Task).order_by(col(Task.id)))).all())


async def _settled(runtime: AppRuntime, timeout: float = 120) -> list[Task]:
    """等登记全部记完、队列里没有任务, 再多等两次分组通知的间隔看有没有又冒出来的."""
    wanted = {c.id for c in RULE_CHANGES}
    tasks: list[Task] = []
    done: set[str] = set()
    try:
        async with asyncio.timeout(timeout):
            quiet = 0
            while quiet < 8:
                await asyncio.sleep(0.5)
                tasks = await _tasks(runtime)
                active = any(t.status in (TaskStatus.QUEUED, TaskStatus.RUNNING) for t in tasks)
                store = lineage_runtime.get_store()
                assert store is not None
                done = await rerun_rule_ids(store)
                quiet = 0 if active or not wanted <= done else quiet + 1  # 表里还有译文重判、实体修复自己记的标记
    except TimeoutError as exc:
        left = [
            (t.id, t.type.value, t.status.value, t.error, t.payload) for t in tasks if t.status is not TaskStatus.DONE
        ]
        raise TimeoutError(
            f"没记完的登记: {sorted(wanted - done)}; 没做完的任务 (共 {len(tasks)} 个): {left[:8]}"
        ) from exc
    return tasks


async def _groups(runtime: AppRuntime, source: str) -> list[TaskGroup]:
    async with runtime.repo._session() as session:
        rows = (await session.exec(select(TaskGroup).order_by(col(TaskGroup.id)))).all()
    return [g for g in rows if (g.params or {}).get("source") == source]


async def _check(
    runtime: AppRuntime, tasks: list[Task], probe: Probe, ids: dict[str, int], *, dedup_interrupted: int = 0
) -> None:
    """跑完之后都该成立的: 每位演员一次、分类每个方案一次、采用真的改了标签、片商并成一个、没有写媒体库的任务."""
    ours = {ids[n] for n in ACTORS}
    assert {i: n for i, n in probe.runs.items() if i in ours} == dict.fromkeys(ours, 1)
    assert ids["没有快照的"] not in probe.runs
    facet_groups = await _groups(runtime, FACET_RERUN_SOURCE)
    planned = [
        (t.type, str(t.payload.get("kind")))
        for t in tasks
        if t.group_id in {g.id for g in facet_groups} and t.status is TaskStatus.DONE
    ]
    assert len(planned) == len(set(planned)) == 9  # 查重 6 类 + 名字级规则同步、类别归一、系列清单重判
    dedups = [t for t in tasks if t.type in (TaskType.FACET_DEDUP, TaskType.ACTOR_DUP_MERGE)]
    assert Counter(t.type for t in dedups if t.status is TaskStatus.DONE) == {
        TaskType.FACET_DEDUP: 6,  # 采用出来的一批刮削不再另查一遍同样几类
        TaskType.ACTOR_DUP_MERGE: 1,
    }
    assert not [t for t in tasks if t.type in WRITES_LIBRARY]
    assert all(t.payload.get("offline") is True for t in tasks if t.type in (TaskType.SCRAPE, TaskType.ACTOR_SCRAPE))
    async with runtime.repo._session() as session:
        films = (await session.exec(select(Metadata).where(col(Metadata.number).in_(FILMS)))).all()
        studios = {
            m.studio
            for m in (await session.exec(select(Metadata).where(col(Metadata.number).startswith("OLD-")))).all()
        }
    assert len({tuple(m.tags) for m in films}) == 1 and "巨乳" not in films[0].tags
    assert len(studios) == 1
    checks = [t for t in tasks if t.type is TaskType.OUTPUTS_STALE_CHECK]
    assert checks and all(t.status is TaskStatus.DONE for t in checks)
    # 全量检查排在整串最后. 批后自动查重 (演员站点核对) 与这一串没有先后约定, 可能更晚; 它真合并了会自己排受影响影片的检查
    trailing = {TaskType.VIDEO_INFO_BACKFILL, TaskType.ACTOR_DUP_MERGE}
    assert checks[-1].id == max(t.id or 0 for t in tasks if t.type not in trailing)
    # (fork) 分类查重做到一半被打断再放回时, 另排一次全量检查 (``NFO_LAG_TYPES``)
    assert len([t for t in checks if not t.payload.get("metadata_ids")]) == 1 + dedup_interrupted


async def _restart_changes_nothing(tmp_path: Path, before: list[Task]) -> None:
    async with _running(tmp_path) as (_client, runtime):
        after = await _settled(runtime)
    known = {t.id for t in before}
    assert [(t.type, t.payload) for t in after if t.id not in known] == []


WAITING = [
    "PR367-weak-alias",
    "PR425-cast2",
    "rerun-gaps",
    "film-page-date",
    "costar-own-rows",
    "page-entry-films",
    "actor-split-films",
    "cast-q517-strangers",
    "cast-q567-counter",
    "cast-q565-mentions",
    "cast-q563-reference",
    "cast-q563-same-checks",
]
"""等演员做完才重算的影片登记 (``RuleChange.after``), 按登记顺序."""


@pytest.mark.asyncio(loop_scope="function")
async def test_chain_runs_each_step_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ids = await _seed(tmp_path, monkeypatch)
    probe = Probe()
    probe.install(monkeypatch)
    async with _running(tmp_path) as (_client, runtime):
        tasks = await _settled(runtime)
        await _check(runtime, tasks, probe, ids)
    actors = [t for t in tasks if t.type is TaskType.ACTOR_SCRAPE]
    facets = min(t.id or 0 for t in tasks if t.payload.get("deterministic_only"))
    first, second = [t for t in tasks if t.type is TaskType.RECOMPUTE]
    waiting = [c.id for c in RULE_CHANGES if c.after]
    assert waiting == WAITING
    # (fork, Q522 → Q517 / Q567) 读演员页条目共演者的两条, 排在演员页重读之后的那一遍
    assert {"cast-q517-strangers", "cast-q567-counter"} <= set(second.payload["rule_change_ids"])
    assert not set(waiting) & set(first.payload["rule_change_ids"])
    assert second.payload["rule_change_ids"] == waiting
    # (审查第 3 轮) 用到演员结果的影片登记在每位演员都做完之后才重算, 分类又在它之后
    assert (first.id or 0) < min(t.id or 0 for t in actors)
    assert all(t.finished_at and second.started_at and t.finished_at <= second.started_at for t in actors)
    assert max(t.id or 0 for t in actors) < (second.id or 0) < facets
    await _restart_changes_nothing(tmp_path, tasks)


@pytest.mark.asyncio(loop_scope="function")
async def test_restart_in_the_middle_of_every_step(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """重算、演员、分类各做到一半重启一次: 都只接着做没做完的."""
    ids = await _seed(tmp_path, monkeypatch)
    probe = Probe(hold=TaskType.RECOMPUTE, hold_after_films=4)
    probe.install(monkeypatch)
    async with _running(tmp_path):
        await asyncio.wait_for(probe.reached.wait(), 60)
    assert len(probe.recomputed) == 4
    probe.hold, probe.hold_after_films, probe.reached = TaskType.ACTOR_SCRAPE, 0, asyncio.Event()
    async with _running(tmp_path):
        await asyncio.wait_for(probe.reached.wait(), 60)
    assert len(probe.recomputed) == len(set(probe.recomputed)) == 8  # 6 部 + 2 部没有快照的, 每部只算一次
    probe.hold, probe.reached = TaskType.FACET_DEDUP, asyncio.Event()
    async with _running(tmp_path):
        await asyncio.wait_for(probe.reached.wait(), 60)
    probe.hold = None
    async with _running(tmp_path) as (_client, runtime):
        tasks = await _settled(runtime)
        await _check(runtime, tasks, probe, ids, dedup_interrupted=1)
    recomputes = [t for t in tasks if t.type is TaskType.RECOMPUTE]
    assert [t.status for t in recomputes] == [TaskStatus.DONE, TaskStatus.DONE]  # 被打断的那条放回队列接着做
    await _restart_changes_nothing(tmp_path, tasks)


@pytest.mark.asyncio(loop_scope="function")
async def test_restart_during_the_recompute_that_waits_for_actors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(审查第 3 轮) 演员做完后的那遍影片重算做到一半重启: 接着做完, 演员与第一遍不重来."""
    ids = await _seed(tmp_path, monkeypatch)
    probe = Probe(hold=TaskType.RECOMPUTE, hold_after_films=12)
    probe.install(monkeypatch)
    async with _running(tmp_path):
        await asyncio.wait_for(probe.reached.wait(), 90)
    probe.hold, probe.hold_after_films = None, 0
    async with _running(tmp_path) as (_client, runtime):
        tasks = await _settled(runtime)
        await _check(runtime, tasks, probe, ids)
    recomputes = [t for t in tasks if t.type is TaskType.RECOMPUTE]
    assert [t.status for t in recomputes] == [TaskStatus.DONE, TaskStatus.DONE]
    assert recomputes[1].payload["rule_change_ids"] == WAITING
    assert len(probe.recomputed) == 16  # 两遍各 8 部, 重启前做过的不再算
    await _restart_changes_nothing(tmp_path, tasks)


@pytest.mark.parametrize("held", [TaskType.RECOMPUTE, TaskType.ACTOR_SCRAPE])
@pytest.mark.asyncio(loop_scope="function")
async def test_changing_settings_while_a_step_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: TaskType
) -> None:
    """改设置会重建 worker 和它的钩子: 后面几步照样接着排."""
    ids = await _seed(tmp_path, monkeypatch)
    probe = Probe(hold=held, hold_after_films=4 if held is TaskType.RECOMPUTE else 0)
    probe.install(monkeypatch)
    async with _running(tmp_path) as (client, runtime):
        await asyncio.wait_for(probe.reached.wait(), 60)
        before = runtime.worker
        response = await client.patch("config", json={"watermark": {"enabled": True}})
        assert response.status_code == 200 and runtime.worker is not before
        probe.release.set()
        tasks = await _settled(runtime)
        await _check(runtime, tasks, probe, ids)
    assert len([t for t in tasks if t.type is TaskType.RECOMPUTE]) == 2
    await _restart_changes_nothing(tmp_path, tasks)


@pytest.mark.asyncio(loop_scope="function")
async def test_one_failed_actor_neither_blocks_nor_repeats(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ids = await _seed(tmp_path, monkeypatch)
    bad = ids[ACTORS[1]]
    probe = Probe(failing={bad})
    probe.install(monkeypatch)
    async with _running(tmp_path) as (_client, runtime):
        tasks = await _settled(runtime)
        await _check(runtime, tasks, probe, ids)
        (group,) = await _groups(runtime, ACTOR_RERUN_SOURCE)
        assert group.params["failed_actors"] == [{"id": bad, "name": ACTORS[1]}]
    await _restart_changes_nothing(tmp_path, tasks)
    assert probe.runs[bad] == 1


@pytest.mark.parametrize("how", ["done", "failed", "restart"])
@pytest.mark.asyncio(loop_scope="function")
async def test_movies_after_actors_wait_for_partner_rechecks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """(审查第 3 轮) 演员那组做完了、连带重核还在别的分组里排着: 要等演员的影片重算不抢跑; 它做完 / 失败 / 中途重启后都能接着走完."""
    ids = await _seed(tmp_path, monkeypatch)
    partner = ids["没有快照的"]
    probe = Probe(recheck=partner, hold_recheck=True, fail_recheck=how == "failed")
    probe.install(monkeypatch)

    async def finish(runtime: AppRuntime) -> None:
        tasks = await _settled(runtime)
        actors = [t for t in tasks if t.type is TaskType.ACTOR_SCRAPE]
        rechecks = [t for t in actors if t.payload.get("recheck")]
        assert rechecks and all(t.status in (TaskStatus.DONE, TaskStatus.FAILED) for t in rechecks)
        _first, second = [t for t in tasks if t.type is TaskType.RECOMPUTE]
        assert second.payload["rule_change_ids"] == WAITING
        assert all(t.finished_at and second.started_at and t.finished_at <= second.started_at for t in actors)
        ours = {ids[n] for n in ACTORS}
        assert {i: n for i, n in probe.runs.items() if i in ours} == dict.fromkeys(ours, 1)

    async with _running(tmp_path) as (_client, runtime):
        await asyncio.wait_for(probe.reached.wait(), 90)
        await asyncio.sleep(2)  # 演员那组早做完了, 分组通知也到过
        tasks = await _tasks(runtime)
        assert len([t for t in tasks if t.type is TaskType.RECOMPUTE]) == 1
        active = [t for t in tasks if t.status in (TaskStatus.QUEUED, TaskStatus.RUNNING)]
        assert [t.payload.get("recheck") for t in active if t.type is TaskType.ACTOR_SCRAPE] == [1]
        if how != "restart":
            probe.release.set()
            await finish(runtime)
    if how == "restart":
        probe.hold_recheck = False
        async with _running(tmp_path) as (_client, runtime):
            await finish(runtime)
