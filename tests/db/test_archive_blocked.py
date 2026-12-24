"""(fork) 旧值归档写不进: 停止认领新的刮削, 能写了自动继续; 重来用刚取到的快照."""

from pathlib import Path

import pytest

from amane.db import raw_archive


def test_blocked_until_archive_is_writable_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(raw_archive, "PROBE_INTERVAL_S", 0.0)
    blocker = tmp_path / "file"
    blocker.write_bytes(b"")  # 归档目录的位置是个文件: 写不进
    raw_archive.set_archive_dir(blocker / "archive")
    try:
        assert not raw_archive.archive_blocked()
        with pytest.raises(raw_archive.ArchiveWriteError):
            raw_archive._append("x", {"a": 1}, now=__import__("datetime").datetime(2026, 1, 1))
        assert raw_archive.archive_blocked()
        blocker.unlink()
        assert not raw_archive.archive_blocked()
        assert list((blocker / "archive").iterdir()) == []  # 探测文件不留下
    finally:
        raw_archive.set_archive_dir(None)


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_does_not_claim_scrapes_while_archive_is_blocked(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from amane.db.models import TaskType
    from amane.scheduler.worker import AsyncWorker

    blocked = [True]
    monkeypatch.setattr(raw_archive, "archive_blocked", lambda: blocked[0])
    await repo.create_task(TaskType.SCRAPE, {"number": "AAA-001"})
    worker = AsyncWorker(repo, {})
    assert await worker._claim(set(), fair_slots=0) is None
    assert await worker._claim(set(), fair_slots=2) is None
    blocked[0] = False
    assert await worker._claim(set(), fair_slots=0) is not None
