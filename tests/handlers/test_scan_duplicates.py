"""只扫描的库: 扫描后对同番号文件只提醒, 不拦、不改库、不动文件."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.app.alerts import AlertBoard
from amane.db.models import LibrarySeriesKind
from amane.handlers import RefreshHandler, RefreshPayload, ScanMode
from amane.handlers.scan_duplicates import SCAN_ONLY_DUPLICATES_ALERT, refresh_scan_only_alerts
from amane.handlers.scrape import set_alert_sink
from amane.parsing import ContentType

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from amane.app.alerts import SystemAlert
    from amane.db.models import Library
    from amane.db.repository import Repository
    from amane.handlers.models import RefreshResult

NUMBER = "AIAV-001"
UNCENSORED_NFO = "<movie><tag>无码</tag></movie>"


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
    assert "normal" in alert.params["detail"]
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
    assert "uncensored/content_type" in _alerts(board)[0].params["detail"]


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
