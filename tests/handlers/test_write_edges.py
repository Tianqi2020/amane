"""写盘边角: 整理记录被占用时排队补写; NFO 同步先锁后读、取消时等写线程、按实体改名; 合并标签的撤销."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.models import FacetKind
from amane.db.repo_types import FacetRename, MetadataFacetChange
from amane.handlers import NfoFieldSyncHandler, NfoFieldSyncPayload, reverse_sync_payloads
from amane.handlers._common import LibraryTaskLocks
from amane.organize import worklog
from amane.utils.settle import settle_before_cancel
from tests.handlers.test_nfo_field_sync import NEW, NFO, OLD, _film
from tests.helpers import wait_until

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_worklog_row_queued_while_locked_and_written_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, data = tmp_path / "out", tmp_path / "data"
    out.mkdir()
    log = worklog.OrganizeWorklog(out, None, "lib", str(out), data)
    real = worklog._write_rows

    def locked(*_: object) -> None:
        raise PermissionError("in use")

    with monkeypatch.context() as m:
        m.setattr(worklog, "_write_rows", locked)
        await log.record(worklog.WorkResult.ORGANIZED, number="AIAV-001", source="AIAV-001.mp4")
        await log.record(worklog.WorkResult.ORGANIZED, number="AIAV-002", source="AIAV-002.mp4")
    assert not (out / worklog.WORK_LOG_FILENAME).exists()
    monkeypatch.setattr(worklog, "_write_rows", real)

    await log.record(worklog.WorkResult.ORGANIZED, number="AIAV-003", source="AIAV-003.mp4")

    text = (out / worklog.WORK_LOG_FILENAME).read_text(encoding="utf-8-sig")
    # 原路径列里也带番号, 按番号列数
    assert [n for n in ("AIAV-001", "AIAV-002", "AIAV-003") if text.count(f"lib,{n},") == 1] == [
        "AIAV-001",
        "AIAV-002",
        "AIAV-003",
    ]
    assert text.index("AIAV-001") < text.index("AIAV-003")
    await log.record(worklog.WorkResult.ORGANIZED, number="AIAV-004", source="AIAV-004.mp4")  # 队列已清, 不重复补
    assert (out / worklog.WORK_LOG_FILENAME).read_text(encoding="utf-8-sig").count("lib,AIAV-001,") == 1


async def test_sync_reads_file_list_after_taking_the_lock(repo: Repository, tmp_path: Path) -> None:
    """整理持锁期间把文件挪走: 同步拿到锁后要改新位置的 NFO."""
    root = tmp_path / "lib"
    library = await repo.create_library(name="lib", path=str(root))
    assert library.id is not None
    meta_id, media_id, nfo = await _film(repo, library.id, root, "NFS-101", nfo=NFO)
    locks = LibraryTaskLocks()
    lock = await locks.get(library.id)
    payload = NfoFieldSyncPayload(
        renames=[FacetRename(kind=FacetKind.STUDIO, old=OLD, new=NEW)], metadata_ids=[meta_id]
    )

    async with lock:
        task = asyncio.create_task(NfoFieldSyncHandler(repo, HotSettings(), library_locks=locks).handle(payload))
        await wait_until(lambda: lock._waiters)
        moved = root / "moved"
        nfo.parent.rename(moved)
        await repo.update_media_file(media_id, path=str(moved / "NFS-101.mp4"))
    result = await task

    assert result.result is not None and result.result.patched == 1
    assert NEW in (moved / "NFS-101.nfo").read_text(encoding="utf-8")


async def test_sync_reads_film_names_after_taking_the_lock(repo: Repository, tmp_path: Path) -> None:
    """等锁期间这部片多了同一比对键的另一个标签 (已写进 NFO): 同步不能把它改掉."""
    root = tmp_path / "lib"
    library = await repo.create_library(name="lib", path=str(root))
    assert library.id is not None
    meta_id, _, nfo = await _film(repo, library.id, root, "NFS-201", nfo="<movie>\n  <tag>条件</tag>\n</movie>\n")
    await repo.upsert_metadata("NFS-201", tags=["新名"])
    locks = LibraryTaskLocks()
    payload = NfoFieldSyncPayload(
        renames=[FacetRename(kind=FacetKind.TAG, old="条件", new="新名")], metadata_ids=[meta_id]
    )

    lock = await locks.get(library.id)
    async with lock:
        task = asyncio.create_task(NfoFieldSyncHandler(repo, HotSettings(), library_locks=locks).handle(payload))
        await wait_until(lambda: lock._waiters)
        await repo.upsert_metadata("NFS-201", tags=["新名", "條件"])
        nfo.write_text("<movie>\n  <tag>新名</tag>\n  <tag>條件</tag>\n</movie>\n", encoding="utf-8")
    await task

    assert "<tag>條件</tag>" in nfo.read_text(encoding="utf-8")


async def test_cancel_waits_for_the_write_thread() -> None:
    release, finished = threading.Event(), threading.Event()

    def write() -> None:
        release.wait(5)
        finished.set()

    task = asyncio.create_task(settle_before_cancel(asyncio.to_thread(write)))
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.sleep(0.05)
    assert not task.done()  # 线程没停, 调用方 (持锁) 不能先走
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()


@pytest.mark.parametrize(
    ("actors", "expected"),
    [
        pytest.param(["新名", "條件"], "<tag>條件</tag>", id="片里另有一个字面相同比对键的标签: 不动"),
        pytest.param(["新名"], "<tag>新名</tag>", id="只是异体写法: 照旧改"),
    ],
)
async def test_rename_leaves_names_that_belong_to_another_entity(
    repo: Repository, tmp_path: Path, actors: list[str], expected: str
) -> None:
    root = tmp_path / "lib"
    library = await repo.create_library(name="lib", path=str(root))
    assert library.id is not None
    meta_id, _, nfo = await _film(repo, library.id, root, "NFS-102", nfo="<movie>\n  <tag>條件</tag>\n</movie>\n")
    await repo.upsert_metadata("NFS-102", tags=actors)
    payload = NfoFieldSyncPayload(
        renames=[FacetRename(kind=FacetKind.TAG, old="条件", new="新名")], metadata_ids=[meta_id]
    )

    await NfoFieldSyncHandler(repo, HotSettings()).handle(payload)

    assert expected in nfo.read_text(encoding="utf-8")


async def test_undoing_a_tag_merge_restores_every_old_name() -> None:
    change = MetadataFacetChange(metadata_id=1, before=["旧甲", "旧乙"], after=["合并后"])

    [payload] = reverse_sync_payloads(FacetKind.TAG, [change])

    rename = payload.renames[0]
    assert (rename.old, rename.new, rename.extra) == ("合并后", "旧甲", ["旧乙"])
    # (fork) 别的分类一次改名只对一个名字: 第一个照改名还原, 其余加回
    actors = reverse_sync_payloads(FacetKind.ACTOR, [change])
    assert [(p.renames[0].old, p.renames[0].new, p.renames[0].extra) for p in actors] == [
        ("合并后", "旧甲", []),
        ("", "旧乙", []),
    ]
