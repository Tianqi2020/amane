"""取消持库锁的操作时, 线程里的写盘停不下来: 必须等它做完才能把取消抛出去、放掉库锁.

做法一律相同: 让写盘线程停在半路, 取消调用方, 看锁是否还拿着; 放行后调用方才收到取消.
"""

import asyncio
import os
import threading
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from amane.api.models.test_mode import TestModeClearResiduesRequest, TestModeSeenRequest
from amane.api.routes import test_mode as test_mode_routes
from amane.config import HotSettings
from amane.handlers import (
    LibraryTaskLocks,
    TestModeUndoHandler,
    TestModeUndoPayload,
    duplicates,
    file_marks,
    legacy_cleanup,
    poster_upscale,
)
from amane.handlers import file as organize
from amane.handlers import test_mode as undo_handlers
from amane.library import RestoreItem, TrashBatch, TrashBatchKind, delete, fsops, outputs, trash, trash_janitor
from amane.library.journal import ChangeJournal, JournalEntry
from amane.media import movie_nfo, nfo_backup, nfo_marks
from amane.organize import worklog
from amane.parsing import parse_file_info

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _cancel_during_write(
    monkeypatch: pytest.MonkeyPatch,
    owner: object,
    name: str,
    work: Callable[[], Awaitable[object]],
    *,
    lock: asyncio.Lock | None = None,
    when: Callable[..., bool] | None = None,
) -> None:
    """``owner.name`` 是写盘线程里会走到的一步. ``lock`` 是被测代码自己拿的锁; 没给就由这里拿一把包住 ``work``."""
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    real = getattr(owner, name)

    def slow(*args: Any, **kwargs: Any) -> Any:
        if when is not None and not when(*args, **kwargs):
            return real(*args, **kwargs)
        entered.set()
        release.wait(5)
        try:
            return real(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(owner, name, slow)
    held_by = lock if lock is not None else asyncio.Lock()

    async def job() -> None:
        if lock is None:
            async with held_by:
                await work()
        else:
            await work()

    task = asyncio.create_task(job())
    assert await asyncio.to_thread(entered.wait, 5), "没有走到写盘那一步"
    task.cancel()
    await asyncio.sleep(0.05)
    held = held_by.locked()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert held, "线程还在写, 锁已经放掉"
    assert finished.is_set()


def _nfo_file_marks(root: Path) -> Awaitable[object]:
    return nfo_marks.patch_nfo_file_marks(
        root / "a.mp4",
        has_subtitle=False,
        definition_label=None,
        frame_rate_label=None,
        format3d=None,
        options=HotSettings().nfo,
    )


def _nfo_discard_mark(root: Path) -> Awaitable[object]:
    return nfo_marks.patch_nfo_discard_mark(root / "a.mp4", discarded=False, options=HotSettings().nfo)


def _nfo_rating(root: Path) -> Awaitable[object]:
    return nfo_marks.patch_nfo_rating(root / "a.mp4", rating=8.0, options=HotSettings().nfo)


def _marked_covers(root: Path) -> Awaitable[object]:
    info = parse_file_info("ABC-001.mp4")
    return file_marks._place_marked_covers(
        cast("Any", SimpleNamespace(thumb=root / "thumb.jpg", poster=root / "poster.jpg")),
        thumb_local=None,
        poster_local=None,
        existing=frozenset(),
        config=HotSettings(),
        file_info=info,
        content_type=info.content_type,
        watermark_dir=None,
        library_root=root,
        trash_batch=TrashBatch.start(TrashBatchKind.FILE_MARKS),
    )


def _upscaled_poster(root: Path) -> Awaitable[object]:
    info = parse_file_info("ABC-001.mp4")
    return poster_upscale._place_poster(
        root / "source.jpg",
        root / "poster.jpg",
        config=HotSettings(),
        file_info=info,
        content_type=info.content_type,
        watermark_dir=None,
        library_root=root,
        batch=TrashBatch.start(TrashBatchKind.FILE_MARKS),
        keep=False,
    )


def _nfo_restore(root: Path) -> Awaitable[object]:
    return nfo_backup.restore_nfo_backup(root / "a.mp4", library_root=root)


def _trash_restore(root: Path) -> Awaitable[object]:
    items = [RestoreItem(batch="batch", path="a.jpg")]
    return trash.restore_from_trash(root, items, TrashBatch.start(TrashBatchKind.RESTORE))


def _trash_expire(root: Path) -> Awaitable[object]:
    return trash_janitor.purge_expired(root, retention_days=1, max_bytes=0)


def _trash_purge(root: Path) -> Awaitable[object]:
    return trash_janitor.purge_batches(root, ["batch"], reason="测试")


def _delete_target(root: Path) -> Awaitable[object]:
    (root / "a").write_bytes(b"x")
    return delete.delete_target(root / "a", library_root=root)


def _prune_dirs(root: Path) -> Awaitable[object]:
    return delete.prune_empty_dirs([root / "a"], library_root=root)


def _movie_nfo_copy(root: Path) -> Awaitable[object]:
    return movie_nfo.ensure_movie_nfo(root / "a.mp4", trailer_pattern=None, library_root=root)


def _movie_nfo_remove(root: Path) -> Awaitable[object]:
    return movie_nfo.remove_movie_nfo(root, library_root=root, batch=TrashBatch.start(TrashBatchKind.DELETE))


def _worklog_row(root: Path) -> Awaitable[object]:
    return worklog._append_row(root, None, ["row"])


def _worklog_progress(root: Path) -> Awaitable[object]:
    return worklog._write_progress(
        root, None, source_name="lib", source_path=str(root), counts=cast("Any", {}), remaining=[]
    )


@pytest.mark.parametrize(
    ("owner", "name", "work"),
    [
        pytest.param(nfo_marks, "_patch_nfo", _nfo_file_marks, id="NFO 文件标记"),
        pytest.param(nfo_marks, "_patch_nfo", _nfo_discard_mark, id="NFO 弃置标签"),
        pytest.param(nfo_marks, "_locate_nfo", _nfo_rating, id="NFO 评分"),
        pytest.param(file_marks, "LibraryImagePlacer", _marked_covers, id="标记封面"),
        pytest.param(poster_upscale, "LibraryImagePlacer", _upscaled_poster, id="放大后的海报"),
        pytest.param(nfo_backup, "_choices", _nfo_restore, id="还原 NFO 备份"),
        pytest.param(trash, "_resolve_restore", _trash_restore, id="回收站还原"),
        pytest.param(trash_janitor, "get_journal", _trash_expire, id="回收站到期清理"),
        pytest.param(trash_janitor, "store_refusal", _trash_purge, id="回收站手动清理"),
        pytest.param(delete, "_refuse_reason", _delete_target, id="删除一项"),
        pytest.param(delete, "_depth", _prune_dirs, id="删空目录"),
        pytest.param(movie_nfo, "_locate_source", _movie_nfo_copy, id="补写 movie.nfo"),
        pytest.param(movie_nfo, "_scan", _movie_nfo_remove, id="删 movie.nfo 副本"),
        pytest.param(worklog, "_writable", _worklog_row, id="整理工作文件记一行"),
        pytest.param(worklog, "_writable", _worklog_progress, id="整理进度文件"),
    ],
)
async def test_cancel_waits_for_library_write(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    owner: object,
    name: str,
    work: Callable[[Path], Awaitable[object]],
) -> None:
    await _cancel_during_write(monkeypatch, owner, name, lambda: work(tmp_path))


async def test_cancel_waits_for_legacy_cleanup_of_a_film(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo = SimpleNamespace()
    plan = SimpleNamespace(inputs=SimpleNamespace(number="ABC-001", media_file_id=1), files=[])
    await _cancel_during_write(
        monkeypatch,
        legacy_cleanup,
        "execute_film",
        lambda: legacy_cleanup.run_plans(
            cast("Any", repo),
            [cast("Any", plan)],
            batch=TrashBatch.start(TrashBatchKind.LEGACY_CLEANUP),
            retain_dir=tmp_path / "retain",
            remove_empty_dirs=False,
        ),
    )


async def test_cancel_waits_for_duplicate_being_recycled(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    video = tmp_path / "ABC-001.mp4"
    video.write_bytes(b"video")
    media = SimpleNamespace(id=1, path=str(video), number="ABC-001")
    library = SimpleNamespace(
        id=1,
        root_for=lambda _p: str(tmp_path),
        trailer_pattern=None,
        blacklist_patterns=[],
        min_file_size=0,
        subtitle_extensions=[],
    )
    await _cancel_during_write(
        monkeypatch,
        duplicates,
        "_trash_sync",
        lambda: duplicates.trash_media_file(
            cast("Any", None),
            cast("Any", media),
            cast("Any", library),
            TrashBatch.start(TrashBatchKind.DUPLICATE),
            media_extensions=frozenset({".mp4"}),
        ),
    )


async def test_cancel_waits_for_test_mode_undo_of_a_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    entry = SimpleNamespace(op=None, seq=1)
    await _cancel_during_write(
        monkeypatch,
        undo_handlers,
        "undo_fs_entry",
        lambda: TestModeUndoHandler._undo_one(cast("Any", None), cast("JournalEntry", entry), None),
    )


async def test_cancel_waits_for_test_mode_undo_progress_record(
    repo: Repository, test_mode_journal: ChangeJournal, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    library = await repo.create_library(name="lib", path=str(root))
    assert library.id is not None
    # 两条: 取消落在不是最后一个单元上 (最后一个单元的取消会作罢, Q610)
    for nfo in (root / "a.nfo", root / "b.nfo"):
        fsops.create(nfo, partial(nfo.write_text, "new"), library_root=root)
    locks = LibraryTaskLocks()
    await _cancel_during_write(
        monkeypatch,
        ChangeJournal,
        "mark_undone",
        lambda: TestModeUndoHandler(repo, library_locks=locks).handle(TestModeUndoPayload()),
        lock=await locks.get(library.id),
    )


@pytest.mark.parametrize(
    ("name", "route", "body"),
    [
        pytest.param(
            "commit_journal",
            test_mode_routes.commit_test_mode,
            TestModeSeenRequest(through_seq=10**9),
            id="清空测试模式记录",
        ),
        pytest.param(
            "clear_residues",
            test_mode_routes.clear_test_mode_residues,
            TestModeClearResiduesRequest(paths=["x"]),
            id="清除测试模式残留",
        ),
    ],
)
async def test_cancel_waits_for_test_mode_purge(
    test_mode_journal: ChangeJournal,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    name: str,
    route: Callable[..., Awaitable[object]],
    body: object,
) -> None:
    async def no_tasks(**_k: object) -> list[object]:
        return []

    async def libraries() -> list[object]:
        return [SimpleNamespace(id=1, roots=[str(tmp_path)])]

    locks = LibraryTaskLocks()
    repo = SimpleNamespace(list_tasks=no_tasks, list_libraries=libraries)
    await _cancel_during_write(
        monkeypatch,
        test_mode_routes,
        name,
        lambda: route(body, repo, SimpleNamespace(library_locks=locks)),
        lock=await locks.get(1),
    )


@pytest.mark.parametrize("step", ["删半成品临时文件", "删源文件", "补记成果清单"])
async def test_cancel_waits_for_organize_recovery_write(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, step: str
) -> None:
    """整理中断后在库锁里补收尾: 源与目标都在 (只差删源)."""
    root = tmp_path / "lib"
    source = root / "incoming" / "ABC-001.mp4"
    dest = root / "done" / "ABC-001.mp4"
    for path in (source, dest):
        path.parent.mkdir(parents=True)
        path.write_bytes(b"video")
    stat = source.stat()
    os.utime(dest, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    library = await repo.create_library(name="lib", path=str(root))
    assert library.id is not None
    media = await repo.create_media_file(library.id, path=str(source), number="ABC-001")
    assert media.id is not None
    await repo.begin_organize_intent(
        media.id,
        source_path=str(source),
        dest_path=str(dest),
        library_root=str(root),
        dest_library_id=None,
        move_mode="move",
    )
    [intent] = await repo.list_organize_intents()
    owner, name, when = {
        "删半成品临时文件": (Path, "unlink", lambda path, *_a, **_k: path == fsops.part_path(dest)),
        "删源文件": (Path, "unlink", lambda path, *_a, **_k: path == source),
        "补记成果清单": (outputs, "record_move", None),
    }[step]
    await _cancel_during_write(
        monkeypatch, owner, name, lambda: organize.reconcile_organize_intent(repo, intent), when=when
    )
