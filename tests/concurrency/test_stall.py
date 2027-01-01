"""(fork, Q425) 片库读写卡住: 只读的放下不等, 写盘一直等并告警, 期间这个库不起新的写. 用挂起的系统调用模拟, 不碰真实片库."""

from __future__ import annotations

import asyncio
import os
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from amane.app.alerts import CODE_LIBRARY_IO_STUCK, AlertBoard
from amane.app.stall_monitor import watch_library_io
from amane.concurrency import detached, stall
from amane.concurrency.detached import Stalled
from amane.config import HotSettings
from amane.db.models import FacetKind, MediaFileStatus
from amane.db.repo_types import FacetRename
from amane.handlers import (
    LibraryTaskLocks,
    NfoFieldSyncHandler,
    NfoFieldSyncPayload,
    OrganizeHandler,
    OrganizePayload,
)
from amane.handlers._common import scan_library
from amane.handlers.file import _write_into_library
from amane.library import LibraryScan, fsops, scan_inventory
from amane.library.presence import RootState, confirm_missing
from amane.library.recycle import tree_size
from amane.organize.subtitles import discover_subtitles
from amane.utils.threads import existing_disk_path, path_exists, path_is_dir
from tests.helpers import wait_until

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from amane.db.repository import Repository
    from amane.media import ResourceStore

pytestmark = pytest.mark.asyncio(loop_scope="function")

LIMIT = 0.3
GIVE_UP = 20.0
"""单个等待最多多久: 修前是一直挂着."""


class _Hang:
    """让命中 ``match`` 的系统调用挂住, 直到 ``release``."""

    def __init__(self) -> None:
        self.released = threading.Event()
        self.entered = threading.Event()

    def on(self, monkeypatch: pytest.MonkeyPatch, owner: Any, name: str, match: Callable[[Any], bool]) -> None:
        real = getattr(owner, name)

        def call(target: Any, *args: Any, **kwargs: Any) -> Any:
            if match(target):
                self.entered.set()
                self.released.wait(60)
            return real(target, *args, **kwargs)

        monkeypatch.setattr(owner, name, call)


@pytest.fixture
def hang(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Hang]:
    stall.use_limit(lambda: LIMIT)
    monkeypatch.setattr(detached, "_LEAVE_S", 0.1)
    state = _Hang()
    yield state
    state.released.set()
    stall.use_limit(None)
    detached._ABANDONED.clear()
    detached._HELD_OFF.clear()


def _is(path: Path) -> Callable[[Any], bool]:
    return lambda target: os.fspath(target) == os.fspath(path)


# ---- 只读: 超时放下不等, 线程池不被占满


@pytest.mark.parametrize(
    ("call", "owner", "name"),
    [
        (path_is_dir, Path, "is_dir"),
        (path_exists, Path, "exists"),
        (existing_disk_path, Path, "exists"),
        (lambda p: discover_subtitles(p / "a.mp4", [".srt"]), Path, "is_dir"),
        (lambda p: scan_library(p, recursive=True, scan=LibraryScan()), Path, "glob"),
        (
            lambda p: scan_inventory(p, library_id=1, library_root=p, recursive=True, patterns=[], scan=LibraryScan()),
            os,
            "scandir",
        ),
    ],
    ids=["is_dir", "exists", "disk_path", "subtitles", "scan", "inventory"],
)
async def test_stalled_read_is_left_behind_and_the_pool_stays_free(
    tmp_path: Path, hang: _Hang, monkeypatch: pytest.MonkeyPatch, call: Any, owner: Any, name: str
) -> None:
    share = tmp_path / "share"
    share.mkdir()
    hang.on(monkeypatch, owner, name, _is(share))
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=2))

    for _ in range(4):  # 比线程池的名额多
        detached._ABANDONED.clear()
        detached._HELD_OFF.clear()
        with pytest.raises(Stalled):
            await asyncio.wait_for(call(share), GIVE_UP)

    assert await asyncio.wait_for(asyncio.to_thread(lambda: "free"), GIVE_UP) == "free"


async def test_stalled_presence_check_never_reports_absent(
    tmp_path: Path, hang: _Hang, monkeypatch: pytest.MonkeyPatch
) -> None:
    """核对「不在」超时按库根读不到算: 一条记录都不会据此删."""
    gone = tmp_path / "gone.mp4"
    hang.on(monkeypatch, os, "scandir", _is(tmp_path))

    report = await asyncio.wait_for(confirm_missing({1: str(gone)}, str(tmp_path)), GIVE_UP)

    assert report.root is RootState.UNREACHABLE
    assert (report.absent, report.unknown) == ([], [1])


async def test_reads_halfway_through_a_write_are_waited_for(
    tmp_path: Path, hang: _Hang, monkeypatch: pytest.MonkeyPatch
) -> None:
    """已经在改盘时, 查询不能放下: 抛出去会停在「搬了一半、库里没记」."""
    share = tmp_path / "share"
    share.mkdir()
    hang.on(monkeypatch, Path, "is_dir", _is(share))
    task = asyncio.create_task(stall.writes(path_is_dir)(share))

    await asyncio.sleep(LIMIT * 3)
    assert not task.done() and stall.held_up([tmp_path])
    hang.released.set()

    assert await asyncio.wait_for(task, GIVE_UP) is True
    assert not stall.stuck()


async def test_repeated_long_reads_leave_only_one_thread_behind(
    tmp_path: Path, hang: _Hang, monkeypatch: pytest.MonkeyPatch
) -> None:
    """遍历、逐个核对这类查询放下后同样记账: 盘一直没回应时不再一次开一条线程, 也不再次次等满时限."""
    calls: list[None] = []

    def read() -> str:
        calls.append(None)
        hang.released.wait(60)
        return "back"

    before = threading.active_count()
    with pytest.raises(Stalled):
        await asyncio.wait_for(stall.look_long(read, path=tmp_path), GIVE_UP)
    for look in (stall.look_long, stall.look_long, stall.look):
        started = time.monotonic()
        with pytest.raises(Stalled):
            await asyncio.wait_for(look(read, path=tmp_path), GIVE_UP)
        assert time.monotonic() - started < LIMIT / 2
    assert len(calls) == 1 and threading.active_count() <= before + 1

    detached._HELD_OFF[detached._drive(tmp_path)] = 0.0  # 等待期过了, 但放下的线程已到上限
    with monkeypatch.context() as patch:
        patch.setattr(detached, "_HARD_MAX", 1)
        with pytest.raises(Stalled):
            await asyncio.wait_for(stall.look_long(read, path=tmp_path), GIVE_UP)
    assert len(calls) == 1
    with pytest.raises(Stalled):  # 没到上限: 放一次新的去试
        await asyncio.wait_for(stall.look_long(read, path=tmp_path), GIVE_UP)
    assert len(calls) == 2

    hang.released.set()
    await wait_until(
        lambda: all(event.is_set() for events in detached._ABANDONED.values() for event in events), timeout=GIVE_UP
    )
    assert await asyncio.wait_for(stall.look_long(read, path=tmp_path), GIVE_UP) == "back"


@pytest.mark.parametrize("copy", [fsops.staged_copy, _write_into_library], ids=["staged_copy", "library_artifact"])
async def test_long_copy_is_stuck_only_while_no_chunk_moves(
    tmp_path: Path, hang: _Hang, monkeypatch: pytest.MonkeyPatch, copy: Callable[[Path, Path], None]
) -> None:
    """复制大文件 (跨卷搬移、预告片落库) 远超时限: 一块块在走不算卡住, 停在某一块上才算."""
    source, dest = tmp_path / "a.mp4", tmp_path / "b.mp4"
    source.write_bytes(b"x" * 16)
    seen: list[bool] = []

    def slow(reader: Any, writer: Any, length: int = 0) -> None:
        while chunk := reader.read(1):
            threading.Event().wait(LIMIT * 1.5 if len(seen) == 8 else LIMIT / 3)
            writer.write(chunk)
            seen.append(dest in stall.stuck())

    def whole(src: Path, dst: Path) -> None:  # 不经报进展的读端时, 整个复制是一步
        with src.open("rb") as reader, dst.open("wb") as writer:
            slow(reader, writer)

    monkeypatch.setattr(shutil, "copyfileobj", slow)
    monkeypatch.setattr(shutil, "copyfile", whole)
    copy(source, dest)

    assert dest.read_bytes() == source.read_bytes()
    assert seen == [index == 8 for index in range(16)]


async def test_counting_a_big_tree_reports_progress(tmp_path: Path, hang: _Hang) -> None:
    """清理回收目录前数大小: 文件多时远超时限, 每数一项都算进展."""
    for index in range(6):
        (tmp_path / f"{index}.bin").write_bytes(b"x")
    seen: list[bool] = []

    def each() -> None:
        threading.Event().wait(LIMIT / 3)
        seen.append(bool(stall.stuck()))

    with stall.watched(tmp_path):
        assert tree_size(tmp_path, each) == 6

    assert seen == [False] * 6


# ---- 写: 告警、接着等、恢复后撤; 同一个库不起新的写, 别的库照常


async def _library(repo: Repository, root: Path, number: str) -> tuple[int, int, Path]:
    source = root / "incoming" / f"{number}.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(number.encode())
    lib = await repo.create_library(name=root.name, path=str(root), write_nfo=False)
    meta = await repo.upsert_metadata(number=number, studio="Studio")
    assert lib.id is not None and meta.id is not None
    media = await repo.create_media_file(
        lib.id, path=str(source), number=number, status=MediaFileStatus.SCRAPED, metadata_id=meta.id
    )
    assert media.id is not None
    return lib.id, media.id, source


async def test_stuck_move_alerts_waits_and_holds_new_writes(
    repo: Repository,
    resource_store: ResourceStore,
    tmp_path: Path,
    hang: _Hang,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib, media, source = await _library(repo, tmp_path / "lib", "NSFS-039")
    other, other_media, _ = await _library(repo, tmp_path / "other", "NSFS-040")
    moved: list[str] = []
    real = Path.rename

    def count(self: Path, target: Any) -> Path:
        if self == source:
            moved.append(str(target))
        return real(self, target)

    monkeypatch.setattr(Path, "rename", count)
    hang.on(monkeypatch, Path, "rename", _is(source))
    locks = LibraryTaskLocks()
    organize = OrganizeHandler(repo, HotSettings(), resource_store, library_locks=locks)
    alerts = AlertBoard()
    monitor = asyncio.create_task(watch_library_io(alerts, repo.list_libraries, every=0.05))
    try:
        first = asyncio.create_task(organize.handle(OrganizePayload(library_id=lib, path=str(tmp_path / "lib"))))
        await wait_until(lambda: bool(alerts.items()), timeout=GIVE_UP)
        (alert,) = alerts.items()
        assert (alert.code, alert.params) == (CODE_LIBRARY_IO_STUCK, {"library": "lib"})
        assert not first.done()

        again = await asyncio.wait_for(
            organize.handle(OrganizePayload(library_id=lib, path=str(tmp_path / "lib"))), GIVE_UP
        )
        assert again.postpone is not None and "lib" in again.postpone
        elsewhere = await asyncio.wait_for(
            organize.handle(OrganizePayload(library_id=other, path=str(tmp_path / "other"))), GIVE_UP
        )
        assert elsewhere.success and elsewhere.result is not None and elsewhere.result.organized == 1

        hang.released.set()
        done = await asyncio.wait_for(first, GIVE_UP)
        await wait_until(lambda: not alerts.items(), timeout=GIVE_UP)
    finally:
        monitor.cancel()

    assert done.success and done.result is not None and (done.result.organized, done.result.failed) == (1, 0)
    row = await repo.get_media_file(media)
    assert row is not None and moved == [row.path]  # 只搬了一次, 库记录指着它
    assert Path(row.path).read_bytes() == b"NSFS-039" and not source.exists()
    assert await repo.get_organize_intent(media) is None
    assert (await repo.get_media_file(other_media)) is not None


async def test_stuck_nfo_write_alerts_and_finishes_once(
    repo: Repository, tmp_path: Path, hang: _Hang, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib, _media, video = await _library(repo, tmp_path / "lib", "NFS-001")
    nfo = video.with_suffix(".nfo")
    nfo.write_text("<movie>\n  <studio>Old</studio>\n</movie>\n", encoding="utf-8")
    row = (await repo.list_media_files(library_id=lib, limit=None))[0]
    assert row.metadata_id is not None
    hang.on(monkeypatch, Path, "write_bytes", lambda target: target.name.startswith(f"{nfo.name}."))
    payload = NfoFieldSyncPayload(
        renames=[FacetRename(kind=FacetKind.STUDIO, old="Old", new="New")], metadata_ids=[row.metadata_id]
    )
    handler = NfoFieldSyncHandler(repo, HotSettings())
    alerts = AlertBoard()
    monitor = asyncio.create_task(watch_library_io(alerts, repo.list_libraries, every=0.05))
    try:
        first = asyncio.create_task(handler.handle(payload))
        await wait_until(lambda: bool(alerts.items()), timeout=GIVE_UP)
        again = await asyncio.wait_for(handler.handle(payload), GIVE_UP)
        assert again.postpone is not None and not first.done()
        hang.released.set()
        done = await asyncio.wait_for(first, GIVE_UP)
        await wait_until(lambda: not alerts.items(), timeout=GIVE_UP)
    finally:
        monitor.cancel()

    assert done.success and done.result is not None and done.result.patched == 1
    assert "<studio>New</studio>" in nfo.read_text(encoding="utf-8")
