"""(fork) 写锁里复核读到的状态、写事务里不等文件系统、全角番号两边同一种折法、大批 id 分批绑定."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import event, update
from sqlmodel import select

from amane.db.cloud115_models import Cloud115File
from amane.db.models import (
    Actor,
    DiscardPack,
    ImageReview,
    ImageReviewKind,
    ImageReviewResolution,
    ImageReviewStatus,
    Metadata,
    TaskGroup,
    TaskGroupKind,
    TaskGroupStatus,
    TaskType,
)
from amane.db.repos import ImageFinding, ImageReviewChanged, post_batch_dedup
from amane.db.repos import undo as undo_repo
from amane.db.repos.ownership import owned_by_number
from amane.db.repos.series_actor_hints import _film_listings
from amane.db.undo_models import UndoRecord
from amane.handlers.models import ScrapePayload

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

#: 超过下面固定的绑定变量上限
_MANY = list(range(1, 40_001))
_VARIABLE_LIMIT = 999
_WIDE = "ＡＢＣ-123"


async def _add(repo: Repository, *rows: Any) -> None:
    async with repo._write_session() as session:
        session.add_all(rows)
        await session.commit()


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda r: r.rejudge_rows("image_reviews", ids=_MANY, metadata_ids=_MANY), id="重审取行"),
        pytest.param(lambda r: r.list_organize_history_by_ids(_MANY), id="整理记录"),
        pytest.param(lambda r: r.mark_organize_history_cleaned(_MANY, batch=None), id="整理记录清除"),
        pytest.param(lambda r: r.list_backfill_metadata(0, 10, _MANY), id="来源回填"),
        pytest.param(lambda r: r.fail_queued_tasks(error="x", task_ids=_MANY), id="取消任务"),
        pytest.param(lambda r: r.groups_with_tasks(_MANY), id="任务组"),
        pytest.param(lambda r: r.retire_discard_packs(_MANY), id="弃置包退役"),
        pytest.param(lambda r: r.list_media_files(metadata_ids=_MANY), id="媒体按影片"),
        pytest.param(lambda r: r.list_media_files(ids=[1], metadata_ids=_MANY), id="媒体按两种编号"),
        pytest.param(lambda r: r.count_media_by_metadata_ids(_MANY), id="媒体计数"),
    ],
)
async def test_more_ids_than_sqlite_can_bind(repo: Repository, call: Callable[[Repository], Awaitable[object]]) -> None:
    def cap(dbapi_conn: Any, *_: Any) -> None:  # 上限随 SQLite 编译参数不同, 固定下来
        dbapi_conn.run_async(
            lambda conn: conn._execute(conn._conn.setlimit, sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, _VARIABLE_LIMIT)
        )

    event.listen(repo._engine.sync_engine, "checkout", cap)
    try:
        assert not await call(repo)
    finally:
        event.remove(repo._engine.sync_engine, "checkout", cap)


async def test_fullwidth_numbers_fold_the_same_on_both_sides(repo: Repository) -> None:
    await repo.upsert_metadata(_WIDE)
    await _add(
        repo,
        Cloud115File(
            id="1", parent_id="0", is_dir=False, name="a.mp4", path="/a.mp4", category="video", match_key="ａｂｃ123"
        ),
        Actor(name="甲", raw={"minnano": {"film_numbers": [_WIDE]}}),
    )
    async with repo._session() as session:
        assert await owned_by_number(session, "ａｂｃ123")
        assert [item.number for item in await _film_listings(session, [_WIDE])] == [_WIDE]
    payload = ScrapePayload(number=_WIDE)
    await repo.create_task(TaskType.SCRAPE, payload)
    assert await repo.submit_redo_scrapes([payload], lambda _: True) == [None]


async def test_stale_verdict_does_not_drop_the_pending_marker(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    group = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT, "", {})
    assert group.id is not None
    await repo.create_tasks(TaskType.SCRAPE, [ScrapePayload(number="A-1")], group_id=group.id)
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id is not None
    await repo.complete_task(claimed.id, {})
    await repo.create_task(TaskType.SCRAPE, ScrapePayload(number="B-1"))  # 全局还有刮削: 现在是「推迟」
    await repo._mark_post_dedup_pending(group.id)
    real = post_batch_dedup._verdict
    seen: list[int] = []

    async def stale_first(session: Any, *args: Any) -> Any:
        verdict, row = await real(session, *args)
        if not seen:  # 只读那一次读到的是「不满足」, 之后状态变了
            seen.append(1)
            return post_batch_dedup._Verdict(False), row
        return verdict, row

    monkeypatch.setattr(post_batch_dedup, "_verdict", stale_first)
    await repo.queue_post_batch_dedup(group.id, 1, [])
    assert await repo.pending_post_dedup_groups() == [group.id]


async def test_healing_group_status_rechecks_the_tasks(repo: Repository) -> None:
    group = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT, "", {})
    assert group.id is not None
    await repo.create_tasks(TaskType.SCRAPE, [ScrapePayload(number="A-1")], group_id=group.id)
    await repo._heal_group_status({group.id: False})  # 读的时候还没有这条任务
    async with repo._session() as session:
        row = await session.get(TaskGroup, group.id)
        assert row is not None and row.status == TaskGroupStatus.ACTIVE


async def test_release_gate_reads_unresolved_items_under_the_write_lock(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    locked: list[bool] = []

    async def items(*_: Any) -> dict[int, list[Any]]:
        locked.append(repo._write_lock.locked())
        return {}

    monkeypatch.setattr(repo, "unresolved_items", items)
    assert await repo.release_organize_gate([1], None) == ([], [1])
    assert locked == [True]


def _watch_disk(repo: Repository, monkeypatch: pytest.MonkeyPatch, target: Path) -> list[tuple[bool, bool]]:
    """对 ``target`` 的每次查盘记下 (写锁是否占着, 是否在事件循环线程上)."""
    seen: list[tuple[bool, bool]] = []
    loop_thread = threading.current_thread()
    real_is_file, real_stat = Path.is_file, Path.stat

    def note(path: Path) -> None:
        if str(path) == str(target):
            seen.append((repo._write_lock.locked(), threading.current_thread() is loop_thread))

    def is_file(path: Path, *args: Any, **kwargs: Any) -> bool:
        note(path)
        return real_is_file(path, *args, **kwargs)

    def stat(path: Path, *args: Any, **kwargs: Any) -> Any:
        note(path)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "is_file", is_file)
    monkeypatch.setattr(Path, "stat", stat)
    return seen


async def test_pack_sync_checks_files_outside_the_write_lock(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "x.rar"
    await _add(repo, DiscardPack(number="A-1", kind="video", path=str(missing), state="writing"))
    seen = _watch_disk(repo, monkeypatch, missing)
    await repo.sync_discard_packs()
    assert seen and not any(locked or on_loop for locked, on_loop in seen)
    async with repo._session() as session:
        assert (await session.exec(select(DiscardPack))).all() == []


async def test_keeping_cache_files_waits_for_the_disk_outside_the_write_lock(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cached = tmp_path / "cache" / "a.jpg"
    cached.parent.mkdir()
    cached.write_bytes(b"1234")
    checkpoints: list[bool] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        if "wal_checkpoint" in statement:
            checkpoints.append(repo._write_lock.locked())

    seen = _watch_disk(repo, monkeypatch, cached)
    event.listen(repo._engine.sync_engine, "before_cursor_execute", record)
    try:
        assert await repo.keep_resource_files(data_dir=tmp_path, urls=[], files=[cached], title="t", batch=None) == []
    finally:
        event.remove(repo._engine.sync_engine, "before_cursor_execute", record)
    assert seen and not any(on_loop for _locked, on_loop in seen)
    assert checkpoints == [False]
    assert not cached.exists()
    async with repo._session() as session:
        assert [r.bytes >= 4 for r in (await session.exec(select(UndoRecord))).all()] == [True]


async def test_translation_backup_runs_outside_the_write_lock(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "translations.db"
    with closing(sqlite3.connect(source)) as db:
        db.execute("CREATE TABLE t (a)")
        db.commit()
    real = undo_repo.backup_translations
    locked: list[bool] = []

    def backup(src: Path, target: Path) -> int:
        locked.append(repo._write_lock.locked())
        return real(src, target)

    monkeypatch.setattr(undo_repo, "backup_translations", backup)
    await repo.record_translation_clear(source)
    assert locked == [False]
    kept = list((tmp_path).glob("**/undo/**/*.db"))
    assert len(kept) == 1


async def _image_states(
    repo: Repository,
) -> dict[ImageReviewKind, tuple[ImageReviewStatus, ImageReviewResolution | None]]:
    rows, _ = await repo.page_image_reviews()
    return {row.review.kind: (row.review.status, row.review.resolution) for row in rows}


def _finding(kind: ImageReviewKind, *urls: str) -> ImageFinding:
    return ImageFinding(kind, "r", [{"url": u, "site": "s", "role": "primary"} for u in urls])


async def test_reopening_a_cover_review_leaves_later_decisions_alone(repo: Repository) -> None:
    low, mismatch = ImageReviewKind.LOW_RESOLUTION, ImageReviewKind.COVER_MISMATCH
    meta = await repo.upsert_metadata("IMG-001")
    assert meta.id is not None
    await repo.replace_image_reviews(
        meta.id, [_finding(low, "a"), _finding(mismatch, "a", "b")], checked=[low, mismatch]
    )
    rows, _ = await repo.page_image_reviews()
    ids = {row.review.kind: row.review.id or 0 for row in rows}
    await repo.claim_image_review(ids[low], "a")
    await repo.finish_image_review(ids[low])  # 另一条随之结案
    await repo.replace_image_reviews(meta.id, [_finding(mismatch, "a", "c")], checked=[mismatch])  # 重刮重开
    await repo.settle_image_review(ids[mismatch], ImageReviewResolution.KEPT)  # 用户另行结案
    await repo.reopen_image_review(ids[low])
    assert await _image_states(repo) == {
        low: (ImageReviewStatus.PENDING, None),
        mismatch: (ImageReviewStatus.RESOLVED, ImageReviewResolution.KEPT),
    }
    # 已经退回待审的行, 迟到的结案不算数
    with pytest.raises(ImageReviewChanged):
        await repo.finish_image_review(ids[low])
    assert (await _image_states(repo))[low] == (ImageReviewStatus.PENDING, None)


async def test_healing_group_status_back_to_active(repo: Repository) -> None:
    group = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT, "", {})
    assert group.id is not None
    await repo.create_tasks(TaskType.SCRAPE, [ScrapePayload(number="A-1")], group_id=group.id)
    async with repo._write_session() as session:
        await session.exec(update(TaskGroup).values(status=TaskGroupStatus.FINISHED))
        await session.commit()
    await repo._heal_group_status({group.id: True})
    async with repo._session() as session:
        row = await session.get(TaskGroup, group.id)
        assert row is not None and row.status == TaskGroupStatus.ACTIVE


async def test_backfill_page_spans_several_batches(repo: Repository) -> None:
    films = [Metadata(number=f"BF-{i:04}") for i in range(1200)]
    await _add(repo, *films)
    async with repo._session() as session:
        ids = sorted(i for i in (await session.exec(select(Metadata.id))).all() if i is not None)
    wanted = [i for i in ids[::-1] if i % 2 == 0]
    after = ids[10]
    rows = await repo.list_backfill_metadata(after, 550, wanted)
    assert [r.id for r in rows] == sorted(i for i in wanted if i > after)[:550]


async def test_rejudge_rows_filters_across_batches(repo: Repository) -> None:
    films = [Metadata(number=f"RJ-{i:04}") for i in range(700)]
    await _add(repo, *films)
    async with repo._session() as session:
        films_ids = [i for i in (await session.exec(select(Metadata.id))).all() if i is not None]
    kind = ImageReviewKind.LOW_RESOLUTION
    await _add(repo, *[ImageReview(metadata_id=i, kind=kind, status=ImageReviewStatus.PENDING) for i in films_ids])
    async with repo._session() as session:
        rows = (await session.exec(select(ImageReview.id, ImageReview.metadata_id))).all()
    half = set(films_ids[::2])
    got = await repo.rejudge_rows("image_reviews", ids=[r[0] or 0 for r in rows][::-1], metadata_ids=list(half))
    assert [r.id for r in got] == sorted(i or 0 for i, film in rows if film in half)


@pytest.mark.parametrize("second_done", [True, False], ids=["锁里做完", "仍做不完"])
async def test_checkpoint_is_redone_under_the_write_lock(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, second_done: bool
) -> None:
    locked: list[bool] = []

    async def flush(_session: Any) -> bool:
        locked.append(repo._write_lock.locked())
        return second_done and len(locked) == 2

    monkeypatch.setattr(undo_repo, "_flush_to_disk", flush)
    await repo._make_durable()
    assert locked == [False, True]
