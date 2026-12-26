"""(Q21) 整理记录 CSV 被占用时, 启动对账的问题行与「已还原」行同样排队, 能写时补上."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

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
