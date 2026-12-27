"""(fork) 「暂停处理」: 115 整理不动暂停影片的文件, 标记读不出不执行."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.cloud115.plan import Cloud115PlanKind
from amane.cloud115.session_store import save_session
from amane.db.holds import ProcessingHoldUnavailable
from amane.db.repos import HoldEntry
from amane.handlers.models import Cloud115ApplyPayload, Cloud115ScanPayload

from .fake import FakeCloud115
from .test_handlers import SESSION, _handlers

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.holds import ProcessingHoldSnapshot
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

KINDS = [Cloud115PlanKind.JUNK, Cloud115PlanKind.ORGANIZE_OTHER]


def _drive() -> FakeCloud115:
    fake = FakeCloud115()
    fake.add("/下载/ZZT-901/ZZT-901.mp4", size=10, sha1="A" * 40)
    fake.add("/下载/ZZT-901/最新地址.url", size=1)
    return fake


async def test_cloud115_apply_leaves_held_files(repo: Repository, tmp_path: Path) -> None:
    fake = _drive()
    save_session(tmp_path, SESSION)
    scan, apply = _handlers(repo, tmp_path, fake)
    assert (await scan.handle(Cloud115ScanPayload())).success
    await repo.add_processing_holds([HoldEntry("ZZT-901")])
    before = fake.tree()

    result = await apply.handle(Cloud115ApplyPayload(archive_mode="move", kinds=KINDS))

    assert result.success and result.result is not None
    assert result.result.held >= 1 and (result.result.deleted, result.result.moved) == (0, 0)
    assert fake.tree() == before


async def test_cloud115_apply_refuses_when_marks_cannot_be_read(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _drive()
    save_session(tmp_path, SESSION)
    scan, apply = _handlers(repo, tmp_path, fake)
    assert (await scan.handle(Cloud115ScanPayload())).success
    before = fake.tree()

    async def fail() -> ProcessingHoldSnapshot:
        raise ProcessingHoldUnavailable("database is locked")

    monkeypatch.setattr(repo, "processing_hold_snapshot", fail)
    result = await apply.handle(Cloud115ApplyPayload(archive_mode="move", kinds=KINDS))

    assert not result.success and "清单" in (result.error or "")
    assert fake.tree() == before
