"""监控报告的删除先核对再删行: 断线、数量异常、恢复, 以及真的删除仍然生效."""

import asyncio
import shutil
import time
from collections.abc import AsyncIterator, Iterable
from pathlib import Path

import pytest
import pytest_asyncio

from amane import failures
from amane.app.alerts import AlertBoard
from amane.db.models import MediaFileStatus, TaskStatus, TaskType
from amane.db.raw_archive import ArchiveWriteError
from amane.db.repository import Repository
from amane.enums import LibraryAutomation, LibraryIngest
from amane.events import EventBus
from amane.handlers import scrape
from amane.handlers.missing_files import judge_missing
from amane.handlers.models import RefreshPayload, ScanMode
from amane.handlers.refresh import RefreshHandler
from amane.library.watch_suspension import get_watch_suspension
from amane.scheduler import removals
from amane.scheduler import service as service_module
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

    async def dropped() -> bool:
        return share.down

    assert await await_for(dropped, timeout=LOAD_TOLERANT_TIMEOUT)
    await asyncio.sleep(0.5)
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

    async def checked() -> bool:  # 核对过一次: 目录换成了其中登记的文件
        return service._removals.waiting(lib_id) == {str(path) for path in paths}

    assert await await_for(checked, timeout=LOAD_TOLERANT_TIMEOUT)
    assert len(await _left(repo)) == len(paths)
    assert alerts.items() == []  # 读不到的等恢复即可, 不提醒

    paths[3].unlink()
    share.reconnect()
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
    paths[0].unlink()
    share.reconnect()
    await _until_left(repo, paths[1:])

    share.disconnect()
    service._on_file_deleted_sync(paths[1], lib_id)
    library = await repo.update_library(lib_id, automation=LibraryAutomation.NONE)
    assert library is not None
    service.sync_library(library)
    assert not service._removals.waiting(lib_id)


async def test_waiting_includes_paths_being_checked(service, repo, root, monkeypatch):
    lib_id, paths = await _library(repo, root)
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow(*args, **kwargs):
        entered.set()
        await release.wait()
        return await judge_missing(*args, **kwargs)

    monkeypatch.setattr(removals, "judge_missing", slow)
    service._on_file_deleted_sync(paths[0], lib_id)
    await asyncio.wait_for(entered.wait(), LOAD_TOLERANT_TIMEOUT)
    assert service._removals.waiting(lib_id) == {str(paths[0])}
    release.set()
    await _until_idle(service._removals, lib_id)


async def test_file_moved_in_while_checking_is_kept(service, repo, root, monkeypatch):
    """核对认定 B 不在之后、删行之前, A 移到了 B: 删的是原来那一行, 不是此刻占着 B 的行."""
    lib_id, paths = await _library(repo, root)

    async def judge(*args, **kwargs):
        verdict = await judge_missing(*args, **kwargs)
        await repo.delete_media_file(verdict.removable[0].id)
        paths[1].rename(paths[0])
        await service._on_file_moved(paths[1], paths[0], lib_id)
        return verdict

    monkeypatch.setattr(removals, "judge_missing", judge)
    paths[0].unlink()
    service._on_file_deleted_sync(paths[0], lib_id)
    await _until_idle(service._removals, lib_id)
    assert await _left(repo) == {paths[0].name, *(p.name for p in paths[2:])}


async def test_debounce_loop_survives_errors(service, repo, root, monkeypatch):
    """循环里一次出错不能让之后的文件事件都没人处理."""
    _, paths = await _library(repo, root)
    await service.start()
    await service.wait_native_ready()
    assert service._watcher is not None
    real = service._watcher.has_dead_watches
    failed: list[RuntimeError] = []

    def flaky() -> bool:
        if not failed:
            failed.append(RuntimeError("dictionary changed size during iteration"))
            raise failed[0]
        return real()

    monkeypatch.setattr(service._watcher, "has_dead_watches", flaky)

    async def raised() -> bool:
        return bool(failed)

    assert await await_for(raised, timeout=LOAD_TOLERANT_TIMEOUT)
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

    @staticmethod
    async def _scraped(repo: Repository, root: Path) -> tuple[int, Path, int, int]:
        lib = await repo.create_library(name="lib", path=str(root), automation=LibraryAutomation.SCRAPE)
        path = root / "ABC-001.mp4"
        path.write_bytes(b"x" * 16)
        assert lib.id is not None
        row = await repo.create_media_file(library_id=lib.id, path=str(path), number="ABC-001", size=16)
        meta = await repo.upsert_metadata("ABC-001", title="t")
        assert row.id is not None and meta.id is not None
        await repo.update_media_file(row.id, metadata_id=meta.id, status=MediaFileStatus.SCRAPED)
        return lib.id, path, row.id, meta.id

    async def test_rename_to_another_number_is_recognised_again(self, service, repo, root):
        lib_id, path, row_id, _ = await self._scraped(repo, root)
        moved = path.with_name("ABC-008.mp4")
        path.rename(moved)

        await service._on_file_moved(path, moved, lib_id)

        row = await repo.get_media_file(row_id)
        assert row is not None
        assert (row.path, row.number, row.metadata_id) == (str(moved), "ABC-008", None)
        assert row.status == MediaFileStatus.PENDING
        [task] = await repo.list_tasks()
        assert (task.payload["media_file_id"], task.payload["number"]) == (row_id, "ABC-008")

    async def test_move_across_directories_reported_as_delete_and_create_agrees(self, service, repo, root):
        lib_id, path, _, _ = await self._scraped(repo, root)
        moved = root / "sub" / "ABC-008.mp4"
        moved.parent.mkdir()
        path.rename(moved)

        await service._on_file_deleted(path)
        await service._on_file_found(moved, lib_id)

        [row] = await repo.list_media_files(limit=None)
        assert (row.path, row.number, row.metadata_id) == (str(moved), "ABC-008", None)
        [task] = await repo.list_tasks()
        assert task.payload["number"] == "ABC-008"

    async def test_rename_keeping_the_number_keeps_the_binding(self, service, repo, root):
        lib_id, path, row_id, meta_id = await self._scraped(repo, root)
        moved = path.with_name("ABC-001-C.mp4")
        path.rename(moved)

        await service._on_file_moved(path, moved, lib_id)

        row = await repo.get_media_file(row_id)
        assert row is not None
        assert (row.path, row.number, row.metadata_id) == (str(moved), "ABC-001", meta_id)
        assert await repo.list_tasks() == []

    async def test_rename_back_to_the_films_own_number_keeps_the_binding(self, service, repo, root):
        """行上没记番号 (扫描建的行), 文件名原来认不出: 改成影片自己的番号不解绑."""
        lib_id, path, row_id, meta_id = await self._scraped(repo, root)
        odd = path.with_name("最喜欢的一部.mp4")
        path.rename(odd)
        await repo.update_media_file(row_id, path=str(odd))
        await repo.update_media_file(row_id, number=None)
        moved = path.with_name("abc-001.mp4")
        odd.rename(moved)

        await service._on_file_moved(odd, moved, lib_id)

        row = await repo.get_media_file(row_id)
        assert row is not None
        assert (row.metadata_id, row.status) == (meta_id, MediaFileStatus.SCRAPED)
        assert await repo.list_tasks() == []

    async def test_rename_during_organize_only_moves_the_path(self, service, repo, root, alerts):
        lib_id, path, row_id, meta_id = await self._scraped(repo, root)
        moved = path.with_name("ABC-008.mp4")
        await repo.begin_organize_intent(
            row_id,
            source_path=str(path),
            dest_path=str(moved),
            library_root=str(root),
            dest_library_id=None,
            move_mode="move",
        )
        path.rename(moved)

        failures.bind(alerts)
        try:
            await service._on_file_moved(path, moved, lib_id)
        finally:
            failures.bind(None)

        row = await repo.get_media_file(row_id)
        assert row is not None
        assert (row.path, row.number, row.metadata_id) == (str(moved), "ABC-001", meta_id)
        assert await repo.list_tasks() == []
        [alert] = alerts.items()
        assert "没按新番号重认" in alert.params["title"]

    async def test_rename_is_not_renumbered_when_the_record_cannot_be_archived(
        self, service, repo, root, alerts, monkeypatch
    ):
        lib_id, path, row_id, meta_id = await self._scraped(repo, root)
        moved = path.with_name("ABC-008.mp4")
        path.rename(moved)

        def fail(**_):
            raise ArchiveWriteError(OSError("disk full"))

        monkeypatch.setattr(service_module, "record_field_change", fail)
        failures.bind(alerts)
        try:
            await service._on_file_moved(path, moved, lib_id)
        finally:
            failures.bind(None)

        row = await repo.get_media_file(row_id)
        assert row is not None
        assert (row.path, row.number, row.metadata_id) == (str(moved), "ABC-001", meta_id)
        assert await repo.list_tasks() == []
        [alert] = alerts.items()
        assert "没按新番号重认" in alert.params["title"]

    async def test_skipped_file_stays_skipped(self, service, repo, root):
        lib_id, path, row_id, _ = await self._scraped(repo, root)
        await repo.update_media_file(row_id, status=MediaFileStatus.SKIP)
        moved = path.with_name("ABC-008.mp4")
        path.rename(moved)

        await service._on_file_moved(path, moved, lib_id)

        row = await repo.get_media_file(row_id)
        assert row is not None
        assert (row.number, row.metadata_id, row.status) == ("ABC-008", None, MediaFileStatus.SKIP)
        assert await repo.list_tasks() == []

    async def test_renumbering_again_cancels_the_waiting_scrape_and_old_reviews(self, service, repo, root):
        lib_id, path, row_id, meta_id = await self._scraped(repo, root)
        await repo.hold_series_folder(row_id, meta_id, "x", None, None, None)
        first, second = path.with_name("ABC-008.mp4"), path.with_name("ABC-009.mp4")
        path.rename(first)
        await service._on_file_moved(path, first, lib_id)
        first.rename(second)

        await service._on_file_moved(first, second, lib_id)

        tasks = {task.payload["number"]: task.status for task in await repo.list_tasks()}
        assert tasks == {"ABC-008": TaskStatus.FAILED, "ABC-009": TaskStatus.QUEUED}
        assert await repo.get_series_folder_review_by_media(row_id) is None

    async def test_target_registered_under_another_number_does_not_inherit_the_film(self, service, repo, root):
        lib_id, path, row_id, _ = await self._scraped(repo, root)
        moved = path.with_name("ABC-008.mp4")
        path.rename(moved)
        target = await repo.create_media_file(library_id=lib_id, path=str(moved), size=16)

        await service._on_file_moved(path, moved, lib_id)

        assert target.id is not None
        kept = await repo.get_media_file(target.id)
        assert kept is not None and kept.metadata_id is None
        assert kept.status == MediaFileStatus.PENDING
        assert await repo.get_media_file(row_id) is None

    async def test_rename_to_a_name_without_a_number_is_left_alone_and_reported(self, service, repo, root, alerts):
        lib_id, path, row_id, meta_id = await self._scraped(repo, root)
        moved = path.with_name("最喜欢的一部.mp4")
        path.rename(moved)

        failures.bind(alerts)
        try:
            await service._on_file_moved(path, moved, lib_id)
        finally:
            failures.bind(None)

        row = await repo.get_media_file(row_id)
        assert row is not None
        assert (row.path, row.number, row.metadata_id) == (str(moved), "ABC-001", meta_id)
        assert row.status == MediaFileStatus.SCRAPED
        assert await repo.list_tasks() == []
        [alert] = alerts.items()
        assert "认不出番号" in alert.params["title"]

    async def test_replaced_in_place_keeps_scraped_row(self, service, repo, root):
        """转封装或换版本: 先写临时文件 (已登记), 再改名盖掉原文件. 留下刮削过的原行, 排一次扫描更新大小."""
        _, paths = await _library(repo, root, 6)
        ids = await self._ids(repo)
        fresh = paths[1].with_name("ABC-001.new.mp4")
        fresh.write_bytes(b"y" * 30)
        await repo.create_media_file(library_id=1, path=str(fresh), size=30)
        await service.start()
        await service.wait_native_ready()
        fresh.replace(paths[1])
        await self._until_ids(repo, {p: ids[str(p)] for p in paths})
        await _until_idle(service._removals, 1)
        assert {task.payload["path"] for task in await repo.list_tasks()} == {str(paths[1].parent)}

    async def test_many_targets_registered_first_do_not_alert(self, service, repo, root, alerts):
        """改名后先扫描、移动事件后到, 数量超过自动删除的上限: 旧行并入新行, 不搁置也不提醒."""
        lib_id, paths = await _library(repo, root, 12)
        moved = [root / "new" / path.name for path in paths]
        moved[0].parent.mkdir()
        for path, dest in zip(paths, moved, strict=True):
            path.rename(dest)
            await repo.create_media_file(library_id=lib_id, path=str(dest), size=16)
        for path, dest in zip(paths, moved, strict=True):
            await service._on_file_moved(path, dest, lib_id)
        await _until_idle(service._removals, lib_id)
        assert set(await self._ids(repo)) == {str(dest) for dest in moved}
        assert alerts.items() == []

    async def test_source_still_on_disk_is_not_merged(self, service, repo, root):
        """报了移动但源文件还在 (同样大小): 两行都留着, 不搬刮削关联."""
        lib_id, paths = await _library(repo, root, 6)
        ids = await self._ids(repo)
        meta = await repo.upsert_metadata("ABC-000", title="t")
        source, target = ids[str(paths[0])], ids[str(paths[1])]
        assert source is not None and target is not None
        await repo.update_media_file(source, metadata_id=meta.id, status=MediaFileStatus.SCRAPED)
        await service._on_file_moved(paths[0], paths[1], lib_id)
        await _until_idle(service._removals, lib_id)
        assert await self._ids(repo) == ids
        kept = await repo.get_media_file(target)
        assert kept is not None and kept.metadata_id is None

    async def test_late_event_registers_untracked_target(self, service, repo, root):
        """迟到的 A→B: A 上已是别的文件 (那一行不动), B 上的文件还没登记过则登记."""
        lib_id, paths = await _library(repo, root, 6)
        ids = await self._ids(repo)
        target = root / "B-001.mp4"
        target.write_bytes(b"y" * 30)
        await service._on_file_moved(paths[0], target, lib_id)
        after = await self._ids(repo)
        assert after.keys() == {*ids, str(target)}
        assert {path: after[path] for path in ids} == ids

    @pytest.mark.parametrize("size", [16, None])
    @pytest.mark.parametrize("same_file", [True, False])
    async def test_target_registered_first_inherits_scrape(
        self, service, repo, root, same_file: bool, size: int | None
    ):
        """扫描先登记了移动后的位置 (还没刮削), 移动事件后到: 补上原行的刮削关联. 目标不是这份文件时不补.

        没有大小可比的行 (``.strm``) 只看目标在、源不在.
        """
        lib_id, paths = await _library(repo, root, 6)
        meta = await repo.upsert_metadata("ABC-001", title="t")  # 与目标名同一番号, 关联才跟过去
        source = await repo.get_media_file_by_path(str(paths[0]))
        target = await repo.get_media_file_by_path(str(paths[1]))
        assert source is not None and source.id is not None and target is not None and target.id is not None
        await repo.update_media_file(source.id, metadata_id=meta.id, status=MediaFileStatus.SCRAPED, size=size)
        paths[0].unlink() if same_file else paths[0].replace(paths[1])
        if not same_file:
            paths[1].write_bytes(b"y" * 30)
        await service._on_file_moved(paths[0], paths[1], lib_id)
        await _until_left(repo, paths[1:])
        kept = await repo.get_media_file(target.id)
        assert kept is not None
        assert kept.metadata_id == (meta.id if same_file or size is None else None)

    @pytest.mark.parametrize("moved_on", [False, True])
    async def test_late_events_after_organize_relay(self, service, repo, root, moved_on: bool):
        """整理把 A 挪到 B、又把 Z 挪到 A, 路径都已改好, 监控随后才报告: 两行都不动. B 随后又挪走时同样."""
        lib_id, (z, a, *rest) = await _library(repo, root, 6)
        a.write_bytes(b"y" * 30)
        rows = {media.path: media.id for media in await repo.list_media_files(limit=None)}
        await repo.update_media_file(rows[str(a)], size=30)
        b, c = a.with_name("B-001.mp4"), a.with_name("C-001.mp4")
        final = c if moved_on else b
        a.rename(final)
        await repo.update_media_file(rows[str(a)], path=str(final))
        z.rename(a)
        await repo.update_media_file(rows[str(z)], path=str(a))
        expected = {str(final): rows[str(a)], str(a): rows[str(z)], **{str(p): rows[str(p)] for p in rest}}
        await service._on_file_moved(a, b, lib_id)
        if moved_on:
            await service._on_file_moved(b, c, lib_id)
        await service._on_file_moved(z, a, lib_id)
        await _until_idle(service._removals, lib_id)
        assert await self._ids(repo) == expected

    async def test_moves_are_applied_in_order(self, service, repo, root, monkeypatch):
        """同一批里 B→C 写库慢, A→B 不得先改."""
        lib_id, paths = await _library(repo, root, 6)
        ids = await self._ids(repo)
        moved = paths[1].with_name("NEW-001.mp4")
        paths[1].rename(moved)
        paths[0].rename(paths[1])
        real = repo.update_media_file_path

        async def slow(media_id, path, library_id=None):
            if path == str(moved):
                await asyncio.sleep(0.2)
            return await real(media_id, path, library_id)

        monkeypatch.setattr(repo, "update_media_file_path", slow)
        await asyncio.gather(
            service._on_file_moved(paths[1], moved, lib_id), service._on_file_moved(paths[0], paths[1], lib_id)
        )
        assert await self._ids(repo) == {
            str(moved): ids[str(paths[1])],
            str(paths[1]): ids[str(paths[0])],
            **{str(p): ids[str(p)] for p in paths[2:]},
        }

    async def test_removal_check_waits_for_earlier_moves(self, service, repo, root, monkeypatch):
        """文件移走后原目录被删: 移动逐个改路径很慢时, 核对删除要等它们改完."""
        lib_id, paths = await _library(repo, root, 5)
        ids = await self._ids(repo)
        real = repo.update_media_file_path

        async def slow(media_id, path, library_id=None):
            await asyncio.sleep(0.15)
            return await real(media_id, path, library_id)

        monkeypatch.setattr(repo, "update_media_file_path", slow)
        moved = [root / "new" / path.name for path in paths]
        moved[0].parent.mkdir()
        for path, dest in zip(paths, moved, strict=True):
            path.rename(dest)
            service._on_file_moved_sync(path, dest, lib_id)
            service._on_dir_deleted_sync(path.parent, lib_id)
        await self._until_ids(repo, {dest: ids[str(path)] for path, dest in zip(paths, moved, strict=True)})
        await _until_idle(service._removals, lib_id)
        assert len(await _left(repo)) == len(paths)

    async def test_relayed_rename_keeps_both_rows(self, service, repo, root):
        """B 改成 C、A 又改成 B: 两行各跟各的文件."""
        _, paths = await _library(repo, root, 6)
        ids = await self._ids(repo)
        paths[1].write_bytes(b"y" * 30)
        await repo.update_media_file(ids[str(paths[1])], size=30)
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
        """目标行有未收尾的整理意图: 照样留着, 源行并入."""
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
        await self._until_ids(repo, {p: ids[str(p)] for p in paths[1:]})
        assert await repo.get_organize_intent(busy) is not None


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
        paths[0].unlink()
        share.reconnect()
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
        paths[1].unlink()
        share.reconnect()
        await _until_left(repo, paths[2:])

    async def test_overwriting_upload_in_two_notifications(self, service, repo, seeded):
        """覆盖上传: 「删 B」与「A 改名为 B」分两次通知、同时处理. 留下 A 的行."""
        _, paths = seeded
        ids = {media.path: media.id for media in await repo.list_media_files(limit=None)}
        paths[0].replace(paths[1])
        await asyncio.gather(
            service.ingest_clouddrive(self._delete("/d01/ABC-001.mp4", is_dir=False)),
            service.ingest_clouddrive(
                [
                    CloudDriveChange(
                        action="rename",
                        is_dir=False,
                        source_file="/115open/lib/d00/ABC-000.mp4",
                        destination_file="/115open/lib/d01/ABC-001.mp4",
                    )
                ]
            ),
        )
        left = {media.path: media.id for media in await repo.list_media_files(limit=None)}
        assert left == {str(paths[1]): ids[str(paths[0])], **{str(p): ids[str(p)] for p in paths[2:]}}

    async def test_overwriting_upload_before_mount_refreshes(self, service, repo, seeded):
        """本地挂载还是旧样子 (A 与 B 都在, 大小各不相同): 照通知改路径, 不当成迟到的事件."""
        _, paths = seeded
        ids = {media.path: media.id for media in await repo.list_media_files(limit=None)}
        paths[1].write_bytes(b"y" * 30)
        await service.ingest_clouddrive(self._delete("/d01/ABC-001.mp4", is_dir=False))
        await service.ingest_clouddrive(
            [
                CloudDriveChange(
                    action="rename",
                    is_dir=False,
                    source_file="/115open/lib/d00/ABC-000.mp4",
                    destination_file="/115open/lib/d01/ABC-001.mp4",
                )
            ]
        )
        left = {media.path: media.id for media in await repo.list_media_files(limit=None)}
        assert left == {str(paths[1]): ids[str(paths[0])], **{str(p): ids[str(p)] for p in paths[2:]}}

    @pytest.mark.parametrize("mount_refreshed", [True, False])
    async def test_relayed_directory_renames(self, service, repo, root, mount_refreshed: bool):
        """d1 改成 d2、d0 又改成 d1, 分两次通知, 目录里有同名文件: 各行跟各的文件, 本地挂载刷新没有都一样."""
        lib = await repo.create_library(
            name="lib",
            path=str(root),
            automation=LibraryAutomation.WATCH,
            ingest=LibraryIngest.CLOUDDRIVE,
            cloud_path="/115open/lib",
        )
        assert lib.id is not None
        ids: dict[str, int | None] = {}
        for number in range(2):
            for i in range(4):
                path = root / f"d{number}" / f"ABC-{i:03}.mp4"
                path.parent.mkdir(exist_ok=True)
                path.write_bytes(b"x" * (16 + number))
                media = await repo.create_media_file(library_id=lib.id, path=str(path), size=16 + number)
                ids[str(root / f"d{number + 1}" / path.name)] = media.id
        await service.start()
        if mount_refreshed:
            (root / "d1").rename(root / "d2")
            (root / "d0").rename(root / "d1")

        def renamed(number: int) -> list[CloudDriveChange]:
            source, dest = f"/115open/lib/d{number}", f"/115open/lib/d{number + 1}"
            return [CloudDriveChange(action="rename", is_dir=True, source_file=source, destination_file=dest)]

        await asyncio.gather(service.ingest_clouddrive(renamed(1)), service.ingest_clouddrive(renamed(0)))
        assert {media.path: media.id for media in await repo.list_media_files(limit=None)} == ids


class TestMovesReportedAsDeleteAndCreate:
    """(Q506) 换目录的移动被看成「删一个、多一个」: 认出是同一个文件, 原来那一行改路径."""

    @staticmethod
    async def _marked(repo: Repository, root: Path) -> tuple[int, Path, Path, int]:
        lib = await repo.create_library(name="lib", path=str(root), automation=LibraryAutomation.SCRAPE)
        assert lib.id is not None
        old, new = root / "a" / "ABC-001.mp4", root / "b" / "ABC-001.mp4"
        old.parent.mkdir()
        new.parent.mkdir()
        old.write_bytes(b"x" * 16)
        row = await repo.create_media_file(library_id=lib.id, path=str(old), number="MOVIE-A", size=16)
        meta = await repo.upsert_metadata("MOVIE-A", title="t")
        assert row.id is not None and meta.id is not None
        await repo.update_media_file(row.id, metadata_id=meta.id, status=MediaFileStatus.SCRAPED)
        old.rename(new)
        return lib.id, old, new, row.id

    async def test_watch_create_follows_the_row(self, service, repo, root):
        lib_id, _, new, row_id = await self._marked(repo, root)

        await service._on_file_found(new, lib_id)

        [row] = await repo.list_media_files(limit=None)
        assert (row.id, row.path, row.number, row.status) == (row_id, str(new), "MOVIE-A", MediaFileStatus.SCRAPED)
        assert row.metadata_id is not None
        assert await repo.list_tasks() == []

    async def test_scan_follows_the_row(self, repo, root):
        lib_id, _, new, row_id = await self._marked(repo, root)
        payload = RefreshPayload(
            library_id=lib_id, path=str(root), patterns=[], scan={ScanMode.add, ScanMode.remove}, scrape=set()
        )

        result = await RefreshHandler(repo).handle(payload)

        assert result.result is not None and (result.result.added, result.result.removed) == (0, 0)
        [row] = await repo.list_media_files(limit=None)
        assert (row.id, row.path, row.number) == (row_id, str(new), "MOVIE-A")

    async def test_copy_is_a_new_file(self, service, repo, root):
        lib_id, old, new, row_id = await self._marked(repo, root)
        old.write_bytes(b"x" * 16)  # 原文件还在: 是复制

        await service._on_file_found(new, lib_id)

        rows = {row.path: row.id for row in await repo.list_media_files(limit=None)}
        assert rows[str(old)] == row_id and rows[str(new)] != row_id
