"""复制归档方式: 归档文件夹以外只读."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

import pytest

from amane.cloud115.api import LoginLost, Unreachable
from amane.cloud115.apply import Applier
from amane.cloud115.classify import Classifier
from amane.cloud115.guard import GuardedApi, OutsideArchive
from amane.cloud115.plan import Cloud115PlanKind
from amane.cloud115.scan import Scanner
from amane.cloud115.scope import Scope
from amane.config.manager import Cloud115Config
from amane.handlers.cloud115 import current_plan

from .fake import FakeCloud115

pytestmark = [pytest.mark.usefixtures("holds_ready")]

if TYPE_CHECKING:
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
    assert report.unreturned > 0 and fake.outside() == []
    assert set(_outside_files(fake)) == {path for path in tree if not path.startswith(_ARCHIVE)}


@pytest.mark.asyncio(loop_scope="function")
async def test_held_files_are_not_restored(repo: Repository) -> None:
    fake = _drive()
    await _scan(fake, repo, "move")
    await _apply(fake, repo, "move", _ORGANIZE)
    await _scan(fake, repo, "copy")
    for row in await repo.cloud115_files():
        await repo.cloud115_annotate(row.id, hold=True)
    assert [s for s in (await _plan(repo, "copy")).moves if s.kind == Cloud115PlanKind.RESTORE_ORIGINALS] == []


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
    with pytest.raises(OutsideArchive):  # 定不出路径的也拦
        await guard.delete("999999")
    assert (fake.tree(), fake.dirs()) == before
