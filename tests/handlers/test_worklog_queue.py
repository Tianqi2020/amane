"""(Q21) 整理记录 CSV 被占用时, 启动对账的问题行与「已还原」行同样排队, 能写时补上."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from amane.db.models import OrganizeIntent
from amane.handlers.file import reconcile_organize_intent
from amane.library.rules import WORK_LOG_FILENAME
from amane.organize import worklog
from amane.organize.worklog import OrganizeWorklog, RestoredMove, WorkResult, record_restored

if TYPE_CHECKING:
    from collections.abc import Sequence

    from amane.db.repository import Repository


def _lock(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(target: Path, rows: Sequence[Sequence[str]]) -> None:
        raise PermissionError("被占用")

    monkeypatch.setattr(worklog, "_write_rows", refuse)


def _pending(data_dir: Path) -> list[str]:
    path = data_dir / worklog.PENDING_FILENAME
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


@pytest.mark.asyncio
async def test_reconcile_note_is_queued_once_and_written_later(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, data_dir = tmp_path / "lib", tmp_path / "data"
    root.mkdir()
    dest = root / "moved.mp4"
    dest.write_bytes(b"v")
    intent = OrganizeIntent(
        media_file_id=4242, source_path=str(root / "src.mp4"), dest_path=str(dest), library_root=str(root)
    )

    with monkeypatch.context() as locked:
        _lock(locked)
        for _ in range(2):  # 同一条不重复排队
            await reconcile_organize_intent(repo, intent, data_dir=data_dir)
        assert len(_pending(data_dir)) == 1

    await OrganizeWorklog(root, None, "lib", str(root), data_dir).record(WorkResult.ORGANIZED, number="N", source="s")

    text = (root / WORK_LOG_FILENAME).read_text(encoding="utf-8-sig")
    assert str(dest) in text and WorkResult.ORGANIZED.value in text
    assert _pending(data_dir) == []


@pytest.mark.asyncio
async def test_restored_rows_are_queued_when_the_log_is_locked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, data_dir = tmp_path / "lib", tmp_path / "data"
    root.mkdir()
    await OrganizeWorklog(root, None, "lib", str(root), data_dir).record(WorkResult.ORGANIZED, number="N", source="s")
    moves = [RestoredMove(moved_to=f"new-{i}", restored_to=f"old-{i}") for i in range(2)]

    with monkeypatch.context() as locked:
        _lock(locked)
        assert await record_restored(root, moves, data_dir) is True
        assert len(_pending(data_dir)) == 2

    await OrganizeWorklog(root, None, "lib", str(root), data_dir).record(WorkResult.FAILED, number="M", source="t")

    text = (root / WORK_LOG_FILENAME).read_text(encoding="utf-8-sig")
    assert text.index("new-0") < text.index("new-1") < text.index(",M,")
    assert _pending(data_dir) == []


def test_concurrent_writers_do_not_lose_queued_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """一个库正在补写排队的行时, 另一个库往共用的排队文件里加行: 一行不丢."""
    pending = tmp_path / "data" / worklog.PENDING_FILENAME
    locked, free = tmp_path / "locked", tmp_path / "free"
    locked.mkdir()
    free.mkdir()
    worklog._queue(pending, free, ["old"])
    writing = threading.Event()
    write = worklog._write_rows

    def slow(target: Path, rows: Sequence[Sequence[str]]) -> None:
        if target.parent == locked:
            raise PermissionError("被占用")
        writing.set()
        time.sleep(0.3)  # 读了排队文件还没改写回去
        write(target, rows)

    monkeypatch.setattr(worklog, "_write_rows", slow)
    first = threading.Thread(target=worklog._append_or_queue, args=(free, None, [["new"]], pending))
    first.start()
    assert writing.wait(5)
    worklog._append_or_queue(locked, None, [["a"], ["b"]], pending)
    first.join()

    assert [item["row"] for item in worklog._read_pending(pending)] == [["a"], ["b"]]


def test_queueing_while_locked_does_not_reread_the_queue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """(G06b-10) 工作记录被占用时每排一行不把整份排队文件读一遍: 只在第一次读."""
    pending = tmp_path / "data" / worklog.PENDING_FILENAME
    root = tmp_path / "lib"
    root.mkdir()
    worklog._queue(pending, tmp_path / "other", ["old"])
    _lock(monkeypatch)
    reads: list[Path] = []
    read_text = Path.read_text

    def counting(path: Path, *args: Any, **kwargs: Any) -> str:
        if path == pending:
            reads.append(path)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting)
    for i in range(5):
        worklog._append_or_queue(root, None, [[f"row-{i}"]], pending)

    assert len(reads) <= 1
