"""复制归档方式: 归档文件夹以外只读."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Literal

import pytest

from amane.cloud115.api import LoginLost, OutsideArchive, Page, RecycledEntry, Rejected, StopReason, Unreachable
from amane.cloud115.apply import Applier
from amane.cloud115.classify import Classifier
from amane.cloud115.guard import FRESH_S, GuardedApi, read_only
from amane.cloud115.layout import ArchiveLayout
from amane.cloud115.plan import Cloud115PlanKind, build_plan
from amane.cloud115.repack import service
from amane.cloud115.repack.table import refresh_originals
from amane.cloud115.scan import Scanner, list_all
from amane.cloud115.scope import Scope
from amane.cloud115.session_store import save_session
from amane.cloud115.settle import Drive
from amane.cloud115.versions import Versions
from amane.config.manager import Cloud115Config
from amane.db.cloud115_models import Cloud115Op, Cloud115OpKind, Cloud115OpReason, Cloud115OpStatus
from amane.db.holds import HoldListState, ProcessingHoldSnapshot
from amane.handlers.cloud115 import current_plan
from amane.handlers.models import Cloud115ApplyPayload, Cloud115ScanPayload

from .fake import FakeCloud115, file_row
from .test_handlers import SESSION, _handlers

pytestmark = [pytest.mark.usefixtures("holds_ready")]

if TYPE_CHECKING:
    from pathlib import Path

    from amane.cloud115.apply import ApplyReport
    from amane.cloud115.plan import Plan
    from amane.db.repository import Repository

_ARCHIVE = "/原档"
_SOURCES = ("/下载", "/备份")
_ORGANIZE = {
    Cloud115PlanKind.ORGANIZE_LIBRARY,
    Cloud115PlanKind.ORGANIZE_OTHER,
    Cloud115PlanKind.ORGANIZE_UNVERIFIED,
}

Mode = Literal["copy", "move"]


class Watched(FakeCloud115):
    """记下每个写请求碰到的路径."""

    def __init__(self) -> None:
        super().__init__()
        self.writes: list[tuple[str, str]] = []

    def outside(self) -> list[tuple[str, str]]:
        return [(what, path) for what, path in self.writes if not path.startswith(_ARCHIVE)]

    def _note(self, what: str, node_id: str, name: str | None = None) -> None:
        if node_id == "0" or node_id in self.nodes:
            path = self.path_of(node_id)
            self.writes.append((what, path if name is None else f"{path.rstrip('/')}/{name}"))

    async def mkdir(self, parent_id: str, name: str) -> str:
        self._note("mkdir", parent_id, name)
        return await super().mkdir(parent_id, name)

    async def move(self, file_id: str, to_dir_id: str) -> None:
        self._note("move", file_id)
        self._note("move", to_dir_id)
        await super().move(file_id, to_dir_id)

    async def copy(self, file_id: str, to_dir_id: str) -> None:
        self._note("copy", to_dir_id)
        await super().copy(file_id, to_dir_id)

    async def rename(self, file_id: str, name: str) -> None:
        self._note("rename", file_id)
        await super().rename(file_id, name)

    async def delete(self, file_id: str) -> None:
        self._note("delete", file_id)
        await super().delete(file_id)


def _cfg(mode: Mode) -> Cloud115Config:
    return Cloud115Config.model_validate(
        {
            "include_paths": list(_SOURCES),
            "trusted_paths": list(_SOURCES),
            "folder_rules": [{"path": folder, "version": "DMM"} for folder in _SOURCES],
            "archive_root": "原档",
            "junk_keyword_max_mb": 0,
            "archive_mode": mode,
        }
    )


def _drive() -> Watched:
    fake = Watched()
    fake.add("/下载/SSIS-001/SSIS-001.MP4", size=70, sha1="A" * 40)
    fake.add("/下载/SSIS-001/SSIS-001.srt", size=3, sha1="B" * 40)
    fake.add("/下载/SSIS-005/正片.mp4", size=75, sha1="C" * 40)
    fake.add("/下载/SSIS-005/广告.url", size=1, sha1="D" * 40)
    fake.add("/备份/SSIS-001.mp4", size=70, sha1="A" * 40)
    return fake


async def _scan(fake: FakeCloud115, repo: Repository, mode: Mode) -> None:
    cfg = _cfg(mode)
    scanner = Scanner(fake, repo, Classifier.from_config(cfg), scope=Scope.from_config(cfg), page_size=100)
    assert (await scanner.run()).finished


async def _plan(repo: Repository, mode: Mode) -> Plan:
    return await current_plan(repo, _cfg(mode), await repo.cloud115_library_films())


async def _applier(fake: FakeCloud115, repo: Repository, mode: Mode, batch: int) -> Applier:
    cfg = _cfg(mode)

    async def sleep(_seconds: float) -> None:
        return None

    scan = await repo.cloud115_latest_scan()
    assert scan is not None and scan.id is not None
    return Applier(
        GuardedApi(fake, repo, lambda: cfg),
        repo,
        Classifier.from_config(cfg),
        batch=batch,
        scan_id=scan.id,
        scope=Scope.from_config(cfg),
        step_limit=None,
        page_size=100,
        sleep=sleep,
        read_only=partial(read_only, cfg),
    )


async def _apply(
    fake: FakeCloud115, repo: Repository, mode: Mode, kinds: set[Cloud115PlanKind], batch: int = 7
) -> ApplyReport:
    plan = await _plan(repo, mode)
    return await (await _applier(fake, repo, mode, batch)).run(*plan.selected(kinds))


def _outside_files(fake: FakeCloud115) -> dict[str, tuple[int, str | None]]:
    return {path: item for path, item in fake.tree().items() if not path.startswith(_ARCHIVE)}


def _archived_names(fake: FakeCloud115) -> list[str]:
    return sorted(path.rsplit("/", 1)[1] for path in fake.tree() if path.startswith(_ARCHIVE))


@pytest.mark.parametrize("mode", ["copy", "move"])
@pytest.mark.asyncio(loop_scope="function")
async def test_organize_by_mode(repo: Repository, mode: Mode) -> None:
    fake = _drive()
    before = _outside_files(fake)
    await _scan(fake, repo, mode)
    report = await _apply(fake, repo, mode, _ORGANIZE)

    assert (report.failed, report.skipped, report.stopped) == (0, 0, None)
    assert _archived_names(fake) == ["SSIS-001.MP4", "SSIS-001.srt", "SSIS-005 正片.mp4"]
    if mode == "move":
        assert report.moved == 3 and len(_outside_files(fake)) == len(before) - 3
        return
    assert report.copied == 3 and _outside_files(fake) == before and fake.outside() == []
    after = await _plan(repo, mode)
    assert after.moves == [] and after.selected(set(Cloud115PlanKind)) == ([], [])
    assert {step.file.path for step in after.deletes if step.kept} == {"/下载/SSIS-005/广告.url"}
    # 重新盘点、再执行一次也不多复制.
    await _scan(fake, repo, mode)
    again = await _apply(fake, repo, mode, set(Cloud115PlanKind), batch=8)
    assert again.steps == 0 and len(_archived_names(fake)) == 3

    undone = await (await _applier(fake, repo, mode, 9)).undo(7)
    assert (undone.failed, undone.unreturned) == (0, 0)
    assert _archived_names(fake) == [] and _outside_files(fake) == before and fake.outside() == []


@pytest.mark.parametrize(("method", "error"), [("rename", LoginLost("掉线")), ("copy", Unreachable("超时"))])
@pytest.mark.asyncio(loop_scope="function")
async def test_interrupted_copy_is_not_repeated(repo: Repository, method: str, error: Exception) -> None:
    fake = _drive()
    before = _outside_files(fake)
    await _scan(fake, repo, "copy")
    if method == "copy":  # 做成了, 应答没回来
        fake.unanswered[method] = Unreachable(str(error))
    else:
        fake.fail[method] = LoginLost(str(error))
    await _apply(fake, repo, "copy", _ORGANIZE)
    await _apply(fake, repo, "copy", _ORGANIZE, batch=8)

    assert _archived_names(fake) == ["SSIS-001.MP4", "SSIS-001.srt", "SSIS-005 正片.mp4"]
    assert _outside_files(fake) == before and fake.outside() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_originals_after_moving(repo: Repository) -> None:
    fake = _drive()
    fake.nodes = {key: node for key, node in fake.nodes.items() if node.name != "广告.url"}
    fake.nodes = {key: node for key, node in fake.nodes.items() if fake.path_of(key) != "/备份/SSIS-001.mp4"}
    before = _outside_files(fake)
    await _scan(fake, repo, "move")
    await _apply(fake, repo, "move", _ORGANIZE)
    assert _outside_files(fake) == {} and "/下载/SSIS-001" not in fake.dirs()
    archived = _archived_names(fake)

    await _scan(fake, repo, "copy")
    plan = await _plan(repo, "copy")
    assert sorted(step.target_path for step in plan.moves) == sorted(before)
    fake.writes.clear()
    report = await _apply(fake, repo, "copy", {Cloud115PlanKind.RESTORE_ORIGINALS}, batch=8)
    assert (report.failed, report.skipped, report.copied) == (0, 0, 3)
    assert _outside_files(fake) == before and _archived_names(fake) == archived
    assert {what for what, _ in fake.outside()} <= {"mkdir", "copy", "rename"}
    await _scan(fake, repo, "copy")
    assert (await _plan(repo, "copy")).moves == []

    undone = await (await _applier(fake, repo, "copy", 9)).undo(8)
    assert (undone.failed, undone.unreturned) == (0, 0)
    assert _outside_files(fake) == {} and _archived_names(fake) == archived
    # 归档里那份是唯一的一份时照样可以再复制回去.
    await _scan(fake, repo, "copy")
    assert len((await _plan(repo, "copy")).moves) == 3


@pytest.mark.asyncio(loop_scope="function")
async def test_old_move_batch_cannot_be_undone_while_copying(repo: Repository) -> None:
    fake = _drive()
    await _scan(fake, repo, "move")
    await _apply(fake, repo, "move", _ORGANIZE)
    tree = fake.tree()
    fake.writes.clear()
    report = await (await _applier(fake, repo, "copy", 9)).undo(7)
    assert report.refused is not None and report.unreturned > 0
    assert fake.writes == [] and fake.tree() == tree


@pytest.mark.asyncio(loop_scope="function")
async def test_undoing_a_move_batch_while_copying_puts_the_same_files_back(repo: Repository) -> None:
    fake = _drive()
    fake.add("/下载/SSIS-001/说明.txt", size=2, sha1="F" * 40)  # 移走影片后文件夹不空, 不会被删
    before = {fake.path_of(key): key for key in fake.nodes}
    await _scan(fake, repo, "move")
    assert (await _apply(fake, repo, "move", _ORGANIZE)).moved == 3
    await _scan(fake, repo, "copy")
    await _apply(fake, repo, "copy", {Cloud115PlanKind.RESTORE_ORIGINALS}, batch=8)
    restored = (fake.tree(), fake.dirs())

    # 复制品还占着原位置: 一个都不放, 也不动它们.
    fake.writes.clear()
    report = await (await _applier(fake, repo, "copy", 9)).undo(7)
    assert (report.refused, report.unreturned, fake.outside()) == (None, 3, [])
    assert {path: item for path, item in fake.tree().items() if path in restored[0]} == restored[0]

    await (await _applier(fake, repo, "copy", 10)).undo(8)
    fake.writes.clear()
    report = await (await _applier(fake, repo, "copy", 11)).undo(7)
    assert (report.refused, report.failed, report.unreturned, report.moved) == (None, 0, 0, 3)
    assert {what for what, _ in fake.outside()} == {"move"}
    after = {fake.path_of(key): key for key in fake.nodes}
    assert {path: key for path, key in after.items() if not path.startswith(_ARCHIVE)} == before
    assert _archived_names(fake) == []
    # 清单和当初移动之前一样, 但在复制方式下只会复制.
    await _scan(fake, repo, "copy")
    moves = (await _plan(repo, "copy")).moves
    assert len(moves) == 3 and all(step.copy for step in moves)


@pytest.mark.asyncio(loop_scope="function")
async def test_one_renamed_folder_does_not_stop_putting_the_rest_back(repo: Repository) -> None:
    fake = _drive()
    fake.add("/下载/SSIS-001/说明.txt", size=2, sha1="F" * 40)
    await _scan(fake, repo, "move")
    await _apply(fake, repo, "move", _ORGANIZE)
    await FakeCloud115.rename(fake, _id(fake, "/下载/SSIS-005"), "SSIS-005 改过")
    fake.writes.clear()
    report = await (await _applier(fake, repo, "copy", 9)).undo(7)
    assert (report.stopped, report.moved, report.unreturned) == (None, 2, 1)
    assert "/下载/SSIS-001/SSIS-001.MP4" in fake.tree() and "/下载/SSIS-001/SSIS-001.srt" in fake.tree()
    assert _archived_names(fake) == ["SSIS-005 正片.mp4"] or _archived_names(fake) == ["正片.mp4"]
    assert not any("改过/" in path and "正片" in path for path in fake.tree())


@pytest.mark.asyncio(loop_scope="function")
async def test_unverified_copy_follows_a_source_given_to_the_original_folder(repo: Repository) -> None:
    """先归到「未核实」的那份, 之后给原件所在文件夹定了来源: 按原来的位置 (``marks.origin``) 认."""
    fake = _drive()
    before = _outside_files(fake)
    await _scan(fake, repo, "copy")
    unsure = _cfg("copy").model_copy(update={"trusted_paths": [], "folder_rules": []})
    plan = await current_plan(repo, unsure, await repo.cloud115_library_films())
    await (await _applier(fake, repo, "copy", 7)).run(*plan.selected(_ORGANIZE))
    await _scan(fake, repo, "copy")

    moves = (await _plan(repo, "copy")).moves

    assert moves and all(step.file.path.startswith(f"{_ARCHIVE}/未核实/") for step in moves)
    assert all("未核实" not in step.target_path and "DMM" in step.target_path for step in moves)
    assert _outside_files(fake) == before


@pytest.mark.asyncio(loop_scope="function")
async def test_held_files_are_not_restored(repo: Repository) -> None:
    fake = _drive()
    await _scan(fake, repo, "move")
    await _apply(fake, repo, "move", _ORGANIZE)
    await _scan(fake, repo, "copy")
    for row in await repo.cloud115_files():
        await repo.cloud115_annotate(row.id, hold=True)
    plan = await _plan(repo, "copy")
    assert [s for s in plan.moves if s.kind == Cloud115PlanKind.RESTORE_ORIGINALS] == []
    assert plan.unreturned == 3 and plan.restore_held == 3  # SSIS-001.MP4 在「备份」里还有同内容的一份, 照样要回去


@pytest.mark.parametrize(
    ("write", "path", "other"),
    [
        ("delete", "/下载/SSIS-001/SSIS-001.srt", None),
        ("rename", "/下载/SSIS-001/SSIS-001.srt", None),
        ("delete", "/原档", None),
        ("move", "/下载/SSIS-001/SSIS-001.srt", "/原档"),
        ("move", "/原档/x.mp4", "/下载"),
        ("copy", "/原档/x.mp4", "/下载"),
        ("mkdir", "/下载", None),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_guard_refuses(repo: Repository, write: str, path: str, other: str | None) -> None:
    fake = _drive()
    fake.add("/原档/x.mp4", size=1, sha1="E" * 40)
    cfg = _cfg("copy")
    guard = GuardedApi(fake, repo, lambda: cfg)
    ids = {"/": "0"} | {fake.path_of(key): key for key in fake.nodes}
    for folder in ("/", "/下载", "/下载/SSIS-001", "/原档"):
        await guard.list_page(ids[folder], 0, 100)
    before = (fake.tree(), fake.dirs())
    target = ids[path]
    with pytest.raises(OutsideArchive):
        if write == "delete":
            await guard.delete(target)
        elif write == "rename":
            await guard.rename(target, "别的名字")
        elif write == "move":
            await guard.move(target, ids[other or "/"])
        elif write == "copy":
            await guard.copy(target, ids[other or "/"])
        else:
            await guard.mkdir(target, "新文件夹")
    with pytest.raises(Rejected, match="重新盘点"):  # 定不出路径的也拦
        await guard.delete("999999")
    assert (fake.tree(), fake.dirs()) == before


def _id(fake: FakeCloud115, path: str) -> str:
    return next(key for key in fake.nodes if fake.path_of(key) == path)


@pytest.mark.parametrize("kinds", [{Cloud115PlanKind.JUNK}, _ORGANIZE])
@pytest.mark.asyncio(loop_scope="function")
async def test_folder_dragged_out_of_the_archive_is_left_alone(repo: Repository, kinds: set[Cloud115PlanKind]) -> None:
    """索引还以为在归档里, 网盘上已经整个拖到外面: 归档外一次写请求都没有."""
    fake = Watched()
    fake.add("/原档/旧处/DMM-原版/SSIS-010/SSIS-010.mp4", size=40, sha1="A" * 40)
    fake.add("/原档/旧处/DMM-原版/SSIS-010/广告.url", size=1, sha1="D" * 40)
    fake.add("/下载/空/", size=0)
    await _scan(fake, repo, "copy")
    plan = await _plan(repo, "copy")
    assert plan.selected(kinds) != ([], [])
    fake.nodes[_id(fake, "/原档/旧处")].parent_id = _id(fake, "/下载")
    tree = fake.tree()
    report = await _apply(fake, repo, "copy", kinds)
    assert report.stopped is StopReason.OUTSIDE_ARCHIVE
    assert fake.outside() == [] and fake.tree() == tree


@pytest.mark.asyncio(loop_scope="function")
async def test_guard_trusts_only_fresh_listings(repo: Repository) -> None:
    fake = _drive()
    fake.add("/原档/a/x.mp4", size=1, sha1="E" * 40)
    cfg = _cfg("copy")
    now = [0.0]
    guard = GuardedApi(fake, repo, lambda: cfg, clock=lambda: now[0])
    film, folder = _id(fake, "/原档/a/x.mp4"), _id(fake, "/原档/a")
    await guard.list_page(folder, 0, 100)
    await guard.rename(film, "y.mp4")
    fake.nodes[folder].parent_id = _id(fake, "/下载")
    now[0] = FRESH_S + 1
    with pytest.raises(OutsideArchive):
        await guard.delete(film)
    # 索引里没有、也没列过的定不出路径.
    with pytest.raises(Rejected, match="重新盘点"):
        await GuardedApi(fake, repo, lambda: cfg).delete(film)


@pytest.mark.asyncio(loop_scope="function")
async def test_guard_allows_junk_in_the_cloud_folder_without_index(repo: Repository) -> None:
    fake = _drive()
    cfg = _cfg("copy")
    junk = fake.add(f"{cfg.cloud_folder}/SSIS-001/广告.url", size=1)
    guard = GuardedApi(fake, repo, lambda: cfg)
    await guard.list_page(fake.nodes[junk].parent_id, 0, 100)
    await guard.delete(junk)
    assert junk not in fake.nodes


@pytest.mark.parametrize("rules", [True, False])
@pytest.mark.asyncio(loop_scope="function")
async def test_only_copy_is_not_approved_deleted_or_repacked(repo: Repository, rules: bool) -> None:
    """原件还只在归档里: 不删、不审核通过、不重新打包, 列「复制回原文件夹」."""
    fake = _drive()
    fake.nodes = {key: node for key, node in fake.nodes.items() if fake.path_of(key) != "/备份/SSIS-001.mp4"}
    move = _cfg("move") if rules else _cfg("move").model_copy(update={"folder_rules": []})
    copy = move.model_copy(update={"archive_mode": "copy"})
    await _scan_cfg(fake, repo, move)
    plan = await current_plan(repo, move, await repo.cloud115_library_films())
    await (await _applier(fake, repo, "move", 7)).run(*plan.selected({*_ORGANIZE, Cloud115PlanKind.REVIEW}))
    film = next(path for path in fake.tree() if path.endswith("SSIS-001.MP4"))
    fake.add("/原档/多一份/SSIS-001.mp4", size=70, sha1="A" * 40)
    await _scan_cfg(fake, repo, copy)
    plan = await current_plan(repo, copy, await repo.cloud115_library_films())
    only = {step.file.path for step in plan.moves if step.kind == Cloud115PlanKind.RESTORE_ORIGINALS}
    assert plan.unreturned >= len(only) > 0 and (film in only or "/原档/多一份/SSIS-001.mp4" in only)
    assert not only & {step.file.path for step in plan.deletes}
    assert not only & {step.file.path for step in plan.moves if step.kind == Cloud115PlanKind.APPROVED}
    selection = await refresh_originals(repo, copy)
    assert not only & {row.path for original in selection.originals for row in original.files}


async def _scan_cfg(fake: FakeCloud115, repo: Repository, cfg: Cloud115Config) -> None:
    scanner = Scanner(fake, repo, Classifier.from_config(cfg), scope=Scope.from_config(cfg), page_size=100)
    assert (await scanner.run()).finished


@pytest.mark.asyncio(loop_scope="function")
async def test_originals_outside_the_current_scope_are_restored_once(repo: Repository) -> None:
    fake = _drive()
    await _scan(fake, repo, "move")
    await _apply(fake, repo, "move", _ORGANIZE)
    cfg = _cfg("copy").model_copy(update={"include_paths": ["/别处"]})
    plan = await current_plan(repo, cfg, await repo.cloud115_library_films())
    restores = [step for step in plan.moves if step.kind == Cloud115PlanKind.RESTORE_ORIGINALS]
    assert restores
    applier = await _applier(fake, repo, "copy", 8)
    report = await applier.run([], restores)
    assert (report.failed, report.copied) == (0, len(restores))
    after = await current_plan(repo, cfg, await repo.cloud115_library_films())
    assert after.moves == [] and after.unreturned == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_stopped_before_rename_is_finished_next_time(repo: Repository) -> None:
    fake = _drive()
    fake.nodes = {key: node for key, node in fake.nodes.items() if fake.path_of(key) != "/备份/SSIS-001.mp4"}
    fake.nodes = {key: node for key, node in fake.nodes.items() if node.name != "广告.url"}
    before = _outside_files(fake)
    await _scan(fake, repo, "move")
    await _apply(fake, repo, "move", _ORGANIZE)
    await _scan(fake, repo, "copy")
    fake.fail["rename"] = LoginLost("掉线")
    await _apply(fake, repo, "copy", {Cloud115PlanKind.RESTORE_ORIGINALS}, batch=8)
    assert _outside_files(fake) != before
    await _scan(fake, repo, "copy")
    await _apply(fake, repo, "copy", {Cloud115PlanKind.RESTORE_ORIGINALS}, batch=9)
    assert _outside_files(fake) == before
    await _scan(fake, repo, "copy")
    assert (await _plan(repo, "copy")).moves == []


@pytest.mark.asyncio(loop_scope="function")
async def test_users_own_numbered_file_is_not_taken_as_our_copy(repo: Repository) -> None:
    fake = _drive()
    theirs = fake.add("/原档/a/SSIS-001(1).MP4", size=70, sha1="A" * 40)
    fake.nodes[theirs].created_at = datetime.now(UTC) - timedelta(days=1)
    await _scan(fake, repo, "copy")
    applier = await _applier(fake, repo, "copy", 7)
    await repo.cloud115_add_op(
        Cloud115Op(
            batch=7,
            kind=Cloud115OpKind.COPY,
            reason=Cloud115OpReason.ORGANIZE_OTHER,
            file_id=_id(fake, "/下载/SSIS-001/SSIS-001.MP4"),
            name_before="SSIS-001.MP4",
            name_after="SSIS-001.MP4",
            parent_after=_id(fake, "/原档/a"),
            path_before="/下载/SSIS-001/SSIS-001.MP4",
            path_after="/原档/a/SSIS-001.MP4",
            size=70,
            sha1="A" * 40,
            status=Cloud115OpStatus.PENDING,
        )
    )
    await applier.reconcile()
    assert await repo.cloud115_ops(7) == []


@pytest.mark.parametrize(("folder", "expected"), [("甲", "r1"), ("乙", "r2"), ("丙", None)])
@pytest.mark.asyncio(loop_scope="function")
async def test_recycled_item_is_matched_by_its_folder(folder: str, expected: str | None) -> None:
    now = datetime.now(UTC)
    items = [
        RecycledEntry("r0", None, "x.mp4", 5, "甲", now - timedelta(days=1)),
        RecycledEntry("r1", None, "x.mp4", 5, "甲", now),
        RecycledEntry("r2", None, "x.mp4", 5, "乙", now),
    ]

    class Bin(FakeCloud115):
        async def recycled(self, offset: int, limit: int) -> list[RecycledEntry]:
            return items

    op = Cloud115Op(
        batch=1,
        kind=Cloud115OpKind.DELETE,
        reason=Cloud115OpReason.JUNK,
        file_id="f",
        name_before="x.mp4",
        parent_before=folder,
        size=5,
        created_at=now,
    )
    found = await Drive(Bin(), 100).recycled(op)
    assert (found.recycle_id if found else None) == expected


def test_original_inside_a_pack_outside_the_archive_is_kept() -> None:
    cfg = _cfg("copy")
    files = [
        file_row("a", "/下载/SSIS-001/SSIS-001.mp4", sha1="A" * 40, size=9),
        file_row("p", "/下载/SSIS-001/SSIS-001.rar", sha1="B" * 40, size=8, category="archive"),
    ]
    plan = build_plan(
        files,
        Classifier.from_config(cfg),
        scope=Scope.from_config(cfg),
        layout=ArchiveLayout.from_config(cfg),
        versions=Versions.from_config(cfg),
        films={},
        marks={},
        holds=ProcessingHoldSnapshot(state=HoldListState.READY, keys=frozenset()),
        packed={"a": "p"},
        copying=True,
    )
    assert [step.kept for step in plan.deletes if step.in_pack] == [True]


@pytest.mark.asyncio(loop_scope="function")
async def test_task_submitted_in_another_mode_does_not_run(repo: Repository, tmp_path: Path) -> None:
    fake = _drive()
    save_session(tmp_path, SESSION)
    scan, apply = _handlers(repo, tmp_path, fake, mode="copy")
    assert (await scan.handle(Cloud115ScanPayload())).success
    before = fake.tree()
    for mode in ("move", None):
        result = await apply.handle(Cloud115ApplyPayload(archive_mode=mode, kinds=[Cloud115PlanKind.ORGANIZE_OTHER]))
        assert not result.success and fake.tree() == before


@pytest.mark.asyncio(loop_scope="function")
async def test_folder_reporting_items_but_listing_none_is_not_empty() -> None:
    class Partial(FakeCloud115):
        async def list_page(self, dir_id: str, offset: int, limit: int) -> Page:
            return Page(entries=[], total=2)

    with pytest.raises(Unreachable):
        await list_all(Partial(), "1", 100)


@pytest.mark.asyncio(loop_scope="function")
async def test_transfer_check_goes_through_the_guard(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[object] = []

    class Check:
        def __init__(self, api: object, *_: object, **__: object) -> None:
            seen.append(api)

        async def run(self) -> None:
            return None

    class Clients:
        web = downloads = uploads = None

        async def close(self) -> None:
            return None

    monkeypatch.setattr(service, "TransferCheck", Check)
    monkeypatch.setattr(service, "TransferApi", lambda _: None)
    monkeypatch.setattr(service, "OssClient", lambda _: None)
    monkeypatch.setattr(service, "open_clients", lambda *_: Clients())
    await service.check_web(SESSION, _cfg("copy"), tmp_path, tmp_path, None, lambda _: None, repo)
    assert [type(api) for api in seen] == [GuardedApi]


@pytest.mark.parametrize("copy_elsewhere", [True, False])
@pytest.mark.asyncio(loop_scope="function")
async def test_originals_are_restored_even_with_a_copy_elsewhere(repo: Repository, copy_elsewhere: bool) -> None:
    fake = _drive()
    before = _outside_files(fake)
    await _scan(fake, repo, "move")
    await _apply(fake, repo, "move", _ORGANIZE)
    if not copy_elsewhere:
        fake.nodes = {key: node for key, node in fake.nodes.items() if fake.path_of(key) != "/备份/SSIS-001.mp4"}
        del before["/备份/SSIS-001.mp4"]
    await _scan(fake, repo, "copy")

    await _apply(fake, repo, "copy", {Cloud115PlanKind.RESTORE_ORIGINALS}, batch=8)

    assert _outside_files(fake) == before


@pytest.mark.asyncio(loop_scope="function")
async def test_identical_files_are_each_restored(repo: Repository) -> None:
    """两个内容相同的都移进来了, 这次只回去一个: 另一个下次仍列."""
    fake = Watched()
    fake.add("/下载/甲/SSIS-001.mp4", size=70, sha1="A" * 40)
    second = fake.add("/下载/乙/SSIS-002.mp4", size=70, sha1="B" * 40)
    await _scan(fake, repo, "move")
    await _apply(fake, repo, "move", _ORGANIZE)
    fake.nodes[second].sha1 = "A" * 40  # 移进来以后才发现是同一份内容
    await _scan(fake, repo, "copy")
    plan = await _plan(repo, "copy")
    restores = [step for step in plan.moves if step.kind == Cloud115PlanKind.RESTORE_ORIGINALS]
    assert len(restores) == 2

    await (await _applier(fake, repo, "copy", 8)).run([], restores[:1])
    await _scan(fake, repo, "copy")

    after = await _plan(repo, "copy")
    left = [step.target_path for step in after.moves if step.kind == Cloud115PlanKind.RESTORE_ORIGINALS]
    assert left == [restores[1].target_path] and after.unreturned == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_rename_outside_the_scope_is_finished_next_time(repo: Repository) -> None:
    """原位置不在整理范围里, 扩展名是大写, 停在改名前: 接着列、接着改."""
    fake = _drive()
    fake.nodes = {key: node for key, node in fake.nodes.items() if fake.path_of(key) != "/备份/SSIS-001.mp4"}
    fake.nodes = {key: node for key, node in fake.nodes.items() if node.name != "广告.url"}
    before = _outside_files(fake)
    await _scan(fake, repo, "move")
    await _apply(fake, repo, "move", _ORGANIZE)
    cfg = _cfg("copy").model_copy(update={"include_paths": ["/别处"]})

    async def restore(batch: int) -> None:
        plan = await current_plan(repo, cfg, await repo.cloud115_library_films())
        steps = [step for step in plan.moves if step.kind == Cloud115PlanKind.RESTORE_ORIGINALS]
        await (await _applier(fake, repo, "copy", batch)).run([], steps)

    fake.fail["rename"] = LoginLost("掉线")
    await restore(8)
    assert _outside_files(fake) != before
    await restore(9)

    assert _outside_files(fake) == before
    assert (await current_plan(repo, cfg, await repo.cloud115_library_films())).unreturned == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_guard_forgets_paths_under_a_folder_that_moved(repo: Repository) -> None:
    fake = _drive()
    fake.add("/原档/甲/乙/x.mp4", size=1, sha1="E" * 40)
    fake.add("/原档/甲/丙/y.mp4", size=1, sha1="F" * 40)
    guard = GuardedApi(fake, repo, lambda: _cfg("copy"))
    film = _id(fake, "/原档/甲/乙/x.mp4")
    outer, inner, other = _id(fake, "/原档/甲"), _id(fake, "/原档/甲/乙"), _id(fake, "/原档/甲/丙")
    await guard.list_page(inner, 0, 100)
    fake.nodes[outer].parent_id = _id(fake, "/下载")
    await guard.list_page(other, 0, 100)
    with pytest.raises(OutsideArchive):
        await guard.delete(film)


@pytest.mark.asyncio(loop_scope="function")
async def test_guard_follows_folders_it_moved(repo: Repository) -> None:
    fake = _drive()
    fake.add("/原档/甲/乙/x.mp4", size=1, sha1="E" * 40)
    fake.add("/原档/新/", size=0)
    guard = GuardedApi(fake, repo, lambda: _cfg("copy"))
    film = _id(fake, "/原档/甲/乙/x.mp4")
    await guard.list_page(_id(fake, "/原档/甲/乙"), 0, 100)
    await guard.move(_id(fake, "/原档/甲"), _id(fake, "/原档/新"))
    await guard.rename(film, "z.mp4")
    assert "/原档/新/甲/乙/z.mp4" in fake.tree()


@pytest.mark.parametrize(("timed", "status"), [(True, Cloud115OpStatus.DONE), (False, Cloud115OpStatus.PENDING)])
@pytest.mark.asyncio(loop_scope="function")
async def test_copy_already_in_the_index_is_still_recognized(
    repo: Repository, timed: bool, status: Cloud115OpStatus
) -> None:
    """先盘点再核实: 有时刻的按时刻认; 没有时刻又已在索引里的说不准, 不判没做成."""
    fake = _drive()
    fake.add("/原档/a/", size=0)
    await _scan(fake, repo, "copy")
    applier = await _applier(fake, repo, "copy", 7)
    source, folder = _id(fake, "/下载/SSIS-001/SSIS-001.MP4"), _id(fake, "/原档/a")
    await repo.cloud115_add_op(
        Cloud115Op(
            batch=7,
            kind=Cloud115OpKind.COPY,
            reason=Cloud115OpReason.ORGANIZE_OTHER,
            file_id=source,
            name_before="SSIS-001.MP4",
            name_after="SSIS-001.MP4",
            parent_before=_id(fake, "/下载/SSIS-001"),
            parent_after=folder,
            path_before="/下载/SSIS-001/SSIS-001.MP4",
            path_after="/原档/a/SSIS-001.MP4",
            size=70,
            sha1="A" * 40,
            status=Cloud115OpStatus.PENDING,
        )
    )
    await fake.copy(source, folder)
    if not timed:
        fake.nodes[_id(fake, "/原档/a/SSIS-001.mp4")].created_at = None
    await _scan(fake, repo, "copy")

    await applier.reconcile()

    assert [op.status for op in await repo.cloud115_ops(7)] == [status]
