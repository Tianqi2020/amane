"""DISCARD / DISCARD_RESTORE: 打成 rar 校验后才动原文件; 任何一步失败原文件原样, 数据库不写."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import shutil
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from amane.app.alerts import AlertBoard
from amane.app.stall_monitor import watch_library_io
from amane.concurrency import stall
from amane.config import ColdSettings, ConfigManager, DiscardConfig, HotSettings
from amane.db.discard import DiscardRecord
from amane.db.models import Library, MediaFileStatus, Metadata
from amane.handlers import (
    DiscardHandler,
    DiscardPayload,
    DiscardRestoreHandler,
    DiscardRestorePayload,
    LibraryTaskLocks,
    ScanInvalidHandler,
    ScanInvalidPayload,
    TestModeUndoHandler,
    TestModeUndoPayload,
)
from amane.library import InventoryStore
from amane.library import discard as discard_files
from amane.library.journal import ChangeJournal
from amane.library.outputs import OutputsStore, set_outputs
from amane.library.rar import password_matches_fingerprint
from amane.library.rules import TRASH_DIRNAME
from amane.library.undo import plan_undo, undo_fs_entry
from amane.task_issues import run_collecting
from tests.helpers import LOAD_TOLERANT_TIMEOUT, wait_until

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pydantic import BaseModel

    from amane.db.repository import Repository
    from amane.handlers.protocol import TaskHandler, TaskResult

VIDEO = b"video-bytes" * 100
SUB = b"1\n00:00:01,000 --> 00:00:02,000\nhi\n"


@dataclass
class _Case:
    repo: Repository
    hot: HotSettings
    library: Library
    metadata: Metadata
    folder: Path
    root: Path
    library_root: Path
    videos: list[Path]
    subs: list[Path]

    def discard(self) -> DiscardHandler:
        return DiscardHandler(self.repo, self.hot)

    def payload(self) -> DiscardPayload:
        assert self.metadata.id is not None
        return DiscardPayload(metadata_id=self.metadata.id, reasons=["画质差"], comment="不要了")

    def restore(self) -> DiscardRestoreHandler:
        return DiscardRestoreHandler(self.repo, self.hot)

    def untouched(self) -> None:
        for video in self.videos:
            assert video.read_bytes() == VIDEO
        for sub in self.subs:
            assert sub.read_bytes() == SUB
        assert not [p for p in self.folder.iterdir() if ".amane-discard-" in p.name]

    async def refreshed(self) -> Metadata:
        assert self.metadata.id is not None
        fresh = await self.repo.get_metadata(self.metadata.id)
        assert fresh is not None
        return fresh

    def archives(self) -> list[Path]:
        return sorted(self.root.rglob("*.rar"))


@pytest.fixture
def outputs_store(tmp_path: Path) -> Iterator[None]:
    """(fork) movie.nfo 副本改写前要认得出是不是自己写的, 得有成果清单."""
    created = OutputsStore(tmp_path / "_data" / "outputs.db")
    previous = set_outputs(created)
    yield
    set_outputs(previous)
    created.close()


async def _make(
    repo: Repository, tmp_path: Path, rar: str, *, stems: tuple[str, ...] = ("ABC-123",), nfo: bool = True
) -> _Case:
    lib_root = tmp_path / "lib"
    folder = lib_root / "ABC-123"
    folder.mkdir(parents=True)
    root = tmp_path / "upload"
    root.mkdir()
    library = await repo.create_library(name="t", path=str(lib_root), write_nfo=True)
    assert library.id is not None
    metadata = await repo.upsert_metadata(number="ABC-123", title="T")
    assert metadata.id is not None
    videos: list[Path] = []
    subs: list[Path] = []
    for stem in stems:
        video = folder / f"{stem}.mp4"
        video.write_bytes(VIDEO)
        sub = folder / f"{stem}.srt"
        sub.write_bytes(SUB)
        videos.append(video)
        subs.append(sub)
        await repo.create_media_file(
            library.id, path=str(video), number="ABC-123", status=MediaFileStatus.SCRAPED, metadata_id=metadata.id
        )
    if nfo:
        (folder / f"{stems[0]}.nfo").write_text(
            '<?xml version="1.0" encoding="utf-8"?>\n<movie><title>T</title></movie>\n', encoding="utf-8"
        )
    hot = HotSettings(discard=DiscardConfig(rar_path=rar, archive_root=str(root), recovery_percent=0))
    return _Case(repo, hot, library, metadata, folder, root, lib_root, videos, subs)


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_success(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar)

    result = await case.discard().handle(case.payload())

    assert result.success is True, result.error
    assert result.result is not None
    assert result.result.moved_files == 2
    assert result.result.leftovers == []
    assert [Path(p) for p in result.result.archives] == case.archives()
    assert not case.videos[0].exists() and not case.subs[0].exists()
    assert not [p for p in case.folder.iterdir() if ".amane-discard-" in p.name]
    assert [p.name for p in case.archives()] == ["ABC-123.rar"]
    assert not [p for p in case.root.rglob("*") if p.name.endswith(".partial.rar")]
    fresh = await case.refreshed()
    assert fresh.discarded_at is not None
    record = DiscardRecord.model_validate(fresh.discard)
    assert record.reasons == ["画质差"] and record.comment == "不要了"
    assert record.archives[0].video.path == str(case.videos[0])
    assert await repo.get_media_file_by_path(str(case.videos[0])) is None
    assert "弃置" in (case.folder / "ABC-123.nfo").read_text(encoding="utf-8")


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_multi_video_packs_each_once(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar, stems=("ABC-123.cd1", "ABC-123.cd2"))

    result = await case.discard().handle(case.payload())

    assert result.success is True, result.error
    assert [p.name for p in case.archives()] == ["ABC-123-CD1.rar", "ABC-123-CD2.rar"]
    assert all(not v.exists() for v in case.videos)
    record = DiscardRecord.model_validate((await case.refreshed()).discard)
    assert [len(a.members) for a in record.archives] == [2, 2]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    "mode", ["pack_fails", "test_fails", "list_wrong_size", "list_extra", "list_missing", "list_garbage"]
)
async def test_discard_rar_trouble_leaves_everything_alone(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    monkeypatch.setenv("FAKE_RAR_MODE", mode)

    result = await case.discard().handle(case.payload())

    assert result.success is False
    case.untouched()
    assert case.archives() == []
    assert not list(case.root.iterdir())  # 本次新建的目录也撤掉了
    assert (await case.refreshed()).discarded_at is None
    assert await repo.get_media_file_by_path(str(case.videos[0])) is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_second_video_failure_leaves_first_untouched(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _make(repo, tmp_path, fake_rar, stems=("ABC-123.cd1", "ABC-123.cd2"))
    monkeypatch.setenv("FAKE_RAR_MODE", "pack_fails")
    monkeypatch.setenv("FAKE_RAR_MATCH", "CD2")

    result = await case.discard().handle(case.payload())

    assert result.success is False
    case.untouched()
    assert case.archives() == []  # 第一个已打好的包也撤掉了
    assert (await case.refreshed()).discarded_at is None


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_source_changed_while_packing(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    monkeypatch.setenv("FAKE_RAR_MODE", "mutate_source")

    result = await case.discard().handle(case.payload())

    assert result.success is False
    assert case.archives() == []
    assert (await case.refreshed()).discarded_at is None
    assert case.videos[0].exists()  # 原文件还在 (替身给它追加了几个字节, 内容以现状为准)


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_refuses_existing_archive(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    target = case.root / "lib" / "ABC-123" / "ABC-123.rar"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"older archive")

    result = await case.discard().handle(case.payload())

    assert result.success is False
    assert str(target) in (result.error or "") and "移走或删除" in (result.error or "")
    case.untouched()
    assert target.read_bytes() == b"older archive"


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_refuses_when_space_short(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    monkeypatch.setattr("shutil.disk_usage", lambda _p: type("U", (), {"total": 10, "used": 10, "free": 1})())

    result = await case.discard().handle(case.payload())

    assert result.success is False and "空间不足" in (result.error or "")
    case.untouched()


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("archive_root", ["", "MISSING", "INSIDE_LIBRARY"])
async def test_discard_refuses_bad_archive_root(
    repo: Repository, tmp_path: Path, fake_rar: str, archive_root: str
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    value = {"MISSING": str(tmp_path / "nope"), "INSIDE_LIBRARY": str(case.folder)}.get(archive_root, archive_root)
    case.hot = HotSettings(discard=DiscardConfig(rar_path=fake_rar, archive_root=value))

    result = await case.discard().handle(case.payload())

    assert result.success is False
    case.untouched()


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_refuses_missing_rar_program(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    case.hot = HotSettings(
        discard=DiscardConfig(rar_path=str(tmp_path / "no-such-rar.exe"), archive_root=str(case.root))
    )

    result = await case.discard().handle(case.payload())

    assert result.success is False
    case.untouched()
    assert (await case.refreshed()).discarded_at is None


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_refuses_strm_and_missing_video(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    assert case.library.id is not None
    pointer = case.folder / "p.strm"
    pointer.write_text("http://example.invalid/x")
    await repo.create_media_file(
        case.library.id,
        path=str(pointer),
        number="ABC-123",
        status=MediaFileStatus.SCRAPED,
        metadata_id=case.metadata.id,
    )

    result = await case.discard().handle(case.payload())
    assert result.success is False and ".strm" in (result.error or "")
    case.untouched()
    assert pointer.read_text() == "http://example.invalid/x"

    pointer.unlink()
    case.videos[0].unlink()
    result = await case.discard().handle(case.payload())
    assert result.success is False and "不在磁盘上" in (result.error or "")


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_refuses_no_media_unknown_and_already_discarded(
    repo: Repository, tmp_path: Path, fake_rar: str
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    other = await repo.upsert_metadata(number="ZZZ-001", title="none")
    assert other.id is not None
    handler = case.discard()

    assert (await handler.handle(DiscardPayload(metadata_id=other.id))).success is False
    assert (await handler.handle(DiscardPayload(metadata_id=99999))).success is False

    first = await handler.handle(case.payload())
    assert first.success is True, first.error
    again = await handler.handle(case.payload())
    assert again.success is False and "已是弃置" in (again.error or "")


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_db_failure_puts_originals_back(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _make(repo, tmp_path, fake_rar)

    async def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("db is gone")

    monkeypatch.setattr(repo, "apply_metadata_discard", boom)

    with pytest.raises(RuntimeError, match="db is gone"):
        await case.discard().handle(case.payload())

    case.untouched()
    assert case.archives() == []
    assert (await case.refreshed()).discarded_at is None
    assert await repo.get_media_file_by_path(str(case.videos[0])) is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_db_returns_none_puts_originals_back(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _make(repo, tmp_path, fake_rar)

    async def lost(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(repo, "apply_metadata_discard", lost)

    result = await case.discard().handle(case.payload())

    assert result.success is False and "放回" in (result.error or "")
    case.untouched()
    assert case.archives() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_cancel_while_packing_leaves_originals(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    monkeypatch.setenv("FAKE_RAR_MODE", "slow")
    started = tmp_path / "rar-started"
    monkeypatch.setenv("FAKE_RAR_STARTED", str(started))
    task = asyncio.create_task(case.discard().handle(case.payload()))
    await wait_until(started.exists)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    case.untouched()
    assert case.archives() == []
    assert not list(case.root.iterdir())
    assert (await case.refreshed()).discarded_at is None


async def _cancel_inside(
    handler: TaskHandler[Any, Any],
    payload: BaseModel,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    *,
    fail: bool = False,
) -> asyncio.Task[TaskResult[Any]]:
    """跑一个处理器, 等它进到 ``files.<name>`` (不可打断的最后一段) 时取消, 再放行."""
    entered, release = threading.Event(), threading.Event()
    real = getattr(discard_files, name)

    def blocked(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        assert release.wait(LOAD_TOLERANT_TIMEOUT)
        if fail:
            raise discard_files.DiscardError("放回失败")
        return real(*args, **kwargs)

    monkeypatch.setattr(discard_files, name, blocked)
    task = asyncio.create_task(run_collecting(handler, payload))
    await wait_until(entered.is_set)
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait({task}, timeout=LOAD_TOLERANT_TIMEOUT)
    return task


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_cancel_during_commit_is_recorded_done(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(Q610) 原文件已开始挪走才取消: 做完, 按完成记, 结果里写明取消来晚了."""
    case = await _make(repo, tmp_path, fake_rar)

    task = await _cancel_inside(case.discard(), case.payload(), monkeypatch, "delete_staged")

    result = task.result()
    assert result.success, result.error
    assert [w.code for w in result.warnings] == ["cancel_too_late"]
    assert (await case.refreshed()).discarded_at is not None
    assert not case.videos[0].exists()


@pytest.mark.parametrize("step", ["place_back", "remove_restore_dir"])
@pytest.mark.asyncio(loop_scope="function")
async def test_restore_cancel_during_last_step_is_recorded_done(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """(Q610) 放回或清临时目录时取消: 任务记完成, 结果有 restored 和「取消来晚了」."""
    case = await _make(repo, tmp_path, fake_rar)
    assert (await case.discard().handle(case.payload())).success
    assert case.metadata.id is not None
    payload = DiscardRestorePayload(metadata_id=case.metadata.id)

    task = await _cancel_inside(case.restore(), payload, monkeypatch, step)

    result = task.result()
    assert result.success, result.error
    assert result.result is not None and result.result.restored
    assert [w.code for w in result.warnings] == ["cancel_too_late"]
    assert (await case.refreshed()).discarded_at is None
    assert case.videos[0].read_bytes() == VIDEO


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_cancel_with_failing_last_step_stays_cancelled(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    assert (await case.discard().handle(case.payload())).success
    assert case.metadata.id is not None
    payload = DiscardRestorePayload(metadata_id=case.metadata.id)

    task = await _cancel_inside(case.restore(), payload, monkeypatch, "place_back", fail=True)

    assert task.cancelled()
    assert (await case.refreshed()).discarded_at is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_password_never_in_error(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    case.hot = HotSettings(
        discard=DiscardConfig(rar_path=fake_rar, archive_root=str(case.root), password="s3cret-pw", recovery_percent=0)
    )
    monkeypatch.setenv("FAKE_RAR_MODE", "pack_fails")

    result = await case.discard().handle(case.payload())

    assert result.success is False
    assert "s3cret-pw" not in (result.error or "")


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_test_mode_keeps_originals_recoverable(
    repo: Repository, tmp_path: Path, fake_rar: str, test_mode_journal: ChangeJournal
) -> None:
    case = await _make(repo, tmp_path, fake_rar)

    result = await case.discard().handle(case.payload())

    assert result.success is True, result.error
    assert not case.videos[0].exists()
    stored = list((tmp_path / "lib").rglob(".amane_undo/**/*.amane-discard-*"))
    assert len(stored) == 2  # 测试模式: 原件进存放处而不是真删
    assert test_mode_journal.effective_entries()


@pytest.mark.asyncio(loop_scope="function")
async def test_undoing_test_mode_also_clears_the_discard(
    repo: Repository, tmp_path: Path, fake_rar: str, test_mode_journal: ChangeJournal
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    assert (await case.discard().handle(case.payload())).success is True

    undo = TestModeUndoHandler(repo, discard_restore=case.restore())
    assert (await undo.handle(TestModeUndoPayload())).success is True

    case.untouched()
    fresh = await case.refreshed()
    assert fresh.discarded_at is None and fresh.discard is None
    media = await repo.get_media_file_by_path(str(case.videos[0]))
    assert media is not None and media.metadata_id == case.metadata.id


@pytest.mark.asyncio(loop_scope="function")
async def test_test_mode_undo_goes_on_when_clearing_one_film_fails(
    repo: Repository,
    tmp_path: Path,
    fake_rar: str,
    test_mode_journal: ChangeJournal,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    assert (await case.discard().handle(case.payload())).success is True

    async def busy(metadata_id: int) -> None:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(repo, "clear_metadata_discard", busy)
    undo = TestModeUndoHandler(repo, discard_restore=case.restore())

    assert (await undo.handle(TestModeUndoPayload())).success is True


@pytest.mark.asyncio(loop_scope="function")
async def test_test_mode_undo_leaves_a_row_bound_to_another_film(
    repo: Repository, tmp_path: Path, fake_rar: str, test_mode_journal: ChangeJournal
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    assert (await case.discard().handle(case.payload())).success is True
    other = await repo.upsert_metadata(number="ABC-999", title="O")
    assert case.library.id is not None
    await repo.create_media_file(case.library.id, path=str(case.videos[0]), size=len(VIDEO), metadata_id=other.id)

    undo = TestModeUndoHandler(repo, discard_restore=case.restore())
    assert (await undo.handle(TestModeUndoPayload())).success is True

    media = await repo.get_media_file_by_path(str(case.videos[0]))
    assert media is not None and media.metadata_id == other.id
    assert (await case.refreshed()).discarded_at is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_adopts_an_unbound_row_for_the_same_file(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    assert (await case.discard().handle(case.payload())).success is True
    assert case.metadata.id is not None and case.library.id is not None
    case.videos[0].write_bytes(VIDEO)
    case.subs[0].write_bytes(SUB)
    row = await repo.create_media_file(case.library.id, path=str(case.videos[0]), size=len(VIDEO))

    result = await case.restore().handle(DiscardRestorePayload(metadata_id=case.metadata.id))

    assert result.success is True, result.error
    media = await repo.get_media_file_by_path(str(case.videos[0]))
    assert media is not None and media.id == row.id and media.metadata_id == case.metadata.id
    assert (await case.refreshed()).discarded_at is None


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_round_trip(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    assert (await case.discard().handle(case.payload())).success is True
    assert case.metadata.id is not None

    result = await case.restore().handle(DiscardRestorePayload(metadata_id=case.metadata.id))

    assert result.success is True, result.error
    assert result.result is not None and result.result.cleared_only is False
    case.untouched()
    assert case.archives() != []  # rar 保留
    assert not [p for p in case.root.rglob("*") if p.name.startswith(".amane-restore-")]
    fresh = await case.refreshed()
    assert fresh.discarded_at is None and fresh.discard is None
    media = await repo.get_media_file_by_path(str(case.videos[0]))
    assert media is not None and media.metadata_id == case.metadata.id
    assert "弃置" not in (case.folder / "ABC-123.nfo").read_text(encoding="utf-8")


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_refuses_when_original_spot_taken(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    assert (await case.discard().handle(case.payload())).success is True
    assert case.metadata.id is not None
    case.videos[0].write_bytes(b"someone else")

    result = await case.restore().handle(DiscardRestorePayload(metadata_id=case.metadata.id))

    assert result.success is False
    assert case.videos[0].read_bytes() == b"someone else"
    assert (await case.refreshed()).discarded_at is not None
    assert not [p for p in case.root.rglob("*") if p.name.startswith(".amane-restore-")]
    assert case.archives() != []


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_with_missing_archive_requires_clear_only(
    repo: Repository, tmp_path: Path, fake_rar: str
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    assert (await case.discard().handle(case.payload())).success is True
    assert case.metadata.id is not None
    for archive in case.archives():
        archive.unlink()

    refused = await case.restore().handle(DiscardRestorePayload(metadata_id=case.metadata.id))
    assert refused.success is False and "找不到 ABC-123.rar" in (refused.error or "")
    assert (await case.refreshed()).discarded_at is not None

    cleared = await case.restore().handle(DiscardRestorePayload(metadata_id=case.metadata.id, clear_only=True))
    assert cleared.success is True and cleared.result is not None and cleared.result.cleared_only is True
    assert (await case.refreshed()).discarded_at is None
    assert not case.videos[0].exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_clear_only_is_allowed_with_archives_present_once_a_new_video_arrived(
    repo: Repository, tmp_path: Path, fake_rar: str
) -> None:
    """重新下载到手 (片库里又有这部片的视频): 压缩包还在也能只清弃置状态, 压缩包不碰, 指向记在下载请求里."""
    case = await _make(repo, tmp_path, fake_rar)
    assert (await case.discard().handle(case.payload())).success is True
    assert case.metadata.id is not None
    payload = DiscardRestorePayload(metadata_id=case.metadata.id, clear_only=True)
    refused = await case.restore().handle(payload)  # 还没有新视频: 照旧拒绝
    assert refused.success is False and "压缩包还在" in (refused.error or "")
    archives_before = case.archives()
    await repo.create_media_file(
        case.library.id or 0,
        path=str(case.root / "new" / f"{case.metadata.number}.mp4"),
        number=case.metadata.number,
        metadata_id=case.metadata.id,
    )

    cleared = await case.restore().handle(payload)

    assert cleared.success is True and cleared.result is not None and cleared.result.cleared_only is True
    assert (await case.refreshed()).discarded_at is None
    assert case.archives() == archives_before  # 压缩包没动
    kept = await repo.download_kept_archives(case.metadata.number)
    assert [Path(str(a["archive_path"])) for a in kept] == archives_before


@pytest.mark.asyncio(loop_scope="function")
async def test_clear_only_rechecks_archives_at_execution(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    assert (await case.discard().handle(case.payload())).success is True
    assert case.metadata.id is not None
    payload = DiscardRestorePayload(metadata_id=case.metadata.id, clear_only=True)

    # 提交时包不在, 执行时包还在 (或回来了): 不清状态
    refused = await case.restore().handle(payload)
    assert refused.success is False and "压缩包还在" in (refused.error or "")
    assert (await case.refreshed()).discarded_at is not None
    assert case.archives() != []

    # 盘不可达 (等待上传文件夹访问不了): 判不了的不当成缺失, 不清状态
    for archive in case.archives():
        archive.unlink()
    shutil.rmtree(case.root)
    unreachable = await case.restore().handle(payload)
    assert unreachable.success is False and "等待上传文件夹不存在" in (unreachable.error or "")
    assert (await case.refreshed()).discarded_at is not None

    # 恢复可达且包确实不在: 才清状态
    case.root.mkdir()
    cleared = await case.restore().handle(payload)
    assert cleared.success is True and (await case.refreshed()).discarded_at is None


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("mode", ["test_fails", "extract_extra", "extract_short"])
async def test_restore_bad_archive_changes_nothing(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    assert (await case.discard().handle(case.payload())).success is True
    assert case.metadata.id is not None
    monkeypatch.setenv("FAKE_RAR_MODE", mode)

    result = await case.restore().handle(DiscardRestorePayload(metadata_id=case.metadata.id))

    assert result.success is False
    assert not case.videos[0].exists()
    assert (await case.refreshed()).discarded_at is not None
    assert not [p for p in case.root.rglob("*") if p.name.startswith(".amane-restore-")]


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_not_discarded_or_unknown(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    assert case.metadata.id is not None

    not_discarded = await case.restore().handle(DiscardRestorePayload(metadata_id=case.metadata.id))
    unknown = await case.restore().handle(DiscardRestorePayload(metadata_id=424242))

    assert not_discarded.success is False and "不是弃置" in (not_discarded.error or "")
    assert unknown.success is False


@pytest.mark.asyncio(loop_scope="function")
async def test_discarded_folder_is_not_reported_as_orphan(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    """弃置后番号文件夹只剩 NFO: 清理清单不把它当残留, 没有视频的普通文件夹照旧进清单."""
    case = await _make(repo, tmp_path, fake_rar)
    assert (await case.discard().handle(case.payload())).success is True
    plain = case.library_root / "OLD-001"
    plain.mkdir()
    (plain / "OLD-001.nfo").write_text("<movie/>")
    for folder in (case.folder, plain):
        for item in (*folder.iterdir(), folder):
            os.utime(item, (1_000_000_000, 1_000_000_000))
    store = InventoryStore()
    assert case.library.id is not None

    payload = ScanInvalidPayload(library_id=case.library.id)
    await payload.resolve(repo)
    result = await ScanInvalidHandler(repo, case.hot, store).handle(payload)

    assert result.success is True and result.result is not None
    inventory = store.get(result.result.inventory_id)
    assert inventory is not None
    paths = {entry.path.name for entry in inventory.entries}
    assert "OLD-001" in paths
    assert "ABC-123" not in paths and "ABC-123.nfo" not in paths


def _with_password(case: _Case, password: str, previous: list[str] | None = None) -> None:
    case.hot = HotSettings(
        discard=DiscardConfig(
            rar_path=case.hot.discard.rar_path,
            archive_root=str(case.root),
            password=password,
            previous_passwords=previous or [],
            recovery_percent=0,
        )
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_after_password_change_uses_old_password(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AMANE_DATA_DIR", str(tmp_path / "data"))
    case = await _make(repo, tmp_path, fake_rar)
    manager = ConfigManager.with_cold(ColdSettings())
    manager.update(
        {"discard": {"rar_path": fake_rar, "archive_root": str(case.root), "recovery_percent": 0, "password": "pw-A"}}
    )
    case.hot = manager.hot
    assert (await case.discard().handle(case.payload())).success is True
    fresh = await case.refreshed()
    record = DiscardRecord.model_validate(fresh.discard)
    stored = record.archives[0].password_id
    assert stored is not None and stored.startswith("pbkdf2$") and password_matches_fingerprint("pw-A", stored)
    assert not password_matches_fingerprint("pw-B", stored)
    assert "pw-A" not in json.dumps(fresh.discard)

    manager.update({"discard": {"password": "pw-B"}})  # 经配置更新流程改密码
    case.hot = manager.hot
    assert [k.password for k in case.hot.discard.keys] == ["pw-A", "pw-B"]
    assert case.metadata.id is not None
    result = await case.restore().handle(DiscardRestorePayload(metadata_id=case.metadata.id))

    assert result.success is True, result.error
    case.untouched()


async def _make_legacy(repo: Repository, case: _Case) -> None:
    """把弃置记录改成早于 ``password_id`` 的旧格式."""
    assert case.metadata.id is not None
    async with repo._write_session() as session:
        metadata = await session.get(Metadata, case.metadata.id)
        assert metadata is not None and metadata.discard is not None
        archives = [{k: v for k, v in a.items() if k != "password_id"} for a in metadata.discard["archives"]]
        assert "password_id" not in archives[0]
        metadata.discard = {**metadata.discard, "archives": archives}
        session.add(metadata)
        await session.commit()


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_unknown_password_fails_and_keeps_everything(
    repo: Repository, tmp_path: Path, fake_rar: str
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    _with_password(case, "pw-A")
    assert (await case.discard().handle(case.payload())).success is True
    before = case.archives()
    _with_password(case, "pw-B")  # A 没有留下
    assert case.metadata.id is not None

    result = await case.restore().handle(DiscardRestorePayload(metadata_id=case.metadata.id))

    assert result.success is False
    assert "pbkdf2" not in (result.error or "")  # 不把指纹 (盐与摘要) 写进任务结果
    assert "填回 rar 密码" in (result.error or "")
    assert "pw-A" not in (result.error or "") and "pw-B" not in (result.error or "")
    assert case.archives() == before
    fresh = await case.refreshed()
    assert fresh.discarded_at is not None and fresh.discard is not None
    assert not [p for p in case.root.rglob("*") if p.name.startswith(".amane-restore-")]


async def _set_password_id(repo: Repository, case: _Case, value: str) -> None:
    assert case.metadata.id is not None
    async with repo._write_session() as session:
        metadata = await session.get(Metadata, case.metadata.id)
        assert metadata is not None and metadata.discard is not None
        archives = [{**a, "password_id": value} for a in metadata.discard["archives"]]
        metadata.discard = {**metadata.discard, "archives": archives}
        session.add(metadata)
        await session.commit()


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_record_with_old_hmac_fingerprint_finds_password_in_history(
    repo: Repository, tmp_path: Path, fake_rar: str
) -> None:
    """升级前写下的 16 位 HMAC 指纹仍能在「当前 + 历史」密码里认出打包用的密码; 认不出照旧失败且不动记录."""
    case = await _make(repo, tmp_path, fake_rar)
    _with_password(case, "pw-A")
    assert (await case.discard().handle(case.payload())).success is True
    old_style = hmac.new(b"amane.discard.password-id.v1", b"pw-A", hashlib.sha256).hexdigest()[:16]
    await _set_password_id(repo, case, old_style)
    assert case.metadata.id is not None

    _with_password(case, "pw-B")
    failed = await case.restore().handle(DiscardRestorePayload(metadata_id=case.metadata.id))
    assert failed.success is False and "填回 rar 密码" in (failed.error or "")
    assert old_style not in (failed.error or "")

    _with_password(case, "pw-B", previous=["pw-X", "pw-A"])
    result = await case.restore().handle(DiscardRestorePayload(metadata_id=case.metadata.id))
    assert result.success is True, result.error
    case.untouched()


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_legacy_record_probes_history_passwords(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    _with_password(case, "pw-A")
    assert (await case.discard().handle(case.payload())).success is True
    await _make_legacy(repo, case)
    assert case.metadata.id is not None

    _with_password(case, "pw-B", previous=["pw-X", "pw-A"])
    result = await case.restore().handle(DiscardRestorePayload(metadata_id=case.metadata.id))

    assert result.success is True, result.error
    case.untouched()


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_legacy_record_without_any_working_password_fails(
    repo: Repository, tmp_path: Path, fake_rar: str
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    _with_password(case, "pw-A")
    assert (await case.discard().handle(case.payload())).success is True
    await _make_legacy(repo, case)
    assert case.metadata.id is not None

    _with_password(case, "pw-B", previous=["pw-X"])
    result = await case.restore().handle(DiscardRestorePayload(metadata_id=case.metadata.id))

    assert result.success is False
    assert "填回 rar 密码" in (result.error or "")
    assert "pw-" not in (result.error or "")
    assert case.archives() != []
    assert (await case.refreshed()).discarded_at is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_without_password_records_no_password_id(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar)

    assert (await case.discard().handle(case.payload())).success is True

    record = DiscardRecord.model_validate((await case.refreshed()).discard)
    assert record.archives[0].password_id is None


# ---- movie.nfo 副本: 弃置后 Emby 读得到完整元数据


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_writes_movie_nfo_when_only_this_film_in_folder(
    repo: Repository, tmp_path: Path, fake_rar: str
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    (case.folder / "ABC-123-trailer.mp4").write_bytes(b"trailer")

    result = await case.discard().handle(case.payload())

    assert result.success is True, result.error
    assert result.result is not None and result.result.movie_nfo == "written" and result.result.notes == []
    mirror = (case.folder / "movie.nfo").read_text(encoding="utf-8")
    assert "弃置" in mirror and "<title>T</title>" in mirror and "amane-movie-nfo" in mirror


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_skips_movie_nfo_when_folder_has_another_film(
    repo: Repository, tmp_path: Path, fake_rar: str
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    (case.folder / "ABC-124.mp4").write_bytes(b"another film")

    result = await case.discard().handle(case.payload())

    assert result.success is True, result.error
    assert result.result is not None and result.result.movie_nfo == "skipped_multi"
    assert result.result.notes and not (case.folder / "movie.nfo").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_keeps_foreign_movie_nfo_and_reports(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    (case.folder / "movie.nfo").write_text("<movie><title>别人写的</title></movie>", encoding="utf-8")

    result = await case.discard().handle(case.payload())

    assert result.success is True, result.error
    assert result.result is not None and result.result.movie_nfo == "skipped_foreign"
    assert any("movie.nfo" in note for note in result.result.notes)
    assert (case.folder / "movie.nfo").read_text(encoding="utf-8") == "<movie><title>别人写的</title></movie>"


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_reports_emby_made_nfo(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    (case.folder / "ABC-123-trailer.nfo").write_text("<movie><title>emby</title></movie>", encoding="utf-8")

    result = await case.discard().handle(case.payload())

    assert result.success is True, result.error
    assert result.result is not None and result.result.movie_nfo == "written"
    assert any("Emby" in note and "ABC-123-trailer.nfo" in note for note in result.result.notes)
    assert (case.folder / "ABC-123-trailer.nfo").exists()  # amane 不删


@pytest.mark.asyncio(loop_scope="function")
async def test_multi_disc_discard_writes_one_movie_nfo(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar, stems=("ABC-123.cd1", "ABC-123.cd2"))

    result = await case.discard().handle(case.payload())

    assert result.success is True, result.error
    assert result.result is not None and result.result.movie_nfo == "written"
    assert "弃置" in (case.folder / "movie.nfo").read_text(encoding="utf-8")


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_removes_movie_nfo_and_keeps_foreign_one(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    assert (await case.discard().handle(case.payload())).success is True
    assert (case.folder / "movie.nfo").exists()

    result = await case.restore().handle(DiscardRestorePayload(metadata_id=case.metadata.id or 0))

    assert result.success is True, result.error
    assert result.result is not None and result.result.movie_nfo == "removed"
    assert not (case.folder / "movie.nfo").exists()
    assert "弃置" not in (case.folder / "ABC-123.nfo").read_text(encoding="utf-8")


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_keeps_foreign_movie_nfo(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    (case.folder / "movie.nfo").write_text("<movie><title>别人写的</title></movie>", encoding="utf-8")
    assert (await case.discard().handle(case.payload())).success is True

    result = await case.restore().handle(DiscardRestorePayload(metadata_id=case.metadata.id or 0))

    assert result.success is True and result.result is not None and result.result.movie_nfo == "not_mirror"
    assert (case.folder / "movie.nfo").read_text(encoding="utf-8") == "<movie><title>别人写的</title></movie>"


@pytest.mark.asyncio(loop_scope="function")
async def test_clear_only_keeps_movie_nfo_without_discard_tag(
    repo: Repository, tmp_path: Path, fake_rar: str, outputs_store: None
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    assert (await case.discard().handle(case.payload())).success is True
    for archive in case.archives():
        archive.unlink()

    result = await case.restore().handle(DiscardRestorePayload(metadata_id=case.metadata.id or 0, clear_only=True))

    assert result.success is True, result.error
    assert result.result is not None and result.result.movie_nfo == "unchanged"
    mirror = (case.folder / "movie.nfo").read_text(encoding="utf-8")  # 文件没放回, 副本留着, 只是去掉「弃置」标签
    assert "弃置" not in mirror and "<title>" in mirror


@pytest.mark.asyncio(loop_scope="function")
async def test_movie_nfo_is_undoable_in_test_mode(
    repo: Repository, tmp_path: Path, fake_rar: str, test_mode_journal: ChangeJournal
) -> None:
    case = await _make(repo, tmp_path, fake_rar)

    assert (await case.discard().handle(case.payload())).success is True
    assert (case.folder / "movie.nfo").exists()

    created = [e for e in test_mode_journal.effective_entries() if e.path and e.path.endswith("movie.nfo")]
    assert created, "movie.nfo 没有记进测试模式账本"
    plan = plan_undo(test_mode_journal.effective_entries())
    for entry in created:
        undo_fs_entry(entry, plan.get(entry.seq))
    assert not (case.folder / "movie.nfo").exists()


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("name", ["movie.nfo", "Movie.nfo"])
async def test_sole_movie_nfo_survives_discard_and_restore(
    repo: Repository, tmp_path: Path, fake_rar: str, name: str
) -> None:
    case = await _make(repo, tmp_path, fake_rar, nfo=False)
    sole = case.folder / name
    sole.write_text('<?xml version="1.0" encoding="utf-8"?>\n<movie><title>T</title></movie>\n', encoding="utf-8")

    discarded = await case.discard().handle(case.payload())
    assert discarded.success is True, discarded.error
    assert discarded.result is not None and discarded.result.movie_nfo == "skipped_source"
    assert "弃置" in sole.read_text(encoding="utf-8")  # NFO 照常加标签, 但没有被当成副本

    restored = await case.restore().handle(DiscardRestorePayload(metadata_id=case.metadata.id or 0))

    assert restored.success is True, restored.error
    assert restored.result is not None and restored.result.movie_nfo == "not_mirror"
    assert sole.is_file() and "弃置" not in sole.read_text(encoding="utf-8")
    assert [p.name for p in case.folder.glob("*.nfo")] == [name]


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_in_flat_library_root_writes_no_movie_nfo(
    repo: Repository, tmp_path: Path, fake_rar: str
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    lib = case.library_root
    for child in list(case.folder.iterdir()):
        child.rename(lib / child.name)  # 平铺: 影片直接放在库根
    case.folder.rmdir()
    media = await repo.get_media_file_by_path(str(case.videos[0]))
    assert media is not None and media.id is not None
    await repo.update_media_file_path(media.id, str(lib / case.videos[0].name))
    flat = replace(
        case,
        folder=lib,
        videos=[lib / v.name for v in case.videos],
        subs=[lib / sub.name for sub in case.subs],
    )

    result = await flat.discard().handle(flat.payload())

    assert result.success is True, result.error
    assert result.result is not None and result.result.movie_nfo == "skipped_multi"
    assert not (lib / "movie.nfo").exists()


async def _discard_and_undo(case: _Case) -> Path:
    assert case.metadata.id is not None
    assert (await case.discard().handle(case.payload())).success is True
    restored = await case.restore().handle(DiscardRestorePayload(metadata_id=case.metadata.id))
    assert restored.success is True, restored.error
    [archive] = case.archives()
    return archive


def _trashed(case: _Case, name: str) -> list[Path]:
    return [p for p in case.root.parent.rglob(name) if TRASH_DIRNAME in p.parts]


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_again_after_undo_reuses_the_same_pack(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    """撤销弃置后视频没变: 直接沿用留下的视频包, 不用用户自己去删; 旁边的数据包重写, 旧的进回收目录."""
    case = await _make(repo, tmp_path, fake_rar)
    archive = await _discard_and_undo(case)
    before = archive.read_bytes()

    result = await case.discard().handle(case.payload())

    assert result.success is True, result.error
    assert archive.read_bytes() == before
    assert not _trashed(case, archive.name)
    assert not case.videos[0].exists()
    fresh = await case.refreshed()
    assert DiscardRecord.model_validate(fresh.discard).archives[0].archive_path == str(archive)


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_again_after_the_video_changed_repacks(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    """视频换过了: 旧包移进回收目录 (不删), 打新包."""
    case = await _make(repo, tmp_path, fake_rar)
    archive = await _discard_and_undo(case)
    before = archive.read_bytes()
    case.videos[0].write_bytes(VIDEO[::-1])

    result = await case.discard().handle(case.payload())

    assert result.success is True, result.error
    [old] = _trashed(case, archive.name)
    assert old.read_bytes() == before
    assert archive.read_bytes() != before


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_waits_for_organize_on_the_same_library(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    """(Q21) 同库整理持着库锁时弃置不动原文件, 等它做完再做."""
    case = await _make(repo, tmp_path, fake_rar)
    assert case.library.id is not None
    locks = LibraryTaskLocks()

    async with await locks.get(case.library.id):  # 整理执行期持着这把锁
        running = asyncio.create_task(DiscardHandler(repo, case.hot, library_locks=locks).handle(case.payload()))
        done, _ = await asyncio.wait({running}, timeout=1.0)
        assert not done
        case.untouched()
        assert (await case.refreshed()).discarded_at is None

    assert (await running).success
    assert not case.videos[0].exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_stuck_move_alerts_waits_and_finishes(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork, Q425) 弃置挪原文件时网络盘没有响应: 告警、接着等、这个库不起新的写; 恢复后做完, 只挪一次."""
    case = await _make(repo, tmp_path, fake_rar)
    released = threading.Event()
    calls: list[Path] = []
    real = Path.rename

    def rename(self: Path, target: Any) -> Path:
        if self == case.videos[0]:
            calls.append(self)
            released.wait(60)
        return real(self, target)

    monkeypatch.setattr(Path, "rename", rename)
    stall.use_limit(lambda: 0.3)
    alerts = AlertBoard()
    monitor = asyncio.create_task(watch_library_io(alerts, repo.list_libraries, every=0.05))
    locks = LibraryTaskLocks()
    try:
        first = asyncio.create_task(DiscardHandler(repo, case.hot, library_locks=locks).handle(case.payload()))
        await wait_until(lambda: bool(alerts.items()), timeout=LOAD_TOLERANT_TIMEOUT)
        again = await asyncio.wait_for(
            DiscardHandler(repo, case.hot, library_locks=locks).handle(case.payload()), LOAD_TOLERANT_TIMEOUT
        )
        assert again.postpone is not None and not first.done()
        released.set()
        result = await asyncio.wait_for(first, LOAD_TOLERANT_TIMEOUT)
        await wait_until(lambda: not alerts.items(), timeout=LOAD_TOLERANT_TIMEOUT)
    finally:
        released.set()
        monitor.cancel()
        stall.use_limit(None)

    assert result.success is True, result.error
    assert len(calls) == 1 and not case.videos[0].exists()
    assert (await case.refreshed()).discarded_at is not None
    assert await repo.get_media_file_by_path(str(case.videos[0])) is None
