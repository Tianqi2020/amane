"""SMB 路径上的测试模式回环实测: 默认跳过, 设置环境变量 ``AMANE_SMB_TEST_ROOT`` 指向一个可写的 SMB 目录才跑.

SMB 服务器可能在文件关闭后再改写一次写入时间, 因此指纹不能依赖 mtime. 这里在 SMB 路径上跑一遍
整理式的改动 (挪视频、覆盖已有 NFO、换图片、建目录) 再整体撤回, 断言目录树逐字节回到原样.
本机回环可用管理共享, 例如 UNC 形式的 localhost 的 C$ 共享下某个测试目录; 账本放在本机临时目录.
"""

import os
import shutil
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from amane.library import fsops
from amane.library.journal import ChangeJournal
from amane.library.undo import UndoStatus, commit_journal, plan_undo, undo_fs_entry
from tests.helpers import tree_snapshot

SMB_ROOT = os.environ.get("AMANE_SMB_TEST_ROOT")

pytestmark = pytest.mark.skipif(
    not SMB_ROOT, reason="未设置 AMANE_SMB_TEST_ROOT (要可写的 SMB 目录; CI 只在 Windows 上设)"
)


def _undo_all(journal: ChangeJournal) -> list[UndoStatus]:
    entries = journal.effective_entries()
    blocked = plan_undo(entries)
    return [undo_fs_entry(e, blocked.get(e.seq)).status for e in reversed(entries)]


@pytest.fixture
def smb_library() -> Iterator[Path]:
    assert SMB_ROOT is not None
    root = Path(SMB_ROOT) / f"run-{uuid.uuid4().hex[:8]}" / "lib"
    root.mkdir(parents=True)
    yield root
    shutil.rmtree(root.parent, ignore_errors=True)


def _organize_like(root: Path) -> None:
    """模拟一次整理: 视频挪进新目录, 已有 NFO / 图片被覆盖, 新建 NFO 与海报."""
    dest = root / "Studio" / "ABC-001"
    fsops.mkdir(dest, library_root=root)
    fsops.move(root / "incoming" / "ABC-001.mp4", dest / "ABC-001.mp4", library_root=root)
    fsops.move(root / "incoming" / "ABC-001.srt", dest / "ABC-001.srt", library_root=root)
    nfo = dest / "ABC-001.nfo"
    fsops.create(nfo, lambda: nfo.write_text("<movie>amane</movie>", encoding="utf-8"), library_root=root)
    thumb = dest / "thumb.jpg"
    fsops.create(thumb, lambda: thumb.write_bytes(b"new thumb bytes"), library_root=root)
    poster = dest / "poster.jpg"
    fsops.create(poster, lambda: poster.write_bytes(b"new poster"), library_root=root)
    fsops.remove(root / "incoming" / "stale.nfo", library_root=root)
    fsops.rmdir(root / "empty", library_root=root)


def test_organize_like_changes_round_trip_over_smb(smb_library: Path, test_mode_journal: ChangeJournal) -> None:
    root = smb_library
    (root / "incoming").mkdir()
    (root / "incoming" / "ABC-001.mp4").write_bytes(os.urandom(300_000))
    (root / "incoming" / "ABC-001.srt").write_text("subtitle", encoding="utf-8")
    (root / "incoming" / "stale.nfo").write_text("stale", encoding="utf-8")
    (root / "empty").mkdir()
    dest = root / "Studio" / "ABC-001"
    dest.mkdir(parents=True)
    (dest / "ABC-001.nfo").write_text("<movie>user nfo</movie>", encoding="utf-8")
    (dest / "thumb.jpg").write_bytes(b"user thumb")
    (dest / "Poster.JPG").write_bytes(b"user poster")  # 大小写与模板不同
    before = tree_snapshot(root)

    _organize_like(root)
    assert tree_snapshot(root) != before
    statuses = _undo_all(test_mode_journal)

    assert set(statuses) <= {UndoStatus.UNDONE, UndoStatus.NOOP}, statuses
    after = tree_snapshot(root)
    after["dirs"].pop(".amane_undo", None)
    assert after == before
    assert not (root / ".amane_undo").exists()
    assert sorted(p.name for p in dest.iterdir()) == ["ABC-001.nfo", "Poster.JPG", "thumb.jpg"]


def test_commit_over_smb_removes_stores(smb_library: Path, test_mode_journal: ChangeJournal) -> None:
    victim = smb_library / "v.mp4"
    victim.write_bytes(b"x")
    fsops.remove(victim, library_root=smb_library)

    result = commit_journal(test_mode_journal)

    assert result.orphans == [] and result.removed_stores == 1
    assert not (smb_library / ".amane_undo").exists()
