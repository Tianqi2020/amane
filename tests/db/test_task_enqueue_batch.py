"""批量入队: 互斥复用、后继的数量 / 顺序 / 边, 以及逐条 flush 的回归预算."""

import asyncio
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import aiosqlite
import pytest
from sqlalchemy import event

from amane.db.models import TaskStatus, TaskType
from amane.db.repository import Repository

# 万级后继的规模; 用语句数而不是墙钟时间判断是否退回逐条路径.
_SCALE_ROWS = 10_000


class _Statements:
    """收集本次调用执行的 SQL, 用于断言语句数与后继数量不成正比."""

    def __init__(self) -> None:
        self.items: list[str] = []

    def __call__(
        self, _conn: Any, _cursor: Any, statement: str, _parameters: Any, _context: Any, _executemany: bool
    ) -> None:
        self.items.append(statement)


@contextmanager
def _capture_statements(repo: Repository) -> Iterator[_Statements]:
    captured = _Statements()
    engine = repo._engine.sync_engine
    event.listen(engine, "before_cursor_execute", captured)
    try:
        yield captured
    finally:
        event.remove(engine, "before_cursor_execute", captured)


@pytest.fixture
def shuffled_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """逆转驱动返回顺序, 验证任务与后继键的对应不依赖 RETURNING 顺序."""
    original = aiosqlite.Cursor.fetchall

    async def reversed_fetchall(cursor: aiosqlite.Cursor) -> list[sqlite3.Row]:
        return list(await original(cursor))[::-1]

    monkeypatch.setattr(aiosqlite.Cursor, "fetchall", reversed_fetchall)


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.usefixtures("shuffled_rows")
async def test_followup_keys_survive_shuffled_returning(repo: Repository) -> None:
    parent = await repo.create_task(TaskType.REFRESH, {})
    assert parent.id is not None
    assert await repo.claim_next_task() is not None
    existing = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": -1})
    followups: list[tuple[str, TaskType, dict[str, object], int]] = [
        ("existing", TaskType.ACTOR_SCRAPE, {"actor_id": -1}, 0),
        *[(f"actor:{i}", TaskType.ACTOR_SCRAPE, {"actor_id": i}, -i) for i in range(101)],
        ("alias", TaskType.ACTOR_SCRAPE, {"actor_id": 100}, 0),
        ("duplicate-key", TaskType.SCRAPE, {"number": "first"}, 0),
        ("identical-a", TaskType.SCRAPE, {"number": "same"}, 0),
        ("identical-b", TaskType.SCRAPE, {"number": "same"}, 0),
    ]
    children = await repo.complete_task_with_followups(
        parent.id, {}, [*followups, ("duplicate-key", TaskType.SCRAPE, {"number": "discarded"}, 0)]
    )
    expected = {key: (task_type, payload) for key, task_type, payload, _ in followups}
    assert [(child.type, child.payload) for child in children] == list(expected.values())
    assert children[0].id == existing.id
    assert children[101].id == children[102].id
    assert children[-2].id != children[-1].id
    links = await repo.list_children(parent.id)
    assert {key: (child.type, child.payload) for child, key in links} == expected
    assert {key: child.id for child, key in links} == {
        key: child.id for key, child in zip(expected, children, strict=True)
    }
    assert all(child.root_task_id == parent.id for child in children)


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.usefixtures("shuffled_rows")
async def test_create_and_retry_survive_shuffled_returning(repo: Repository) -> None:
    assert await repo.create_tasks(TaskType.SCRAPE, []) == []
    assert await repo.retry_tasks([]) == []
    payloads: list[dict[str, object]] = [{"number": f"N-{i}"} for i in range(101)]
    originals = await repo.create_tasks(TaskType.SCRAPE, payloads)
    assert [task.payload for task in originals] == payloads
    assert await repo.fail_queued_tasks(error="retry") == len(payloads)
    clones = await repo.retry_tasks(originals)
    assert [task.payload for task in clones] == payloads
    assert {task.id for task in clones}.isdisjoint(task.id for task in originals)
    assert all(task.root_task_id is None for task in clones)


@pytest.mark.asyncio(loop_scope="function")
async def test_independent_repositories_share_enqueue_write_lock(repo: Repository) -> None:
    other = Repository(repo._engine)
    payloads: list[dict[str, object]] = [{"actor_id": i} for i in range(101)]
    first, second = await asyncio.gather(
        repo.create_tasks(TaskType.ACTOR_SCRAPE, payloads),
        other.create_tasks(TaskType.ACTOR_SCRAPE, payloads),
    )
    assert [task.id for task in first] == [task.id for task in second]
    assert await repo.count_tasks() == len(payloads)


@pytest.mark.asyncio(loop_scope="function")
async def test_followup_batch_scale(repo: Repository) -> None:
    """一次完成事务派生大量后继: 数量 / 顺序 / 边都对, 且语句数不随后继数量增长."""
    count = _SCALE_ROWS
    parent = await repo.create_task(TaskType.REFRESH, {"library_id": 1})
    assert parent.id is not None
    parent_id = parent.id
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == parent_id
    followups: list[tuple[str, TaskType, dict[str, object], int]] = [
        (f"actor-scrape:{i}", TaskType.ACTOR_SCRAPE, {"actor_id": i}, -1) for i in range(count)
    ]

    with _capture_statements(repo) as captured:
        children = await repo.complete_task_with_followups(parent_id, {}, followups)

    assert len(children) == count
    assert [child.payload["actor_id"] for child in children] == list(range(count))
    ids = [child.id for child in children if child.id is not None]
    assert len(ids) == count
    assert len(set(ids)) == count
    # 插入顺序即出边顺序: TaskLink 列表按边 id 排序时须回到同一批子任务.
    assert ids == sorted(ids)
    assert {child.root_task_id for child in children} == {parent_id}
    assert {child.status for child in children} == {TaskStatus.QUEUED}

    links = await repo.list_task_links(parent_task_id=parent_id)
    assert [link.key for link in links] == [key for key, _task_type, _payload, _priority in followups]
    assert [link.child_task_id for link in links] == ids
    assert await repo.count_tasks(task_types=[TaskType.ACTOR_SCRAPE]) == count

    # 旧路径每个后继约 4 条语句; 批量化后语句数与后继数量无关.
    assert len(captured.items) < count // 2


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("payloads", "rows"),
    [
        ([{"actor_id": 5}] * 3, 1),
        ([{"actor_id": 5}, {"actor_id": 6}, {"actor_id": 5}], 2),
        ([{"actor_id": "5"}, {"actor_id": 5}], 2),
        ([{"actor_id": True}, {"actor_id": 1}], 2),
        ([{"actor_id": 1.0}, {"actor_id": 1}], 2),
        ([{}, {"actor_id": None}], 2),
    ],
    ids=["同键一条", "两个键", "字符串不互斥", "布尔不互斥", "浮点不互斥", "无键不互斥"],
)
async def test_create_tasks_exclusive_reuse(repo: Repository, payloads: list[dict[str, object]], rows: int) -> None:
    """批内互斥: 同一个 actor_id 只建一行, 返回值与输入同序且共享同一行."""
    created = await repo.create_tasks(TaskType.ACTOR_SCRAPE, payloads)
    assert len(created) == len(payloads)
    assert len({task.id for task in created}) == rows
    assert await repo.count_tasks(task_types=[TaskType.ACTOR_SCRAPE]) == rows


@pytest.mark.asyncio(loop_scope="function")
async def test_create_tasks_reuses_existing_active_rows(repo: Repository) -> None:
    """已有 queued / running 行按 actor_id 复用, 终态行不复用."""
    parent = await repo.create_task(TaskType.REFRESH, {"library_id": 1})
    assert parent.id is not None
    running = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 12})
    claimed_parent = await repo.claim_next_task()
    assert claimed_parent is not None and claimed_parent.id == parent.id
    claimed_actor = await repo.claim_next_task()
    assert claimed_actor is not None and claimed_actor.id == running.id
    queued = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 11})
    terminal = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 13})
    assert terminal.id is not None
    assert await repo.fail_task(terminal.id, error="boom") is True

    created = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 11}, {"actor_id": 12}, {"actor_id": 13}])
    assert [task.id for task in created][:2] == [queued.id, running.id]
    assert created[2].id not in {queued.id, running.id, terminal.id}
    assert await repo.count_tasks(task_types=[TaskType.ACTOR_SCRAPE]) == 4


@pytest.mark.asyncio(loop_scope="function")
async def test_plain_actor_scrape_upgrades_queued_check_only_task(repo: Repository) -> None:
    """(fork) 排队中的月度核对 (only_changed) 被普通刮削请求复用时, 载荷换成新请求的 (去掉 only_changed); 反方向不降级."""
    check = await repo.create_task(
        TaskType.ACTOR_SCRAPE, {"actor_id": 21, "use_cache": ["metadata", "trans"], "only_changed": True}
    )
    [full] = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 21, "use_cache": []}])
    assert full.id == check.id
    stored = await repo.get_task(check.id or 0)
    assert stored is not None
    assert stored.payload == {"actor_id": 21, "use_cache": []}

    # 反方向: 排队中的完整任务不会被核对请求改成核对模式.
    [again] = await repo.create_tasks(
        TaskType.ACTOR_SCRAPE, [{"actor_id": 21, "use_cache": ["metadata"], "only_changed": True}]
    )
    assert again.id == check.id
    stored = await repo.get_task(check.id or 0)
    assert stored is not None
    assert stored.payload == {"actor_id": 21, "use_cache": []}


@pytest.mark.asyncio(loop_scope="function")
async def test_manual_actor_scrape_replaces_queued_deferred_followup(repo: Repository) -> None:
    """(fork) 排队中的 javdb 补抓 (no_defer) 被手动重刮复用时, 载荷换成新请求的、优先级取较大者; 反方向不改."""
    followup = await repo.create_task(
        TaskType.ACTOR_SCRAPE, {"actor_id": 31, "use_cache": ["metadata", "trans"], "no_defer": True}, priority=-2
    )
    [manual] = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 31, "use_cache": []}], priority=0)
    assert manual.id == followup.id
    stored = await repo.get_task(followup.id or 0)
    assert stored is not None
    assert stored.payload == {"actor_id": 31, "use_cache": []}
    assert stored.priority == 0

    # 反方向: 排队中的完整任务不会被补抓请求改回 no_defer, 优先级也不被拉低.
    [again] = await repo.create_tasks(
        TaskType.ACTOR_SCRAPE, [{"actor_id": 31, "use_cache": ["metadata"], "no_defer": True}], priority=-2
    )
    assert again.id == followup.id
    stored = await repo.get_task(followup.id or 0)
    assert stored is not None
    assert stored.payload == {"actor_id": 31, "use_cache": []}
    assert stored.priority == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_followups_reuse_active_rows_and_link_them(repo: Repository) -> None:
    """后继命中活跃行时直接建边, 不另建行; 批内同键复用同一行; 裸行被收进本次链."""
    parent = await repo.create_task(TaskType.REFRESH, {"library_id": 1})
    assert parent.id is not None
    running = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 8})
    claimed_parent = await repo.claim_next_task()
    assert claimed_parent is not None and claimed_parent.id == parent.id
    claimed_actor = await repo.claim_next_task()
    assert claimed_actor is not None and claimed_actor.id == running.id
    queued = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 7})

    followups: list[tuple[str, TaskType, dict[str, object], int]] = [
        ("actor:7", TaskType.ACTOR_SCRAPE, {"actor_id": 7}, -1),
        ("actor:8", TaskType.ACTOR_SCRAPE, {"actor_id": 8}, -1),
        ("actor:9", TaskType.ACTOR_SCRAPE, {"actor_id": 9}, -1),
        ("actor:9-again", TaskType.ACTOR_SCRAPE, {"actor_id": 9}, -1),
        ("scrape", TaskType.SCRAPE, {"number": "A"}, 0),
    ]
    children = await repo.complete_task_with_followups(parent.id, {}, followups)

    assert [child.payload for child in children] == [
        {"actor_id": 7},
        {"actor_id": 8},
        {"actor_id": 9},
        {"actor_id": 9},
        {"number": "A"},
    ]
    assert queued.id is not None and running.id is not None
    assert children[0].id == queued.id
    assert children[1].id == running.id
    assert children[2].id == children[3].id
    assert children[2].id not in {queued.id, running.id}
    queued_id, running_id = queued.id, running.id
    assert queued_id is not None and running_id is not None
    for reused_id in (queued_id, running_id):
        reused = await repo.get_task(reused_id)
        assert reused is not None and reused.root_task_id == parent.id
    assert await repo.count_tasks(task_types=[TaskType.ACTOR_SCRAPE]) == 3

    links = await repo.list_task_links(parent_task_id=parent.id)
    assert [link.key for link in links] == [key for key, _task_type, _payload, _priority in followups]
    assert len(links) == len(followups)


@pytest.mark.asyncio(loop_scope="function")
async def test_concurrent_completion_shares_followup_batch(repo: Repository) -> None:
    """两个父任务并发派生同一批 actor: 每个 actor 只建一行, 两边都建边."""
    a = await repo.create_task(TaskType.SCRAPE, {"number": "A"})
    b = await repo.create_task(TaskType.SCRAPE, {"number": "B"})
    assert a.id is not None and b.id is not None
    assert await repo.claim_next_task() is not None
    assert await repo.claim_next_task() is not None
    followups: list[tuple[str, TaskType, dict[str, object], int]] = [
        (f"actor:{i}", TaskType.ACTOR_SCRAPE, {"actor_id": i}, -1) for i in range(1_000)
    ]

    results = await asyncio.gather(
        repo.complete_task_with_followups(a.id, {}, followups),
        repo.complete_task_with_followups(b.id, {}, followups),
    )

    assert len(results[0]) == len(results[1]) == len(followups)
    assert [task.id for task in results[0]] == [task.id for task in results[1]]
    assert await repo.count_tasks(task_types=[TaskType.ACTOR_SCRAPE]) == len(followups)
    assert len(await repo.list_task_links(parent_task_id=a.id)) == len(followups)
    assert len(await repo.list_task_links(parent_task_id=b.id)) == len(followups)


@pytest.mark.asyncio(loop_scope="function")
async def test_create_tasks_reuses_active_batch_at_scale(repo: Repository) -> None:
    """万级活跃行上再入队同一批: 互斥键只查一次, 不按 payload 重扫活跃集."""
    payloads: list[dict[str, object]] = [{"actor_id": i} for i in range(_SCALE_ROWS)]
    first = await repo.create_tasks(TaskType.ACTOR_SCRAPE, payloads, priority=-1)
    assert len(first) == len(payloads)

    with _capture_statements(repo) as captured:
        again = await repo.create_tasks(TaskType.ACTOR_SCRAPE, payloads, priority=-1)

    assert [task.id for task in again] == [task.id for task in first]
    assert await repo.count_tasks(task_types=[TaskType.ACTOR_SCRAPE]) == len(payloads)
    assert len(captured.items) < len(payloads) // 2


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_tasks_batches_clones(repo: Repository) -> None:
    """批量重试一批提交: 克隆为无根裸任务, 行数与顺序都对."""
    originals = await repo.create_tasks(TaskType.SCRAPE, [{"number": f"N-{i}"} for i in range(1_000)])
    original_ids = {task.id for task in originals}
    assert await repo.fail_queued_tasks(error="boom") == len(originals)

    with _capture_statements(repo) as captured:
        clones = await repo.retry_tasks(originals)

    assert [clone.payload for clone in clones] == [task.payload for task in originals]
    assert len({clone.id for clone in clones}) == len(originals)
    assert {clone.id for clone in clones}.isdisjoint(original_ids)
    assert {clone.root_task_id for clone in clones} == {None}
    assert await repo.count_tasks(task_types=[TaskType.SCRAPE]) == 2 * len(originals)
    assert len(captured.items) < len(originals) // 2


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_reuses_active_exclusive_row(repo: Repository) -> None:
    """重试同样走互斥: 已有活跃行时复用, 批内同键去重后只剩一行."""
    first = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 3})
    assert first.id is not None
    assert await repo.fail_task(first.id, error="boom") is True
    second = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 3})
    assert second.id is not None
    assert await repo.fail_task(second.id, error="boom") is True
    active = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 3})
    assert active.id is not None

    clones = await repo.retry_tasks([first, second])

    assert [clone.id for clone in clones] == [active.id]
    # 两个失败行仍是终态行, 不因重试而消失.
    assert await repo.count_tasks(task_types=[TaskType.ACTOR_SCRAPE]) == 3


@pytest.mark.asyncio(loop_scope="function")
async def test_queued_scrape_tasks_for_files_filters_in_sql(repo: Repository) -> None:
    """只取这几个文件的 QUEUED 刮削任务; 过滤写在 SQL 里, 不把全部排队行连载荷读出来再挑."""
    from amane.handlers.models import ScrapePayload

    submitted = await repo.submit_scrape_tasks(
        [ScrapePayload(number=f"ABC-{i:03d}", media_file_id=i) for i in (1, 2, 3)]
        + [ScrapePayload(number="NOFILE-001")]
    )
    by_file = {task.payload.get("media_file_id"): task for task, _ in submitted}
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == by_file[1].id
    [(again, overwritten)] = await repo.submit_scrape_tasks([ScrapePayload(number="ABC-001", media_file_id=1)])
    assert not overwritten

    with _capture_statements(repo) as captured:
        found = await repo.queued_scrape_tasks_for_files([1, 2])

    assert [task.id for task in found] == sorted([again.id or 0, by_file[2].id or 0])
    assert all(task.status is TaskStatus.QUEUED and task.type is TaskType.SCRAPE for task in found)
    assert len(captured.items) == 1
    assert "json_extract" in captured.items[0] and " IN " in captured.items[0].upper()
    assert await repo.queued_scrape_tasks_for_files([]) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_full_rescrape_is_not_absorbed_by_a_running_site_followup(repo: Repository) -> None:
    """Q229 复审 3: 在跑的是只补抓部分站的跟进任务时, 用户的完整重刮另排一条, 且两条不同时跑; 完整的在跑则照常复用."""
    followup = await repo.create_task(
        TaskType.ACTOR_SCRAPE, {"actor_id": 41, "no_defer": True, "only_sites": ["javdb"]}, priority=-2
    )
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == followup.id
    [manual] = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 41, "use_cache": []}], priority=0)
    assert manual.id != followup.id
    assert manual.payload == {"actor_id": 41, "use_cache": []}
    # 同一演员的完整行在跑 + 跟进任务排队: 不同时跑 (串行键), 跟进请求复用到那条完整行
    assert await repo.claim_next_task() is None  # 完整行排队中, 但同演员的跟进行还在跑
    [again] = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 41, "use_cache": []}], priority=0)
    assert again.id == manual.id  # 完整请求之间照常合并
    # 排队中的补抓被完整请求替换 (含 only_sites 的补抓)
    queued = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 42, "only_sites": ["javdb"]}, priority=-2)
    [full] = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 42}], priority=0)
    assert full.id == queued.id
    stored = await repo.get_task(queued.id or 0)
    assert stored is not None and "only_sites" not in stored.payload


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    "existing_payload",
    [
        {"actor_id": 51, "only_changed": True},
        {"actor_id": 51, "no_defer": True},
        {"actor_id": 51, "use_cache": []},
    ],
)
async def test_offline_recompute_does_not_downgrade_queued_online_task(
    repo: Repository, existing_payload: dict[str, object]
) -> None:
    """B2: 新来的离线重算 (offline) 只复用排队中的联网任务, 不改它的载荷 (月度核对 / javdb 补抓 / 站点重试 / 完整刮削都照常联网)."""
    queued = await repo.create_task(TaskType.ACTOR_SCRAPE, dict(existing_payload), priority=-2)
    [again] = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 51, "offline": True}], priority=-1)
    assert again.id == queued.id
    stored = await repo.get_task(queued.id or 0)
    assert stored is not None
    assert stored.payload == existing_payload
    assert stored.priority == -1  # 优先级取两者较大的


@pytest.mark.asyncio(loop_scope="function")
async def test_offline_recompute_does_not_wait_for_a_queued_site_backfill(repo: Repository) -> None:
    """(fork) 点名站的补抓排着时, 离线重算另排一条; 再来的重算复用排着的重算, 不越排越多."""
    backfill = {"actor_id": 51, "only_sites": ["javdb"]}
    queued = await repo.create_task(TaskType.ACTOR_SCRAPE, dict(backfill), priority=-4)
    [offline] = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 51, "offline": True}], priority=-3)
    assert offline.id != queued.id
    [again] = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 51, "offline": True}], priority=-3)
    assert again.id == offline.id
    stored = await repo.get_task(queued.id or 0)
    assert stored is not None and stored.payload == backfill and stored.priority == -4


@pytest.mark.asyncio(loop_scope="function")
async def test_merged_scrape_submission_takes_the_higher_priority(repo: Repository) -> None:
    from amane.handlers.models import ScrapePayload

    queued = await repo.create_task(TaskType.SCRAPE, {"number": "TEST-001", "media_file_id": 1}, priority=-4)
    [(task, overwritten)] = await repo.submit_scrape_tasks([ScrapePayload(number="TEST-001", media_file_id=1)])
    assert overwritten and task.id == queued.id and task.priority == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_online_scrape_replaces_queued_offline_task(repo: Repository) -> None:
    """B2: 排队中的离线重算被要联网的请求复用时, 载荷换成新请求的 (保持原行为); 两个离线请求互相复用."""
    queued = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 52, "offline": True}, priority=-2)
    [dup] = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 52, "offline": True}], priority=-2)
    assert dup.id == queued.id
    [full] = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 52, "use_cache": []}], priority=0)
    assert full.id == queued.id
    stored = await repo.get_task(queued.id or 0)
    assert stored is not None
    assert stored.payload == {"actor_id": 52, "use_cache": []}
    assert stored.priority == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_site_followup_is_queued_beside_an_offline_recompute(repo: Repository) -> None:
    """点名站的补抓不顶替排队中的离线重算, 也不重复排; 两条先后运行, 完整刮削只换掉补抓那条."""
    offline = {"actor_id": 54, "offline": True, "recheck": 1}
    recompute = await repo.create_task(TaskType.ACTOR_SCRAPE, dict(offline), priority=-3)
    followups = [
        await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 54, "only_sites": [site]}, priority=-2)
        for site in ("javdb", "av_league")
    ]
    assert followups[0].id == followups[1].id != recompute.id
    kept = await repo.get_task(recompute.id or 0)
    assert kept is not None and (kept.payload, kept.priority) == (offline, -3)
    merged = await repo.get_task(followups[0].id or 0)
    assert merged is not None and merged.payload["only_sites"] == ["javdb", "av_league"]
    [full] = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 54}], priority=0)
    assert full.id == merged.id
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == full.id
    assert await repo.claim_next_task() is None  # 同一演员的两条不同时运行
    assert await repo.complete_task(full.id or 0, result={}) is True
    last = await repo.claim_next_task()
    assert last is not None and last.id == recompute.id


@pytest.mark.asyncio(loop_scope="function")
async def test_online_scrape_is_not_absorbed_by_a_running_offline_task(repo: Repository) -> None:
    """B2: 在跑的是离线重算时, 要联网的完整刮削另排一条; 新来的离线请求则复用在跑的那条."""
    running = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 53, "offline": True}, priority=-2)
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == running.id
    [same] = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 53, "offline": True}], priority=-2)
    assert same.id == running.id
    [full] = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 53, "use_cache": []}], priority=0)
    assert full.id != running.id
    assert full.payload == {"actor_id": 53, "use_cache": []}


@pytest.mark.asyncio(loop_scope="function")
async def test_reparse_request_survives_merging_with_online_scrapes(repo: Repository) -> None:
    """(fork) 离线重算要先重解析的站: 不论和要联网的刮削谁先排、并到哪一条上都不丢."""
    offline = {"offline": True, "reparse_sites": ["sougouwiki"], "refetch_sites": ["sougouwiki"]}
    wanted = {"reparse_sites": ["sougouwiki"], "refetch_sites": ["sougouwiki"]}
    first = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 61, **offline}, priority=-2)
    [full] = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 61, "use_cache": []}], priority=0)
    assert full.id == first.id
    stored = await repo.get_task(first.id or 0)
    assert stored is not None
    assert stored.payload == {"actor_id": 61, "use_cache": [], **wanted}

    queued = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 62, "use_cache": []}, priority=0)
    [again] = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 62, **offline}], priority=-2)
    assert again.id == queued.id
    stored = await repo.get_task(queued.id or 0)
    assert stored is not None
    assert stored.payload == {"actor_id": 62, "use_cache": [], **wanted}


@pytest.mark.asyncio(loop_scope="function")
async def test_reparse_request_is_not_absorbed_by_a_running_task(repo: Repository) -> None:
    """(fork) 在跑的那条没带这个重解析要求 (载荷已读走): 另排一条."""
    running = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 63, "use_cache": []}, priority=0)
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == running.id
    payload = {"actor_id": 63, "offline": True, "reparse_sites": ["sougouwiki"]}
    [rerun] = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [payload], priority=-2)
    assert rerun.id != running.id
    assert rerun.payload == payload


@pytest.mark.asyncio(loop_scope="function")
async def test_running_and_queued_rows_pick_queued_deterministically(repo: Repository) -> None:
    """问题 13: 同一演员既有在跑 (RUNNING) 又有排队 (QUEUED) 的行时, 新请求确定地复用排队的那条."""
    running = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 55, "only_sites": ["javdb"]}, priority=-2)
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == running.id
    [queued] = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 55, "use_cache": []}], priority=0)
    assert queued.id != running.id
    for _ in range(3):
        [again] = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 55}], priority=0)
        assert again.id == queued.id
    [offline] = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 55, "offline": True}], priority=0)
    assert offline.id == queued.id


@pytest.mark.asyncio(loop_scope="function")
async def test_recheck_misses_survives_merging(repo: Repository) -> None:
    """(fork) 手动重刮的 recheck_misses: 排队中取「或」, 换载荷时不丢."""
    queued = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 61, "recheck_misses": True})
    [again] = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 61}])
    assert again.id == queued.id
    stored = await repo.get_task(queued.id or 0)
    assert stored is not None and stored.payload["recheck_misses"] is True

    check = await repo.create_task(
        TaskType.ACTOR_SCRAPE, {"actor_id": 62, "only_changed": True, "recheck_misses": True}
    )
    [manual] = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 62}])
    assert manual.id == check.id
    stored = await repo.get_task(check.id or 0)
    assert stored is not None and stored.payload == {"actor_id": 62, "recheck_misses": True}


@pytest.mark.asyncio(loop_scope="function")
async def test_manual_rescrape_merging_into_a_queued_task_sets_recheck_and_resume_since(repo: Repository) -> None:
    """(fork) 反方向: 自动任务在排队, 手动重刮并进来; 新增点名站同样记沿用起点, 之后换载荷不丢."""
    auto = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 64})
    [manual] = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 64, "recheck_misses": True}])
    assert manual.id == auto.id
    stored = await repo.get_task(auto.id or 0)
    assert stored is not None and stored.payload["recheck_misses"] is True
    assert stored.payload["resume_since"]

    check = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 65, "only_changed": True})
    await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 65, "only_sites": ["x"], "refresh_sites": ["x"]}])
    stored = await repo.get_task(check.id or 0)
    assert stored is not None
    since = stored.payload["resume_since"]
    await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 65}])
    stored = await repo.get_task(check.id or 0)
    assert stored is not None and stored.payload["resume_since"] == since
    assert "only_changed" not in stored.payload


@pytest.mark.asyncio(loop_scope="function")
async def test_recheck_misses_is_queued_beside_a_running_task(repo: Repository) -> None:
    running = await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 63})
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == running.id
    [manual] = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [{"actor_id": 63, "recheck_misses": True}])
    assert manual.id != running.id
