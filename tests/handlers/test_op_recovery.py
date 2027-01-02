"""手动写盘操作 (弃置、撤销弃置、删除、查重回收) 在任意一步被强杀, 启动时按意图记录收尾或退回, 原文件一个不丢.

强杀的模拟: 在某一步抛 ``_Killed``, 同时让进程内的一切清理 (撤包、回滚、删记录) 失效 —— 盘上和库里停在那一刻的样子.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from amane.app.alerts import AlertBoard, raise_recovery_alert
from amane.db.models import MediaFileStatus
from amane.handlers import DiscardRestorePayload, op_recovery
from amane.handlers.duplicates import finish_trash, trash_media_file
from amane.handlers.op_recovery import RecoveryReport, recover_interrupted_ops
from amane.library import MEDIA_EXTENSIONS, TrashBatch, TrashBatchKind, fsops, op_intents
from amane.library import discard as discard_files
from amane.library.op_intents import dismiss_kept
from amane.library.presence import Presence
from amane.utils.settle import settle_before_cancel
from tests.handlers.test_discard import SUB, VIDEO, _Case, _make

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


class _Killed(BaseException):
    pass


@pytest.fixture(autouse=True)
def intents(tmp_path: Path) -> Iterator[Path]:
    directory = tmp_path / "intents"
    op_intents.configure(directory)
    yield directory
    op_intents.configure(None)


def _kill(*_args: object, **_kwargs: object) -> None:
    raise _Killed


async def _akill(*_args: object, **_kwargs: object) -> None:
    raise _Killed


def _dead(m: pytest.MonkeyPatch) -> None:
    async def nothing(*_args: object, **_kwargs: object) -> bool:
        return False

    m.setattr(op_intents, "done", lambda token: None)
    m.setattr("amane.media.packs._withdraw", nothing)
    m.setattr("amane.handlers.discard.withdraw_packs", nothing)
    m.setattr("amane.handlers.discard.DiscardHandler._rollback", nothing)


def _precheck_ignoring_existing() -> Callable[..., Any]:
    """模拟「检查之后、打包之前」位置上才有了文件."""
    real = discard_files.precheck_sources

    def check(sources: Any, archive_root: Path, percent: int, names: Any, *rest: Any) -> Any:
        hidden = [p.rename(p.with_suffix(".hidden")) for p in archive_root.rglob("*.rar")]
        try:
            return real(sources, archive_root, percent, names, *rest)
        finally:
            for path in hidden:
                path.rename(path.with_suffix(".rar"))

    return check


def _originals_intact(case: _Case) -> None:
    for video in case.videos:
        assert video.read_bytes() == VIDEO
    for sub in case.subs:
        assert sub.read_bytes() == SUB


@pytest.mark.parametrize(
    "point",
    [
        "amane.media.packs.place_drafts",  # 打包中途: 只有 .partial
        "amane.library.discard.stage_sources",  # 正式包已改名, 原文件没动
        "amane.db.repository.Repository.apply_metadata_discard",  # 原文件停在暂存名, 库没写
    ],
)
async def test_discard_killed_before_commit_is_rolled_back(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    with monkeypatch.context() as m:
        _dead(m)
        m.setattr(point, _akill if point.endswith("apply_metadata_discard") else _kill)
        with pytest.raises(_Killed):
            await case.discard().handle(case.payload())
    assert op_intents.pending()

    report = await recover_interrupted_ops(repo)

    assert (len(report.reverted), report.kept) == (1, [])
    _originals_intact(case)
    assert not [p for p in case.folder.iterdir() if ".amane-discard-" in p.name]
    assert not [p for p in case.root.rglob("*") if p.is_file()]  # 刚写的包直接删, 不进回收目录
    assert op_intents.pending() == []
    result = await case.discard().handle(case.payload())  # 之后能照常再弃置
    assert result.success is True, result.error


async def test_discard_killed_halfway_through_staging(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    real = fsops.move
    calls: list[object] = []

    def second_dies(*args: object, **kwargs: object) -> None:
        if ".amane-discard-" in str(args[1]):
            calls.append(args)
            if len(calls) == 2:
                raise _Killed
        real(*args, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as m:
        _dead(m)
        m.setattr(fsops, "move", second_dies)
        with pytest.raises(_Killed):
            await case.discard().handle(case.payload())

    await recover_interrupted_ops(repo)

    _originals_intact(case)
    assert case.archives() == []


async def test_discard_killed_after_commit_is_finished(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    with monkeypatch.context() as m:
        _dead(m)
        m.setattr("amane.library.discard.delete_staged", _kill)
        with pytest.raises(_Killed):
            await case.discard().handle(case.payload())

    report = await recover_interrupted_ops(repo)

    assert len(report.finished) == 1
    assert not [p for p in case.folder.iterdir() if ".amane-discard-" in p.name]
    assert case.archives() and (await case.refreshed()).discarded_at is not None


async def test_discard_committed_with_missing_archive_keeps_staged_files(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    with monkeypatch.context() as m:
        _dead(m)
        m.setattr("amane.library.discard.delete_staged", _kill)
        with pytest.raises(_Killed):
            await case.discard().handle(case.payload())
    for archive in case.archives():
        archive.unlink()

    report = await recover_interrupted_ops(repo)

    assert report.kept and op_intents.pending()
    assert len([p for p in case.folder.iterdir() if ".amane-discard-" in p.name]) == 2


async def test_recovery_never_removes_an_archive_that_was_already_there(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    old = case.root / "ABC-123.rar"
    old.write_bytes(b"older")
    with monkeypatch.context() as m:
        _dead(m)
        m.setattr("amane.media.packs.draft_pack", _kill)  # 记录已写, 还没发现位置被占
        m.setattr("amane.library.discard.precheck_sources", _precheck_ignoring_existing())
        with pytest.raises(_Killed):
            await case.discard().handle(case.payload())

    await recover_interrupted_ops(repo)

    assert old.read_bytes() == b"older"
    _originals_intact(case)


async def test_successful_discard_leaves_no_record(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    result = await case.discard().handle(case.payload())
    assert result.success is True, result.error
    assert op_intents.pending() == []


@pytest.mark.parametrize(
    "point",
    [
        "amane.handlers.discard.DiscardRestoreHandler._register",  # 文件放回了, 没登记
        "amane.db.repository.Repository.clear_metadata_discard",  # 登记了, 状态还是弃置
    ],
)
async def test_restore_killed_is_rolled_back_and_can_be_redone(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    assert (await case.discard().handle(case.payload())).success
    assert case.metadata.id is not None
    payload = DiscardRestorePayload(metadata_id=case.metadata.id)
    with monkeypatch.context() as m:
        _dead(m)
        m.setattr(point, _akill)
        with pytest.raises(_Killed):
            await case.restore().handle(payload)

    report = await recover_interrupted_ops(repo)

    assert (len(report.reverted), report.kept) == (1, [])
    assert case.archives() and not case.videos[0].exists()
    assert not list(case.root.rglob(".amane-restore-*"))
    again = await case.restore().handle(payload)
    assert again.success is True, again.error
    _originals_intact(case)


async def test_delete_killed_drops_only_the_rows_of_moved_files(repo: Repository, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    library = await repo.create_library(name="d", path=str(root))
    assert library.id is not None
    ids: list[int] = []
    for name in ("AIAV-001.mp4", "AIAV-002.mp4"):
        (root / name).write_bytes(b"v")
        media = await repo.create_media_file(library.id, path=str(root / name), status=MediaFileStatus.SCRAPED)
        assert media.id is not None
        ids.append(media.id)
    op_intents.begin(
        "delete",
        library_id=library.id,
        root=str(root),
        targets=[str(root / "AIAV-001.mp4"), str(root / "AIAV-002.mp4")],
    )
    (root / "AIAV-001.mp4").unlink()  # 第一个挪走后被杀

    await recover_interrupted_ops(repo)

    assert await repo.get_media_file(ids[0]) is None and await repo.get_media_file(ids[1]) is not None
    assert (root / "AIAV-002.mp4").exists() and op_intents.pending() == []


@pytest.mark.parametrize("whole_folder", [True, False])
async def test_recycle_killed_before_row_removal_moves_everything_back(
    repo: Repository, tmp_path: Path, whole_folder: bool
) -> None:
    root = tmp_path / "lib"
    folder = root / ("AIAV-001" if whole_folder else "inbox")
    folder.mkdir(parents=True)
    video, sub = folder / "AIAV-001.mp4", folder / "AIAV-001.chs.srt"
    video.write_bytes(VIDEO)
    sub.write_bytes(SUB)
    library = await repo.create_library(name="r", path=str(root))
    assert library.id is not None
    media = await repo.create_media_file(library.id, path=str(video), number="AIAV-001", status=MediaFileStatus.SCRAPED)
    batch = TrashBatch.start(TrashBatchKind.DUPLICATE)
    await trash_media_file(repo, media, library, batch, media_extensions=MEDIA_EXTENSIONS, number="AIAV-001")
    assert not video.exists()
    op_intents.record_moves(None)

    report = await recover_interrupted_ops(repo)

    assert len(report.reverted) == 1
    assert video.read_bytes() == VIDEO and sub.read_bytes() == SUB and op_intents.pending() == []
    # 正常做完 (删了行) 的不留记录.
    await trash_media_file(repo, media, library, batch, media_extensions=MEDIA_EXTENSIONS, number="AIAV-001")
    assert media.id is not None
    await repo.delete_media_file(media.id)
    finish_trash()
    assert op_intents.pending() == []


async def test_recovery_result_is_shown_on_the_alert_board() -> None:
    board = AlertBoard()
    raise_recovery_alert(board, RecoveryReport())
    assert board.items() == []  # 没处理过任何东西不挂告警

    raise_recovery_alert(board, RecoveryReport(reverted=["弃置 AIAV-001"], kept=["删除 (lib): 片库文件夹读不到"]))

    [alert] = board.items()
    assert (alert.code, alert.params["reverted"], alert.params["kept"]) == ("manual_ops_recovered", "1", "1")
    assert "AIAV-001" in alert.params["detail"]


async def _recycled(repo: Repository, tmp_path: Path) -> tuple[Path, Path, int]:
    root = tmp_path / "lib"
    folder = root / "AIAV-001"
    folder.mkdir(parents=True)
    video = folder / "AIAV-001.mp4"
    video.write_bytes(VIDEO)
    library = await repo.create_library(name="r", path=str(root))
    assert library.id is not None
    media = await repo.create_media_file(library.id, path=str(video), number="AIAV-001", status=MediaFileStatus.SCRAPED)
    batch = TrashBatch.start(TrashBatchKind.DUPLICATE)
    await trash_media_file(repo, media, library, batch, media_extensions=MEDIA_EXTENSIONS, number="AIAV-001")
    op_intents.record_moves(None)
    assert media.id is not None
    return root, video, media.id


async def test_recycle_record_survives_an_offline_library(repo: Repository, tmp_path: Path) -> None:
    root, video, _ = await _recycled(repo, tmp_path)
    root.rename(tmp_path / "gone")  # 启动时盘不在线

    report = await recover_interrupted_ops(repo)

    assert report.kept and op_intents.pending()
    (tmp_path / "gone").rename(root)
    await recover_interrupted_ops(repo)  # 原因消失后下次启动自动结掉
    assert video.read_bytes() == VIDEO and op_intents.pending() == []


async def test_kept_record_can_be_dismissed_without_touching_files(repo: Repository, tmp_path: Path) -> None:
    root, video, _ = await _recycled(repo, tmp_path)
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"newer")  # 原位置又有了同名文件
    before = sorted(str(p) for p in root.rglob("*"))
    report = await recover_interrupted_ops(repo)
    assert report.kept

    assert dismiss_kept() == 1

    assert op_intents.pending() == [] and sorted(str(p) for p in root.rglob("*")) == before


async def test_committed_discard_with_offline_library_keeps_the_record(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    with monkeypatch.context() as m:
        _dead(m)
        m.setattr("amane.library.discard.delete_staged", _kill)
        with pytest.raises(_Killed):
            await case.discard().handle(case.payload())
    case.library_root.rename(tmp_path / "gone")

    await recover_interrupted_ops(repo)

    assert op_intents.pending()
    (tmp_path / "gone").rename(case.library_root)
    await recover_interrupted_ops(repo)
    assert not [p for p in case.folder.iterdir() if ".amane-discard-" in p.name] and op_intents.pending() == []


async def test_restore_killed_while_copying_can_be_redone(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    assert (await case.discard().handle(case.payload())).success
    assert case.metadata.id is not None
    payload = DiscardRestorePayload(metadata_id=case.metadata.id)

    def half(moves: list[tuple[Path, Path]], roots: object) -> None:
        moves[0][1].write_bytes(VIDEO[:300])
        raise _Killed

    with monkeypatch.context() as m:
        _dead(m)
        m.setattr(discard_files, "place_back", half)
        with pytest.raises(_Killed):
            await case.restore().handle(payload)

    await recover_interrupted_ops(repo)

    again = await case.restore().handle(payload)
    assert again.success, again.error
    _originals_intact(case)


async def test_failed_restore_leaves_no_record_behind(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    assert (await case.discard().handle(case.payload())).success
    assert case.metadata.id is not None

    async def bad(*_: object) -> None:
        raise discard_files.DiscardError("读 .internal 包失败")

    with monkeypatch.context() as m:
        m.setattr("amane.handlers.discard.DiscardRestoreHandler._prepare_internal", bad)
        failed = await case.restore().handle(DiscardRestorePayload(metadata_id=case.metadata.id))

    assert not failed.success and op_intents.pending() == []


async def test_unstage_failure_keeps_archives_and_record(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    real = fsops.move
    staged: list[object] = []

    def flaky(source: Path, dest: Path, **kwargs: Any) -> None:
        if ".amane-discard-" in str(dest):
            staged.append(dest)
            if len(staged) == 2:
                raise PermissionError("in use")
        elif ".amane-discard-" in str(source):
            raise PermissionError("in use")
        real(source, dest, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(fsops, "move", flaky)
        result = await case.discard().handle(case.payload())

    assert not result.success and result.error is not None and ".amane-discard-" in result.error
    assert case.archives() and op_intents.pending()
    await recover_interrupted_ops(repo)  # 占用解除后下次启动放回
    _originals_intact(case)
    assert op_intents.pending() == []


async def test_delete_recovery_keeps_rows_it_cannot_verify(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    (root / "other.txt").write_bytes(b"x")
    library = await repo.create_library(name="d", path=str(root))
    assert library.id is not None
    media = await repo.create_media_file(library.id, path=str(root / "sub" / "AIAV-001.mp4"))
    assert media.id is not None
    op_intents.begin("delete", library_id=library.id, root=str(root), targets=[media.path])
    monkeypatch.setattr("amane.library.presence.probe_path", lambda _p: Presence.UNKNOWN)

    report = await recover_interrupted_ops(repo)

    assert report.kept and await repo.get_media_file(media.id) is not None and op_intents.pending()


async def test_cancel_waits_however_often_it_is_repeated() -> None:
    release, finished = threading.Event(), threading.Event()

    def write() -> None:
        release.wait(5)
        finished.set()

    task = asyncio.create_task(settle_before_cancel(asyncio.to_thread(write)))
    for _ in range(3):
        await asyncio.sleep(0.05)
        task.cancel()
        assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()


def _record_loop_calls(monkeypatch: pytest.MonkeyPatch, targets: list[str]) -> list[tuple[str, bool]]:
    """包住这些同步读写盘的函数, 记下每次调用是不是发生在事件循环线程上."""
    calls: list[tuple[str, bool]] = []

    def wrap(name: str, real: Callable[..., Any]) -> Callable[..., Any]:
        def run(*args: Any, **kwargs: Any) -> Any:
            try:
                asyncio.get_running_loop()
                calls.append((name, True))
            except RuntimeError:
                calls.append((name, False))
            return real(*args, **kwargs)

        return run

    for target in targets:
        module, _, name = target.rpartition(".")
        owner = fsops if module == "fsops" else op_recovery
        monkeypatch.setattr(owner, name, wrap(target, getattr(owner, name)))
    return calls


@pytest.mark.parametrize(
    "point",
    [
        "amane.library.discard.delete_staged",  # 库里已记弃置
        "amane.db.repository.Repository.apply_metadata_discard",  # 库没写, 退回
    ],
)
async def test_recovery_reads_and_writes_the_share_off_the_event_loop(
    repo: Repository, tmp_path: Path, fake_rar: str, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    with monkeypatch.context() as m:
        _dead(m)
        m.setattr(point, _akill if point.endswith("apply_metadata_discard") else _kill)
        with pytest.raises(_Killed):
            await case.discard().handle(case.payload())
    calls = _record_loop_calls(
        monkeypatch, ["op_recovery._exists", "op_recovery._size_is", "fsops.remove", "fsops.move"]
    )

    await recover_interrupted_ops(repo)

    assert calls and not [name for name, on_loop in calls if on_loop]
