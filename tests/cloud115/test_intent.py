"""记账与接口之间断掉: 接口已经做成、还没记成「已做」就被杀, 之后续跑和撤销要做得回去."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane.cloud115.api import Rejected, Unreachable
from amane.cloud115.apply import Applier
from amane.cloud115.classify import Classifier
from amane.cloud115.plan import Cloud115PlanKind
from amane.cloud115.scope import Scope
from amane.db.cloud115_models import Cloud115Op, Cloud115OpKind, Cloud115OpReason, Cloud115OpStatus

from .fake import FakeCloud115
from .test_flow import ALL_KINDS, _apply, _cfg, _messy, _scan

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.usefixtures("holds_ready")]

_REVIEW_DIR = "/原档/"


async def _resume(fake: FakeCloud115, repo: Repository, *, batch: int) -> Applier:
    """照整理任务的次序: 先核实上次停在半路的, 再算清单执行."""
    assert await _applier(fake, repo, batch=batch).recover()
    return await _apply(fake, repo, ALL_KINDS, batch=batch)


class Killed(BaseException):
    """进程被杀: 谁都接不住."""


def _kill_after(fake: FakeCloud115, method: str) -> None:
    """``method`` 下一次做成后「进程被杀」."""
    real = getattr(fake, method)

    async def once(*args: Any) -> Any:
        setattr(fake, method, real)
        await real(*args)
        raise Killed

    setattr(fake, method, once)


def _applier(fake: FakeCloud115, repo: Repository, *, batch: int = 8) -> Applier:
    cfg = _cfg()
    return Applier(
        fake,
        repo,
        Classifier.from_config(cfg),
        batch=batch,
        scan_id=1,
        scope=Scope.from_config(cfg),
        step_limit=None,
        page_size=100,
        read_only=lambda _: False,
    )


@pytest.mark.parametrize("method", ["mkdir", "rename", "move", "delete"])
async def test_killed_after_a_change_can_still_be_undone(repo: Repository, method: str) -> None:
    fake = _messy()
    await _scan(fake, repo)
    before_files, before_dirs = fake.tree(), fake.dirs()
    _kill_after(fake, method)
    with pytest.raises(Killed):
        await _apply(fake, repo, ALL_KINDS)
    assert (fake.tree(), fake.dirs()) != (before_files, before_dirs)

    report = await _applier(fake, repo).undo(7)

    assert (report.stopped, report.skipped, report.failed, report.unreturned) == (None, 0, 0, 0), report.problems
    assert (fake.tree(), fake.dirs()) == (before_files, before_dirs)
    assert {op.status for op in await repo.cloud115_ops(7)} == {Cloud115OpStatus.UNDONE}


@pytest.mark.parametrize("method", ["mkdir", "rename", "move", "delete"])
async def test_the_next_run_settles_what_was_left_open(repo: Repository, method: str) -> None:
    fake = _messy()
    await _scan(fake, repo)
    before_files, before_dirs = fake.tree(), fake.dirs()
    _kill_after(fake, method)
    with pytest.raises(Killed):
        await _apply(fake, repo, ALL_KINDS)
    assert await repo.cloud115_pending_ops()

    again = (await _resume(fake, repo, batch=9)).report

    assert (again.stopped, again.skipped, again.failed) == (None, 0, 0), again.problems
    assert await repo.cloud115_pending_ops() == []
    for batch in (9, 7):
        report = await _applier(fake, repo).undo(batch)
        assert (report.stopped, report.skipped, report.unreturned) == (None, 0, 0), report.problems
    assert fake.tree() == before_files
    assert before_dirs <= fake.dirs()


@pytest.mark.parametrize("method", ["mkdir", "rename", "move", "delete"])
async def test_a_change_that_never_happened_is_forgotten(repo: Repository, method: str) -> None:
    fake = _messy()
    await _scan(fake, repo)
    before_files, before_dirs = fake.tree(), fake.dirs()

    async def die(*_: Any) -> Any:
        raise Killed

    real = getattr(fake, method)
    setattr(fake, method, die)
    with pytest.raises(Killed):
        await _apply(fake, repo, ALL_KINDS)
    setattr(fake, method, real)
    [left] = await repo.cloud115_pending_ops()

    report = await _applier(fake, repo).undo(7)

    assert (report.stopped, report.skipped, report.failed) == (None, 0, 0), report.problems
    assert (fake.tree(), fake.dirs()) == (before_files, before_dirs)
    assert left.id not in {op.id for op in await repo.cloud115_ops(7)}


async def test_a_refused_change_leaves_no_record(repo: Repository) -> None:
    fake = _messy()
    await _scan(fake, repo)
    fake.fail_always["move"] = Rejected("不让移")

    report = (await _apply(fake, repo, {Cloud115PlanKind.ORGANIZE_OTHER})).report

    assert report.failed and await repo.cloud115_pending_ops() == []
    assert Cloud115OpKind.MOVE not in {op.kind for op in await repo.cloud115_ops(7)}


async def _left_open_move(fake: FakeCloud115, repo: Repository) -> Cloud115Op:
    await _scan(fake, repo)
    _kill_after(fake, "move")
    with pytest.raises(Killed):
        await _apply(fake, repo, ALL_KINDS)
    [left] = await repo.cloud115_pending_ops()
    return left


async def test_what_cannot_be_checked_is_reported_and_kept(repo: Repository) -> None:
    fake = _messy()
    left = await _left_open_move(fake, repo)
    # 用户自己把它删了, 回收站也清了: 哪里都查不到.
    await fake.delete(left.file_id)
    del fake.recycle[0]

    report = await _applier(fake, repo).undo(7)

    assert report.unreturned == 2  # 停在半路的移动, 和同一个文件之前的改名
    assert any(left.path_before in text and "查不到" in text for text in report.problems if left.path_before)
    [still] = await repo.cloud115_pending_ops()
    assert still.id == left.id and "查不到" in (still.error or "")
    [summary], _ = await repo.cloud115_batches()
    assert summary.pending == 1


async def test_interface_failure_while_checking_keeps_the_record(repo: Repository) -> None:
    fake = _messy()
    left = await _left_open_move(fake, repo)
    fake.fail_always["list_page"] = Unreachable("Timeout")

    report = await _applier(fake, repo).undo(7)

    assert report.stopped is not None
    assert [op.id for op in await repo.cloud115_pending_ops()] == [left.id]


async def test_files_that_cannot_go_back_say_where_they_are(repo: Repository) -> None:
    fake = _messy()
    await _scan(fake, repo)
    await _apply(fake, repo, {Cloud115PlanKind.ORGANIZE_OTHER})
    fake.add("/杂/MIDE-500-CD1.mp4", size=3)

    report = await _applier(fake, repo).undo(7)

    assert report.unreturned == 1
    assert any("没搬回, 现在在 /原档/" in text and "已有叫" in text for text in report.problems), report.problems


async def test_records_written_before_intents_still_undo(repo: Repository) -> None:
    fake = FakeCloud115()
    file_id = fake.add("/新处/a.mp4", size=1, sha1="a" * 40)
    old_id = fake.add("/旧处/")
    new_id = fake.nodes[file_id].parent_id
    await repo.cloud115_add_op(  # 旧记录没写状态, 落库就是「已做」
        Cloud115Op(
            batch=3,
            kind=Cloud115OpKind.MOVE,
            reason=Cloud115OpReason.APPROVED,
            file_id=file_id,
            name_before="a.mp4",
            name_after="a.mp4",
            parent_before=old_id,
            parent_after=new_id,
            path_before="/旧处/a.mp4",
            path_after="/新处/a.mp4",
            size=1,
        )
    )

    report = await _applier(fake, repo).undo(3)

    assert (report.stopped, report.moved, report.unreturned) == (None, 1, 0)
    assert set(fake.tree()) == {"/旧处/a.mp4"}


@pytest.mark.parametrize("method", ["rename", "move", "delete", "restore"])
async def test_an_undo_killed_halfway_can_be_run_again(repo: Repository, method: str) -> None:
    fake = _messy()
    await _scan(fake, repo)
    before_files, before_dirs = fake.tree(), fake.dirs()
    await _apply(fake, repo, ALL_KINDS)
    _kill_after(fake, method)
    with pytest.raises(Killed):
        await _applier(fake, repo).undo(7)

    report = await _applier(fake, repo).undo(7)

    assert (report.stopped, report.skipped, report.unreturned) == (None, 0, 0), report.problems
    assert (fake.tree(), fake.dirs()) == (before_files, before_dirs)
