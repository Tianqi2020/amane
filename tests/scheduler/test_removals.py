"""监控报告的删除先核对再删行: 断线、数量异常、恢复, 以及真的删除仍然生效."""

import asyncio
import shutil
import time
from collections.abc import AsyncIterator, Iterable
from pathlib import Path

import pytest
import pytest_asyncio

from amane.app.alerts import AlertBoard
from amane.db.models import TaskType
from amane.db.repository import Repository
from amane.enums import LibraryAutomation, LibraryIngest
from amane.events import EventBus
from amane.handlers import scrape
from amane.library.watch_suspension import get_watch_suspension
from amane.scheduler import removals
from amane.scheduler.clouddrive import CloudDriveChange
from amane.scheduler.removals import MISSING_FILES_HELD_ALERT, RemovalQueue
from amane.scheduler.service import WatcherService
from tests.flaky_share import DISCONNECT_ERRORS, FlakyShare
from tests.helpers import LOAD_TOLERANT_TIMEOUT, await_for

pytestmark = pytest.mark.asyncio(loop_scope="function")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    root = tmp_path / "share"
    root.mkdir()
    return root


@pytest.fixture
def alerts(monkeypatch: pytest.MonkeyPatch) -> AlertBoard:
    board = AlertBoard()
    monkeypatch.setattr(scrape, "_alert_sink", board)
    return board


@pytest_asyncio.fixture(loop_scope="function")
async def service(repo: Repository) -> AsyncIterator[WatcherService]:
    service = WatcherService(
        repo,
        EventBus(),
        use_polling=True,
        debounce_seconds=0.1,
        check_interval=0.05,
        observer_timeout=0.1,
        revive_seconds=0.2,
    )
    service._removals._settle_seconds = 0.05
    service._removals._recheck_seconds = 0.1
    yield service
    await service.stop()


async def _library(repo: Repository, root: Path, count: int = 12, **kwargs) -> tuple[int, list[Path]]:
    lib = await repo.create_library(name="lib", path=str(root), automation=LibraryAutomation.WATCH, **kwargs)
    assert lib.id is not None
    paths = [root / f"d{i:02}" / f"ABC-{i:03}.mp4" for i in range(count)]
    for path in paths:
        path.parent.mkdir(parents=True)
        path.write_bytes(b"x" * 16)
        await repo.create_media_file(library_id=lib.id, path=str(path), size=16)
    return lib.id, paths


async def _left(repo: Repository) -> set[str]:
    return {Path(media.path).name for media in await repo.list_media_files(limit=None)}


async def _until_left(repo: Repository, expected: Iterable[Path]) -> None:
    names = {path.name for path in expected}

    async def matches() -> bool:
        return await _left(repo) == names

    assert await await_for(matches, timeout=LOAD_TOLERANT_TIMEOUT)


async def _until_idle(queue: RemovalQueue, library_id: int) -> None:
    async def idle() -> bool:
        return not queue.waiting(library_id)

    assert await await_for(idle, timeout=LOAD_TOLERANT_TIMEOUT)


@pytest.mark.parametrize("kind", sorted(DISCONNECT_ERRORS))
async def test_poll_disconnect_keeps_rows_then_real_delete_works(service, repo, root, monkeypatch, kind):
    """整条链路: 遍历中途断线一行不删; 恢复后新文件入库, 删一个文件与一个目录都从库里移除."""
    lib_id, paths = await _library(repo, root)
    share = FlakyShare(root, monkeypatch, kind)
    await service.start()
    await service.wait_native_ready()
    share.drop_after(20)
    await asyncio.sleep(1.0)
    assert share.down
    assert len(await _left(repo)) == len(paths)

    share.reconnect()
    new = root / "d00" / "NEW-001.mp4"
    new.write_bytes(b"y")
    paths[1].unlink()
    shutil.rmtree(paths[2].parent)
    await _until_left(repo, [new, *(p for p in paths if p not in (paths[1], paths[2]))])
    assert not service._removals.waiting(lib_id)


async def test_delete_events_during_disconnect_wait_for_recovery(service, repo, root, monkeypatch, alerts):
    """删除事件在断线期间到达 (原生观察器的情形): 留着, 恢复后发现文件都在就作罢."""
    lib_id, paths = await _library(repo, root)
    share = FlakyShare(root, monkeypatch, "bad_netpath")
    share.disconnect()
    for path in paths:
        service._on_dir_deleted_sync(path.parent, lib_id)
    await asyncio.sleep(0.5)
    assert len(await _left(repo)) == len(paths)
    assert service._removals.waiting(lib_id) == {str(path) for path in paths}
    assert alerts.items() == []  # 读不到的等恢复即可, 不提醒

    share.reconnect()
    paths[3].unlink()
    await _until_left(repo, [p for p in paths if p != paths[3]])
    await _until_idle(service._removals, lib_id)


async def test_mass_disappearance_is_held_and_alerted(service, repo, root, tmp_path, alerts):
    """库根可达但一次少了一大批: 不删并提醒; 文件回来后提醒消失, 行都在."""
    lib_id, paths = await _library(repo, root)
    aside = tmp_path / "aside"
    aside.mkdir()
    for path in paths[:8]:
        path.parent.rename(aside / path.parent.name)
        service._on_dir_deleted_sync(path.parent, lib_id)

    async def alerted() -> bool:
        return bool(alerts.items())

    assert await await_for(alerted, timeout=LOAD_TOLERANT_TIMEOUT)
    [alert] = alerts.items()
    assert (alert.code, alert.params) == (MISSING_FILES_HELD_ALERT, {"library": "lib", "count": "8", "reason": "mass"})
    assert len(await _left(repo)) == len(paths)

    for path in paths[:8]:
        (aside / path.parent.name).rename(path.parent)
    await _until_idle(service._removals, lib_id)
    assert alerts.items() == []
    assert len(await _left(repo)) == len(paths)


async def test_held_rows_are_removed_once_count_is_normal(service, repo, root, tmp_path, alerts):
    """回来一部分、剩下的数量正常: 确认不在的照删."""
    lib_id, paths = await _library(repo, root)
    aside = tmp_path / "aside"
    aside.mkdir()
    for path in paths[:8]:
        path.parent.rename(aside / path.parent.name)
        service._on_dir_deleted_sync(path.parent, lib_id)

    async def held() -> bool:
        return bool(alerts.items())

    assert await await_for(held, timeout=LOAD_TOLERANT_TIMEOUT)
    for path in paths[:6]:
        (aside / path.parent.name).rename(path.parent)
    await _until_left(repo, [*paths[:6], *paths[8:]])
    await _until_idle(service._removals, lib_id)
    assert alerts.items() == []


async def test_trickling_deletes_are_counted_together(service, repo, root, monkeypatch):
    """分批到达、每批都在上限以内: 窗口内合计超限即停, 窗口过去后继续."""
    lib_id, paths = await _library(repo, root)
    for path in paths[:3]:
        path.unlink()
        service._on_file_deleted_sync(path, lib_id)
    await _until_left(repo, paths[3:])
    for path in paths[3:6]:
        path.unlink()
        service._on_file_deleted_sync(path, lib_id)
    await asyncio.sleep(0.5)
    assert len(await _left(repo)) == len(paths) - 3
    monkeypatch.setattr(removals, "RECENT_WINDOW_SECONDS", 0.0)
    await _until_left(repo, paths[6:])


async def test_file_replaced_in_place_keeps_row_and_rescans(service, repo, root):
    """报了删除但同名文件已换成别的内容: 不删行 (不丢刮削关联), 排一次扫描更新大小."""
    lib_id, paths = await _library(repo, root)
    paths[0].write_bytes(b"y" * 99)
    service._on_file_deleted_sync(paths[0], lib_id)
    service._on_file_deleted_sync(paths[1], lib_id)  # 内容没变, 不排扫描
    await _until_idle(service._removals, lib_id)
    assert len(await _left(repo)) == len(paths)
    tasks = await repo.list_tasks()
    assert [(task.type, task.payload["path"]) for task in tasks] == [(TaskType.REFRESH, str(paths[0].parent))]


async def test_suspended_paths_are_ignored(service, repo, root):
    """测试模式还原期间的删除事件照旧忽略, 不留到之后再删."""
    lib_id, paths = await _library(repo, root)
    paths[0].unlink()
    async with get_watch_suspension().suspend([str(root)], grace=0):
        service._on_file_deleted_sync(paths[0], lib_id)
    assert not service._removals.waiting(lib_id)
    assert len(await _left(repo)) == len(paths)


async def test_removed_library_is_forgotten(service, repo, root, monkeypatch):
    lib_id, paths = await _library(repo, root)
    FlakyShare(root, monkeypatch).disconnect()
    service._on_dir_deleted_sync(paths[0].parent, lib_id)
    assert service._removals.waiting(lib_id)
    service.remove_library(lib_id)
    assert not service._removals.waiting(lib_id)


async def test_saving_library_settings_keeps_waiting_removals(service, repo, root, monkeypatch):
    """保存库设置会重建监控与基线: 搁置的删除不会再报告, 不能丢."""
    lib_id, paths = await _library(repo, root)
    await service.start()
    await service.wait_native_ready()
    share = FlakyShare(root, monkeypatch, "bad_netpath")
    share.disconnect()
    service._on_file_deleted_sync(paths[0], lib_id)
    library = await repo.get_library(lib_id)
    assert library is not None
    service.sync_library(library)
    await service.wait_native_ready()
    assert service._removals.waiting(lib_id)
    share.reconnect()
    paths[0].unlink()
    await _until_left(repo, paths[1:])

    share.disconnect()
    service._on_file_deleted_sync(paths[1], lib_id)
    library = await repo.update_library(lib_id, automation=LibraryAutomation.NONE)
    assert library is not None
    service.sync_library(library)
    assert not service._removals.waiting(lib_id)


async def test_debounce_loop_survives_errors(service, repo, root, monkeypatch):
    """循环里一次出错不能让之后的文件事件都没人处理."""
    _, paths = await _library(repo, root)
    await service.start()
    await service.wait_native_ready()
    assert service._watcher is not None
    real = service._watcher.has_dead_watches
    failures = iter([RuntimeError("dictionary changed size during iteration")])

    def flaky() -> bool:
        if (exc := next(failures, None)) is not None:
            raise exc
        return real()

    monkeypatch.setattr(service._watcher, "has_dead_watches", flaky)
    await asyncio.sleep(0.5)
    paths[0].unlink()
    await _until_left(repo, paths[1:])


class TestMoves:
    """轮询报告的移动: 行跟着文件走, 不丢刮削关联."""

    @staticmethod
    async def _ids(repo: Repository) -> dict[str, int | None]:
        return {media.path: media.id for media in await repo.list_media_files(limit=None)}

    async def _until_ids(self, repo: Repository, expected: dict[Path, int | None]) -> None:
        async def matches() -> bool:
            return await self._ids(repo) == {str(path): media_id for path, media_id in expected.items()}

        assert await await_for(matches, timeout=LOAD_TOLERANT_TIMEOUT)

    async def test_renamed_directory_keeps_rows(self, service, repo, root, monkeypatch):
        """目录改名: 逐个文件核对很慢时, 原来的行也不会先被当成删除."""
        lib = await repo.create_library(name="lib", path=str(root), automation=LibraryAutomation.WATCH)
        assert lib.id is not None
        paths = [root / "old" / f"ABC-{i:03}.mp4" for i in range(5)]
        paths[0].parent.mkdir()
        for path in paths:
            path.write_bytes(b"x" * 16)
            await repo.create_media_file(library_id=lib.id, path=str(path), size=16)
        ids = await self._ids(repo)
        await service.start()
        await service.wait_native_ready()
        assert service._watcher is not None
        [handler] = service._watcher._handlers
        real = handler._matches

        def slow(path: Path) -> bool:
            time.sleep(0.15)
            return real(path)

        monkeypatch.setattr(handler, "_matches", slow)
        paths[0].parent.rename(root / "new")
        await self._until_ids(repo, {root / "new" / path.name: ids[str(path)] for path in paths})

    async def test_moved_over_tracked_file(self, service, repo, root):
        """移过去盖掉另一个已登记的文件: 留下移来的行, 被盖掉的行删除."""
        _, paths = await _library(repo, root, 6)
        paths[1].write_bytes(b"y" * 30)
        ids = await self._ids(repo)
        await service.start()
        await service.wait_native_ready()
        paths[0].replace(paths[1])
        await self._until_ids(repo, {paths[1]: ids[str(paths[0])], **{p: ids[str(p)] for p in paths[2:]}})

    async def test_relayed_rename_keeps_both_rows(self, service, repo, root):
        """B 改成 C、A 又改成 B: 两行各跟各的文件."""
        _, paths = await _library(repo, root, 6)
        paths[1].write_bytes(b"y" * 30)
        ids = await self._ids(repo)
        await service.start()
        await service.wait_native_ready()
        moved = paths[1].with_name("NEW-001.mp4")
        paths[1].rename(moved)
        paths[0].rename(paths[1])
        await self._until_ids(
            repo,
            {moved: ids[str(paths[1])], paths[1]: ids[str(paths[0])], **{p: ids[str(p)] for p in paths[2:]}},
        )

    async def test_moved_over_file_being_organized(self, service, repo, root):
        """目标行有未收尾的整理意图: 不删它, 源路径交给核对队列."""
        lib_id, paths = await _library(repo, root, 6)
        ids = await self._ids(repo)
        busy = ids[str(paths[1])]
        assert busy is not None
        await repo.begin_organize_intent(
            busy,
            source_path=str(paths[1]),
            dest_path=str(root / "x.mp4"),
            library_root=str(root),
            dest_library_id=None,
            move_mode="move",
        )
        paths[0].replace(paths[1])
        await service._on_file_moved(paths[0], paths[1], lib_id)
        assert service._removals.waiting(lib_id) == {str(paths[0])}
        await _until_left(repo, paths[1:])


async def test_database_error_is_retried(service, repo, root, monkeypatch):
    lib_id, paths = await _library(repo, root)
    paths[0].unlink()
    real = repo.list_media_files
    failures = iter([RuntimeError("database is locked")])

    async def flaky(*args, **kwargs):
        if "library_id" in kwargs and (exc := next(failures, None)) is not None:
            raise exc
        return await real(*args, **kwargs)

    monkeypatch.setattr(repo, "list_media_files", flaky)
    service._on_file_deleted_sync(paths[0], lib_id)
    await _until_left(repo, paths[1:])


class TestCloudDrive:
    @pytest_asyncio.fixture(loop_scope="function")
    async def seeded(self, service, repo, root) -> tuple[int, list[Path]]:
        seeded = await _library(repo, root, ingest=LibraryIngest.CLOUDDRIVE, cloud_path="/115open/lib")
        await service.start()
        return seeded

    @staticmethod
    def _delete(name: str, *, is_dir: bool) -> list[CloudDriveChange]:
        return [CloudDriveChange(action="delete", is_dir=is_dir, source_file=f"/115open/lib{name}")]

    async def test_delete_waits_while_mount_is_down(self, service, repo, root, seeded, monkeypatch):
        lib_id, paths = seeded
        share = FlakyShare(root, monkeypatch, "drive_gone")
        share.disconnect()
        await service.ingest_clouddrive(self._delete("/d00", is_dir=True))
        await service.ingest_clouddrive(self._delete("/d01/ABC-001.mp4", is_dir=False))
        assert len(await _left(repo)) == len(paths)
        share.reconnect()
        shutil.rmtree(paths[0].parent)
        await _until_left(repo, paths[1:])  # d01 里的文件其实还在
        await _until_idle(service._removals, lib_id)

    async def test_delete_applies_immediately_when_reachable(self, service, repo, seeded):
        """明确的删除事件不核对磁盘: 本地挂载的目录缓存可能还列着它."""
        _, paths = seeded
        await service.ingest_clouddrive(self._delete("/d00", is_dir=True))
        assert await _left(repo) == {path.name for path in paths[1:]}

    async def test_root_delete_is_ignored(self, service, repo, seeded):
        _, paths = seeded
        await service.ingest_clouddrive(self._delete("", is_dir=True))
        assert len(await _left(repo)) == len(paths)

    @pytest.mark.parametrize("destination", ["/115open/renamed", "/115open/other/lib"])
    async def test_root_rename_is_ignored(self, service, repo, seeded, tmp_path, destination):
        """库根被改名或移进另一个库: 库设置里的路径也失效了, 不能当成文件逐个没了."""
        lib_id, paths = seeded
        (tmp_path / "other").mkdir()
        other = await repo.create_library(
            name="other",
            path=str(tmp_path / "other"),
            automation=LibraryAutomation.WATCH,
            ingest=LibraryIngest.CLOUDDRIVE,
            cloud_path="/115open/other",
        )
        service.sync_library(other)
        change = CloudDriveChange(
            action="rename", is_dir=True, source_file="/115open/lib", destination_file=destination
        )
        await service.ingest_clouddrive([change])
        assert {media.library_id for media in await repo.list_media_files(limit=None)} == {lib_id}
        assert len(await _left(repo)) == len(paths)

    @pytest.mark.parametrize("is_dir", [True, False])
    async def test_rename_out_of_library(self, service, repo, root, seeded, monkeypatch, is_dir):
        """移到库外等同删除: 挂载可达时立即生效, 不可达时等恢复后核对."""
        _, paths = seeded

        def moved_out(index: int) -> list[CloudDriveChange]:
            source = f"/115open/lib/d{index:02}" + ("" if is_dir else f"/ABC-{index:03}.mp4")
            return [CloudDriveChange(action="rename", is_dir=is_dir, source_file=source, destination_file="/away/x")]

        await service.ingest_clouddrive(moved_out(0))
        assert await _left(repo) == {path.name for path in paths[1:]}
        share = FlakyShare(root, monkeypatch, "drive_gone")
        share.disconnect()
        await service.ingest_clouddrive(moved_out(1))
        assert len(await _left(repo)) == len(paths) - 1
        share.reconnect()
        paths[1].unlink()
        await _until_left(repo, paths[2:])
