"""(fork) 旧值归档写不进: 这次覆盖不做; 追加观测写失败不挡主流程, 计数进告警."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane import failures
from amane.app.alerts import AlertBoard
from amane.db import raw_archive

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository


@pytest.mark.asyncio
async def test_overwrite_is_aborted_when_old_value_cannot_be_archived(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    board = AlertBoard()
    failures.bind(board)
    meta = await repo.upsert_metadata(number="TEST-001", raw={"site": {"title": "old"}})
    assert meta.id is not None
    blocker = tmp_path / "blocked"
    blocker.write_text("not a dir", encoding="utf-8")
    monkeypatch.setattr(raw_archive, "_archive_dir", blocker / "archive")

    with pytest.raises(raw_archive.ArchiveWriteError):
        await repo.upsert_metadata(number="TEST-001", raw={"site": {"title": "new"}})

    kept = await repo.get_metadata(meta.id)
    assert kept is not None
    assert kept.raw == {"site": {"title": "old"}}
    assert len(board.items()) == 1

    monkeypatch.setattr(raw_archive, "_archive_dir", tmp_path / "archive")
    await repo.upsert_metadata(number="TEST-001", raw={"site": {"title": "new"}})
    after = await repo.get_metadata(meta.id)
    assert after is not None
    assert after.raw == {"site": {"title": "new"}}
    assert board.items() == []
    failures.bind(None)


def test_lost_records_are_counted_once_in_the_board() -> None:
    board = AlertBoard()
    failures.bind(board)
    for _ in range(3):
        failures.lost("x", "记录没存下", OSError("boom"))
    [alert] = board.items()
    assert alert.severity == "error"
    assert "累计 2 条" in alert.params["reason"]
    failures.bind(None)
