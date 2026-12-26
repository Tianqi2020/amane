"""复制归档方式下撤销以前移进「待审核」的一批: 原件放回原来的文件夹, 归档外别的东西不动."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from amane.cloud115.api import Unreachable
from amane.cloud115.plan import Cloud115PlanKind
from amane.db.cloud115_models import Cloud115Op, Cloud115OpKind, Cloud115OpReason, Cloud115OpStatus

from .test_copy_mode import Watched
from .test_flow import _plan, _scan
from .test_intent import Killed, _kill_after
from .test_resume import _applier, _archived, _run, _unknown_source

if TYPE_CHECKING:
    from amane.cloud115.apply import ApplyReport
    from amane.db.repository import Repository

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.usefixtures("holds_ready")]

_COPY, _MOVE = _unknown_source("copy"), _unknown_source("move")


def _paths(fake: Watched) -> dict[str, str]:
    """路径 → id (含文件夹)."""
    return {fake.path_of(key): key for key in fake.nodes}


async def _moved_then_copied_back(fake: Watched, repo: Repository) -> dict[str, str]:
    """移进「待审核」 (批次 7), 再分两批复制回去 (8: 甲, 9: 乙). 返回移动之前的样子."""
    fake.add("/片/甲/SSIS-001.mp4", size=9, sha1="A" * 40)
    fake.add("/片/甲/SSIS-002.mp4", size=8, sha1="B" * 40)
    fake.add("/片/乙/SSIS-003.mp4", size=7, sha1="C" * 40)
    before = _paths(fake)
    await _scan(fake, repo, _MOVE)
    assert (await _run(fake, repo, _MOVE, {Cloud115PlanKind.REVIEW})).moved == 3
    await _scan(fake, repo, _COPY)
    moves = (await _plan(repo, _COPY)).selected({Cloud115PlanKind.RESTORE_ORIGINALS})[1]
    for batch, folder in ((8, "/片/甲/"), (9, "/片/乙/")):
        steps = [step for step in moves if step.target_path.startswith(folder)]
        assert (await (await _applier(fake, repo, _COPY, batch)).run([], steps)).copied == len(steps)
    assert len(_archived(fake)) == 3 and set(before) < set(_paths(fake))
    fake.writes.clear()
    return before


async def _undo(fake: Watched, repo: Repository, batch: int, by: int, since: datetime | None = None) -> ApplyReport:
    return await (await _applier(fake, repo, _COPY, by)).undo(batch, since=since)


async def test_the_same_files_are_put_back(repo: Repository) -> None:
    fake = Watched()
    before = await _moved_then_copied_back(fake, repo)
    for batch in (8, 9):
        assert (await _undo(fake, repo, batch, 20 + batch)).unreturned == 0
    fake.writes.clear()

    report = await _undo(fake, repo, 7, 30)

    assert (report.refused, report.stopped, report.failed, report.unreturned) == (None, None, 0, 0), report.problems
    assert report.moved == 3 and _paths(fake) == before and fake.overwritten == []
    assert {what for what, _ in fake.outside()} == {"move"}
    # 清单和当初一样要先审, 但复制方式下只会复制.
    await _scan(fake, repo, _COPY)
    moves = (await _plan(repo, _COPY)).moves
    assert [(step.kind, step.copy) for step in moves] == [(Cloud115PlanKind.REVIEW, True)] * 3


async def test_part_by_part(repo: Repository) -> None:
    fake = Watched()
    before = await _moved_then_copied_back(fake, repo)
    copied = _paths(fake)

    untouched = await _undo(fake, repo, 7, 20)  # 复制品都还在: 一个都不放, 也不动它们
    assert (untouched.moved, untouched.unreturned, untouched.stopped) == (0, 3, None)
    assert _paths(fake) == copied and fake.outside() == []

    await _undo(fake, repo, 8, 21)
    first = await _undo(fake, repo, 7, 22)
    assert (first.moved, first.unreturned, first.stopped) == (2, 1, None)
    assert _paths(fake)["/片/甲/SSIS-001.mp4"] == before["/片/甲/SSIS-001.mp4"]
    assert _paths(fake)["/片/乙/SSIS-003.mp4"] == copied["/片/乙/SSIS-003.mp4"]

    await _undo(fake, repo, 9, 23)
    rest = await _undo(fake, repo, 7, 24)
    assert (rest.moved, rest.unreturned, rest.failed) == (3, 0, 0)  # 含上次放回的 2 个
    assert _paths(fake) == before and fake.overwritten == []


@pytest.mark.parametrize("how", ["killed", "unanswered"])
async def test_interrupted_while_putting_back(repo: Repository, how: str) -> None:
    fake = Watched()
    before = await _moved_then_copied_back(fake, repo)
    await _undo(fake, repo, 8, 20)
    await _undo(fake, repo, 9, 21)
    if how == "killed":
        _kill_after(fake, "move")
        with pytest.raises(Killed):
            await _undo(fake, repo, 7, 22)
    else:
        fake.unanswered["move"] = Unreachable("超时")
    report = await _undo(fake, repo, 7, 22)
    assert (report.stopped, report.failed, report.unreturned) == (None, 0, 0), report.problems
    assert _paths(fake) == before and fake.overwritten == []


async def test_a_restart_does_not_try_the_failed_ones_again(repo: Repository) -> None:
    fake = Watched()
    before = await _moved_then_copied_back(fake, repo)
    submitted = datetime.now(UTC)
    assert (await _undo(fake, repo, 7, 20, submitted)).unreturned == 3  # 复制品都还在
    await _undo(fake, repo, 8, 21)
    fake.writes.clear()

    resumed = await _undo(fake, repo, 7, 20, submitted)  # 同一个任务重启后接着做
    left = sum(op.status == Cloud115OpStatus.UNDO_FAILED for op in await repo.cloud115_ops(7))  # 含没空的文件夹
    assert (resumed.moved, resumed.unreturned, resumed.skipped, resumed.remaining) == (0, 3, left, 0)
    assert fake.writes == [] and sum("没搬回" in text for text in resumed.problems) == 3

    await _undo(fake, repo, 9, 22)
    again = await _undo(fake, repo, 7, 23, datetime.now(UTC) + timedelta(seconds=1))  # 另提交一次: 都再试
    assert (again.moved, again.unreturned) == (3, 0) and _paths(fake) == before


async def test_a_file_put_there_meanwhile_is_not_overwritten(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = Watched()
    await _moved_then_copied_back(fake, repo)
    await _undo(fake, repo, 8, 20)
    await _undo(fake, repo, 9, 21)
    real, added = fake.move, []

    async def move(file_id: str, to_dir_id: str) -> None:
        await real(file_id, to_dir_id)
        here = {name for name in ("SSIS-001.mp4", "SSIS-002.mp4") if f"/片/甲/{name}" in fake.tree()}
        if len(here) == 1 and not added:  # 甲 刚放回一个: 用户这时放进来与另一个同名的
            other = ({"SSIS-001.mp4", "SSIS-002.mp4"} - here).pop()
            added.append(fake.add(f"/片/甲/{other}", size=1, sha1="E" * 40))

    monkeypatch.setattr(fake, "move", move)
    report = await _undo(fake, repo, 7, 22)
    assert (report.moved, report.unreturned, report.stopped) == (2, 1, None)
    assert len(added) == 1 and added[0] in fake.nodes and fake.overwritten == [] and len(_archived(fake)) == 1


async def test_a_renamed_folder_only_holds_back_its_own_files(repo: Repository) -> None:
    fake = Watched()
    before = await _moved_then_copied_back(fake, repo)
    await _undo(fake, repo, 8, 20)
    await _undo(fake, repo, 9, 21)
    fake.nodes[before["/片/甲"]].name = "甲 改过"
    report = await _undo(fake, repo, 7, 22)
    assert (report.moved, report.unreturned, report.stopped) == (1, 2, None)
    assert "/片/乙/SSIS-003.mp4" in fake.tree() and len(_archived(fake)) == 2


async def test_a_cloud_folder_move_is_still_refused(repo: Repository) -> None:
    fake = Watched()
    folder = fake.add("/原档/云下载/SSIS-009/")
    fake.add("/片/甲/SSIS-001.mp4", size=9, sha1="A" * 40)
    await _scan(fake, repo, _COPY)
    await repo.cloud115_add_op(
        Cloud115Op(
            batch=-5,
            kind=Cloud115OpKind.MOVE,
            reason=Cloud115OpReason.CLOUD_MOVE,
            status=Cloud115OpStatus.DONE,
            file_id=folder,
            name_before="SSIS-009",
            name_after="SSIS-009",
            parent_before=_paths(fake)["/片/甲"],
            parent_after=_paths(fake)["/原档/云下载"],
            path_before="/片/甲/SSIS-009",
            path_after="/原档/云下载/SSIS-009",
        )
    )
    report = await _undo(fake, repo, -5, 20)
    assert report.refused is not None and fake.writes == []
