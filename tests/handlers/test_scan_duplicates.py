"""只扫描的库: 扫描后对同番号文件只提醒, 不拦、不改库、不动文件."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from amane.app.alerts import AlertBoard
from amane.db.models import LibrarySeriesKind
from amane.events import EventBus
from amane.handlers import RefreshHandler, RefreshPayload, ScanMode, scan_duplicates
from amane.handlers.scan_duplicates import SCAN_ONLY_DUPLICATES_ALERT, refresh_scan_only_alerts
from amane.handlers.scrape import set_alert_sink
from amane.organize import duplicates as duplicates_module
from amane.parsing import ContentType
from amane.parsing.nfo_files import is_nfo_backup
from amane.scheduler.service import WatcherService
from tests.helpers import wait_until

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from amane.app.alerts import SystemAlert
    from amane.db.models import Library
    from amane.db.repository import Repository
    from amane.handlers.models import RefreshResult

NUMBER = "AIAV-001"
UNCENSORED_NFO = "<movie><tag>无码</tag></movie>"


@pytest.fixture(autouse=True)
def amane_nfo(monkeypatch: pytest.MonkeyPatch) -> None:
    """视频旁的 (非备份) NFO 当成 Amane 写的 (版本标记只读 Amane 写的 NFO)."""
    monkeypatch.setattr(duplicates_module, "is_amane_nfo", lambda path: not is_nfo_backup(path))


@pytest.fixture
def board() -> Iterator[AlertBoard]:
    alerts = AlertBoard()
    set_alert_sink(alerts)
    yield alerts
    set_alert_sink(None)


def _video(root: Path, rel: str, nfo: str | None = None) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"video")
    if nfo is not None:
        path.with_suffix(".nfo").write_text(nfo, encoding="utf-8")
    return path


async def _library(
    repo: Repository,
    root: Path,
    name: str,
    *,
    auto_organize: bool = False,
    organize_target_id: int | None = None,
    misfit_target_id: int | None = None,
) -> Library:
    root.mkdir(parents=True, exist_ok=True)
    return await repo.create_library(
        name=name,
        path=str(root),
        write_nfo=False,
        auto_organize=auto_organize,
        organize_target_id=organize_target_id,
        misfit_target_id=misfit_target_id,
        series_kind=LibrarySeriesKind.SINGLE if misfit_target_id is not None else LibrarySeriesKind.NONE,
    )


async def _refresh(repo: Repository, lib: Library) -> RefreshResult:
    assert lib.id is not None
    result = await RefreshHandler(repo).handle(RefreshPayload(library_id=lib.id, path=lib.path))
    assert result.success is True
    assert result.result is not None
    return result.result


def _alerts(board: AlertBoard) -> list[SystemAlert]:
    return [a for a in board.items() if a.code == SCAN_ONLY_DUPLICATES_ALERT]


@pytest.mark.asyncio(loop_scope="function")
async def test_same_number_in_scan_only_library_raises_alert(
    repo: Repository, tmp_path: Path, board: AlertBoard
) -> None:
    a = _video(tmp_path / "scan", f"a/{NUMBER}.mp4")
    b = _video(tmp_path / "scan", f"b/{NUMBER} 2.mp4")
    lib = await _library(repo, tmp_path / "scan", "只扫描")

    result = await _refresh(repo, lib)

    assert result.duplicates == 1
    [alert] = _alerts(board)
    assert alert.params["library"] == "只扫描"
    assert alert.params["count"] == "1"
    assert NUMBER in alert.params["detail"]
    assert str(a) in alert.params["detail"]
    assert str(b) in alert.params["detail"]
    assert "normal" not in alert.params["detail"]  # (fork) 默认的版本不写
    # 只提醒: 文件与库记录都不动, 没有搁置的审核.
    assert a.exists() and b.exists()
    assert len(await repo.list_media_files(library_id=lib.id, limit=None)) == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_same_number_across_libraries_raises_alert(repo: Repository, tmp_path: Path, board: AlertBoard) -> None:
    _video(tmp_path / "scan", f"{NUMBER}.mp4")
    other = await _library(repo, tmp_path / "other", "别的库", auto_organize=True)
    _video(tmp_path / "other", f"{NUMBER}.mkv")
    await _refresh(repo, other)
    assert _alerts(board) == []  # 会整理的库不提醒
    lib = await _library(repo, tmp_path / "scan", "只扫描")

    result = await _refresh(repo, lib)

    assert result.duplicates == 1
    assert "别的库" in _alerts(board)[0].params["detail"]


@pytest.mark.asyncio(loop_scope="function")
async def test_different_version_is_not_reported(repo: Repository, tmp_path: Path, board: AlertBoard) -> None:
    _video(tmp_path / "scan", f"a/{NUMBER}.mp4")
    _video(tmp_path / "scan", f"b/{NUMBER}.mp4", nfo=UNCENSORED_NFO)
    lib = await _library(repo, tmp_path / "scan", "只扫描")

    result = await _refresh(repo, lib)

    assert result.duplicates == 0
    assert _alerts(board) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_organizing_library_is_left_to_organize_check(
    repo: Repository, tmp_path: Path, board: AlertBoard
) -> None:
    _video(tmp_path / "auto", f"a/{NUMBER}.mp4")
    _video(tmp_path / "auto", f"b/{NUMBER} 2.mp4")
    lib = await _library(repo, tmp_path / "auto", "自动整理", auto_organize=True)

    result = await _refresh(repo, lib)

    assert result.duplicates == 0
    assert _alerts(board) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_organize_target_library_is_scan_only(repo: Repository, tmp_path: Path, board: AlertBoard) -> None:
    """去向库自己没配去向, 照样检查 (整理进来的同番号在这里才看得到)."""
    _video(tmp_path / "dest", f"a/{NUMBER}.mp4")
    _video(tmp_path / "dest", f"b/{NUMBER} 2.mp4")
    dest = await _library(repo, tmp_path / "dest", "去向库")
    await _library(repo, tmp_path / "src", "来源库", organize_target_id=dest.id)

    assert (await _refresh(repo, dest)).duplicates == 1
    assert len(_alerts(board)) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_source_library_with_organize_target_is_not_scan_only(
    repo: Repository, tmp_path: Path, board: AlertBoard
) -> None:
    """配了整理去向、只是没开自动整理的来源库: 整理阶段会查重, 这里不提醒."""
    _video(tmp_path / "src", f"a/{NUMBER}.mp4")
    _video(tmp_path / "src", f"b/{NUMBER} 2.mp4")
    dest = await _library(repo, tmp_path / "dest", "去向库")
    src = await _library(repo, tmp_path / "src", "来源库", organize_target_id=dest.id)

    assert (await _refresh(repo, src)).duplicates == 0
    assert _alerts(board) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_misfit_target_library_is_not_scan_only(repo: Repository, tmp_path: Path, board: AlertBoard) -> None:
    _video(tmp_path / "src", f"a/{NUMBER}.mp4")
    _video(tmp_path / "src", f"b/{NUMBER} 2.mp4")
    dest = await _library(repo, tmp_path / "dest", "纠错去向")
    src = await _library(repo, tmp_path / "src", "来源库", misfit_target_id=dest.id)

    assert (await _refresh(repo, src)).duplicates == 0
    assert _alerts(board) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_sibling_entries_are_not_duplicates(repo: Repository, tmp_path: Path, board: AlertBoard) -> None:
    """同号不同片 (兄弟条目) 已各自绑定条目时不算重复."""
    a = _video(tmp_path / "scan", f"a/{NUMBER}.mp4")
    b = _video(tmp_path / "scan", f"b/{NUMBER}.mp4")
    lib = await _library(repo, tmp_path / "scan", "只扫描")
    assert lib.id is not None
    first = await repo.upsert_metadata(NUMBER, title="甲")
    second = await repo.upsert_metadata(NUMBER, title="乙", variant="2")
    assert first.id != second.id
    await repo.create_media_file(lib.id, path=str(a), metadata_id=first.id, number=NUMBER, size=5)
    await repo.create_media_file(lib.id, path=str(b), metadata_id=second.id, number=NUMBER, size=5)

    assert await refresh_scan_only_alerts(repo, board) == 0
    assert _alerts(board) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_reserved_dir_files_are_ignored(repo: Repository, tmp_path: Path, board: AlertBoard) -> None:
    _video(tmp_path / "scan", f"a/{NUMBER}.mp4")
    trashed = _video(tmp_path / "scan", f".amane_trash/b/{NUMBER}.mp4")
    lib = await _library(repo, tmp_path / "scan", "只扫描")
    assert lib.id is not None
    await repo.create_media_file(lib.id, path=str(trashed), number=NUMBER, size=5)
    await repo.create_media_file(lib.id, path=str(tmp_path / "scan" / "a" / f"{NUMBER}.mp4"), number=NUMBER, size=5)

    assert await refresh_scan_only_alerts(repo, board) == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_alerts_are_rebuilt_on_startup_and_cleared_with_library(
    repo: Repository, tmp_path: Path, board: AlertBoard
) -> None:
    _video(tmp_path / "scan", f"a/{NUMBER}.mp4")
    _video(tmp_path / "scan", f"b/{NUMBER} 2.mp4")
    lib = await _library(repo, tmp_path / "scan", "只扫描")
    assert lib.id is not None
    await _refresh(repo, lib)
    assert len(_alerts(board)) == 1

    restarted = AlertBoard()  # 重启: 告警栏是进程内的, 空的
    assert await refresh_scan_only_alerts(repo, restarted) == 1
    assert len(_alerts(restarted)) == 1

    await repo.delete_library_report(lib.id)
    await refresh_scan_only_alerts(repo, restarted)
    assert _alerts(restarted) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_alert_version_uses_entry_content_type(repo: Repository, tmp_path: Path, board: AlertBoard) -> None:
    """显示的版本与判定用的一致: 条目是无码类型, 两份都是无码 (来源: 条目类型)."""
    a = _video(tmp_path / "scan", f"a/{NUMBER}.mp4")
    b = _video(tmp_path / "scan", f"b/{NUMBER} 2.mp4")
    lib = await _library(repo, tmp_path / "scan", "只扫描")
    assert lib.id is not None
    meta = await repo.upsert_metadata(NUMBER, title="标题", content_type=ContentType.UNCENSORED)
    for path in (a, b):
        await repo.create_media_file(lib.id, path=str(path), metadata_id=meta.id, number=NUMBER, size=5)

    assert await refresh_scan_only_alerts(repo, board) == 1
    assert "(无码, 按条目类型判)" in _alerts(board)[0].params["detail"]  # (fork)


@pytest.mark.asyncio(loop_scope="function")
async def test_repeated_scan_does_not_repeat_alert(repo: Repository, tmp_path: Path, board: AlertBoard) -> None:
    _video(tmp_path / "scan", f"a/{NUMBER}.mp4")
    gone = _video(tmp_path / "scan", f"b/{NUMBER} 2.mp4")
    lib = await _library(repo, tmp_path / "scan", "只扫描")
    changes: list[int] = []
    board.on_change = lambda: changes.append(1)

    await _refresh(repo, lib)
    first = _alerts(board)[0]
    await _refresh(repo, lib)
    await _refresh(repo, lib)

    assert len(_alerts(board)) == 1
    assert _alerts(board)[0] is first  # 没有重新登记
    assert len(changes) == 1

    # 重复消失后告警清掉.
    gone.unlink()
    assert lib.id is not None
    await RefreshHandler(repo).handle(
        RefreshPayload(library_id=lib.id, path=lib.path, scan={ScanMode.add, ScanMode.remove})
    )
    assert _alerts(board) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_stale_alert_is_cleared_when_duplicates_are_gone(
    repo: Repository, tmp_path: Path, board: AlertBoard
) -> None:
    """库里已经没有重复了, 旧告警 (比如重启前的) 在下一次检查时清掉."""
    _video(tmp_path / "scan", f"a/{NUMBER}.mp4")
    lib = await _library(repo, tmp_path / "scan", "只扫描")
    assert lib.id is not None
    board.raise_alert(
        f"{SCAN_ONLY_DUPLICATES_ALERT}:{lib.id}",
        SCAN_ONLY_DUPLICATES_ALERT,
        "warning",
        library="x",
        count="1",
        detail="d",
    )

    assert (await _refresh(repo, lib)).duplicates == 0
    assert _alerts(board) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_file_missing_on_disk_is_not_a_duplicate(repo: Repository, tmp_path: Path, board: AlertBoard) -> None:
    a = _video(tmp_path / "scan", f"a/{NUMBER}.mp4")
    b = _video(tmp_path / "scan", f"b/{NUMBER} 2.mp4")
    lib = await _library(repo, tmp_path / "scan", "只扫描")
    assert lib.id is not None
    for path in (a, b):
        await repo.create_media_file(lib.id, path=str(path), number=NUMBER, size=5)
    b.unlink()

    assert await refresh_scan_only_alerts(repo, board) == 0
    assert _alerts(board) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_scanning_source_library_refreshes_target_alert(
    repo: Repository, tmp_path: Path, board: AlertBoard
) -> None:
    """来源库扫描后, 去向库的提醒也重算 (整理进去的文件让去向库出现同番号)."""
    _video(tmp_path / "dest", f"a/{NUMBER}.mp4")
    _video(tmp_path / "dest", f"b/{NUMBER} 2.mp4")
    dest = await _library(repo, tmp_path / "dest", "去向库")
    src = await _library(repo, tmp_path / "src", "来源库", organize_target_id=dest.id)
    assert dest.id is not None
    await repo.create_media_file(dest.id, path=str(tmp_path / "dest" / "a" / f"{NUMBER}.mp4"), number=NUMBER, size=5)
    await repo.create_media_file(dest.id, path=str(tmp_path / "dest" / "b" / f"{NUMBER} 2.mp4"), number=NUMBER, size=5)

    await _refresh(repo, src)

    assert [a.key for a in _alerts(board)] == [f"{SCAN_ONLY_DUPLICATES_ALERT}:{dest.id}"]


@pytest.mark.asyncio(loop_scope="function")
async def test_startup_rebuild_is_bounded(repo: Repository, board: AlertBoard, monkeypatch: pytest.MonkeyPatch) -> None:
    """启动补算限时: 读盘卡住 (NAS 离线) 时放弃, 不抛、不无限等."""
    import asyncio

    from amane.app import bootstrap
    from amane.handlers import scan_duplicates

    async def hang(*_: object, **__: object) -> int:
        await asyncio.sleep(3600)
        return 0

    monkeypatch.setattr(scan_duplicates, "refresh_scan_only_alerts", hang)
    monkeypatch.setattr(scan_duplicates, "SCAN_ALERT_REBUILD_TIMEOUT", 0.05)

    await asyncio.wait_for(bootstrap._rebuild_scan_alerts(repo, board), 5)


async def _register(repo: Repository, lib: Library, *paths: Path) -> None:
    assert lib.id is not None
    for path in paths:
        await repo.create_media_file(lib.id, path=str(path), number=NUMBER, size=5)


@pytest.mark.asyncio(loop_scope="function")
async def test_peer_scan_only_library_in_same_group_is_refreshed(
    repo: Repository, tmp_path: Path, board: AlertBoard
) -> None:
    """只扫描库 X、Y 同在一组, 只扫 X 也要把 Y 的告警补上; X 的文件没了, Y 的旧告警也要清掉."""
    x_file = _video(tmp_path / "x", f"{NUMBER}.mp4")
    y_file = _video(tmp_path / "y", f"{NUMBER}.mkv")
    x = await _library(repo, tmp_path / "x", "X库")
    y = await _library(repo, tmp_path / "y", "Y库")
    await _register(repo, x, x_file)
    await _register(repo, y, y_file)

    assert x.id is not None and y.id is not None
    assert await refresh_scan_only_alerts(repo, board, {x.id}) == 1  # 返回值只计请求的库
    assert {a.key for a in _alerts(board)} == {
        f"{SCAN_ONLY_DUPLICATES_ALERT}:{x.id}",
        f"{SCAN_ONLY_DUPLICATES_ALERT}:{y.id}",
    }

    x_file.unlink()
    await refresh_scan_only_alerts(repo, board, {x.id})
    assert _alerts(board) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_group_registered_on_only_one_library_is_completed(
    repo: Repository, tmp_path: Path, board: AlertBoard
) -> None:
    """一组只登记到其中一个库时 (Y 的告警缺失), 重算 Y 的同伴 X 之后 Y 的也补齐."""
    x_file = _video(tmp_path / "x", f"{NUMBER}.mp4")
    y_file = _video(tmp_path / "y", f"{NUMBER}.mkv")
    x = await _library(repo, tmp_path / "x", "X库")
    y = await _library(repo, tmp_path / "y", "Y库")
    await _register(repo, x, x_file)
    await _register(repo, y, y_file)
    assert x.id is not None and y.id is not None
    board.raise_alert(
        f"{SCAN_ONLY_DUPLICATES_ALERT}:{x.id}",
        SCAN_ONLY_DUPLICATES_ALERT,
        "warning",
        library="X库",
        count="1",
        detail="d",
    )

    await refresh_scan_only_alerts(repo, board, {y.id})

    assert {a.key for a in _alerts(board)} == {
        f"{SCAN_ONLY_DUPLICATES_ALERT}:{x.id}",
        f"{SCAN_ONLY_DUPLICATES_ALERT}:{y.id}",
    }


@pytest.mark.asyncio(loop_scope="function")
async def test_alert_detail_lists_at_most_three_groups(repo: Repository, tmp_path: Path, board: AlertBoard) -> None:
    lib = await _library(repo, tmp_path / "scan", "只扫描")
    assert lib.id is not None
    for i in range(1, 6):
        number = f"AIAV-00{i}"
        for suffix in ("a", "b"):
            path = _video(tmp_path / "scan", f"{suffix}/{number}.mp4")
            await repo.create_media_file(lib.id, path=str(path), number=number, size=5)

    assert await refresh_scan_only_alerts(repo, board) == 5

    [alert] = _alerts(board)
    assert alert.params["count"] == "5"
    detail = alert.params["detail"]
    assert all(f"AIAV-00{i}:" in detail for i in (1, 2, 3))
    assert "AIAV-004" not in detail and "AIAV-005" not in detail
    assert detail.endswith("; ... (+2)")


class _SlowDisk:
    """把 ``existing_disk_path`` 的第一次调用卡住 (模拟慢盘 / NAS 离线), 直到 ``release``; 之后的调用照常."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import asyncio

        from amane.handlers import scan_duplicates

        self.entered = asyncio.Event()
        self.gate = asyncio.Event()
        real = scan_duplicates.existing_disk_path

        async def slow(path: Path, **kwargs: bool) -> Path | None:
            if not self.entered.is_set():
                self.entered.set()
                await self.gate.wait()
            return await real(path, **kwargs)

        monkeypatch.setattr(scan_duplicates, "existing_disk_path", slow)


async def _drain_background() -> None:
    import asyncio

    from amane.handlers import scan_duplicates

    while scan_duplicates._background:
        await asyncio.wait_for(asyncio.gather(*scan_duplicates._background), 30)


async def _two_scan_only_libraries_with_same_number(repo: Repository, tmp_path: Path) -> tuple[Library, Library]:
    a = await _library(repo, tmp_path / "a", "A库")
    b = await _library(repo, tmp_path / "b", "B库")
    await _register(repo, a, _video(tmp_path / "a", f"{NUMBER}.mp4"))
    await _register(repo, b, _video(tmp_path / "b", f"{NUMBER}.mkv"))
    return a, b


@pytest.mark.asyncio(loop_scope="function")
async def test_delete_during_slow_startup_rebuild_is_not_overwritten(
    repo: Repository, tmp_path: Path, board: AlertBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """启动补算卡在慢盘上时删掉只扫描库 B: 删库的重算不能先跑完、再被启动补算的旧结果覆盖 (把 B 的告警登记回去)."""
    from amane.handlers.scan_duplicates import library_changed, request_scan_alert_rebuild

    _, b = await _two_scan_only_libraries_with_same_number(repo, tmp_path)
    assert b.id is not None
    disk = _SlowDisk(monkeypatch)
    request_scan_alert_rebuild(repo, board)  # 启动补算
    await disk.entered.wait()  # 已读完库与文件清单, 卡在读盘

    await repo.delete_library_report(b.id)
    library_changed(repo, board, b.id, deleted=True)
    disk.gate.set()
    await _drain_background()

    assert _alerts(board) == []  # 只剩 A 一个文件, 不再重复; B 已删


@pytest.mark.asyncio(loop_scope="function")
async def test_scan_refresh_waits_for_running_rebuild(
    repo: Repository, tmp_path: Path, board: AlertBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """扫描后的限定重算与卡住的全量重算串行: 先跑完的扫描结果不会被全量重算的旧结果盖掉."""
    import asyncio

    from amane.handlers.scan_duplicates import request_scan_alert_rebuild

    a, b = await _two_scan_only_libraries_with_same_number(repo, tmp_path)
    assert a.id is not None and b.id is not None
    disk = _SlowDisk(monkeypatch)
    request_scan_alert_rebuild(repo, board)
    await disk.entered.wait()

    await repo.delete_library_report(b.id)  # 不经 library_changed: 只有扫描 A 这一次重算
    scan = asyncio.create_task(refresh_scan_only_alerts(repo, board, {a.id}))
    await asyncio.sleep(0.05)
    assert not scan.done()  # 在等全量重算
    disk.gate.set()
    await asyncio.wait_for(scan, 30)
    await _drain_background()

    assert _alerts(board) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_rebuild_requests_are_single_flight_and_coalesced(
    repo: Repository, board: AlertBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """连续保存: 运行中的请求不并行起第二次, 合并成跑完后补跑一次."""
    import asyncio

    from amane.handlers import scan_duplicates

    gate = asyncio.Event()
    running = 0
    peak = 0
    calls = 0

    async def slow(*_: object, **__: object) -> int:
        nonlocal running, peak, calls
        calls += 1
        running += 1
        peak = max(peak, running)
        await gate.wait()
        running -= 1
        return 0

    monkeypatch.setattr(scan_duplicates, "refresh_scan_only_alerts", slow)
    first = scan_duplicates.request_scan_alert_rebuild(repo, board)
    await asyncio.sleep(0)
    for _ in range(3):
        assert scan_duplicates.request_scan_alert_rebuild(repo, board) is first
    gate.set()
    await _drain_background()

    assert (calls, peak) == (2, 1)


@pytest.mark.asyncio(loop_scope="function")
async def test_cancel_scan_alert_rebuilds_stops_background_task(
    repo: Repository, board: AlertBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from amane.handlers import scan_duplicates

    async def hang(*_: object, **__: object) -> int:
        await asyncio.sleep(3600)
        return 0

    monkeypatch.setattr(scan_duplicates, "refresh_scan_only_alerts", hang)
    task = scan_duplicates.request_scan_alert_rebuild(repo, board)
    await asyncio.sleep(0)

    # 不用 wait_for: 它超时时的取消会传进被等的任务, 又被 cancel_scan_alert_rebuilds 吞掉, 测不出「没取消」.
    closing = asyncio.ensure_future(scan_duplicates.cancel_scan_alert_rebuilds())
    done, _ = await asyncio.wait({closing}, timeout=5)
    assert done, "cancel_scan_alert_rebuilds 没有取消后台重算"

    assert task.cancelled()
    assert not scan_duplicates._background


@pytest.mark.asyncio(loop_scope="function")
async def test_scoped_refresh_clears_alert_of_library_no_longer_scan_only(
    repo: Repository, tmp_path: Path, board: AlertBoard
) -> None:
    """X 有旧告警, 之后配了整理去向 (不再是只扫描库) 而全量重算没跑成: 扫描别的库时顺带清掉 X 的告警."""
    x = await _library(repo, tmp_path / "x", "X库")
    y = await _library(repo, tmp_path / "y", "Y库")
    target = await _library(repo, tmp_path / "t", "去向")
    assert x.id is not None and y.id is not None
    board.raise_alert(
        f"{SCAN_ONLY_DUPLICATES_ALERT}:{x.id}",
        SCAN_ONLY_DUPLICATES_ALERT,
        "warning",
        library="X库",
        count="1",
        detail="d",
    )
    await repo.update_library(x.id, organize_target_id=target.id)

    await refresh_scan_only_alerts(repo, board, {y.id})

    assert _alerts(board) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_startup_rebuild_shares_single_flight_with_library_changes(
    repo: Repository, board: AlertBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """启动补算与删库 / 改库的重算是同一个单飞任务: 补算在跑时删库只补跑一次, 不并行."""
    import asyncio

    from amane.app import bootstrap
    from amane.handlers import scan_duplicates

    gate = asyncio.Event()
    running = 0
    peak = 0
    calls = 0

    async def slow(*_: object, **__: object) -> int:
        nonlocal running, peak, calls
        calls += 1
        running += 1
        peak = max(peak, running)
        await gate.wait()
        running -= 1
        return 0

    monkeypatch.setattr(scan_duplicates, "refresh_scan_only_alerts", slow)
    startup = asyncio.create_task(bootstrap._rebuild_scan_alerts(repo, board))
    await wait_until(lambda: calls, interval=0)
    scan_duplicates.library_changed(repo, board, 999, deleted=True)
    gate.set()
    await asyncio.wait_for(startup, 30)
    await _drain_background()

    assert (calls, peak) == (2, 1)


@pytest.mark.asyncio(loop_scope="function")
async def test_watched_new_files_recheck_once_per_batch(
    repo: Repository, tmp_path: Path, board: AlertBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork) 库监控新登记的文件也要提醒同番号 (用户 12-12); 一批到达只重算一次."""
    lib = await _library(repo, tmp_path / "scan", "只扫描")
    assert lib.id is not None
    # 批次定时器由用例放行, 不按真实时间到点: 机器慢时三个文件还没登记完, 短窗口就先到点了
    window = 1234.5
    monkeypatch.setattr(scan_duplicates, "SCAN_ALERT_BATCH_SECONDS", window)
    release = asyncio.Event()
    waits: list[float] = []
    real_sleep = asyncio.sleep

    async def gated(delay: float, result: Any = None) -> Any:
        if delay != window:
            return await real_sleep(delay, result)
        waits.append(delay)
        await release.wait()
        return result

    monkeypatch.setattr(asyncio, "sleep", gated)
    real = scan_duplicates.refresh_scan_only_alerts
    rebuilds: list[int] = []

    async def counted(*args: Any, **kwargs: Any) -> int:
        rebuilds.append(1)
        return await real(*args, **kwargs)

    monkeypatch.setattr(scan_duplicates, "refresh_scan_only_alerts", counted)
    service = WatcherService(repo, EventBus(), use_polling=True)
    for rel in (f"a/{NUMBER}.mp4", f"b/{NUMBER} 2.mp4", "c/AIAV-002.mp4"):
        await service._on_file_found(_video(tmp_path / "scan", rel), lib.id)
    await asyncio.sleep(0.05)
    assert waits == [window]  # 一批只起一个定时器
    assert rebuilds == []
    assert _alerts(board) == []

    release.set()
    for _ in range(200):
        if _alerts(board):
            break
        await asyncio.sleep(0.05)
    [alert] = _alerts(board)
    assert NUMBER in alert.params["detail"]
    await asyncio.sleep(0.4)
    assert rebuilds == [1]
