"""断电恢复的几种现场: 复制到一半留下的临时文件; 盘不在线或挂载点是空的时记录不能丢."""

from __future__ import annotations

import errno
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from amane.handlers import DiscardRestorePayload, op_recovery
from amane.handlers.op_recovery import recover_interrupted_ops
from amane.library import fsops, op_intents
from amane.library.op_intents import dismiss_kept
from tests.handlers.test_discard import VIDEO, _make
from tests.handlers.test_op_recovery import _dead, _kill, _Killed, _originals_intact

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


@pytest.fixture(autouse=True)
def intents(tmp_path: Path) -> Iterator[None]:
    op_intents.configure(tmp_path / "intents")
    yield
    op_intents.configure(None)


async def test_restore_killed_inside_the_cross_drive_copy_can_be_redone(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    assert (await case.discard().handle(case.payload())).success
    assert case.metadata.id is not None
    payload = DiscardRestorePayload(metadata_id=case.metadata.id)
    video = case.videos[0]
    rename, unlink = Path.rename, Path.unlink

    def other_drive(self: Path, target: Any) -> Path:
        if Path(target) == video:
            raise OSError(errno.EXDEV, "cross device")
        return rename(self, target)

    def half(reader: Any, writer: Any) -> None:
        writer.write(VIDEO[:300])
        writer.flush()
        raise _Killed

    def killed_process_cleans_nothing(self: Path, missing_ok: bool = False) -> None:
        if not self.name.endswith(".amane-part"):
            unlink(self, missing_ok=missing_ok)

    with monkeypatch.context() as m:
        _dead(m)
        m.setattr(Path, "rename", other_drive)
        m.setattr(Path, "unlink", killed_process_cleans_nothing)
        m.setattr(shutil, "copyfileobj", half)
        with pytest.raises(_Killed):
            await case.restore().handle(payload)
    assert fsops.part_path(video).exists()

    await recover_interrupted_ops(repo)

    assert not fsops.part_path(video).exists()
    again = await case.restore().handle(payload)
    assert again.success, again.error
    _originals_intact(case)


async def _killed_after_commit(repo: Repository, tmp_path: Path, rar: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    case = await _make(repo, tmp_path, rar)
    with monkeypatch.context() as m:
        _dead(m)
        m.setattr("amane.library.discard.delete_staged", _kill)
        with pytest.raises(_Killed):
            await case.discard().handle(case.payload())
    return case


async def _killed_before_commit(repo: Repository, tmp_path: Path, rar: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    case = await _make(repo, tmp_path, rar)
    with monkeypatch.context() as m:
        _dead(m)
        m.setattr("amane.library.discard.stage_sources", _kill)
        with pytest.raises(_Killed):
            await case.discard().handle(case.payload())
    return case


async def test_mark_as_handled_keeps_records_of_offline_drives(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _killed_after_commit(repo, tmp_path, fake_rar, monkeypatch)
    case.library_root.rename(tmp_path / "gone")
    await recover_interrupted_ops(repo)

    dismiss_kept()

    assert op_intents.pending()
    (tmp_path / "gone").rename(case.library_root)
    await recover_interrupted_ops(repo)  # 「再试一次」或下次启动
    assert op_intents.pending() == []


async def test_offline_upload_drive_keeps_the_record(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _killed_before_commit(repo, tmp_path, fake_rar, monkeypatch)
    case.root.rename(tmp_path / "upload-gone")

    report = await recover_interrupted_ops(repo)

    assert report.kept and op_intents.pending()
    (tmp_path / "upload-gone").rename(case.root)
    await recover_interrupted_ops(repo)
    assert op_intents.pending() == [] and case.archives() == []


async def test_empty_mount_point_keeps_the_record(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _killed_after_commit(repo, tmp_path, fake_rar, monkeypatch)
    case.library_root.rename(tmp_path / "gone")
    case.library_root.mkdir()  # NAS 没挂上, 挂载点是空目录

    report = await recover_interrupted_ops(repo)

    assert report.kept and op_intents.pending()
    case.library_root.rmdir()
    (tmp_path / "gone").rename(case.library_root)
    await recover_interrupted_ops(repo)
    assert op_intents.pending() == []


@pytest.mark.parametrize("state", ["empty", "unreachable"])
async def test_interrupted_delete_drops_no_rows_when_root_unreadable(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """(fork, Q370 G06a-09) 删除被打断后库根读不到或是空的 (盘没挂上): 一行不删, 记录留着."""
    root = tmp_path / "lib"
    root.mkdir()
    video = root / "AAA-001.mp4"
    video.write_bytes(b"video")
    library = await repo.create_library(name="库", path=str(root))
    assert library.id is not None
    media = await repo.create_media_file(library.id, path=str(video))
    op_intents.begin("delete", library_id=library.id, root=str(root), targets=[str(video)])

    def unmount() -> None:
        root.rename(tmp_path / "gone")
        if state == "empty":
            root.mkdir()

    real = op_recovery.confirm_missing

    async def checked_then_unmounted(paths: Any, where: str) -> Any:
        unmount()  # 开头看库根时还在, 核对文件时盘已经掉了
        return await real(paths, where)

    monkeypatch.setattr(op_recovery, "confirm_missing", checked_then_unmounted)

    report = await recover_interrupted_ops(repo)

    assert await repo.get_media_file(media.id or 0) is not None
    assert report.kept and op_intents.pending()
