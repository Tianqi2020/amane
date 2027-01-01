"""(整批审查 必须改 6) 写媒体库只由用户发起: 自动入口的查重 / 合并 / 改名一律不排 ``NFO_FIELD_SYNC``, 只排定向的过期检查把 NFO 标成「需要重写」.

守两层: 载荷的 ``sync_nfo`` 默认不同步 (新的自动入口漏传也不会写媒体库); 源码里哪些文件会打开它、哪些文件直接排 ``NFO_FIELD_SYNC`` 是一张名单,
新加的不在名单里就失败.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

import amane
from amane.api.models.tasks import ActorDupMergeSubmission, ActorScrapeSubmission, FacetDedupSubmission
from amane.api.support.task_resolve import resolve_submission
from amane.config import FacetDedupConfig, HotSettings
from amane.db.models import Actor, FacetKind, Metadata, Studio, TaskStatus, TaskType
from amane.handlers.facet_dedup import FacetDedupHandler
from amane.handlers.facet_rule_rerun import plan_tasks
from amane.handlers.models import ActorDupMergePayload, ActorScrapePayload, FacetDedupPayload
from amane.library.outputs import OutputsStore, set_outputs
from amane.lineage.rule_changes_facet import PLANS
from amane.scheduler.post_batch_dedup import PostBatchDedup

if TYPE_CHECKING:
    from amane.db.repository import Repository

SRC = Path(amane.__file__).parent

USER_ENTRIES = {
    "agent/actor_ops.py": "用户在对话里让助手重刮演员",
    "api/routes/actor_trust.py": "用户撤销拆开演员, 把拆分时改过的 NFO 名字改回; 普通撤回批次不排",
    "api/models/tasks.py": "任务页提交的查重 / 站点 id 合并, 可在提交时关掉",
    "api/routes/actors.py": "演员页重刮、按当前规则重算",
    "api/routes/undo.py": "用户在修改记录里撤销「是同一人」, 退回演员资料后 NFO 跟着改回",
    "api/routes/localized_names.py": "名称页的「刷新维基名字」",
    "api/routes/tasks.py": "批量提交",
    "api/routes/unresolved_reviews.py": "审核页确认「就是这个演员」",
    "api/routes/facet_dedup_reviews.py": "审核页撤销合并, 查询参数",
    "api/support/task_resolve.py": "任务页提交的演员刮削",
    "db/repos/tasks.py": "刮一位演员牵连到别人的重核: 照传引起它的那条任务的值 (用户发起的才带)",
    "config/manager.py": "设置项 facet_dedup.sync_nfo 本身",
    "handlers/review_suggest.py": "用户批量确认建议",
}
DIRECT_SYNC = {
    "api/support/facet_sync.py": "分类页改名 / 合并",
    "handlers/nfo_follow.py": "唯一按「谁发起的」决定同步还是只标过期的地方",
    "handlers/nfo_tag_repair.py": "用户提交的 NFO 标签补救",
    "handlers/tag_translation.py": "用户提交的标签改译",
    "reviews/rejudge/facet_dedup.py": "重审时用户勾选了才排",
}


def _enabled(value: ast.expr) -> bool:
    """``sync_nfo`` 的取值是不是自己打开的: 照传别处的 ``x.sync_nfo`` 与 ``False`` 不算."""
    if isinstance(value, ast.Constant):
        return value.value is True
    if isinstance(value, ast.Attribute):
        return value.attr != "sync_nfo"
    if isinstance(value, ast.Name):
        return value.id != "sync_nfo"
    if isinstance(value, ast.Call):  # Field(default=True, ...)
        return any(k.arg == "default" and _enabled(k.value) for k in value.keywords)
    return True


def _scan() -> tuple[set[str], set[str]]:
    enabling: set[str] = set()
    direct: set[str] = set()
    for path in SRC.rglob("*.py"):
        rel = path.relative_to(SRC).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                if any(k.arg == "sync_nfo" and _enabled(k.value) for k in node.keywords):
                    enabling.add(rel)
                name = node.func.attr if isinstance(node.func, ast.Attribute) else ""
                if name.startswith("create_") and any(
                    isinstance(a, ast.Attribute) and a.attr == "NFO_FIELD_SYNC" for a in node.args
                ):
                    direct.add(rel)
            elif isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values, strict=True):
                    if isinstance(key, ast.Constant) and key.value == "sync_nfo" and _enabled(value):
                        enabling.add(rel)
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id == "sync_nfo"
                and node.value is not None
                and _enabled(node.value)
            ):
                enabling.add(rel)
            elif isinstance(node, ast.arguments):
                defaults = [*zip(node.args[-len(node.defaults) or len(node.args) :], node.defaults, strict=False)]
                defaults += [(a, d) for a, d in zip(node.kwonlyargs, node.kw_defaults, strict=True) if d is not None]
                if any(a.arg == "sync_nfo" and _enabled(d) for a, d in defaults):
                    enabling.add(rel)
    return enabling, direct


def test_only_listed_user_entries_turn_the_sync_on() -> None:
    enabling, direct = _scan()
    assert enabling == set(USER_ENTRIES), "新加的自动入口不许打开 sync_nfo; 新加的用户入口写进 USER_ENTRIES 并说明"
    assert direct == set(DIRECT_SYNC), "合并 / 改名后跟上 NFO 一律走 handlers/nfo_follow.py"


def test_payloads_default_to_not_touching_the_library() -> None:
    assert FacetDedupPayload(kind=FacetKind.SERIES).sync_nfo is False
    assert ActorDupMergePayload().sync_nfo is False
    assert ActorScrapePayload(actor_id=1).sync_nfo is False


def _automatic_payloads(repo: Repository) -> Iterator[tuple[TaskType, dict[str, object]]]:
    yield from PostBatchDedup(repo, HotSettings).wanted()
    for plan in PLANS:
        yield from plan_tasks(plan)


@pytest.mark.asyncio
async def test_automatic_dedup_payloads_never_ask_for_the_sync(repo: Repository) -> None:
    payloads = list(_automatic_payloads(repo))
    assert {t for t, _ in payloads} >= {TaskType.FACET_DEDUP, TaskType.ACTOR_DUP_MERGE}
    assert not [p for _, p in payloads if p.get("sync_nfo")]


@pytest.mark.asyncio
async def test_user_submissions_ask_for_the_sync_unless_turned_off(repo: Repository) -> None:
    async with repo._write_session() as session:
        actor = Actor(name="虚构演员")
        session.add(actor)
        await session.commit()
        await session.refresh(actor)
    assert actor.id is not None
    submissions = [
        FacetDedupSubmission(type="facet_dedup", kind=FacetKind.SERIES),
        ActorDupMergeSubmission(type="actor_dup_merge"),
        ActorScrapeSubmission(type="actor_scrape", actor_id=actor.id),
    ]
    for submission in submissions:
        _, payload = await resolve_submission(submission, repo)
        assert payload.model_dump()["sync_nfo"] is True
    _, off = await resolve_submission(
        FacetDedupSubmission(type="facet_dedup", kind=FacetKind.SERIES, sync_nfo=False), repo
    )
    assert "sync_nfo" not in off.model_dump()


@pytest.fixture
def outputs(tmp_path: Path) -> Iterator[OutputsStore]:
    from tests.scheduler.test_outputs_stale_auto import _make_store

    store = _make_store(tmp_path / "_data" / "outputs.db", with_nfo=False)
    previous = set_outputs(store)
    yield store
    set_outputs(previous)
    store.close()


def _record_nfo(store: OutputsStore, *metadata_ids: int) -> None:
    import sqlite3

    assert store.path is not None
    conn = sqlite3.connect(store.path)
    for i in metadata_ids:
        conn.execute(
            "INSERT INTO outputs (at, path, path_key, kind, action, code_version, metadata_id) "
            "VALUES ('t', ?, ?, 'nfo', 'create', 'v', ?)",
            (f"/lib/{i}.nfo", f"/lib/{i}.nfo", i),
        )
    conn.commit()
    conn.close()


async def _two_spellings(repo: Repository) -> list[int]:
    """只差全半角的两个片商 (直接造: 走写库入口会当场归一)."""
    async with repo._write_session() as session:
        films = [Metadata(number=f"AAA-{i}", studio=name) for i, name in enumerate(("甲社（甲）", "甲社(甲)"))]
        session.add_all([*(Studio(name=f.studio or "") for f in films), *films])
        await session.commit()
        for film in films:
            await session.refresh(film)
        return [f.id for f in films if f.id is not None]


@pytest.mark.asyncio
@pytest.mark.parametrize("user", [False, True])
async def test_automatic_merge_marks_the_nfo_stale_and_a_user_run_syncs_it(
    repo: Repository, outputs: OutputsStore, user: bool
) -> None:
    ids = await _two_spellings(repo)
    _record_nfo(outputs, *ids)
    hot = HotSettings(facet_dedup=FacetDedupConfig(sync_nfo=True))
    done = await FacetDedupHandler(repo, hot).handle(
        FacetDedupPayload(kind=FacetKind.STUDIO, deterministic_only=True, sync_nfo=user)
    )
    assert done.result is not None and done.result.auto_merged == 1
    syncs = await repo.find_tasks(task_types=[TaskType.NFO_FIELD_SYNC])
    checks = await repo.find_tasks(task_types=[TaskType.OUTPUTS_STALE_CHECK])
    if user:
        assert len(syncs) == 1 and not checks
    else:
        assert not syncs
        (check,) = checks
        changed = check.payload["metadata_ids"]
        assert changed and set(changed) <= set(ids) and check.priority == -1


@pytest.mark.asyncio
async def test_stale_checks_are_collected_into_one_queued_task(repo: Repository) -> None:
    """一次查重合并几十组: 并进同一条排队中的检查; 有在跑的也要另排 (它可能已经看过这些片)."""
    first = await repo.queue_outputs_stale_check([3, 1])
    again = await repo.queue_outputs_stale_check([2, 3])
    assert first is not None and again is not None and first.id == again.id
    assert again.payload["metadata_ids"] == [1, 2, 3]
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == first.id
    second = await repo.queue_outputs_stale_check([1])
    assert second is not None and second.id != first.id
    whole = await repo.queue_outputs_stale_check()
    assert whole is not None and whole.id == second.id and "metadata_ids" not in whole.payload  # 全部的盖过点名的
    assert await repo.queue_outputs_stale_check([9]) is None
    assert await repo.queue_outputs_stale_check() is None
    assert await repo.count_tasks(task_types=[TaskType.OUTPUTS_STALE_CHECK], statuses=[TaskStatus.QUEUED]) == 1


@pytest.mark.asyncio
async def test_a_user_rescrape_reusing_an_automatic_task_keeps_the_sync(repo: Repository) -> None:
    """用户重刮的演员已有自动任务在排队 (或反过来): 并成一条时按用户发起的算."""
    (auto,) = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [ActorScrapePayload(actor_id=1)])
    (merged,) = await repo.create_tasks(TaskType.ACTOR_SCRAPE, [ActorScrapePayload(actor_id=1, sync_nfo=True)])
    assert merged.id == auto.id and merged.payload["sync_nfo"] is True
    (kept,) = await repo.create_tasks(
        TaskType.ACTOR_SCRAPE, [ActorScrapePayload(actor_id=1, offline=True, no_organize=True)]
    )
    assert kept.id == auto.id and kept.payload["sync_nfo"] is True
